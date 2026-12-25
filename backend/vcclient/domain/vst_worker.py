"""VST3 worker process: the ONLY module that imports pedalboard / loads
plugin binaries. Spawned by ``vst_host.VstHost``; speaks framed
JSON+float32 over stdin/stdout (see vst_host.write_frame). Stdout is the
wire — never print here. If a plugin crashes/hangs, this process dies or
is killed and the host bypasses; conversion in the main process is safe.

Fake mode (tests only, env VC_VST_FAKE=1): ``fake://gain`` is a gain
plugin with real parameters, ``fake://crash`` dies mid-process,
``fake://hang`` never replies to process, ``fake://load-crash`` dies on
load. Without the env var, fake:// paths are rejected like any bad path.
"""

from __future__ import annotations

import os
import sys
import time

import numpy as np

from vcclient.domain.vst_host import FAKE_ENV, read_frame, write_frame


class _FakeGain:
    """Pedalboard-shaped fake: parameters dict + setattr + __call__."""

    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.gain_db = 0.0
        self.bypass = False
        self.parameters = {"gain_db": _FakeParam("gain_db", -24.0, 24.0, 0.0), "bypass": _FakeParam("bypass")}

    def __call__(self, audio: np.ndarray, sample_rate: int = 48000, buffer_size: int = 512, reset: bool = True):
        if self.mode == "crash":
            os._exit(3)
        if self.mode == "hang":
            time.sleep(60)
        if self.bypass:
            return audio
        return (audio * float(10.0 ** (self.gain_db / 20.0))).astype(np.float32)


class _FakeParam:
    def __init__(self, name: str, lo: float | None = None, hi: float | None = None, default=None) -> None:
        self.name, self.min_value, self.max_value, self.default_value = name, lo, hi, default
        self.valid_values: list[str] = []
        self.label = "dB" if name == "gain_db" else None


def _describe_params(plugin) -> list[dict]:
    """Defensive introspection: pedalboard parameter attributes vary by type."""
    out = []
    for name, param in getattr(plugin, "parameters", {}).items():
        value = getattr(plugin, name, None)
        if not isinstance(value, (int, float, bool, str)):
            value = str(value) if value is not None else None
        valid = getattr(param, "valid_values", None) or []
        out.append(
            {
                "name": name,
                "value": value,
                "min_value": getattr(param, "min_value", None),
                "max_value": getattr(param, "max_value", None),
                "default_value": getattr(param, "default_value", None)
                if isinstance(getattr(param, "default_value", None), (int, float, bool, str))
                else None,
                "valid_values": [str(v) for v in valid],
                "label": getattr(param, "label", None),
            }
        )
    return out


def _load(path: str):
    if os.environ.get(FAKE_ENV) == "1" and path.startswith("fake://"):
        mode = path.removeprefix("fake://")
        if mode == "load-crash":
            os._exit(4)
        if mode not in ("gain", "crash", "hang"):
            raise ValueError(f"unknown fake plugin: {path}")
        return _FakeGain(mode)
    from pedalboard import load_plugin  # worker-only import, by design

    errors = []
    for candidate, plugin_name in _load_candidates(path):
        try:
            return load_plugin(candidate, plugin_name=plugin_name, initialization_timeout=20.0)
        except Exception as exc:
            errors.append(f"{candidate}: {type(exc).__name__}: {exc}")
    raise ImportError("all load attempts failed -> " + " | ".join(errors))


def _load_candidates(path: str) -> list[tuple[str, str | None]]:
    """Paths to try, best first.

    A .vst3 bundle is a directory whose real binary lives at
    Contents/<arch>-win/<Name>.vst3 (Windows), Contents/<arch>-linux/
    (Linux) or Contents/MacOS/ (macOS). Pedalboard/JUCE normally scans
    the bundle directory, but in the frozen Windows build that scan
    fails for every plugin ("unsupported plugin format or scan
    failure"), so fall back to loading the inner binary directly, and
    pass plugin_name for multi-plugin bundles. Single-file .vst3
    plugins (a DLL with .vst3 extension) load as-is.
    """
    from pathlib import Path

    bundle = Path(path)
    stem = bundle.stem
    candidates: list[tuple[str, str | None]] = [(path, None), (path, stem)]
    if bundle.is_dir():
        contents = bundle / "Contents"
        inners: list[Path] = []
        if contents.is_dir():
            for arch_dir in sorted(contents.iterdir()):
                if arch_dir.is_dir():
                    inners.extend(sorted(arch_dir.glob("*.vst3")))
                    inners.extend(sorted(arch_dir.glob("*.dll")))
        # Prefer the binary matching the bundle name.
        inners.sort(key=lambda p: (p.stem.lower() != stem.lower(), str(p).lower()))
        for inner in inners:
            candidates.append((str(inner), None))
            candidates.append((str(inner), stem))
    seen: set[tuple[str, str | None]] = set()
    unique = []
    for cand in candidates:
        if cand not in seen:
            seen.add(cand)
            unique.append(cand)
    return unique


def main() -> None:
    stdin, stdout = sys.stdin.buffer, sys.stdout.buffer
    plugin = None
    while True:
        frame = read_frame(stdin)
        if frame is None:
            return
        header, payload = frame
        op = header.get("op")
        try:
            if op == "shutdown":
                write_frame(stdout, {"ok": True})
                return
            if op == "load":
                plugin = _load(header["path"])
                write_frame(stdout, {"ok": True, "params": _describe_params(plugin)})
            elif op == "set_param":
                if plugin is None:
                    raise ValueError("no plugin loaded")
                if header["name"] not in getattr(plugin, "parameters", {}):
                    raise ValueError(f"unknown parameter: {header['name']}")
                setattr(plugin, header["name"], header["value"])
                write_frame(stdout, {"ok": True, "params": _describe_params(plugin)})
            elif op == "process":
                if plugin is None:
                    raise ValueError("no plugin loaded")
                frames, channels = int(header["frames"]), int(header["channels"])
                block = np.frombuffer(payload, dtype=np.float32).reshape(frames, channels)
                # Pedalboard wants (channels, frames); reset=False keeps
                # plugin state (reverb tails etc.) across streaming blocks.
                audio = np.ascontiguousarray(block.T)
                try:
                    out = plugin(audio, sample_rate=int(header["sample_rate"]), buffer_size=frames, reset=False)
                except TypeError:
                    out = plugin(audio, sample_rate=int(header["sample_rate"]))
                out = np.asarray(out, dtype=np.float32)
                if out.shape != audio.shape:  # plugin changed channel count: fold to requested shape
                    fixed = np.zeros_like(audio)
                    rows, cols = min(out.shape[0], channels), min(out.shape[1], frames)
                    fixed[:rows, :cols] = out[:rows, :cols]
                    out = fixed
                write_frame(stdout, {"ok": True}, np.ascontiguousarray(out.T).tobytes())
            else:
                write_frame(stdout, {"ok": False, "error": f"unknown op: {op}"})
        except Exception as exc:  # plugin raised: report, stay alive for unload
            write_frame(stdout, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})


if __name__ == "__main__":
    main()
