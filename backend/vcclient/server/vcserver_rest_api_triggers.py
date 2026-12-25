"""Scheduled / foreground-app scene triggers API. Parent wiring:

1. Router (vcserver_rest_api.py, next to RestAPIDomain / RestAPITransmit):
       from vcclient.server.vcserver_rest_api_triggers import RestAPISceneTriggers
       app_fastapi.include_router(RestAPISceneTriggers().router)
   Constructing it loads persisted settings (scene_triggers.json sidecar,
   default fully off) and starts a daemon poll thread that does nothing
   until the user enables triggers in the panel.

2. Optional but recommended — instant manual-override arming. Without it,
   manual applies are still detected on the next poll by comparing the
   live session against the scene automation last applied. In
   vcserver_rest_api_domain.py ``apply_scene`` (covers REST + hotkeys),
   after a successful apply:
       from vcclient.server.vcserver_rest_api_triggers import note_manual_scene_apply
       note_manual_scene_apply(scene.id)
   Automation's own applies bypass that path (it calls apply_scene too,
   so guard: only note when the caller is not the trigger watcher — or
   accept that an automation apply arms a cooldown against itself, which
   is harmless because desired == override scene converges immediately).

3. Shutdown (main.py terminate block, before vcserver.stop()):
       from vcclient.server.vcserver_rest_api_triggers import shutdown_scene_triggers
       shutdown_scene_triggers()

Endpoints:
  GET  /api/domain/scene-triggers              settings + live status
  PUT  /api/domain/scene-triggers              replace TriggerSettings (persisted)
  POST /api/domain/scene-triggers/evaluate     run one evaluation tick now
  POST /api/domain/scene-triggers/override/clear  end manual-override cooldown
  GET  /api/domain/scene-triggers/foreground   current foreground app
                                               (explicit user request only;
                                               used by "use current app")

Applying goes through vcserver_rest_api_domain.apply_scene — the same
live-update/restart + OBS path as the scenes panel and hotkeys.
"""

from __future__ import annotations

import atexit
import json
import threading
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter

from vcclient.domain.recovery_session import _atomic_write_json
from vcclient.domain.scene_triggers import (
    TriggerEngine,
    TriggerSettings,
    foreground_app,
    foreground_available,
)
from vcclient.logger import logger
from vcclient.server.api_common import DomainApiRoute
from vcclient.voice_changer import voice_changer_const
from vcclient.voice_changer.session_manager import SessionSnapshot, get_session_state
from vcclient.voice_changer.settings_manager import get_settings

# Fields that identify which scene the live session currently matches
# (same set the session-recovery capture uses).
_SCENE_MATCH_FIELDS = (
    "model_id",
    "chunk_sec",
    "pitch_shift",
    "index_ratio",
    "audio_input_device_index",
    "audio_output_device_index",
    "audio_monitor_device_index",
    "pass_through",
)


def _settings_path() -> Path:
    # Derived at call time so tests isolating ConfigFile stay isolated.
    return Path(voice_changer_const.ConfigFile).parent / "scene_triggers.json"


def _load(path: Path) -> TriggerSettings:
    try:
        if path.exists():
            return TriggerSettings.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except Exception as exc:
        logger.warning("scene trigger settings unreadable, defaulting to off: %s", exc)
    return TriggerSettings()


def current_scene_id() -> str | None:
    """Scene the live session snapshot matches, or None (stopped/tweaked)."""
    state, _etag = get_session_state()
    if state.snapshot is None:
        return None
    settings, _etag2 = get_settings()
    snap_dump = state.snapshot.model_dump()
    for candidate in settings.scenes:
        try:
            candidate_dump = SessionSnapshot.model_validate(candidate.snapshot).model_dump()
        except Exception:
            continue
        if all(candidate_dump.get(f) == snap_dump.get(f) for f in _SCENE_MATCH_FIELDS):
            return candidate.id
    return None


class RestAPISceneTriggers:
    def __init__(
        self,
        *,
        engine: TriggerEngine | None = None,
        settings_path: Path | None = None,
        start_watcher: bool = True,
    ) -> None:
        self._path = settings_path or _settings_path()
        self.engine = engine or TriggerEngine()
        self.engine.apply_settings(_load(self._path))
        self._lock = threading.Lock()
        self._last_decision: dict | None = None
        self._last_error: str | None = None
        self._stop = threading.Event()
        self._watcher: threading.Thread | None = None
        if start_watcher:
            self._watcher = threading.Thread(target=self._watch_loop, name="scene-triggers", daemon=True)
            self._watcher.start()
            atexit.register(self.shutdown)
        _register_instance(self)

        self.router = APIRouter(route_class=DomainApiRoute)
        self.router.add_api_route("/api/domain/scene-triggers", self.get_triggers, methods=["GET"])
        self.router.add_api_route("/api/domain/scene-triggers", self.put_triggers, methods=["PUT"])
        self.router.add_api_route("/api/domain/scene-triggers/evaluate", self.post_evaluate, methods=["POST"])
        self.router.add_api_route(
            "/api/domain/scene-triggers/override/clear", self.post_clear_override, methods=["POST"]
        )
        self.router.add_api_route("/api/domain/scene-triggers/foreground", self.get_foreground, methods=["GET"])

    # -- watcher -------------------------------------------------------------
    def _watch_loop(self) -> None:
        while not self._stop.wait(max(0.5, self.engine.settings.poll_interval_sec)):
            if self.engine.settings.enabled:
                self.evaluate_once()

    def shutdown(self) -> None:
        self._stop.set()

    def evaluate_once(self, now: datetime | None = None) -> dict:
        """One tick: match triggers, apply the winning scene if decided.

        Never raises — a broken scene or apply failure is recorded in
        status and not retried until the desired scene changes.
        """
        with self._lock:
            try:
                state, _etag = get_session_state()
                running = state.status in ("running", "starting")
                fg = foreground_app() if self.engine.settings.apps else None
                decision = self.engine.tick(
                    now or datetime.now(),
                    fg,
                    session_running=running,
                    current_scene_id=current_scene_id() if running else None,
                )
                result = {
                    "action": decision.action,
                    "scene_id": decision.scene_id,
                    "desired_scene_id": decision.desired_scene_id,
                    "source": decision.source,
                    "reason": decision.reason,
                    "override_until": decision.override_until.isoformat() if decision.override_until else None,
                }
                if decision.action == "apply" and decision.scene_id:
                    result["apply"] = self._apply(decision.scene_id)
                self._last_decision = result
                return result
            except Exception as exc:  # automation must never break conversion
                self._last_error = str(exc)
                logger.warning("scene trigger evaluation skipped: %s", exc)
                return {"action": "none", "reason": "error", "error": str(exc)}

    def _apply(self, scene_id: str) -> dict:
        from vcclient.server.vcserver_rest_api_domain import apply_scene

        settings, _etag = get_settings()
        scene = next((s for s in settings.scenes if s.id == scene_id), None)
        if scene is None:
            self.engine.note_apply_failed(scene_id)
            self._last_error = f"trigger references missing scene {scene_id}"
            logger.warning("scene trigger: %s", self._last_error)
            return {"ok": False, "error": self._last_error}
        try:
            applied = apply_scene(scene)
        except Exception as exc:
            self.engine.note_apply_failed(scene_id)
            self._last_error = str(exc)
            logger.warning("scene trigger apply failed: %s", exc)
            return {"ok": False, "error": str(exc)}
        self._last_error = None
        logger.info("scene trigger applied scene %s (%s)", scene.name, scene.id)
        return {"ok": True, **applied}

    # -- endpoints -----------------------------------------------------------
    def _status(self) -> dict:
        available, reason = foreground_available()
        settings, _etag = get_settings()
        known = {s.id for s in settings.scenes}
        referenced = [t.scene_id for t in self.engine.settings.schedules + self.engine.settings.apps]
        return {
            "settings": self.engine.settings.model_dump(),
            "foreground": {"available": available, "reason": reason},
            "unknown_scene_ids": sorted({sid for sid in referenced if sid not in known}),
            "last_decision": self._last_decision,
            "last_error": self._last_error,
            **self.engine.status(),
        }

    def get_triggers(self) -> dict:
        return self._status()

    def put_triggers(self, payload: TriggerSettings) -> dict:
        with self._lock:
            self.engine.apply_settings(payload)
            try:
                _atomic_write_json(self._path, payload.model_dump())
            except Exception as exc:
                logger.warning("scene trigger settings persist failed: %s", exc)
        if payload.enabled:
            self.evaluate_once()
        return self._status()

    def post_evaluate(self) -> dict:
        return {"decision": self.evaluate_once(), **self._status()}

    def post_clear_override(self) -> dict:
        with self._lock:
            self.engine.clear_override()
        if self.engine.settings.enabled:
            self.evaluate_once()
        return self._status()

    def get_foreground(self) -> dict:
        available, reason = foreground_available()
        fg = foreground_app()
        return {
            "available": available,
            "reason": reason,
            "app": {"process_name": fg.process_name, "title": fg.title, "pid": fg.pid} if fg else None,
        }


_instance: RestAPISceneTriggers | None = None


def _register_instance(instance: RestAPISceneTriggers) -> None:
    global _instance
    _instance = instance


def note_manual_scene_apply(scene_id: str | None) -> None:
    """Parent hook: a user-initiated scene apply arms the override cooldown."""
    if _instance is not None and _instance.engine.settings.enabled:
        _instance.engine.note_manual_apply(scene_id, datetime.now())


def shutdown_scene_triggers() -> None:
    """Parent calls this on orderly shutdown; safe if never constructed."""
    if _instance is not None:
        _instance.shutdown()
