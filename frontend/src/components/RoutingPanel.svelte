<script lang="ts">
  import { onMount } from 'svelte';
  import VbCablePanel from './VbCablePanel.svelte';

  // Per-app routing presets (Discord / OBS / VRChat / Generic). Lazy-loadable
  // via LazyPanel; all API data is shape-guarded so an empty/missing backend
  // response renders a note instead of crashing. Plain English strings for
  // now (parent may i18n them).
  type Preset = {
    id: string; label: string; description: string;
    chunk_sec: number; output_sample_rate: number; monitor: string; instructions: string[];
  };
  type Plan = {
    can_apply: boolean; cable_mic_name: string; warnings: string[]; instructions: string[];
    updates: Record<string, number>; virtual_cable: { index: number; name: string } | null;
    monitor_device: { index: number; name: string } | null;
  };

  let presets = $state<Preset[]>([]);
  let cable = $state<{ index: number; name: string } | null>(null);
  let activePreset = $state<string | null>(null);
  let canUndo = $state(false);
  let selected = $state<string | null>(null);
  let plan = $state<Plan | null>(null);
  let applyChunk = $state(true);
  let message = $state('');
  let loadError = $state('');
  let busy = $state(false);

  const rec = (v: unknown): Record<string, unknown> =>
    v && typeof v === 'object' && !Array.isArray(v) ? (v as Record<string, unknown>) : {};
  const arr = (v: unknown): unknown[] => (Array.isArray(v) ? v : []);
  const str = (v: unknown): string => (typeof v === 'string' ? v : '');
  const strArr = (v: unknown): string[] => arr(v).filter((i): i is string => typeof i === 'string');

  function toDevice(v: unknown): { index: number; name: string } | null {
    const d = rec(v);
    return typeof d.index === 'number' ? { index: d.index, name: str(d.name) || `Device ${d.index}` } : null;
  }

  async function api(path: string, init?: RequestInit): Promise<Record<string, unknown>> {
    const res = await fetch(path, { headers: { 'content-type': 'application/json' }, ...init });
    const body: unknown = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(str(rec(body).message) || `Request failed (${res.status})`);
    return rec(body);
  }

  async function refresh() {
    try {
      const data = await api('/api/domain/routing/presets');
      presets = arr(data.presets).map((p) => {
        const r = rec(p);
        return {
          id: str(r.id), label: str(r.label) || str(r.id), description: str(r.description),
          chunk_sec: typeof r.chunk_sec === 'number' ? r.chunk_sec : 0,
          output_sample_rate: typeof r.output_sample_rate === 'number' ? r.output_sample_rate : 0,
          monitor: str(r.monitor), instructions: strArr(r.instructions),
        };
      }).filter((p) => p.id);
      cable = toDevice(data.virtual_cable);
      activePreset = typeof data.active_preset === 'string' ? data.active_preset : null;
      canUndo = data.can_undo === true;
      loadError = str(data.device_warning);
      if (selected) await loadPlan(selected);
    } catch (error) {
      loadError = error instanceof Error ? error.message : String(error);
      presets = [];
    }
  }

  async function loadPlan(id: string) {
    selected = id;
    plan = null;
    try {
      const data = await api(`/api/domain/routing/presets/${encodeURIComponent(id)}/plan`);
      const updates: Record<string, number> = {};
      for (const [k, v] of Object.entries(rec(data.updates))) {
        if (typeof v === 'number') updates[k] = v;
      }
      plan = {
        can_apply: data.can_apply === true,
        cable_mic_name: str(data.cable_mic_name),
        warnings: strArr(data.warnings),
        instructions: strArr(data.instructions),
        updates,
        virtual_cable: toDevice(data.virtual_cable),
        monitor_device: toDevice(data.monitor_device),
      };
    } catch (error) {
      message = error instanceof Error ? error.message : String(error);
    }
  }

  async function apply() {
    if (!selected) return;
    busy = true;
    try {
      const out = await api(`/api/domain/routing/presets/${encodeURIComponent(selected)}/apply`, {
        method: 'POST', body: JSON.stringify({ apply_chunk: applyChunk }),
      });
      message = out.restart_required === true
        ? 'Preset applied to settings. Restart conversion for it to take effect.'
        : 'Preset applied.';
      await refresh();
    } catch (error) {
      message = error instanceof Error ? error.message : String(error);
    } finally { busy = false; }
  }

  async function undo() {
    busy = true;
    try {
      const out = await api('/api/domain/routing/undo', { method: 'POST' });
      message = out.restart_required === true
        ? 'Previous routing restored. Restart conversion for it to take effect.'
        : 'Previous routing restored.';
      await refresh();
    } catch (error) {
      message = error instanceof Error ? error.message : String(error);
    } finally { busy = false; }
  }

  onMount(refresh);
</script>

<div class="routing-panel">
  <div class="row">
    <h3>Per-app routing presets</h3>
    <span class="grow"></span>
    <button class="button small" disabled={!canUndo || busy} onclick={undo}>Undo preset</button>
    <button class="button small" disabled={busy} onclick={refresh}>Re-detect</button>
  </div>

  {#if loadError}<p class="warn" role="alert">{loadError}</p>{/if}
  {#if presets.length === 0}
    <p class="muted">Routing presets unavailable (backend not reachable or not wired yet).</p>
  {:else}
    <p class="muted">
      {#if cable}Virtual cable detected: <strong>{cable.name}</strong> — converted audio will be sent there.
      {:else}⚠ No virtual audio cable detected yet — set one up below. Presets cannot apply until one is present.{/if}
      {#if activePreset} Active preset: <strong>{presets.find((p) => p.id === activePreset)?.label ?? activePreset}</strong>.{/if}
    </p>

    <VbCablePanel compact onConfigured={refresh} />
    <div class="cards">
      {#each presets as preset, i (`${preset.id}-${i}`)}
        <button class="card" class:selected={selected === preset.id} onclick={() => loadPlan(preset.id)}>
          <strong>{preset.label}{#if activePreset === preset.id} ✓{/if}</strong>
          <span>{preset.description}</span>
          <span class="muted">Chunk {preset.chunk_sec}s · {preset.output_sample_rate} Hz · monitor: {preset.monitor}</span>
        </button>
      {/each}
    </div>

    {#if plan}
      <div class="plan">
        <p>
          Output → <strong>{plan.virtual_cable?.name ?? 'no virtual cable'}</strong>;
          monitor → <strong>{plan.monitor_device?.name ?? 'system default / off'}</strong>;
          in the app, pick <strong>{plan.cable_mic_name}</strong> as the microphone.
        </p>
        {#each plan.warnings as warning}<p class="warn" role="alert">⚠ {warning}</p>{/each}
        <ol>{#each plan.instructions as line}<li>{line}</li>{/each}</ol>
        <label><input type="checkbox" bind:checked={applyChunk} /> Also apply suggested chunk / extra-frame sizes</label>
        <div class="row">
          <button class="button small action-primary" disabled={!plan.can_apply || busy} onclick={apply}>
            Apply preset
          </button>
          <span class="muted">Applying snapshots your current routing first — Undo restores it.</span>
        </div>
      </div>
    {/if}
  {/if}
  {#if message}<p class="muted" role="status">{message}</p>{/if}
</div>

<style>
  .routing-panel { display: flex; flex-direction: column; gap: 0.6rem; }
  .routing-panel h3 { margin: 0.4rem 0 0; font-size: 0.95rem; }
  .row { display: flex; gap: 0.5rem; align-items: center; flex-wrap: wrap; }
  .grow { flex: 1; }
  .muted { color: var(--muted); font-size: 0.85rem; }
  .warn { color: var(--danger); font-size: 0.88rem; }
  .cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 0.5rem; }
  .card { display: flex; flex-direction: column; gap: 0.25rem; text-align: left; padding: 0.6rem;
    border: 1px solid var(--border); border-radius: 8px; background: var(--surface); color: var(--text); }
  .card.selected { border-color: var(--accent); background: var(--accent-soft); }
  .card span { color: var(--muted); font-size: 0.8rem; }
  .plan { border: 1px solid var(--border); border-radius: 8px; padding: 0.7rem; background: var(--surface-soft); }
</style>
