<script lang="ts">
  import { onMount } from 'svelte';
  import { useUi } from '../lib/ui.svelte';

  const ui = useUi();

  interface Anonymizer { enabled: boolean; strength: number; direction: 'down' | 'up' }
  interface Params { pitch_semitones: number; formant_semitones: number; smoothing_blend: number }

  let settings = $state<Anonymizer | null>(null);
  let params = $state<Params | null>(null);
  let live = $state(false);
  let sessionRunning = $state(false);
  let latency48k = $state<number | null>(null);
  let disclaimer = $state(
    'Voice disguise only — not guaranteed anonymity. This shifts pitch and formants so you sound ' +
    'different to listeners, but it may not defeat voice-biometric identification or people who know your voice.',
  );
  let message = $state('');
  let saveTimer: ReturnType<typeof setTimeout> | undefined;

  function isAnonymizer(v: unknown): v is Anonymizer {
    const a = v as Anonymizer;
    return !!a && typeof a.enabled === 'boolean' && typeof a.strength === 'number'
      && (a.direction === 'down' || a.direction === 'up');
  }

  async function api(path: string, init?: RequestInit) {
    const res = await fetch(path, { headers: { 'content-type': 'application/json' }, ...init });
    if (!res.ok) throw new Error(String(res.status));
    return res.json();
  }

  function apply(data: Record<string, unknown>) {
    if (isAnonymizer(data?.anonymizer)) settings = data.anonymizer;
    const p = data?.params as Params | undefined;
    params = p && typeof p.pitch_semitones === 'number' ? p : null;
    live = data?.live_in_pipeline === true;
    sessionRunning = data?.session_running === true;
    const lat = (data?.declared_latency_ms as Record<string, unknown> | undefined)?.['48000'];
    latency48k = typeof lat === 'number' ? lat : null;
    if (typeof data?.disclaimer === 'string' && data.disclaimer) disclaimer = data.disclaimer;
  }

  async function refresh() {
    try {
      apply(await api('/api/domain/anonymizer'));
    } catch { message = ui.t('forge.domain_error'); }
  }

  async function save() {
    if (!settings) return;
    try {
      apply(await api('/api/domain/anonymizer', { method: 'PUT', body: JSON.stringify(settings) }));
      message = sessionRunning ? 'Applied live — you should hear the change now.' : 'Saved. Press Start (passthrough is fine, no model needed) to hear it.';
    } catch { message = ui.t('forge.domain_error'); }
  }

  async function toggle() {
    try {
      apply(await api('/api/domain/anonymizer/toggle', { method: 'POST' }));
      message = settings?.enabled
        ? (sessionRunning ? 'Disguise ON and applied live.' : 'Disguise on — press Start (passthrough works, no model needed) to hear it.')
        : 'Disguise off.';
    } catch { message = ui.t('forge.domain_error'); }
  }

  function onStrengthInput() {
    clearTimeout(saveTimer);
    saveTimer = setTimeout(save, 150);
  }

  onMount(refresh);
</script>

<div class="anonymizer-panel">
  <h4>Voice disguise (no model needed)</h4>
  <p class="muted">
    Shifts pitch and formants and smooths spectral detail in passthrough or on
    top of a converted voice — clear, intelligible speech that sounds like a
    different speaker. No RVC model required.
    {#if settings?.enabled && latency48k !== null}Adds {latency48k.toFixed(1)} ms at 48 kHz.{/if}
    {#if settings?.enabled && !sessionRunning}<strong>Press Start to hear it</strong> — passthrough mode works, no voice model needed. Changes apply live while running.{/if}
    {#if settings?.enabled && sessionRunning}<strong>● Disguise active now.</strong>{/if}
  </p>
  <p class="disclaimer" role="note">{disclaimer}</p>
  {#if settings}
    <button type="button" class="toggle" aria-pressed={settings.enabled} onclick={toggle}>
      {settings.enabled ? 'Turn disguise off' : 'Turn disguise on'}
    </button>
    <label class="slider">Strength
      <input type="range" min="0" max="1" step="0.05" bind:value={settings.strength} oninput={onStrengthInput} />
      <span>{Math.round(settings.strength * 100)}%</span>
    </label>
    <label class="slider">Direction
      <select bind:value={settings.direction} onchange={save}>
        <option value="down">Lower voice</option>
        <option value="up">Higher voice</option>
      </select>
    </label>
    {#if params && settings.enabled}
      <p class="muted">
        Pitch {params.pitch_semitones.toFixed(1)} semitones · formants
        {params.formant_semitones.toFixed(1)} semitones · smoothing
        {Math.round(params.smoothing_blend * 100)}%
      </p>
    {/if}
  {/if}
  {#if message}<p class="muted" role="status">{message}</p>{/if}
</div>

<style>
  .anonymizer-panel { display: flex; flex-direction: column; gap: 0.5rem; }
  .anonymizer-panel h4 { margin: 0.25rem 0 0; font-size: 0.95rem; }
  .slider { display: flex; gap: 0.5rem; align-items: center; }
  .slider input[type='range'] { flex: 1; }
  .toggle { align-self: flex-start; }
  .disclaimer { margin: 0; font-size: 0.85rem; }
</style>
