"""Model storage manager API (batch feature 10): inventory, bulk delete, move.

Parent wiring: router is included in vcserver_rest_api.py next to the other
domain routers; frontend StoragePanel.svelte is mounted by the parent in a
LazyPanel (Controls).

Endpoints:
  GET  /api/domain/storage                 library inventory + disk space
  POST /api/domain/storage/delete          {model_ids, confirm:true} bulk delete
  POST /api/domain/storage/move            {destination, confirm:true} start move job (202)
  GET  /api/domain/storage/move            latest move job (or null)
  GET  /api/domain/storage/move/{job_id}   move job progress

Safety: delete/move both require an explicit confirm flag; the selected and
running models are protected from deletion; a move is refused while
conversion is running and rolls back on failure (see domain/storage.py).
Last-used timestamps are stamped on model select (settings update) and
conversion start (session start) into settings ``model_meta``.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Response
from pydantic import BaseModel, Field

from vcclient.domain.storage import (
    MoveManager,
    StorageError,
    bulk_delete,
    resolve_model_dir,
    scan_library,
)
from vcclient.logger import logger
from vcclient.server.api_common import DomainApiError, DomainApiRoute


class BulkDeleteRequest(BaseModel):
    model_ids: list[str] = Field(default_factory=list)
    confirm: bool = False


class MoveRequest(BaseModel):
    destination: str = ""
    confirm: bool = False


def _is_conversion_running() -> bool:
    from vcclient.voice_changer.session_manager import is_session_starting_or_running

    return is_session_starting_or_running()


def _running_model_id() -> str | None:
    from vcclient.voice_changer.session_manager import get_active_session_model_id

    return get_active_session_model_id()


def _raise(error: StorageError) -> DomainApiError:
    return DomainApiError(error.status_code, error.code, error.message, error.details)


class RestAPIStorage:
    def __init__(self, move_manager: MoveManager | None = None) -> None:
        self.move_manager = move_manager or MoveManager(is_running=_is_conversion_running)
        self.router = APIRouter(route_class=DomainApiRoute)
        self.router.add_api_route("/api/domain/storage", self.get_storage, methods=["GET"])
        self.router.add_api_route("/api/domain/storage/delete", self.post_delete, methods=["POST"])
        self.router.add_api_route("/api/domain/storage/move", self.post_move, methods=["POST"])
        self.router.add_api_route("/api/domain/storage/move", self.get_latest_move, methods=["GET"])
        self.router.add_api_route("/api/domain/storage/move/{job_id}", self.get_move, methods=["GET"])

    def get_storage(self) -> dict:
        from vcclient.voice_changer.settings_manager import get_settings

        settings, _etag = get_settings()
        last_used = {mid: meta.last_used_at for mid, meta in settings.model_meta.items()}
        report = scan_library(
            resolve_model_dir(),
            last_used=last_used,
            selected_id=settings.model_id,
            running_id=_running_model_id(),
        )
        report["conversion_running"] = _is_conversion_running()
        report["move"] = self.move_manager.latest()
        return report

    def post_delete(self, payload: BulkDeleteRequest) -> dict:
        from vcclient.voice_changer.model_catalog import delete_model
        from vcclient.voice_changer.settings_manager import get_settings

        if self.move_manager.is_active():
            raise DomainApiError(409, "move_in_progress", "Wait for the library move to finish before deleting.")
        settings, _etag = get_settings()
        protected: dict[str, str] = {}
        if settings.model_id:
            protected[settings.model_id] = "selected"
        running_id = _running_model_id()
        if running_id:
            protected[running_id] = "running"
        try:
            result = bulk_delete(
                resolve_model_dir(),
                payload.model_ids,
                confirm=payload.confirm,
                protected=protected,
                deleter=delete_model,
            )
        except StorageError as exc:
            raise _raise(exc) from exc
        # Drop stale metadata for deleted models (best-effort).
        if result["deleted"]:
            try:
                from vcclient.voice_changer.settings_manager import mutate_settings

                deleted = set(result["deleted"])
                mutate_settings(lambda s: [s.model_meta.pop(mid, None) for mid in deleted])
            except Exception as exc:
                logger.warning("failed to prune model_meta after bulk delete: %s", exc)
        return result

    def post_move(self, payload: MoveRequest, response: Response) -> dict:
        if payload.confirm is not True:
            raise DomainApiError(422, "confirm_required", "Moving the library requires an explicit confirm flag.")
        if not payload.destination.strip():
            raise DomainApiError(422, "destination_required", "Choose a destination folder for the library.")
        try:
            job = self.move_manager.start(resolve_model_dir(), Path(payload.destination.strip()))
        except StorageError as exc:
            raise _raise(exc) from exc
        response.status_code = 202
        return {"job": job}

    def get_latest_move(self) -> dict:
        return {"job": self.move_manager.latest()}

    def get_move(self, job_id: str) -> dict:
        job = self.move_manager.get(job_id)
        if job is None:
            raise DomainApiError(404, "move_job_not_found", "No such move job.", {"job_id": job_id})
        return {"job": job}
