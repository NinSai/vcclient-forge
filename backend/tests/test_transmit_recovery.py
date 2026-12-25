"""Features 3+11: PTT/VAD transmit gate and crash/session recovery."""

import json

import numpy as np
import pytest

from vcclient.domain.recovery_session import SessionRecoveryStore
from vcclient.domain.transmit import TransmitController, TransmitSettings


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def make_controller(clock=None, keys=None):
    return TransmitController(
        key_down=(lambda vk: vk in keys) if keys is not None else None,
        clock=clock or FakeClock(),
        start_poller=False,
    )


def test_off_is_bit_identical_bypass():
    c = make_controller()
    x = np.array([0.1, -0.5, 0.9], dtype=np.float32)
    assert c.transmitting and c.status()["reason"] == "off"
    assert c.process_output(x, 48000) is x


def test_ptt_ui_hold_and_watchdog_expiry():
    clock = FakeClock()
    c = make_controller(clock)
    c.apply_settings(TransmitSettings(mode="ptt"))
    c.set_session_running(True)
    assert not c.transmitting  # muted until held
    assert np.all(c.process_output(np.ones(480, dtype=np.float32), 48000) == 0)
    c.ui_hold(True)
    assert c.transmitting and c.status()["reason"] == "ptt_ui_held"
    clock.now += 3.0  # heartbeat stops (tab died): watchdog releases hold
    assert not c.transmitting
    c.ui_hold(True)
    c.ui_hold(False)
    assert not c.transmitting


def test_ptt_key_polling_with_modifiers():
    keys = set()
    c = make_controller(keys=keys)
    c.apply_settings(TransmitSettings(mode="ptt", ptt_hotkey="ctrl+f9"))
    c.set_session_running(True)
    keys.add(0x78)  # F9 alone: modifier missing
    assert c.poll_once() is False and not c.transmitting
    keys.add(0xA2)  # left ctrl
    assert c.poll_once() is True and c.transmitting
    keys.clear()
    assert c.poll_once() is False and not c.transmitting


def test_ptt_unavailable_poller_fails_open():
    # No injected backend and (in CI) no Windows poller: never stuck muted.
    import sys

    if sys.platform == "win32":
        pytest.skip("Windows poller would be healthy")
    c = make_controller()
    c.apply_settings(TransmitSettings(mode="ptt", ptt_hotkey="f9"))
    c.set_session_running(True)
    assert c.transmitting and c.status()["reason"] == "fault_open"
    assert c.status()["hotkey_available"] is False


def test_fail_safe_releases():
    c = make_controller()
    c.apply_settings(TransmitSettings(mode="ptt"))
    c.set_session_running(True)
    assert not c.transmitting
    c.set_session_running(False)  # conversion stop releases
    assert c.transmitting and c.status()["reason"] == "not_running"
    c.set_session_running(True)
    assert not c.transmitting
    c.release_all("manual")  # explicit release disarms until re-applied
    assert c.transmitting and c.status()["reason"] == "fault_open"
    c.apply_settings(TransmitSettings(mode="off"))
    assert c.transmitting and c.status()["fault"] is None


def test_vad_threshold_and_hangover():
    clock = FakeClock()
    c = make_controller(clock)
    c.apply_settings(TransmitSettings(mode="vad", vad_threshold_db=-40, vad_hangover_ms=300))
    c.set_session_running(True)
    quiet = np.full(4800, 0.001, dtype=np.float32)  # -60 dB
    loud = np.full(4800, 0.1, dtype=np.float32)  # -20 dB
    c.observe_input(quiet)
    assert not c.transmitting and c.status()["last_level_db"] == pytest.approx(-60.0, abs=0.1)
    c.observe_input(loud)
    assert c.transmitting
    clock.now += 0.2  # within hangover
    c.observe_input(quiet)
    assert c.transmitting
    clock.now += 0.2  # 400 ms since voice: closed
    c.observe_input(quiet)
    assert not c.transmitting and c.status()["reason"] == "vad_silence"


def test_fade_ramps_and_int16_dtype():
    c = make_controller()
    c.apply_settings(TransmitSettings(mode="ptt", fade_ms=10))
    c.set_session_running(True)
    c.ui_hold(True)
    # Start muted-settled: force gain to 0 via a muted chunk first.
    c.ui_hold(False)
    c.process_output(np.ones(48000, dtype=np.float32), 48000)
    c.ui_hold(True)
    out = c.process_output(np.ones(480, dtype=np.float32), 48000)  # exactly fade length
    assert 0.0 <= out[0] < 0.1 and out[-1] == pytest.approx(1.0, abs=0.01)
    settled = np.ones(10, dtype=np.float32)
    assert c.process_output(settled, 48000) is settled  # open+settled bypass
    c.ui_hold(False)
    out16 = c.process_output(np.full(48000, 16000, dtype=np.int16), 48000)
    assert out16.dtype == np.int16 and out16[-1] == 0


def test_settings_validation():
    assert TransmitSettings(ptt_hotkey="CTRL+F9").ptt_hotkey == "ctrl+f9"
    with pytest.raises(ValueError):
        TransmitSettings(ptt_hotkey="a")  # bare letter would hijack typing
    with pytest.raises(ValueError):
        TransmitSettings(vad_threshold_db=5)


# --- recovery ---------------------------------------------------------------

STATE = {
    "snapshot": {
        "model_id": "m1",
        "input_mode": "server",
        "audio_input_device_index": 2,
        "audio_output_device_index": 3,
        "audio_monitor_device_index": -1,
        "pass_through": False,
    },
    "was_running": True,
    "scene": {"id": "s1", "name": "Stream"},
    "settings": {"model_id": "m1"},
    "transmit": {"mode": "ptt", "ptt_hotkey": "f9"},
}


def crashed_store(path):
    store = SessionRecoveryStore(path, debounce_sec=0)
    assert store.begin() is None
    assert store.capture(STATE) is True
    return store  # no mark_clean_exit: simulates a crash


def test_recovery_offer_after_crash_and_dismiss(tmp_path):
    path = tmp_path / "session_recovery.json"
    crashed_store(path)
    store = SessionRecoveryStore(path, debounce_sec=0)
    offer = store.begin()
    assert offer is not None and offer["snapshot"]["model_id"] == "m1"
    summary = store.status()["offer"]
    assert summary["scene"]["name"] == "Stream" and summary["audio_input_device_index"] == 2
    # Capture must not clobber the pending offer.
    assert store.capture({"snapshot": None, "was_running": False}) is False
    assert store.dismiss() is True
    assert store.status()["offer"] is None
    assert store.capture(STATE) is True  # capture resumes


def test_recovery_clean_exit_no_offer(tmp_path):
    path = tmp_path / "session_recovery.json"
    store = crashed_store(path)
    store.mark_clean_exit()
    assert SessionRecoveryStore(path, debounce_sec=0).begin() is None


def test_recovery_no_offer_when_not_running_or_corrupt(tmp_path):
    path = tmp_path / "session_recovery.json"
    store = SessionRecoveryStore(path, debounce_sec=0)
    store.begin()
    store.capture({**STATE, "was_running": False})
    assert SessionRecoveryStore(path, debounce_sec=0).begin() is None
    path.write_text("{not json", encoding="utf-8")
    store = SessionRecoveryStore(path, debounce_sec=0)
    assert store.begin() is None and store.status()["last_error"]


def test_recovery_restore_keeps_offer_on_failure(tmp_path):
    path = tmp_path / "session_recovery.json"
    crashed_store(path)
    store = SessionRecoveryStore(path, debounce_sec=0)
    store.begin()
    with pytest.raises(RuntimeError):
        store.restore_offer(lambda offer: (_ for _ in ()).throw(RuntimeError("device gone")))
    assert store.offer is not None
    result = store.restore_offer(lambda offer: {"model_id": offer["snapshot"]["model_id"]})
    assert result == {"model_id": "m1"} and store.offer is None
    with pytest.raises(LookupError):
        store.restore_offer(lambda offer: {})


def test_recovery_atomic_write_shape(tmp_path):
    path = tmp_path / "sub" / "session_recovery.json"
    crashed_store(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["clean_exit"] is False and data["saved_at"] and data["version"] == 1
    assert not list(path.parent.glob("*.tmp"))


def test_router_endpoints(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from vcclient.server.api_common import DomainApiError
    from vcclient.server.vcserver_rest_api_transmit import RestAPITransmit

    path = tmp_path / "session_recovery.json"
    crashed_store(path)
    api = RestAPITransmit(
        controller=make_controller(),
        store=SessionRecoveryStore(path, debounce_sec=0),
        transmit_path=tmp_path / "transmit.json",
        start_watcher=False,
    )
    app = FastAPI()
    app.add_exception_handler(DomainApiError, lambda _r, e: e.to_response())
    app.include_router(api.router)
    client = TestClient(app)

    assert client.get("/api/domain/transmit").json()["settings"]["mode"] == "off"
    out = client.put("/api/domain/transmit", json={"mode": "ptt", "ptt_hotkey": "f9"}).json()
    assert out["settings"]["mode"] == "ptt"
    assert json.loads((tmp_path / "transmit.json").read_text())["mode"] == "ptt"
    assert client.post("/api/domain/transmit/hold", json={"held": True}).json()["transmitting"] is True
    assert client.post("/api/domain/transmit/release").json()["transmitting"] is True

    offer = client.get("/api/domain/session-recovery").json()["offer"]
    assert offer["model_id"] == "m1"
    assert client.post("/api/domain/session-recovery/dismiss").json()["dismissed"] is True
    assert client.get("/api/domain/session-recovery").json()["offer"] is None
    assert client.post("/api/domain/session-recovery/restore").status_code == 404
