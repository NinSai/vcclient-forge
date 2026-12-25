<script lang="ts">
  import { onMount } from 'svelte';
  import { Download, ExternalLink, RefreshCw, RotateCcw, Trash2 } from '@lucide/svelte';

  // Built-in updater (feature 14). Mount in a LazyPanel (parent wires
  // Controls). Nothing is automatic: check, download and apply each
  // need an explicit click, and download/apply/rollback ask for an
  // inline second confirmation. Labels literal English; parent may i18n.
  interface UpdateStatus {
    current_version: string;
    current_commit: string | null;
    edition: string;
    packaged: boolean;
    releases_url: string;
    actions_url: string;
    checked_at: number | null;
    check_error: string | null;
    latest_version: string | null;
    release: { tag: string; html_url: string | null; notes: string } | null;
    asset: { name: string; size: number | null; sha256: string | null; checksum_asset_url: string | null } | null;
    update_available: boolean;
    explanation: string | null;
    download: { status: string; bytes?: number; total?: number | null; error?: string | null; warning?: string | null; verified?: boolean };
    staged: { version: string; verified: boolean; warning: string | null } | null;
    pending_apply: { to_version: string } | null;
    previous: { version: string } | null;
    last_result: { status: string; message?: string } | null;
    preserve_entries: string[];
  }

  let status = $state<UpdateStatus | null>(null);
  let busy = $state(false);
  let message = $state('');
  let confirmStep = $state<'download' | 'apply' | 'rollback' | 'discard' | null>(null);
  let acceptUnverified = $state(false);
  let pollTimer: ReturnType<typeof setInterval> | null = null;

  async function api(path: string, init?: RequestInit) {
    const res = await fetch(path, { headers: { 'content-type': 'application/json' }, ...init });
    const body = await res.json().catch(() => null);
    if (!res.ok) throw new Error(body?.message ?? String(res.status));
    return body;
  }

  function post(path: string, body: unknown) {
    return api(path, { method: 'POST', body: JSON.stringify(body) });
  }

  async function refresh() {
    try {
      status = await api('/api/domain/updates/status');
      syncPolling();
    } catch {
      message = 'Updater is not available (backend not wired yet?).';
    }
  }

  function syncPolling() {
    const active = status?.download.status === 'downloading' || status?.download.status === 'staging';
    if (active && !pollTimer) pollTimer = setInterval(refresh, 1000);
    if (!active && pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  }

  onMount(() => {
    refresh();
    return () => { if (pollTimer) clearInterval(pollTimer); };
  });

  async function run(action: () => Promise<void>) {
    busy = true;
    message = '';
    try {
      await action();
    } catch (error) {
      message = error instanceof Error ? error.message : 'Something went wrong.';
    } finally {
      busy = false;
      confirmStep = null;
      await refresh();
    }
  }

  const check = () => run(async () => { status = await post('/api/domain/updates/check', {}); });
  const download = () =>
    run(async () => {
      status = await post('/api/domain/updates/download', { confirm: true, accept_unverified: acceptUnverified });
      message = 'Downloading… progress below. Nothing installs until you confirm Apply.';
    });
  const apply = () =>
    run(async () => {
      const result = await post('/api/domain/updates/apply', { confirm: true });
      message = result.message ?? 'Applying on restart…';
    });
  const rollback = () =>
    run(async () => {
      const result = await post('/api/domain/updates/rollback', { confirm: true });
      message = result.message ?? 'Rolling back on restart…';
    });
  const discard = () =>
    run(async () => {
      await post('/api/domain/updates/discard-previous', { confirm: true });
      message = 'Previous version discarded.';
    });

  function mb(bytes: number | null | undefined) {
    return bytes == null ? '?' : `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  }
  const pct = $derived(
    status?.download.total ? Math.min(100, Math.round(((status.download.bytes ?? 0) / status.download.total) * 100)) : null,
  );
  const unverified = $derived(
    !!status?.asset && !status.asset.sha256 && !status.asset.checksum_asset_url,
  );
</script>

<div class="updates-panel">
  <h3>Updates</h3>
  {#if !status}
    <p class="muted">{message || 'Loading…'}</p>
  {:else}
    <p>
      Current: <strong>{status.current_version}</strong>
      {#if status.current_commit}<span class="muted">({status.current_commit.slice(0, 7)})</span>{/if}
      <span class="muted">· {status.edition} edition{status.packaged ? '' : ' · source/dev checkout'}</span>
    </p>
    {#if status.latest_version}
      <p>
        Latest release: <strong>{status.latest_version}</strong>
        {#if status.update_available}<span class="available">— update available</span>
        {:else}<span class="muted">— you are up to date</span>{/if}
        {#if status.release?.html_url}
          <a href={status.release.html_url} target="_blank" rel="noreferrer">Release notes <ExternalLink size={12} /></a>
        {/if}
      </p>
    {/if}
    {#if status.explanation}<p class="notice">{status.explanation}</p>{/if}
    {#if status.check_error && !status.explanation}<p class="notice error">{status.check_error}</p>{/if}
    <p class="muted small">
      No release yet? Builds from
      <a href={status.actions_url} target="_blank" rel="noreferrer">GitHub Actions</a>
      need a GitHub login, so they cannot be fetched in-app; a published
      <a href={status.releases_url} target="_blank" rel="noreferrer">release</a> enables in-app updates.
      Updates never download or install automatically.
    </p>

    <div class="row">
      <button class="button small" disabled={busy} onclick={check}><RefreshCw size={14} />Check for updates</button>
      {#if status.checked_at}<span class="muted small">last checked {new Date(status.checked_at * 1000).toLocaleString()}</span>{/if}
    </div>

    {#if status.update_available && status.asset && !status.staged}
      <div class="box">
        <p>
          Package: <strong>{status.asset.name}</strong> ({mb(status.asset.size)})
          {#if status.asset.sha256}<span class="ok">· SHA-256 verified against GitHub digest</span>
          {:else if status.asset.checksum_asset_url}<span class="ok">· SHA-256 from checksum file</span>
          {:else}<span class="warn">· no SHA-256 available in this release</span>{/if}
        </p>
        {#if confirmStep !== 'download'}
          <button class="button small primary action-primary" disabled={busy || status.download.status === 'downloading'} onclick={() => (confirmStep = 'download')}>
            <Download size={14} />Download update…
          </button>
        {:else}
          {#if unverified}
            <label class="warn">
              <input type="checkbox" bind:checked={acceptUnverified} />
              I understand this download cannot be SHA-256 verified.
            </label>
          {/if}
          <div class="row">
            <button class="button small primary action-primary" disabled={busy || (unverified && !acceptUnverified)} onclick={download}>
              Confirm download
            </button>
            <button class="button small" disabled={busy} onclick={() => (confirmStep = null)}>Cancel</button>
          </div>
        {/if}
      </div>
    {/if}

    {#if status.download.status === 'downloading' || status.download.status === 'staging'}
      <div class="box" role="status">
        <p>{status.download.status === 'staging' ? 'Extracting and validating…' : `Downloading… ${mb(status.download.bytes)} / ${mb(status.download.total)}${pct != null ? ` (${pct}%)` : ''}`}</p>
        {#if pct != null}<progress value={pct} max="100"></progress>{/if}
      </div>
    {/if}
    {#if status.download.status === 'failed' && status.download.error}
      <p class="notice error">Download failed: {status.download.error}</p>
    {/if}
    {#if status.download.warning}<p class="notice">{status.download.warning}</p>{/if}

    {#if status.pending_apply}
      <p class="notice">
        Update to {status.pending_apply.to_version} will apply when the app closes, then relaunch.
        If the window stays open, close it to finish.
      </p>
    {:else if status.staged}
      <div class="box">
        <p>
          <strong>{status.staged.version}</strong> is downloaded and staged
          {status.staged.verified ? '(SHA-256 verified)' : '(not SHA-256 verified)'}.
          Applying closes the app, swaps the program files, keeps
          {status.preserve_entries.join(', ')}, and relaunches. The current
          version is kept for rollback.
        </p>
        {#if status.staged.warning}<p class="warn">{status.staged.warning}</p>{/if}
        {#if confirmStep !== 'apply'}
          <button class="button small primary action-primary" disabled={busy || !status.packaged} onclick={() => (confirmStep = 'apply')}>
            Apply on restart…
          </button>
          {#if !status.packaged}<span class="muted small">Apply is disabled in a source/dev checkout.</span>{/if}
        {:else}
          <div class="row">
            <button class="button small primary action-primary" disabled={busy} onclick={apply}>Confirm apply &amp; restart</button>
            <button class="button small" disabled={busy} onclick={() => (confirmStep = null)}>Cancel</button>
          </div>
        {/if}
      </div>
    {/if}

    {#if status.previous}
      <div class="box">
        <p>Previous version kept for rollback: <strong>{status.previous.version}</strong></p>
        {#if confirmStep === 'rollback'}
          <div class="row">
            <button class="button small" disabled={busy} onclick={rollback}>Confirm rollback &amp; restart</button>
            <button class="button small" disabled={busy} onclick={() => (confirmStep = null)}>Cancel</button>
          </div>
        {:else if confirmStep === 'discard'}
          <div class="row">
            <button class="button small danger" disabled={busy} onclick={discard}>Confirm discard previous version</button>
            <button class="button small" disabled={busy} onclick={() => (confirmStep = null)}>Cancel</button>
          </div>
        {:else}
          <div class="row">
            <button class="button small" disabled={busy || !status.packaged} onclick={() => (confirmStep = 'rollback')}>
              <RotateCcw size={14} />Roll back…
            </button>
            <button class="button small" disabled={busy} onclick={() => (confirmStep = 'discard')}>
              <Trash2 size={14} />Discard previous…
            </button>
          </div>
        {/if}
      </div>
    {/if}

    {#if status.last_result?.message}<p class="muted small">Last update: {status.last_result.message}</p>{/if}
    {#if status.release?.notes && status.update_available}
      <details><summary>Release notes</summary><pre>{status.release.notes}</pre></details>
    {/if}
  {/if}
  {#if message}<p class="notice" role="status">{message}</p>{/if}
</div>

<style>
  .updates-panel h3 { margin-top: 0; }
  .row { display: flex; align-items: center; gap: 0.5rem; flex-wrap: wrap; margin: 0.5rem 0; }
  .box { border: 1px solid var(--border); border-radius: 8px; padding: 0.7rem 0.8rem; margin: 0.6rem 0; }
  .box p { margin: 0 0 0.5rem; }
  .muted { color: var(--muted); }
  .small { font-size: 0.82rem; }
  .available, .ok { color: #187548; font-weight: 600; }
  .warn { color: #b58900; }
  .notice { border: 1px solid var(--border); border-radius: 6px; padding: 0.55rem 0.7rem; }
  .notice.error { color: var(--danger, #b3261e); }
  progress { width: 100%; }
  pre { white-space: pre-wrap; overflow-wrap: anywhere; max-height: 220px; overflow: auto; }
  label.warn { display: block; margin-bottom: 0.5rem; }
</style>
