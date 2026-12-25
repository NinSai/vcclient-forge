<script lang="ts">
  import { onMount } from 'svelte';
  import { Download, X } from '@lucide/svelte';

  // Update banner (QOL 18). Mount near the top of Controls/App, outside
  // any LazyPanel, like RecoveryBanner. The backend caches the GitHub
  // check (6 h), respects the opt-out, and remembers per-version
  // dismissals, so this never nags. Any failure = no banner.
  // Labels are literal English for now; parent may i18n them.
  interface UpdateStatus {
    current_version: string;
    latest_version: string | null;
    release_name: string | null;
    release_url: string | null;
    download_url: string | null;
    should_show: boolean;
    enabled: boolean;
  }

  let status = $state<UpdateStatus | null>(null);
  let busy = $state(false);

  async function api(path: string, init?: RequestInit) {
    const res = await fetch(path, { headers: { 'content-type': 'application/json' }, ...init });
    if (!res.ok) throw new Error(String(res.status));
    return res.json();
  }

  onMount(async () => {
    try {
      const data = await api('/api/domain/qol/update');
      status = data.should_show ? data : null;
    } catch {
      status = null; // offline / not wired yet: stay silent
    }
  });

  async function dismiss() {
    if (!status?.latest_version) return;
    busy = true;
    try {
      await api('/api/domain/qol/update/dismiss', {
        method: 'POST',
        body: JSON.stringify({ version: status.latest_version }),
      });
    } catch { /* still hide locally; backend retries next launch */ }
    status = null;
    busy = false;
  }

  async function turnOff() {
    busy = true;
    try {
      await api('/api/domain/qol/update/settings', {
        method: 'PUT',
        body: JSON.stringify({ update_check_enabled: false }),
      });
    } catch { /* hide locally regardless */ }
    status = null;
    busy = false;
  }
</script>

{#if status}
  <div class="update-banner" role="status">
    <p>
      <strong>Update available: {status.latest_version}</strong>
      <span class="muted">(you have {status.current_version})</span>
    </p>
    <div class="row">
      {#if status.download_url}
        <a class="button small primary action-primary" href={status.download_url} target="_blank" rel="noreferrer">
          <Download size={14} />Download
        </a>
      {/if}
      {#if status.release_url && status.release_url !== status.download_url}
        <a class="button small" href={status.release_url} target="_blank" rel="noreferrer">Release notes</a>
      {/if}
      <button class="button small" disabled={busy} onclick={dismiss}>Dismiss this version</button>
      <button class="button small" disabled={busy} onclick={turnOff}>Turn off update checks</button>
      <button class="icon-button" aria-label="Dismiss" disabled={busy} onclick={dismiss}><X size={15} /></button>
    </div>
  </div>
{/if}

<style>
  .update-banner {
    display: flex; flex-direction: column; gap: 0.4rem;
    padding: 0.6rem 0.8rem; margin-bottom: 0.6rem;
    border: 1px solid var(--accent, var(--border, #8884)); border-radius: 8px;
    background: var(--accent-soft, transparent);
  }
  .update-banner p { margin: 0; }
  .row { display: flex; gap: 0.5rem; align-items: center; flex-wrap: wrap; }
  .row a { display: inline-flex; align-items: center; gap: 6px; text-decoration: none; }
  .icon-button {
    margin-left: auto; border: 0; background: transparent;
    color: var(--muted, inherit); cursor: pointer; padding: 4px;
  }
</style>
