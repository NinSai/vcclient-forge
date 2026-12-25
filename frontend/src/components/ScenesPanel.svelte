<script lang="ts">
  import { onMount } from 'svelte';
  import { useUi } from '../lib/ui.svelte';
  import { useSession } from '../lib/session.svelte';

  const ui = useUi();
  const session = useSession();

  interface Scene { id: string; name: string; hotkey: string | null; obs_scene: string | null }
  interface ObsCfg { enabled: boolean; host: string; port: number; input_name: string | null;
    mute_on_stop: boolean; unmute_on_start: boolean; volume_db_on_start: number | null }
  interface ModelRow { id: string; name: string }

  let scenes = $state<Scene[]>([]);
  let conflicts = $state<{ hotkey: string; claimed_by: string[] }[]>([]);
  let hotkeyStatus = $state<{ available: boolean; reason: string | null; failed: { hotkey: string; error: string }[] } | null>(null);
  let bindings = $state<Record<string, string>>({});
  let obs = $state<ObsCfg | null>(null);
  let obsPassword = $state('');
  let hasPassword = $state(false);
  let newName = $state('');
  let newHotkey = $state('');
  let newObsScene = $state('');
  let capturing = $state<string | null>(null);
  let message = $state('');
  let models = $state<ModelRow[]>([]);
  let meta = $state<Record<string, { tags: string[]; favourite: boolean }>>({});
  let search = $state('');
  let favouritesOnly = $state(false);

  async function api(path: string, init?: RequestInit) {
    const res = await fetch(path, { headers: { 'content-type': 'application/json' }, ...init });
    if (!res.ok) throw new Error(String(res.status));
    return res.json();
  }

  async function refresh() {
    try {
      const data = await api('/api/domain/scenes');
      scenes = data.scenes ?? []; conflicts = data.conflicts ?? [];
      const hk = await api('/api/domain/hotkeys');
      hotkeyStatus = hk.status;
      bindings = Object.fromEntries((hk.bindings ?? []).map((b: { action: string; hotkey: string }) => [b.action, b.hotkey]));
      const o = await api('/api/domain/obs');
      obs = o.settings; hasPassword = o.has_password;
      const modelData = await api('/api/models');
      models = Array.isArray(modelData) ? modelData : (modelData?.models ?? []);
      meta = (await api('/api/domain/model-meta')) ?? {};
    } catch { message = ui.t('forge.domain_error'); }
  }

  function capture(event: KeyboardEvent, apply: (combo: string) => void) {
    event.preventDefault();
    if (['Control', 'Alt', 'Shift', 'Meta'].includes(event.key)) return;
    const parts: string[] = [];
    if (event.ctrlKey) parts.push('ctrl');
    if (event.altKey) parts.push('alt');
    if (event.shiftKey) parts.push('shift');
    if (event.metaKey) parts.push('win');
    parts.push(event.key === ' ' ? 'space' : event.key.toLowerCase());
    capturing = null;
    apply(parts.join('+'));
  }

  async function saveScene() {
    try {
      await api('/api/domain/scenes', { method: 'POST', body: JSON.stringify({
        name: newName || 'Scene', hotkey: newHotkey || null, obs_scene: newObsScene || null }) });
      newName = ''; newHotkey = ''; newObsScene = '';
      message = ui.t('forge.domain_saved'); await refresh();
    } catch { message = ui.t('forge.domain_error'); }
  }

  async function sceneAction(scene: Scene, action: 'apply' | 'duplicate' | 'delete') {
    try {
      if (action === 'delete') await api(`/api/domain/scenes/${scene.id}`, { method: 'DELETE' });
      else await api(`/api/domain/scenes/${scene.id}/${action}`, { method: 'POST' });
      if (action === 'apply') session.flush();
      await refresh();
    } catch { message = ui.t('forge.domain_error'); }
  }

  async function setSceneHotkey(scene: Scene, hotkey: string) {
    try {
      await api(`/api/domain/scenes/${scene.id}`, { method: 'PATCH', body: JSON.stringify({ hotkey: hotkey || null }) });
      await refresh();
    } catch { message = ui.t('forge.domain_error'); }
  }

  async function saveBindings() {
    try {
      const payload = Object.entries(bindings).filter(([, v]) => v).map(([action, hotkey]) => ({ action, hotkey }));
      const out = await api('/api/domain/hotkeys', { method: 'PUT', body: JSON.stringify(payload) });
      hotkeyStatus = out.status; message = ui.t('forge.domain_saved');
    } catch { message = ui.t('forge.domain_error'); }
  }

  async function saveObs() {
    if (!obs) return;
    try {
      const out = await api('/api/domain/obs', { method: 'PUT', body: JSON.stringify({
        settings: obs, ...(obsPassword ? { password: obsPassword } : {}) }) });
      hasPassword = out.has_password; obsPassword = ''; message = ui.t('forge.domain_saved');
    } catch { message = ui.t('forge.domain_error'); }
  }

  async function testObs() {
    try {
      const out = await api('/api/domain/obs/test', { method: 'POST' });
      message = out.ok ? ui.t('forge.obs_ok') : String(out.error ?? ui.t('forge.domain_error'));
    } catch { message = ui.t('forge.domain_error'); }
  }

  async function saveMeta(model: ModelRow, tags: string, favourite: boolean) {
    try {
      meta[model.id] = await api(`/api/domain/model-meta/${model.id}`, { method: 'PUT',
        body: JSON.stringify({ tags: tags.split(',').map(t => t.trim()).filter(Boolean), favourite }) });
    } catch { message = ui.t('forge.domain_error'); }
  }

  const visibleModels = $derived(models.filter(m => {
    const mMeta = meta[m.id];
    if (favouritesOnly && !mMeta?.favourite) return false;
    const q = search.trim().toLowerCase();
    return !q || m.name.toLowerCase().includes(q) || (mMeta?.tags ?? []).some(t => t.includes(q));
  }));

  onMount(refresh);
</script>

<div class="scenes-panel">
  <h3>{ui.t('forge.scenes')}</h3>
  {#each scenes as scene, i (`${scene.id}-${i}`)}
    <div class="row">
      <span class="grow">{scene.name}{#if scene.obs_scene} · OBS: {scene.obs_scene}{/if}</span>
      <button class="button small" onclick={() => sceneAction(scene, 'apply')}>{ui.t('forge.scene_apply')}</button>
      <button class="button small" onclick={() => sceneAction(scene, 'duplicate')}>{ui.t('forge.scene_duplicate')}</button>
      <button class="button small" onclick={() => sceneAction(scene, 'delete')}>{ui.t('forge.scene_delete')}</button>
      <button class="button small" title={ui.t('forge.hotkey_capture')}
        onkeydown={e => capturing === scene.id && capture(e, combo => setSceneHotkey(scene, combo))}
        onclick={() => (capturing = scene.id)}>
        {capturing === scene.id ? ui.t('forge.hotkey_capture') : (scene.hotkey ?? ui.t('forge.hotkey_none'))}
      </button>
      {#if scene.hotkey}<button class="button small" onclick={() => setSceneHotkey(scene, '')}>×</button>{/if}
    </div>
  {/each}
  <div class="row">
    <input placeholder={ui.t('forge.scene_name')} bind:value={newName} />
    <input placeholder={ui.t('forge.scene_obs')} bind:value={newObsScene} />
    <button class="button small" onkeydown={e => capturing === 'new' && capture(e, combo => (newHotkey = combo))}
      onclick={() => (capturing = 'new')}>
      {capturing === 'new' ? ui.t('forge.hotkey_capture') : (newHotkey || ui.t('forge.hotkey'))}
    </button>
    <button class="button small" onclick={saveScene}>{ui.t('forge.scene_save_current')}</button>
  </div>
  {#each conflicts as conflict}<p class="muted">⚠ {conflict.hotkey}: {conflict.claimed_by.join(', ')}</p>{/each}
  {#if hotkeyStatus && !hotkeyStatus.available}<p class="muted">{hotkeyStatus.reason}</p>{/if}
  {#each hotkeyStatus?.failed ?? [] as failed}<p class="muted">⚠ {failed.hotkey}: {failed.error}</p>{/each}

  <h3>{ui.t('forge.hotkeys_actions')}</h3>
  {#each [['toggle_conversion', 'forge.hotkey_toggle'], ['toggle_passthrough', 'forge.hotkey_passthrough'],
           ['next_voice', 'forge.hotkey_next'], ['prev_voice', 'forge.hotkey_prev']] as [action, label]}
    <div class="row">
      <span class="grow">{ui.t(label)}</span>
      <button class="button small" onkeydown={e => capturing === action && capture(e, combo => { bindings[action] = combo; saveBindings(); })}
        onclick={() => (capturing = action)}>
        {capturing === action ? ui.t('forge.hotkey_capture') : (bindings[action] ?? ui.t('forge.hotkey_none'))}
      </button>
      {#if bindings[action]}<button class="button small" onclick={() => { bindings[action] = ''; saveBindings(); }}>×</button>{/if}
    </div>
  {/each}

  {#if obs}
    <h3>{ui.t('forge.obs')}</h3>
    <label><input type="checkbox" bind:checked={obs.enabled} onchange={saveObs} /> {ui.t('forge.obs_enabled')}</label>
    <div class="row">
      <input placeholder={ui.t('forge.obs_host')} bind:value={obs.host} onchange={saveObs} />
      <input type="number" placeholder={ui.t('forge.obs_port')} bind:value={obs.port} onchange={saveObs} />
      <input type="password" placeholder={`${ui.t('forge.obs_password')}${hasPassword ? ' ✓' : ''}`}
        bind:value={obsPassword} onchange={saveObs} />
    </div>
    <div class="row">
      <input placeholder={ui.t('forge.obs_input')} bind:value={obs.input_name} onchange={saveObs} />
      <button class="button small" onclick={testObs}>{ui.t('forge.obs_test')}</button>
    </div>
    <label><input type="checkbox" bind:checked={obs.unmute_on_start} onchange={saveObs} /> {ui.t('forge.obs_unmute_start')}</label>
    <label><input type="checkbox" bind:checked={obs.mute_on_stop} onchange={saveObs} /> {ui.t('forge.obs_mute_stop')}</label>
  {/if}

  <h3>{ui.t('forge.library')}</h3>
  <div class="row">
    <input class="grow" placeholder={ui.t('forge.library_search')} bind:value={search} />
    <label><input type="checkbox" bind:checked={favouritesOnly} /> {ui.t('forge.library_favourites')}</label>
  </div>
  {#each visibleModels as model, i (`${model.id}-${i}`)}
    <div class="row">
      <button class="button small" aria-label="favourite"
        onclick={() => saveMeta(model, (meta[model.id]?.tags ?? []).join(','), !meta[model.id]?.favourite)}>
        {meta[model.id]?.favourite ? '★' : '☆'}
      </button>
      <span class="grow">{model.name}</span>
      <input placeholder={ui.t('forge.library_tags')} value={(meta[model.id]?.tags ?? []).join(', ')}
        onchange={e => saveMeta(model, e.currentTarget.value, meta[model.id]?.favourite ?? false)} />
    </div>
  {/each}
  {#if message}<p class="muted" role="status">{message}</p>{/if}
</div>

<style>
  .scenes-panel { display: flex; flex-direction: column; gap: 0.5rem; }
  .scenes-panel h3 { margin: 0.4rem 0 0; font-size: 0.95rem; }
  .row { display: flex; gap: 0.5rem; align-items: center; flex-wrap: wrap; }
  .grow { flex: 1; }
</style>
