"""Scene triggers: schedule/app matching, priority, manual-override logic."""

from datetime import datetime, timedelta

import pytest

from vcclient.domain.scene_triggers import (
    AppTrigger,
    ForegroundApp,
    ScheduleTrigger,
    TriggerEngine,
    TriggerSettings,
    app_matches,
    foreground_app,
    foreground_available,
    schedule_active,
)

# 2026-12-25 is a Friday; 2026-12-28 a Monday.
FRI_2100 = datetime(2026, 12, 25, 21, 0)
MON_0900 = datetime(2026, 12, 28, 9, 0)


def sched(scene="s1", **kw):
    return ScheduleTrigger(scene_id=scene, **kw)


def app(scene="a1", **kw):
    return AppTrigger(scene_id=scene, **kw)


def engine(**kw):
    kw.setdefault("enabled", True)
    return TriggerEngine(TriggerSettings(**kw))


def tick(eng, now, fg=None, running=True, current=None):
    return eng.tick(now, fg, session_running=running, current_scene_id=current)


# --- schedule matching -------------------------------------------------------


def test_schedule_window_boundaries():
    trigger = sched(start="20:00", end="23:00")
    assert not schedule_active(trigger, FRI_2100.replace(hour=19, minute=59))
    assert schedule_active(trigger, FRI_2100.replace(hour=20, minute=0))
    assert schedule_active(trigger, FRI_2100.replace(hour=22, minute=59))
    assert not schedule_active(trigger, FRI_2100.replace(hour=23, minute=0))  # [start, end)


def test_schedule_days():
    weekdays = sched(days=[0, 1, 2, 3, 4], start="08:00", end="18:00")
    assert schedule_active(weekdays, MON_0900)
    assert schedule_active(weekdays, FRI_2100.replace(hour=9))  # Friday is a weekday
    assert not schedule_active(weekdays, MON_0900 - timedelta(days=2))  # Saturday
    friday_only = sched(days=[4], start="20:00", end="23:00")
    assert schedule_active(friday_only, FRI_2100)
    assert not schedule_active(friday_only, MON_0900.replace(hour=21))
    assert schedule_active(sched(start="20:00", end="23:00"), MON_0900.replace(hour=21))  # [] = daily


def test_schedule_wraps_past_midnight_belongs_to_start_day():
    friday_night = sched(days=[4], start="22:00", end="02:00")
    assert schedule_active(friday_night, FRI_2100.replace(hour=23))
    assert schedule_active(friday_night, FRI_2100 + timedelta(hours=4))  # Sat 01:00
    assert not schedule_active(friday_night, FRI_2100 + timedelta(hours=6))  # Sat 03:00
    assert not schedule_active(friday_night, FRI_2100.replace(hour=21))
    # Saturday night is not Friday's window.
    assert not schedule_active(friday_night, FRI_2100 + timedelta(days=1, hours=2))  # Sat 23:00


def test_schedule_validation():
    with pytest.raises(ValueError):
        sched(start="25:00")
    with pytest.raises(ValueError):
        sched(days=[7])
    with pytest.raises(ValueError):
        sched(scene="  ")
    assert sched(days=[4, 0, 4]).days == [0, 4]
    assert not schedule_active(sched(enabled=False, start="20:00", end="23:00"), FRI_2100)


# --- app matching ------------------------------------------------------------


def test_app_matcher_process_and_title():
    fg = ForegroundApp(process_name="obs64.exe", title="OBS Studio - Scene: Stream")
    assert app_matches(app(process_name="obs64"), fg)  # .exe optional
    assert app_matches(app(process_name="OBS64.EXE"), fg)  # case-insensitive
    assert app_matches(app(process_name=r"C:\Program Files\obs64.exe"), fg)
    assert app_matches(app(title_contains="scene: stream"), fg)
    assert app_matches(app(process_name="obs64.exe", title_contains="OBS"), fg)
    assert not app_matches(app(process_name="obs64.exe", title_contains="Discord"), fg)
    assert not app_matches(app(process_name="discord.exe"), fg)
    assert not app_matches(app(process_name=""), fg)  # no criterion never matches
    assert not app_matches(app(process_name="obs64.exe"), None)
    assert not app_matches(app(process_name="obs64.exe", enabled=False), fg)


def test_foreground_off_windows_is_honest():
    available, reason = foreground_available()
    if not available:
        assert reason and "Windows" in reason
        assert foreground_app() is None


# --- engine: priority + apply edges ------------------------------------------


def test_disabled_by_default_never_applies():
    eng = TriggerEngine(TriggerSettings(schedules=[sched(start="20:00", end="23:00")]))
    assert tick(eng, FRI_2100).reason == "disabled"
    assert TriggerSettings().enabled is False


def test_schedule_applies_once_then_already_active():
    eng = engine(schedules=[sched(start="20:00", end="23:00")])
    decision = tick(eng, FRI_2100, current="other")
    assert (decision.action, decision.scene_id, decision.source) == ("apply", "s1", "schedule")
    assert tick(eng, FRI_2100, current="s1").reason == "already_active"


def test_app_priority_over_schedule_and_configurable():
    fg = ForegroundApp(process_name="game.exe", title="Game")
    both = dict(
        schedules=[sched("sched-scene", start="20:00", end="23:00")],
        apps=[app("app-scene", process_name="game.exe")],
    )
    decision = tick(engine(**both), FRI_2100, fg, current="x")
    assert (decision.scene_id, decision.source) == ("app-scene", "app")
    decision = tick(engine(priority="schedule", **both), FRI_2100, fg, current="x")
    assert (decision.scene_id, decision.source) == ("sched-scene", "schedule")
    # First matching trigger in list order wins within a kind.
    eng = engine(apps=[app("first", process_name="game.exe"), app("second", title_contains="Game")])
    assert tick(eng, FRI_2100, fg, current="x").scene_id == "first"


def test_no_match_never_reverts():
    eng = engine(schedules=[sched(start="20:00", end="23:00")])
    assert tick(eng, FRI_2100, current="x").action == "apply"
    later = tick(eng, FRI_2100.replace(hour=23, minute=30), current="s1")
    assert (later.action, later.reason) == ("none", "no_trigger_matched")


def test_stopped_session_not_started_unless_opted_in():
    eng = engine(schedules=[sched(start="20:00", end="23:00")])
    assert tick(eng, FRI_2100, running=False).reason == "session_stopped"
    eng = engine(apply_when_stopped=True, schedules=[sched(start="20:00", end="23:00")])
    assert tick(eng, FRI_2100, running=False).action == "apply"
    # User stops conversion afterwards: automation must not fight them.
    assert tick(eng, FRI_2100, running=False).reason == "already_applied"


def test_failed_scene_not_retried_until_desired_changes():
    eng = engine(
        apps=[app("bad", process_name="a.exe"), app("good", process_name="b.exe")],
    )
    fg_a = ForegroundApp(process_name="a.exe", title="")
    assert tick(eng, FRI_2100, fg_a, current="x").scene_id == "bad"
    eng.note_apply_failed("bad")
    assert tick(eng, FRI_2100, fg_a, current="x").reason == "apply_failed"
    fg_b = ForegroundApp(process_name="b.exe", title="")
    assert tick(eng, FRI_2100, fg_b, current="x").scene_id == "good"
    assert tick(eng, FRI_2100, fg_a, current="good").scene_id == "bad"  # re-armed


# --- engine: manual override ---------------------------------------------------


def test_manual_override_wins_for_cooldown_then_resumes():
    eng = engine(
        manual_override_cooldown_sec=1800,
        apps=[app("app-scene", process_name="game.exe")],
    )
    fg = ForegroundApp(process_name="game.exe", title="Game")
    assert tick(eng, FRI_2100, fg, current="x").action == "apply"
    # User manually switches to another scene: detected via current_scene_id.
    manual_at = FRI_2100 + timedelta(minutes=5)
    decision = tick(eng, manual_at, fg, current="manual-scene")
    assert (decision.action, decision.reason) == ("none", "manual_override")
    assert decision.override_until == manual_at + timedelta(minutes=30)
    assert tick(eng, manual_at + timedelta(minutes=29), fg, current="manual-scene").reason == "manual_override"
    resumed = tick(eng, manual_at + timedelta(minutes=31), fg, current="manual-scene")
    assert (resumed.action, resumed.scene_id) == ("apply", "app-scene")


def test_manual_tweak_away_from_any_scene_also_overrides():
    eng = engine(schedules=[sched(start="20:00", end="23:00")])
    assert tick(eng, FRI_2100, current="x").action == "apply"
    # current=None while running = settings tweaked, matches no scene.
    assert tick(eng, FRI_2100, current=None).reason == "manual_override"


def test_override_converges_and_clear_override_resumes():
    eng = engine(apps=[app("app-scene", process_name="game.exe")])
    fg = ForegroundApp(process_name="game.exe", title="Game")
    eng.note_manual_apply("app-scene", FRI_2100)  # user picked what automation wants
    assert tick(eng, FRI_2100, fg, current="app-scene").reason == "already_active"
    eng.note_manual_apply("other", FRI_2100)
    assert tick(eng, FRI_2100, fg, current="other").reason == "manual_override"
    eng.clear_override()
    assert tick(eng, FRI_2100, fg, current="other").action == "apply"


def test_zero_cooldown_disables_override_protection():
    eng = engine(manual_override_cooldown_sec=0, schedules=[sched(start="20:00", end="23:00")])
    eng.note_manual_apply("other", FRI_2100)
    assert tick(eng, FRI_2100 + timedelta(seconds=1), current="other").action == "apply"


def test_disabling_clears_override_state():
    eng = engine(schedules=[sched(start="20:00", end="23:00")])
    eng.note_manual_apply("other", FRI_2100)
    eng.apply_settings(TriggerSettings(enabled=False))
    assert eng.status()["override_until"] is None
