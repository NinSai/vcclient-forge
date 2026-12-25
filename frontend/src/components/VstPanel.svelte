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

  onMount(refresh);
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
      VST3 hosting is unavailable in this build: the optional pedalboard
      library is not installed. Discovered plugins are listed, but none can
      be loaded; audio passes through unchanged.
    </p>
  {/if}
  {#if status?.notice}<p role="alert">{status.notice}</p>{/if}
  <label class="row">Plugin
    <select bind:value={selected} disabled={busy || plugins.length === 0}>
      {#each plugins as plugin (plugin.path)}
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
      {#each status.params as param (param.name)}
        <label class="row">
          <span class="param-name">{param.name}{param.label ? ` (${param.label})` : ''}</span>
          {#if typeof param.value === 'boolean'}
            <input type="checkbox" checked={param.value}
              onchange={(e) => setParam(param, (e.currentTarget as HTMLInputElement).checked)} />
          {:else if param.valid_values.length}
            <select value={String(param.value)}
              onchange={(e) => setParam(param, (e.currentTarget as HTMLSelectElement).value)}>
              {#each param.valid_values as option (option)}<option value={option}>{option}</option>{/each}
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
</style>
