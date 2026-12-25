<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import { useSession } from '../lib/session.svelte';

  // Multi-voice cast (batch3 feature 6). Literal English labels, same as
  // MiniPanel/TransmitPanel; parent may move them into ui.svelte.ts i18n.
  // Mount via LazyPanel in Controls.svelte:
  //   <LazyPanel title="Multi-voice cast" loader={() => import('./CastPanel.svelte')} />
  const session = useSession();

  interface Slot {
    id: string; label: string; model_id: string | null; model_name: string | null;
    model_installed: boolean | null; hotkey: string | null; color: string; icon_text: string;
    pitch_shift: number | null; formant_shift: number | null;
    index_ratio: number | null; input_pitch_shift: number | null;
  }
  interface Profile { id: string; name: string; slots: Slot[] }
  interface Nameplate {
    profile_id: string; profile_name: string; slot_id: string; label: string;
    color: string; icon_text: string; model_id: string; model_name: string | null;
    hotkey: string | null;
  }

  let profiles = $state<Profile[]>([]);
  let activeProfileId = $state('');
  let current = $state<Nameplate | null>(null);
  let conflicts = $state<{ hotkey: string; claimed_by: string[] }[]>([]);
  let models = $state<{ id: string; name: string }[]>([]);
  let capturing = $state<string | null>(null);
  let newProfileName = $state('');
  let message = $state('');
  let busy = $state(false);
  let pollTimer: ReturnType<typeof setInterval> | null = null;

  const profile = $derived(profiles.find(p => p.id === activeProfileId) ?? profiles[0] ?? null);

  async function api(path: string, init?: RequestInit) {
    const res = await fetch(path, { headers: { 'content-type': 'application/json' }, ...init });
    if (!res.ok) {
      const body = await res.json().catch(() => null);
      throw new Error(body?.message ?? body?.detail?.message ?? String(res.status));
    }
    return res.json();
  }

  function applyState(data: { profiles: Profile[]; active_profile_id: string;
      current: Nameplate | null; conflicts: typeof conflicts }) {
    profiles = data.profiles ?? [];
    activeProfileId = data.active_profile_id ?? profiles[0]?.id ?? '';
    current = data.current ?? null;
    conflicts = data.conflicts ?? [];
  }

  async function refresh() {
    try {
      applyState(await api('/api/domain/cast'));
      const modelData = await api('/api/models').catch(() => []);
      models = Array.isArray(modelData) ? modelData : (modelData?.models ?? []);
      message = '';
    } catch { message = 'Could not load the cast. Is the backend running?'; }
  }

  // Nameplate poll so hotkey swaps show up here (and mirror what the mini
  // overlay reads from the same endpoint) without clobbering slot edits.
  async function pollCurrent() {
    try {
      const data = await api('/api/domain/cast/current');
      current = data.current ?? null;
    } catch { /* keep last known nameplate */ }
  }

  async function run(action: () => Promise<unknown>, okMessage = '') {
    if (busy) return;
    busy = true;
    try {
      await action();
      message = okMessage;
    } catch (error) {
      message = error instanceof Error ? error.message : 'Something went wrong.';
      await refresh();
    } finally { busy = false; }
  }

  function patchSlot(slot: Slot, patch: Partial<Slot>) {
    if (!profile) return;
    const pid = profile.id;
    void run(async () => applyState(await api(
      `/api/domain/cast/profiles/${pid}/slots/${slot.id}`,
      { method: 'PATCH', body: JSON.stringify(patch) })));
  }

  function activateSlot(slot: Slot) {
    if (!profile || !slot.model_id) return;
    const pid = profile.id;
    void run(async () => {
      const out = await api(`/api/domain/cast/profiles/${pid}/slots/${slot.id}/activate`, { method: 'POST' });
      current = out.current ?? current;
      session.flush();
      await refresh();
      message = out.applied_live
        ? `Now speaking as ${out.current?.label ?? slot.label}${out.restarted ? ' (conversion restarted for the voice swap)' : ''}.`
        : (out.note ?? 'Character selected.');
    });
  }

  function cycle(direction: 'next' | 'prev') {
    void run(async () => {
      const out = await api(`/api/domain/cast/${direction}`, { method: 'POST' });
      current = out.current ?? current;
      session.flush();
      await refresh();
    });
  }

  function capture(event: KeyboardEvent, slot: Slot) {
    event.preventDefault();
    if (['Control', 'Alt', 'Shift', 'Meta'].includes(event.key)) return;
    const parts: string[] = [];
    if (event.ctrlKey) parts.push('ctrl');
    if (event.altKey) parts.push('alt');
    if (event.shiftKey) parts.push('shift');
    if (event.metaKey) parts.push('win');
    parts.push(event.key === ' ' ? 'space' : event.key.toLowerCase());
    capturing = null;
    patchSlot(slot, { hotkey: parts.join('+') });
  }

  function numberOrNull(value: string): number | null {
    const parsed = Number(value);
    return value.trim() === '' || Number.isNaN(parsed) ? null : parsed;
  }

  onMount(() => {
    void refresh();
    pollTimer = setInterval(pollCurrent, 2500);
  });
  onDestroy(() => { if (pollTimer) clearInterval(pollTimer); });
</script>

<div class="cast-panel">
  {#if current}
    <div class="nameplate" style="--cast-color: {current.color}">
      <span class="icon">{current.icon_text}</span>
      <span class="grow">
        <strong>{current.label}</strong>
        <span class="muted"> · {current.model_name ?? current.model_id} · {current.profile_name}</span>
      </span>
      {#if current.hotkey}<kbd>{current.hotkey}</kbd>{/if}
    </div>
  {:else}
    <p class="muted">No character active yet — assign voices to slots, then activate one (or press its hotkey).</p>
  {/if}

  <div class="row">
    <select aria-label="Cast profile" value={activeProfileId}
      onchange={e => run(async () => applyState(await api(
        `/api/domain/cast/profiles/${e.currentTarget.value}/activate`, { method: 'POST' })))}>
      {#each profiles as p, i (`${p.id}-${i}`)}<option value={p.id}>{p.name}</option>{/each}
    </select>
    <input placeholder="New cast name" bind:value={newProfileName} />
    <button class="button small" disabled={!newProfileName.trim()}
      onclick={() => run(async () => {
        const created = await api('/api/domain/cast/profiles',
          { method: 'POST', body: JSON.stringify({ name: newProfileName, copy_from: profile?.id ?? null }) });
        newProfileName = '';
        applyState(await api(`/api/domain/cast/profiles/${created.id}/activate`, { method: 'POST' }));
      })}>New cast (copy)</button>
    {#if profile && profiles.length > 1}
      <button class="button small" onclick={() => run(async () =>
        applyState(await api(`/api/domain/cast/profiles/${profile.id}`, { method: 'DELETE' })))}>Delete cast</button>
    {/if}
    <span class="grow"></span>
    <button class="button small" onclick={() => cycle('prev')}>Prev character</button>
    <button class="button small" onclick={() => cycle('next')}>Next character</button>
  </div>
  {#if profile}
    <div class="row">
      <label class="muted" for="cast-name">Cast name</label>
      <input id="cast-name" class="grow" value={profile.name}
        onchange={e => run(async () => {
          await api(`/api/domain/cast/profiles/${profile.id}`,
            { method: 'PATCH', body: JSON.stringify({ name: e.currentTarget.value }) });
          await refresh();
        })} />
    </div>

    <div class="grid">
      {#each profile.slots as slot, index (`${slot.id}-${index}`)}
        <div class="slot" class:active={current?.slot_id === slot.id && current?.profile_id === profile.id}
          style="--cast-color: {slot.color}">
          <div class="row">
            <span class="icon">{slot.icon_text}</span>
            <input class="grow" placeholder={`Character ${index + 1}`} value={slot.label}
              onchange={e => patchSlot(slot, { label: e.currentTarget.value })} />
            <input type="color" aria-label="Slot color" value={slot.color}
              onchange={e => patchSlot(slot, { color: e.currentTarget.value })} />
            <input class="icon-input" maxlength="3" aria-label="Icon text (1-3 letters/digits)"
              title="Icon text: 1-3 letters or digits" value={slot.icon_text}
              onchange={e => patchSlot(slot, { icon_text: e.currentTarget.value })} />
          </div>
          <select aria-label="Voice" value={slot.model_id ?? ''}
            onchange={e => patchSlot(slot, { model_id: e.currentTarget.value || null })}>
            <option value="">— no voice —</option>
            {#each models as model, i (`${model.id}-${i}`)}<option value={model.id}>{model.name}</option>{/each}
            {#if slot.model_id && slot.model_installed === false}
              <option value={slot.model_id}>{slot.model_id} (not installed)</option>
            {/if}
          </select>
          <div class="row">
            <button class="button small grow" title="Click, then press a key combo"
              onkeydown={e => capturing === slot.id && capture(e, slot)}
              onclick={() => (capturing = slot.id)}>
              {capturing === slot.id ? 'Press keys…' : (slot.hotkey ?? 'Set hotkey')}
            </button>
            {#if slot.hotkey}
              <button class="button small" aria-label="Clear hotkey"
                onclick={() => patchSlot(slot, { hotkey: null })}>×</button>
            {/if}
            <button class="button small" disabled={!slot.model_id || busy}
              onclick={() => activateSlot(slot)}>Speak as</button>
            <button class="button small" aria-label="Remove slot"
              onclick={() => run(async () => applyState(await api(
                `/api/domain/cast/profiles/${profile.id}/slots/${slot.id}`, { method: 'DELETE' })))}>Remove</button>
          </div>
          <details>
            <summary class="muted">Voice overrides (blank = voice defaults)</summary>
            <div class="overrides">
              <label>Pitch <input type="number" min="-24" max="24" step="1" value={slot.pitch_shift ?? ''}
                onchange={e => patchSlot(slot, { pitch_shift: numberOrNull(e.currentTarget.value) })} /></label>
              <label>Formant <input type="number" min="-3" max="3" step="0.1" value={slot.formant_shift ?? ''}
                onchange={e => patchSlot(slot, { formant_shift: numberOrNull(e.currentTarget.value) })} /></label>
              <label>Index <input type="number" min="0" max="1" step="0.05" value={slot.index_ratio ?? ''}
                onchange={e => patchSlot(slot, { index_ratio: numberOrNull(e.currentTarget.value) })} /></label>
              <label>Input pitch <input type="number" min="-12" max="12" step="1" value={slot.input_pitch_shift ?? ''}
                onchange={e => patchSlot(slot, { input_pitch_shift: numberOrNull(e.currentTarget.value) })} /></label>
            </div>
          </details>
        </div>
      {/each}
    </div>
    <div class="row">
      <button class="button small" disabled={profile.slots.length >= 16}
        onclick={() => run(async () => {
          await api(`/api/domain/cast/profiles/${profile.id}/slots`, { method: 'POST', body: '{}' });
          await refresh();
        })}>Add slot</button>
      <span class="muted">Hotkeys work globally on Windows while the app runs; only the selected cast's hotkeys are registered.</span>
    </div>
  {/if}

  {#each conflicts as conflict}
    <p class="muted">⚠ Hotkey {conflict.hotkey} is claimed by {conflict.claimed_by.join(', ')} — the scene/action binding wins; pick another combo for the character.</p>
  {/each}
  {#if message}<p class="muted" role="status">{message}</p>{/if}
</div>

<style>
  .cast-panel { display: flex; flex-direction: column; gap: 0.5rem; }
  .row { display: flex; gap: 0.5rem; align-items: center; flex-wrap: wrap; }
  .grow { flex: 1; min-width: 0; }
  .nameplate {
    display: flex; gap: 0.5rem; align-items: center;
    border-left: 4px solid var(--cast-color); padding: 0.4rem 0.6rem;
    background: color-mix(in srgb, var(--cast-color) 14%, transparent); border-radius: 0.4rem;
  }
  .icon {
    display: inline-flex; align-items: center; justify-content: center;
    min-width: 2rem; height: 2rem; padding: 0 0.3rem; border-radius: 0.5rem;
    background: var(--cast-color); color: #fff; font-weight: 700; font-size: 0.85rem;
  }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); gap: 0.5rem; }
  .slot {
    display: flex; flex-direction: column; gap: 0.4rem; padding: 0.5rem;
    border: 1px solid var(--cast-color); border-radius: 0.5rem;
  }
  .slot.active { box-shadow: 0 0 0 2px var(--cast-color); }
  .icon-input { width: 3.2rem; }
  .overrides { display: grid; grid-template-columns: 1fr 1fr; gap: 0.3rem; margin-top: 0.3rem; }
  .overrides label { display: flex; justify-content: space-between; gap: 0.3rem; align-items: center; }
  .overrides input { width: 4.5rem; }
</style>
