"""Global hotkeys on Windows via Win32 RegisterHotKey (ctypes, no new dep).

The manager owns a message-loop thread; each registration maps a combo to an
action string ("scene:<id>" or a built-in action) dispatched to a callback.
On non-Windows or headless setups registration reports unavailable and the
rest of the app is unaffected. The registrar is injectable for tests.
"""

from __future__ import annotations

import sys
import threading
from collections.abc import Callable

from vcclient.logger import logger

from .scenes import MOD_NOREPEAT, parse_hotkey

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012


class _Win32Registrar:
    """Real RegisterHotKey backend; only constructed on Windows."""

    def __init__(self) -> None:
        import ctypes
        import ctypes.wintypes

        self._ctypes = ctypes
        self._user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        self._thread_id: int | None = None

    def run_loop(self, on_hotkey: Callable[[int], None], ready: threading.Event) -> None:
        ctypes = self._ctypes
        self._thread_id = ctypes.windll.kernel32.GetCurrentThreadId()  # type: ignore[attr-defined]
        msg = ctypes.wintypes.MSG()
        ready.set()
        while self._user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == WM_HOTKEY:
                on_hotkey(int(msg.wParam))

    def register(self, hotkey_id: int, modifiers: int, vk: int) -> bool:
        return bool(self._user32.RegisterHotKey(None, hotkey_id, modifiers | MOD_NOREPEAT, vk))

    def unregister(self, hotkey_id: int) -> None:
        self._user32.UnregisterHotKey(None, hotkey_id)

    def stop_loop(self) -> None:
        if self._thread_id is not None:
            self._user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)


class HotkeyManager:
    def __init__(self, dispatch: Callable[[str], None], registrar: object | None = None) -> None:
        self._dispatch = dispatch
        self._registrar = registrar
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._by_id: dict[int, str] = {}
        self._status: dict = {"available": False, "reason": "not started", "registered": [], "failed": []}

    @property
    def status(self) -> dict:
        with self._lock:
            return dict(self._status)

    def _ensure_registrar(self) -> object | None:
        if self._registrar is not None:
            return self._registrar
        if sys.platform != "win32":
            return None
        try:
            self._registrar = _Win32Registrar()
        except Exception as exc:  # no display / locked-down session
            logger.warning("hotkeys unavailable: %s", exc)
            return None
        return self._registrar

    def apply(self, bindings: list[tuple[str, str]]) -> dict:
        """(Re)register all (combo, action) pairs; returns status dict.

        Duplicate combos: first wins, later ones are reported as failed.
        Combos another app owns fail RegisterHotKey and are reported too.
        """
        with self._lock:
            registrar = self._ensure_registrar()
            if registrar is None:
                self._status = {
                    "available": False,
                    "reason": "global hotkeys need Windows with a desktop session",
                    "registered": [],
                    "failed": [
                        {"hotkey": combo, "action": action, "error": "unavailable"} for combo, action in bindings
                    ],
                }
                return dict(self._status)
            self._stop_locked(registrar)
            if not bindings:
                self._status = {"available": True, "reason": None, "registered": [], "failed": []}
                return dict(self._status)
            ready = threading.Event()
            self._by_id = {}
            self._thread = threading.Thread(
                target=registrar.run_loop, args=(self._on_hotkey, ready), daemon=True, name="hotkey-loop"
            )
            self._thread.start()
            ready.wait(timeout=2.0)
            registered, failed, seen = [], [], set()
            for index, (combo, action) in enumerate(bindings, start=1):
                try:
                    modifiers, vk, normalized = parse_hotkey(combo)
                except ValueError as exc:
                    failed.append({"hotkey": combo, "action": action, "error": str(exc)})
                    continue
                if normalized in seen:
                    failed.append({"hotkey": normalized, "action": action, "error": "duplicate combo"})
                    continue
                seen.add(normalized)
                if registrar.register(index, modifiers, vk):
                    self._by_id[index] = action
                    registered.append({"hotkey": normalized, "action": action})
                else:
                    failed.append(
                        {"hotkey": normalized, "action": action, "error": "RegisterHotKey failed (combo may be in use)"}
                    )
            self._status = {"available": True, "reason": None, "registered": registered, "failed": failed}
            return dict(self._status)

    def _on_hotkey(self, hotkey_id: int) -> None:
        action = self._by_id.get(hotkey_id)
        if action is None:
            return
        try:
            self._dispatch(action)
        except Exception as exc:  # a hotkey must never crash the app
            logger.warning("hotkey action %s failed: %s", action, exc)

    def _stop_locked(self, registrar: object) -> None:
        for hotkey_id in list(self._by_id):
            try:
                registrar.unregister(hotkey_id)  # type: ignore[attr-defined]
            except Exception:
                pass
        self._by_id = {}
        if self._thread is not None and self._thread.is_alive():
            registrar.stop_loop()  # type: ignore[attr-defined]
            self._thread.join(timeout=2.0)
        self._thread = None

    def stop(self) -> None:
        with self._lock:
            if self._registrar is not None:
                self._stop_locked(self._registrar)
