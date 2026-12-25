# VCClient Forge v2.0.78-forge.0.8.0

Domain build of VCClient Forge (GPLv3 combined work; upstream MIT).

## Highlights
- Browse voices: card grid, play samples, one-click install + auto-select
- First-run wizard, VB-CABLE one-click setup, routing presets (Discord/OBS/VRChat)
- Scenes, global hotkeys, OBS automation + one-click stream setup
- Latency budget, adaptive chunk, loopback latency measurement, performance profiles
- Effects chain, cleanup denoise/de-reverb, voice morphing, voice disguise, accent flavors
- VST3 hosting (bundled pedalboard) + curated plugin pack installer
- Multi-voice cast, scene triggers, push-to-talk/VAD, feedback guard
- Pitch matching, per-voice memory, GPU monitor, crash/session recovery
- Backup/restore, model storage manager, notification center, built-in updater
- Live translation voice (sentence-based, own API key in settings)
- Error messages with Fix buttons; faster startup with splash; model warm-up

## Install / update
Download `vcclient-win-x64-standard-v2.0.78-forge.0.8.0.7z` (or `.zip` if attached),
extract, run `vcclient-forge.exe`. Existing installs: use the in-app Updates
panel — settings, models and modules are preserved, rollback is kept.

## Publishing this release (maintainer)
1. Push branch `forge` (done by Muse).
2. On GitHub: Releases → Draft a new release → tag `v2.0.78-forge.0.8.0`
   targeting `forge` → paste these notes → Publish. Creating the tag triggers
   Release Builds, which attaches `dist/*.7z` assets automatically.
3. Optional but preferred for in-app update: also attach a `.zip` of the
   Windows standard package and `SHA256SUMS.txt` (updater prefers zip +
   checksum; .7z works when 7-Zip is present, GitHub asset digest is used
   for verification either way).
