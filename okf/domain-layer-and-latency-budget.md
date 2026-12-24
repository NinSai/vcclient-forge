---
title: "Domain layer, latency budget, output effects, calibration"
---

# Domain layer (implemented)

`backend/vcclient/domain/` holds pure, unit-tested domain logic ported as
concepts (not code) from the w-okada v3 DDD design:

- `core.py` — value ranges shared with session validation, `VoiceCapabilities`
  (exposed additively as `Model.capabilities`; protect/speaker/vocoder are
  honestly unsupported/unknown in Forge), `ConversionSession` state machine,
  `LatencyBudget` (chunk fill + crossfade/SOLA holdback + effects; processing
  p50/p99 reported as headroom, not added), auto-tune proposals, and the
  opt-in adaptive-quality policy (proposal only; chunk/extra are locked while
  running, so applying means restarting the session).
- `effects.py` — output chain (3-band EQ, compressor, limiter with 5 ms
  lookahead, loudness normalize). Default off; bypass is bit-identical.
  Settings persist in user settings (`output_effects`, `adaptive_quality`)
  and are inherited by sessions whose snapshot leaves them null.
- `calibration.py` — WAV analysis (noise floor, RMS/peak, median F0 via
  autocorrelation) returning suggested gain/gate/pitch shift. Suggestions
  only, never auto-applied.

API (additive): `GET /api/domain/latency-budget`,
`POST /api/domain/autotune`, `POST /api/domain/calibration`.
`SessionState` gains `latency_budget` and `adaptive_event`.
Audio devices gain `virtual_mic_kind` (vb-cable/voicemeeter/virtual) for
Windows routing hints. Module files on disk are now SHA-256 verified on
reload (cached by size/mtime), failing closed on mismatch.

Frontend: `DomainPanel.svelte` (latency stacked bar, auto-tune, effects,
adaptive toggle, calibration upload) in the controls column.
