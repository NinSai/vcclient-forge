"""GPU/VRAM monitor + auto device fallback policy (feature 9).

Honest per-backend usage sources (audited against ``vcclient/device/*``):

==================  ============================  ==============================
provider            total VRAM                    live used VRAM
==================  ============================  ==============================
cuda                catalog ``adapter_ram``       ``nvidia-smi`` subprocess
                                                  (memory.used/total, util);
                                                  torch only if *already*
                                                  imported (never imported
                                                  here: bundled torch is a
                                                  CPU-only offline exporter)
tensorrt_rtx        catalog ``adapter_ram``       same NVIDIA path as cuda
directml            catalog ``adapter_ram``       unavailable: ORT exposes no
                                                  per-EP memory API and the
                                                  catalog stores no DXGI LUID
                                                  to query DXGI budget info
openvino            often 0 (shared/NPU)          unavailable (same ORT limit)
webgpu              catalog ``adapter_ram``       unavailable (same ORT limit)
mlx                 catalog ``adapter_ram``       unavailable (unified memory,
                                                  no per-process GPU counter)
cpu                 system RAM (see below)        system RAM used + process RSS
==================  ============================  ==============================

ONNX Runtime itself (``get_ep_devices()`` metadata) only reports total
adapter memory at enumeration time; there is no public live-usage API, so
nothing here invents a number for the unavailable backends.

System RAM: ``psutil`` if importable (optional, not a dependency), else
stdlib only -- Windows ``GlobalMemoryStatusEx``/``GetProcessMemoryInfo``
via ctypes, Linux ``/proc/meminfo`` + ``resource`` RSS, otherwise
unavailable.

Polling is rate-limited: one probe round per ``cache_ttl_sec`` (default
2 s) no matter how often the endpoint is hit, failures included, so a
missing ``nvidia-smi`` never becomes a subprocess spawn storm.

Fallback policy: a classified OOM / device-lost / provider-unavailable
failure (or critical VRAM pressure) yields a *recommendation* by default.
Only with ``auto_fallback_enabled`` does :func:`attempt_with_fallback`
actually retry, walking DirectML (different allocator; WDDM can spill to
shared memory) then CPU (always works). Pressure alone never triggers a
retry -- a running session is never yanked off its device.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any, Literal, Protocol, TypedDict, TypeVar

from pydantic import BaseModel, Field

from vcclient.logger import logger

_GIB = 1024**3

WarningLevel = Literal["ok", "warn", "critical", "unknown"]
FailureKind = Literal["oom", "device_unavailable", "provider_unavailable", "unknown"]


class DeviceLike(Protocol):
    """Structural subset of ``device.data_types.DeviceConfig`` used here.

    Read-only properties so the pydantic ``DeviceConfig`` (Literal-typed
    provider/device_type) satisfies the protocol.
    """

    @property
    def id(self) -> int: ...
    @property
    def canonical_id(self) -> str: ...
    @property
    def provider(self) -> str: ...
    @property
    def device_index(self) -> int: ...
    @property
    def device_type(self) -> str: ...
    @property
    def name(self) -> str: ...
    @property
    def adapter_ram(self) -> int: ...
    @property
    def metadata(self) -> dict[str, Any]: ...


class _UsageBase(TypedDict):
    device_id: int
    canonical_id: str
    provider: str
    device_type: str
    name: str


class _DecisionBase(TypedDict):
    failure_kind: FailureKind
    from_device_id: int
    from_canonical_id: str


class GpuMonitorSettings(BaseModel):
    """Persisted settings; safe defaults (recommend-only fallback)."""

    auto_fallback_enabled: bool = False
    warn_percent: float = Field(default=85.0, ge=50.0, le=99.0)
    critical_percent: float = Field(default=95.0, ge=60.0, le=100.0)
    warn_headroom_bytes: int = Field(default=_GIB, ge=0)
    critical_headroom_bytes: int = Field(default=_GIB // 2, ge=0)
    cache_ttl_sec: float = Field(default=2.0, ge=0.5, le=30.0)


class DeviceUsage(BaseModel):
    device_id: int
    canonical_id: str
    provider: str
    device_type: str
    name: str
    active: bool = False
    available: bool  # live used-bytes known?
    source: str  # "nvidia-smi" | "torch" | "system-ram" | "catalog-total-only" | "unavailable"
    total_bytes: int | None = None
    used_bytes: int | None = None
    free_bytes: int | None = None
    used_percent: float | None = None
    utilization_percent: float | None = None
    warning: WarningLevel = "unknown"
    unavailable_reason: str | None = None


class SystemMemory(BaseModel):
    available: bool
    source: str
    total_bytes: int | None = None
    used_bytes: int | None = None
    used_percent: float | None = None
    process_rss_bytes: int | None = None
    unavailable_reason: str | None = None


class FallbackDecision(BaseModel):
    action: Literal["none", "recommend", "trigger"]
    failure_kind: FailureKind = "unknown"
    from_device_id: int | None = None
    from_canonical_id: str | None = None
    to_device_id: int | None = None
    to_canonical_id: str | None = None
    to_provider: str | None = None
    reason: str = ""
    notice: str = ""  # user-facing, shown by the panel until dismissed


class GpuMonitorSnapshot(BaseModel):
    sampled_at: float  # epoch seconds of the probe round
    cached: bool
    cache_age_ms: float
    devices: list[DeviceUsage]
    system_memory: SystemMemory
    warnings: list[str] = Field(default_factory=list)
    fallback_notice: FallbackDecision | None = None
    settings: GpuMonitorSettings = Field(default_factory=GpuMonitorSettings)


# --- nvidia-smi ---------------------------------------------------------------

_NVIDIA_SMI_QUERY = "index,name,memory.used,memory.total,utilization.gpu"


def parse_nvidia_smi_csv(text: str) -> dict[int, dict[str, Any]]:
    """Parse ``--query-gpu=index,name,memory.used,memory.total,utilization.gpu
    --format=csv,noheader,nounits`` output (MiB). Pure; unit-tested."""
    out: dict[int, dict[str, Any]] = {}
    for line in text.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 5:
            continue
        try:
            idx = int(parts[0])
            used = int(float(parts[2])) * 1024 * 1024
            total = int(float(parts[3])) * 1024 * 1024
        except ValueError:
            continue
        util: float | None
        try:
            util = float(parts[4])
        except ValueError:
            util = None
        out[idx] = {"name": parts[1], "used_bytes": used, "total_bytes": total, "utilization_percent": util}
    return out


def _run_nvidia_smi() -> dict[int, dict[str, Any]]:
    result = subprocess.run(
        ["nvidia-smi", f"--query-gpu={_NVIDIA_SMI_QUERY}", "--format=csv,noheader,nounits"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=2.0,
        check=True,
    )
    return parse_nvidia_smi_csv(result.stdout)


def _torch_cuda_usage() -> dict[int, dict[str, Any]]:
    """Used VRAM from torch *only if already imported* with CUDA up.

    Importing torch here would load the CPU-only exporter build (and on a
    CUDA build, initialize a CUDA context) just to draw a bar -- never do it.
    """
    torch = sys.modules.get("torch")
    if torch is None:
        return {}
    try:
        if not torch.cuda.is_available():
            return {}
        out: dict[int, dict[str, Any]] = {}
        for idx in range(torch.cuda.device_count()):
            free, total = torch.cuda.mem_get_info(idx)
            out[idx] = {
                "name": torch.cuda.get_device_name(idx),
                "used_bytes": int(total - free),
                "total_bytes": int(total),
                "utilization_percent": None,
            }
        return out
    except Exception as exc:  # monitoring must never break the app
        logger.debug("torch CUDA usage probe failed: %s", exc)
        return {}


# --- system RAM (psutil optional, else stdlib) --------------------------------


def parse_proc_meminfo(text: str) -> tuple[int | None, int | None]:
    """(total, used) bytes from /proc/meminfo; used = total - MemAvailable."""
    values: dict[str, int] = {}
    for line in text.splitlines():
        match = re.match(r"^(\w+):\s+(\d+)\s*kB", line)
        if match:
            values[match.group(1)] = int(match.group(2)) * 1024
    total = values.get("MemTotal")
    available = values.get("MemAvailable", values.get("MemFree"))
    if total is None or available is None:
        return None, None
    return total, max(0, total - available)


def _system_memory() -> SystemMemory:
    try:
        import psutil  # type: ignore[import-not-found]  # optional, not a dependency

        vm = psutil.virtual_memory()
        rss = psutil.Process(os.getpid()).memory_info().rss
        return SystemMemory(
            available=True,
            source="psutil",
            total_bytes=int(vm.total),
            used_bytes=int(vm.used),
            used_percent=round(float(vm.percent), 1),
            process_rss_bytes=int(rss),
        )
    except Exception:
        pass
    if sys.platform == "win32":
        mem = _system_memory_windows()
        if mem is not None:
            return mem
    elif sys.platform.startswith("linux"):
        try:
            with open("/proc/meminfo", encoding="utf-8") as fh:
                total, used = parse_proc_meminfo(fh.read())
        except OSError:
            total = used = None
        if total:
            return SystemMemory(
                available=True,
                source="/proc/meminfo",
                total_bytes=total,
                used_bytes=used,
                used_percent=round(100.0 * (used or 0) / total, 1),
                process_rss_bytes=_process_rss_unix(),
            )
    return SystemMemory(
        available=False,
        source="unavailable",
        unavailable_reason="No psutil and no stdlib RAM probe for this platform.",
        process_rss_bytes=_process_rss_unix(),
    )


def _process_rss_unix() -> int | None:
    try:
        import resource

        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # Linux reports KiB, macOS reports bytes.
        return int(rss if sys.platform == "darwin" else rss * 1024)
    except Exception:
        return None


def _system_memory_windows() -> SystemMemory | None:
    try:
        import ctypes
        from ctypes import wintypes

        class MemoryStatusEx(ctypes.Structure):
            _fields_ = [
                ("dwLength", wintypes.DWORD),
                ("dwMemoryLoad", wintypes.DWORD),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = MemoryStatusEx()
        status.dwLength = ctypes.sizeof(MemoryStatusEx)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):  # type: ignore[attr-defined]
            return None
        total = int(status.ullTotalPhys)
        used = total - int(status.ullAvailPhys)
        rss: int | None = None
        try:

            class ProcessMemoryCounters(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            counters = ProcessMemoryCounters()
            counters.cb = ctypes.sizeof(ProcessMemoryCounters)
            handle = ctypes.windll.kernel32.GetCurrentProcess()  # type: ignore[attr-defined]
            if ctypes.windll.psapi.GetProcessMemoryInfo(  # type: ignore[attr-defined]
                handle, ctypes.byref(counters), counters.cb
            ):
                rss = int(counters.WorkingSetSize)
        except Exception:
            rss = None
        return SystemMemory(
            available=True,
            source="GlobalMemoryStatusEx",
            total_bytes=total,
            used_bytes=used,
            used_percent=round(100.0 * used / total, 1) if total else None,
            process_rss_bytes=rss,
        )
    except Exception as exc:
        logger.debug("Windows RAM probe failed: %s", exc)
        return None


# --- warning classification ---------------------------------------------------


def warning_level(used_bytes: int | None, total_bytes: int | None, settings: GpuMonitorSettings) -> WarningLevel:
    if used_bytes is None or not total_bytes:
        return "unknown"
    percent = 100.0 * used_bytes / total_bytes
    headroom = total_bytes - used_bytes
    if percent >= settings.critical_percent or headroom < settings.critical_headroom_bytes:
        return "critical"
    if percent >= settings.warn_percent or headroom < settings.warn_headroom_bytes:
        return "warn"
    return "ok"


_UNAVAILABLE_REASONS = {
    "directml": "DirectML: ONNX Runtime exposes no live VRAM usage API (total only).",
    "openvino": "OpenVINO: ONNX Runtime exposes no live memory usage API for GPU/NPU.",
    "webgpu": "WebGPU: ONNX Runtime exposes no live VRAM usage API (total only).",
    "mlx": "MLX: unified memory; no per-process GPU usage counter.",
}


class GpuMonitor:
    """Cached, rate-limited probe round over the device catalog.

    Probe callables are injectable for tests; defaults hit the real system.
    """

    def __init__(
        self,
        *,
        nvidia_smi: Callable[[], dict[int, dict[str, Any]]] | None = None,
        torch_probe: Callable[[], dict[int, dict[str, Any]]] | None = None,
        ram_probe: Callable[[], SystemMemory] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._nvidia_smi = nvidia_smi or _run_nvidia_smi
        self._torch_probe = torch_probe or _torch_cuda_usage
        self._ram_probe = ram_probe or _system_memory
        self._clock = clock
        self._lock = threading.Lock()
        self.settings = GpuMonitorSettings()
        self._cache: GpuMonitorSnapshot | None = None
        self._cache_at = 0.0
        self._cache_key: tuple[tuple[str, ...], int | None] | None = None
        self._notice: FallbackDecision | None = None

    def apply_settings(self, settings: GpuMonitorSettings) -> None:
        with self._lock:
            self.settings = settings
            self._cache = None  # thresholds/TTL changed; re-probe next poll

    def record_notice(self, decision: FallbackDecision) -> None:
        with self._lock:
            self._notice = decision
            if self._cache is not None:
                self._cache = self._cache.model_copy(update={"fallback_notice": decision})

    def dismiss_notice(self) -> None:
        with self._lock:
            self._notice = None
            if self._cache is not None:
                self._cache = self._cache.model_copy(update={"fallback_notice": None})

    def snapshot(
        self,
        catalog: Sequence[DeviceLike],
        *,
        active_device_id: int | None = None,
        force: bool = False,
    ) -> GpuMonitorSnapshot:
        key = (tuple(d.canonical_id for d in catalog), active_device_id)
        with self._lock:
            now = self._clock()
            if (
                not force
                and self._cache is not None
                and self._cache_key == key
                and now - self._cache_at < self.settings.cache_ttl_sec
            ):
                return self._cache.model_copy(
                    update={"cached": True, "cache_age_ms": round((now - self._cache_at) * 1000.0, 1)}
                )
            snap = self._probe(catalog, active_device_id)
            self._cache = snap
            self._cache_at = now
            self._cache_key = key
            return snap

    def _probe(self, catalog: Sequence[DeviceLike], active_device_id: int | None) -> GpuMonitorSnapshot:
        settings = self.settings
        needs_nvidia = any(d.provider in ("cuda", "tensorrt_rtx") for d in catalog)
        nvidia: dict[int, dict[str, Any]] = {}
        nvidia_error: str | None = None
        nvidia_source = "nvidia-smi"
        if needs_nvidia:
            try:
                nvidia = self._nvidia_smi()
            except Exception as exc:
                nvidia_error = f"nvidia-smi unavailable ({type(exc).__name__})"
            if not nvidia:
                torch_usage = self._torch_probe()
                if torch_usage:
                    nvidia, nvidia_source, nvidia_error = torch_usage, "torch", None
        ram = self._ram_probe()

        devices: list[DeviceUsage] = []
        warnings: list[str] = []
        for dev in catalog:
            usage = self._device_usage(dev, nvidia, nvidia_source, nvidia_error, ram, settings)
            usage.active = active_device_id is not None and dev.id == active_device_id
            devices.append(usage)
            if usage.warning in ("warn", "critical") and usage.used_percent is not None:
                warnings.append(
                    f"{dev.name or dev.canonical_id}: {usage.used_percent:.0f}% memory used "
                    f"({usage.warning}) -- risk of out-of-memory; consider DirectML/CPU fallback."
                )
        return GpuMonitorSnapshot(
            sampled_at=time.time(),
            cached=False,
            cache_age_ms=0.0,
            devices=devices,
            system_memory=ram,
            warnings=warnings,
            fallback_notice=self._notice,
            settings=settings,
        )

    def _device_usage(
        self,
        dev: DeviceLike,
        nvidia: dict[int, dict[str, Any]],
        nvidia_source: str,
        nvidia_error: str | None,
        ram: SystemMemory,
        settings: GpuMonitorSettings,
    ) -> DeviceUsage:
        base: _UsageBase = dict(
            device_id=dev.id,
            canonical_id=dev.canonical_id,
            provider=dev.provider,
            device_type=dev.device_type,
            name=dev.name or dev.canonical_id,
        )
        if dev.provider == "cpu" or dev.device_type == "CPU":
            if ram.available:
                return DeviceUsage(
                    **base,
                    available=True,
                    source="system-ram",
                    total_bytes=ram.total_bytes,
                    used_bytes=ram.used_bytes,
                    free_bytes=(ram.total_bytes - ram.used_bytes)
                    if ram.total_bytes is not None and ram.used_bytes is not None
                    else None,
                    used_percent=ram.used_percent,
                    warning=warning_level(ram.used_bytes, ram.total_bytes, settings),
                )
            return DeviceUsage(**base, available=False, source="unavailable", unavailable_reason=ram.unavailable_reason)
        if dev.provider in ("cuda", "tensorrt_rtx"):
            # device_index is the CUDA ordinal for cuda; tensorrt_rtx catalog
            # entries are built in EP-device order, matching nvidia-smi index
            # on single-GPU Windows machines (the supported target).
            entry = nvidia.get(dev.device_index)
            if entry is not None:
                used, total = int(entry["used_bytes"]), int(entry["total_bytes"])
                return DeviceUsage(
                    **base,
                    available=True,
                    source=nvidia_source,
                    total_bytes=total,
                    used_bytes=used,
                    free_bytes=max(0, total - used),
                    used_percent=round(100.0 * used / total, 1) if total else None,
                    utilization_percent=entry.get("utilization_percent"),
                    warning=warning_level(used, total, settings),
                )
            return DeviceUsage(
                **base,
                available=False,
                source="catalog-total-only" if dev.adapter_ram else "unavailable",
                total_bytes=dev.adapter_ram or None,
                unavailable_reason=(
                    f"{nvidia_error or 'nvidia-smi returned no matching GPU'}; "
                    "live VRAM usage unknown (total from catalog)."
                ),
            )
        reason = _UNAVAILABLE_REASONS.get(dev.provider, f"{dev.provider}: no live memory usage source.")
        return DeviceUsage(
            **base,
            available=False,
            source="catalog-total-only" if dev.adapter_ram else "unavailable",
            total_bytes=dev.adapter_ram or None,
            unavailable_reason=reason + ("" if dev.adapter_ram else " Total also unknown (shared/unified memory)."),
        )


# --- failure classification + fallback policy ---------------------------------

_OOM_PATTERNS = (
    "out of memory",
    "outofmemory",
    "cudaerrormemoryallocation",
    "failed to allocate memory",
    "memory allocation failed",
    "bad_alloc",
    "e_outofmemory",
    "0x8007000e",  # E_OUTOFMEMORY (DirectML/DXGI)
    "not enough memory",
    "insufficient memory",
    "cublas_status_alloc_failed",
    "cudnn_status_alloc_failed",
)
_DEVICE_PATTERNS = (
    "device lost",
    "device removed",
    "dxgi_error_device_removed",
    "dxgi_error_device_reset",
    "0x887a0005",
    "0x887a0007",
    "no cuda-capable device",
    "no device found",
    "cudaerrornodevice",
    "invalid device ordinal",
)
_PROVIDER_PATTERNS = (
    "execution provider not available",
    "provider not available",
    "failed to load shared library",
    "ep not available",
    "not a registered execution provider",
)


def classify_failure(error: BaseException | str) -> FailureKind:
    text = str(error).lower()
    if any(p in text for p in _OOM_PATTERNS):
        return "oom"
    if any(p in text for p in _DEVICE_PATTERNS):
        return "device_unavailable"
    if any(p in text for p in _PROVIDER_PATTERNS):
        return "provider_unavailable"
    return "unknown"


def _fallback_candidates(current: DeviceLike, catalog: Sequence[DeviceLike], tried: set[str]) -> list[DeviceLike]:
    """DirectML first (unless already on it), then CPU. Spec order."""
    candidates: list[DeviceLike] = []
    if current.provider != "directml":
        dml = [d for d in catalog if d.provider == "directml" and d.canonical_id not in tried]
        # Prefer a discrete adapter when the catalog knows.
        dml.sort(key=lambda d: 0 if (d.metadata or {}).get("discrete") else 1)
        candidates.extend(dml[:1])
    candidates.extend(d for d in catalog if d.provider == "cpu" and d.canonical_id not in tried)
    return [d for d in candidates if d.canonical_id != current.canonical_id]


def recommend_fallback(
    current: DeviceLike,
    catalog: Sequence[DeviceLike],
    *,
    failure: BaseException | str | None = None,
    snapshot: GpuMonitorSnapshot | None = None,
    settings: GpuMonitorSettings | None = None,
    tried_canonical_ids: set[str] | None = None,
) -> FallbackDecision:
    """Decide recommend/trigger/none. Pressure-only never triggers."""
    settings = settings or GpuMonitorSettings()
    tried = set(tried_canonical_ids or ()) | {current.canonical_id}
    kind: FailureKind = classify_failure(failure) if failure is not None else "unknown"
    pressure = False
    if snapshot is not None:
        pressure = any(d.canonical_id == current.canonical_id and d.warning == "critical" for d in snapshot.devices)
    base: _DecisionBase = dict(
        failure_kind=kind,
        from_device_id=current.id,
        from_canonical_id=current.canonical_id,
    )
    if current.provider == "cpu":
        return FallbackDecision(action="none", reason="Already on CPU; no further fallback.", **base)
    if failure is not None and kind == "unknown":
        return FallbackDecision(
            action="none",
            reason="Failure is not a recognized OOM/device/provider error; not masking it with a fallback.",
            **base,
        )
    if failure is None and not pressure:
        return FallbackDecision(action="none", reason="No failure and no critical memory pressure.", **base)
    candidates = _fallback_candidates(current, catalog, tried)
    if not candidates:
        return FallbackDecision(action="none", reason="No untried DirectML/CPU device in catalog.", **base)
    target = candidates[0]
    trigger = failure is not None and settings.auto_fallback_enabled
    cause = (
        {
            "oom": "ran out of GPU memory",
            "device_unavailable": "device became unavailable",
            "provider_unavailable": "execution provider unavailable",
        }.get(kind, "failed")
        if failure is not None
        else "is critically low on memory"
    )
    verb = "Falling back" if trigger else "Recommended fallback"
    notice = f"{current.name or current.canonical_id} {cause}. {verb} to {target.name or target.canonical_id}." + (
        "" if trigger or failure is None else " Enable auto-fallback or switch device manually."
    )
    return FallbackDecision(
        action="trigger" if trigger else "recommend",
        to_device_id=target.id,
        to_canonical_id=target.canonical_id,
        to_provider=target.provider,
        reason=f"{kind if failure is not None else 'critical_pressure'} on {current.canonical_id}",
        notice=notice,
        **base,
    )


T = TypeVar("T")


def attempt_with_fallback(
    attempt: Callable[[DeviceLike], T],
    current: DeviceLike,
    catalog: Sequence[DeviceLike],
    *,
    settings: GpuMonitorSettings | None = None,
    monitor: GpuMonitor | None = None,
) -> tuple[T, DeviceLike, FallbackDecision | None]:
    """Run ``attempt(device)``; on classified failure walk the fallback chain.

    Returns ``(result, device_used, last_decision)``. With auto-fallback off
    (default) the original exception is re-raised after recording a
    recommendation notice on the monitor (panel-visible). With it on, each
    candidate is tried once; if every candidate fails, the *last* exception
    propagates. Unknown failures are never retried/masked.
    """
    settings = settings or (monitor.settings if monitor is not None else GpuMonitorSettings())
    tried: set[str] = set()
    device = current
    last_decision: FallbackDecision | None = None
    while True:
        tried.add(device.canonical_id)
        try:
            return attempt(device), device, last_decision
        except Exception as exc:
            decision = recommend_fallback(device, catalog, failure=exc, settings=settings, tried_canonical_ids=tried)
            last_decision = decision
            if decision.action != "trigger" or decision.to_canonical_id is None:
                if decision.action == "recommend" and monitor is not None:
                    monitor.record_notice(decision)
                raise
            target = next(d for d in catalog if d.canonical_id == decision.to_canonical_id)
            logger.warning("Device fallback: %s -> %s (%s)", device.canonical_id, target.canonical_id, decision.reason)
            if monitor is not None:
                monitor.record_notice(decision)
            device = target


_monitor: GpuMonitor | None = None
_monitor_lock = threading.Lock()


def get_gpu_monitor() -> GpuMonitor:
    global _monitor
    with _monitor_lock:
        if _monitor is None:
            _monitor = GpuMonitor()
        return _monitor
