<script lang="ts">
  import { onMount } from 'svelte';
  import { useUi } from '../lib/ui.svelte';

  const ui = useUi();

  interface Cleanup { enabled: boolean; denoise_strength: number; dereverb_strength: number; max_attenuation_db: number }
  interface Morph { enabled: boolean; model_b_id: string | null; mix: number; equal_power: boolean }
  interface Plan { feasible: boolean; verdict: string; warnings: string[]; blockers: string[];
    estimated_processing_p99_ms: number | null; headroom_ratio: number | null }
  interface ModelRow { id: string; name: string }

  let cleanup = $state<Cleanup | null>(null);
  let morph = $state<Morph | null>(null);
  let plan = $state<Plan | null>(null);
  let models = $state<ModelRow[]>([]);
  let cleanupLive = $state(false);
  let morphLive = $state(false);
  let latency48k = $state<number | null>(null);
  let message = $state('');
  let mixTimer: ReturnType<typeof setTimeout> | undefined;

  function isCleanup(v: unknown): v is Cleanup {
    const c = v as Cleanup;
    return !!c && typeof c.enabled === 'boolean' && typeof c.denoise_strength === 'number'
      && typeof c.dereverb_strength === 'number' && typeof c.max_attenuation_db === 'number';
  }
  function isMorph(v: unknown): v is Morph {
    const m = v as Morph;
    return !!m && typeof m.enabled === 'boolean' && typeof m.mix === 'number';
  }

  async function api(path: string, init?: RequestInit) {
    const res = await fetch(path, { headers: { 'content-type': 'application/json' }, ...init });
    if (!res.ok) throw new Error(String(res.status));
    return res.json();
  }

  async function refresh() {
    try {
      const data = await api('/api/domain/audio-features');
      if (isCleanup(data?.cleanup)) cleanup = data.cleanup;
      if (isMorph(data?.morph)) morph = data.morph;
      plan = data?.morph_plan && Array.isArray(data.morph_plan.warnings) ? data.morph_plan : null;
      cleanupLive = data?.cleanup_live_in_pipeline === true;
      morphLive = data?.morph_live_in_pipeline === true;
      latency48k = typeof data?.cleanup_declared_latency_ms?.['48000'] === 'number'
        ? data.cleanup_declared_latency_ms['48000'] : null;
      const modelData = await api('/api/models');
      const rows = Array.isArray(modelData) ? modelData : (modelData?.models ?? []);
      models = rows.filter((m: ModelRow) => typeof m?.id === 'string' && typeof m?.name === 'string');
    } catch { message = ui.t('forge.domain_error'); }
  }

  async function saveCleanup() {
    if (!cleanup) return;
    try {
      const data = await api('/api/domain/cleanup', { method: 'PUT', body: JSON.stringify(cleanup) });
      cleanupLive = data?.live_in_pipeline === true;
      message = cleanupLive ? 'Saved.' : 'Saved. Takes effect once wired into the session pipeline.';
    } catch { message = ui.t('forge.domain_error'); }
  }

  async function saveMorph() {
    if (!morph) return;
    try {
      const data = await api('/api/domain/morph', { method: 'PUT', body: JSON.stringify(morph) });
      plan = data?.plan && Array.isArray(data.plan.warnings) ? data.plan : null;
      morphLive = data?.live_in_pipeline === true;
      message = 'Saved. Enabling morphing or changing voice B requires a session restart (dual model load).';
    } catch { message = ui.t('forge.domain_error'); }
  }

  function onMixInput() {
    if (!morph) return;
    clearTimeout(mixTimer);
    const mix = morph.mix;
    mixTimer = setTimeout(async () => {
      try {
        const data = await api('/api/domain/morph/mix', { method: 'PUT', body: JSON.stringify({ mix }) });
        morphLive = data?.live_in_pipeline === true;
      } catch { message = ui.t('forge.domain_error'); }
    }, 120);
  }

  onMount(refresh);
</script>

<div class="audio-panel">
  <h4>Enhanced cleanup (denoise + de-reverb)</h4>
  <p class="muted">
    Spectral gating on top of RNNoise — not a neural model. Suppresses stationary
    noise and reverb tails; needs a short pause to learn the noise floor.
    {#if latency48k !== null && cleanup?.enabled}Adds {latency48k.toFixed(1)} ms at 48 kHz.{/if}
    {#if cleanup && !cleanupLive}Not yet live in the pipeline — settings are saved.{/if}
  </p>
  {#if cleanup}
    <label><input type="checkbox" bind:checked={cleanup.enabled} onchange={saveCleanup} /> Enable enhanced cleanup</label>
    {#if cleanup.enabled}
      <label class="slider">Denoise strength
        <input type="range" min="0" max="1" step="0.05" bind:value={cleanup.denoise_strength} onchange={saveCleanup} />
        <span>{cleanup.denoise_strength.toFixed(2)}</span>
      </label>
      <label class="slider">De-reverb strength
        <input type="range" min="0" max="1" step="0.05" bind:value={cleanup.dereverb_strength} onchange={saveCleanup} />
        <span>{cleanup.dereverb_strength.toFixed(2)}</span>
      </label>
      <label class="slider">Max attenuation
        <input type="range" min="0" max="36" step="1" bind:value={cleanup.max_attenuation_db} onchange={saveCleanup} />
        <span>{cleanup.max_attenuation_db} dB</span>
      </label>
    {/if}
  {/if}

  <h4>Voice morphing (blend two voices)</h4>
  <p class="muted">
    Runs both voices and crossfades them — roughly 2x CPU/GPU and model memory.
    Enabling or changing voice B restarts the session; the mix slider is live.
    {#if morph?.enabled && !morphLive}Dual pipeline not running yet — start/restart conversion.{/if}
  </p>
  {#if morph}
    <label><input type="checkbox" bind:checked={morph.enabled} onchange={saveMorph} /> Enable morphing</label>
    <label class="slider">Voice B
      <select bind:value={morph.model_b_id} onchange={saveMorph}>
        <option value={null}>— select installed voice —</option>
        {#each models as model}<option value={model.id}>{model.name}</option>{/each}
      </select>
    </label>
    <label class="slider">Mix A ↔ B
      <input type="range" min="0" max="1" step="0.01" bind:value={morph.mix} oninput={onMixInput} />
      <span>{Math.round((1 - morph.mix) * 100)}% A / {Math.round(morph.mix * 100)}% B</span>
    </label>
    <label><input type="checkbox" bind:checked={morph.equal_power} onchange={saveMorph} /> Equal-power crossfade</label>
  {/if}
  {#if plan}
    <p class="muted">
      Plan: {plan.verdict}
      {#if typeof plan.estimated_processing_p99_ms === 'number'}· est. dual p99 {plan.estimated_processing_p99_ms.toFixed(0)} ms{/if}
      {#if typeof plan.headroom_ratio === 'number'}· headroom {Math.round(plan.headroom_ratio * 100)}%{/if}
    </p>
    {#each plan.blockers as blocker}<p role="alert">{blocker}</p>{/each}
    {#each plan.warnings as warning}<p class="muted">{warning}</p>{/each}
  {:else if morph?.model_b_id}
    <p class="muted">No plan yet — both voices must be installed models.</p>
  {/if}
  {#if message}<p class="muted" role="status">{message}</p>{/if}
</div>

<style>
  .audio-panel { display: flex; flex-direction: column; gap: 0.5rem; }
  .audio-panel h4 { margin: 0.25rem 0 0; font-size: 0.95rem; }
  .slider { display: flex; gap: 0.5rem; align-items: center; }
  .slider input[type='range'] { flex: 1; }
</style>
