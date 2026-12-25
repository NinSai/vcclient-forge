<script lang="ts">
  import { onMount } from 'svelte';
  import { useUi } from '../lib/ui.svelte';
  import { useSession } from '../lib/session.svelte';

  // Auto pitch matching + per-voice settings memory (batch2 1+7).
  // Parent wiring: mount in a LazyPanel in Controls; auto-apply on switch
  // via GET /api/domain/voice-memory/{id}/apply (see router docstring).
  // Strings are plain English for now: i18n files are shared/other-owned;
  // move to forge.* keys when wiring.
  const ui = useUi();
  const session = useSession();

  interface Target { median_f0_hz: number; low_f0_hz: number; high_f0_hz: number;
    source: string; confidence: string; label: string }
  interface Match { suggested_pitch_shift: number | null; alternative_input_pitch_shift: number | null;
    raw_semitones: number; clamped: boolean; resulting_median_f0_hz: number | null;
    within_target_range: boolean; warnings: string[]; target: Target }
  interface Settings { pitch_shift: number; formant_shift: number; index_ratio: number;
    input_pitch_shift: number; output_effects: Record<string, unknown> }
  interface Detail { model_id: string; name: string; has_memory: boolean; supports_f0: boolean | null;
    settings: Settings; target: Target | null; target_estimate: Target | null;
    pitch_match: Match | null; warnings: string[] }
  interface ModelRow { id: string; name: string }

  const num = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v);
  function isTarget(v: unknown): v is Target {
    const t = v as Target;
    return !!t && num(t.median_f0_hz) && num(t.low_f0_hz) && num(t.high_f0_hz)
      && typeof t.source === 'string' && typeof t.label === 'string';
  }
  function isDetail(v: unknown): v is Detail {
    const d = v as Detail;
    return !!d && typeof d.model_id === 'string' && typeof d.has_memory === 'boolean'
      && !!d.settings && num(d.settings.pitch_shift) && num(d.settings.formant_shift)
      && num(d.settings.index_ratio) && !!d.settings.output_effects;
  }
  function isMatch(v: unknown): v is Match {
    const m = v as Match;
    return !!m && num(m.raw_semitones) && isTarget(m.target) && Array.isArray(m.warnings);
  }

  let models = $state<ModelRow[]>([]);
  let selectedId = $state<string>('');
  let detail = $state<Detail | null>(null);
  let userF0 = $state<number | null>(null);
  let manualUserF0 = $state('');
  let manualLow = $state(''); let manualMedian = $state(''); let manualHigh = $state('');
  let match = $state<Match | null>(null);
  let recording = $state<'user' | 'target' | null>(null);
  let message = $state('');
  let busy = $state(false);

  const isCurrent = $derived(!!selectedId && selectedId === session.currentModelId);
  const effectiveTarget = $derived(detail?.target ?? detail?.target_estimate ?? null);

  async function api(path: string, init?: RequestInit) {
    const res = await fetch(path, { headers: { 'content-type': 'application/json' }, ...init });
    const data = await res.json().catch(() => null);
    if (!res.ok) throw new Error(typeof data?.message === 'string' ? data.message : String(res.status));
    return data;
  }

  async function refresh() {
    try {
      const modelData = await api('/api/models');
      const rows = Array.isArray(modelData) ? modelData : (modelData?.models ?? []);
      models = rows.filter((m: ModelRow) => typeof m?.id === 'string' && typeof m?.name === 'string');
      if (!selectedId || !models.some(m => m.id === selectedId)) {
        selectedId = session.currentModelId ?? models[0]?.id ?? '';
      }
      const all = await api('/api/domain/voice-memory');
      userF0 = num(all?.user_voice?.median_f0_hz) ? all.user_voice.median_f0_hz : null;
      await loadDetail();
    } catch { message = ui.t('forge.domain_error'); }
  }

  async function loadDetail() {
    match = null;
    if (!selectedId) { detail = null; return; }
    const data = await api(`/api/domain/voice-memory/${encodeURIComponent(selectedId)}`);
    detail = isDetail(data) ? data : null;
    if (detail?.pitch_match && isMatch(detail.pitch_match)) match = detail.pitch_match;
  }

  async function run(action: () => Promise<void>) {
    if (busy) return;
    busy = true; message = '';
    try { await action(); } catch (e) { message = e instanceof Error ? e.message : ui.t('forge.domain_error'); }
    finally { busy = false; }
  }

  // --- step 1: your voice -------------------------------------------------
  async function uploadSample(kind: 'user' | 'target', file: File) {
    const body = new FormData();
    body.append('audio_file', file);
    const path = kind === 'user'
      ? '/api/domain/voice-memory/user-voice/sample'
      : `/api/domain/voice-memory/${encodeURIComponent(selectedId)}/target-sample`;
    const res = await fetch(path, { method: 'POST', body });
    const data = await res.json().catch(() => null);
    if (!res.ok) throw new Error(typeof data?.message === 'string' ? data.message : String(res.status));
    if (kind === 'user' && num(data?.median_f0_hz)) userF0 = data.median_f0_hz;
    await loadDetail();
    message = ui.t('forge.domain_saved');
  }

  function onFile(kind: 'user' | 'target', event: Event) {
    const file = (event.currentTarget as HTMLInputElement).files?.[0];
    if (file) void run(() => uploadSample(kind, file));
  }

  async function recordSample(kind: 'user' | 'target') {
    // 4 s mic capture -> 16-bit WAV (backend decodes WAV only).
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    recording = kind;
    try {
      const ctx = new AudioContext();
      const source = ctx.createMediaStreamSource(stream);
      const processor = ctx.createScriptProcessor(4096, 1, 1);
      const chunks: Float32Array[] = [];
      processor.onaudioprocess = e => chunks.push(new Float32Array(e.inputBuffer.getChannelData(0)));
      source.connect(processor); processor.connect(ctx.destination);
      await new Promise(r => setTimeout(r, 4000));
      processor.disconnect(); source.disconnect();
      const rate = ctx.sampleRate;
      await ctx.close();
      const total = chunks.reduce((a, c) => a + c.length, 0);
      const pcm = new Int16Array(total);
      let offset = 0;
      for (const chunk of chunks) for (const s of chunk) pcm[offset++] = Math.max(-1, Math.min(1, s)) * 32767;
      const wav = new DataView(new ArrayBuffer(44 + pcm.length * 2));
      const writeStr = (o: number, s: string) => [...s].forEach((c, i) => wav.setUint8(o + i, c.charCodeAt(0)));
      writeStr(0, 'RIFF'); wav.setUint32(4, 36 + pcm.length * 2, true); writeStr(8, 'WAVEfmt ');
      wav.setUint32(16, 16, true); wav.setUint16(20, 1, true); wav.setUint16(22, 1, true);
      wav.setUint32(24, rate, true); wav.setUint32(28, rate * 2, true);
      wav.setUint16(32, 2, true); wav.setUint16(34, 16, true); writeStr(36, 'data');
      wav.setUint32(40, pcm.length * 2, true);
      pcm.forEach((s, i) => wav.setInt16(44 + i * 2, s, true));
      await uploadSample(kind, new File([wav.buffer], 'sample.wav', { type: 'audio/wav' }));
    } finally {
      recording = null;
      stream.getTracks().forEach(t => t.stop());
    }
  }

  async function saveManualUserF0() {
    const value = Number(manualUserF0);
    if (!num(value) || value < 50 || value > 600) { message = 'Enter your typical pitch in Hz (50–600).'; return; }
    await run(async () => {
      const data = await api('/api/domain/voice-memory/user-voice', {
        method: 'PUT', body: JSON.stringify({ median_f0_hz: value }) });
      userF0 = num(data?.median_f0_hz) ? data.median_f0_hz : value;
      message = ui.t('forge.domain_saved');
    });
  }

  // --- step 2/3: target + suggestion --------------------------------------
  async function saveManualTarget() {
    const [low, median, high] = [Number(manualLow), Number(manualMedian), Number(manualHigh)];
    if (![low, median, high].every(v => num(v) && v >= 50 && v <= 600) || !(low <= median && median <= high)) {
      message = 'Enter a target range in Hz with low ≤ typical ≤ high (50–600).'; return;
    }
    await run(async () => {
      const data = await api(`/api/domain/voice-memory/${encodeURIComponent(selectedId)}`, {
        method: 'PUT', body: JSON.stringify({ target: {
          low_f0_hz: low, median_f0_hz: median, high_f0_hz: high,
          source: 'manual', confidence: 'medium', label: 'Set manually.' } }) });
      if (isDetail(data)) detail = data;
      message = ui.t('forge.domain_saved');
    });
  }

  async function pitchMatch(apply: boolean) {
    await run(async () => {
      const data = await api(`/api/domain/voice-memory/${encodeURIComponent(selectedId)}/pitch-match`, {
        method: 'POST', body: JSON.stringify({ apply }) });
      match = isMatch(data) ? data : null;
      if (apply && match) {
        // Live-apply through the existing session path when this is the
        // current voice; otherwise it is stored and applies on switch.
        if (isCurrent && match.suggested_pitch_shift !== null) {
          session.setModelValue('pitch', match.suggested_pitch_shift);
          session.flush();
        }
        await loadDetail();
        if (isMatch(data)) match = data;
      }
      message = apply ? ui.t('forge.domain_saved') : '';
    });
  }

  // --- per-voice memory -----------------------------------------------------
  async function rememberCurrent() {
    await run(async () => {
      const data = await api(`/api/domain/voice-memory/${encodeURIComponent(selectedId)}/remember-current`,
        { method: 'POST' });
      if (isDetail(data)) detail = data;
      message = ui.t('forge.domain_saved');
    });
  }

  async function applyRemembered() {
    if (!detail) return;
    await run(async () => {
      const payload = await api(`/api/domain/voice-memory/${encodeURIComponent(selectedId)}/apply`);
      const update = payload?.model_update;
      if (!update || !num(update.pitch_shift)) throw new Error(ui.t('forge.domain_error'));
      if (isCurrent) {
        session.setModelValue('pitch', update.pitch_shift);
        session.setModelValue('formantShift', update.formant_shift);
        session.setModelValue('indexRatio', update.index_ratio);
        session.flush();
      } else {
        // Not current: persist as that model's defaults (applies on switch).
        await api(`/api/models/${encodeURIComponent(selectedId)}`, { method: 'PUT', body: JSON.stringify(update) });
      }
      if (payload.output_effects && typeof payload.output_effects === 'object') {
        const get = await fetch('/api/settings');
        const etag = get.headers.get('etag');
        const settings = await get.json();
        settings.output_effects = payload.output_effects;
        const res = await fetch('/api/settings', { method: 'PUT',
          headers: { 'content-type': 'application/json', ...(etag ? { 'if-match': etag } : {}) },
          body: JSON.stringify(settings) });
        if (!res.ok) throw new Error(String(res.status));
      }
      message = ui.t('forge.domain_saved');
    });
  }

  async function resetMemory() {
    await run(async () => {
      const data = await api(`/api/domain/voice-memory/${encodeURIComponent(selectedId)}`, { method: 'DELETE' });
      if (isDetail(data)) detail = data;
      match = null;
      message = 'Reset to defaults (pitch 0, formant 0, index 0, effects off). Apply to push it live.';
    });
  }

  onMount(refresh);
</script>

<div class="voice-memory-panel">
  <h3>Voice memory &amp; pitch match</h3>
  <div class="row">
    <select class="grow" bind:value={selectedId} onchange={() => run(loadDetail)} aria-label="Voice">
      {#each models as model, i (`${model.id}-${i}`)}<option value={model.id}>{model.name}</option>{/each}
    </select>
    {#if detail}<span class="muted">{detail.has_memory ? 'remembered' : 'no memory yet'}{isCurrent ? ' · current' : ''}</span>{/if}
  </div>

  <h4>1 · Your voice</h4>
  <div class="row">
    <span class="grow">{userF0 ? `Typical pitch ≈ ${userF0.toFixed(0)} Hz` : 'Not measured yet — record or upload a few seconds of speech.'}</span>
    <button class="button small" disabled={busy || recording !== null}
      onclick={() => run(() => recordSample('user'))}>{recording === 'user' ? 'Recording…' : 'Record 4 s'}</button>
    <label class="button small">Upload WAV<input type="file" accept="audio/wav,.wav" hidden onchange={e => onFile('user', e)} /></label>
  </div>
  <div class="row">
    <input class="grow" type="number" min="50" max="600" placeholder="…or enter your typical pitch (Hz)" bind:value={manualUserF0} />
    <button class="button small" disabled={busy} onclick={saveManualUserF0}>Save</button>
  </div>

  <h4>2 · Target voice</h4>
  {#if effectiveTarget}
    <p class="muted">
      Typical {effectiveTarget.median_f0_hz.toFixed(0)} Hz
      (range {effectiveTarget.low_f0_hz.toFixed(0)}–{effectiveTarget.high_f0_hz.toFixed(0)} Hz) ·
      {effectiveTarget.source.replaceAll('_', ' ')} · confidence {effectiveTarget.confidence}
      {#if effectiveTarget.label}<br />{effectiveTarget.label}{/if}
    </p>
  {:else}
    <p class="muted">No target range known for this voice (the catalog has no pitch metadata).
      Record/upload a sample of the target voice, or set the range manually.</p>
  {/if}
  <div class="row">
    <button class="button small" disabled={busy || recording !== null || !selectedId}
      onclick={() => run(() => recordSample('target'))}>{recording === 'target' ? 'Recording…' : 'Record target 4 s'}</button>
    <label class="button small">Upload target WAV<input type="file" accept="audio/wav,.wav" hidden onchange={e => onFile('target', e)} /></label>
    {#if detail?.target}
      <button class="button small" disabled={busy} onclick={() => run(async () => {
        const data = await api(`/api/domain/voice-memory/${encodeURIComponent(selectedId)}`,
          { method: 'PUT', body: JSON.stringify({ clear_target: true }) });
        if (isDetail(data)) detail = data; match = null;
      })}>Clear target</button>
    {/if}
  </div>
  <div class="row">
    <input type="number" min="50" max="600" placeholder="Low Hz" bind:value={manualLow} />
    <input type="number" min="50" max="600" placeholder="Typical Hz" bind:value={manualMedian} />
    <input type="number" min="50" max="600" placeholder="High Hz" bind:value={manualHigh} />
    <button class="button small" disabled={busy || !selectedId} onclick={saveManualTarget}>Set range</button>
  </div>

  <h4>3 · Suggested pitch shift</h4>
  <div class="row">
    <button class="button small" disabled={busy || !selectedId || !userF0} onclick={() => pitchMatch(false)}>
      Match my pitch to this voice</button>
    {#if match}
      <span>
        {#if match.suggested_pitch_shift !== null}
          <strong>{match.suggested_pitch_shift > 0 ? '+' : ''}{match.suggested_pitch_shift} semitones</strong>
        {:else if match.alternative_input_pitch_shift !== null}
          <strong>input pitch {match.alternative_input_pitch_shift > 0 ? '+' : ''}{match.alternative_input_pitch_shift}</strong>
          (model has no F0)
        {/if}
        {#if match.resulting_median_f0_hz}→ ≈{match.resulting_median_f0_hz.toFixed(0)} Hz{/if}
        {match.within_target_range ? '· within target range' : '· still outside target range'}
        {match.clamped ? '· clamped to supported range' : ''}
      </span>
      <button class="button small" disabled={busy} onclick={() => pitchMatch(true)}>
        Apply{isCurrent ? ' now' : ' & remember'}</button>
    {/if}
  </div>
  {#each match?.warnings ?? [] as warning}<p class="muted">⚠ {warning}</p>{/each}
  {#if detail?.supports_f0 === false}<p class="muted">⚠ This model has no F0; pitch shift has no effect on it.</p>{/if}

  <h4>Remembered settings for this voice</h4>
  {#if detail}
    <p class="muted">
      pitch {detail.settings.pitch_shift} · formant {detail.settings.formant_shift} ·
      index {detail.settings.index_ratio} · input pitch {detail.settings.input_pitch_shift} ·
      effects {detail.settings.output_effects.enabled ? 'on' : 'off'}
    </p>
  {/if}
  <div class="row">
    <button class="button small" disabled={busy || !selectedId} onclick={rememberCurrent}>Remember current settings</button>
    <button class="button small" disabled={busy || !detail?.has_memory} onclick={applyRemembered}>Apply remembered</button>
    <button class="button small" disabled={busy || !detail?.has_memory} onclick={resetMemory}>Reset to defaults</button>
  </div>
  <p class="muted">Remembered settings auto-apply when you switch to this voice once wired;
    pitch/formant/index already persist per model, effects are the new per-voice part.</p>
  {#if message}<p class="muted" role="status">{message}</p>{/if}
</div>

<style>
  .voice-memory-panel { display: flex; flex-direction: column; gap: 0.5rem; }
  .voice-memory-panel h3, .voice-memory-panel h4 { margin: 0.4rem 0 0; font-size: 0.95rem; }
  .row { display: flex; gap: 0.5rem; align-items: center; flex-wrap: wrap; }
  .grow { flex: 1; }
  input[type='number'] { width: 7rem; }
</style>
