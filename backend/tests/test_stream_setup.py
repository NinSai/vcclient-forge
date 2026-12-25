"""One-click OBS stream setup: preview, create, idempotent, undo, OBS-down.

A stateful mock obs-websocket stands in for OBS; no sockets, no conversion.
"""

import json
from contextlib import contextmanager

import pytest
from pydantic import ValidationError

from vcclient.domain import stream_setup as ss
from vcclient.server import vcserver_rest_api_stream as api_mod
from vcclient.server.api_common import DomainApiError

OUTPUTS = [
    {"index": 3, "name": "Speakers (Realtek(R) Audio)", "virtual_mic_kind": None},
    {"index": 9, "name": "CABLE Input (VB-Audio Virtual Cable)", "virtual_mic_kind": "vb-cable"},
]
MUTATING = {
    "CreateScene",
    "CreateInput",
    "CreateSceneItem",
    "RemoveInput",
    "RemoveScene",
    "SetInputMute",
    "SetInputSettings",
    "SetCurrentProgramScene",
}


class MockObs:
    """Minimal stateful OBS: scenes -> item names, inputs with mute/settings."""

    def __init__(self):
        self.scenes = {"Main": ["Webcam", "My Mic"]}
        self.program_scene = "Main"
        self.inputs = {
            "Webcam": {"kind": "dshow_input", "settings": {}, "muted": False},
            "My Mic": {"kind": "wasapi_input_capture", "settings": {"device_id": "mic-1"}, "muted": False},
        }
        self.calls: list[tuple[str, dict]] = []

    @contextmanager
    def connect(self):
        yield self

    def request(self, request_type, data=None):
        data = data or {}
        self.calls.append((request_type, data))
        handler = getattr(self, f"_{request_type}", None)
        if handler is None:
            raise ss.StreamSetupError("obs_request_failed", f"OBS rejected {request_type}: unknown")
        return handler(data)

    # reads
    def _GetVersion(self, d):
        return {"obsVersion": "30.0.0", "obsWebSocketVersion": "5.5.2"}

    def _GetSceneCollectionList(self, d):
        return {"currentSceneCollectionName": "Default", "sceneCollections": ["Default"]}

    def _GetSceneList(self, d):
        return {
            "currentProgramSceneName": self.program_scene,
            "currentPreviewSceneName": None,
            "scenes": [{"sceneName": name} for name in self.scenes],
        }

    def _GetInputList(self, d):
        return {
            "inputs": [
                {"inputName": n, "inputKind": i["kind"], "unversionedInputKind": i["kind"]}
                for n, i in self.inputs.items()
            ]
        }

    def _GetSceneItemList(self, d):
        return {"sceneItems": [{"sourceName": n} for n in self.scenes[d["sceneName"]]]}

    def _GetInputSettings(self, d):
        return {"inputSettings": dict(self.inputs[d["inputName"]]["settings"])}

    def _GetInputMute(self, d):
        return {"inputMuted": self.inputs[d["inputName"]]["muted"]}

    def _GetInputPropertiesListPropertyItems(self, d):
        return {
            "propertyItems": [
                {"itemName": "Default", "itemValue": "default"},
                {"itemName": "Microphone (USB)", "itemValue": "mic-1"},
                {"itemName": "CABLE Output (VB-Audio Virtual Cable)", "itemValue": "cable-out-id"},
            ]
        }

    # writes
    def _CreateScene(self, d):
        assert d["sceneName"] not in self.scenes
        self.scenes[d["sceneName"]] = []
        return {}

    def _CreateInput(self, d):
        assert d["inputName"] not in self.inputs, f"duplicate input {d['inputName']}"
        self.inputs[d["inputName"]] = {
            "kind": d["inputKind"],
            "settings": dict(d.get("inputSettings") or {}),
            "muted": False,
        }
        self.scenes[d["sceneName"]].append(d["inputName"])
        return {"sceneItemId": 1}

    def _CreateSceneItem(self, d):
        self.scenes[d["sceneName"]].append(d["sourceName"])
        return {"sceneItemId": 2}

    def _RemoveInput(self, d):
        del self.inputs[d["inputName"]]
        for items in self.scenes.values():
            if d["inputName"] in items:
                items.remove(d["inputName"])
        return {}

    def _RemoveScene(self, d):
        del self.scenes[d["sceneName"]]
        return {}

    def _SetInputMute(self, d):
        self.inputs[d["inputName"]]["muted"] = d["inputMuted"]
        return {}

    def _SetInputSettings(self, d):
        self.inputs[d["inputName"]]["settings"].update(d["inputSettings"])
        return {}

    def _SetCurrentProgramScene(self, d):
        self.program_scene = d["sceneName"]
        return {}


class DownObs:
    @contextmanager
    def connect(self):
        raise ss.StreamSetupError("obs_unavailable", "Could not connect to OBS at 127.0.0.1:4455. Start OBS Studio…")
        yield  # pragma: no cover


def options(**kw):
    return ss.StreamSetupOptions(**kw)


def test_preview_is_dry_run_and_lists_actions():
    obs = MockObs()
    out = ss.preview(obs, options(include_captions=True, include_nameplate=True), OUTPUTS)
    assert out["dry_run"] and out["cable_mic_name"] == "CABLE Output"
    assert not [c for c in obs.calls if c[0] in MUTATING]
    planned = {(a["action"], a["target"]) for a in out["actions"]}
    assert ("backup", "OBS scene collection snapshot") in planned
    assert ("create_scene", ss.DEFAULT_SCENE_NAME) in planned
    assert ("create_input", ss.VOICE_INPUT_NAME) in planned
    assert ("create_input", ss.MIC_INPUT_NAME) in planned
    assert ("create_input", ss.CAPTIONS_INPUT_NAME) in planned
    assert ("create_input", ss.NAMEPLATE_INPUT_NAME) in planned


def test_apply_creates_scene_sources_backup_and_mutes(tmp_path):
    obs = MockObs()
    out = ss.apply(
        obs,
        options(include_captions=True, caption_text="hello", include_nameplate=True, nameplate_text="Dubber"),
        backup_dir=tmp_path,
        output_devices=OUTPUTS,
    )
    assert obs.scenes[ss.DEFAULT_SCENE_NAME] == [
        ss.VOICE_INPUT_NAME,
        ss.MIC_INPUT_NAME,
        ss.CAPTIONS_INPUT_NAME,
        ss.NAMEPLATE_INPUT_NAME,
    ]
    voice = obs.inputs[ss.VOICE_INPUT_NAME]
    assert voice["settings"]["device_id"] == "cable-out-id" and voice["muted"] is False
    assert obs.inputs[ss.MIC_INPUT_NAME]["muted"] is True  # raw mic never doubles
    assert obs.inputs[ss.CAPTIONS_INPUT_NAME]["settings"]["text"] == "hello"
    assert obs.inputs[ss.NAMEPLATE_INPUT_NAME]["settings"]["text"] == "Dubber"
    assert obs.program_scene == "Main"  # not hijacked by default
    # Backup snapshot captured the pre-change state.
    backup = json.loads((tmp_path / out["backup_path"].split("/")[-1]).read_text())
    assert [s["sceneName"] for s in backup["scenes"]] == ["Main"]
    assert {i["inputName"] for i in backup["inputs"]} == {"Webcam", "My Mic"}
    assert backup["inputs"][1]["inputSettings"] == {"device_id": "mic-1"}


def test_apply_is_idempotent(tmp_path):
    obs = MockObs()
    opts = options(include_captions=True)
    ss.apply(obs, opts, backup_dir=tmp_path, output_devices=OUTPUTS)
    obs.calls.clear()
    out = ss.apply(obs, opts, backup_dir=tmp_path, output_devices=OUTPUTS)
    creates = [c for c in obs.calls if c[0] in ("CreateScene", "CreateInput", "CreateSceneItem")]
    assert creates == []  # re-run duplicates nothing
    assert obs.scenes[ss.DEFAULT_SCENE_NAME].count(ss.VOICE_INPUT_NAME) == 1
    assert {r["status"] for r in out["results"]} <= {"done", "exists"}
    # Preview after apply reports everything as existing.
    plan = ss.preview(obs, opts, OUTPUTS)
    assert all(a["status"] == "exists" for a in plan["actions"] if a["action"] != "backup")


def test_undo_removes_only_own_sources(tmp_path):
    obs = MockObs()
    ss.apply(
        obs, options(include_captions=True, mute_other_mic_inputs=True), backup_dir=tmp_path, output_devices=OUTPUTS
    )
    assert obs.inputs["My Mic"]["muted"] is True  # opt-in mute of other mics
    out = ss.undo(obs, backup_dir=tmp_path)
    assert out["scene_removed"] is True
    assert set(obs.inputs) == {"Webcam", "My Mic"}  # user sources untouched
    assert obs.scenes == {"Main": ["Webcam", "My Mic"]}
    assert obs.inputs["My Mic"]["muted"] is False  # previous mute restored


def test_undo_keeps_scene_containing_user_sources(tmp_path):
    obs = MockObs()
    ss.apply(obs, options(), backup_dir=tmp_path, output_devices=OUTPUTS)
    obs.scenes[ss.DEFAULT_SCENE_NAME].append("Webcam")  # user added their camera
    out = ss.undo(obs, backup_dir=tmp_path)
    assert out["scene_removed"] is False
    assert obs.scenes[ss.DEFAULT_SCENE_NAME] == ["Webcam"]
    assert ss.VOICE_INPUT_NAME not in obs.inputs


def test_obs_down_is_clear_error_not_crash(tmp_path):
    for call in (
        lambda: ss.preview(DownObs(), options(), OUTPUTS),
        lambda: ss.apply(DownObs(), options(), backup_dir=tmp_path, output_devices=OUTPUTS),
        lambda: ss.undo(DownObs(), backup_dir=tmp_path),
    ):
        with pytest.raises(ss.StreamSetupError) as exc:
            call()
        assert exc.value.code == "obs_unavailable" and "OBS" in str(exc.value)


def test_scene_name_must_be_namespaced():
    with pytest.raises(ValidationError):
        options(scene_name="My Stream")
    assert options(scene_name="VCClient Forge VR").scene_name == "VCClient Forge VR"


def test_no_cable_warns_but_still_plans():
    out = ss.preview(MockObs(), options(), [{"index": 3, "name": "Speakers", "virtual_mic_kind": None}])
    assert out["cable_mic_name"] is None
    assert any("VB-CABLE" in w for w in out["warnings"])


def test_api_maps_obs_down_to_503(monkeypatch):
    monkeypatch.setattr(api_mod, "_client", lambda: DownObs())
    monkeypatch.setattr(api_mod, "_output_devices", lambda: (OUTPUTS, None))
    api = api_mod.RestAPIStream()
    with pytest.raises(DomainApiError) as exc:
        api.post_preview(api_mod.StreamSetupRequest())
    assert exc.value.status_code == 503 and exc.value.code == "obs_unavailable"
