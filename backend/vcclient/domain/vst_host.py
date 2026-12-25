"""VST3 plugin hosting, out of process (feature 12). Default off.

Audit summary (2026-12-25): Spotify ``pedalboard`` is the only maintained
Python VST3 host. Wheels exist for CPython 3.14 / win_amd64 (0.9.20+,
~3.7 MB wheel) so it fits this repo's Python 3.14 Windows build, and
``load_plugin(path)`` + ``plugin.parameters`` + ``setattr(plugin, name, v)``
+ ``plugin(audio, sample_rate=..., buffer_size=..., reset=False)`` is the
whole API we need. Two catches: (1) pedalboard is GPLv3 (JUCE + Steinberg
VST3 SDK); upstream is MIT, but this fork's owner accepted GPLv3 for its
builds, so pedalboard is a core dependency and fork builds are distributed
under GPLv3 (see THIRD-PARTY-NOTICES.md); (2) a plugin is arbitrary native
code, so it must never load in the main process.

Design: the plugin lives in a child process (``vst_worker``) — the only
module that imports pedalboard. The main process only checks
``importlib.util.find_spec`` for availability. Audio blocks cross a pipe
as length-prefixed JSON header + raw float32 payload (interleaved
frames x channels); a reader thread + queue gives a hard timeout on every
request on Windows too (``select`` does not work on Windows pipes).

Failure contract: worker death, timeout, or protocol error during
``process`` => that block (and every later block until a manual reload)
is returned bit-identical (the same array object), ``status`` becomes
``failed`` with a user-visible ``notice``, and conversion never dies.
No auto-restart: a crashing plugin must not crash-loop.

Latency: ``process`` is synchronous (same block out), so the added delay
is the IPC+plugin round trip, tracked as an EMA and exposed via
``declared_latency_ms`` for the LatencyBudget ``effects_ms`` term.
Pedalboard does not report the plugin's internal latency, so
``plugin_latency_known`` is False and lookahead plugins will add
unreported delay — stated in the UI, not hidden.

Parent wiring (not done here, disjoint files):
- pyproject: pedalboard is a main dependency; scripts/build_package.py
  passes ``--collect-all pedalboard`` to PyInstaller and ships the GPLv3
  license + third-party notices in the package.
- backend/main.py: before starting the server, if ``--vst-worker`` in
  sys.argv: ``from vcclient.domain.vst_worker import main; main(); return``
  (frozen exe re-executes itself as the worker; source runs use ``-m``).
- vcserver_rest_api.py: include ``RestAPIVst().router``.
- Controls.svelte: LazyPanel "VST3 plugin" -> VstPanel.svelte.
- Convert loop: hold one ``VstHost``; per output chunk call
  ``host.process(chunk, sample_rate)`` when settings enabled; add
  ``host.declared_latency_ms(sr)`` to effects_ms; surface ``host.notice``.
"""

from __future__ import annotations

import importlib.util
import json
import os
import queue
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Literal

import numpy as np
from pydantic import BaseModel, Field

from vcclient.logger import logger

FAKE_ENV = "VC_VST_FAKE"  # tests only: worker serves a fake gain plugin
_HEADER = struct.Struct(">I")


def pedalboard_available() -> bool:
    """Availability without importing pedalboard in the main process."""
    try:
        return importlib.util.find_spec("pedalboard") is not None
    except Exception:
        return False


class VstSettings(BaseModel):
    """Persisted settings; default off, no plugin selected."""

    enabled: bool = False
    plugin_path: str | None = None
    sample_rate: int = Field(default=48000, ge=8000, le=192000)
    params: dict[str, float | bool | str] = Field(default_factory=dict)


class VstParam(BaseModel):
    name: str
    value: float | bool | str | None = None
    min_value: float | None = None
    max_value: float | None = None
    default_value: float | bool | str | None = None
    valid_values: list[str] = Field(default_factory=list)
    label: str | None = None


class VstStatus(BaseModel):
    state: Literal["off", "unavailable", "ready", "failed"] = "off"
    pedalboard_available: bool = False
    plugin_path: str | None = None
    params: list[VstParam] = Field(default_factory=list)
    notice: str | None = None
    declared_latency_ms: float = 0.0
    plugin_latency_known: bool = False
    blocks_processed: int = 0
    blocks_bypassed: int = 0


# --- wire framing (shared with vst_worker) -----------------------------------


def write_frame(stream: Any, header: dict, payload: bytes = b"") -> None:
    header = {**header, "payload_bytes": len(payload)}
    raw = json.dumps(header).encode()
    stream.write(_HEADER.pack(len(raw)) + raw + payload)
    stream.flush()


def read_frame(stream: Any) -> tuple[dict, bytes] | None:
    """Blocking read of one frame; None on EOF/truncation."""
    prefix = stream.read(_HEADER.size)
    if not prefix or len(prefix) < _HEADER.size:
        return None
    (size,) = _HEADER.unpack(prefix)
    raw = stream.read(size)
    if len(raw) < size:
        return None
    header = json.loads(raw)
    payload = stream.read(header.get("payload_bytes", 0)) if header.get("payload_bytes") else b""
    if len(payload) < header.get("payload_bytes", 0):
        return None
    return header, payload


def default_worker_cmd() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--vst-worker"]
    return [sys.executable, "-m", "vcclient.domain.vst_worker"]


class VstHost:
    """Owns one worker process + one loaded plugin. Thread-safe."""

    def __init__(
        self,
        *,
        worker_cmd: list[str] | None = None,
        process_timeout_sec: float = 0.25,
        load_timeout_sec: float = 15.0,
        env: dict[str, str] | None = None,
    ) -> None:
        self._worker_cmd = worker_cmd or default_worker_cmd()
        self._process_timeout = process_timeout_sec
        self._load_timeout = load_timeout_sec
        self._env = env
        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._inbox: queue.Queue = queue.Queue()
        self.settings = VstSettings()
        self._status = VstStatus(pedalboard_available=pedalboard_available())
        self._roundtrip_ema_ms = 0.0

    # -- status ---------------------------------------------------------------
    @property
    def status(self) -> VstStatus:
        with self._lock:
            return self._status.model_copy(deep=True)

    @property
    def notice(self) -> str | None:
        return self._status.notice

    @property
    def active(self) -> bool:
        return self.settings.enabled and self._status.state == "ready"

    def declared_latency_ms(self, sample_rate: int = 48000) -> float:
        """Measured IPC+plugin round trip when active, else 0. Plugin-internal
        (lookahead) latency is not reported by pedalboard; see module doc."""
        return round(self._roundtrip_ema_ms, 2) if self.active else 0.0

    # -- worker lifecycle -------------------------------------------------------
    def _spawn(self) -> None:
        env = {**os.environ, **(self._env or {})}
        self._proc = subprocess.Popen(
            self._worker_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env
        )
        self._inbox = queue.Queue()
        threading.Thread(target=self._reader, args=(self._proc, self._inbox), daemon=True).start()

    @staticmethod
    def _reader(proc: subprocess.Popen, inbox: queue.Queue) -> None:
        try:
            while True:
                frame = read_frame(proc.stdout)
                inbox.put(frame)
                if frame is None:
                    return
        except Exception:
            inbox.put(None)

    def _kill(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None:
            try:
                proc.kill()
                proc.wait(timeout=2)
            except Exception:
                pass

    def _fail(self, notice: str) -> None:
        self._kill()
        self._status.state = "failed"
        self._status.notice = notice
        logger.warning("VST host bypassed: %s", notice)
        try:
            from vcclient.domain.error_fixes import notify_error

            notify_error("VST3 plugin failed", notice, code="vst_plugin_load_failed")
        except Exception:
            pass

    def _request(self, header: dict, payload: bytes, timeout: float) -> tuple[dict, bytes]:
        """Send one request, await its reply. Raises TimeoutError/EOFError."""
        if self._proc is None or self._proc.poll() is not None:
            raise EOFError("VST worker is not running")
        write_frame(self._proc.stdin, header, payload)
        try:
            frame = self._inbox.get(timeout=timeout)
        except queue.Empty:
            raise TimeoutError(f"VST worker did not reply within {timeout:.2f}s") from None
        if frame is None:
            raise EOFError("VST worker exited")
        return frame

    # -- public API -------------------------------------------------------------
    def load(self, plugin_path: str, sample_rate: int = 48000) -> VstStatus:
        """Load a .vst3 in the worker. Never raises; failure => status/notice."""
        with self._lock:
            self.unload()
            self.settings.plugin_path = plugin_path
            self.settings.sample_rate = sample_rate
            self._status = VstStatus(pedalboard_available=pedalboard_available(), plugin_path=plugin_path)
            fake = (self._env or {}).get(FAKE_ENV) == "1" or os.environ.get(FAKE_ENV) == "1"
            if not plugin_path.lower().endswith(".vst3") and not (fake and plugin_path.startswith("fake://")):
                self._status.state = "failed"
                self._status.notice = "Only .vst3 plugins can be hosted (CLAP is discovery-only)."
                return self.status
            if not self._status.pedalboard_available and not fake:
                self._status.state = "unavailable"
                self._status.notice = (
                    "VST3 hosting unavailable: the bundled pedalboard library failed to load "
                    "(optional 'vst' extra). Audio passes through unchanged."
                )
                return self.status
            try:
                self._spawn()
                header, _ = self._request(
                    {"op": "load", "path": plugin_path, "sample_rate": sample_rate}, b"", self._load_timeout
                )
            except (TimeoutError, EOFError, OSError) as exc:
                self._fail(f"Plugin failed to load ({exc}); bypassed, conversion unaffected.")
                return self.status
            if not header.get("ok"):
                self._kill()
                self._status.state = "failed"
                self._status.notice = f"Plugin failed to load: {header.get('error', 'unknown error')}; bypassed."
                return self.status
            self._status.state = "ready"
            self._status.params = [VstParam.model_validate(p) for p in header.get("params", [])]
            self._status.notice = None
            for name, value in self.settings.params.items():
                self.set_param(name, value)
            return self.status

    def unload(self) -> VstStatus:
        with self._lock:
            if self._proc is not None:
                try:
                    self._request({"op": "shutdown"}, b"", 1.0)
                except Exception:
                    pass
                self._kill()
            keep = self._status.plugin_path
            self._status = VstStatus(pedalboard_available=pedalboard_available(), plugin_path=keep)
            return self.status

    def set_enabled(self, enabled: bool) -> VstStatus:
        with self._lock:
            self.settings.enabled = enabled
            if not enabled:
                self._status.declared_latency_ms = 0.0
            return self.status

    def set_param(self, name: str, value: float | bool | str) -> VstStatus:
        with self._lock:
            self.settings.params[name] = value
            if self._status.state != "ready":
                return self.status  # stored; applied on next load
            try:
                header, _ = self._request({"op": "set_param", "name": name, "value": value}, b"", 2.0)
            except (TimeoutError, EOFError, OSError) as exc:
                self._fail(f"Plugin worker died setting '{name}' ({exc}); bypassed until reloaded.")
                return self.status
            if not header.get("ok"):
                self._status.notice = f"Parameter '{name}' rejected: {header.get('error', 'unknown')}"
            else:
                self._status.params = [VstParam.model_validate(p) for p in header.get("params", [])]
            return self.status

    def process(self, audio: np.ndarray, sample_rate: int) -> np.ndarray:
        """Process one mono (frames,) or (frames, channels) float block.

        Bypass (off/unavailable/failed/any worker error) returns the input
        object unchanged — bit-identical, zero copy.
        """
        if not self.active or audio.size == 0:
            return audio
        with self._lock:
            if not self.active:  # state changed while waiting for the lock
                return audio
            mono = audio.ndim == 1
            block = np.ascontiguousarray(audio.reshape(-1, 1) if mono else audio, dtype=np.float32)
            started = time.perf_counter()
            try:
                header, payload = self._request(
                    {
                        "op": "process",
                        "sample_rate": int(sample_rate),
                        "frames": int(block.shape[0]),
                        "channels": int(block.shape[1]),
                    },
                    block.tobytes(),
                    self._process_timeout,
                )
            except (TimeoutError, EOFError, OSError) as exc:
                self._status.blocks_bypassed += 1
                self._fail(f"Plugin worker stopped responding ({exc}); bypassed until reloaded.")
                return audio
            if not header.get("ok") or len(payload) != block.nbytes:
                self._status.blocks_bypassed += 1
                self._fail(f"Plugin error: {header.get('error', 'bad audio reply')}; bypassed until reloaded.")
                return audio
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            self._roundtrip_ema_ms = (
                elapsed_ms if not self._roundtrip_ema_ms else 0.8 * self._roundtrip_ema_ms + 0.2 * elapsed_ms
            )
            self._status.declared_latency_ms = self.declared_latency_ms(sample_rate)
            self._status.blocks_processed += 1
            out = np.frombuffer(payload, dtype=np.float32).reshape(block.shape)
            return out[:, 0].copy() if mono else out.copy()
