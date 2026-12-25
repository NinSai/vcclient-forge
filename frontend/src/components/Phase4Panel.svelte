<script lang="ts">
  import { onMount } from 'svelte';
  import { useUi } from '../lib/ui.svelte';

  const ui = useUi();
  interface Engine { id: string; name: string; status: string; detail: string; backends: string[] }
  interface Plugin { name: string; format: string; path: string; vendor: string | null }

  let engines = $state<Engine[]>([]);
  let plugins = $state<Plugin[]>([]);
  let recovery = $state<{ enabled: boolean; last_event: { detail: string } | null } | null>(null);
  let message = $state('');
  let importText = $state('');

  async function api(path: string, init?: RequestInit) {
    const res = await fetch(path, { headers: { 'content-type': 'application/json' }, ...init });
    if (!res.ok) throw new Error(String(res.status));
    return res.json();
  }

  async function refresh() {
    try {
      engines = (await api('/api/domain/engines')).engines ?? [];
      plugins = (await api('/api/domain/plugins')).plugins ?? [];
      recovery = await api('/api/domain/recovery');
    } catch { message = ui.t('forge.domain_error'); }
  }
  onMount(refresh);

  async function exportSettings() {
    const data = await api('/api/domain/settings/export');
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob); a.download = 'vcclient-forge-settings.json'; a.click();
    URL.revokeObjectURL(a.href);
  }

  async function importSettings(dryRun: boolean) {
    try {
      const payload = JSON.parse(importText);
      const result = await api('/api/domain/settings/import', {
        method: 'POST', body: JSON.stringify({ payload, dry_run: dryRun }),
      });
      message = `${dryRun ? 'Dry-run' : 'Applied'}: changes=${result.changes.join(', ') || 'none'} scenes=${result.scene_count}`;
    } catch { message = ui.t('forge.domain_error'); }
  }
</script>

<div class="phase4">
  <h4>{ui.t('forge.engines')}</h4>
  {#each engines as engine, i (`${engine.id}-${i}`)}
    <p><strong>{engine.name}</strong> — {engine.status} [{engine.backends?.join(', ') ?? ''}]<br /><small>{engine.detail}</small></p>
  {/each}

  <h4>{ui.t('forge.device_recovery')}</h4>
  <p>{recovery?.enabled ? ui.t('forge.recovery_on') : ui.t('forge.recovery_off')}
    {#if recovery?.last_event}<br /><small>{recovery.last_event.detail}</small>{/if}</p>

  <h4>{ui.t('forge.settings_transfer')}</h4>
  <button onclick={exportSettings}>{ui.t('forge.settings_export')}</button>
  <textarea bind:value={importText} rows="4" placeholder={ui.t('forge.settings_import_hint')}></textarea>
  <button onclick={() => importSettings(true)}>{ui.t('forge.settings_import_dry')}</button>
  <button onclick={() => importSettings(false)}>{ui.t('forge.settings_import_apply')}</button>

  <h4>{ui.t('forge.plugins')}</h4>
  <p><small>{ui.t('forge.plugins_note')}</small></p>
  {#each plugins.slice(0, 50) as plugin, i (`${plugin.path}-${i}`)}
    <p>{plugin.name} <small>({plugin.format}{plugin.vendor ? `, ${plugin.vendor}` : ''})</small></p>
  {:else}
    <p><small>{ui.t('forge.plugins_none')}</small></p>
  {/each}
  {#if message}<p role="status">{message}</p>{/if}
</div>

<style>
  .phase4 textarea { width: 100%; box-sizing: border-box; }
  .phase4 button { margin: 2px 4px 2px 0; }
</style>
