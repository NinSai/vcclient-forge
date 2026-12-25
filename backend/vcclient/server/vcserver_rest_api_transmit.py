"""Transmit (PTT/VAD) + crash/session-recovery API. Parent wiring:

1. Router (vcserver_rest_api.py, next to RestAPIDomain):
       from vcclient.server.vcserver_rest_api_transmit import RestAPITransmit
       app_fastapi.include_router(RestAPITransmit().router)
   Constructing it loads persisted transmit settings (default off), runs
   unclean-shutdown detection, starts the recovery capture watcher, and
   registers an atexit clean-exit marker.

2. Output gate hook (voice_changer.py ``_convert_chunk``) — the gate must
   see the input chunk that produced the output chunk, so observe the
   post-RNNoise/filter input and gate both output branches:
       from vcclient.domain.transmit import apply_transmit_gate
       # passthrough branch, right after waveform_out computed (before the
   # recording append and monitor resample, so both inherit the gate):
       waveform_out = apply_transmit_gate(waveform_out, input_sr,
                                          input_samples=filtered_waveform)
       # converted branch, right after the output-effects block
       # (crossfaded_waveform, before _exec_resample_out; monitor then
       # inherits the gated signal, which is what the user hears):
       crossfaded_waveform = apply_transmit_gate(
           crossfaded_waveform, self.vc_info.vc_output_sample_rate,
           input_samples=filtered_waveform)
   Mode off (default) is a bit-identical bypass. If the hook is wired but
   this router is not, the controller still defaults to off.

3. Shutdown (main.py terminate block, before vcserver.stop()):
       from vcclient.server.vcserver_rest_api_transmit import shutdown_transmit_recovery
       shutdown_transmit_recovery()
   Releases the gate and writes the clean-exit marker. atexit covers other
   orderly exits; a crash/kill leaves the marker unset, which is exactly
   what produces the restore offer next start.

Endpoints:
  GET  /api/domain/transmit                  settings + live transmitting state
  PUT  /api/domain/transmit                  replace TransmitSettings (persisted)
  POST /api/domain/transmit/hold             {"held": bool} UI hold button;
                                             re-send ~500 ms while held (watchdog TTL 2 s)
  POST /api/domain/transmit/release          fail-safe unmute / disarm
  GET  /api/domain/session-recovery          {"offer": summary|null, "last_error": ...}
  POST /api/domain/session-recovery/restore  one-click restore of the offer
  POST /api/domain/session-recovery/dismiss  drop the offer, resume capture
"""

from __future__ import annotations

import atexit
import json
import threading
from pathlib import Path

from fastapi import APIRouter
from pydantic import BaseModel

from vcclient.domain.recovery_session import SessionRecoveryStore
from vcclient.domain.transmit import TransmitController, TransmitSettings, get_controller
from vcclient.logger import logger
from vcclient.server.api_common import DomainApiError, DomainApiRoute
from vcclient.voice_changer import voice_changer_const
from vcclient.voice_changer.session_manager import SessionSnapshot, get_session_state
from vcclient.voice_changer.settings_manager import get_settings, mutate_settings

_WATCH_INTERVAL_SEC = 2.0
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
_KEY_SETTING_FIELDS = (
    "model_id",
    "input_mode",
    "compute_device_id",
    "default_chunk_sec",
    "extra_frame_sec",
    "audio_input_device_index",
    "audio_output_device_index",
    "audio_monitor_device_index",
    "input_gain",
    "output_gain",
    "enable_noise_suppression",
    "noise_gate",
)


def _settings_dir() -> Path:
    # Derived at call time so tests isolating ConfigFile stay isolated.
    return Path(voice_changer_const.ConfigFile).parent


def _load_transmit_settings(path: Path) -> TransmitSettings:
    try:
        if path.exists():
            return TransmitSettings.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except Exception as exc:
        logger.warning("transmit settings unreadable, defaulting to off: %s", exc)
    return TransmitSettings()


def _save_transmit_settings(path: Path, settings: TransmitSettings) -> None:
    from vcclient.domain.recovery_session import _atomic_write_json

    _atomic_write_json(path, settings.model_dump())


def build_capture_state(controller: TransmitController) -> dict:
    """Snapshot of everything restore needs: session, scene, key settings."""
    state, _etag = get_session_state()
    settings, _etag2 = get_settings()
    snapshot = state.snapshot
    scene = None
    if snapshot is not None:
        snap_dump = snapshot.model_dump()
        for candidate in settings.scenes:
            try:
                candidate_dump = SessionSnapshot.model_validate(candidate.snapshot).model_dump()
            except Exception:
                continue
            if all(candidate_dump.get(f) == snap_dump.get(f) for f in _SCENE_MATCH_FIELDS):
                scene = {"id": candidate.id, "name": candidate.name}
                break
    return {
        "snapshot": snapshot.model_dump() if snapshot is not None else None,
        "was_running": state.status in ("running", "starting") and snapshot is not None,
        "scene": scene,
        "settings": {f: getattr(settings, f) for f in _KEY_SETTING_FIELDS},
        "transmit": controller.settings.model_dump(),
    }


class HoldRequest(BaseModel):
    held: bool


class RestAPITransmit:
    def __init__(
        self,
        *,
        controller: TransmitController | None = None,
        store: SessionRecoveryStore | None = None,
        transmit_path: Path | None = None,
        start_watcher: bool = True,
    ) -> None:
        self.controller = controller if controller is not None else get_controller()
        self._transmit_path = transmit_path or (_settings_dir() / "transmit.json")
        self.store = store or SessionRecoveryStore(_settings_dir() / "session_recovery.json")
        self.controller.apply_settings(_load_transmit_settings(self._transmit_path))
        self.store.begin()
        self._watcher_stop = threading.Event()
        self._watcher: threading.Thread | None = None
        if start_watcher:
            self._watcher = threading.Thread(target=self._watch_loop, name="session-recovery", daemon=True)
            self._watcher.start()
            atexit.register(self.shutdown)
        _register_instance(self)

        self.router = APIRouter(route_class=DomainApiRoute)
        self.router.add_api_route("/api/domain/transmit", self.get_transmit, methods=["GET"])
        self.router.add_api_route("/api/domain/transmit", self.put_transmit, methods=["PUT"])
        self.router.add_api_route("/api/domain/transmit/hold", self.post_hold, methods=["POST"])
        self.router.add_api_route("/api/domain/transmit/release", self.post_release, methods=["POST"])
        self.router.add_api_route("/api/domain/session-recovery", self.get_recovery, methods=["GET"])
        self.router.add_api_route("/api/domain/session-recovery/restore", self.post_restore, methods=["POST"])
        self.router.add_api_route("/api/domain/session-recovery/dismiss", self.post_dismiss, methods=["POST"])

    # -- watcher / shutdown --------------------------------------------------
    def _watch_loop(self) -> None:
        while not self._watcher_stop.wait(_WATCH_INTERVAL_SEC):
            self.capture_once()

    def capture_once(self) -> None:
        try:
            state, _etag = get_session_state()
            self.controller.set_session_running(state.status in ("running", "starting"))
            self.store.capture(build_capture_state(self.controller))
        except Exception as exc:  # capture must never break conversion
            logger.warning("session recovery capture skipped: %s", exc)

    def shutdown(self) -> None:
        self._watcher_stop.set()
        self.controller.release_all("shutdown")
        self.store.flush()
        self.store.mark_clean_exit()

    # -- transmit endpoints --------------------------------------------------
    def get_transmit(self) -> dict:
        return self.controller.status()

    def put_transmit(self, payload: TransmitSettings) -> dict:
        status = self.controller.apply_settings(payload)
        try:
            _save_transmit_settings(self._transmit_path, payload)
        except Exception as exc:
            logger.warning("transmit settings persist failed: %s", exc)
        self.capture_once()
        return status

    def post_hold(self, payload: HoldRequest) -> dict:
        return self.controller.ui_hold(payload.held)

    def post_release(self) -> dict:
        return self.controller.release_all("manual")

    # -- recovery endpoints --------------------------------------------------
    def get_recovery(self) -> dict:
        return self.store.status()

    def post_dismiss(self) -> dict:
        return {"dismissed": self.store.dismiss(), **self.store.status()}

    def post_restore(self) -> dict:
        def _apply(offer: dict) -> dict:
            # Imported lazily: apply_snapshot owns live-update vs restart and
            # OBS hooks; reusing it keeps restore identical to scene apply.
            from vcclient.server.vcserver_rest_api_domain import apply_snapshot

            try:
                snapshot = SessionSnapshot.model_validate(offer.get("snapshot"))
            except Exception as exc:
                raise DomainApiError(422, "validation_error", f"Saved session is invalid: {exc}") from exc
            result = apply_snapshot(snapshot)
            transmit = offer.get("transmit")
            if transmit:
                try:
                    restored = TransmitSettings.model_validate(transmit)
                    self.controller.apply_settings(restored)
                    _save_transmit_settings(self._transmit_path, restored)
                    result["transmit"] = restored.model_dump()
                except Exception as exc:
                    logger.warning("transmit settings restore skipped: %s", exc)
            scene = offer.get("scene")
            if scene:
                result["scene"] = scene
            mutate_settings(lambda s: setattr(s, "model_id", snapshot.model_id))
            return result

        try:
            result = self.store.restore_offer(_apply)
        except LookupError as exc:
            raise DomainApiError(404, "not_found", "No session recovery offer pending.") from exc
        self.capture_once()
        return {"restored": True, **result}


_instance: RestAPITransmit | None = None


def _register_instance(instance: RestAPITransmit) -> None:
    global _instance
    _instance = instance


def shutdown_transmit_recovery() -> None:
    """Parent calls this on orderly shutdown; safe if never constructed."""
    if _instance is not None:
        _instance.shutdown()
