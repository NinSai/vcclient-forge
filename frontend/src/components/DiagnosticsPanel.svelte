<script lang="ts">
  import { onMount } from 'svelte';
  import { Check, Copy, Download, RefreshCw } from '@lucide/svelte';

  // One-click diagnostics (QOL 13) + update-check opt-out (QOL 18).
  // Mount in a LazyPanel (Controls). The report is built and sanitized
  // server-side: version, devices, settings summary, model inventory and
  // a log tail — passwords/API keys/secrets are never included.
  // Labels are literal English for now; parent may i18n them.
  let text = $state('');
  let version = $state('');
  let busy = $state(false);
  let message = $state('');
  let copied = $state(false);
  let updateEnabled = $state<boolean | null>(null);
  let updateInfo = $state('');

  async function api(path: string, init?: RequestInit) {
    const res = await fetch(path, { headers: { 'content-type': 'application/json' }, ...init });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.message ?? data.detail ?? String(res.status));
    return data;
  }

  async function load() {
    busy = true;
    try {
      const data = await api('/api/domain/qol/diagnostics');
      text = data.text ?? '';
      version = data.version ?? '';
      message = '';
    } catch (error) {
      message = error instanceof Error ? error.message : 'Diagnostics unavailable.';
    } finally {
      busy = false;
    }
    try {
      const update = await api('/api/domain/qol/update');
      updateEnabled = Boolean(update.enabled);
      updateInfo = update.update_available
        ? `Update available: ${update.latest_version} (you have ${update.current_version}).`
        : `Version ${update.current_version}${update.latest_version ? ` · latest release ${update.latest_version}` : ''}.`;
    } catch {
      updateEnabled = null;
    }
  }

  async function copy() {
    if (!text) await load();
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      // Clipboard API can be unavailable in some webviews; fall back.
      const area = document.createElement('textarea');
      area.value = text;
      area.style.position = 'fixed';
      area.style.opacity = '0';
      document.body.appendChild(area);
      area.select();
      document.execCommand('copy');
      area.remove();
    }
    copied = true;
    message = 'Diagnostics copied — safe to paste into a bug report (no passwords or keys).';
    setTimeout(() => { copied = false; }, 2500);
  }

  function download() {
    const a = document.createElement('a');
    a.href = '/api/domain/qol/diagnostics.txt';
    a.download = '';
    a.click();
    message = 'Diagnostics download started.';
  }

  async function toggleUpdate(event: Event) {
    const enabled = (event.currentTarget as HTMLInputElement).checked;
    try {
      const update = await api('/api/domain/qol/update/settings', {
        method: 'PUT',
        body: JSON.stringify({ update_check_enabled: enabled }),
      });
      updateEnabled = Boolean(update.enabled);
      message = enabled
        ? 'Update checks on (checked at most every 6 hours).'
        : 'Update checks off. Nothing will contact GitHub.';
    } catch (error) {
      message = error instanceof Error ? error.message : 'Could not save that setting.';
    }
  }

  onMount(load);

  async function checkNow() {
    busy = true;
    try {
      const update = await api('/api/domain/qol/update/check', { method: 'POST' });
      updateEnabled = Boolean(update.enabled);
      updateInfo = update.error
        ? `Check failed: ${update.error}`
        : update.update_available
          ? `Update available: ${update.latest_version} (you have ${update.current_version}).`
          : `You are up to date (${update.current_version}).`;
    } catch (error) {
      updateInfo = error instanceof Error ? error.message : 'Check failed.';
    } finally {
      busy = false;
    }
  }
</script>

<div class="diagnostics-panel">
  <p class="muted">
    Copy a support report with your version{version ? ` (${version})` : ''}, devices,
    settings summary, models and recent log. Passwords, API keys and other
    secrets are stripped before it reaches your clipboard.
  </p>
  <div class="row">
    <button class="button small primary action-primary" disabled={busy} onclick={copy}>
      {#if copied}<Check size={14} />Copied{:else}<Copy size={14} />Copy diagnostics{/if}
    </button>
    <button class="button small" disabled={busy} onclick={download}>
      <Download size={14} />Download .txt
    </button>
    <button class="button small" disabled={busy} onclick={load}>
      <RefreshCw size={14} />Preview
    </button>
  </div>
  {#if text}
    <details>
      <summary>Preview exactly what will be copied</summary>
      <pre>{text}</pre>
    </details>
  {/if}

  <hr />
  <label class="row">
    <input
      type="checkbox"
      checked={updateEnabled ?? true}
      disabled={updateEnabled === null}
      onchange={toggleUpdate}
    />
    <span>Check GitHub for updates (at most every 6 hours; dismissible per version)</span>
  </label>
  <div class="row">
    <button class="button small" disabled={busy} onclick={checkNow}>Check for updates now</button>
    {#if updateInfo}<span class="muted">{updateInfo}</span>{/if}
  </div>
  {#if message}<p class="muted" role="status">{message}</p>{/if}
</div>

<style>
  .diagnostics-panel { display: flex; flex-direction: column; gap: 0.5rem; }
  .diagnostics-panel p { margin: 0; }
  .row { display: flex; gap: 0.5rem; align-items: center; flex-wrap: wrap; }
  .row button { display: inline-flex; align-items: center; gap: 6px; }
  pre {
    max-height: 320px; overflow: auto; padding: 0.6rem; margin: 0.4rem 0 0;
    border: 1px solid var(--border, #8884); border-radius: 0.5rem;
    font-size: 0.72rem; white-space: pre-wrap; overflow-wrap: anywhere;
  }
  hr { border: none; border-top: 1px solid var(--border, #8884); margin: 0.25rem 0; }
</style>
