"""Notification center + built-in updater API (feature 14).

Parent wiring (vcserver_rest_api.py, next to RestAPIQol):
    from vcclient.server.vcserver_rest_api_notifications import RestAPINotifications
    app_fastapi.include_router(RestAPINotifications().router)
Frontend wiring: mount <NotificationCenter /> in the header/Controls
top (bell + unread badge) and <UpdatesPanel /> in a LazyPanel.
Labels are literal English for now; parent may i18n them.

Constructing the router runs updater recovery (interrupted-swap
repair + last-result notification). It never checks, downloads or
applies anything on its own: every mutating update endpoint requires
an explicit ``{"confirm": true}`` from the user.

Endpoints:
  GET  /api/domain/notifications            list + unread_count
  POST /api/domain/notifications/{id}/read
  POST /api/domain/notifications/read-all
  POST /api/domain/notifications/{id}/dismiss
  POST /api/domain/notifications/clear      {only_dismissed?}
  GET  /api/domain/updates/status           current/latest/download/staged/previous
  POST /api/domain/updates/check            explicit GitHub release check
  POST /api/domain/updates/download         {confirm, accept_unverified?} -> progress via status
  POST /api/domain/updates/apply            {confirm} -> helper waits for close, swaps, relaunches
  POST /api/domain/updates/rollback         {confirm}
  POST /api/domain/updates/discard-previous {confirm}

Producers: update-available / staged / failed / applied events notify
automatically (deduped). Other code can call
``vcclient.domain.notifications.notify(...)`` — e.g. one line after a
model/plugin install completes; see okf/notification-center-and-updater.md.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel

from vcclient.domain.notifications import NotificationStore, get_default_store
from vcclient.domain.updater import UpdateManager, UpdaterError
from vcclient.logger import logger
from vcclient.server.api_common import DomainApiError, DomainApiRoute


class ClearRequest(BaseModel):
    only_dismissed: bool = False


class DownloadRequest(BaseModel):
    confirm: bool = False
    accept_unverified: bool = False


class ConfirmRequest(BaseModel):
    confirm: bool = False


def _default_stop_app() -> None:
    from vcclient.app_status import stop_app

    stop_app()


class RestAPINotifications:
    def __init__(
        self,
        *,
        store: NotificationStore | None = None,
        updater: UpdateManager | None = None,
        stop_app: Callable[[], None] | None = None,
        recover_on_init: bool = True,
    ) -> None:
        self.store = store or get_default_store()
        self.updater = updater or UpdateManager(notification_store=self.store)
        self._stop_app = stop_app or _default_stop_app
        if recover_on_init:
            try:
                self.updater.recover()
            except Exception as exc:  # recovery must never block startup
                logger.warning("updater recovery failed: %s", exc)

        self.router = APIRouter(route_class=DomainApiRoute)
        r = self.router.add_api_route
        r("/api/domain/notifications", self.get_notifications, methods=["GET"])
        r("/api/domain/notifications/read-all", self.post_read_all, methods=["POST"])
        r("/api/domain/notifications/clear", self.post_clear, methods=["POST"])
        r("/api/domain/notifications/{notification_id}/read", self.post_read, methods=["POST"])
        r("/api/domain/notifications/{notification_id}/dismiss", self.post_dismiss, methods=["POST"])
        r("/api/domain/updates/status", self.get_update_status, methods=["GET"])
        r("/api/domain/updates/check", self.post_update_check, methods=["POST"])
        r("/api/domain/updates/download", self.post_update_download, methods=["POST"])
        r("/api/domain/updates/apply", self.post_update_apply, methods=["POST"])
        r("/api/domain/updates/rollback", self.post_update_rollback, methods=["POST"])
        r("/api/domain/updates/discard-previous", self.post_discard_previous, methods=["POST"])

    # -- notifications ---------------------------------------------------
    def get_notifications(self, include_dismissed: bool = False, limit: int = 100) -> dict:
        return self.store.list(include_dismissed=include_dismissed, limit=limit)

    def post_read(self, notification_id: str) -> dict:
        item = self.store.mark_read(notification_id)
        if item is None:
            raise DomainApiError(404, "not_found", "Notification not found.")
        return {"notification": item, **self.store.list(limit=1)}

    def post_dismiss(self, notification_id: str) -> dict:
        item = self.store.dismiss(notification_id)
        if item is None:
            raise DomainApiError(404, "not_found", "Notification not found.")
        return {"notification": item, **self.store.list(limit=1)}

    def post_read_all(self) -> dict:
        return {"marked_read": self.store.mark_all_read(), **self.store.list()}

    def post_clear(self, request: ClearRequest) -> dict:
        return {"cleared": self.store.clear(only_dismissed=request.only_dismissed), **self.store.list()}

    # -- updater -----------------------------------------------------------
    def _call(self, fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except UpdaterError as exc:
            raise DomainApiError(exc.status, exc.code, str(exc)) from exc

    def get_update_status(self) -> dict:
        return self.updater.status()

    def post_update_check(self) -> dict:
        return self._call(self.updater.check)

    def post_update_download(self, request: DownloadRequest) -> dict:
        return self._call(
            lambda: self.updater.start_download(confirm=request.confirm, accept_unverified=request.accept_unverified)
        )

    def _swap_then_stop(self, result: dict) -> dict:
        # Helper mode: the PowerShell helper waits for this process (and
        # the desktop parent) to exit, then swaps and relaunches. Stop
        # gracefully after the response is on its way.
        if result.get("mode") == "helper":
            threading.Timer(0.5, self._stop_app).start()
        return result

    def post_update_apply(self, request: ConfirmRequest) -> dict:
        return self._swap_then_stop(self._call(lambda: self.updater.apply(confirm=request.confirm)))

    def post_update_rollback(self, request: ConfirmRequest) -> dict:
        return self._swap_then_stop(self._call(lambda: self.updater.rollback(confirm=request.confirm)))

    def post_discard_previous(self, request: ConfirmRequest) -> dict:
        return self._call(lambda: self.updater.discard_previous(confirm=request.confirm))
