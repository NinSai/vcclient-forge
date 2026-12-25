<script lang="ts">
  import { onMount } from 'svelte';
  import { useUi } from '../lib/ui.svelte';

  // One-file backup/restore + scheduled auto-backup. Labels are literal
  // English for now; parent may move them into ui.svelte.ts i18n on integrate.
  const ui = useUi();

  interface Manifest {
    scene_count: number;
    hotkey_count: number;
    model_meta_count: number;
    model_count: number;
    sidecars_included: string[];
    sidecars_absent: string[];
    warnings?: string[];
  }
  interface AutoConfig {
    enabled: boolean;
    interval_hours: number;
    keep_n: number;
    folder: string | null;
    last_run_at: number | null;
    last_file: string | null;
    last_error: string | null;
  }
  interface AutoStatus { config: AutoConfig; folder: string; files: string[]; next_run_at: number | null }
  interface Preview {
    created_at: string | null;
    app_version: string;
    settings_changed_keys: string[];
    scenes: { current: number; incoming: number };
    hotkeys: { current: number; incoming: number };
    model_meta: { current: number; incoming: number };
    sidecars: Record<string, string>;
    models_missing_here: { id: string; name: string }[];
    warnings: string[];
  }

  let manifest = $state<Manifest | null>(null);
  let auto = $state<AutoStatus | null>(null);
  let config = $state<AutoConfig>({
    enabled: false, interval_hours: 24, keep_n: 7, folder: null,
    last_run_at: null, last_file: null, last_error: null,
  });
  let folderText = $state('');
  let preview = $state<Preview | null>(null);
  let pendingFile = $state<File | null>(null);
  let busy = $state(false);
  let message = $state('');

  async function api(path: string, init?: RequestInit) {
    const res = await fetch(path, init);
    if (!res.ok) {
      const body = await res.json().catch(() => null);
      throw new Error(body?.message ?? String(res.status));
    }
    return res.json();
  }

  async function refresh() {
    try {
      const status = await api('/api/domain/backup/status');
      manifest = status.manifest;
      auto = status.auto;
      config = { ...status.auto.config };
      folderText = config.folder ?? '';
    } catch { message = ui.t('forge.domain_error'); }
  }

  async function run(action: () => Promise<void>) {
    busy = true;
    try { await action(); } catch (error) {
      message = error instanceof Error ? error.message : ui.t('forge.domain_error');
    } finally { busy = false; }
  }

  function download() {
    // Plain navigation lets the browser save the attachment response.
    const a = document.createElement('a');
    a.href = '/api/domain/backup/export';
    a.download = '';
    a.click();
    message = 'Backup download started.';
  }

  async function onFile(event: Event) {
    const input = event.currentTarget as HTMLInputElement;
    const file = input.files?.[0];
    input.value = '';
    if (!file) return;
    await run(async () => {
      const body = new FormData();
      body.append('file', file);
      const result = await api('/api/domain/backup/preview', { method: 'POST', body });
      preview = result.preview;
      pendingFile = file;
      message = 'Preview ready — nothing has been changed yet.';
    });
  }

  async function applyRestore() {
    if (!pendingFile) return;
    await run(async () => {
      const body = new FormData();
      body.append('file', pendingFile as File);
      const result = await api('/api/domain/backup/apply', { method: 'POST', body });
      preview = null;
      pendingFile = null;
      message = `Restored. Pre-restore snapshot: ${result.pre_restore_snapshot}. ${result.note}`;
      await refresh();
    });
  }

  async function saveAuto() {
    await run(async () => {
      auto = await api('/api/domain/backup/auto', {
        method: 'PUT',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({
          enabled: config.enabled,
          interval_hours: config.interval_hours,
          keep_n: config.keep_n,
          folder: folderText.trim() || null,
        }),
      });
      config = { ...(auto as AutoStatus).config };
      folderText = config.folder ?? '';
      message = ui.t('forge.domain_saved');
    });
  }

  async function runAutoNow() {
    await run(async () => {
      const result = await api('/api/domain/backup/auto/run', { method: 'POST' });
      auto = result;
      config = { ...result.config };
      message = result.result.ran ? `Backup written: ${result.result.file}` : `Backup failed: ${result.result.error ?? result.result.reason}`;
    });
  }

  const fmtTime = (epoch: number | null) =>
    epoch ? new Date(epoch * 1000).toLocaleString() : 'never';

  onMount(refresh);
</script>

<div class="backup-panel">
  <p class="muted">
    One JSON file with settings, scenes, hotkeys, model metadata, per-voice
    settings and sidecars. The OBS password and model weights are never
    included — models are listed by id/name so you know what to copy or
    re-download.
  </p>
  {#if manifest}
    <p class="muted">
      Current state: {manifest.scene_count} scenes · {manifest.hotkey_count} hotkeys ·
      {manifest.model_count} models ({manifest.model_meta_count} with metadata) ·
      sidecars: {manifest.sidecars_included.join(', ') || 'none'}
      {#if manifest.sidecars_absent.length}(absent: {manifest.sidecars_absent.join(', ')}){/if}
    </p>
    {#each manifest.warnings ?? [] as warning}<p class="muted" role="alert">⚠ {warning}</p>{/each}
  {/if}

  <div class="row">
    <button class="button small" disabled={busy} onclick={download}>Download backup</button>
    <label class="button small">
      Restore from file…
      <input type="file" accept="application/json,.json" hidden onchange={onFile} />
    </label>
  </div>

  {#if preview}
    <div class="preview">
      <strong>Restore preview</strong>
      <span class="muted">
        backup from {preview.created_at ?? 'unknown date'}{preview.app_version ? ` (app ${preview.app_version})` : ''}
      </span>
      <ul>
        <li>Settings changed: {preview.settings_changed_keys.join(', ') || 'none'}</li>
        <li>Scenes {preview.scenes.current} → {preview.scenes.incoming} · hotkeys {preview.hotkeys.current} → {preview.hotkeys.incoming} · model metadata {preview.model_meta.current} → {preview.model_meta.incoming}</li>
        {#each Object.entries(preview.sidecars) as [name, action]}
          <li>{name}: {action}</li>
        {/each}
        {#if preview.models_missing_here.length}
          <li>Models not installed here: {preview.models_missing_here.map(m => m.name || m.id).join(', ')}</li>
        {/if}
      </ul>
      {#each preview.warnings as warning}<p class="muted">⚠ {warning}</p>{/each}
      <p class="muted">Applying first saves a pre-restore snapshot, so this can be undone.</p>
      <div class="row">
        <button class="button small" disabled={busy} onclick={applyRestore}>Apply restore</button>
        <button class="button small" disabled={busy} onclick={() => { preview = null; pendingFile = null; }}>Cancel</button>
      </div>
    </div>
  {/if}

  <hr />
  <label class="row">
    <input type="checkbox" bind:checked={config.enabled} onchange={saveAuto} />
    <span>Automatic backups</span>
  </label>
  {#if config.enabled}
    <label>
      Every (hours)
      <input type="number" min="0.25" max="720" step="0.25" bind:value={config.interval_hours} onchange={saveAuto} />
    </label>
    <label>
      Keep newest
      <input type="number" min="1" max="100" step="1" bind:value={config.keep_n} onchange={saveAuto} />
    </label>
    <label>
      Folder (blank = default)
      <input class="grow" type="text" placeholder={auto?.folder ?? ''} bind:value={folderText} onchange={saveAuto} />
    </label>
  {/if}
  {#if auto}
    <p class="muted">
      Folder: {auto.folder} · last run: {fmtTime(auto.config.last_run_at)}
      {#if config.enabled}· next: {fmtTime(auto.next_run_at)}{/if}
      · {auto.files.length} auto-backup{auto.files.length === 1 ? '' : 's'} kept
    </p>
    {#if auto.config.last_error}<p class="muted" role="alert">⚠ Last auto-backup failed: {auto.config.last_error}</p>{/if}
  {/if}
  <div class="row">
    <button class="button small" disabled={busy} onclick={runAutoNow}>Back up now</button>
  </div>
  {#if message}<p class="muted" role="status">{message}</p>{/if}
</div>

<style>
  .backup-panel { display: flex; flex-direction: column; gap: 0.5rem; }
  .row { display: flex; gap: 0.5rem; align-items: center; flex-wrap: wrap; }
  .grow { flex: 1; }
  .preview { border: 1px solid var(--border, #8884); border-radius: 0.5rem; padding: 0.5rem; }
  .preview ul { margin: 0.25rem 0; padding-left: 1.2rem; }
  hr { border: none; border-top: 1px solid var(--border, #8884); margin: 0.25rem 0; }
</style>
