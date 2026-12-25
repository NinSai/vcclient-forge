"""Scheduled / foreground-app scene triggers — pure domain logic.

Opt-in automation that switches scenes when a time window is active or a
foreground app matches. Everything here is deterministic given an injected
clock and foreground sample; the router owns threads, persistence and the
actual scene apply.

Conflict rules (also shown in the UI):
  1. Master switch off (default) -> never applies anything.
  2. Manual override wins: if the user applies a scene (or tweaks the
     session so it no longer matches the scene automation last applied),
     automation is suppressed for ``manual_override_cooldown_sec``.
     It resumes early if the desired scene converges to the manual one.
  3. App vs schedule: ``priority`` decides (default "app" — the foreground
     app is the more specific signal). Within one kind, the first enabled
     matching trigger in list order wins.
  4. Triggers only switch *to* a scene. When a window ends or the app
     loses focus, the current scene stays until another trigger or the
     user changes it; automation never stops conversion or reverts.
  5. Unless ``apply_when_stopped`` is set, triggers only switch scenes
     while conversion is already running — a schedule must not start the
     microphone unattended by default.

Schedule windows are [start, end) local time. ``end <= start`` wraps past
midnight and the window belongs to the day it starts (Fri 22:00-02:00 is
active Sat 01:00). Empty ``days`` means every day; days are 0=Mon..6=Sun.
"""

from __future__ import annotations

import re
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from typing import Literal

from pydantic import BaseModel, Field, field_validator

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def _parse_hhmm(value: str) -> time:
    match = _TIME_RE.match(value.strip())
    if not match:
        raise ValueError(f"expected HH:MM (24h), got {value!r}")
    return time(int(match.group(1)), int(match.group(2)))


class ScheduleTrigger(BaseModel):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    scene_id: str
    enabled: bool = True
    days: list[int] = Field(default_factory=list)  # 0=Mon..6=Sun, [] = daily
    start: str = "20:00"
    end: str = "23:00"

    @field_validator("id", mode="before")
    @classmethod
    def _id_default(cls, v: object) -> str:
        return v if isinstance(v, str) and v.strip() else uuid.uuid4().hex[:12]

    @field_validator("scene_id")
    @classmethod
    def _scene_id_nonempty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("scene_id must not be empty")
        return v.strip()

    @field_validator("days", mode="before")
    @classmethod
    def _days_valid(cls, v: object) -> list[int]:
        if not isinstance(v, list):
            return []
        days = sorted({int(d) for d in v})
        if any(d < 0 or d > 6 for d in days):
            raise ValueError("days must be 0 (Mon) .. 6 (Sun)")
        return days

    @field_validator("start", "end")
    @classmethod
    def _time_valid(cls, v: str) -> str:
        parsed = _parse_hhmm(v)
        return f"{parsed.hour:02d}:{parsed.minute:02d}"


class AppTrigger(BaseModel):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    scene_id: str
    enabled: bool = True
    process_name: str = ""  # e.g. "obs64.exe"; ".exe" optional, case-insensitive
    title_contains: str = ""  # optional substring of the window title

    @field_validator("id", mode="before")
    @classmethod
    def _id_default(cls, v: object) -> str:
        return v if isinstance(v, str) and v.strip() else uuid.uuid4().hex[:12]

    @field_validator("scene_id")
    @classmethod
    def _scene_id_nonempty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("scene_id must not be empty")
        return v.strip()

    @field_validator("process_name", "title_contains")
    @classmethod
    def _trim(cls, v: str) -> str:
        return v.strip()[:200]


class TriggerSettings(BaseModel):
    """Persisted as scene_triggers.json next to the main config (sidecar,
    like transmit.json). Defaults are fully off / safe."""

    enabled: bool = False
    priority: Literal["app", "schedule"] = "app"
    manual_override_cooldown_sec: int = Field(default=1800, ge=0, le=86400)
    apply_when_stopped: bool = False
    poll_interval_sec: float = Field(default=2.0, ge=0.5, le=60.0)
    schedules: list[ScheduleTrigger] = Field(default_factory=list)
    apps: list[AppTrigger] = Field(default_factory=list)


@dataclass(frozen=True)
class ForegroundApp:
    process_name: str  # basename, e.g. "obs64.exe"
    title: str
    pid: int | None = None


def foreground_available() -> tuple[bool, str | None]:
    if sys.platform != "win32":
        return False, f"foreground-app detection needs Windows (this is {sys.platform})"
    return True, None


def foreground_app() -> ForegroundApp | None:
    """Foreground window's process basename + title via Win32, else None.

    Never raises: any failure (non-Windows, no foreground window, access
    denied on the process) returns None and app triggers simply don't match.
    """
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        length = user32.GetWindowTextLengthW(hwnd)
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buffer, length + 1)
        title = buffer.value

        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        process_name = ""
        if pid.value:
            process_query_limited = 0x1000
            handle = kernel32.OpenProcess(process_query_limited, False, pid.value)
            if handle:
                try:
                    size = wintypes.DWORD(1024)
                    path = ctypes.create_unicode_buffer(size.value)
                    if kernel32.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size)):
                        process_name = path.value.replace("\\", "/").rsplit("/", 1)[-1]
                finally:
                    kernel32.CloseHandle(handle)
        if not process_name and not title:
            return None
        return ForegroundApp(process_name=process_name, title=title, pid=pid.value or None)
    except Exception:
        return None


def _norm_process(name: str) -> str:
    lowered = name.strip().lower().replace("\\", "/").rsplit("/", 1)[-1]
    return lowered[:-4] if lowered.endswith(".exe") else lowered


def app_matches(trigger: AppTrigger, fg: ForegroundApp | None) -> bool:
    if not trigger.enabled or fg is None:
        return False
    if trigger.process_name and _norm_process(trigger.process_name) != _norm_process(fg.process_name):
        return False
    if trigger.title_contains and trigger.title_contains.lower() not in fg.title.lower():
        return False
    # A trigger with neither criterion would match everything: never match.
    return bool(trigger.process_name or trigger.title_contains)


def schedule_active(trigger: ScheduleTrigger, now: datetime) -> bool:
    if not trigger.enabled:
        return False
    start, end = _parse_hhmm(trigger.start), _parse_hhmm(trigger.end)
    current = now.time()
    days = trigger.days
    if start < end:
        return (not days or now.weekday() in days) and start <= current < end
    # Wraps past midnight (or start == end = all day): the evening part
    # belongs to today's weekday, the after-midnight part to yesterday's.
    if current >= start:
        return not days or now.weekday() in days
    if current < end or start == end:
        yesterday = (now - timedelta(days=1)).weekday()
        return not days or yesterday in days
    return False


@dataclass
class Decision:
    action: Literal["apply", "none"]
    scene_id: str | None = None  # scene to apply (action == "apply")
    desired_scene_id: str | None = None
    source: Literal["app", "schedule"] | None = None
    reason: str = ""
    override_until: datetime | None = None


@dataclass
class TriggerEngine:
    """Stateful evaluator. Feed it ticks; it returns at most one apply.

    ``current_scene_id`` is the scene the live session currently matches
    (None = stopped or tweaked away from every scene). It is how manual
    changes are detected without hooking every manual apply path; the
    router may also call :meth:`note_manual_apply` directly when wired.
    """

    settings: TriggerSettings = field(default_factory=TriggerSettings)
    last_applied_scene_id: str | None = None
    _override_scene_id: str | None = None
    _override_until: datetime | None = None
    _override_armed: bool = False  # an override exists (scene may be None)
    _last_desired: str | None = None
    _failed_scene_id: str | None = None
    _seen_current_scene_id: str | None = None

    def apply_settings(self, settings: TriggerSettings) -> None:
        self.settings = settings
        self._failed_scene_id = None
        if not settings.enabled:
            self._clear_override()
            self._last_desired = None

    def note_manual_apply(self, scene_id: str | None, now: datetime) -> None:
        self._override_scene_id = scene_id
        self._override_armed = True
        self._override_until = now + timedelta(seconds=self.settings.manual_override_cooldown_sec)

    def clear_override(self) -> None:
        self._clear_override()

    def _clear_override(self) -> None:
        self._override_scene_id = None
        self._override_until = None
        self._override_armed = False

    def note_apply_failed(self, scene_id: str) -> None:
        # Don't retry a broken/missing scene every poll; a desired-scene
        # change (or settings save) re-arms it.
        self._failed_scene_id = scene_id

    def _desired(self, now: datetime, fg: ForegroundApp | None) -> tuple[str | None, str | None]:
        by_kind: dict[str, str | None] = {"app": None, "schedule": None}
        for trigger in self.settings.apps:
            if app_matches(trigger, fg):
                by_kind["app"] = trigger.scene_id
                break
        for trigger in self.settings.schedules:
            if schedule_active(trigger, now):
                by_kind["schedule"] = trigger.scene_id
                break
        first = self.settings.priority
        second = "schedule" if first == "app" else "app"
        if by_kind[first]:
            return by_kind[first], first
        if by_kind[second]:
            return by_kind[second], second
        return None, None

    def tick(
        self,
        now: datetime,
        fg: ForegroundApp | None,
        *,
        session_running: bool,
        current_scene_id: str | None,
    ) -> Decision:
        if not self.settings.enabled:
            return Decision("none", reason="disabled")
        desired, source = self._desired(now, fg)
        if desired != self._last_desired:
            self._failed_scene_id = None
        self._last_desired = desired

        # Detect a manual change: the live session *transitioned* away from
        # what automation last applied (different scene, or tweaked while
        # running). Transition-only, so clearing the override or a failed
        # apply does not immediately re-arm it. Only meaningful once
        # automation has applied something.
        if (
            self.last_applied_scene_id is not None
            and session_running
            and current_scene_id != self._seen_current_scene_id
            and current_scene_id != self.last_applied_scene_id
            and not (self._override_armed and self._override_scene_id == current_scene_id)
        ):
            self.note_manual_apply(current_scene_id, now)
        if session_running:
            self._seen_current_scene_id = current_scene_id

        if self._override_armed:
            if desired is not None and desired == self._override_scene_id:
                self._clear_override()  # converged; automation may resume
                self.last_applied_scene_id = desired
            elif self._override_until is not None and now < self._override_until:
                return Decision(
                    "none",
                    desired_scene_id=desired,
                    source=source,  # type: ignore[arg-type]
                    reason="manual_override",
                    override_until=self._override_until,
                )
            else:
                self._clear_override()  # cooldown expired

        if desired is None:
            return Decision("none", reason="no_trigger_matched")
        if desired == self._failed_scene_id:
            return Decision("none", desired_scene_id=desired, source=source, reason="apply_failed")  # type: ignore[arg-type]
        if not session_running and not self.settings.apply_when_stopped:
            return Decision("none", desired_scene_id=desired, source=source, reason="session_stopped")  # type: ignore[arg-type]
        if session_running and current_scene_id == desired:
            self.last_applied_scene_id = desired
            return Decision("none", desired_scene_id=desired, source=source, reason="already_active")  # type: ignore[arg-type]
        if not session_running and desired == self.last_applied_scene_id and self._override_armed is False:
            # apply_when_stopped and we already started this scene; the user
            # stopping conversion afterwards must not be fought.
            return Decision("none", desired_scene_id=desired, source=source, reason="already_applied")  # type: ignore[arg-type]
        self.last_applied_scene_id = desired
        return Decision("apply", scene_id=desired, desired_scene_id=desired, source=source, reason="trigger_matched")  # type: ignore[arg-type]

    def status(self) -> dict:
        return {
            "last_applied_scene_id": self.last_applied_scene_id,
            "desired_scene_id": self._last_desired,
            "override_scene_id": self._override_scene_id if self._override_armed else None,
            "override_until": self._override_until.isoformat()
            if self._override_armed and self._override_until
            else None,
            "failed_scene_id": self._failed_scene_id,
        }
