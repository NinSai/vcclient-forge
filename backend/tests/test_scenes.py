"""Phase 3 tests: scenes, hotkey parsing/manager, OBS protocol, persistence."""

import base64
import hashlib
import json
import sys
import types

import pytest

from vcclient.domain import obs
from vcclient.domain.hotkeys import HotkeyManager
from vcclient.domain.scenes import (
    MOD_ALT,
    MOD_CONTROL,
    HotkeyBinding,
    ModelMeta,
    ObsSettings,
    Scene,
    hotkey_conflicts,
    parse_hotkey,
)


def test_parse_hotkey():
    modifiers, vk, normalized = parse_hotkey("Alt+Ctrl+1")
    assert modifiers == MOD_CONTROL | MOD_ALT and vk == ord("1") and normalized == "ctrl+alt+1"
    assert parse_hotkey("f9")[2] == "f9"  # bare function key allowed
    assert parse_hotkey("ctrl+shift+space")[1] == 0x20
    for bad in ("", "ctrl", "a", "ctrl+alt", "ctrl+banana", "ctrl+a+b"):
        with pytest.raises(ValueError):
            parse_hotkey(bad)


def test_scene_and_binding_validation():
    scene = Scene(name=" Stream ", snapshot={"model_id": "m1"}, hotkey="CTRL+ALT+2")
    assert scene.name == "Stream" and scene.hotkey == "ctrl+alt+2"
    with pytest.raises(ValueError):
        Scene(name="  ")
    with pytest.raises(ValueError):
        HotkeyBinding(action="explode", hotkey="ctrl+alt+x")
    conflicts = hotkey_conflicts([scene], [HotkeyBinding(action="toggle_conversion", hotkey="ctrl+alt+2")])
    assert conflicts == [{"hotkey": "ctrl+alt+2", "claimed_by": ["scene:Stream", "action:toggle_conversion"]}]
    assert ModelMeta(tags=[" Deep Voice ", "deep-voice", "anime"]).tags == ["deep-voice", "anime"]


class FakeRegistrar:
    def __init__(self, fail_vks=()):
        self.registered = {}
        self.fail_vks = set(fail_vks)
        self._on_hotkey = None
        self.stopped = False

    def run_loop(self, on_hotkey, ready):
        self._on_hotkey = on_hotkey
        ready.set()
        # Block like GetMessage until stop_loop, so thread lifecycle is real.
        import threading

        self._quit = threading.Event()
        self._quit.wait(timeout=5)

    def register(self, hotkey_id, modifiers, vk):
        if vk in self.fail_vks:
            return False
        self.registered[hotkey_id] = (modifiers, vk)
        return True

    def unregister(self, hotkey_id):
        self.registered.pop(hotkey_id, None)

    def stop_loop(self):
        self.stopped = True
        if hasattr(self, "_quit"):
            self._quit.set()


def test_hotkey_manager_dispatch_and_conflicts():
    actions = []
    registrar = FakeRegistrar(fail_vks={ord("3")})
    manager = HotkeyManager(actions.append, registrar=registrar)
    status = manager.apply(
        [("ctrl+alt+1", "scene:abc"), ("ctrl+alt+1", "toggle_conversion"), ("ctrl+alt+3", "next_voice"), ("bogus", "x")]
    )
    assert status["available"] is True
    assert [r["action"] for r in status["registered"]] == ["scene:abc"]
    errors = {f["action"]: f["error"] for f in status["failed"]}
    assert "duplicate" in errors["toggle_conversion"]
    assert "RegisterHotKey" in errors["next_voice"]
    registrar._on_hotkey(1)
    assert actions == ["scene:abc"]
    manager.stop()
    assert registrar.stopped and registrar.registered == {}


def test_obs_auth_and_requests():
    expected_secret = base64.b64encode(hashlib.sha256(b"pw" + b"salt").digest()).decode()
    expected = base64.b64encode(hashlib.sha256((expected_secret + "chal").encode()).digest()).decode()
    assert obs.auth_string("pw", "salt", "chal") == expected
    assert obs.scene_request("Main")["d"]["requestData"] == {"sceneName": "Main"}
    assert obs.input_mute_request("Mic", True)["d"]["requestData"]["inputMuted"] is True
    assert obs.input_volume_request("Mic", -6.0)["d"]["requestData"]["inputVolumeDb"] == -6.0
    with pytest.raises(ValueError):
        ObsSettings(host="bad host")


def test_obs_run_requests_mock_socket(monkeypatch):
    sent = []

    class FakeWS:
        def __init__(self):
            self.inbox = [
                json.dumps({"op": 0, "d": {"authentication": {"salt": "s", "challenge": "c"}}}),
                json.dumps({"op": 2, "d": {}}),
                json.dumps({"op": 5, "d": {"eventType": "SceneChanged"}}),  # event: skipped
                json.dumps(
                    {"op": 7, "d": {"requestType": "SetCurrentProgramScene", "requestStatus": {"result": True}}}
                ),
            ]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def recv(self):
            return self.inbox.pop(0)

        async def send(self, data):
            sent.append(json.loads(data))

    fake = types.ModuleType("websockets")
    fake.connect = lambda uri, **kw: FakeWS()
    monkeypatch.setitem(sys.modules, "websockets", fake)
    results = obs.run_requests(ObsSettings(enabled=True), "pw", [obs.scene_request("Main")])
    assert results == [{"requestType": "SetCurrentProgramScene", "result": True, "comment": None}]
    assert sent[0]["d"]["authentication"] == obs.auth_string("pw", "s", "c")


def test_settings_persistence_round_trip(monkeypatch):
    from vcclient.voice_changer.settings_manager import settings_manager as sm

    monkeypatch.setattr(sm, "validate_user_settings", lambda settings: None)
    scene = Scene(name="Discord", snapshot={"model_id": "m1"}, hotkey="ctrl+alt+1", obs_scene="Main")
    sm.mutate_settings(
        lambda s: (s.scenes.append(scene), s.model_meta.__setitem__("m1", ModelMeta(tags=["x"], favourite=True)))
    )
    loaded, _etag = sm.get_settings()
    assert loaded.scenes[0].name == "Discord" and loaded.scenes[0].obs_scene == "Main"
    assert loaded.model_meta["m1"].favourite is True
    # Password is not part of settings serialization at all.
    assert "password" not in loaded.model_dump_json()


def test_apply_scene_restart_semantics(monkeypatch):
    from vcclient.server import vcserver_rest_api_domain as api
    from vcclient.voice_changer.session_manager import SessionSnapshot, SessionState

    calls = []
    running = SessionState(status="running", snapshot=SessionSnapshot(model_id="old", chunk_sec=0.5))
    monkeypatch.setattr(api, "get_session_state", lambda: (running, "etag"))
    monkeypatch.setattr(api, "delete_session", lambda: calls.append("delete"))
    monkeypatch.setattr(
        api,
        "put_session",
        lambda snap: (calls.append(("put", snap.model_id)), (SessionState(status="starting", snapshot=snap), "e", 202))[
            1
        ],
    )
    monkeypatch.setattr(api, "mutate_settings", lambda fn: None)
    monkeypatch.setattr(api, "obs_conversion_started", lambda: calls.append("obs-start"))
    monkeypatch.setattr(api, "obs_conversion_stopped", lambda: calls.append("obs-stop"))
    monkeypatch.setattr(api, "_obs_notify", lambda reqs: calls.append(("obs-scene", reqs[0]["d"]["requestData"])))

    scene = Scene(name="S", snapshot={"model_id": "new", "chunk_sec": 0.25}, obs_scene="Main")
    result = api.apply_scene(scene)
    assert result["restarted"] is True and result["obs_scene"] == "Main"
    assert calls[0] == "delete" and ("put", "new") in calls and ("obs-scene", {"sceneName": "Main"}) in calls

    # Live-only change: no restart.
    calls.clear()
    live = Scene(name="L", snapshot={"model_id": "old", "chunk_sec": 0.5, "pitch_shift": 3})
    assert api.apply_scene(live)["restarted"] is False
    assert "delete" not in calls


def test_scene_crud_via_api_functions(monkeypatch):
    from vcclient.server import vcserver_rest_api_domain as api
    from vcclient.voice_changer.settings_manager import settings_manager as sm

    monkeypatch.setattr(sm, "validate_user_settings", lambda settings: None)
    monkeypatch.setattr(api, "refresh_hotkeys", lambda: {})
    scene = api.create_scene(api.SceneCreate(name="One", snapshot={"model_id": "m1"}, hotkey="ctrl+alt+1"))
    clone = api.duplicate_scene(scene.id)
    assert clone.name == "One copy" and clone.hotkey is None
    patched = api.patch_scene(scene.id, api.ScenePatch(name="Renamed"))
    assert patched.name == "Renamed"
    assert [s["name"] for s in api.list_scenes()["scenes"]] == ["Renamed", "One copy"]
    api.delete_scene(clone.id)
    assert len(api.list_scenes()["scenes"]) == 1
    with pytest.raises(Exception):
        api.delete_scene("missing")


def test_obs_password_never_echoed(monkeypatch, tmp_path):
    from vcclient.server import vcserver_rest_api_domain as api
    from vcclient.voice_changer import voice_changer_const
    from vcclient.voice_changer.settings_manager import settings_manager as sm

    monkeypatch.setattr(sm, "validate_user_settings", lambda settings: None)
    monkeypatch.setattr(voice_changer_const, "ConfigFile", tmp_path / "vc_conf.json")
    out = api.put_obs(api.ObsConfigUpdate(settings=ObsSettings(enabled=True), password="secret123"))
    assert out["has_password"] is True and "secret123" not in json.dumps(out)
    assert obs.load_password() == "secret123"
    assert "secret123" not in (tmp_path / "vc_conf.json").read_text()
