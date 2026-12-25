# Notification center + built-in updater (feature 14)

Implemented 2026-12-25. Backend: `domain/notifications.py`,
`domain/updater.py`, `server/vcserver_rest_api_notifications.py`.
Frontend: `NotificationCenter.svelte` (bell + badge + panel),
`UpdatesPanel.svelte`. Tests: `backend/tests/test_notifications_updater.py`
(mocked GitHub/download/process; swaps on temp dirs).

## Notification center

- Sidecar `settings/notifications.json` (`FORGE_NOTIFICATIONS_PATH`
  overrides), atomic writes, capped at 200, read/dismiss persisted.
- Kinds `install|update|error|info`, levels `info|success|warning|error`,
  optional https action link, scalar-only meta (secret-looking keys dropped).
- `dedupe_key`: repeat events update in place; a dismissed entry never
  resurfaces under the same key (update-available nags once per version).
- Producer helper for any backend code (never raises):

  ```python
  from vcclient.domain.notifications import notify
  notify("install", "Model installed", "Voice A is ready.",
         level="success", dedupe_key="model-install:voice-a")
  ```

  Wired producers today: update available / staged / download failed /
  applied / failed / interrupted-recovered. Install-complete hooks in
  model/VST code are one-liners with the helper above (not added there
  to avoid touching parallel work).
- API: `GET /api/domain/notifications`, `POST .../{id}/read`,
  `POST .../read-all`, `POST .../{id}/dismiss`, `POST .../clear`.

## Updater

Repo `NinSai/vcclient-forge`, unauthenticated GitHub API, no token.
Current version from `vcclient.const.VERSION`; commit shown only when
`FORGE_BUILD_COMMIT`/`GIT_COMMIT` is set (packaged builds embed none)
and never compared. Edition from `FORGE_EDITION` (default `standard`).

**Never silent.** Check, download, apply, rollback and discard each
require an explicit user action; download/apply/rollback/discard
require `{"confirm": true}` (the panel asks twice, inline).

1. **Check** (`POST /api/domain/updates/check`): `releases/latest`.
   404 → status explains no release exists yet and links Releases +
   Actions (artifacts need a GitHub login, cannot be fetched in-app).
   A newer tag posts a deduped notification. This complements the QoL
   update banner (cached/opt-out); the panel is the explicit path.
2. **Download** (`POST .../download`): picks the Windows asset for the
   edition (`.zip` preferred over `.7z`; nvidia assets only for the
   nvidia edition), streams with progress (poll `GET .../status`),
   host-allowlisted redirects, 2 GiB cap. SHA-256 from the GitHub API
   asset `digest`, else a checksum asset (`*.sha256`/`SHA256SUMS*`),
   else download is refused unless the user also confirms
   `accept_unverified` (panel shows a warning + checkbox). Mismatch →
   archive deleted, error notification, nothing staged.
3. **Stage**: traversal/symlink/bomb-guarded extraction (zip via
   stdlib; 7z via a found 7-Zip binary, else a clear error — publish
   `.zip` to avoid that dependency), payload must contain `main.exe`
   at root or in one top folder, bundled `vcclient/package.json`
   version must match the tag. Staged under `.forge-update/staged/`
   with a manifest (sizes + SHA-256 of top-level executables,
   re-verified at apply).
4. **Apply** (`POST .../apply`): Windows → generated
   `.forge-update/apply-update.ps1` + `apply-config.json`; a detached
   PowerShell helper waits for the backend + desktop PIDs to exit
   (10 min), swaps top-level entries, relaunches
   `vcclient-forge.exe` (else `main.exe`). The API stops the backend
   gracefully after responding; if the desktop window stays open the
   user closes it and the helper proceeds. Non-Windows → same swap
   in-process, manual restart. Source/dev checkouts: apply/rollback
   refused (`not_packaged`) so the working tree is never overwritten.
5. **Preserved, always**: `settings/`, `model_dir/`, `modules/`,
   `.forge-update/`, plus any top-level entry not in the payload
   (user files). Only payload entries are replaced.
6. **Rollback**: replaced entries are kept in `.forge-update/previous/`
   with `previous.json`. Rollback swaps them back; the displaced
   version becomes the new `previous/` (reversible).
   `discard-previous` frees the space. Both confirm-gated.

### Failure recovery (marker files in `.forge-update/`)

- `pending-apply.json` — apply confirmed, helper waiting for close.
  If the helper dies (reboot/logoff), status shows the pending apply;
  nothing auto-applies — the user confirms again.
- `apply-in-progress.json` — written before the first move, lists
  entries + backup dir. Swap failure rolls back already-swapped
  entries immediately (Python and PowerShell paths alike). If the
  process dies mid-swap, next startup `UpdateManager.recover()`
  (router construction) restores any entry missing from the app root
  but present in the backup, writes `last-result.json`, and notifies.
  The install is never left without `main.exe` when a previous copy
  exists.
- `last-result.json` — success/failure/recovered outcome; reported
  once as a notification on next start (deduped by result id).

Honest limit: the PowerShell helper path cannot be verified off
Windows. It mirrors the tested Python `swap_entries()` semantics and
is unit-tested for generation (preserve list, markers, relaunch), but
the first real release update on Dubber's PC is the true test.

## Release process needed (to enable in-app updates)

Today builds are Actions artifacts (`package-win-x64-standard`),
which need auth. To light up the updater:

1. Bump `version` in root `package.json` (e.g. `2.0.79-forge.0.8.0`).
2. Tag `v<version>` and push the tag — `release.yml` already builds
   the matrix and attaches `dist/*.7z` to a GitHub Release on `v*`
   tags. **Or** create the release manually from a workflow artifact.
3. Prefer also attaching a **`.zip`** of the same package folder
   (`vcclient-win-x64-standard-v<version>.zip` containing the single
   top folder) so extraction needs no 7-Zip on the user's PC. The
   updater picks `.zip` over `.7z` automatically.
4. SHA-256: GitHub's API `digest` field covers assets uploaded via
   the current API; if absent, attach `SHA256SUMS.txt` with
   `<sha256>  <asset-name>` lines. Without either, users get the
   unverified-download warning flow.
5. Asset naming must contain `win` + `standard` (current
   `vcclient-win-x64-standard-v…` already does) and end `.zip`/`.7z`.
6. Release notes in the release body are shown in the panel.

Until the first such release exists, Check reports "no published
release yet" with links — by design, not an error state.
