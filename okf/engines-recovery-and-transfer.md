# Engines, recovery, and settings transfer (Phase 4)

## Real today
- `ConversionEngine` port + registry (`backend/vcclient/domain/engines.py`):
  RVC is the only live engine, over existing backends (CPU, DirectML, CUDA,
  TensorRT-RTX, OpenVINO, WebGPU, MLX) and FCPE/RMVPE pitch estimators.
- Device-loss recovery: 5 s watcher while running; a disappeared input/output/
  monitor device falls back to the system default via session restart, with a
  status event (`GET /api/domain/recovery`). Opt-out: `device_recovery_enabled`.
- Settings export/import: schema v1 JSON (scenes, hotkeys, OBS config without
  password, model meta, effects, adaptive), dry-run diff, v0 migration,
  future-version rejection.
- Local telemetry aggregate (opt-in, default off, endpoint unset = no-op;
  nothing is ever sent by this code).

## Honest stubs / deferred
- Beatrice / Seed-VC are optional ONNX slots: discovery + graph validation
  only (`weights_required` / `unsupported_graph`). No inference wiring, no
  fake conversion. Note upstream Forge deliberately removed Beatrice; the slot
  exists so a user-supplied graph can be validated before any wiring decision.
- VST3/CLAP: discovery/metadata scan of standard folders only. Plugin
  binaries are never loaded; hosting needs a safe host dependency decision.
- Out-of-process conversion worker: `SupervisionPolicy` (heartbeat, restart
  budget, backoff) is implemented and tested, but process isolation itself is
  deferred — PortAudio device-thread affinity and ONNX sessions are in-process
  (see AGENTS.md) and splitting them risks the audio hot path.
