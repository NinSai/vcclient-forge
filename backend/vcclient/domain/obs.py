"""Minimal OBS WebSocket v5 client (opt-in, best-effort).

Uses the `websockets` package already in the lockfile via uvicorn[standard];
imported lazily so a missing package only disables OBS features. The OBS
password lives in a separate file next to the settings file, is never
returned by the API, and failures here never block conversion.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import threading
from pathlib import Path

from vcclient.logger import logger

from .scenes import ObsSettings

# obs-websocket v5 opcodes
OP_HELLO, OP_IDENTIFY, OP_IDENTIFIED, OP_REQUEST, OP_REQUEST_RESPONSE = 0, 1, 2, 6, 7


def auth_string(password: str, salt: str, challenge: str) -> str:
    """obs-websocket v5 authentication: base64(sha256(base64(sha256(pw+salt)) + challenge))."""
    secret = base64.b64encode(hashlib.sha256((password + salt).encode()).digest()).decode()
    return base64.b64encode(hashlib.sha256((secret + challenge).encode()).digest()).decode()


def build_request(request_type: str, request_id: str, data: dict | None = None) -> dict:
    return {"op": OP_REQUEST, "d": {"requestType": request_type, "requestId": request_id, "requestData": data or {}}}


def scene_request(scene_name: str, request_id: str = "scene") -> dict:
    return build_request("SetCurrentProgramScene", request_id, {"sceneName": scene_name})


def input_mute_request(input_name: str, muted: bool, request_id: str = "mute") -> dict:
    return build_request("SetInputMute", request_id, {"inputName": input_name, "inputMuted": muted})


def input_volume_request(input_name: str, volume_db: float, request_id: str = "volume") -> dict:
    return build_request("SetInputVolume", request_id, {"inputName": input_name, "inputVolumeDb": volume_db})


class ObsError(Exception):
    pass


async def _run_requests(settings: ObsSettings, password: str, requests: list[dict], timeout: float = 5.0) -> list[dict]:
    try:
        import websockets
    except ImportError as exc:
        raise ObsError("websockets package unavailable") from exc
    uri = f"ws://{settings.host}:{settings.port}"
    results: list[dict] = []
    async with websockets.connect(uri, open_timeout=timeout, close_timeout=2) as ws:
        hello = json.loads(await asyncio.wait_for(ws.recv(), timeout))
        if hello.get("op") != OP_HELLO:
            raise ObsError("unexpected OBS greeting")
        identify: dict = {"rpcVersion": 1}
        auth = (hello.get("d") or {}).get("authentication")
        if auth:
            if not password:
                raise ObsError("OBS requires a password")
            identify["authentication"] = auth_string(password, auth["salt"], auth["challenge"])
        await ws.send(json.dumps({"op": OP_IDENTIFY, "d": identify}))
        identified = json.loads(await asyncio.wait_for(ws.recv(), timeout))
        if identified.get("op") != OP_IDENTIFIED:
            raise ObsError("OBS authentication failed")
        for request in requests:
            await ws.send(json.dumps(request))
            while True:  # skip events until our response arrives
                message = json.loads(await asyncio.wait_for(ws.recv(), timeout))
                if message.get("op") == OP_REQUEST_RESPONSE:
                    status = (message.get("d") or {}).get("requestStatus") or {}
                    results.append(
                        {
                            "requestType": (message.get("d") or {}).get("requestType"),
                            "result": bool(status.get("result")),
                            "comment": status.get("comment"),
                        }
                    )
                    break
    return results


def run_requests(settings: ObsSettings, password: str, requests: list[dict], timeout: float = 5.0) -> list[dict]:
    """Synchronous wrapper; raises ObsError on any failure."""
    try:
        return asyncio.run(_run_requests(settings, password, requests, timeout))
    except ObsError:
        raise
    except Exception as exc:
        raise ObsError(str(exc) or exc.__class__.__name__) from exc


def fire_and_forget(settings: ObsSettings, password: str, requests: list[dict]) -> None:
    """Best-effort automation hook: background thread, errors only logged."""
    if not settings.enabled or not requests:
        return

    def _go() -> None:
        try:
            run_requests(settings, password, requests)
        except ObsError as exc:
            logger.warning("OBS automation failed: %s", exc)

    threading.Thread(target=_go, daemon=True, name="obs-automation").start()


# --- password storage (separate file, never echoed) -------------------------


def _password_path() -> Path:
    from vcclient.voice_changer import voice_changer_const

    return Path(voice_changer_const.ConfigFile).with_name("obs_password.txt")


def load_password() -> str:
    try:
        return _password_path().read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def save_password(password: str) -> None:
    path = _password_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(password, encoding="utf-8")
    try:
        path.chmod(0o600)  # best effort; Windows ACLs are the user's responsibility
    except OSError:
        pass
