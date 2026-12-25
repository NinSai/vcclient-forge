<script lang="ts">
  import { onMount } from 'svelte';
  import { useUi } from '../lib/ui.svelte';

  const ui = useUi();

  interface Plugin { name: string; format: string; path: string; vendor: string | null }
  interface Param {
    name: string; value: number | boolean | string | null;
    min_value: number | null; max_value: number | null;
    valid_values: string[]; label: string | null;
  }
  interface Status {
    state: 'off' | 'unavailable' | 'ready' | 'failed';
    plugin_path: string | null; params: Param[]; notice: string | null;
    declared_latency_ms: number; plugin_latency_known: boolean;
  }

  let plugins = $state<Plugin[]>([]);
  let selected = $state('');
  let status = $state<Status | null>(null);
  let pedalboard = $state<boolean | null>(null);
  let live = $state(false);
  let enabled = $state(false);
  let message = $state('');
  let busy = $state(false);
  let paramTimer: ReturnType<typeof setTimeout> | undefined;

  async function api(path: string, init?: RequestInit) {
    const res = await fetch(path, { headers: { 'content-type': 'application/json' }, ...init });
    if (!res.ok) throw new Error(String(res.status));
    return res.json();
  }

  function apply(data: Record<string, unknown>) {
    const s = data?.status as Status | undefined;
    status = s && typeof s.state === 'string' ? s : null;
    pedalboard = data?.pedalboard_available === true;
    live = data?.live_in_pipeline === true;
    const settings = data?.settings as { enabled?: boolean; plugin_path?: string } | undefined;
    enabled = settings?.enabled === true;
    if (settings?.plugin_path) selected = settings.plugin_path;
  }

  async function refresh() {
    try {
      apply(await api('/api/domain/vst'));
      const found = await api('/api/domain/vst/plugins');
      plugins = Array.isArray(found?.plugins) ? found.plugins : [];
      if (!selected && plugins.length) selected = plugins[0].path;
    } catch { message = ui.t('forge.domain_error'); }
  }

  async function load() {
    if (!selected || busy) return;
    busy = true;
    try {
      apply(await api('/api/domain/vst/load', {
        method: 'POST', body: JSON.stringify({ plugin_path: selected, sample_rate: 48000 }),
      }));
      message = status?.state === 'ready'
        ? (live ? 'Plugin loaded.' : 'Plugin loaded — takes effect once wired into the session pipeline.')
        : (status?.notice ?? 'Plugin could not be loaded; audio passes through unchanged.');
    } catch { message = ui.t('forge.domain_error'); }
    busy = false;
  }

  async function unload() {
    busy = true;
    try {
      apply(await api('/api/domain/vst/unload', { method: 'POST' }));
      message = 'Plugin off — audio passes through unchanged.';
    } catch { message = ui.t('forge.domain_error'); }
    busy = false;
  }

  function setParam(param: Param, value: number | boolean | string) {
    param.value = value;
    clearTimeout(paramTimer);
    paramTimer = setTimeout(async () => {
      try {
        apply(await api('/api/domain/vst/param', {
          method: 'POST', body: JSON.stringify({ name: param.name, value }),
        }));
        if (status?.notice) message = status.notice;
      } catch { message = ui.t('forge.domain_error'); }
    }, 150);
  }

  interface PackPlugin {
    id: string; name: string; description: string; license: string;
    version: string; kind: 'zip' | 'installer'; size: number; homepage: string;
    installed: boolean; managed: boolean;
  }
  let pack = $state<PackPlugin[]>([]);
  let installDir = $state('');
  let licenseOk = $state(false);
  let packBusy = $state<Record<string, string>>({});
  let packProgress = $state<Record<string, number>>({});
  let updates = $state<Record<string, string>>({});

  async function refreshPack() {
    try {
      const data = await api('/api/domain/vst/pack');
      pack = Array.isArray(data?.plugins) ? data.plugins : [];
      installDir = String(data?.install_dir ?? '');
    } catch { /* pack section is optional */ }
  }

  async function installPack(plugin: PackPlugin) {
    if (!licenseOk || packBusy[plugin.id]) return;
    packBusy = { ...packBusy, [plugin.id]: 'Downloading…' };
    try {
      const job = await api('/api/domain/vst/pack/install', {
        method: 'POST',
        body: JSON.stringify({ plugin_id: plugin.id, license_accepted: true }),
      });
      for (let i = 0; i < 600; i++) {
        await new Promise((r) => setTimeout(r, 1000));
        const state = await api(`/api/domain/vst/pack/install/${job.job_id}`);
        if (state.total) packProgress = { ...packProgress, [plugin.id]: Math.round((100 * state.downloaded) / state.total) };
        packBusy = { ...packBusy, [plugin.id]: state.status === 'installing' ? 'Installing…' : 'Downloading…' };
        if (state.status === 'installed') { message = `${plugin.name} installed — pick it in the plugin list above.`; break; }
        if (state.status === 'installer_launched') { message = state.message; break; }
        if (state.status === 'failed') { message = state.error ?? 'Install failed.'; break; }
      }
    } catch { message = ui.t('forge.domain_error'); }
    packBusy = { ...packBusy, [plugin.id]: '' };
    await refreshPack();
    await refresh();
  }

  async function installAllPack() {
    for (const plugin of pack.filter((p) => !p.installed)) await installPack(plugin);
  }

  async function uninstallPack(plugin: PackPlugin) {
    try {
      await api('/api/domain/vst/pack/uninstall', {
        method: 'POST', body: JSON.stringify({ plugin_id: plugin.id }),
      });
      message = `${plugin.name} removed.`;
    } catch { message = 'Could not remove it automatically — delete it from its plugin folder.'; }
    await refreshPack();
    await refresh();
  }

  async function checkPackUpdates() {
    try {
      const data = await api('/api/domain/vst/pack/updates');
      const found: Record<string, string> = {};
      for (const row of data?.plugins ?? []) {
        if (row.update_available) found[row.id] = row.latest_version;
      }
      updates = found;
      message = Object.keys(found).length
        ? 'Newer upstream versions exist; the pack pins tested versions and updates with app releases.'
        : 'Pack plugins are at the latest upstream versions.';
    } catch { message = ui.t('forge.domain_error'); }
  }

  onMount(() => { refresh(); refreshPack(); });
</script>

<div class="vst-panel">
  <h4>VST3 plugin</h4>
  <p class="muted">
    Host one VST3 effect on the converted voice. It runs in an isolated
    worker process — if it crashes or hangs it is bypassed automatically
    and conversion continues.
    {#if status?.state === 'ready'}
      Round-trip latency {status.declared_latency_ms.toFixed(1)} ms
      {#if !status.plugin_latency_known}(plugin-internal latency is not reported by the host library){/if}.
    {/if}
    {#if enabled && !live}Not yet live in the pipeline — settings are saved.{/if}
  </p>
  {#if pedalboard === false}
    <p role="note">
      VST3 hosting is unavailable: the bundled pedalboard library failed to
      load in this build. Discovered plugins are listed, but none can be
      loaded; audio passes through unchanged.
    </p>
  {/if}
  {#if status?.notice}<p role="alert">{status.notice}</p>{/if}
  <label class="row">Plugin
    <select bind:value={selected} disabled={busy || plugins.length === 0}>
      {#each plugins as plugin, i (`${plugin.path}-${i}`)}
        <option value={plugin.path}>{plugin.name}{plugin.vendor ? ` (${plugin.vendor})` : ''}</option>
      {/each}
    </select>
  </label>
  {#if plugins.length === 0}
    <p class="muted">No .vst3 plugins found in the standard plugin folders.</p>
  {/if}
  <div class="row">
    <button type="button" onclick={load} disabled={busy || !selected || pedalboard === false}>
      {busy ? 'Loading…' : enabled && status?.state === 'ready' ? 'Reload plugin' : 'Load plugin'}
    </button>
    {#if enabled}
      <button type="button" onclick={unload} disabled={busy}>Turn off (bypass)</button>
    {/if}
  </div>
  {#if status?.state === 'ready' && status.params.length}
    <div class="params">
      {#each status.params as param, i (`${param.name}-${i}`)}
        <label class="row">
          <span class="param-name">{param.name}{param.label ? ` (${param.label})` : ''}</span>
          {#if typeof param.value === 'boolean'}
            <input type="checkbox" checked={param.value}
              onchange={(e) => setParam(param, (e.currentTarget as HTMLInputElement).checked)} />
          {:else if param.valid_values.length}
            <select value={String(param.value)}
              onchange={(e) => setParam(param, (e.currentTarget as HTMLSelectElement).value)}>
              {#each param.valid_values as option, i (`${option}-${i}`)}<option value={option}>{option}</option>{/each}
            </select>
          {:else if typeof param.value === 'number' && param.min_value !== null && param.max_value !== null}
            <input type="range" min={param.min_value} max={param.max_value}
              step={(param.max_value - param.min_value) / 200 || 0.01} value={param.value}
              oninput={(e) => setParam(param, Number((e.currentTarget as HTMLInputElement).value))} />
            <span>{param.value.toFixed(2)}</span>
          {:else}
            <span class="muted">{String(param.value ?? '—')}</span>
          {/if}
        </label>
      {/each}
    </div>
  {/if}
  <h4>Plugin pack</h4>
  <p class="muted">
    Curated free plugins, downloaded from their official releases, hash-verified,
    and installed to your per-user VST3 folder{#if installDir} ({installDir}){/if} — no admin needed.
    Installer-based plugins are launched for you to complete, never run silently.
  </p>
  <label class="row">
    <input type="checkbox" bind:checked={licenseOk} />
    I accept each plugin's license shown on its card
  </label>
  <div class="row">
    <button type="button" onclick={installAllPack} disabled={!licenseOk || pack.every((p) => p.installed)}>
      Install whole pack
    </button>
    <button type="button" onclick={checkPackUpdates}>Check for updates</button>
  </div>
  <div class="pack-grid">
    {#each pack as plugin, i (`${plugin.id}-${i}`)}
      <article class="pack-card">
        <header>
          <strong>{plugin.name}</strong>
          {#if plugin.installed}<span class="badge">Installed</span>{/if}
          {#if updates[plugin.id]}<span class="badge">v{updates[plugin.id]} available</span>{/if}
        </header>
        <p class="muted">{plugin.description}</p>
        <p class="muted">
          {plugin.license} · v{plugin.version} · {(plugin.size / 1048576).toFixed(1)} MB
          {#if plugin.kind === 'installer'}· installer{/if}
          · <a href={plugin.homepage} target="_blank" rel="noreferrer">source</a>
        </p>
        {#if packBusy[plugin.id]}
          <progress value={packProgress[plugin.id] ?? 0} max="100"></progress>
          <span class="muted">{packBusy[plugin.id]} {packProgress[plugin.id] ?? 0}%</span>
        {:else}
          <div class="row">
            <button type="button" onclick={() => installPack(plugin)} disabled={!licenseOk}>
              {plugin.installed ? 'Reinstall' : plugin.kind === 'installer' ? 'Download & run installer' : 'Install'}
            </button>
            {#if plugin.installed && plugin.managed}
              <button type="button" onclick={() => uninstallPack(plugin)}>Uninstall</button>
            {/if}
          </div>
        {/if}
      </article>
    {/each}
  </div>
  {#if message}<p class="muted" role="status">{message}</p>{/if}
</div>

<style>
  .vst-panel { display: flex; flex-direction: column; gap: 0.5rem; }
  .vst-panel h4 { margin: 0.25rem 0 0; font-size: 0.95rem; }
  .row { display: flex; gap: 0.5rem; align-items: center; }
  .row select { flex: 1; min-width: 0; }
  .row input[type='range'] { flex: 1; }
  .params { display: flex; flex-direction: column; gap: 0.35rem; }
  .param-name { min-width: 8rem; }
  .pack-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(15rem, 1fr)); gap: 0.5rem; }
  .pack-card { border: 1px solid var(--border, #8884); border-radius: 0.5rem; padding: 0.6rem; display: flex; flex-direction: column; gap: 0.35rem; }
  .pack-card header { display: flex; gap: 0.4rem; align-items: center; flex-wrap: wrap; }
  .pack-card p { margin: 0; font-size: 0.85rem; }
  .badge { font-size: 0.7rem; padding: 0.1rem 0.4rem; border-radius: 999px; background: var(--accent, #2563eb); color: #fff; }
  progress { width: 100%; }
</style>
