"""Feature 12: VST3 hosting via isolated worker, fake-plugin tests.

The fake plugin runs in a real subprocess (VC_VST_FAKE=1) speaking the
real wire protocol, so crash/timeout/bypass/params exercise the actual
isolation path. No pedalboard or plugin binary is needed — which also
covers the honest-unavailable path on this machine.
"""

import time

import numpy as np
import pytest

from vcclient.domain.vst_host import FAKE_ENV, VstHost, VstSettings, pedalboard_available

SR = 48000


def _host(**kwargs) -> VstHost:
    return VstHost(env={FAKE_ENV: "1"}, process_timeout_sec=0.5, load_timeout_sec=10.0, **kwargs)


def _audio(n: int = 4800) -> np.ndarray:
    return (0.25 * np.sin(2 * np.pi * 220 * np.arange(n) / SR)).astype(np.float32)


def test_defaults_off_bypass_bit_identical():
    host = _host()
    x = _audio()
    assert VstSettings().enabled is False
    assert host.process(x, SR) is x
    assert host.declared_latency_ms(SR) == 0.0


def test_fake_plugin_load_params_and_process():
    host = _host()
    try:
        status = host.load("fake://gain", SR)
        assert status.state == "ready"
        names = {p.name for p in status.params}
        assert names == {"gain_db", "bypass"}
        gain = next(p for p in status.params if p.name == "gain_db")
        assert (gain.min_value, gain.max_value, gain.value) == (-24.0, 24.0, 0.0)

        host.set_enabled(True)
        x = _audio()
        assert np.allclose(host.process(x, SR), x, atol=1e-6)  # 0 dB

        status = host.set_param("gain_db", 6.0)
        assert next(p for p in status.params if p.name == "gain_db").value == pytest.approx(6.0)
        out = host.process(x, SR)
        assert np.allclose(out, x * 10 ** (6 / 20), rtol=1e-5)
        assert host.status.blocks_processed == 2
        assert host.declared_latency_ms(SR) > 0  # measured round trip declared

        # Unknown param is reported, not fatal.
        status = host.set_param("nope", 1.0)
        assert status.state == "ready" and "nope" in (status.notice or "")

        # Bypass toggle: bit-identical, same object.
        host.set_enabled(False)
        assert host.process(x, SR) is x
    finally:
        host.unload()


def test_stereo_block_shape_preserved():
    host = _host()
    try:
        host.load("fake://gain", SR)
        host.set_enabled(True)
        host.set_param("gain_db", -6.0)
        x = np.stack([_audio(), _audio() * 0.5], axis=1)
        out = host.process(x, SR)
        assert out.shape == x.shape
        assert np.allclose(out, x * 10 ** (-6 / 20), rtol=1e-5)
    finally:
        host.unload()


def test_worker_crash_bypasses_and_never_raises():
    host = _host()
    try:
        assert host.load("fake://crash", SR).state == "ready"
        host.set_enabled(True)
        x = _audio()
        out = host.process(x, SR)  # worker os._exit(3) mid-block
        assert out is x  # bit-identical bypass
        status = host.status
        assert status.state == "failed"
        assert "bypassed" in (status.notice or "")
        assert status.blocks_bypassed == 1
        assert host.process(x, SR) is x  # stays bypassed, no crash loop
        assert host.declared_latency_ms(SR) == 0.0
        # Manual reload recovers.
        assert host.load("fake://gain", SR).state == "ready"
        assert np.allclose(host.process(x, SR), x, atol=1e-6)
    finally:
        host.unload()


def test_worker_hang_times_out_and_bypasses():
    host = _host()
    try:
        assert host.load("fake://hang", SR).state == "ready"
        host.set_enabled(True)
        x = _audio()
        started = time.perf_counter()
        out = host.process(x, SR)
        elapsed = time.perf_counter() - started
        assert out is x
        assert elapsed < 5.0  # bounded by process_timeout, not the 60 s hang
        assert host.status.state == "failed"
        assert "bypassed" in (host.notice or "")
    finally:
        host.unload()


def test_load_crash_and_bad_format_are_honest_failures():
    host = _host()
    try:
        status = host.load("fake://load-crash", SR)
        assert status.state == "failed" and status.notice
        status = host.load("/plugins/Thing.clap", SR)
        assert status.state == "failed" and "Only .vst3" in (status.notice or "")
        x = _audio()
        host.set_enabled(True)
        assert host.process(x, SR) is x
    finally:
        host.unload()


def test_real_plugin_without_pedalboard_is_unavailable_not_faked(tmp_path):
    if pedalboard_available():
        pytest.skip("pedalboard installed here; unavailable path not applicable")
    bundle = tmp_path / "Verb.vst3"
    bundle.mkdir()
    host = VstHost()  # no fake env
    status = host.load(str(bundle), SR)
    assert status.state == "unavailable"
    assert "bundled pedalboard library failed to load" in (status.notice or "")
    host.set_enabled(True)
    x = _audio()
    assert host.process(x, SR) is x


def test_router_state_plugins_and_settings():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from vcclient.server.vcserver_rest_api_vst import RestAPIVst

    app = FastAPI()
    app.include_router(RestAPIVst().router)
    client = TestClient(app)

    state = client.get("/api/domain/vst").json()
    assert state["settings"]["enabled"] is False  # default off
    assert state["pedalboard_available"] is pedalboard_available()
    assert "isolated worker" in state["note"]

    plugins = client.get("/api/domain/vst/plugins").json()
    assert isinstance(plugins["plugins"], list)
    assert all(p["format"] == "vst3" for p in plugins["plugins"])

    saved = client.put(
        "/api/domain/vst/settings",
        json={"enabled": False, "plugin_path": None, "sample_rate": 48000, "params": {"gain_db": 3.0}},
    ).json()
    assert saved["settings"]["params"] == {"gain_db": 3.0}
    param = client.post("/api/domain/vst/param", json={"name": "gain_db", "value": -3.0}).json()
    assert param["settings"]["params"]["gain_db"] == -3.0
    assert client.post("/api/domain/vst/load", json={"plugin_path": "  "}).status_code == 422
    # Leave shared state default-off.
    client.post("/api/domain/vst/unload")


def test_load_candidates_bundle_inner_binary(tmp_path):
    from vcclient.domain.vst_worker import _load_candidates

    bundle = tmp_path / "CHOWTapeModel.vst3"
    inner = bundle / "Contents" / "x86_64-win" / "CHOWTapeModel.vst3"
    inner.parent.mkdir(parents=True)
    inner.write_bytes(b"MZ")
    cands = _load_candidates(str(bundle))
    assert cands[0] == (str(bundle), None)
    assert (str(inner), None) in cands
    assert (str(inner), "CHOWTapeModel") in cands


def test_load_candidates_single_file(tmp_path):
    from vcclient.domain.vst_worker import _load_candidates

    single = tmp_path / "Solo.vst3"
    single.write_bytes(b"MZ")
    assert _load_candidates(str(single)) == [(str(single), None), (str(single), "Solo")]
