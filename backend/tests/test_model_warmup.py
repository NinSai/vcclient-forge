"""Features 3+6: model warm-up (background preload, VRAM guard, cancel on
switch, Start reuse via pipeline cache) and Windows audio thread priority
(MMCSS "Pro Audio" + SetThreadPriority, opt-in, fail-safe, no-op elsewhere).

All hardware/model loading is mocked.
"""

from __future__ import annotations

import ctypes
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from vcclient import process_priority
from vcclient.device.data_types import DeviceConfig
from vcclient.domain.gpu_monitor import DeviceUsage, GpuMonitorSnapshot, SystemMemory
from vcclient.domain.model_warmup import (
    WarmupAudioSettings,
    apply_warmup_audio_settings,
    assess_warmup_memory,
    estimate_warmup_bytes,
    get_warmup_audio_settings,
)
from vcclient.server.vcserver_rest_api_warmup import RestAPIWarmup
from vcclient.voice_changer.data_types.slot_manager_data_types import RVCSlotInfo
from vcclient.voice_changer.session_manager import session_manager as sm
from vcclient.voice_changer.settings_manager.settings_manager import UserSettings
from vcclient.voice_changer.voice_change_manager.voice_changer import VoiceChanger

GIB = 1024**3


@pytest.fixture(autouse=True)
def _reset_warmup_state():
    apply_warmup_audio_settings(WarmupAudioSettings())
    sm.reset_session_state()
    vc = VoiceChanger.peek_instance()
    if vc is not None:
        vc.vc_pipeline = None
    yield
    sm.reset_session_state()
    vc = VoiceChanger.peek_instance()
    if vc is not None:
        vc.vc_pipeline = None
    apply_warmup_audio_settings(WarmupAudioSettings())
    process_priority.release_boosted_audio_threads()


def _slot(model_id: str) -> RVCSlotInfo:
    return RVCSlotInfo(name=model_id, chunk_sec=0.5, pitch_estimator="rmvpe")


def _catalog() -> list[DeviceConfig]:
    return [
        DeviceConfig(id=0, canonical_id="cpu", provider="cpu", device_type="CPU", name="CPU"),
        DeviceConfig(id=1, canonical_id="cuda:0", provider="cuda", name="[CUDA] RTX", adapter_ram=12 * GIB),
    ]


class _FakePipeline:
    def __init__(self, name: str) -> None:
        self.name = name
        self.device = SimpleNamespace(provider="cuda")

    def reset_buffers(self) -> None:
        pass


def _install_fakes(monkeypatch: pytest.MonkeyPatch, *, free_bytes: int | None, loader) -> list[str]:
    """Wire session_manager to fake catalog/slot/settings/monitor/loader."""
    loads: list[str] = []

    def fake_get_pipeline(slot_info, *, device=None, extra_frame_sec=None, snapshot_getter=None):
        loads.append(slot_info.name)
        return loader(slot_info.name)

    monkeypatch.setattr(sm, "get_device_catalog", _catalog)
    monkeypatch.setattr(sm, "get_slot_info_by_model_id", lambda model_id: _slot(model_id))
    monkeypatch.setattr(sm.PipelineManager, "get_pipeline", staticmethod(fake_get_pipeline))
    monkeypatch.setattr(
        "vcclient.voice_changer.settings_manager.get_settings",
        lambda: (UserSettings(model_id="voice-a", compute_device_id=1), "etag"),
    )

    def fake_monitor():
        usage = DeviceUsage(
            device_id=1,
            canonical_id="cuda:0",
            provider="cuda",
            device_type="GPU",
            name="RTX",
            available=free_bytes is not None,
            source="fake",
            total_bytes=12 * GIB,
            free_bytes=free_bytes,
            used_bytes=(12 * GIB - free_bytes) if free_bytes is not None else None,
        )
        snapshot = GpuMonitorSnapshot(
            sampled_at=time.time(),
            cached=False,
            cache_age_ms=0.0,
            devices=[usage],
            system_memory=SystemMemory(available=True, source="fake", total_bytes=32 * GIB, used_bytes=8 * GIB),
        )
        return SimpleNamespace(snapshot=lambda catalog, active_device_id=None: snapshot)

    monkeypatch.setattr("vcclient.domain.gpu_monitor.get_gpu_monitor", fake_monitor)
    return loads


def _wait_state(state: str, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = sm.get_warmup_status()
        if status.state == state:
            return status
        time.sleep(0.01)
    raise AssertionError(f"warm-up never reached {state}: {sm.get_warmup_status()}")


# --- pure policy ---------------------------------------------------------------


def test_estimate_and_vram_guard() -> None:
    assert estimate_warmup_bytes(0) >= 512 * 1024**2
    assert estimate_warmup_bytes(100 * 1024**2, 50 * 1024**2) > estimate_warmup_bytes(0)

    allowed, warning = assess_warmup_memory(
        estimated_bytes=GIB, free_bytes=4 * GIB, total_bytes=12 * GIB, reserve_bytes=GIB // 2
    )
    assert allowed and warning is None

    allowed, warning = assess_warmup_memory(
        estimated_bytes=GIB, free_bytes=GIB, total_bytes=12 * GIB, reserve_bytes=GIB // 2
    )
    assert not allowed and warning and "Skipped warm-up" in warning

    # Live usage unknown (DirectML-style): proceed on total, but say so.
    allowed, warning = assess_warmup_memory(estimated_bytes=GIB, free_bytes=None, total_bytes=12 * GIB, reserve_bytes=0)
    assert allowed and warning and "unavailable" in warning
    allowed, _ = assess_warmup_memory(estimated_bytes=11 * GIB, free_bytes=None, total_bytes=12 * GIB, reserve_bytes=0)
    assert not allowed


def test_settings_defaults_preserve_prior_audio_behaviour() -> None:
    settings = WarmupAudioSettings()
    assert settings.model_warmup_enabled is True
    assert settings.audio_thread_priority_enabled is True  # MMCSS was unconditional before
    assert settings.audio_priority_level == "highest"


# --- warm-up state machine -----------------------------------------------------


def test_warmup_parks_pipeline_in_session_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    loads = _install_fakes(monkeypatch, free_bytes=8 * GIB, loader=_FakePipeline)

    status = sm.request_model_warmup()
    assert status.state in ("warming", "ready") and status.model_id == "voice-a"  # fake load may finish instantly
    status = _wait_state("ready")
    assert status.duration_ms is not None and loads == ["voice-a"]

    vc = VoiceChanger.peek_instance()
    assert vc is not None and isinstance(vc.vc_pipeline, _FakePipeline)
    assert sm._pipeline_cache_key is not None
    assert sm._pipeline_cache_ref is not None and sm._pipeline_cache_ref() is vc.vc_pipeline

    # Same selection again: no reload.
    assert sm.request_model_warmup().state == "ready"
    assert loads == ["voice-a"]


def test_warmup_skipped_when_vram_tight(monkeypatch: pytest.MonkeyPatch) -> None:
    loads = _install_fakes(monkeypatch, free_bytes=256 * 1024**2, loader=_FakePipeline)
    sm.request_model_warmup()
    status = _wait_state("skipped")
    assert status.warning and "Skipped warm-up" in status.warning
    assert loads == []  # guard runs before any model load


def test_warmup_disabled_and_error(monkeypatch: pytest.MonkeyPatch) -> None:
    loads = _install_fakes(monkeypatch, free_bytes=8 * GIB, loader=_FakePipeline)
    apply_warmup_audio_settings(WarmupAudioSettings(model_warmup_enabled=False))
    assert sm.request_model_warmup().state == "disabled"
    assert loads == []

    apply_warmup_audio_settings(WarmupAudioSettings())

    def boom(name: str):
        raise RuntimeError("ORT exploded")

    _install_fakes(monkeypatch, free_bytes=8 * GIB, loader=boom)
    sm.request_model_warmup()
    status = _wait_state("error")
    assert status.warning and "ORT exploded" in status.warning


def test_switching_model_cancels_inflight_warmup(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()

    def slow_loader(name: str) -> _FakePipeline:
        if name == "voice-a":
            release.wait(timeout=5)
        return _FakePipeline(name)

    loads = _install_fakes(monkeypatch, free_bytes=8 * GIB, loader=slow_loader)
    sm.request_model_warmup(model_id="voice-a")
    deadline = time.monotonic() + 5
    while not loads and time.monotonic() < deadline:
        time.sleep(0.01)
    assert loads == ["voice-a"]

    # Switch before A finishes: B warms, A's late result is discarded.
    sm.request_model_warmup(model_id="voice-b")
    status = _wait_state("ready")
    assert status.model_id == "voice-b"
    release.set()
    time.sleep(0.2)
    vc = VoiceChanger.peek_instance()
    assert vc is not None and isinstance(vc.vc_pipeline, _FakePipeline)
    assert vc.vc_pipeline.name == "voice-b"
    assert sm.get_warmup_status().model_id == "voice-b"


def test_cancel_releases_warm_pipeline(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fakes(monkeypatch, free_bytes=8 * GIB, loader=_FakePipeline)
    sm.request_model_warmup()
    _wait_state("ready")
    assert sm.cancel_model_warmup().state == "cold"
    vc = VoiceChanger.peek_instance()
    assert vc is None or vc.vc_pipeline is None
    assert sm._pipeline_cache_key is None


# --- REST API ------------------------------------------------------------------


def test_warmup_api_settings_persist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(sm, "request_model_warmup", lambda **kw: calls.append("warm"))
    monkeypatch.setattr(sm, "cancel_model_warmup", lambda *a, **kw: calls.append("cancel"))
    path = tmp_path / "warmup_audio.json"
    app = FastAPI()
    app.include_router(RestAPIWarmup(settings_path=path).router)
    client = TestClient(app)

    assert client.get("/api/domain/model-warmup").json()["state"] == "cold"
    assert client.get("/api/domain/model-warmup/settings").json()["model_warmup_enabled"] is True

    payload = WarmupAudioSettings(model_warmup_enabled=False, audio_priority_level="above_normal").model_dump()
    assert client.put("/api/domain/model-warmup/settings", json=payload).status_code == 200
    assert calls == ["cancel"]  # disabling releases the warm pipeline
    assert get_warmup_audio_settings().audio_priority_level == "above_normal"

    # A fresh router reloads the persisted settings (startup path).
    apply_warmup_audio_settings(WarmupAudioSettings())
    RestAPIWarmup(settings_path=path)
    assert get_warmup_audio_settings().model_warmup_enabled is False


# --- Windows audio thread priority (mocked Win32) ------------------------------


class _FakeFn:
    def __init__(self, impl) -> None:
        self.impl = impl
        self.argtypes = None
        self.restype = None

    def __call__(self, *args):
        return self.impl(*args)


def _fake_windll(calls: list[tuple]) -> object:
    def make(name: str):
        dll = SimpleNamespace()
        if name == "avrt":
            dll.AvSetMmThreadCharacteristicsW = _FakeFn(lambda task, idx: calls.append(("mmcss", task)) or 0xABCD)
            dll.AvSetMmThreadPriority = _FakeFn(lambda handle, prio: calls.append(("mmcss_prio", handle, prio)) or 1)
            dll.AvRevertMmThreadCharacteristics = _FakeFn(lambda handle: calls.append(("revert", handle)) or 1)
        elif name == "kernel32":
            dll.GetCurrentThread = _FakeFn(lambda: 0x1111)
            dll.GetCurrentProcess = _FakeFn(lambda: 0x2222)
            dll.GetThreadPriority = _FakeFn(lambda handle: 0)
            dll.SetThreadPriority = _FakeFn(lambda handle, prio: calls.append(("set_prio", handle, prio)) or 1)
            dll.DuplicateHandle = _FakeFn(
                lambda proc, src, dst, out, access, inherit, options: setattr(out._obj, "value", 0x3333) or 1
            )
            dll.CloseHandle = _FakeFn(lambda handle: calls.append(("close", handle)) or 1)
        elif name == "winmm":
            dll.timeBeginPeriod = _FakeFn(lambda ms: calls.append(("timer_begin", ms)) or 0)
            dll.timeEndPeriod = _FakeFn(lambda ms: calls.append(("timer_end", ms)) or 0)
        else:  # pragma: no cover
            raise OSError(name)
        return dll

    return lambda name, use_last_error=False: make(name)


def test_realtime_thread_windows_mmcss_and_priority(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple] = []
    monkeypatch.setattr(process_priority.sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "WinDLL", _fake_windll(calls), raising=False)

    with process_priority.realtime_audio_thread(enabled=True, level="highest"):
        pass
    assert ("mmcss", "Pro Audio") in calls
    assert ("mmcss_prio", 0xABCD, 1) in calls
    assert ("set_prio", 0x1111, 2) in calls  # THREAD_PRIORITY_HIGHEST, never TIME_CRITICAL
    assert ("set_prio", 0x3333, 0) in calls  # restored via duplicated handle
    assert ("revert", 0xABCD) in calls
    assert ("timer_begin", 1) in calls and ("timer_end", 1) in calls

    calls.clear()
    with process_priority.realtime_audio_thread(enabled=False):
        pass
    assert calls == []  # opt-out: no Win32 calls at all


def test_boost_current_audio_thread_once_and_release(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple] = []
    monkeypatch.setattr(process_priority.sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "WinDLL", _fake_windll(calls), raising=False)
    process_priority.begin_audio_thread_boost()

    assert process_priority.boost_current_audio_thread(enabled=True, level="above_normal") is True
    assert process_priority.boost_current_audio_thread(enabled=True, level="above_normal") is True
    assert [c for c in calls if c[0] == "mmcss"] == [("mmcss", "Pro Audio")]  # registered once
    assert ("set_prio", 0x1111, 1) in calls

    process_priority.release_boosted_audio_threads()
    assert ("revert", 0xABCD) in calls
    # After release (streams stopping) callbacks must not re-register.
    calls.clear()
    assert process_priority.boost_current_audio_thread(enabled=True) is False
    assert calls == []


def test_priority_noop_off_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process_priority.sys, "platform", "linux")
    assert process_priority.boost_current_audio_thread(enabled=True) is False
    with process_priority.realtime_audio_thread(enabled=True):
        pass


def test_priority_fail_safe_when_win32_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(name: str, use_last_error: bool = False):
        raise OSError("no such dll")

    monkeypatch.setattr(process_priority.sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "WinDLL", boom, raising=False)
    process_priority.begin_audio_thread_boost()
    assert process_priority.boost_current_audio_thread(enabled=True) is False
    with process_priority.realtime_audio_thread(enabled=True):  # must not raise
        pass
