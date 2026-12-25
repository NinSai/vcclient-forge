"""First-run wizard state + per-app routing presets — pure domain logic.

No I/O, no settings/session imports: callers pass device dicts (the
``AudioDevice`` dump shape, incl. its ``virtual_mic_kind`` computed field)
and plain settings dicts, and persist the returned records through the
existing settings mechanism (``UserSettings.wizard`` / ``.routing``).

Routing model: VCClient *outputs* converted audio to the playback side of a
virtual cable (e.g. "CABLE Input" / "Voicemeeter Input"); the target app
selects the recording side ("CABLE Output" / "Voicemeeter Output") as its
microphone. The monitor device is where the user hears themselves and must
never be the virtual cable.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

PresetId = Literal["discord", "obs", "vrchat", "generic"]
PRESET_IDS: tuple[str, ...] = ("discord", "obs", "vrchat", "generic")

WIZARD_STEPS: tuple[dict, ...] = (
    {"id": "welcome", "title": "Welcome"},
    {"id": "devices", "title": "Microphone & headphones"},
    {"id": "test", "title": "Test phrase"},
    {"id": "voice", "title": "Install your first voice"},
    {"id": "routing", "title": "Where will you use it?"},
    {"id": "finish", "title": "Done"},
)
_STEP_IDS = {s["id"] for s in WIZARD_STEPS}

# Settings fields a routing preset may change (and undo must restore).
ROUTING_FIELDS: tuple[str, ...] = (
    "audio_output_device_index",
    "audio_monitor_device_index",
    "audio_output_device_sample_rate",
    "audio_monitor_device_sample_rate",
    "default_chunk_sec",
    "extra_frame_sec",
)


class WizardChoices(BaseModel):
    input_device_index: int = -1
    monitor_device_index: int = -1
    listening: Literal["headphones", "speakers", "unknown"] = "unknown"
    echo_warning_acknowledged: bool = False
    routing_preset: PresetId | None = None


class WizardState(BaseModel):
    """Persisted in user settings; defaults mean 'never ran'."""

    version: int = 1
    completed: bool = False
    skipped: bool = False
    completed_at: str | None = None
    last_step: str = "welcome"
    choices: WizardChoices = Field(default_factory=WizardChoices)


class RoutingSnapshot(BaseModel):
    """Previous routing-related settings, captured before a preset applies."""

    audio_output_device_index: int = -1
    audio_monitor_device_index: int = -1
    audio_output_device_sample_rate: int = -1
    audio_monitor_device_sample_rate: int = -1
    default_chunk_sec: float | None = None
    extra_frame_sec: float = 0.5


class RoutingState(BaseModel):
    active_preset: PresetId | None = None
    applied_at: str | None = None
    previous: RoutingSnapshot | None = None  # undo target; None = nothing to undo


class RoutingPreset(BaseModel):
    id: PresetId
    label: str
    description: str
    chunk_sec: float
    extra_frame_sec: float
    output_sample_rate: int
    monitor: Literal["headphones", "off", "keep"]
    instructions: list[str]  # may contain {cable_mic} = name to pick in the app


PRESETS: dict[str, RoutingPreset] = {
    p.id: p
    for p in (
        RoutingPreset(
            id="discord",
            label="Discord",
            description="Voice chat through a virtual cable; monitor on headphones.",
            chunk_sec=0.35,
            extra_frame_sec=0.35,
            output_sample_rate=48000,
            monitor="headphones",
            instructions=[
                "In Discord: User Settings → Voice & Video → Input Device → {cable_mic}.",
                "Turn OFF Echo Cancellation, Noise Suppression and Automatic Gain Control — they fight the converted voice.",
                "Set Input Sensitivity manually (disable 'Automatically determine input sensitivity') and lower the threshold until speech registers.",
                "Keep Discord's Output Device on your headphones, not on the virtual cable.",
            ],
        ),
        RoutingPreset(
            id="obs",
            label="OBS Studio",
            description="Streaming/recording; monitor off by default to avoid double audio.",
            chunk_sec=0.5,
            extra_frame_sec=0.5,
            output_sample_rate=48000,
            monitor="off",
            instructions=[
                "In OBS: add an 'Audio Input Capture' source and choose {cable_mic}.",
                "In OBS Settings → Audio, set the sample rate to 48 kHz to match this preset.",
                "Leave that source's monitoring OFF (Edit → Advanced Audio Properties) or you will hear yourself twice.",
                "Mute/remove your real microphone source so only the converted voice is broadcast.",
            ],
        ),
        RoutingPreset(
            id="vrchat",
            label="VRChat",
            description="Low-latency in-game voice; monitor on headphones/headset.",
            chunk_sec=0.3,
            extra_frame_sec=0.3,
            output_sample_rate=48000,
            monitor="headphones",
            instructions=[
                "In VRChat: Settings → Audio → Microphone → {cable_mic}.",
                "Lower the Mic Activation Threshold and disable noise suppression if your voice cuts out.",
                "Use headphones or the headset speakers — open speakers will echo into your real mic.",
                "If friends hear you late, lower Chunk in VCClient; if it crackles, raise it.",
            ],
        ),
        RoutingPreset(
            id="generic",
            label="Generic / other app",
            description="Any app that lets you pick a microphone device.",
            chunk_sec=0.4,
            extra_frame_sec=0.4,
            output_sample_rate=48000,
            monitor="keep",
            instructions=[
                "In the target app, choose {cable_mic} as the microphone / input device.",
                "Disable the app's echo cancellation, noise suppression and auto-gain if it has them.",
                "Keep the app's output on your headphones.",
            ],
        ),
    )
}

VIRTUAL_CABLE_HINT = (
    "No virtual audio cable was detected. Install VB-CABLE (free, vb-audio.com) "
    "or Voicemeeter, reboot if asked, then re-detect devices. Without one, other "
    "apps cannot hear the converted voice as a microphone."
)


def _name(device: dict) -> str:
    return str(device.get("name") or "")


def _kind(device: dict) -> str | None:
    kind = device.get("virtual_mic_kind")
    if kind:
        return str(kind)
    name = _name(device).lower()  # mirror AudioDevice.virtual_mic_kind
    if any(s in name for s in ("vb-audio", "vb-cable", "cable input", "cable output")):
        return "vb-cable"
    if "voicemeeter" in name:
        return "voicemeeter"
    if "virtual" in name and ("mic" in name or "audio" in name):
        return "virtual"
    return None


def cable_mic_name(output_device: dict | None) -> str:
    """Name of the recording side the target app should select as its mic."""
    if not output_device:
        return "the virtual cable output (e.g. CABLE Output)"
    name = _name(output_device).lower()
    if "voicemeeter" in name:
        return "Voicemeeter Output"
    if "cable" in name or "vb-" in name:
        return "CABLE Output"
    return f"the recording side of {_name(output_device)}"


def detect_virtual_cable(outputs: list[dict]) -> dict | None:
    """Best output device to send converted audio into, or None.

    Prefers the playback side of a known cable; a 'CABLE Output' entry in the
    output list is the wrong direction and is only a last resort.
    """

    def rank(device: dict) -> int | None:
        name = _name(device).lower()
        if "cable input" in name:
            return 0
        if "voicemeeter" in name and ("input" in name or "vaio" in name):
            return 1
        if _kind(device) and "cable output" not in name and "voicemeeter output" not in name:
            return 2
        if _kind(device):
            return 3
        return None

    ranked = [(rank(d), i, d) for i, d in enumerate(outputs or [])]
    candidates = [(r, i, d) for r, i, d in ranked if r is not None]
    if not candidates:
        return None
    return min(candidates, key=lambda t: (t[0], t[1]))[2]


_HEADPHONE_WORDS = ("headphone", "headset", "earbud", "airpods", "buds", "wh-", "wf-")
_SPEAKER_WORDS = ("speaker", "realtek", "hdmi", "display", "monitor", "tv", "soundbar")


def classify_listening(device: dict | None) -> Literal["headphones", "speakers", "unknown"]:
    if not device:
        return "unknown"
    name = _name(device).lower()
    if any(w in name for w in _HEADPHONE_WORDS):
        return "headphones"
    if any(w in name for w in _SPEAKER_WORDS):
        return "speakers"
    return "unknown"


def echo_warning(listening: str, monitor_device: dict | None = None) -> str | None:
    kind = listening if listening in ("headphones", "speakers") else classify_listening(monitor_device)
    if kind == "speakers":
        return (
            "You are monitoring on speakers: your microphone will pick up the converted "
            "voice and feed it back (echo/feedback), and other people may hear themselves. "
            "Headphones are strongly recommended."
        )
    if kind == "unknown":
        return "If you listen on speakers instead of headphones, expect echo/feedback into your microphone."
    return None


def wizard_status(state: WizardState, *, model_count: int, has_selected_model: bool) -> dict:
    """First-run detection. Existing users (models + a selected model) who
    predate the wizard are not forced through it; anyone can re-run it."""
    reasons: list[str] = []
    if state.completed:
        reasons.append("already_completed")
    if state.skipped:
        reasons.append("previously_skipped")
    if model_count <= 0:
        reasons.append("no_models_installed")
    if not has_selected_model:
        reasons.append("no_model_selected")
    existing_user = model_count > 0 and has_selected_model
    needs = not state.completed and not state.skipped and not existing_user
    return {
        "needs_wizard": needs,
        "first_run": needs and model_count <= 0,
        "existing_user": existing_user,
        "reasons": reasons,
        "steps": list(WIZARD_STEPS),
        "state": state.model_dump(),
    }


def valid_step(step: str) -> str:
    return step if step in _STEP_IDS else "welcome"


def snapshot_from_settings(settings: dict) -> RoutingSnapshot:
    return RoutingSnapshot(
        **{f: settings.get(f) for f in ROUTING_FIELDS if settings.get(f) is not None or f == "default_chunk_sec"}
    )


def _pick_monitor(
    preset: RoutingPreset, outputs: list[dict], current: RoutingSnapshot, cable: dict | None
) -> tuple[int, list[str]]:
    warnings: list[str] = []
    if preset.monitor == "off":
        return -1, warnings
    cable_index = cable.get("index") if cable else None
    by_index = {d.get("index"): d for d in outputs}
    current_device = by_index.get(current.audio_monitor_device_index)
    if (
        current.audio_monitor_device_index >= 0
        and current_device is not None
        and current.audio_monitor_device_index != cable_index
        and not _kind(current_device)
        # A headphones preset moves monitoring off known speakers (echo risk);
        # unknown/headphone current devices are kept as the user chose them.
        and not (preset.monitor == "headphones" and classify_listening(current_device) == "speakers")
    ):
        return current.audio_monitor_device_index, warnings
    headphones = next((d for d in outputs if classify_listening(d) == "headphones" and not _kind(d)), None)
    if headphones is not None:
        return int(headphones["index"]), warnings
    if preset.monitor == "keep" and current.audio_monitor_device_index != cable_index:
        return current.audio_monitor_device_index, warnings
    warnings.append(
        "No headphone-like monitor device found; monitor left on system default (-1). "
        "Pick your headphones as the monitor device to hear yourself safely."
    )
    return -1, warnings


def plan_routing(
    preset_id: str,
    *,
    outputs: list[dict],
    current: RoutingSnapshot,
    monitor_override: int | None = None,
    apply_chunk: bool = True,
) -> dict:
    """Compute (but do not apply) what a preset would change."""
    preset = PRESETS.get(preset_id)
    if preset is None:
        raise ValueError(f"Unknown routing preset: {preset_id}")
    outputs = outputs or []
    cable = detect_virtual_cable(outputs)
    warnings: list[str] = []
    if cable is None:
        warnings.append(VIRTUAL_CABLE_HINT)
    monitor_index, monitor_warnings = _pick_monitor(preset, outputs, current, cable)
    warnings += monitor_warnings
    if monitor_override is not None:
        monitor_index = monitor_override
        if cable is not None and monitor_override == cable.get("index"):
            warnings.append("Monitor is set to the virtual cable itself — you will not hear yourself.")
    monitor_device = next((d for d in outputs if d.get("index") == monitor_index), None)
    warning = echo_warning("unknown", monitor_device)
    if warning and preset.monitor != "off":
        warnings.append(warning)

    updates: dict = {
        "audio_output_device_index": int(cable["index"]) if cable else current.audio_output_device_index,
        "audio_monitor_device_index": monitor_index,
        "audio_output_device_sample_rate": preset.output_sample_rate,
        "audio_monitor_device_sample_rate": preset.output_sample_rate if monitor_index >= 0 else -1,
    }
    if apply_chunk:
        updates["default_chunk_sec"] = preset.chunk_sec
        updates["extra_frame_sec"] = preset.extra_frame_sec
    mic_name = cable_mic_name(cable)
    return {
        "preset": preset.model_dump(),
        "can_apply": cable is not None,
        "virtual_cable": cable,
        "cable_mic_name": mic_name,
        "monitor_device": monitor_device,
        "updates": updates,
        "current": current.model_dump(),
        "warnings": warnings,
        "instructions": [line.format(cable_mic=mic_name) for line in preset.instructions],
    }
