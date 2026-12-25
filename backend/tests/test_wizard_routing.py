"""Wizard + routing presets: detection, planning, apply/undo, persistence."""

import pytest

from vcclient.domain.wizard_routing import (
    PRESETS,
    RoutingSnapshot,
    WizardState,
    cable_mic_name,
    classify_listening,
    detect_virtual_cable,
    echo_warning,
    plan_routing,
    wizard_status,
)
from vcclient.server import vcserver_rest_api_wizard as wiz
from vcclient.server.api_common import DomainApiError

OUTPUTS = [
    {"index": 3, "name": "Speakers (Realtek(R) Audio)", "host_api": "Windows WASAPI", "virtual_mic_kind": None},
    {"index": 5, "name": "Headphones (USB Audio)", "host_api": "Windows WASAPI", "virtual_mic_kind": None},
    {
        "index": 7,
        "name": "CABLE Output (VB-Audio Virtual Cable)",
        "host_api": "Windows WASAPI",
        "virtual_mic_kind": "vb-cable",
    },
    {
        "index": 9,
        "name": "CABLE Input (VB-Audio Virtual Cable)",
        "host_api": "Windows WASAPI",
        "virtual_mic_kind": "vb-cable",
    },
]
INPUTS = [{"index": 1, "name": "Microphone (USB)", "host_api": "Windows WASAPI", "virtual_mic_kind": None}]


def test_detect_virtual_cable_prefers_input_side():
    cable = detect_virtual_cable(OUTPUTS)
    assert cable["index"] == 9  # CABLE Input, not CABLE Output
    assert cable_mic_name(cable) == "CABLE Output"
    vm = [{"index": 2, "name": "Voicemeeter Input (VB-Audio Voicemeeter VAIO)", "virtual_mic_kind": "voicemeeter"}]
    assert detect_virtual_cable(vm)["index"] == 2
    assert cable_mic_name(vm[0]) == "Voicemeeter Output"
    assert detect_virtual_cable(OUTPUTS[:2]) is None
    assert detect_virtual_cable([]) is None
    # Name-only fallback when virtual_mic_kind is absent.
    assert detect_virtual_cable([{"index": 4, "name": "CABLE Input"}])["index"] == 4


def test_wizard_status_first_run_rules():
    fresh = wizard_status(WizardState(), model_count=0, has_selected_model=False)
    assert fresh["needs_wizard"] and fresh["first_run"]
    existing = wizard_status(WizardState(), model_count=3, has_selected_model=True)
    assert not existing["needs_wizard"] and existing["existing_user"]
    done = wizard_status(WizardState(completed=True), model_count=0, has_selected_model=False)
    assert not done["needs_wizard"]
    skipped = wizard_status(WizardState(skipped=True), model_count=0, has_selected_model=False)
    assert not skipped["needs_wizard"] and "previously_skipped" in skipped["reasons"]


def test_echo_and_listening_classification():
    assert classify_listening(OUTPUTS[1]) == "headphones"
    assert classify_listening(OUTPUTS[0]) == "speakers"
    assert echo_warning("headphones") is None
    assert "echo" in echo_warning("speakers")
    assert echo_warning("unknown", OUTPUTS[0]) is not None


def test_plan_routing_discord_and_obs():
    current = RoutingSnapshot(audio_monitor_device_index=3)  # speakers
    plan = plan_routing("discord", outputs=OUTPUTS, current=current)
    assert plan["can_apply"] and plan["updates"]["audio_output_device_index"] == 9
    assert plan["updates"]["audio_monitor_device_index"] == 5  # moved to headphones
    assert plan["updates"]["audio_output_device_sample_rate"] == 48000
    assert plan["updates"]["default_chunk_sec"] == PRESETS["discord"].chunk_sec
    assert any("CABLE Output" in line for line in plan["instructions"])
    obs = plan_routing("obs", outputs=OUTPUTS, current=current)
    assert obs["updates"]["audio_monitor_device_index"] == -1  # monitor off
    no_cable = plan_routing("vrchat", outputs=OUTPUTS[:2], current=current)
    assert not no_cable["can_apply"] and any("VB-CABLE" in w for w in no_cable["warnings"])
    with pytest.raises(ValueError):
        plan_routing("nope", outputs=OUTPUTS, current=current)


@pytest.fixture
def api(monkeypatch):
    from vcclient.voice_changer.settings_manager import settings_manager as sm

    monkeypatch.setattr(sm, "validate_user_settings", lambda settings: None)
    monkeypatch.setattr(wiz, "_devices", lambda: (INPUTS, OUTPUTS, None))
    monkeypatch.setattr(wiz, "_model_count", lambda: 0)
    monkeypatch.setattr(wiz, "_session_running", lambda: False)
    return wiz.RestAPIWizard()


def test_api_wizard_complete_skip_reset(api):
    status = api.get_wizard()
    assert status["needs_wizard"] and status["virtual_cable"]["index"] == 9
    out = api.post_complete(
        wiz.WizardComplete(
            choices=wiz.WizardChoices(
                input_device_index=1, monitor_device_index=5, listening="headphones", routing_preset="discord"
            )
        )
    )
    assert out["state"]["completed"] and out["routing"]["active_preset"] == "discord"
    assert not api.get_wizard()["needs_wizard"]
    api.post_reset()
    assert api.get_wizard()["needs_wizard"]
    api.post_skip()
    assert not api.get_wizard()["needs_wizard"]


def test_api_wizard_speaker_echo_requires_ack(api):
    with pytest.raises(DomainApiError) as exc:
        api.post_complete(wiz.WizardComplete(choices=wiz.WizardChoices(monitor_device_index=3, listening="speakers")))
    assert exc.value.code == "echo_warning_unacknowledged"
    with pytest.raises(DomainApiError):
        api.post_complete(wiz.WizardComplete(choices=wiz.WizardChoices(input_device_index=999)))


def test_api_routing_apply_and_undo(api):
    from vcclient.voice_changer.settings_manager import get_settings, mutate_settings

    mutate_settings(lambda s: setattr(s, "audio_output_device_index", 3))
    plan = api.get_plan("obs")
    assert plan["can_apply"]
    applied = api.post_apply("obs", wiz.RoutingApply())
    assert applied["can_undo"] and applied["plan"]["updates"]["audio_output_device_index"] == 9
    settings, _etag = get_settings()
    assert settings.audio_output_device_index == 9 and settings.routing.active_preset == "obs"
    undone = api.post_undo()
    assert undone["restored"]["audio_output_device_index"] == 3
    settings, _etag = get_settings()
    assert settings.audio_output_device_index == 3 and settings.routing.active_preset is None
    with pytest.raises(DomainApiError):
        api.post_undo()
    with pytest.raises(DomainApiError):
        api.post_apply("nope", wiz.RoutingApply())


def test_api_routing_apply_without_cable_conflicts(api, monkeypatch):
    monkeypatch.setattr(wiz, "_devices", lambda: (INPUTS, OUTPUTS[:2], None))
    with pytest.raises(DomainApiError) as exc:
        api.post_apply("discord", wiz.RoutingApply())
    assert exc.value.status_code == 409 and exc.value.code == "no_virtual_cable"
    assert api.get_presets()["virtual_cable"] is None
