# Scenes, Hotkeys & OBS (Phase 3)

Implemented (additive, opt-in, defaults off):

- **Scenes** (`backend/vcclient/domain/scenes.py`): named full session-snapshot
  records persisted in user settings (`scenes`), CRUD + duplicate + apply via
  `/api/domain/scenes`. Apply live-updates when only unlocked fields change;
  locked-field changes restart the session and report `restarted: true`.
- **Global hotkeys** (`domain/hotkeys.py`): Win32 `RegisterHotKey` via ctypes on
  a message-loop thread; scene hotkeys plus toggle conversion/passthrough and
  next/prev voice. Non-Windows/headless reports unavailable in
  `GET /api/domain/hotkeys` status; duplicate/in-use combos are reported, never fatal.
- **OBS** (`domain/obs.py`): minimal obs-websocket v5 client over the `websockets`
  package already in the lockfile (uvicorn[standard]). Scene switch on scene
  apply; opt-in input mute/unmute/volume on conversion start/stop via scene/hotkey
  actions. Password stored in `settings/obs_password.txt` (separate from settings
  JSON, never returned by the API). Failures are logged only.
- **Library**: per-model tags/favourites in settings (`model_meta`),
  `/api/domain/model-meta`, search/filter in the Scenes panel.
- Frontend: `ScenesPanel.svelte` (scene list, hotkey capture, OBS form, library).
