# Wizard, routing, transmit, cleanup, morph, loopback, recovery

- First-run wizard (`domain/wizard_routing.py`, WizardPanel): skippable, re-runnable,
  browser-mic level/test phrase, echo warning, first voice via Browse voices.
- Per-app routing presets (Discord/OBS/VRChat/Generic): output to detected virtual
  cable, monitor/chunk suggestions, apply/undo, restart_required when running.
- Push-to-talk/VAD (`domain/transmit.py`): off/ptt/vad, GetAsyncKeyState polling on
  Windows + UI hold button, fail-open watchdog, never stuck muted.
- Enhanced cleanup (`domain/cleanup.py`): NumPy spectral denoise + de-reverb tail
  suppression (not DeepFilterNet), bypass bit-identical, latency declared.
- Voice morphing (`domain/morph.py`): dual-conversion crossfade, ~2x compute,
  WebGPU/same-model/SR-mismatch blocked, mix slider live, model B change = restart.
- Loopback latency (`domain/loopback.py`): chirp/click probe + cross-correlation,
  honest failure statuses, history vs LatencyBudget.
- Crash/session recovery (`domain/recovery_session.py`): continuous snapshot,
  clean-exit marker, one-click restore offer after unclean shutdown.

## Batch 2-4 additions
- Pitch match + per-voice memory, mini overlay (?view=mini), GPU/VRAM monitor +
  fallback, feedback guard, scheduled/app-triggered scenes.
- Multi-voice cast, backup/restore (no OBS password/weights), performance
  profiles, voice disguise (not guaranteed anonymity).
- Live translation voice: sentence push-to-talk via OpenAI (user key in settings
  only), transcript/translation/TTS playback; RVC routing unavailable (bulk queue
  bound to live session), Gemini/local are architecture-only.
- Accent-flavor presets (not accent conversion), VST3 hosting via optional
  pedalboard bundled (GPLv3 accepted for this fork; isolated worker, crash bypass),
  one-click OBS stream setup (backup/preview/undo, own sources only).
- One-click VB-CABLE setup (`domain/vbcable.py` + VbCablePanel in Routing /
  Wizard routing step / Controls): detects existing cable; if missing,
  downloads pinned official Driver Pack 46 from download.vb-audio.com
  (SHA-256 verified, donationware terms accepted in UI, never bundled),
  launches official setup visibly via UAC runas (never silent), polls device
  reload for CABLE Input/Output, pending sidecar survives reboot, then
  auto-configures routing preset and verifies with an 880 Hz test tone
  (CABLE Input -> CABLE Output level). Windows-only install; macOS links out.
- Model storage manager (`domain/storage.py` + StoragePanel): per-model sizes
  (onnx/pth/index breakdown), last-used stamps, bulk delete (confirm-gated,
  selected/running protected, traversal-guarded), move library folder with
  progress job, verification, config switch, and rollback on failure.
- Startup shell: backend listens immediately with splash + `GET
  /api/domain/startup` stage timings; heavy imports (SciPy) deferred; API
  gated 503+Retry-After until ready. Import main 2.45-2.72s -> 0.56s (Linux VM).
