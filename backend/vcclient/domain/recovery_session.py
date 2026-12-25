"""Crash/session recovery: persist the last session, offer it after a crash.

Named ``recovery_session`` to avoid clashing with the existing device-loss
recovery (``domain/engines.py`` + ``GET /api/domain/recovery``); the API
surface here is ``/api/domain/session-recovery``.

Mechanism: a JSON state file next to the user config. ``begin()`` at startup
reads the previous file: if it exists, was not marked clean-exit, and held a
running session snapshot, that becomes a pending restore offer. The watcher
then ``capture()``s current state continuously (debounced, atomic
tmp+replace write). ``mark_clean_exit()`` on orderly shutdown suppresses the
offer next start. While an offer is pending, captures do not overwrite it —
the user must restore or dismiss first, so a fresh idle session can never
clobber the crashed one before they decide.
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from vcclient.logger import logger

SCHEMA_VERSION = 1


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


class SessionRecoveryStore:
    def __init__(self, path: Path, *, debounce_sec: float = 1.0) -> None:
        self._path = Path(path)
        self._debounce_sec = debounce_sec
        self._lock = threading.Lock()
        self._offer: dict | None = None
        self._pending_capture: dict | None = None
        self._timer: threading.Timer | None = None
        self._begun = False
        self._last_error: str | None = None

    # -- lifecycle ---------------------------------------------------------
    def begin(self) -> dict | None:
        """Detect an unclean shutdown; returns the pending offer or None.

        Idempotent: a second call returns the same offer without re-reading.
        """
        with self._lock:
            if self._begun:
                return self._offer
            self._begun = True
            previous = self._read_locked()
            if (
                previous is not None
                and not previous.get("clean_exit", True)
                and previous.get("snapshot")
                and previous.get("was_running")
                and not previous.get("dismissed")
            ):
                self._offer = previous
                logger.info("unclean shutdown detected; session restore offer pending")
            # Mark this run as not-yet-clean immediately, preserving any
            # pending offer so a second crash still offers the same session.
            state = dict(self._offer) if self._offer else {"snapshot": None, "was_running": False}
            state.update(version=SCHEMA_VERSION, clean_exit=False, dismissed=False, started_at=_now_iso())
            self._write_locked(state)
            return self._offer

    def mark_clean_exit(self) -> None:
        """Orderly shutdown: no offer next start (also clears a pending one —
        ignoring the banner and quitting cleanly means 'not wanted')."""
        with self._lock:
            self._cancel_timer_locked()
            self._pending_capture = None
            state = self._read_locked() or {}
            state.update(version=SCHEMA_VERSION, clean_exit=True, dismissed=False, ended_at=_now_iso())
            self._offer = None
            self._write_locked(state)

    # -- capture -----------------------------------------------------------
    def capture(self, state: dict) -> bool:
        """Debounced continuous capture. Returns False while an offer is
        pending (the crashed session is preserved until restore/dismiss)."""
        with self._lock:
            if self._offer is not None:
                return False
            self._pending_capture = dict(state)
            self._cancel_timer_locked()
            if self._debounce_sec <= 0:
                self._flush_locked()
            else:
                self._timer = threading.Timer(self._debounce_sec, self._flush_from_timer)
                self._timer.daemon = True
                self._timer.start()
            return True

    def flush(self) -> None:
        with self._lock:
            self._cancel_timer_locked()
            self._flush_locked()

    def _flush_from_timer(self) -> None:
        with self._lock:
            self._timer = None
            self._flush_locked()

    def _flush_locked(self) -> None:
        if self._pending_capture is None or self._offer is not None:
            return
        state = dict(self._pending_capture)
        self._pending_capture = None
        state.update(version=SCHEMA_VERSION, clean_exit=False, dismissed=False, saved_at=_now_iso())
        self._write_locked(state)

    def _cancel_timer_locked(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    # -- offer -------------------------------------------------------------
    @property
    def offer(self) -> dict | None:
        with self._lock:
            return dict(self._offer) if self._offer else None

    def dismiss(self) -> bool:
        with self._lock:
            if self._offer is None:
                return False
            self._offer = None
            state = self._read_locked() or {}
            state.update(clean_exit=False, dismissed=True, snapshot=None, was_running=False)
            self._write_locked(state)
            return True

    def consume_offer(self) -> dict | None:
        """Take the offer for restore; capture resumes afterwards. Call only
        after the restore actually succeeded — see ``restore_offer``."""
        with self._lock:
            offer, self._offer = self._offer, None
            return offer

    def restore_offer(self, apply_fn: Callable[[dict], dict]) -> dict:
        """Run ``apply_fn(offer)``; keep the offer if it raises."""
        offer = self.offer
        if offer is None:
            raise LookupError("no session recovery offer pending")
        result = apply_fn(offer)  # may raise; offer stays pending
        with self._lock:
            if self._offer is offer or self._offer is not None:
                self._offer = None
        return result

    def status(self) -> dict:
        offer = self.offer
        summary = None
        if offer is not None:
            snapshot = offer.get("snapshot") or {}
            summary = {
                "saved_at": offer.get("saved_at") or offer.get("started_at"),
                "model_id": snapshot.get("model_id"),
                "scene": offer.get("scene"),
                "input_mode": snapshot.get("input_mode"),
                "audio_input_device_index": snapshot.get("audio_input_device_index"),
                "audio_output_device_index": snapshot.get("audio_output_device_index"),
                "audio_monitor_device_index": snapshot.get("audio_monitor_device_index"),
                "pass_through": snapshot.get("pass_through"),
                "transmit": offer.get("transmit"),
            }
        return {"offer": summary, "last_error": self._last_error}

    # -- io ----------------------------------------------------------------
    def _read_locked(self) -> dict | None:
        try:
            if not self._path.exists():
                return None
            data = json.loads(self._path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception as exc:  # corrupt file: no offer, never block startup
            self._last_error = f"unreadable recovery state: {exc}"
            logger.warning("session recovery state unreadable, ignoring: %s", exc)
            return None

    def _write_locked(self, state: dict) -> None:
        try:
            _atomic_write_json(self._path, state)
        except Exception as exc:  # recovery persistence must never crash the app
            self._last_error = f"could not persist recovery state: {exc}"
            logger.warning("session recovery persist failed: %s", exc)
