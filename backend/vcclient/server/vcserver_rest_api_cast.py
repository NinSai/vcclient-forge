"""Multi-voice cast API (batch3 feature 6).

Parent wiring:
  1. vcserver_rest_api.py, next to RestAPIVoiceMemory:
         from vcclient.server.vcserver_rest_api_cast import RestAPICast
         app_fastapi.include_router(RestAPICast().router)
  2. Hotkey registration hook — vcserver_rest_api_domain.py (single
     HotkeyManager; cast bindings appended last so scene/action combos
     keep priority and clashes surface via conflicts + manager status):
         from vcclient.server.vcserver_rest_api_cast import (
             cast_hotkey_bindings, dispatch_cast_action)
         # in _dispatch_hotkey(), first lines:
         if dispatch_cast_action(action):
             return
         # in refresh_hotkeys(), before _hotkey_manager.apply(...):
         bindings += cast_hotkey_bindings()
     This module lazy-imports apply_snapshot/refresh_hotkeys from the
     domain router inside functions, so that import creates no cycle.
     Until step 2 lands, slots still swap from the panel/API; only the
     global hotkeys are inert.
  3. Frontend: LazyPanel in Controls.svelte:
         <LazyPanel title="Multi-voice cast"
                    loader={() => import('./CastPanel.svelte')} />
  4. Mini overlay nameplate (MiniPanel.svelte, parent-owned): poll
     GET /api/domain/cast/current alongside its existing refresh() and
     render `current` ({label, color, icon_text, model_name, hotkey})
     as a chip above the voice name; hide when null. `matches_session`
     false means the live voice was changed outside the cast.

Swap mechanism: running session -> apply_snapshot(snapshot.model_copy(
update=slot_snapshot_updates(...))) — the scene/next_voice path, so a
locked-field (model_id) restart happens honestly and is reported.
Stopped session -> only settings.model_id is set and the character is
recorded as current; conversion is NOT started (no device snapshot to
start from), response says applied_live=false.

Endpoints:
  GET    /api/domain/cast                     profiles + active + nameplate + conflicts
  GET    /api/domain/cast/current             nameplate + session match (mini overlay)
  GET    /api/domain/cast/conflicts           cast vs scene/action hotkey clashes
  POST   /api/domain/cast/profiles            {name, copy_from?} -> 201 profile
  PATCH  /api/domain/cast/profiles/{id}       {name}
  DELETE /api/domain/cast/profiles/{id}       (last profile cannot be deleted)
  POST   /api/domain/cast/profiles/{id}/activate   make it the hotkey profile
  PUT    /api/domain/cast/profiles/{id}/slots      replace whole slot grid
  POST   /api/domain/cast/profiles/{id}/slots      add one slot -> 201
  PATCH  /api/domain/cast/profiles/{id}/slots/{slot_id}   partial slot edit
  DELETE /api/domain/cast/profiles/{id}/slots/{slot_id}
  POST   /api/domain/cast/profiles/{id}/slots/{slot_id}/activate   swap voice
  POST   /api/domain/cast/next | /prev        cycle playable slots (active profile)

Persistence: sidecar cast.json next to vc_conf.json (FORGE_CAST_PATH
overrides; tests use it). Defaults: one profile, four empty slots.
"""

from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter
from pydantic import BaseModel

from vcclient.domain.cast import (
    PALETTE,
    ActiveCast,
    CastFile,
    CastProfile,
    CastSlot,
    CastStore,
    cast_conflicts,
    nameplate,
    next_slot,
    parse_cast_action,
    slot_snapshot_updates,
)
from vcclient.domain.cast import (
    cast_hotkey_bindings as _bindings_for,
)
from vcclient.logger import logger
from vcclient.server.api_common import DomainApiError, DomainApiRoute

_store: CastStore | None = None
_hotkey_refresher: Callable[[], object] | None = None


def get_store() -> CastStore:
    global _store
    if _store is None:
        _store = CastStore()
    return _store


def set_hotkey_refresher(refresher: Callable[[], object] | None) -> None:
    """Optional explicit hook; default lazily calls domain refresh_hotkeys."""
    global _hotkey_refresher
    _hotkey_refresher = refresher


def _notify_hotkeys_changed() -> None:
    try:
        if _hotkey_refresher is not None:
            _hotkey_refresher()
        else:
            from vcclient.server.vcserver_rest_api_domain import refresh_hotkeys

            refresh_hotkeys()
    except Exception as exc:  # hotkeys must never break cast edits
        logger.warning("cast hotkey refresh skipped: %s", exc)


def cast_hotkey_bindings() -> list[tuple[str, str]]:
    """For refresh_hotkeys() in the domain router (see module docstring)."""
    try:
        return _bindings_for(get_store().load())
    except Exception as exc:
        logger.warning("cast hotkey bindings unavailable: %s", exc)
        return []


def dispatch_cast_action(action: str) -> bool:
    """For _dispatch_hotkey() in the domain router. True if handled."""
    parsed = parse_cast_action(action)
    if parsed is None:
        return False
    profile_id, slot_id = parsed
    try:
        activate_slot(profile_id, slot_id)
    except DomainApiError as exc:
        logger.warning("cast hotkey %s failed: %s", action, exc.message)
    return True


def _catalog() -> dict[str, object]:
    """model_id -> Model, empty if catalog unavailable (never blocks cast)."""
    try:
        from vcclient.voice_changer.model_catalog.model_catalog_manager import list_models

        return {m.id: m for m in list_models()}
    except Exception:
        return {}


def _existing_bindings() -> tuple[list, list]:
    try:
        from vcclient.voice_changer.settings_manager import get_settings

        settings, _etag = get_settings()
        return list(settings.scenes), list(settings.hotkey_bindings)
    except Exception:
        return [], []


def _state(data: CastFile) -> dict:
    catalog = _catalog()
    names = {mid: getattr(m, "name", mid) for mid, m in catalog.items()}
    scenes, bindings = _existing_bindings()
    profiles = []
    for profile in data.profiles:
        dumped = profile.model_dump()
        for slot in dumped["slots"]:
            # None = catalog unreadable, don't claim the voice is missing.
            slot["model_installed"] = (slot["model_id"] in catalog) if catalog and slot["model_id"] else None
            slot["model_name"] = names.get(slot["model_id"]) if slot["model_id"] else None
        profiles.append(dumped)
    return {
        "profiles": profiles,
        "active_profile_id": data.active_profile_id,
        "current": nameplate(data, names),
        "conflicts": cast_conflicts(data, scenes, bindings),
        "palette": list(PALETTE),
        "load_error": get_store().load_error,
    }


def _find_profile(data: CastFile, profile_id: str) -> CastProfile:
    profile = next((p for p in data.profiles if p.id == profile_id), None)
    if profile is None:
        raise DomainApiError(404, "not_found", f"Cast profile {profile_id} not found.")
    return profile


def _find_slot(profile: CastProfile, slot_id: str) -> CastSlot:
    slot = profile.slot(slot_id)
    if slot is None:
        raise DomainApiError(404, "not_found", f"Cast slot {slot_id} not found.")
    return slot


def _mutate(mutator) -> CastFile:
    try:
        return get_store().update(mutator)
    except DomainApiError:
        raise
    except Exception as exc:  # pydantic validation (dup hotkey, bad color...)
        raise DomainApiError(422, "validation_error", str(exc)) from exc


def activate_slot(profile_id: str, slot_id: str) -> dict:
    data = get_store().load()
    profile = _find_profile(data, profile_id)
    slot = _find_slot(profile, slot_id)
    if not slot.model_id:
        raise DomainApiError(409, "conflict", "This cast slot has no voice assigned yet.")
    catalog = _catalog()
    model = catalog.get(slot.model_id)
    if catalog and model is None:
        raise DomainApiError(404, "not_found", f"Voice {slot.model_id} is not installed anymore.")
    defaults = (
        {f: getattr(model, f, None) for f in ("pitch_shift", "formant_shift", "index_ratio", "input_pitch_shift")}
        if model is not None
        else None
    )

    from vcclient.voice_changer.session_manager import get_session_state

    state, _etag = get_session_state()
    result: dict = {"applied_live": False, "restarted": False, "status": state.status}
    if state.status == "running" and state.snapshot is not None:
        from vcclient.server.vcserver_rest_api_domain import apply_snapshot

        applied = apply_snapshot(state.snapshot.model_copy(update=slot_snapshot_updates(slot, defaults)))
        result.update(applied_live=True, restarted=bool(applied.get("restarted")), status=applied.get("status"))
    else:
        # No live session to swap: select the voice for next start only.
        try:
            from vcclient.voice_changer.settings_manager import mutate_settings

            mutate_settings(lambda s: setattr(s, "model_id", slot.model_id))
        except Exception as exc:
            logger.warning("cast: could not persist selected model: %s", exc)
        result["note"] = "Conversion is not running; character selected for next start."

    def _record(draft: CastFile) -> None:
        draft.active = ActiveCast(profile_id=profile_id, slot_id=slot_id, model_id=slot.model_id or "")

    updated = _mutate(_record)
    names = {mid: getattr(m, "name", mid) for mid, m in catalog.items()}
    result["current"] = nameplate(updated, names)
    result["conflicts"] = _state(updated)["conflicts"]
    return result


class ProfileCreate(BaseModel):
    name: str
    copy_from: str | None = None


class ProfilePatch(BaseModel):
    name: str | None = None


class SlotsReplace(BaseModel):
    slots: list[CastSlot]


class SlotPatch(BaseModel):
    label: str | None = None
    model_id: str | None = None
    hotkey: str | None = None
    color: str | None = None
    icon_text: str | None = None
    pitch_shift: int | None = None
    formant_shift: float | None = None
    index_ratio: float | None = None
    input_pitch_shift: int | None = None


class RestAPICast:
    """Cast API: profiles, slots, activation, nameplate, conflicts."""

    def __init__(self) -> None:
        self.router = APIRouter(route_class=DomainApiRoute)
        r = self.router.add_api_route
        r("/api/domain/cast", self.get_cast, methods=["GET"])
        r("/api/domain/cast/current", self.get_current, methods=["GET"])
        r("/api/domain/cast/conflicts", self.get_conflicts, methods=["GET"])
        r("/api/domain/cast/profiles", self.create_profile, methods=["POST"], status_code=201)
        r("/api/domain/cast/profiles/{profile_id}", self.patch_profile, methods=["PATCH"])
        r("/api/domain/cast/profiles/{profile_id}", self.delete_profile, methods=["DELETE"])
        r("/api/domain/cast/profiles/{profile_id}/activate", self.activate_profile, methods=["POST"])
        r("/api/domain/cast/profiles/{profile_id}/slots", self.replace_slots, methods=["PUT"])
        r("/api/domain/cast/profiles/{profile_id}/slots", self.add_slot, methods=["POST"], status_code=201)
        r("/api/domain/cast/profiles/{profile_id}/slots/{slot_id}", self.patch_slot, methods=["PATCH"])
        r("/api/domain/cast/profiles/{profile_id}/slots/{slot_id}", self.delete_slot, methods=["DELETE"])
        r(
            "/api/domain/cast/profiles/{profile_id}/slots/{slot_id}/activate",
            self.activate_slot_endpoint,
            methods=["POST"],
        )
        r("/api/domain/cast/next", self.next_endpoint, methods=["POST"])
        r("/api/domain/cast/prev", self.prev_endpoint, methods=["POST"])

    def get_cast(self) -> dict:
        return _state(get_store().load())

    def get_current(self) -> dict:
        data = get_store().load()
        catalog = _catalog()
        names = {mid: getattr(m, "name", mid) for mid, m in catalog.items()}
        current = nameplate(data, names)
        session: dict = {"status": "unknown", "model_id": None}
        try:
            from vcclient.voice_changer.session_manager import get_session_state

            state, _etag = get_session_state()
            session = {
                "status": state.status,
                "model_id": state.snapshot.model_id if state.snapshot else None,
            }
        except Exception:
            pass
        return {
            "current": current,
            "active_profile_id": data.active_profile_id,
            "session": session,
            "matches_session": bool(current and session["model_id"] == current["model_id"]),
        }

    def get_conflicts(self) -> dict:
        scenes, bindings = _existing_bindings()
        return {"conflicts": cast_conflicts(get_store().load(), scenes, bindings)}

    def create_profile(self, payload: ProfileCreate) -> dict:
        created: dict = {}

        def _mutate_fn(draft: CastFile) -> None:
            if payload.copy_from:
                source = _find_profile(draft, payload.copy_from)
                slots = [CastSlot.model_validate({**s.model_dump(), "id": CastSlot().id}) for s in source.slots]
                profile = CastProfile(name=payload.name, slots=slots)
            else:
                profile = CastProfile(name=payload.name, slots=[])
                profile.slots = [CastSlot(color=PALETTE[i % len(PALETTE)], icon_text=str(i + 1)) for i in range(4)]
            draft.profiles.append(profile)
            created["id"] = profile.id

        data = _mutate(_mutate_fn)
        return next(p for p in _state(data)["profiles"] if p["id"] == created["id"])

    def patch_profile(self, profile_id: str, payload: ProfilePatch) -> dict:
        def _mutate_fn(draft: CastFile) -> None:
            profile = _find_profile(draft, profile_id)
            if payload.name is not None:
                profile.name = payload.name

        data = _mutate(_mutate_fn)
        return next(p for p in _state(data)["profiles"] if p["id"] == profile_id)

    def delete_profile(self, profile_id: str) -> dict:
        def _mutate_fn(draft: CastFile) -> None:
            _find_profile(draft, profile_id)
            if len(draft.profiles) == 1:
                raise DomainApiError(409, "conflict", "The last cast profile cannot be deleted.")
            draft.profiles = [p for p in draft.profiles if p.id != profile_id]
            if draft.active_profile_id == profile_id:
                draft.active_profile_id = draft.profiles[0].id
            if draft.active and draft.active.profile_id == profile_id:
                draft.active = None

        data = _mutate(_mutate_fn)
        _notify_hotkeys_changed()
        return _state(data)

    def activate_profile(self, profile_id: str) -> dict:
        def _mutate_fn(draft: CastFile) -> None:
            _find_profile(draft, profile_id)
            draft.active_profile_id = profile_id

        data = _mutate(_mutate_fn)
        _notify_hotkeys_changed()  # hotkeys now come from this profile
        return _state(data)

    def replace_slots(self, profile_id: str, payload: SlotsReplace) -> dict:
        def _mutate_fn(draft: CastFile) -> None:
            _find_profile(draft, profile_id).slots = payload.slots

        data = _mutate(_mutate_fn)
        _notify_hotkeys_changed()
        return _state(data)

    def add_slot(self, profile_id: str, payload: CastSlot | None = None) -> dict:
        created: dict = {}

        def _mutate_fn(draft: CastFile) -> None:
            profile = _find_profile(draft, profile_id)
            slot = payload or CastSlot(
                color=PALETTE[len(profile.slots) % len(PALETTE)],
                icon_text=str(len(profile.slots) + 1),
            )
            profile.slots.append(slot)
            created["id"] = slot.id

        data = _mutate(_mutate_fn)
        _notify_hotkeys_changed()
        profile = next(p for p in _state(data)["profiles"] if p["id"] == profile_id)
        return next(s for s in profile["slots"] if s["id"] == created["id"])

    def patch_slot(self, profile_id: str, slot_id: str, payload: SlotPatch) -> dict:
        updates = payload.model_dump(exclude_unset=True)

        def _mutate_fn(draft: CastFile) -> None:
            profile = _find_profile(draft, profile_id)
            slot = _find_slot(profile, slot_id)
            merged = CastSlot.model_validate({**slot.model_dump(), **updates})
            profile.slots[profile.slots.index(slot)] = merged

        data = _mutate(_mutate_fn)
        _notify_hotkeys_changed()
        profile = next(p for p in _state(data)["profiles"] if p["id"] == profile_id)
        return {"slot": next(s for s in profile["slots"] if s["id"] == slot_id), **_state(data)}

    def delete_slot(self, profile_id: str, slot_id: str) -> dict:
        def _mutate_fn(draft: CastFile) -> None:
            profile = _find_profile(draft, profile_id)
            profile.slots.remove(_find_slot(profile, slot_id))
            if draft.active and draft.active.slot_id == slot_id:
                draft.active = None

        data = _mutate(_mutate_fn)
        _notify_hotkeys_changed()
        return _state(data)

    def activate_slot_endpoint(self, profile_id: str, slot_id: str) -> dict:
        return activate_slot(profile_id, slot_id)

    def _cycle(self, step: int) -> dict:
        data = get_store().load()
        profile = data.profile()
        current_id = data.active.slot_id if data.active and data.active.profile_id == profile.id else None
        slot = next_slot(profile, current_id, step)
        if slot is None:
            raise DomainApiError(409, "conflict", "No cast slot in the active profile has a voice assigned.")
        return activate_slot(profile.id, slot.id)

    def next_endpoint(self) -> dict:
        return self._cycle(1)

    def prev_endpoint(self) -> dict:
        return self._cycle(-1)
