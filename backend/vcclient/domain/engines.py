"""Phase 4: engine registry/port, device-loss & supervision policies,
settings export/import, plugin discovery, local telemetry aggregation.

Honesty notes:
- Only the RVC engine converts audio today. Beatrice/Seed-VC slots validate
  user-supplied ONNX graphs; they never fake conversion.
- VST3/CLAP support is discovery/metadata only; plugin binaries are never loaded.
- Telemetry is local aggregation/export only; nothing is sent over the network.
"""

from __future__ import annotations

import os
import statistics
import time
from pathlib import Path
from typing import Literal, Protocol

from pydantic import BaseModel, Field

# --- ConversionEngine port ---------------------------------------------------


class EngineCapabilities(BaseModel):
    pitch_shift: bool = False
    formant_shift: bool = False
    index_search: bool = False
    input_pitch_shift: bool = False
    zero_shot_reference: bool = False
    declared_latency_ms: float = 0.0
    sample_rates: list[int] = Field(default_factory=list)


class EngineInfo(BaseModel):
    id: str
    name: str
    kind: Literal["builtin", "optional_onnx_slot"]
    status: Literal["available", "weights_required", "unsupported_graph", "unavailable"]
    detail: str
    capabilities: EngineCapabilities
    backends: list[str] = Field(default_factory=list)


class ConversionEngine(Protocol):
    """Port every conversion engine implements; RVC is the live adapter."""

    info: EngineInfo

    def validate(self) -> EngineInfo: ...


def engine_registry(backends: list[str] | None = None) -> list[EngineInfo]:
    """Static registry; `backends` = compute providers present on this machine."""
    backends = backends or ["cpu"]
    return [
        EngineInfo(
            id="rvc",
            name="RVC (built-in ONNX pipeline)",
            kind="builtin",
            status="available",
            detail="Live engine: ContentVec/HuBERT + RMVPE/FCPE + RVC synth.",
            capabilities=EngineCapabilities(
                pitch_shift=True,
                formant_shift=True,
                index_search=True,
                input_pitch_shift=True,
                sample_rates=[32000, 40000, 48000],
            ),
            backends=backends,
        ),
        EngineInfo(
            id="beatrice",
            name="Beatrice-style ONNX slot",
            kind="optional_onnx_slot",
            status="weights_required",
            detail="Optional plugin slot. Supply a Beatrice-compatible ONNX graph to validate; "
            "conversion is not wired until a real graph passes validation.",
            capabilities=EngineCapabilities(pitch_shift=True, formant_shift=True, sample_rates=[24000, 48000]),
            backends=backends,
        ),
        EngineInfo(
            id="seed_vc",
            name="Seed-VC-style zero-shot ONNX slot",
            kind="optional_onnx_slot",
            status="weights_required",
            detail="Optional plugin slot. Supply a Seed-VC-compatible ONNX graph + reference audio; "
            "conversion is not wired until a real graph passes validation.",
            capabilities=EngineCapabilities(zero_shot_reference=True, sample_rates=[22050, 44100]),
            backends=backends,
        ),
    ]


def validate_onnx_slot(engine_id: str, path: str | Path) -> EngineInfo:
    """Validate a user-supplied ONNX graph for an optional engine slot.

    Checks existence/extension and, when onnxruntime is importable, that the
    graph loads and exposes at least one float audio-like input and output.
    Never runs inference and never claims conversion works.
    """
    base = next((e for e in engine_registry() if e.id == engine_id), None)
    if base is None:
        raise ValueError(f"Unknown engine slot: {engine_id}")
    if base.kind == "builtin":
        return base
    p = Path(path)
    if not p.is_file():
        return base.model_copy(update={"status": "weights_required", "detail": f"Weights file not found: {p}"})
    if p.suffix.lower() != ".onnx":
        return base.model_copy(update={"status": "unsupported_graph", "detail": "Expected a .onnx graph file."})
    try:
        import onnxruntime as ort  # local import: optional at validation time
    except Exception:
        return base.model_copy(
            update={"detail": "ONNX file present; onnxruntime unavailable here, graph not inspected."}
        )
    try:
        session = ort.InferenceSession(str(p), providers=["CPUExecutionProvider"])
        inputs = [(i.name, i.type) for i in session.get_inputs()]
        outputs = [(o.name, o.type) for o in session.get_outputs()]
    except Exception as exc:
        return base.model_copy(update={"status": "unsupported_graph", "detail": f"Graph failed to load: {exc}"})
    float_in = [n for n, t in inputs if "float" in t]
    float_out = [n for n, t in outputs if "float" in t]
    if not float_in or not float_out:
        return base.model_copy(
            update={
                "status": "unsupported_graph",
                "detail": f"Graph needs float audio input/output; inputs={inputs} outputs={outputs}",
            }
        )
    return base.model_copy(
        update={
            "status": "weights_required",
            "detail": f"Graph loads (inputs={float_in}, outputs={float_out}) but {base.name} "
            "inference wiring is not implemented yet; no conversion will be faked.",
        }
    )


# --- Device-loss recovery policy ---------------------------------------------


class DeviceLossDecision(BaseModel):
    action: Literal["ok", "fallback_default", "stop"]
    lost_roles: list[str] = Field(default_factory=list)
    detail: str = ""


def device_loss_decision(
    *,
    running: bool,
    enabled: bool,
    wanted: dict[str, int],
    input_indices: set[int],
    output_indices: set[int],
) -> DeviceLossDecision:
    """Pure policy: wanted role->device index (-1 = system default, always ok)."""
    if not running or not enabled:
        return DeviceLossDecision(action="ok", detail="recovery disabled or not running")
    lost = []
    for role, index in wanted.items():
        if index < 0:
            continue
        catalog = input_indices if role == "input" else output_indices
        if catalog and index not in catalog:
            lost.append(role)
    if not lost:
        return DeviceLossDecision(action="ok")
    # Input loss can fall back to the default mic; output+monitor loss too.
    return DeviceLossDecision(
        action="fallback_default",
        lost_roles=lost,
        detail=f"Device(s) disappeared for: {', '.join(lost)}; falling back to system default.",
    )


# --- Supervision policy (out-of-process worker scaffolding) -------------------


class SupervisionPolicy(BaseModel):
    """Heartbeat/restart policy for a future out-of-process conversion worker.

    Full process isolation is deferred: the audio callbacks, PortAudio device
    thread affinity (AGENTS.md) and ONNX sessions are in-process today, and
    splitting them risks destabilising the hot path. This policy is the tested
    contract a worker supervisor will use.
    """

    heartbeat_timeout_sec: float = 5.0
    max_restarts: int = 3
    window_sec: float = 300.0
    backoff_sec: float = 2.0

    def decide(
        self, *, last_heartbeat: float, now: float, restart_times: list[float]
    ) -> Literal["ok", "restart", "give_up"]:
        if now - last_heartbeat <= self.heartbeat_timeout_sec:
            return "ok"
        recent = [t for t in restart_times if now - t <= self.window_sec]
        return "restart" if len(recent) < self.max_restarts else "give_up"

    def next_backoff(self, restart_count: int) -> float:
        return min(self.backoff_sec * (2 ** max(restart_count, 0)), 30.0)


# --- Settings export / import -------------------------------------------------

EXPORT_SCHEMA_VERSION = 1
EXPORT_KEYS = ("scenes", "hotkey_bindings", "obs", "model_meta", "output_effects", "adaptive_quality")


def build_export(settings: dict, *, app_version: str = "") -> dict:
    """Export portable settings. OBS password is never included (separate file)."""
    payload = {key: settings.get(key) for key in EXPORT_KEYS}
    if isinstance(payload.get("obs"), dict):
        payload["obs"] = {k: v for k, v in payload["obs"].items() if "password" not in k.lower()}
    return {
        "schema_version": EXPORT_SCHEMA_VERSION,
        "app": "vcclient-forge",
        "app_version": app_version,
        "exported_at": int(time.time()),
        "settings": payload,
    }


def _migrate(payload: dict) -> dict:
    version = payload.get("schema_version")
    if version == EXPORT_SCHEMA_VERSION:
        return payload
    if version in (None, 0):  # pre-versioning exports: bare settings dict
        settings = payload.get("settings", payload)
        return {"schema_version": EXPORT_SCHEMA_VERSION, "settings": settings}
    raise ValueError(f"Unsupported export schema_version: {version!r} (this build supports <= {EXPORT_SCHEMA_VERSION})")


def plan_import(payload: dict, current: dict) -> dict:
    """Validate + dry-run diff. Raises ValueError on bad payload; applies nothing."""
    if not isinstance(payload, dict):
        raise ValueError("Import payload must be a JSON object.")
    migrated = _migrate(payload)
    incoming = migrated.get("settings")
    if not isinstance(incoming, dict):
        raise ValueError("Import payload has no settings object.")
    unknown = sorted(set(incoming) - set(EXPORT_KEYS))
    changes = []
    for key in EXPORT_KEYS:
        if key in incoming and incoming[key] != current.get(key):
            changes.append(key)
    return {
        "schema_version": migrated["schema_version"],
        "changes": changes,
        "unknown_keys_ignored": unknown,
        "scene_count": len(incoming.get("scenes") or []),
        "settings": {key: incoming[key] for key in EXPORT_KEYS if key in incoming},
    }


# --- VST3 / CLAP discovery (metadata only, never loads binaries) --------------


class PluginInfo(BaseModel):
    name: str
    format: Literal["vst3", "clap"]
    path: str
    vendor: str | None = None


def default_plugin_dirs() -> list[Path]:
    dirs = []
    for env in ("COMMONPROGRAMFILES", "PROGRAMFILES"):
        root = os.environ.get(env)
        if root:
            dirs += [Path(root) / "VST3", Path(root) / "Common Files" / "VST3", Path(root) / "Common Files" / "CLAP"]
    local = os.environ.get("LOCALAPPDATA")
    if local:  # per-user VST3 folder (pack installer target, no admin)
        dirs.append(Path(local) / "Programs" / "Common" / "VST3")
    home = Path.home()
    dirs += [home / ".vst3", home / ".clap"]
    return dirs


def discover_plugins(dirs: list[Path] | None = None, *, limit: int = 500) -> list[PluginInfo]:
    """Scan for .vst3/.clap bundles by name only. Binaries are never loaded."""
    found: list[PluginInfo] = []
    seen_paths: set[str] = set()
    seen_dirs: set[str] = set()
    for root in dirs if dirs is not None else default_plugin_dirs():
        # Overlapping roots are normal on Windows (COMMONPROGRAMFILES and
        # PROGRAMFILES both resolve into "Program Files\Common Files"),
        # which previously produced duplicate plugin entries.
        dir_key = str(root).replace("\\", "/").rstrip("/").lower()
        if dir_key in seen_dirs or not root.is_dir():
            continue
        seen_dirs.add(dir_key)
        for entry in sorted(root.rglob("*")):
            suffix = entry.suffix.lower()
            if suffix not in (".vst3", ".clap"):
                continue
            # Skip binaries inside a .vst3 bundle directory; the bundle
            # itself is the plugin entry.
            if any(part.lower().endswith(".vst3") for part in entry.parts[:-1]):
                continue
            path_key = str(entry).replace("\\", "/").lower()
            if path_key in seen_paths:
                continue
            seen_paths.add(path_key)
            # Vendor = parent folder when nested one level (common VST3 layout).
            vendor = entry.parent.name if entry.parent != root else None
            found.append(
                PluginInfo(
                    name=entry.stem, format="vst3" if suffix == ".vst3" else "clap", path=str(entry), vendor=vendor
                )
            )
            if len(found) >= limit:
                return found
    return found


# --- Local telemetry aggregation (no network) ---------------------------------


def aggregate_telemetry(conversion_times_ms: list[float], *, backend: str, chunk_sec: float) -> dict:
    times = [t for t in conversion_times_ms if t >= 0]
    if not times:
        return {"backend": backend, "chunk_sec": chunk_sec, "samples": 0}
    ordered = sorted(times)

    def pct(q: float) -> float:
        return round(ordered[min(len(ordered) - 1, int(q * len(ordered)))], 2)

    return {
        "backend": backend,
        "chunk_sec": chunk_sec,
        "samples": len(times),
        "conversion_ms_mean": round(statistics.fmean(times), 2),
        "conversion_ms_p50": pct(0.50),
        "conversion_ms_p99": pct(0.99),
        "generated_at": int(time.time()),
        "note": "Local aggregate only; no audio, no identifiers, nothing sent.",
    }
