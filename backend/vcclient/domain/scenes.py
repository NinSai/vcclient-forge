"""Scenes, hotkey bindings, OBS config, model tags — pure domain records.

A Scene is a named snapshot of a full session configuration (model, voice
settings, route devices, effects, adaptive flag) plus optional hotkey and
OBS scene name. The snapshot is stored as a plain dict so this module stays
free of session-manager imports; it is validated as a SessionSnapshot when
applied.
"""

from __future__ import annotations

import re
import uuid

from pydantic import BaseModel, Field, field_validator

# Win32 modifier flags (RegisterHotKey).
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

_MODIFIERS = {
    "alt": MOD_ALT,
    "ctrl": MOD_CONTROL,
    "control": MOD_CONTROL,
    "shift": MOD_SHIFT,
    "win": MOD_WIN,
    "meta": MOD_WIN,
}
_NAMED_KEYS = {
    "space": 0x20,
    "enter": 0x0D,
    "return": 0x0D,
    "esc": 0x1B,
    "escape": 0x1B,
    "tab": 0x09,
    "backspace": 0x08,
    "delete": 0x2E,
    "insert": 0x2D,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    **{f"f{i}": 0x6F + i for i in range(1, 25)},
    **{f"numpad{i}": 0x60 + i for i in range(10)},
}
HOTKEY_ACTIONS = ("toggle_conversion", "toggle_passthrough", "next_voice", "prev_voice")


def parse_hotkey(combo: str) -> tuple[int, int, str]:
    """Parse 'ctrl+alt+1' -> (modifier_flags, virtual_key, normalized_combo).

    Raises ValueError on unknown keys or a combo with no non-modifier key.
    A bare function key (F1-F24) is allowed without modifiers; other keys
    require at least one modifier so typing is never hijacked.
    """
    parts = [p.strip().lower() for p in combo.split("+") if p.strip()]
    if not parts:
        raise ValueError("hotkey is empty")
    modifiers = 0
    key: str | None = None
    for part in parts:
        if part in _MODIFIERS:
            modifiers |= _MODIFIERS[part]
        elif key is None:
            key = part
        else:
            raise ValueError(f"hotkey has more than one key: {combo!r}")
    if key is None:
        raise ValueError(f"hotkey has no key: {combo!r}")
    if len(key) == 1 and key.isalnum():
        vk = ord(key.upper())
    elif key in _NAMED_KEYS:
        vk = _NAMED_KEYS[key]
    else:
        raise ValueError(f"unknown hotkey key: {key!r}")
    is_function_key = key in _NAMED_KEYS and key.startswith("f") and key[1:].isdigit()
    if modifiers == 0 and not is_function_key:
        raise ValueError("hotkey needs a modifier (ctrl/alt/shift/win), except F1-F24")
    names = [
        n
        for n, flag in (("ctrl", MOD_CONTROL), ("alt", MOD_ALT), ("shift", MOD_SHIFT), ("win", MOD_WIN))
        if modifiers & flag
    ]
    return modifiers, vk, "+".join([*names, key])


def normalize_hotkey(combo: str | None) -> str | None:
    if combo is None or not combo.strip():
        return None
    return parse_hotkey(combo)[2]


class Scene(BaseModel):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    name: str
    snapshot: dict = Field(default_factory=dict)  # SessionSnapshot dict, validated on apply
    hotkey: str | None = None
    obs_scene: str | None = None

    @field_validator("name")
    @classmethod
    def _name_nonempty(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("scene name must not be empty")
        return v[:80]

    @field_validator("hotkey", mode="before")
    @classmethod
    def _hotkey_valid(cls, v: object) -> str | None:
        return normalize_hotkey(v if isinstance(v, str) else None)


class HotkeyBinding(BaseModel):
    """A global hotkey bound to a built-in action (scenes carry their own)."""

    action: str
    hotkey: str

    @field_validator("action")
    @classmethod
    def _action_known(cls, v: str) -> str:
        if v not in HOTKEY_ACTIONS:
            raise ValueError(f"unknown hotkey action: {v!r}")
        return v

    @field_validator("hotkey", mode="before")
    @classmethod
    def _hotkey_valid(cls, v: object) -> str:
        normalized = normalize_hotkey(v if isinstance(v, str) else None)
        if normalized is None:
            raise ValueError("hotkey must not be empty")
        return normalized


def hotkey_conflicts(scenes: list[Scene], bindings: list[HotkeyBinding]) -> list[dict]:
    """Report combos claimed by more than one scene/action."""
    seen: dict[str, list[str]] = {}
    for scene in scenes:
        if scene.hotkey:
            seen.setdefault(scene.hotkey, []).append(f"scene:{scene.name}")
    for binding in bindings:
        seen.setdefault(binding.hotkey, []).append(f"action:{binding.action}")
    return [{"hotkey": combo, "claimed_by": owners} for combo, owners in sorted(seen.items()) if len(owners) > 1]


class ObsSettings(BaseModel):
    """OBS WebSocket v5 connection + opt-in automations. Password is stored
    separately (see obs.py) and never part of this record or API responses."""

    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = Field(default=4455, ge=1, le=65535)
    input_name: str | None = None  # OBS input to mute/unmute with conversion
    mute_on_stop: bool = False
    unmute_on_start: bool = False
    volume_db_on_start: float | None = Field(default=None, ge=-100.0, le=26.0)

    @field_validator("host")
    @classmethod
    def _host_sane(cls, v: str) -> str:
        v = v.strip()
        if not v or any(c in v for c in " /\\@"):
            raise ValueError("invalid OBS host")
        return v


class ModelMeta(BaseModel):
    tags: list[str] = Field(default_factory=list)
    favourite: bool = False
    provenance: dict | None = None  # source/download/sha256 for downloaded voices
    last_used_at: float | None = None  # epoch seconds; stamped on select/convert start (storage manager)

    @field_validator("tags", mode="before")
    @classmethod
    def _clean_tags(cls, v: object) -> list[str]:
        if not isinstance(v, list):
            return []
        out: list[str] = []
        for tag in v:
            cleaned = re.sub(r"\s+", "-", str(tag).strip().lower())[:32]
            if cleaned and cleaned not in out:
                out.append(cleaned)
        return out[:16]
