"""Startup stage/timing tracker served at ``GET /api/domain/startup``.

Deliberately dependency-free (stdlib only) so the lightweight shell server in
``vcclient.server.startup_shell`` can report progress before the heavy
imports (ONNX Runtime, SciPy, device providers) have even loaded.

Default state is *ready*: library/test use that builds the full API directly
never calls :func:`begin_startup`, so the startup gate stays open. Only the
real entry point (``backend/main.py``) opts into gating.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

# Planned stages, in order, as driven by backend/main.py. Progress is
# reported against this list; unknown stages are appended dynamically.
PLANNED_STAGES: tuple[tuple[str, str], ...] = (
    ("imports", "Loading backend modules"),
    ("modules", "Checking voice modules"),
    ("models", "Scanning models"),
    ("devices", "Detecting compute devices"),
    ("audio", "Enumerating audio devices"),
    ("api", "Registering API routes"),
)

_lock = threading.Lock()
_active = False
_ready = True
_started_at: float | None = None
_ready_at: float | None = None
_current: str | None = None
_error: str | None = None
_stages: dict[str, dict[str, Any]] = {}


def begin_startup() -> None:
    """Enter gated startup mode (called once by the real entry point)."""
    global _active, _ready, _started_at, _ready_at, _current, _error
    with _lock:
        _active = True
        _ready = False
        _started_at = time.monotonic()
        _ready_at = None
        _current = None
        _error = None
        _stages.clear()
        for name, label in PLANNED_STAGES:
            _stages[name] = {"name": name, "label": label, "status": "pending", "duration_ms": None}


@contextmanager
def stage(name: str, label: str | None = None) -> Iterator[None]:
    """Time one startup stage; records failure and re-raises."""
    global _current, _error
    started = time.monotonic()
    with _lock:
        entry = _stages.setdefault(
            name, {"name": name, "label": label or name, "status": "pending", "duration_ms": None}
        )
        if label:
            entry["label"] = label
        entry["status"] = "running"
        _current = name
    try:
        yield
    except BaseException as exc:
        with _lock:
            entry["status"] = "failed"
            entry["duration_ms"] = round((entry["duration_ms"] or 0) + (time.monotonic() - started) * 1000, 1)
            _error = f"{type(exc).__name__}: {exc}"
            _current = None
        raise
    with _lock:
        entry["status"] = "done"
        entry["duration_ms"] = round((entry["duration_ms"] or 0) + (time.monotonic() - started) * 1000, 1)
        if _current == name:
            _current = None


def mark_ready() -> None:
    global _ready, _ready_at, _current
    with _lock:
        _ready = True
        _ready_at = time.monotonic()
        _current = None


def is_ready() -> bool:
    with _lock:
        return _ready


def snapshot() -> dict[str, Any]:
    """JSON-ready startup state for the splash screen / diagnostics."""
    now = time.monotonic()
    with _lock:
        stages = [dict(entry) for entry in _stages.values()]
        done = sum(1 for entry in stages if entry["status"] == "done")
        current = next((entry for entry in stages if entry["name"] == _current), None)
        elapsed = None if _started_at is None else round(((_ready_at or now) - _started_at) * 1000, 1)
        return {
            "ready": _ready,
            "active": _active,
            "stage": _current,
            "label": current["label"] if current else ("Ready" if _ready else "Starting"),
            "error": _error,
            "elapsed_ms": elapsed,
            "progress": 1.0 if _ready else (round(done / len(stages), 3) if stages else 0.0),
            "stages": stages,
        }


def reset_for_tests() -> None:
    """Restore the default ready state (tests must not leak the gate)."""
    global _active, _ready, _started_at, _ready_at, _current, _error
    with _lock:
        _active = False
        _ready = True
        _started_at = None
        _ready_at = None
        _current = None
        _error = None
        _stages.clear()
