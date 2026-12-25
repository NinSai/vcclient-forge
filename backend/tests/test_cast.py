"""Batch3 feature 6: multi-voice cast domain, store, router, hotkey hooks."""

import json
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from vcclient.domain.cast import (
    CastFile,
    CastProfile,
    CastSlot,
    CastStore,
    cast_conflicts,
    cast_hotkey_bindings,
    nameplate,
    next_slot,
    parse_cast_action,
    slot_snapshot_updates,
)
from vcclient.domain.scenes import HotkeyBinding, Scene
from vcclient.server import vcserver_rest_api_cast as cast_api


def _slot(label="Hero", model_id="m1", hotkey=None, **kw):
    return CastSlot(label=label, model_id=model_id, hotkey=hotkey, **kw)


def test_slot_validation():
    slot = _slot(hotkey="CTRL+ALT+1", color="#AABBCC", icon_text="H1")
    assert slot.hotkey == "ctrl+alt+1" and slot.color == "#aabbcc"
    assert _slot(model_id="  ").model_id is None
    for bad in ({"color": "red"}, {"icon_text": "🔥"}, {"icon_text": "toolong"}, {"pitch_shift": 99}):
        with pytest.raises(ValueError):
            _slot(**bad)
    with pytest.raises(ValueError):  # bare letter would hijack typing
        _slot(hotkey="a")


def test_profile_rejects_duplicate_hotkeys_and_overflow():
    with pytest.raises(ValueError):
        CastProfile(name="x", slots=[_slot(hotkey="ctrl+alt+1"), _slot(label="B", hotkey="alt+ctrl+1")])
    with pytest.raises(ValueError):
        CastProfile(name="x", slots=[_slot(label=str(i)) for i in range(17)])
    # Same combo in *different* profiles is fine: only active registers.
    data = CastFile(
        profiles=[
            CastProfile(name="A", slots=[_slot(hotkey="ctrl+alt+1")]),
            CastProfile(name="B", slots=[_slot(hotkey="ctrl+alt+1")]),
        ]
    )
    assert len(cast_hotkey_bindings(data)) == 1


def test_bindings_only_active_profile_playable_slots():
    empty = CastSlot(hotkey="ctrl+alt+9")  # no voice -> not registered
    data = CastFile(profiles=[CastProfile(name="A", slots=[_slot(hotkey="f9"), empty])])
    bindings = cast_hotkey_bindings(data)
    assert bindings == [("f9", f"cast:{data.profiles[0].id}:{data.profiles[0].slots[0].id}")]
    assert parse_cast_action(bindings[0][1]) == (data.profiles[0].id, data.profiles[0].slots[0].id)
    assert parse_cast_action("scene:abc") is None and parse_cast_action("cast:only") is None


def test_conflicts_vs_scenes_and_actions():
    data = CastFile(
        profiles=[
            CastProfile(
                name="A", slots=[_slot(hotkey="ctrl+alt+1"), _slot(label="B", model_id="m2", hotkey="ctrl+alt+2")]
            )
        ]
    )
    scenes = [Scene(name="Stream", snapshot={"model_id": "m1"}, hotkey="ctrl+alt+1")]
    actions = [HotkeyBinding(action="toggle_conversion", hotkey="ctrl+alt+2")]
    assert cast_conflicts(data, scenes, actions) == [
        {"hotkey": "ctrl+alt+1", "claimed_by": ["cast:Hero", "scene:Stream"]},
        {"hotkey": "ctrl+alt+2", "claimed_by": ["cast:B", "action:toggle_conversion"]},
    ]
    # Scene-vs-action clash without cast involvement is not ours to report.
    assert cast_conflicts(CastFile(), scenes, [HotkeyBinding(action="next_voice", hotkey="ctrl+alt+1")]) == []


def test_snapshot_updates_defaults_then_overrides():
    defaults = {"pitch_shift": 4, "formant_shift": 0.5, "index_ratio": 0.7, "input_pitch_shift": 1}
    assert slot_snapshot_updates(_slot(), defaults) == {"model_id": "m1", **defaults}
    slot = _slot(pitch_shift=-2, index_ratio=0.0)
    assert slot_snapshot_updates(slot, defaults)["pitch_shift"] == -2
    assert slot_snapshot_updates(slot, defaults)["index_ratio"] == 0.0  # 0 is an override, not unset
    assert slot_snapshot_updates(_slot()) == {"model_id": "m1"}


def test_next_slot_cycles_playable_only():
    profile = CastProfile(name="A", slots=[_slot(), CastSlot(label="empty"), _slot(label="B", model_id="m2")])
    assert next_slot(profile, None).label == "Hero"
    assert next_slot(profile, profile.slots[0].id).label == "B"
    assert next_slot(profile, profile.slots[2].id, step=-1).label == "Hero"
    assert next_slot(CastProfile(name="E", slots=[CastSlot()]), None) is None


def test_store_roundtrip_corrupt_and_atomic_validation(tmp_path):
    path = tmp_path / "cast.json"
    store = CastStore(path)
    data = store.load()
    assert data.profiles[0].name == "Default cast" and len(data.profiles[0].slots) == 4
    assert not path.exists()  # defaults are not persisted until a mutation

    store.update(lambda d: setattr(d.profiles[0], "name", "Stream cast"))
    assert CastStore(path).load().profiles[0].name == "Stream cast"
    assert json.loads(path.read_text())["profiles"][0]["name"] == "Stream cast"

    with pytest.raises(ValueError):  # invalid mutation leaves file untouched
        store.update(
            lambda d: (
                d.profiles[0].slots.append(_slot(hotkey="ctrl+alt+1"))
                or d.profiles[0].slots.append(_slot(label="B", hotkey="ctrl+alt+1"))
            )
        )
    assert len(CastStore(path).load().profiles[0].slots) == 4

    path.write_text("{not json", encoding="utf-8")
    broken = CastStore(path)
    assert broken.load().profiles[0].name == "Default cast" and broken.load_error


def test_nameplate_clears_when_slot_deleted(tmp_path):
    store = CastStore(tmp_path / "cast.json")
    data = store.load()
    profile, slot = data.profiles[0], data.profiles[0].slots[0]

    def _setup(draft):
        draft.profiles[0].slots[0] = _slot(id=slot.id, label="", hotkey="f9")
        from vcclient.domain.cast import ActiveCast

        draft.active = ActiveCast(profile_id=profile.id, slot_id=slot.id, model_id="m1")

    data = store.update(_setup)
    plate = nameplate(data, {"m1": "Voice One"})
    assert plate["label"] == "Voice One" and plate["hotkey"] == "f9" and plate["model_name"] == "Voice One"
    data = store.update(lambda d: d.profiles[0].slots.pop(0))
    assert data.active is None and nameplate(data) is None


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("FORGE_CAST_PATH", str(tmp_path / "cast.json"))
    monkeypatch.setattr(cast_api, "_store", None)
    monkeypatch.setattr(cast_api, "_hotkey_refresher", lambda: None)
    models = {
        "m1": types.SimpleNamespace(
            id="m1", name="Voice One", pitch_shift=4, formant_shift=0.5, index_ratio=0.7, input_pitch_shift=1
        ),
        "m2": types.SimpleNamespace(
            id="m2", name="Voice Two", pitch_shift=-3, formant_shift=0.0, index_ratio=0.2, input_pitch_shift=0
        ),
    }
    monkeypatch.setattr(cast_api, "_catalog", lambda: models)
    monkeypatch.setattr(cast_api, "_existing_bindings", lambda: ([Scene(name="S", snapshot={}, hotkey="f9")], []))
    app = FastAPI()
    app.include_router(cast_api.RestAPICast().router)
    return TestClient(app)


def _first_profile(client):
    state = client.get("/api/domain/cast").json()
    return state, state["profiles"][0]


def test_router_crud_and_conflicts(client):
    state, profile = _first_profile(client)
    assert state["current"] is None and len(profile["slots"]) == 4
    pid, slot = profile["id"], profile["slots"][0]

    out = client.patch(
        f"/api/domain/cast/profiles/{pid}/slots/{slot['id']}",
        json={"label": "Hero", "model_id": "m1", "hotkey": "F9", "color": "#00B3A4", "icon_text": "HE"},
    )
    assert out.status_code == 200, out.text
    assert out.json()["slot"]["label"] == "Hero"
    assert out.json()["conflicts"] == [{"hotkey": "f9", "claimed_by": ["cast:Hero", "scene:S"]}]

    # Duplicate combo inside the profile is rejected, state unchanged.
    other = profile["slots"][1]
    dup = client.patch(f"/api/domain/cast/profiles/{pid}/slots/{other['id']}", json={"hotkey": "f9"})
    assert dup.status_code == 422

    added = client.post(f"/api/domain/cast/profiles/{pid}/slots", json={"label": "Sidekick", "model_id": "m2"})
    assert added.status_code == 201 and added.json()["label"] == "Sidekick"

    created = client.post("/api/domain/cast/profiles", json={"name": "RPG", "copy_from": pid})
    assert created.status_code == 201 and len(created.json()["slots"]) == 5
    assert created.json()["slots"][0]["id"] != slot["id"]  # copied slots get fresh ids

    activated = client.post(f"/api/domain/cast/profiles/{created.json()['id']}/activate")
    assert activated.json()["active_profile_id"] == created.json()["id"]
    assert cast_api.cast_hotkey_bindings()[0][0] == "f9"  # now from the RPG profile

    assert client.delete(f"/api/domain/cast/profiles/{created.json()['id']}").status_code == 200
    assert client.delete(f"/api/domain/cast/profiles/{pid}").status_code == 409  # last profile
    assert client.get("/api/domain/cast/conflicts").json()["conflicts"]


def test_router_activate_stopped_and_running(client, monkeypatch):
    _state, profile = _first_profile(client)
    pid = profile["id"]
    slots = profile["slots"]
    client.patch(f"/api/domain/cast/profiles/{pid}/slots/{slots[0]['id']}", json={"label": "Hero", "model_id": "m1"})
    client.patch(
        f"/api/domain/cast/profiles/{pid}/slots/{slots[1]['id']}",
        json={"label": "Villain", "model_id": "m2", "pitch_shift": 7},
    )

    # Empty slot / unknown voice are honest errors.
    assert client.post(f"/api/domain/cast/profiles/{pid}/slots/{slots[2]['id']}/activate").status_code == 409
    client.patch(f"/api/domain/cast/profiles/{pid}/slots/{slots[2]['id']}", json={"model_id": "gone"})
    assert client.post(f"/api/domain/cast/profiles/{pid}/slots/{slots[2]['id']}/activate").status_code == 404

    # Stopped session: selects character, does not start conversion.
    import vcclient.voice_changer.session_manager as sm
    import vcclient.voice_changer.settings_manager as settings_mod

    stopped = types.SimpleNamespace(status="stopped", snapshot=None)
    monkeypatch.setattr(sm, "get_session_state", lambda: (stopped, "etag"))
    selected = {}
    monkeypatch.setattr(
        settings_mod, "mutate_settings", lambda fn: fn(types.SimpleNamespace(model_id=None)) or selected.update(ok=True)
    )
    out = client.post(f"/api/domain/cast/profiles/{pid}/slots/{slots[0]['id']}/activate")
    assert out.status_code == 200, out.text
    assert out.json()["applied_live"] is False and out.json()["current"]["label"] == "Hero"
    current = client.get("/api/domain/cast/current").json()
    assert current["current"]["model_name"] == "Voice One" and current["matches_session"] is False

    # Running session: scene apply path with catalog defaults + override.
    # Stub the domain router module so this test never imports the real
    # session/settings machinery (keeps other test files isolated).
    import sys

    class FakeSnapshot:
        def __init__(self, **fields):
            self.__dict__.update(fields)

        def model_copy(self, update=None):
            return FakeSnapshot(**{**self.__dict__, **(update or {})})

    running = types.SimpleNamespace(status="running", snapshot=FakeSnapshot(model_id="m1", pitch_shift=4))
    monkeypatch.setattr(sm, "get_session_state", lambda: (running, "etag"))
    applied = {}

    def fake_apply(snapshot):
        applied["snapshot"] = snapshot
        return {"status": "running", "restarted": True, "model_id": snapshot.model_id}

    stub = types.ModuleType("vcclient.server.vcserver_rest_api_domain")
    stub.apply_snapshot = fake_apply
    stub.refresh_hotkeys = lambda: {}
    monkeypatch.setitem(sys.modules, "vcclient.server.vcserver_rest_api_domain", stub)
    out = client.post("/api/domain/cast/next")  # Hero -> Villain
    assert out.status_code == 200, out.text
    assert out.json()["applied_live"] is True and out.json()["restarted"] is True
    snap = applied["snapshot"]
    assert snap.model_id == "m2" and snap.pitch_shift == 7  # slot override wins
    assert snap.index_ratio == 0.2  # target voice default, not Hero's 0.7
    assert out.json()["current"]["label"] == "Villain"

    # Hotkey dispatch hook: cast actions handled, others fall through.
    assert cast_api.dispatch_cast_action(f"cast:{pid}:{slots[0]['id']}") is True
    assert applied["snapshot"].model_id == "m1"
    assert cast_api.dispatch_cast_action("scene:abc") is False
    assert cast_api.dispatch_cast_action("toggle_conversion") is False
