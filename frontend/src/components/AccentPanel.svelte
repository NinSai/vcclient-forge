<script lang="ts">
  import { onMount } from 'svelte';
  import { useUi } from '../lib/ui.svelte';

  const ui = useUi();

  interface Accent {
    enabled: boolean; profile: string; strength: number; prosody_hints: boolean;
    blend_model_id: string | null; blend_mix: number;
  }
  interface Profile { id: string; label: string; description: string }
  interface Params {
    label: string; formant_shift_low_semitones: number; formant_shift_mid_semitones: number;
    formant_shift_high_semitones: number; pitch_range_scale: number; rate_hint: number;
    effective_blend_mix: number;
  }
  interface ModelRow { id: string; name: string }

  // Fallback catalog so the select still works before/without the API reply;
  // labels match the backend profiles exactly.
  const FALLBACK_PROFILES: Profile[] = [
    { id: 'general_american', label: 'General American flavor', description: '' },
    { id: 'british_rp', label: 'British RP flavor', description: '' },
    { id: 'australian', label: 'Australian flavor', description: '' },
    { id: 'indian_english', label: 'Indian English flavor', description: '' },
    { id: 'french_accented_english', label: 'French-accented English flavor', description: '' },
  ];

  let settings = $state<Accent | null>(null);
  let profiles = $state<Profile[]>(FALLBACK_PROFILES);
  let params = $state<Params | null>(null);
  let models = $state<ModelRow[]>([]);
  let live = $state(false);
  let latency48k = $state<number | null>(null);
  let disclaimer = $state(
    'Accent-flavor preset only — not guaranteed accent conversion. This colors formants ' +
    'and prosody toward a broad stylized flavor; it does not change your phonemes, rhythm ' +
    'or pronunciation the way a speaker of that variety would.',
  );
  let message = $state('');
  let saveTimer: ReturnType<typeof setTimeout> | undefined;

  const selectedProfile = $derived(profiles.find((p) => p.id === settings?.profile) ?? null);

  function isAccent(v: unknown): v is Accent {
    const a = v as Accent;
    return !!a && typeof a.enabled === 'boolean' && typeof a.profile === 'string'
      && typeof a.strength === 'number';
  }

  async function api(path: string, init?: RequestInit) {
    const res = await fetch(path, { headers: { 'content-type': 'application/json' }, ...init });
    if (!res.ok) throw new Error(String(res.status));
    return res.json();
  }

  function apply(data: Record<string, unknown>) {
    if (isAccent(data?.accent)) settings = data.accent;
    if (Array.isArray(data?.profiles)) {
      const rows = (data.profiles as Profile[]).filter(
        (p) => typeof p?.id === 'string' && typeof p?.label === 'string',
      );
      if (rows.length) profiles = rows;
    }
    const p = data?.params as Params | undefined;
    params = p && typeof p.formant_shift_mid_semitones === 'number' ? p : null;
    live = data?.live_in_pipeline === true;
    const lat = (data?.declared_latency_ms as Record<string, unknown> | undefined)?.['48000'];
    latency48k = typeof lat === 'number' ? lat : null;
    if (typeof data?.disclaimer === 'string' && data.disclaimer) disclaimer = data.disclaimer;
  }

  async function refresh() {
    try {
      apply(await api('/api/domain/accent'));
      const modelData = await api('/api/models');
      const rows = Array.isArray(modelData) ? modelData : (modelData?.models ?? []);
      models = rows.filter((m: ModelRow) => typeof m?.id === 'string' && typeof m?.name === 'string');
    } catch { message = ui.t('forge.domain_error'); }
  }

  async function save() {
    if (!settings) return;
    try {
      apply(await api('/api/domain/accent', { method: 'PUT', body: JSON.stringify(settings) }));
      message = live ? 'Saved.' : 'Saved. Takes effect once wired into the session pipeline.';
    } catch { message = ui.t('forge.domain_error'); }
  }

  async function toggle() {
    try {
      apply(await api('/api/domain/accent/toggle', { method: 'POST' }));
      message = settings?.enabled
        ? (live ? 'Accent flavor on.' : 'Accent flavor on — takes effect once wired into the session pipeline.')
        : 'Accent flavor off.';
    } catch { message = ui.t('forge.domain_error'); }
  }

  function onSliderInput() {
    clearTimeout(saveTimer);
    saveTimer = setTimeout(save, 150);
  }

  onMount(refresh);
</script>

<div class="accent-panel">
  <h4>Accent-flavor presets</h4>
  <p class="muted">
    Colors formants and pitch movement toward a broad stylized flavor, on top of
    a converted voice or in passthrough. Pitch and timing are preserved; the
    speaking-rate hint is advisory only and is not applied to the live stream.
    {#if settings?.enabled && latency48k !== null}Adds {latency48k.toFixed(1)} ms at 48 kHz.{/if}
    {#if settings && !live}Not yet live in the pipeline — settings are saved.{/if}
  </p>
  <p class="disclaimer" role="note">{disclaimer}</p>
  {#if settings}
    <button type="button" class="toggle" aria-pressed={settings.enabled} onclick={toggle}>
      {settings.enabled ? 'Turn accent flavor off' : 'Turn accent flavor on'}
    </button>
    <label class="slider">Flavor
      <select bind:value={settings.profile} onchange={save}>
        {#each profiles as profile}<option value={profile.id}>{profile.label}</option>{/each}
      </select>
    </label>
    {#if selectedProfile?.description}<p class="muted">{selectedProfile.description}</p>{/if}
    <label class="slider">Strength
      <input type="range" min="0" max="1" step="0.05" bind:value={settings.strength} oninput={onSliderInput} />
      <span>{Math.round(settings.strength * 100)}%</span>
    </label>
    <label>
      <input type="checkbox" bind:checked={settings.prosody_hints} onchange={save} />
      Prosody hints (pitch-range shaping on the RVC path)
    </label>
    <label class="slider">Blend toward installed voice (optional)
      <select bind:value={settings.blend_model_id} onchange={save}>
        <option value={null}>— none (DSP flavor only) —</option>
        {#each models as model}<option value={model.id}>{model.name}</option>{/each}
      </select>
    </label>
    {#if settings.blend_model_id}
      <label class="slider">Blend amount
        <input type="range" min="0" max="1" step="0.05" bind:value={settings.blend_mix} oninput={onSliderInput} />
        <span>{Math.round(settings.blend_mix * 100)}%</span>
      </label>
      <p class="muted">
        Blending runs a second conversion toward that voice (roughly 2x CPU/GPU,
        like voice morphing) and needs a session restart.
        {#if params}Effective blend now {Math.round(params.effective_blend_mix * 100)}% (strength × amount).{/if}
      </p>
    {/if}
    {#if params && settings.enabled}
      <p class="muted">
        {params.label}: formants {params.formant_shift_low_semitones.toFixed(1)} /
        {params.formant_shift_mid_semitones.toFixed(1)} /
        {params.formant_shift_high_semitones.toFixed(1)} semitones (low/mid/high) ·
        pitch range ×{params.pitch_range_scale.toFixed(2)} ·
        rate hint ×{params.rate_hint.toFixed(2)} (not applied)
      </p>
    {/if}
  {/if}
  {#if message}<p class="muted" role="status">{message}</p>{/if}
</div>

<style>
  .accent-panel { display: flex; flex-direction: column; gap: 0.5rem; }
  .accent-panel h4 { margin: 0.25rem 0 0; font-size: 0.95rem; }
  .slider { display: flex; gap: 0.5rem; align-items: center; }
  .slider input[type='range'] { flex: 1; }
  .toggle { align-self: flex-start; }
  .disclaimer { margin: 0; font-size: 0.85rem; }
</style>
