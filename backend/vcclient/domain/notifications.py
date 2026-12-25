"""Notification center store (feature 14).

Persisted, dismissible in-app notifications for installs, updates,
errors and info events. Sidecar JSON next to ``vc_conf.json``
(``settings/notifications.json``; ``FORGE_NOTIFICATIONS_PATH``
overrides, mainly for tests). No network, no audio-path involvement.

Producers anywhere in the backend call the module-level helper::

    from vcclient.domain.notifications import notify
    notify("install", "Model installed", "Voice A is ready.",
           level="success", dedupe_key="model-install:voice-a")

``notify()`` never raises: a notification must not break the operation
it describes. ``dedupe_key`` makes repeat events idempotent — an
existing entry with the same key is updated in place (keeping its
read state), and a *dismissed* entry is never resurfaced by the same
key, so e.g. "update available: vX" nags at most once per version.

Read/dismiss state is persisted in the same file, so it survives
restarts. The store is capped (oldest dismissed/read entries pruned
first) and every write is atomic (temp file + rename).
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from vcclient.logger import logger

KINDS = ("install", "update", "error", "info")
LEVELS = ("info", "success", "warning", "error")
MAX_NOTIFICATIONS = 200
MAX_TITLE_CHARS = 200
MAX_BODY_CHARS = 2000

_SECRET_KEY_RE = re.compile(r"(password|passwd|secret|token|api[_-]?key|auth|credential)", re.IGNORECASE)


def atomic_write_json(path: Path, payload: Any) -> None:
    """Write JSON via temp file + rename so readers never see a torn file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def default_notifications_path() -> Path:
    override = os.environ.get("FORGE_NOTIFICATIONS_PATH")
    if override:
        return Path(override)
    # Same settings dir convention as vc_conf.json (relative to the app
    # root / cwd in packaged builds); derived at call time for tests.
    from vcclient.voice_changer import voice_changer_const

    return Path(voice_changer_const.ConfigFile).parent / "notifications.json"


def _clean_meta(meta: dict[str, Any] | None) -> dict[str, Any]:
    """Keep only small scalar meta values; drop secret-looking keys."""
    if not isinstance(meta, dict):
        return {}
    clean: dict[str, Any] = {}
    for key, value in list(meta.items())[:20]:
        name = str(key)[:64]
        if _SECRET_KEY_RE.search(name):
            continue
        if isinstance(value, bool) or isinstance(value, (int, float)):
            clean[name] = value
        elif isinstance(value, str):
            clean[name] = value[:500]
    return clean


def _clean_action(action: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(action, dict):
        return None
    label = str(action.get("label") or "").strip()[:80]
    if not label:
        return None
    fix = action.get("fix")
    if isinstance(fix, dict) and fix.get("id"):
        clean_fix = {k: str(fix[k])[:200] for k in ("id", "label", "panel", "endpoint", "method") if fix.get(k)}
        if clean_fix.get("endpoint") and not clean_fix["endpoint"].startswith("/api/"):
            clean_fix.pop("endpoint", None)
        return {"label": label, "fix": clean_fix}
    url = str(action.get("url") or "").strip()[:1000]
    if not (url.startswith("https://") or url.startswith("http://")):
        return None
    return {"label": label, "url": url}


class NotificationStore:
    """Thread-safe JSON-backed notification list.

    Every operation reloads from disk first, so multiple store
    instances (API router + module-level ``notify()``) stay consistent
    within the single backend process.
    """

    def __init__(self, path: Path | None = None, *, clock=time.time) -> None:
        self._path = path
        self._clock = clock
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._path if self._path is not None else default_notifications_path()

    # -- persistence ---------------------------------------------------
    def _load(self) -> list[dict[str, Any]]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except Exception as exc:  # corrupt sidecar: start fresh, never crash
            logger.warning("notifications sidecar unreadable, starting fresh: %s", exc)
            return []
        items = raw.get("notifications") if isinstance(raw, dict) else None
        if not isinstance(items, list):
            return []
        return [item for item in items if isinstance(item, dict) and item.get("id")]

    def _save(self, items: list[dict[str, Any]]) -> None:
        atomic_write_json(self.path, {"schema_version": 1, "notifications": items})

    @staticmethod
    def _prune(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if len(items) <= MAX_NOTIFICATIONS:
            return items

        # Drop dismissed first, then read, then oldest overall.
        def rank(item: dict[str, Any]) -> tuple[int, float]:
            state = 0 if item.get("dismissed_at") else 1 if item.get("read_at") else 2
            return state, float(item.get("created_at") or 0)

        keep = sorted(items, key=rank, reverse=True)[:MAX_NOTIFICATIONS]
        keep_ids = {id(item) for item in keep}
        return [item for item in items if id(item) in keep_ids]

    # -- producers -----------------------------------------------------
    def add(
        self,
        kind: str,
        title: str,
        body: str = "",
        *,
        level: str = "info",
        dedupe_key: str | None = None,
        action: dict[str, Any] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = self._clock()
        with self._lock:
            items = self._load()
            if dedupe_key:
                for item in items:
                    if item.get("dedupe_key") == dedupe_key:
                        if item.get("dismissed_at"):
                            return dict(item)  # dismissed once: never resurface
                        item["title"] = str(title)[:MAX_TITLE_CHARS]
                        item["body"] = str(body)[:MAX_BODY_CHARS]
                        item["level"] = level if level in LEVELS else "info"
                        item["updated_at"] = now
                        if action is not None:
                            item["action"] = _clean_action(action)
                        if meta is not None:
                            item["meta"] = _clean_meta(meta)
                        self._save(items)
                        return dict(item)
            item = {
                "id": uuid.uuid4().hex,
                "kind": kind if kind in KINDS else "info",
                "level": level if level in LEVELS else "info",
                "title": str(title)[:MAX_TITLE_CHARS],
                "body": str(body)[:MAX_BODY_CHARS],
                "created_at": now,
                "created_at_iso": datetime.fromtimestamp(now, tz=UTC).isoformat(),
                "updated_at": now,
                "read_at": None,
                "dismissed_at": None,
                "dedupe_key": dedupe_key,
                "action": _clean_action(action),
                "meta": _clean_meta(meta),
            }
            items.append(item)
            self._save(self._prune(items))
            return dict(item)

    # -- consumers -----------------------------------------------------
    def list(self, *, include_dismissed: bool = False, limit: int = 100) -> dict[str, Any]:
        with self._lock:
            items = self._load()
        visible = [i for i in items if include_dismissed or not i.get("dismissed_at")]
        visible.sort(key=lambda i: float(i.get("created_at") or 0), reverse=True)
        unread = sum(1 for i in items if not i.get("dismissed_at") and not i.get("read_at"))
        return {
            "notifications": [dict(i) for i in visible[: max(1, min(limit, MAX_NOTIFICATIONS))]],
            "unread_count": unread,
            "total": len(visible),
        }

    def mark_read(self, notification_id: str) -> dict[str, Any] | None:
        return self._mutate(notification_id, "read_at")

    def dismiss(self, notification_id: str) -> dict[str, Any] | None:
        return self._mutate(notification_id, "dismissed_at")

    def _mutate(self, notification_id: str, field: str) -> dict[str, Any] | None:
        now = self._clock()
        with self._lock:
            items = self._load()
            for item in items:
                if item.get("id") == notification_id:
                    if not item.get(field):
                        item[field] = now
                    if field == "dismissed_at" and not item.get("read_at"):
                        item["read_at"] = now
                    self._save(items)
                    return dict(item)
        return None

    def mark_all_read(self) -> int:
        now = self._clock()
        changed = 0
        with self._lock:
            items = self._load()
            for item in items:
                if not item.get("dismissed_at") and not item.get("read_at"):
                    item["read_at"] = now
                    changed += 1
            if changed:
                self._save(items)
        return changed

    def clear(self, *, only_dismissed: bool = False) -> int:
        """Remove entries. Default clears everything visible+dismissed."""
        with self._lock:
            items = self._load()
            if only_dismissed:
                kept = [i for i in items if not i.get("dismissed_at")]
            else:
                kept = []
            removed = len(items) - len(kept)
            if removed:
                self._save(kept)
        return removed


_default_store: NotificationStore | None = None
_default_lock = threading.Lock()


def get_default_store() -> NotificationStore:
    global _default_store
    with _default_lock:
        if _default_store is None:
            _default_store = NotificationStore()
        return _default_store


def notify(
    kind: str,
    title: str,
    body: str = "",
    *,
    level: str = "info",
    dedupe_key: str | None = None,
    action: dict[str, Any] | None = None,
    meta: dict[str, Any] | None = None,
    store: NotificationStore | None = None,
) -> dict[str, Any] | None:
    """Record a notification; never raises (returns None on failure)."""
    try:
        return (store or get_default_store()).add(
            kind, title, body, level=level, dedupe_key=dedupe_key, action=action, meta=meta
        )
    except Exception as exc:  # a notification must not break its producer
        logger.warning("notify failed (%s): %s", title, exc)
        return None
