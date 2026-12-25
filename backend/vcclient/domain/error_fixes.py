"""Actionable Fix descriptors for common errors.

classify_error(code, message) -> fix dict {id, label, panel?, endpoint?,
method?} or None. The frontend renders a Fix button: endpoint fixes call
the API, panel fixes open the named panel. notify_error() posts a
notification carrying the fix so it is actionable from the bell too.
"""
from __future__ import annotations

import re
from typing import Any

_RULES: list[tuple[re.Pattern, dict]] = [
    (re.compile(r"device.*(not found|missing|unavailable|invalid)|no such device|paInvalidDevice", re.I),
     {"id": "rescan_devices", "label": "Rescan devices", "endpoint": "/api/devices/audio/reload", "method": "POST", "panel": "audio"}),
    (re.compile(r"port.*in use|address already in use|WinError 10048|EADDRINUSE", re.I),
     {"id": "port_in_use", "label": "How to fix: close the other copy", "panel": "diagnostics"}),
    (re.compile(r"model.*(not found|missing|corrupt|invalid|failed to load)|no such model", re.I),
     {"id": "redownload_model", "label": "Browse / re-download voice", "panel": "browse"}),
    (re.compile(r"obs.*(disconnect|not running|connection|refused|timeout)", re.I),
     {"id": "reconnect_obs", "label": "Reconnect OBS", "endpoint": "/api/domain/obs/test", "method": "POST", "panel": "stream"}),
    (re.compile(r"vst|plugin.*(load|scan|failed)", re.I),
     {"id": "open_vst", "label": "Open VST3 panel", "panel": "vst"}),
    (re.compile(r"virtual cable|cable (input|output).*not|vb-?cable.*(missing|not)", re.I),
     {"id": "vbcable_wizard", "label": "Set up virtual cable", "panel": "vbcable"}),
    (re.compile(r"microphone|mic.*(permission|denied|not found)", re.I),
     {"id": "select_device", "label": "Select microphone", "panel": "audio"}),
]


def classify_error(code: str | None, message: str | None) -> dict | None:
    text = f"{code or ''} {message or ''}"
    for pattern, fix in _RULES:
        if pattern.search(text):
            return dict(fix)
    return None


def notify_error(title: str, message: str, *, code: str | None = None,
                 dedupe_key: str | None = None) -> dict | None:
    """Post an error notification with a Fix action when classified."""
    from vcclient.domain.notifications import notify

    fix = classify_error(code, message)
    action: dict[str, Any] | None = None
    if fix:
        action = {"label": f"Fix: {fix['label']}", "fix": fix}
    return notify("error", title, message, level="error",
                  dedupe_key=dedupe_key or f"error:{code or title}", action=action)
