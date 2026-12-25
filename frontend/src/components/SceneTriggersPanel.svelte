<script lang="ts">
  import { onMount } from 'svelte';
  import { useUi } from '../lib/ui.svelte';

  // Scheduled / foreground-app scene triggers. Labels are literal English
  // for now (same as TransmitPanel); parent may i18n on integrate.
  // Mount as a LazyPanel in Controls.svelte next to ScenesPanel.
  const ui = useUi();

  interface Scene { id: string; name: string }
  interface ScheduleTrigger {
    id: string; scene_id: string; enabled: boolean;
    days: number[]; start: string; end: string;
  }
  interface AppTrigger {
    id: string; scene_id: string; enabled: boolean;
    process_name: string; title_contains: string;
  }
  interface TriggerSettings {
    enabled: boolean;
    priority: 'app' | 'schedule';
    manual_override_cooldown_sec: number;
    apply_when_stopped: boolean;
    poll_interval_sec: number;
    schedules: ScheduleTrigger[];
    apps: AppTrigger[];
  }
  interface TriggerStatus {
    settings: TriggerSettings;
    foreground: { available: boolean; reason: string | null };
    unknown_scene_ids: string[];
    last_decision: { action: string; reason: string; desired_scene_id: string | null } | null;
    last_error: string | null;
    last_applied_scene_id: string | null;
    desired_scene_id: string | null;
    override_until: string | null;
  }

  const DAY_NAMES = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];

  let scenes = $state<Scene[]>([]);
  let status = $state<TriggerStatus | null>(null);
  let settings = $state<TriggerSettings>({
    enabled: false, priority: 'app', manual_override_cooldown_sec: 1800,
    apply_when_stopped: false, poll_interval_sec: 2, schedules: [], apps: [],
  });
  let message = $state('');

  async function api(path: string, init?: RequestInit) {
    const res = await fetch(path, { headers: { 'content-type': 'application/json' }, ...init });
    if (!res.ok) throw new Error(String(res.status));
    return res.json();
  }

  async function refresh() {
    try {
      const [sceneData, triggerStatus] = await Promise.all([
        api('/api/domain/scenes'),
        api('/api/domain/scene-triggers'),
      ]);
      scenes = sceneData.scenes ?? [];
      status = triggerStatus;
      settings = triggerStatus.settings;
    } catch { message = ui.t('forge.domain_error'); }
  }

  async function save() {
    try {
      const out: TriggerStatus = await api('/api/domain/scene-triggers', { method: 'PUT', body: JSON.stringify(settings) });
      status = out;
      settings = out.settings;
      message = ui.t('forge.domain_saved');
    } catch { message = ui.t('forge.domain_error'); await refresh(); }
  }

  function sceneName(id: string | null): string {
    return scenes.find(s => s.id === id)?.name ?? id ?? '—';
  }

  function addSchedule() {
    settings.schedules = [...settings.schedules, {
      id: '', scene_id: scenes[0]?.id ?? '', enabled: true, days: [], start: '20:00', end: '23:00',
    }];
  }

  function addApp() {
    settings.apps = [...settings.apps, {
      id: '', scene_id: scenes[0]?.id ?? '', enabled: true, process_name: '', title_contains: '',
    }];
  }

  async function useCurrentApp(trigger: AppTrigger) {
    try {
      const out = await api('/api/domain/scene-triggers/foreground');
      if (out.app?.process_name) {
        trigger.process_name = out.app.process_name;
        message = `Foreground app: ${out.app.process_name}${out.app.title ? ` — ${out.app.title}` : ''}`;
      } else {
        message = out.reason ?? 'No foreground app detected.';
      }
    } catch { message = ui.t('forge.domain_error'); }
  }

  async function clearOverride() {
    try {
      const out: TriggerStatus = await api('/api/domain/scene-triggers/override/clear', { method: 'POST' });
      status = out;
      settings = out.settings;
    } catch { message = ui.t('forge.domain_error'); }
  }

  function toggleDay(trigger: ScheduleTrigger, day: number) {
    trigger.days = trigger.days.includes(day)
      ? trigger.days.filter(d => d !== day)
      : [...trigger.days, day].sort();
  }

  onMount(refresh);
</script>

<div class="triggers-panel">
  <p class="muted">
    Automatically switch scenes on a schedule or when an app is in the foreground.
    Off by default. Manual scene changes win for the cooldown below; triggers only
    switch <em>to</em> a scene and never stop conversion.
  </p>

  <label class="row">
    <input type="checkbox" bind:checked={settings.enabled} onchange={save} />
    <strong>Enable scene triggers</strong>
  </label>

  <div class="row">
    <label>
      When both match
      <select bind:value={settings.priority} onchange={save}>
        <option value="app">Foreground app wins</option>
        <option value="schedule">Schedule wins</option>
      </select>
    </label>
    <label>
      Manual override cooldown (minutes)
      <input
        type="number" min="0" max="1440" step="1"
        value={Math.round(settings.manual_override_cooldown_sec / 60)}
        onchange={e => { settings.manual_override_cooldown_sec = Math.max(0, Number(e.currentTarget.value) || 0) * 60; save(); }}
      />
    </label>
  </div>
  <label class="row">
    <input type="checkbox" bind:checked={settings.apply_when_stopped} onchange={save} />
    Also start conversion when a trigger matches while stopped
    <span class="muted">(off: triggers only switch while already running)</span>
  </label>

  {#if status && !status.foreground?.available}
    <p class="muted" role="note">App triggers unavailable: {status.foreground?.reason ?? 'unknown'}. Schedules still work.</p>
  {/if}
  {#if status && (status.unknown_scene_ids ?? []).length > 0}
    <p class="muted" role="alert">⚠ Some triggers reference deleted scenes and will not apply.</p>
  {/if}
  {#if status?.last_error}<p class="muted" role="alert">⚠ {status.last_error}</p>{/if}
  {#if status}
    <p class="muted" role="status">
      Desired: {sceneName(status.desired_scene_id)} · last applied: {sceneName(status.last_applied_scene_id)}
      {#if status.override_until}
        · manual override until {new Date(status.override_until).toLocaleTimeString()}
        <button class="button small" onclick={clearOverride}>Resume automation now</button>
      {/if}
    </p>
  {/if}

  <h3>Schedules</h3>
  {#each settings.schedules as trigger, i (trigger.id || i)}
    <fieldset>
      <legend>Schedule {i + 1}</legend>
      <div class="row">
        <label class="row">
          <input type="checkbox" bind:checked={trigger.enabled} onchange={save} /> Enabled
        </label>
        <label>
          Scene
          <select bind:value={trigger.scene_id} onchange={save}>
            {#each scenes as scene, i (`${scene.id}-${i}`)}<option value={scene.id}>{scene.name}</option>{/each}
          </select>
        </label>
        <label>From <input type="time" bind:value={trigger.start} onchange={save} /></label>
        <label>To <input type="time" bind:value={trigger.end} onchange={save} /></label>
        <button class="button small" onclick={() => { settings.schedules = settings.schedules.filter(t => t !== trigger); save(); }}>
          Delete
        </button>
      </div>
      <div class="row" role="group" aria-label="Days (none selected means every day)">
        {#each DAY_NAMES as name, day (day)}
          <label class="row">
            <input
              type="checkbox"
              checked={trigger.days.includes(day)}
              onchange={() => { toggleDay(trigger, day); save(); }}
            />
            {name}
          </label>
        {/each}
        <span class="muted">{trigger.days.length === 0 ? 'every day' : ''}</span>
      </div>
      <p class="muted">End before start wraps past midnight (e.g. 22:00–02:00 belongs to the start day).</p>
    </fieldset>
  {/each}
  <button class="button small" disabled={scenes.length === 0} onclick={addSchedule}>Add schedule</button>

  <h3>Foreground apps</h3>
  {#each settings.apps as trigger, i (trigger.id || i)}
    <fieldset>
      <legend>App {i + 1}</legend>
      <div class="row">
        <label class="row">
          <input type="checkbox" bind:checked={trigger.enabled} onchange={save} /> Enabled
        </label>
        <label>
          Scene
          <select bind:value={trigger.scene_id} onchange={save}>
            {#each scenes as scene, i (`${scene.id}-${i}`)}<option value={scene.id}>{scene.name}</option>{/each}
          </select>
        </label>
        <label>
          Process name
          <input type="text" placeholder="obs64.exe" bind:value={trigger.process_name} onchange={save} />
        </label>
        <label>
          Title contains (optional)
          <input type="text" bind:value={trigger.title_contains} onchange={save} />
        </label>
        <button class="button small" onclick={() => useCurrentApp(trigger)}>Use current app</button>
        <button class="button small" onclick={() => { settings.apps = settings.apps.filter(t => t !== trigger); save(); }}>
          Delete
        </button>
      </div>
    </fieldset>
  {/each}
  <button class="button small" disabled={scenes.length === 0} onclick={addApp}>Add app trigger</button>

  {#if scenes.length === 0}
    <p class="muted">Create a scene first (Scenes panel) — triggers switch between scenes.</p>
  {/if}
  {#if message}<p class="muted" role="status">{message}</p>{/if}
</div>

<style>
  .triggers-panel { display: flex; flex-direction: column; gap: 0.5rem; }
  .triggers-panel h3 { margin: 0.5rem 0 0; font-size: 0.9rem; }
  .row { display: flex; gap: 0.5rem; align-items: center; flex-wrap: wrap; }
  fieldset { border: 1px solid var(--border); border-radius: 6px; display: flex; flex-direction: column; gap: 0.4rem; }
</style>
