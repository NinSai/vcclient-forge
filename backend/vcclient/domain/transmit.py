"""Push-to-talk / voice-activity transmit gate for the converted output.

Modes: ``off`` (default, bit-identical bypass), ``ptt`` (output muted unless
the hotkey or the UI hold button is held) and ``vad`` (output muted unless
recent input level is above a threshold, with hangover).

Hold detection, honestly: the existing hotkey system
(:mod:`vcclient.domain.hotkeys`) uses Win32 ``RegisterHotKey`` with
``MOD_NOREPEAT`` — it delivers a press event only, never a release, so it
cannot express hold-to-transmit. Instead this module polls physical key
state with ``GetAsyncKeyState`` on Windows (20 ms cadence, daemon thread).
Polling does not swallow the combo: it also reaches the focused app, so a
bare function key (F1-F24, allowed by ``parse_hotkey``) is recommended.
Off Windows, or when polling fails, the UI hold button still works.

Fail-safe rule: never stuck muted. Mode off, conversion stopped, settings
replaced, explicit release, a dead/stale poller, or a stale UI hold
(heartbeat watchdog) all open the gate. The only muted states are an
actively-held-open PTT expectation (mode ptt, nothing held, poller healthy)
and VAD silence.
"""

from __future__ import annotations

import math
import sys
import threading
import time
from collections.abc import Callable
from typing import Literal

import numpy as np
from pydantic import BaseModel, Field, field_validator

from vcclient.logger import logger

from .scenes import MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN, normalize_hotkey

TransmitMode = Literal["off", "ptt", "vad"]

_POLL_INTERVAL_SEC = 0.02
_POLLER_STALE_SEC = 2.0
_UI_HOLD_TTL_SEC = 2.0  # UI re-sends hold every ~500 ms while pressed

# Modifier flag -> virtual keys that satisfy it (either side counts).
_MODIFIER_VKS = {
    MOD_CONTROL: (0x11, 0xA2, 0xA3),  # VK_CONTROL, LCONTROL, RCONTROL
    MOD_ALT: (0x12, 0xA4, 0xA5),  # VK_MENU, LMENU, RMENU
    MOD_SHIFT: (0x10, 0xA0, 0xA1),  # VK_SHIFT, LSHIFT, RSHIFT
    MOD_WIN: (0x5B, 0x5C),  # LWIN, RWIN
}


class TransmitSettings(BaseModel):
    mode: TransmitMode = "off"
    ptt_hotkey: str | None = None  # e.g. "f9" or "ctrl+alt+space"
    vad_threshold_db: float = Field(default=-45.0, ge=-80.0, le=0.0)
    vad_hangover_ms: int = Field(default=300, ge=0, le=2000)
    fade_ms: float = Field(default=10.0, ge=0.0, le=100.0)

    @field_validator("ptt_hotkey", mode="before")
    @classmethod
    def _hotkey_valid(cls, v: object) -> str | None:
        return normalize_hotkey(v if isinstance(v, str) else None)


def _win32_key_down(vk: int) -> bool:
    import ctypes

    return bool(ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000)  # type: ignore[attr-defined]


class TransmitController:
    """Thread-safe transmit gate. Audio thread calls observe/process;
    API/UI threads call the rest. ``key_down`` and ``clock`` are injectable.
    """

    def __init__(
        self,
        *,
        key_down: Callable[[int], bool] | None = None,
        clock: Callable[[], float] = time.monotonic,
        start_poller: bool = True,
    ) -> None:
        self._settings = TransmitSettings()
        self._clock = clock
        self._key_down = key_down
        self._start_poller = start_poller
        self._lock = threading.Lock()
        self._running = False  # conversion session running?
        self._ui_held_until = 0.0
        self._key_held = False
        self._vad_open = False
        self._last_voice_at = -math.inf
        self._last_level_db: float | None = None
        self._gain = 1.0
        self._fault: str | None = None
        self._poller_thread: threading.Thread | None = None
        self._poller_stop = threading.Event()
        self._poller_heartbeat = 0.0

    # -- configuration -----------------------------------------------------
    @property
    def settings(self) -> TransmitSettings:
        with self._lock:
            return self._settings.model_copy()

    def apply_settings(self, settings: TransmitSettings) -> dict:
        with self._lock:
            self._settings = settings.model_copy()
            # Any reconfiguration releases the gate first (never stuck muted);
            # PTT/VAD then re-derive state from live inputs.
            self._ui_held_until = 0.0
            self._key_held = False
            self._vad_open = False
            self._last_voice_at = -math.inf
            self._fault = None
            # Arm muted for ptt/vad: no fade-down leak of the first chunk.
            self._gain = 1.0 if settings.mode == "off" else 0.0
        self._sync_poller()
        return self.status()

    def set_session_running(self, running: bool) -> None:
        with self._lock:
            was_running = self._running
            self._running = running
            if running and not was_running and self._settings.mode != "off" and self._fault is None:
                self._gain = 0.0  # start each session muted until held/voice
            if not running:
                self._ui_held_until = 0.0
                self._key_held = False
                self._vad_open = False
                self._gain = 1.0

    def release_all(self, reason: str = "release") -> dict:
        """Fail-safe open: used on stop/shutdown/unregister/manual release."""
        with self._lock:
            self._ui_held_until = 0.0
            self._key_held = False
            self._vad_open = False
            self._gain = 1.0
            if self._settings.mode != "off":
                # Stay open until the user re-applies settings: a release is
                # an explicit "unmute me", not a momentary blip.
                self._fault = f"released ({reason}); re-apply transmit settings to re-arm"
        self._stop_poller()
        return self.status()

    def ui_hold(self, held: bool) -> dict:
        with self._lock:
            self._ui_held_until = self._clock() + _UI_HOLD_TTL_SEC if held else 0.0
            if held and self._fault is not None:
                self._fault = None  # user is actively driving it again
        if held:
            self._sync_poller()
        return self.status()

    # -- state -------------------------------------------------------------
    def _state_locked(self) -> tuple[bool, str]:
        """(transmitting, reason). Caller holds the lock."""
        mode = self._settings.mode
        if mode == "off":
            return True, "off"
        if not self._running:
            return True, "not_running"
        if self._fault is not None:
            return True, "fault_open"
        now = self._clock()
        if mode == "ptt":
            if now < self._ui_held_until:
                return True, "ptt_ui_held"
            if self._settings.ptt_hotkey:
                if not self._poller_healthy_locked(now):
                    return True, "fault_open"  # watchdog: dead poller must not mute forever
                if self._key_held:
                    return True, "ptt_key_held"
            return False, "ptt_released"
        # vad
        if self._vad_open or (now - self._last_voice_at) * 1000.0 <= self._settings.vad_hangover_ms:
            return True, "vad_voice"
        return False, "vad_silence"

    def _poller_healthy_locked(self, now: float) -> bool:
        if self._key_down is not None:
            return True  # injected backend (tests / alternative platform)
        if sys.platform != "win32":
            return False
        thread = self._poller_thread
        return bool(thread and thread.is_alive() and now - self._poller_heartbeat <= _POLLER_STALE_SEC)

    @property
    def transmitting(self) -> bool:
        with self._lock:
            return self._state_locked()[0]

    def status(self) -> dict:
        with self._lock:
            transmitting, reason = self._state_locked()
            settings = self._settings
            return {
                "settings": settings.model_dump(),
                "transmitting": transmitting,
                "muted": not transmitting,
                "reason": reason,
                "session_running": self._running,
                "hotkey_available": bool(settings.ptt_hotkey)
                and (self._key_down is not None or sys.platform == "win32"),
                "last_level_db": round(self._last_level_db, 1) if self._last_level_db is not None else None,
                "fault": self._fault,
            }

    # -- key polling -------------------------------------------------------
    def _sync_poller(self) -> None:
        with self._lock:
            want = (
                self._start_poller
                and self._settings.mode == "ptt"
                and bool(self._settings.ptt_hotkey)
                and self._fault is None
                and (self._key_down is not None or sys.platform == "win32")
            )
            alive = self._poller_thread is not None and self._poller_thread.is_alive()
        if want and not alive:
            self._poller_stop.clear()
            with self._lock:
                self._poller_heartbeat = self._clock()
            self._poller_thread = threading.Thread(target=self._poll_loop, name="ptt-key-poll", daemon=True)
            self._poller_thread.start()
        elif not want:
            self._stop_poller()

    def _stop_poller(self) -> None:
        self._poller_stop.set()
        thread = self._poller_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        self._poller_thread = None

    def poll_once(self) -> bool:
        """One key-state sample; also the poller body. Returns key_held."""
        from .scenes import parse_hotkey

        with self._lock:
            combo = self._settings.ptt_hotkey
            mode = self._settings.mode
        if mode != "ptt" or not combo:
            held = False
        else:
            modifiers, vk, _ = parse_hotkey(combo)
            key_down = self._key_down or _win32_key_down
            held = bool(key_down(vk)) and all(
                any(key_down(mvk) for mvk in vks) for flag, vks in _MODIFIER_VKS.items() if modifiers & flag
            )
        with self._lock:
            self._key_held = held
            self._poller_heartbeat = self._clock()
        return held

    def _poll_loop(self) -> None:
        while not self._poller_stop.wait(_POLL_INTERVAL_SEC):
            try:
                self.poll_once()
            except Exception as exc:  # polling failure must fail open, not mute
                logger.warning("PTT key polling failed, gate opened: %s", exc)
                with self._lock:
                    self._key_held = False
                    self._fault = f"key polling failed: {exc}"
                return

    # -- audio path --------------------------------------------------------
    def observe_input(self, samples: np.ndarray) -> None:
        """Feed the (post-RNNoise/filter) input chunk level for VAD.

        RMS of the whole chunk: with large chunk_sec the decision is coarse
        and onset can clip up to one chunk; hangover covers offsets. This is
        level VAD, not a speech classifier.
        """
        if samples.size == 0:
            return
        with self._lock:
            if self._settings.mode != "vad":
                return
            threshold = self._settings.vad_threshold_db
        x = samples.astype(np.float64, copy=False)
        if samples.dtype == np.int16:
            x = x / 32768.0
        rms = math.sqrt(float(np.dot(x, x)) / x.size)
        level_db = 20.0 * math.log10(rms) if rms > 1e-9 else -120.0
        with self._lock:
            self._last_level_db = level_db
            if level_db >= threshold:
                self._vad_open = True
                self._last_voice_at = self._clock()
            elif (self._clock() - self._last_voice_at) * 1000.0 > self._settings.vad_hangover_ms:
                self._vad_open = False

    def process_output(self, waveform: np.ndarray, sample_rate: int) -> np.ndarray:
        """Apply the transmit gate (with click-free fade) to an output chunk.

        Bit-identical passthrough when the gate is open and settled, so mode
        off (the default) costs one lock + state check per chunk.
        """
        if waveform.size == 0 or sample_rate <= 0:
            return waveform
        with self._lock:
            transmitting, _reason = self._state_locked()
            target = 1.0 if transmitting else 0.0
            fade_ms = self._settings.fade_ms
            start_gain = self._gain
            if target == 1.0 and start_gain == 1.0:
                return waveform
            fade_samples = max(1, int(fade_ms / 1000.0 * sample_rate))
            # Gain reached by the end of this chunk.
            step = waveform.size / fade_samples
            end_gain = min(target, start_gain + step) if target > start_gain else max(target, start_gain - step)
            self._gain = end_gain
        if start_gain == 0.0 and end_gain == 0.0:
            return np.zeros_like(waveform)
        gains = np.linspace(start_gain, end_gain, waveform.size, dtype=np.float64)
        # Hold the end gain once the fade completes inside the chunk.
        done = int(abs(end_gain - start_gain) / max(step, 1e-12) * waveform.size) if step else waveform.size
        if 0 < done < waveform.size:
            gains[done:] = end_gain
        scaled = waveform.astype(np.float64) * gains
        if waveform.dtype == np.int16:
            return np.clip(scaled, -32768.0, 32767.0).astype(np.int16)
        return scaled.astype(waveform.dtype if waveform.dtype in (np.float32, np.float64) else np.float32)


_controller: TransmitController | None = None
_controller_lock = threading.Lock()


def get_controller() -> TransmitController:
    """Process-wide controller shared by the API router and the audio hook.

    Defaults to mode off; the router loads persisted settings into it, so
    wiring the audio hook alone can never mute anyone.
    """
    global _controller
    with _controller_lock:
        if _controller is None:
            _controller = TransmitController()
        return _controller


def apply_transmit_gate(
    waveform: np.ndarray,
    sample_rate: int,
    *,
    input_samples: np.ndarray | None = None,
    session_running: bool = True,
) -> np.ndarray:
    """One-line hook for voice_changer._convert_chunk (see router docstring)."""
    controller = get_controller()
    controller.set_session_running(session_running)
    if input_samples is not None:
        controller.observe_input(input_samples)
    return controller.process_output(waveform, sample_rate)
