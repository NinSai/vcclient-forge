"""Multi-voice cast: named characters on hotkey slots (batch3 feature 6).

A cast profile is a grid of slots; each slot is a character (label, color,
short icon text) bound to an installed voice (``model_id``), an optional
global hotkey, and optional per-slot voice overrides (pitch/formant/index/
input-pitch) so the same voice can play two characters. Multiple named
profiles persist in a sidecar ``cast.json`` next to the config file (same
precedent as ``voice_memory.json`` / ``obs_password.txt``), because settings
has no cast field and this feature must stay additive.

Only the *active* profile's hotkeys are registered (switching profile
re-registers), so two profiles may reuse a combo. Within a profile combos
must be unique (validated); conflicts against scene hotkeys and built-in
action bindings are *reported* (``cast_conflicts``), not blocked: the
existing binding wins registration (HotkeyManager is first-wins and cast
bindings are appended last), and the UI shows the clash.

Activation itself lives in the router: it reuses the scene mechanism
(``apply_snapshot`` on a ``model_copy`` of the running snapshot). Note
``model_id`` is a locked session field, so a swap restarts conversion
under the hood exactly like the existing next_voice hotkey; "instant"
means one hotkey press, not zero model-load time.

Defaults are safe: a fresh store yields one "Default cast" profile with
four empty slots, no hotkeys, nothing applied.
"""

from __future__ import annotations

import math
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, Field, field_validator, model_validator

from vcclient.domain.scenes import HotkeyBinding, Scene, normalize_hotkey

MAX_SLOTS = 16
MAX_PROFILES = 32
# Slot accent palette (cycled for new slots); any #rrggbb is accepted.
PALETTE = ("#7c5cff", "#00b3a4", "#ff8a3d", "#e5488c", "#3d9bff", "#8bc34a", "#ffc233", "#9e9e9e")
_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
# Emoji-free icon text: 1-3 plain characters (initials / number).
_ICON_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,2}$")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


class CastSlot(BaseModel):
    id: str = Field(default_factory=_new_id)
    label: str = ""  # character name; empty -> model name / "Slot N" in UI
    model_id: str | None = None
    hotkey: str | None = None
    color: str = PALETTE[0]
    icon_text: str = "1"
    # Per-slot overrides; None = use the voice's stored catalog defaults.
    pitch_shift: int | None = Field(default=None, ge=-24, le=24)
    formant_shift: float | None = Field(default=None, ge=-3.0, le=3.0)
    index_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    input_pitch_shift: int | None = Field(default=None, ge=-12, le=12)

    @field_validator("label")
    @classmethod
    def _label_clean(cls, v: str) -> str:
        return v.strip()[:48]

    @field_validator("model_id", mode="before")
    @classmethod
    def _model_clean(cls, v: object) -> str | None:
        if not isinstance(v, str) or not v.strip():
            return None
        return v.strip()

    @field_validator("hotkey", mode="before")
    @classmethod
    def _hotkey_valid(cls, v: object) -> str | None:
        return normalize_hotkey(v if isinstance(v, str) else None)

    @field_validator("color")
    @classmethod
    def _color_valid(cls, v: str) -> str:
        v = v.strip().lower()
        if not _COLOR_RE.match(v):
            raise ValueError("color must be #rrggbb")
        return v

    @field_validator("icon_text")
    @classmethod
    def _icon_valid(cls, v: str) -> str:
        v = v.strip()
        if len(v) > 3 or not _ICON_RE.match(v):
            raise ValueError("icon_text must be 1-3 letters/digits (no emoji)")
        return v

    @field_validator("formant_shift", "index_ratio", mode="before")
    @classmethod
    def _finite(cls, v: object) -> object:
        if isinstance(v, float) and not math.isfinite(v):
            raise ValueError("value must be finite")
        return v

    def display_label(self, model_name: str | None = None, index: int = 0) -> str:
        return self.label or model_name or f"Slot {index + 1}"


class CastProfile(BaseModel):
    id: str = Field(default_factory=_new_id)
    name: str = "Default cast"
    slots: list[CastSlot] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _name_nonempty(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("cast profile name must not be empty")
        return v[:64]

    @model_validator(mode="after")
    def _slots_sane(self) -> CastProfile:
        if len(self.slots) > MAX_SLOTS:
            raise ValueError(f"a cast profile holds at most {MAX_SLOTS} slots")
        ids = [s.id for s in self.slots]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate slot id in cast profile")
        seen: dict[str, str] = {}
        for slot in self.slots:
            if slot.hotkey:
                if slot.hotkey in seen:
                    raise ValueError(f"hotkey {slot.hotkey} is used by two slots in this cast")
                seen[slot.hotkey] = slot.id
        return self

    def slot(self, slot_id: str) -> CastSlot | None:
        return next((s for s in self.slots if s.id == slot_id), None)


def default_profile() -> CastProfile:
    return CastProfile(
        name="Default cast",
        slots=[CastSlot(color=PALETTE[i % len(PALETTE)], icon_text=str(i + 1)) for i in range(4)],
    )


class ActiveCast(BaseModel):
    """Last activated character; the nameplate source of truth."""

    profile_id: str
    slot_id: str
    model_id: str
    activated_at: str = Field(default_factory=_now)


class CastFile(BaseModel):
    version: int = 1
    profiles: list[CastProfile] = Field(default_factory=lambda: [default_profile()])
    active_profile_id: str | None = None
    active: ActiveCast | None = None

    @model_validator(mode="after")
    def _consistent(self) -> CastFile:
        if not self.profiles:
            self.profiles = [default_profile()]
        if len(self.profiles) > MAX_PROFILES:
            raise ValueError(f"at most {MAX_PROFILES} cast profiles")
        ids = [p.id for p in self.profiles]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate cast profile id")
        if self.active_profile_id not in ids:
            self.active_profile_id = ids[0]
        if self.active is not None:
            profile = next((p for p in self.profiles if p.id == self.active.profile_id), None)
            if profile is None or profile.slot(self.active.slot_id) is None:
                self.active = None  # character was deleted; no stale nameplate
        return self

    def profile(self, profile_id: str | None = None) -> CastProfile:
        wanted = profile_id or self.active_profile_id
        return next((p for p in self.profiles if p.id == wanted), self.profiles[0])


def cast_action(profile_id: str, slot_id: str) -> str:
    return f"cast:{profile_id}:{slot_id}"


def parse_cast_action(action: str) -> tuple[str, str] | None:
    parts = action.split(":")
    if len(parts) == 3 and parts[0] == "cast" and parts[1] and parts[2]:
        return parts[1], parts[2]
    return None


def cast_hotkey_bindings(data: CastFile) -> list[tuple[str, str]]:
    """(combo, action) pairs for the active profile only, slot order."""
    profile = data.profile()
    return [(s.hotkey, cast_action(profile.id, s.id)) for s in profile.slots if s.hotkey and s.model_id]


def cast_conflicts(
    data: CastFile,
    scenes: list[Scene] | None = None,
    bindings: list[HotkeyBinding] | None = None,
) -> list[dict]:
    """Combos claimed by the active cast AND a scene/action (or two cast
    slots, impossible via validation but checked for hand-edited files)."""
    seen: dict[str, list[str]] = {}
    profile = data.profile()
    for index, slot in enumerate(profile.slots):
        if slot.hotkey:
            seen.setdefault(slot.hotkey, []).append(f"cast:{slot.display_label(index=index)}")
    for scene in scenes or []:
        if scene.hotkey:
            seen.setdefault(scene.hotkey, []).append(f"scene:{scene.name}")
    for binding in bindings or []:
        seen.setdefault(binding.hotkey, []).append(f"action:{binding.action}")
    return [
        {"hotkey": combo, "claimed_by": owners}
        for combo, owners in sorted(seen.items())
        if len(owners) > 1 and any(o.startswith("cast:") for o in owners)
    ]


def nameplate(data: CastFile, model_names: dict[str, str] | None = None) -> dict | None:
    """Current cast member for the panel / mini overlay, or None."""
    if data.active is None:
        return None
    profile = next((p for p in data.profiles if p.id == data.active.profile_id), None)
    slot = profile.slot(data.active.slot_id) if profile else None
    if profile is None or slot is None:
        return None
    model_name = (model_names or {}).get(slot.model_id or data.active.model_id)
    return {
        "profile_id": profile.id,
        "profile_name": profile.name,
        "slot_id": slot.id,
        "label": slot.display_label(model_name, profile.slots.index(slot)),
        "color": slot.color,
        "icon_text": slot.icon_text,
        "model_id": slot.model_id or data.active.model_id,
        "model_name": model_name,
        "hotkey": slot.hotkey,
        "activated_at": data.active.activated_at,
    }


def slot_snapshot_updates(slot: CastSlot, model_defaults: dict | None = None) -> dict:
    """SessionSnapshot field updates for swapping to this slot.

    The target voice's stored catalog defaults replace the previous
    voice's pitch/formant/index/input-pitch (next_voice keeps the old
    voice's values; a character swap should not), then per-slot
    overrides win. Without catalog defaults, only model_id + overrides
    are set and the rest of the snapshot is inherited.
    """
    updates: dict = {"model_id": slot.model_id}
    for field in ("pitch_shift", "formant_shift", "index_ratio", "input_pitch_shift"):
        override = getattr(slot, field)
        if override is not None:
            updates[field] = override
        elif model_defaults and model_defaults.get(field) is not None:
            updates[field] = model_defaults[field]
    return updates


def next_slot(profile: CastProfile, current_slot_id: str | None, step: int = 1) -> CastSlot | None:
    """Next/prev slot that actually has a voice, wrapping around."""
    playable = [s for s in profile.slots if s.model_id]
    if not playable:
        return None
    ids = [s.id for s in playable]
    if current_slot_id not in ids:
        return playable[0] if step >= 0 else playable[-1]
    return playable[(ids.index(current_slot_id) + step) % len(playable)]


def default_store_path() -> Path:
    override = os.environ.get("FORGE_CAST_PATH")
    if override:
        return Path(override)
    from vcclient.voice_changer import voice_changer_const

    return Path(voice_changer_const.ConfigFile).with_name("cast.json")


class CastStore:
    """Thread-safe sidecar persistence; corrupt file -> defaults, never raises on load."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_store_path()
        self._lock = threading.Lock()
        self._data: CastFile | None = None
        self.load_error: str | None = None

    def _load_locked(self) -> CastFile:
        if self._data is None:
            try:
                self._data = CastFile.model_validate_json(self.path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                self._data = CastFile()
            except Exception as exc:  # corrupt/foreign file: start empty, keep evidence
                self.load_error = str(exc)
                self._data = CastFile()
        return self._data

    def load(self) -> CastFile:
        with self._lock:
            return self._load_locked().model_copy(deep=True)

    def update(self, mutate) -> CastFile:
        """Mutate a deep copy, re-validate, persist atomically, return it.

        Validation failure raises and leaves the stored file untouched.
        """
        with self._lock:
            draft = self._load_locked().model_copy(deep=True)
            mutate(draft)
            validated = CastFile.model_validate(draft.model_dump())
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_text(validated.model_dump_json(indent=2), encoding="utf-8")
            tmp.replace(self.path)  # atomic on Windows + POSIX
            self._data = validated
            return validated.model_copy(deep=True)
