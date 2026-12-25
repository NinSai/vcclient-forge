"""One-click OBS stream setup (batch6 feature 13) — additive, opt-in.

Creates/configures a namespaced OBS scene via obs-websocket v5:

    Scene:  "VCClient Forge Stream"            (configurable, must keep prefix)
    Inputs: "VCClient Forge Converted Voice"   Audio Input Capture on the
                                               virtual-cable recording side
                                               (e.g. CABLE Output), unmuted
            "VCClient Forge Microphone (raw)"  Audio Input Capture, MUTED so
                                               the raw voice never doubles
            "VCClient Forge Captions"          optional text source
            "VCClient Forge Nameplate"         optional text source

Guarantees:
- Idempotent: existing scene/inputs/scene-items are detected and reused;
  re-running only re-asserts mute/device/text settings, never duplicates.
- Only namespaced ("VCClient Forge ...") objects are created, modified or
  removed. Undo removes exactly those inputs, then the scene only if it is
  empty afterwards (user sources added later keep the scene alive). The one
  opt-in exception is ``mute_other_mic_inputs`` (default off): other audio
  capture inputs are muted on apply and their previous mute state is
  recorded in the state file and restored on undo.
- Before any mutation, a JSON snapshot of the current OBS state (version,
  scene collection, scenes + items, inputs + settings + mute) is written
  to ``<backup_dir>/obs-stream-backup-<timestamp>.json``. If the snapshot
  cannot be written, apply aborts before touching OBS.
- OBS not running / wrong password / timeout -> StreamSetupError with a
  clear message. Nothing here runs automatically, blocks conversion, or
  touches audio devices; every entry point is an explicit user action.

Transport note: ``domain/obs.py``'s ``run_requests`` discards
``responseData`` (it was built for fire-and-forget automation), so reads
(GetSceneList/GetInputList/...) cannot go through it. ``ObsSessionClient``
below reuses obs.py's auth/opcode/request builders and mirrors its
handshake, but returns response data and keeps one connection for a whole
preview/apply/undo sequence. Tests inject a mock with the same
``connect() -> conn.request(type, data) -> dict`` shape.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, field_validator

from vcclient.logger import logger

from . import obs as _obs
from .scenes import ObsSettings
from .wizard_routing import VIRTUAL_CABLE_HINT, cable_mic_name, detect_virtual_cable

NAMESPACE = "VCClient Forge"
DEFAULT_SCENE_NAME = f"{NAMESPACE} Stream"
VOICE_INPUT_NAME = f"{NAMESPACE} Converted Voice"
MIC_INPUT_NAME = f"{NAMESPACE} Microphone (raw)"
CAPTIONS_INPUT_NAME = f"{NAMESPACE} Captions"
NAMEPLATE_INPUT_NAME = f"{NAMESPACE} Nameplate"
OWN_INPUT_NAMES = (VOICE_INPUT_NAME, MIC_INPUT_NAME, CAPTIONS_INPUT_NAME, NAMEPLATE_INPUT_NAME)

AUDIO_INPUT_KIND = "wasapi_input_capture"  # Windows-first, like the app
TEXT_INPUT_KINDS = ("text_gdiplus_v2", "text_ft2_source_v2")  # Windows, then fallback
_AUDIO_KIND_HINTS = ("wasapi_input_capture", "pulse_input_capture", "coreaudio_input_capture", "alsa_input_capture")

# Serialize preview/apply/undo so two clicks cannot interleave OBS mutations.
_LOCK = threading.Lock()


class StreamSetupError(Exception):
    """User-facing failure (OBS down, auth, backup write, ...)."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


class StreamSetupOptions(BaseModel):
    scene_name: str = DEFAULT_SCENE_NAME
    include_mic_source: bool = True  # raw mic source, created muted
    include_captions: bool = False
    caption_text: str = ""
    include_nameplate: bool = False
    nameplate_text: str = ""
    switch_to_scene: bool = False  # never hijack the program scene by default
    mute_other_mic_inputs: bool = False  # opt-in; restored on undo
    cable_mic_name: str | None = None  # override OBS device match, e.g. "CABLE Output"

    @field_validator("scene_name")
    @classmethod
    def _scene_namespaced(cls, v: str) -> str:
        v = " ".join(str(v).split())[:80]
        if not v.startswith(NAMESPACE):
            raise ValueError(f"scene name must start with {NAMESPACE!r} so undo only touches our own scene")
        return v

    @field_validator("caption_text", "nameplate_text")
    @classmethod
    def _text_bounded(cls, v: str) -> str:
        return str(v)[:500]


def is_own_name(name: object) -> bool:
    return isinstance(name, str) and name.startswith(NAMESPACE)


# --- transport ---------------------------------------------------------------


class ObsConnection(Protocol):
    def request(self, request_type: str, data: dict | None = None) -> dict: ...


class ObsClient(Protocol):
    def connect(self) -> Any: ...  # context manager yielding ObsConnection


class _WsConnection:
    """One obs-websocket v5 connection; request() returns responseData."""

    def __init__(self, settings: ObsSettings, password: str, timeout: float) -> None:
        self._settings, self._password, self._timeout = settings, password, timeout
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ws: Any = None

    def __enter__(self) -> _WsConnection:
        self._loop = asyncio.new_event_loop()
        try:
            self._loop.run_until_complete(self._open())
        except BaseException:
            self._loop.close()
            self._loop = None
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        if self._loop is not None:
            try:
                if self._ws is not None:
                    self._loop.run_until_complete(asyncio.wait_for(self._ws.close(), 2))
            except Exception:
                pass
            self._loop.close()
            self._loop = None
            self._ws = None

    async def _open(self) -> None:
        try:
            import websockets
        except ImportError as exc:
            raise StreamSetupError(
                "obs_unavailable", "The websockets package is unavailable; OBS setup is disabled."
            ) from exc
        uri = f"ws://{self._settings.host}:{self._settings.port}"
        try:
            self._ws = await websockets.connect(uri, open_timeout=self._timeout, close_timeout=2)
            hello = json.loads(await asyncio.wait_for(self._ws.recv(), self._timeout))
            if hello.get("op") != _obs.OP_HELLO:
                raise StreamSetupError("obs_unavailable", "Unexpected greeting from OBS — is obs-websocket v5 enabled?")
            identify: dict[str, Any] = {"rpcVersion": 1}
            auth = (hello.get("d") or {}).get("authentication")
            if auth:
                if not self._password:
                    raise StreamSetupError(
                        "obs_auth", "OBS requires a websocket password. Set it in the Scenes / OBS panel first."
                    )
                identify["authentication"] = _obs.auth_string(self._password, auth["salt"], auth["challenge"])
            await self._ws.send(json.dumps({"op": _obs.OP_IDENTIFY, "d": identify}))
            identified = json.loads(await asyncio.wait_for(self._ws.recv(), self._timeout))
            if identified.get("op") != _obs.OP_IDENTIFIED:
                raise StreamSetupError("obs_auth", "OBS authentication failed — check the websocket password.")
        except StreamSetupError:
            raise
        except Exception as exc:
            raise StreamSetupError(
                "obs_unavailable",
                f"Could not connect to OBS at {self._settings.host}:{self._settings.port} ({exc}). "
                "Start OBS Studio and enable Tools → WebSocket Server Settings, then retry. "
                "Voice conversion is unaffected.",
            ) from exc

    def request(self, request_type: str, data: dict | None = None) -> dict:
        if self._loop is None or self._ws is None:
            raise StreamSetupError("obs_unavailable", "OBS connection is not open.")
        try:
            return self._loop.run_until_complete(self._request(request_type, data or {}))
        except StreamSetupError:
            raise
        except Exception as exc:
            raise StreamSetupError("obs_unavailable", f"OBS request {request_type} failed: {exc}") from exc

    async def _request(self, request_type: str, data: dict) -> dict:
        request_id = uuid.uuid4().hex
        await self._ws.send(json.dumps(_obs.build_request(request_type, request_id, data)))
        while True:  # skip events until our response arrives
            message = json.loads(await asyncio.wait_for(self._ws.recv(), self._timeout))
            if message.get("op") != _obs.OP_REQUEST_RESPONSE:
                continue
            body = message.get("d") or {}
            if body.get("requestId") not in (None, request_id):
                continue
            status = body.get("requestStatus") or {}
            if not status.get("result"):
                raise StreamSetupError(
                    "obs_request_failed",
                    f"OBS rejected {request_type}: {status.get('comment') or status.get('code') or 'unknown error'}",
                )
            return body.get("responseData") or {}


class ObsSessionClient:
    """Production client; one connection per preview/apply/undo call."""

    def __init__(self, settings: ObsSettings, password: str, timeout: float = 5.0) -> None:
        self._settings, self._password, self._timeout = settings, password, timeout

    @contextmanager
    def connect(self) -> Iterator[_WsConnection]:
        with _WsConnection(self._settings, self._password, self._timeout) as conn:
            yield conn


# --- state snapshot / planning -------------------------------------------------


def _safe_request(conn: ObsConnection, request_type: str, data: dict | None = None) -> dict | None:
    try:
        return conn.request(request_type, data)
    except StreamSetupError:
        return None


def read_obs_state(conn: ObsConnection) -> dict:
    """Scene/input inventory used for planning, backup and undo."""
    scenes_data = conn.request("GetSceneList")
    inputs_data = conn.request("GetInputList")
    scenes = [s.get("sceneName") for s in scenes_data.get("scenes") or [] if isinstance(s, dict)]
    inputs = [
        {
            "inputName": i.get("inputName"),
            "inputKind": i.get("inputKind"),
            "unversionedInputKind": i.get("unversionedInputKind"),
        }
        for i in inputs_data.get("inputs") or []
        if isinstance(i, dict)
    ]
    return {
        "scenes": [s for s in scenes if s],
        "current_program_scene": scenes_data.get("currentProgramSceneName"),
        "current_preview_scene": scenes_data.get("currentPreviewSceneName"),
        "inputs": inputs,
    }


def _scene_item_names(conn: ObsConnection, scene_name: str) -> list[str]:
    data = _safe_request(conn, "GetSceneItemList", {"sceneName": scene_name}) or {}
    return [i["sourceName"] for i in data.get("sceneItems") or [] if isinstance(i, dict) and i.get("sourceName")]


def _desired_inputs(options: StreamSetupOptions) -> list[dict]:
    desired = [
        {"name": VOICE_INPUT_NAME, "kind": "audio", "muted": False, "role": "converted_voice"},
    ]
    if options.include_mic_source:
        desired.append({"name": MIC_INPUT_NAME, "kind": "audio", "muted": True, "role": "raw_microphone"})
    if options.include_captions:
        desired.append(
            {
                "name": CAPTIONS_INPUT_NAME,
                "kind": "text",
                "muted": None,
                "role": "captions",
                "text": options.caption_text,
            }
        )
    if options.include_nameplate:
        desired.append(
            {
                "name": NAMEPLATE_INPUT_NAME,
                "kind": "text",
                "muted": None,
                "role": "nameplate",
                "text": options.nameplate_text,
            }
        )
    return desired


def resolve_cable_mic(
    options: StreamSetupOptions, output_devices: list[dict] | None
) -> tuple[str | None, dict | None, list[str]]:
    """(OBS device name to match, detected cable output device, warnings)."""
    warnings: list[str] = []
    cable = detect_virtual_cable(output_devices or [])
    if options.cable_mic_name and options.cable_mic_name.strip():
        return options.cable_mic_name.strip(), cable, warnings
    if cable is None:
        warnings.append(VIRTUAL_CABLE_HINT)
        warnings.append(
            "Setup can still create the scene; the converted-voice source will use OBS's default "
            "device until you point it at the virtual cable output in OBS."
        )
        return None, None, warnings
    return cable_mic_name(cable), cable, warnings


def build_plan(options: StreamSetupOptions, state: dict, scene_items: list[str], cable_mic: str | None) -> list[dict]:
    """Dry-run action list. Pure: same inputs -> same plan (preview == apply)."""
    actions: list[dict] = [
        {
            "action": "backup",
            "target": "OBS scene collection snapshot",
            "status": "will_create",
            "detail": "Export current scenes/inputs/settings to a JSON file before changing anything.",
        }
    ]
    scene_exists = options.scene_name in state["scenes"]
    actions.append(
        {
            "action": "create_scene" if not scene_exists else "reuse_scene",
            "target": options.scene_name,
            "status": "will_create" if not scene_exists else "exists",
            "detail": "Scene already exists; it will be reused, not duplicated."
            if scene_exists
            else "Create the stream scene.",
        }
    )
    existing_inputs = {i["inputName"] for i in state["inputs"]}
    for desired in _desired_inputs(options):
        name = desired["name"]
        if name not in existing_inputs:
            detail = {
                "converted_voice": f"Audio Input Capture on {cable_mic or 'the virtual cable output (default device for now)'}, unmuted.",
                "raw_microphone": "Audio Input Capture on the default microphone, created MUTED so only the converted voice is broadcast.",
                "captions": "Text source for captions (edit the text in OBS or re-run setup).",
                "nameplate": "Text source for your nameplate.",
            }[desired["role"]]
            actions.append({"action": "create_input", "target": name, "status": "will_create", "detail": detail})
        elif scene_exists and name not in scene_items:
            actions.append(
                {
                    "action": "add_to_scene",
                    "target": name,
                    "status": "will_update",
                    "detail": "Input exists but is not in the scene; add it (no duplicate input).",
                }
            )
        else:
            actions.append(
                {
                    "action": "reuse_input",
                    "target": name,
                    "status": "exists",
                    "detail": "Already set up; device/mute/text settings will be re-asserted.",
                }
            )
    if options.mute_other_mic_inputs:
        others = [
            i["inputName"] for i in state["inputs"] if i["inputName"] not in OWN_INPUT_NAMES and _is_audio_capture(i)
        ]
        actions.append(
            {
                "action": "mute_other_mic_inputs",
                "target": ", ".join(others) or "(none found)",
                "status": "will_update" if others else "exists",
                "detail": "Mute non-VCClient microphone inputs so the raw voice cannot leak; undo restores their previous mute state.",
            }
        )
    if options.switch_to_scene:
        actions.append(
            {
                "action": "switch_scene",
                "target": options.scene_name,
                "status": "will_update",
                "detail": f"Switch OBS program scene from {state.get('current_program_scene') or '?'} to the stream scene.",
            }
        )
    return actions


def _is_audio_capture(input_info: dict) -> bool:
    kind = str(input_info.get("unversionedInputKind") or input_info.get("inputKind") or "")
    return any(hint in kind for hint in _AUDIO_KIND_HINTS)


def _match_obs_device(conn: ObsConnection, input_name: str, wanted: str | None) -> str | None:
    """Find the OBS device_id whose label matches the cable mic name."""
    if not wanted:
        return None
    data = _safe_request(
        conn, "GetInputPropertiesListPropertyItems", {"inputName": input_name, "propertyName": "device_id"}
    )
    if not data:
        return None
    wanted_norm = re.sub(r"[^a-z0-9]", "", wanted.lower())
    fallback: str | None = None
    for item in data.get("propertyItems") or []:
        if not isinstance(item, dict):
            continue
        label = str(item.get("itemName") or "")
        value = item.get("itemValue")
        if not isinstance(value, str) or not value:
            continue
        label_norm = re.sub(r"[^a-z0-9]", "", label.lower())
        if wanted_norm and wanted_norm in label_norm:
            return value
        if fallback is None and ("cableoutput" in label_norm or "voicemeeteroutput" in label_norm):
            fallback = value
    return fallback


# --- backup + state file -------------------------------------------------------


def build_backup_snapshot(conn: ObsConnection, state: dict) -> dict:
    """Full read-only snapshot; per-item failures are recorded, not fatal."""
    snapshot: dict[str, Any] = {
        "kind": "vcclient-forge-obs-stream-backup",
        "schema_version": 1,
        "created_at": datetime.now(UTC).isoformat(),
        "version": _safe_request(conn, "GetVersion"),
        "scene_collections": _safe_request(conn, "GetSceneCollectionList"),
        "current_program_scene": state.get("current_program_scene"),
        "current_preview_scene": state.get("current_preview_scene"),
        "scenes": [],
        "inputs": [],
    }
    for scene_name in state["scenes"]:
        items = _safe_request(conn, "GetSceneItemList", {"sceneName": scene_name}) or {}
        snapshot["scenes"].append({"sceneName": scene_name, "sceneItems": items.get("sceneItems") or []})
    for input_info in state["inputs"]:
        name = input_info["inputName"]
        entry = dict(input_info)
        settings = _safe_request(conn, "GetInputSettings", {"inputName": name}) or {}
        entry["inputSettings"] = settings.get("inputSettings")
        mute = _safe_request(conn, "GetInputMute", {"inputName": name})
        entry["inputMuted"] = mute.get("inputMuted") if mute else None
        snapshot["inputs"].append(entry)
    return snapshot


def write_backup(snapshot: dict, backup_dir: Path) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = backup_dir / f"obs-stream-backup-{stamp}.json"
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        if path.exists():  # same-second re-run: never overwrite a backup
            path = backup_dir / f"obs-stream-backup-{stamp}-{uuid.uuid4().hex[:6]}.json"
        path.write_text(json.dumps(snapshot, indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError as exc:
        raise StreamSetupError(
            "backup_failed", f"Could not write the OBS backup snapshot to {path} ({exc}); nothing was changed in OBS."
        ) from exc
    return path


def _state_path(backup_dir: Path) -> Path:
    return backup_dir / "stream_setup_state.json"


def _read_state_file(backup_dir: Path) -> dict:
    try:
        data = json.loads(_state_path(backup_dir).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except OSError, ValueError:
        return {}


def _write_state_file(backup_dir: Path, state: dict) -> None:
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        _state_path(backup_dir).write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError as exc:  # undo still works from live OBS names; only mute-restore is lost
        logger.warning("stream setup: could not write state file: %s", exc)


# --- preview / apply / undo ----------------------------------------------------


def preview(client: ObsClient, options: StreamSetupOptions, output_devices: list[dict] | None = None) -> dict:
    """Dry-run: read OBS, return the action list. Mutates nothing."""
    cable_mic, cable, warnings = resolve_cable_mic(options, output_devices)
    with _LOCK, client.connect() as conn:
        state = read_obs_state(conn)
        items = _scene_item_names(conn, options.scene_name) if options.scene_name in state["scenes"] else []
        return {
            "dry_run": True,
            "connected": True,
            "scene_name": options.scene_name,
            "current_program_scene": state.get("current_program_scene"),
            "scenes": state["scenes"],
            "inputs": [i["inputName"] for i in state["inputs"]],
            "virtual_cable": cable,
            "cable_mic_name": cable_mic,
            "actions": build_plan(options, state, items, cable_mic),
            "warnings": warnings,
        }


def _create_input(conn: ObsConnection, options: StreamSetupOptions, desired: dict) -> None:
    if desired["kind"] == "text":
        last_error: StreamSetupError | None = None
        for kind in TEXT_INPUT_KINDS:
            try:
                conn.request(
                    "CreateInput",
                    {
                        "sceneName": options.scene_name,
                        "inputName": desired["name"],
                        "inputKind": kind,
                        "inputSettings": {"text": desired.get("text") or ""},
                        "sceneItemEnabled": True,
                    },
                )
                return
            except StreamSetupError as exc:
                last_error = exc
        raise last_error or StreamSetupError("obs_request_failed", f"Could not create text source {desired['name']}")
    conn.request(
        "CreateInput",
        {
            "sceneName": options.scene_name,
            "inputName": desired["name"],
            "inputKind": AUDIO_INPUT_KIND,
            "inputSettings": {},
            "sceneItemEnabled": True,
        },
    )


def apply(
    client: ObsClient,
    options: StreamSetupOptions,
    *,
    backup_dir: Path,
    output_devices: list[dict] | None = None,
) -> dict:
    """Backup first, then create/configure. Idempotent; own names only."""
    cable_mic, cable, warnings = resolve_cable_mic(options, output_devices)
    results: list[dict] = []
    with _LOCK, client.connect() as conn:
        state = read_obs_state(conn)
        backup_path = write_backup(build_backup_snapshot(conn, state), backup_dir)
        results.append(
            {
                "action": "backup",
                "target": str(backup_path),
                "status": "done",
                "detail": "Snapshot of scenes/inputs/settings before changes.",
            }
        )

        if options.scene_name not in state["scenes"]:
            conn.request("CreateScene", {"sceneName": options.scene_name})
            results.append({"action": "create_scene", "target": options.scene_name, "status": "done", "detail": ""})
        else:
            results.append({"action": "reuse_scene", "target": options.scene_name, "status": "exists", "detail": ""})

        items = _scene_item_names(conn, options.scene_name)
        existing_inputs = {i["inputName"] for i in state["inputs"]}
        for desired in _desired_inputs(options):
            name = desired["name"]
            if name not in existing_inputs:
                _create_input(conn, options, desired)
                results.append({"action": "create_input", "target": name, "status": "done", "detail": ""})
            elif name not in items:
                conn.request(
                    "CreateSceneItem", {"sceneName": options.scene_name, "sourceName": name, "sceneItemEnabled": True}
                )
                results.append({"action": "add_to_scene", "target": name, "status": "done", "detail": ""})
            else:
                results.append({"action": "reuse_input", "target": name, "status": "exists", "detail": ""})

            if desired["role"] == "converted_voice":
                device_id = _match_obs_device(conn, name, cable_mic)
                if device_id:
                    conn.request(
                        "SetInputSettings",
                        {"inputName": name, "inputSettings": {"device_id": device_id}, "overlay": True},
                    )
                    results.append(
                        {
                            "action": "set_device",
                            "target": name,
                            "status": "done",
                            "detail": f"Device set to {cable_mic}.",
                        }
                    )
                else:
                    warnings.append(
                        f"Could not find {cable_mic or 'a virtual cable output'} in OBS's device list for "
                        f"{name!r}; set its device manually in OBS (double-click the source)."
                    )
                    results.append(
                        {
                            "action": "set_device",
                            "target": name,
                            "status": "skipped",
                            "detail": "No matching OBS device found; left on current/default device.",
                        }
                    )
            if desired["kind"] == "text" and (desired.get("text") or ""):
                conn.request(
                    "SetInputSettings", {"inputName": name, "inputSettings": {"text": desired["text"]}, "overlay": True}
                )
            if desired["muted"] is not None:
                conn.request("SetInputMute", {"inputName": name, "inputMuted": desired["muted"]})
                results.append(
                    {
                        "action": "set_mute",
                        "target": name,
                        "status": "done",
                        "detail": "Muted (raw voice stays off air)." if desired["muted"] else "Unmuted.",
                    }
                )

        muted_others: dict[str, bool] = {}
        if options.mute_other_mic_inputs:
            for input_info in state["inputs"]:
                name = input_info["inputName"]
                if name in OWN_INPUT_NAMES or not _is_audio_capture(input_info):
                    continue
                mute = _safe_request(conn, "GetInputMute", {"inputName": name}) or {}
                muted_others[name] = bool(mute.get("inputMuted"))
                conn.request("SetInputMute", {"inputName": name, "inputMuted": True})
                results.append(
                    {
                        "action": "mute_other_mic_input",
                        "target": name,
                        "status": "done",
                        "detail": "Previous mute state recorded for undo.",
                    }
                )

        previous_program_scene = state.get("current_program_scene")
        if options.switch_to_scene:
            conn.request("SetCurrentProgramScene", {"sceneName": options.scene_name})
            results.append({"action": "switch_scene", "target": options.scene_name, "status": "done", "detail": ""})

        prior = _read_state_file(backup_dir)
        _write_state_file(
            backup_dir,
            {
                "scene_name": options.scene_name,
                "applied_at": datetime.now(UTC).isoformat(),
                "backup_path": str(backup_path),
                "previous_program_scene": previous_program_scene
                if options.switch_to_scene
                else prior.get("previous_program_scene"),
                # Keep the earliest recorded mute states across re-runs.
                "muted_others": {**muted_others, **(prior.get("muted_others") or {})}
                if muted_others
                else (prior.get("muted_others") or {}),
            },
        )
        return {
            "dry_run": False,
            "connected": True,
            "scene_name": options.scene_name,
            "backup_path": str(backup_path),
            "virtual_cable": cable,
            "cable_mic_name": cable_mic,
            "results": results,
            "warnings": warnings,
            "undo_available": True,
        }


def undo(client: ObsClient, *, backup_dir: Path, scene_name: str = DEFAULT_SCENE_NAME) -> dict:
    """Remove only our namespaced inputs/scene; restore recorded mute state."""
    if not is_own_name(scene_name):
        raise StreamSetupError("invalid_scene_name", f"Undo only removes {NAMESPACE!r} scenes.")
    saved = _read_state_file(backup_dir)
    results: list[dict] = []
    with _LOCK, client.connect() as conn:
        state = read_obs_state(conn)
        for input_info in state["inputs"]:
            name = input_info["inputName"]
            if name in OWN_INPUT_NAMES:  # exact own names only, never user sources
                conn.request("RemoveInput", {"inputName": name})
                results.append({"action": "remove_input", "target": name, "status": "done", "detail": ""})
        for name, was_muted in (saved.get("muted_others") or {}).items():
            if name in OWN_INPUT_NAMES or name not in {i["inputName"] for i in state["inputs"]}:
                continue
            if _safe_request(conn, "SetInputMute", {"inputName": name, "inputMuted": bool(was_muted)}) is not None:
                results.append(
                    {
                        "action": "restore_mute",
                        "target": name,
                        "status": "done",
                        "detail": f"Restored to {'muted' if was_muted else 'unmuted'}.",
                    }
                )
        scene_removed = False
        if scene_name in state["scenes"]:
            remaining = [n for n in _scene_item_names(conn, scene_name) if n not in OWN_INPUT_NAMES]
            if remaining:
                results.append(
                    {
                        "action": "keep_scene",
                        "target": scene_name,
                        "status": "skipped",
                        "detail": f"Scene kept: it still contains your sources ({', '.join(remaining)}).",
                    }
                )
            else:
                conn.request("RemoveScene", {"sceneName": scene_name})
                scene_removed = True
                results.append({"action": "remove_scene", "target": scene_name, "status": "done", "detail": ""})
        previous = saved.get("previous_program_scene")
        if previous and previous != scene_name and previous in state["scenes"]:
            if _safe_request(conn, "SetCurrentProgramScene", {"sceneName": previous}) is not None:
                results.append({"action": "restore_program_scene", "target": previous, "status": "done", "detail": ""})
        _write_state_file(
            backup_dir, {"undone_at": datetime.now(UTC).isoformat(), "backup_path": saved.get("backup_path")}
        )
        return {
            "connected": True,
            "scene_name": scene_name,
            "scene_removed": scene_removed,
            "backup_path": saved.get("backup_path"),
            "results": results,
            "warnings": [] if results else ["Nothing to undo: no VCClient Forge sources found in OBS."],
        }


def status_snapshot(backup_dir: Path) -> dict:
    """Local (no OBS connection) status: names, last apply/undo, backup."""
    saved = _read_state_file(backup_dir)
    return {
        "namespace": NAMESPACE,
        "default_scene_name": DEFAULT_SCENE_NAME,
        "own_inputs": list(OWN_INPUT_NAMES),
        "last_applied_at": saved.get("applied_at"),
        "last_undone_at": saved.get("undone_at"),
        "last_backup_path": saved.get("backup_path"),
        "backup_dir": str(backup_dir),
    }
