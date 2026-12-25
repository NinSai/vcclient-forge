# Model Warm-up and Audio Thread Priority

Implemented (features 3 + 6); UI/router wiring is a one-liner each, noted in
`vcserver_rest_api_warmup.py` and `ModelWarmupPanel.svelte`.

## Warm-up

- Selecting a model (or UI startup) POSTs `/api/domain/model-warmup`; the
  backend builds the pipeline (embedder/pitch/RVC ONNX sessions + dummy
  inference) on a daemon thread and parks it in the session pipeline cache
  (`session_manager._warm_pipeline` + existing `_pipeline_cache_key/ref`),
  so Start reuses it. Status: `cold|warming|ready|skipped|error|disabled`.
- Params mirror Start (persisted device/extra-frame/morph, model's stored
  chunk/pitch/boost/formant) so the cache key matches. Changing those
  before Start simply misses the cache and loads normally.
- VRAM guard reuses `gpu_monitor`: known free memory must cover the
  estimate (2× model+index files + 384 MiB, min 512 MiB) plus a reserve
  (default 512 MiB), else `skipped` with a warning. Backends without live
  VRAM (DirectML/WebGPU/OpenVINO) proceed on total memory with a warning.
- Switching model/device cancels: generation counter, superseded loads are
  discarded on completion (ORT creation cannot be interrupted), only one
  warm pipeline is retained, WebGPU drops are gc'd. Start during a matching
  warm-up waits for it in the startup thread instead of double-loading.
- No device fallback during warm-up (a fallback pipeline would not match
  the Start cache key); Start keeps its fallback. Morph voice B still
  loads at Start. Default on; can be turned off (releases the pipeline).

## Audio thread priority (Windows)

- Conversion thread: existing MMCSS "Pro Audio" context, now gated by a
  setting and extended with `AvSetMmThreadPriority(HIGH)` +
  `SetThreadPriority` (above-normal/highest; never `TIME_CRITICAL`),
  restored on exit.
- PortAudio input/output/monitor callback threads register themselves on
  first callback (`boost_current_audio_thread`, thread-local check after
  that) and are reverted on stream stop via duplicated thread handles.
- Default on (preserves the previous unconditional MMCSS behaviour);
  turning it off applies from the next session. No-op off Windows except
  the existing macOS QoS; every Win32 failure is logged and ignored.
- Trade-off: fewer dropouts under load vs. competing with games/other
  apps for CPU; the gentler `above_normal` level is offered.

Settings persist in `warmup_audio.json` beside the main config.
