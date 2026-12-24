# Browse voices (voice-models.com)

Built-in search/browse + one-click install for community RVC voices.

- Modes: Search (`fetch_data.php` POST, page/search), New (homepage catalog,
  empty search = latest first), Top (server-rendered `/top`, 50 rows).
  Same HTML row parser; results cached 10 min, outbound rate-limited,
  honest User-Agent, user-initiated only. No public API exists upstream,
  so parsing may break if the site redesigns.
- Install: rights confirmation required. Hugging Face direct files stream
  with 2 GB cap, per-redirect host allowlist (huggingface.co /
  cdn-lfs.huggingface.co), SSRF/private-IP blocking, sha256 recorded.
  Safe unzip (traversal/entry/size caps, only .pth/.index/icon), then the
  existing `create_model` import validates/converts/registers; failures
  leave no partial model. Provenance (source page, download URL, sha256,
  date) + tags stored in `model_meta`.
- Google Drive links return `browser_required`; Drive confirmation is
  never bypassed. Models are community uploads — users must check source
  terms and only use voices they have rights to.
