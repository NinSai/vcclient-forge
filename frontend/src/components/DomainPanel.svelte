<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import { useUi } from '../lib/ui.svelte';
  import { useSession } from '../lib/session.svelte';

  const ui = useUi();
  const session = useSession();

  interface LatencyBudget {
    chunk_fill_avg_ms: number; crossfade_ms: number; sola_ms: number;
    effects_ms: number; total_avg_ms: number; total_worst_ms: number;
    processing_p99_ms: number | null; headroom_ratio: number | null;
    verdict: string; remedies: string[];
  }
  interface Effects {
    enabled: boolean; eq_low_db: number; eq_mid_db: number; eq_high_db: number;
    compressor_enabled: boolean; limiter_enabled: boolean; loudness_enabled: boolean;
    [key: string]: unknown;
  }

  let budget = $state<LatencyBudget | null>(null);
  let effects = $state<Effects | null>(null);
  let adaptive = $state(false);
  let proposal = $state<{ chunk_sec: number; extra_frame_sec: number; meets_target: boolean } | null>(null);
  let calibration = $state<Record<string, unknown> | null>(null);
  let message = $state('');
  let adaptiveStatus = $state<{ chunk_sec: number | null; reason: string; pending: { chunk_sec: number; reason: string } | null } | null>(null);
  let applyingAdaptive = false;
  let timer: ReturnType<typeof setInterval> | undefined;

  async function refreshBudget() {
    try {
      const res = await fetch('/api/domain/latency-budget');
      if (res.ok) {
        const data = await res.json();
        if (typeof data?.total_avg_ms === 'number' && typeof data?.chunk_fill_avg_ms === 'number') {
          budget = { remedies: [], ...data };
        }
      }
    } catch { /* backend offline; keep last value */ }
  }

  async function refreshAdaptive() {
    try {
      const res = await fetch('/api/domain/adaptive-chunk');
      if (!res.ok) return;
      adaptiveStatus = await res.json();
      if (adaptive && adaptiveStatus?.pending && !applyingAdaptive) {
        applyingAdaptive = true;
        const applied = await fetch('/api/domain/adaptive-chunk/apply', { method: 'POST' });
        if (applied.ok) {
          const data = await applied.json();
          if (data.applied) message = `Adaptive chunk: ${data.chunk_sec}s — ${data.reason}`;
        }
        applyingAdaptive = false;
      }
    } catch { /* offline */ }
  }

  async function loadSettings() {
    try {
      const res = await fetch('/api/settings');
      if (!res.ok) return;
      const data = await res.json();
      effects = data.output_effects ?? null;
      adaptive = data.adaptive_quality === true;
    } catch { /* ignore */ }
  }

  async function saveSettings() {
    if (!effects) return;
    try {
      const get = await fetch('/api/settings');
      const etag = get.headers.get('etag');
      const data = await get.json();
      data.output_effects = effects;
      data.adaptive_quality = adaptive;
      const res = await fetch('/api/settings', {
        method: 'PUT',
        headers: { 'content-type': 'application/json', ...(etag ? { 'if-match': etag } : {}) },
        body: JSON.stringify(data),
      });
      message = res.ok ? ui.t('forge.domain_saved') : ui.t('forge.domain_error');
      if (res.ok) session.flush();
    } catch {
      message = ui.t('forge.domain_error');
    }
  }

  async function autotune(target: string) {
    try {
      const res = await fetch('/api/domain/autotune', {
        method: 'POST', headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ target }),
      });
      if (res.ok) proposal = await res.json();
    } catch { message = ui.t('forge.domain_error'); }
  }

  function applyProposal() {
    if (!proposal) return;
    void fetch('/api/domain/adaptive-chunk/manual', { method: 'POST' });
    session.setChunkSeconds(proposal.chunk_sec);
    session.setExtraSeconds(proposal.extra_frame_sec);
    session.flush();
    message = ui.t('forge.domain_saved');
  }

  async function calibrate(event: Event) {
    const input = event.currentTarget as HTMLInputElement;
    const file = input.files?.[0];
    if (!file) return;
    const body = new FormData();
    body.append('audio_file', file);
    try {
      const res = await fetch('/api/domain/calibration', { method: 'POST', body });
      if (res.ok) calibration = await res.json();
      else message = ui.t('forge.domain_error');
    } catch { message = ui.t('forge.domain_error'); }
  }

  function applyCalibration() {
    if (!calibration) return;
    if (typeof calibration.suggested_input_gain === 'number') session.setGain('inputGain', calibration.suggested_input_gain);
    if (typeof calibration.suggested_noise_gate_db === 'number') session.setNoiseGate(calibration.suggested_noise_gate_db);
    session.flush();
    message = ui.t('forge.domain_saved');
  }

  onMount(() => {
    void refreshBudget();
    void loadSettings();
    timer = setInterval(() => { void refreshBudget(); void refreshAdaptive(); }, 2000);
    void refreshAdaptive();
  });
  onDestroy(() => clearInterval(timer));

  const segments = $derived(budget ? [
    { label: ui.t('forge.latency_chunk'), ms: budget.chunk_fill_avg_ms, color: '#4f8ff7' },
    { label: ui.t('forge.latency_crossfade'), ms: budget.crossfade_ms + budget.sola_ms, color: '#7bc47f' },
    { label: ui.t('forge.latency_effects'), ms: budget.effects_ms, color: '#e0a458' },
  ].filter(s => s.ms > 0) : []);
  const total = $derived(Math.max(1, segments.reduce((a, s) => a + s.ms, 0)));
</script>

<div class="domain-panel">
  <h3>{ui.t('forge.latency_budget')}</h3>
  {#if budget}
    <div class="latency-bar" role="img" aria-label={`${budget.total_avg_ms} ms`}>
      {#each segments as segment}
        <span style:width={`${(segment.ms / total) * 100}%`} style:background={segment.color}
          title={`${segment.label}: ${segment.ms.toFixed(0)} ms`}></span>
      {/each}
    </div>
    <p class="muted">
      {ui.t('forge.latency_total', { avg: budget.total_avg_ms.toFixed(0), worst: budget.total_worst_ms.toFixed(0) })}
      · {budget.verdict}
      {#if typeof budget.processing_p99_ms === 'number'}· p99 {budget.processing_p99_ms.toFixed(0)} ms{/if}
    </p>
    {#each budget.remedies as remedy}<p class="muted">{remedy}</p>{/each}
  {:else}
    <p class="muted">—</p>
  {/if}

  <div class="domain-row">
    <span>{ui.t('forge.autotune')}</span>
    {#each ['streaming', 'conversational', 'quality'] as target}
      <button class="button small" onclick={() => autotune(target)}>{ui.t(`forge.autotune_${target}`)}</button>
    {/each}
  </div>
  {#if proposal}
    <p class="muted">
      {ui.t('forge.autotune_proposal', { chunk: proposal.chunk_sec, extra: proposal.extra_frame_sec })}
      <button class="button small" onclick={applyProposal}>{ui.t('forge.apply')}</button>
    </p>
  {/if}

  {#if effects}
    <label><input type="checkbox" bind:checked={effects.enabled} onchange={saveSettings} /> {ui.t('forge.output_effects')}</label>
    {#if effects.enabled}
      {#each [['eq_low_db', 'forge.eq_low'], ['eq_mid_db', 'forge.eq_mid'], ['eq_high_db', 'forge.eq_high']] as [key, label]}
        <label class="domain-slider">{ui.t(label)}
          <input type="range" min="-15" max="15" step="0.5" bind:value={effects[key as keyof Effects]} onchange={saveSettings} />
          <span>{effects[key as keyof Effects]} dB</span>
        </label>
      {/each}
      <label><input type="checkbox" bind:checked={effects.compressor_enabled} onchange={saveSettings} /> {ui.t('forge.compressor')}</label>
      <label><input type="checkbox" bind:checked={effects.limiter_enabled} onchange={saveSettings} /> {ui.t('forge.limiter')}</label>
      <label><input type="checkbox" bind:checked={effects.loudness_enabled} onchange={saveSettings} /> {ui.t('forge.loudness')}</label>
    {/if}
  {/if}
  <label><input type="checkbox" bind:checked={adaptive} onchange={saveSettings} /> {ui.t('forge.adaptive_quality')}</label>
  {#if adaptive && adaptiveStatus}
    <p class="muted">Adaptive chunk: {adaptiveStatus.chunk_sec ?? '—'}s · {adaptiveStatus.reason}
      {#if adaptiveStatus.pending}· adjusting to {adaptiveStatus.pending.chunk_sec}s…{/if}</p>
  {/if}

  <div class="domain-row">
    <span>{ui.t('forge.calibration')}</span>
    <input type="file" accept="audio/wav,.wav" onchange={calibrate} />
  </div>
  {#if calibration}
    <p class="muted">
      F0 {calibration.median_f0_hz ?? '—'} Hz · {ui.t('forge.calibration_gain')} {calibration.suggested_input_gain}
      · {ui.t('forge.calibration_gate')} {calibration.suggested_noise_gate_db} dB
      <button class="button small" onclick={applyCalibration}>{ui.t('forge.apply')}</button>
    </p>
  {/if}
  {#if message}<p class="muted" role="status">{message}</p>{/if}
</div>

<style>
  .domain-panel { display: flex; flex-direction: column; gap: 0.5rem; }
  .domain-panel h3 { margin: 0; font-size: 0.95rem; }
  .latency-bar { display: flex; height: 12px; border-radius: 6px; overflow: hidden; background: var(--surface-2, #333); }
  .latency-bar span { display: block; height: 100%; }
  .domain-row { display: flex; gap: 0.5rem; align-items: center; flex-wrap: wrap; }
  .domain-slider { display: flex; gap: 0.5rem; align-items: center; }
  .domain-slider input { flex: 1; }
</style>
