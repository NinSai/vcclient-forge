<script lang="ts">
  import { onMount } from 'svelte';

  // One-click OBS stream setup. Mount inside a LazyPanel: nothing is fetched
  // (and OBS is never contacted) until the panel is first opened. Preview is
  // a dry-run; Apply backs up the current OBS scenes/inputs to a JSON file
  // first, then creates/reuses the namespaced "VCClient Forge ..." scene and
  // sources (converted voice unmuted, raw mic muted). Undo removes only
  // those sources. All API data is shape-guarded; OBS being closed renders
  // instructions, never a crash, and conversion is never affected.
  type Action = { action: string; target: string; status: string; detail: string };

  let loaded = $state(false);
  let busy = $state(false);
  let message = $state('');
  let error = $state('');
  let connected = $state<boolean | null>(null);
  let cableMic = $state('');
  let obsHost = $state('127.0.0.1');
  let obsPort = $state(4455);
  let lastBackup = $state('');

  let sceneName = $state('VCClient Forge Stream');
  let includeMic = $state(true);
  let includeCaptions = $state(false);
  let captionText = $state('');
  let includeNameplate = $state(false);
  let nameplateText = $state('');
  let switchToScene = $state(false);
  let muteOtherMics = $state(false);

  let actions = $state<Action[]>([]);
  let warnings = $state<string[]>([]);
  let previewed = $state(false);

  const rec = (v: unknown): Record<string, unknown> =>
    v && typeof v === 'object' && !Array.isArray(v) ? (v as Record<string, unknown>) : {};
  const arr = (v: unknown): unknown[] => (Array.isArray(v) ? v : []);
  const str = (v: unknown): string => (typeof v === 'string' ? v : '');

  function toActions(v: unknown): Action[] {
    return arr(v).map((a) => {
      const r = rec(a);
      return { action: str(r.action), target: str(r.target), status: str(r.status), detail: str(r.detail) };
    }).filter((a) => a.action || a.target);
  }

  async function api(path: string, init?: RequestInit): Promise<Record<string, unknown>> {
    const res = await fetch(path, { headers: { 'content-type': 'application/json' }, ...init });
    const body: unknown = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(str(rec(body).message) || `Request failed (${res.status})`);
    return rec(body);
  }

  function options() {
    return {
      scene_name: sceneName.trim() || 'VCClient Forge Stream',
      include_mic_source: includeMic,
      include_captions: includeCaptions,
      caption_text: captionText,
      include_nameplate: includeNameplate,
      nameplate_text: nameplateText,
      switch_to_scene: switchToScene,
      mute_other_mic_inputs: muteOtherMics,
    };
  }

  async function refresh(probe = false) {
    try {
      const data = await api(`/api/domain/stream-setup/status${probe ? '?probe=true' : ''}`);
      const obs = rec(data.obs);
      obsHost = str(obs.host) || obsHost;
      obsPort = typeof obs.port === 'number' ? obs.port : obsPort;
      cableMic = str(data.cable_mic_name);
      lastBackup = str(data.last_backup_path);
      if (typeof data.connected === 'boolean') connected = data.connected;
      if (str(data.connection_error)) error = str(data.connection_error);
      else if (probe) error = '';
    } catch (e) {
      error = e instanceof Error ? e.message : String(e);
    } finally {
      loaded = true;
    }
  }

  async function run(kind: 'preview' | 'apply' | 'undo') {
    busy = true;
    message = '';
    error = '';
    try {
      const path = `/api/domain/stream-setup/${kind}`;
      const body = kind === 'undo' ? { scene_name: options().scene_name } : { options: options() };
      const out = await api(path, { method: 'POST', body: JSON.stringify(body) });
      connected = true;
      warnings = arr(out.warnings).filter((w): w is string => typeof w === 'string');
      if (kind === 'preview') {
        actions = toActions(out.actions);
        previewed = true;
        message = 'Dry-run only — nothing in OBS was changed. Review, then Apply.';
      } else if (kind === 'apply') {
        actions = toActions(out.results);
        lastBackup = str(out.backup_path) || lastBackup;
        message = `Stream scene ready in OBS. Backup of the previous setup: ${lastBackup}`;
      } else {
        actions = toActions(out.results);
        previewed = false;
        message = out.scene_removed === true
          ? 'Removed the VCClient Forge sources and scene from OBS.'
          : 'Removed the VCClient Forge sources from OBS (scene kept if it holds your own sources).';
      }
    } catch (e) {
      connected = false;
      error = e instanceof Error ? e.message : String(e);
    } finally {
      busy = false;
    }
  }

  onMount(() => refresh(false));
</script>

<section class="panel" aria-label="OBS stream setup">
  <p class="muted">
    Creates an OBS scene with your converted voice (via {cableMic || 'the virtual cable output'}),
    your raw microphone muted so it never doubles, and optional caption/nameplate text.
    A backup of your current OBS scenes is saved first; re-running never duplicates sources,
    and Undo removes only the “VCClient Forge …” sources.
  </p>
  <p class="muted">
    Requires OBS Studio running with Tools → WebSocket Server Settings enabled
    ({obsHost}:{obsPort}, set in the Scenes / OBS panel).
    {#if connected === true}<strong>OBS connected.</strong>
    {:else if connected === false}<strong>OBS not reachable.</strong>{/if}
  </p>

  <label>Scene name
    <input bind:value={sceneName} disabled={busy} />
  </label>
  <label><input type="checkbox" bind:checked={includeMic} disabled={busy} />
    Add raw microphone source (created muted)</label>
  <label><input type="checkbox" bind:checked={includeCaptions} disabled={busy} />
    Add captions text source</label>
  {#if includeCaptions}
    <label>Caption text <input bind:value={captionText} disabled={busy} placeholder="Captions" /></label>
  {/if}
  <label><input type="checkbox" bind:checked={includeNameplate} disabled={busy} />
    Add nameplate text source</label>
  {#if includeNameplate}
    <label>Nameplate text <input bind:value={nameplateText} disabled={busy} placeholder="Your name" /></label>
  {/if}
  <label><input type="checkbox" bind:checked={muteOtherMics} disabled={busy} />
    Also mute my other OBS microphone inputs (Undo restores them)</label>
  <label><input type="checkbox" bind:checked={switchToScene} disabled={busy} />
    Switch OBS to this scene after setup</label>

  <div class="row">
    <button class="button small" disabled={busy || !loaded} onclick={() => refresh(true)}>Check OBS</button>
    <button class="button small" disabled={busy} onclick={() => run('preview')}>Preview (dry-run)</button>
    <button class="button small action-primary" disabled={busy} onclick={() => run('apply')}>
      {previewed ? 'Apply setup' : 'Set up stream scene'}
    </button>
    <button class="button small" disabled={busy} onclick={() => run('undo')}>Undo / remove</button>
  </div>

  {#if error}<p class="warn" role="alert">{error}</p>{/if}
  {#each warnings as warning}<p class="warn" role="alert">{warning}</p>{/each}
  {#if message}<p class="muted" role="status">{message}</p>{/if}
  {#if lastBackup && !message}<p class="muted">Last OBS backup: {lastBackup}</p>{/if}

  {#if actions.length}
    <ul class="actions">
      {#each actions as a}
        <li>
          <span class="status" data-status={a.status}>{a.status.replaceAll('_', ' ')}</span>
          <strong>{a.target}</strong>
          {#if a.detail}<span class="muted">— {a.detail}</span>{/if}
        </li>
      {/each}
    </ul>
  {/if}
</section>

<style>
  .panel { display: flex; flex-direction: column; gap: 0.55rem; color: var(--text); }
  .panel label { display: flex; flex-direction: column; gap: 0.25rem; }
  .panel label:has(> input[type='checkbox']) { flex-direction: row; align-items: center; gap: 0.4rem; }
  .row { display: flex; gap: 0.5rem; align-items: center; flex-wrap: wrap; }
  .muted { color: var(--muted); font-size: 0.85rem; margin: 0; }
  .warn { color: var(--danger); font-size: 0.88rem; margin: 0; }
  .actions { margin: 0; padding-left: 1.1rem; display: flex; flex-direction: column; gap: 0.3rem; }
  .status { font-size: 0.75rem; text-transform: uppercase; letter-spacing: 0.03em;
    border: 1px solid var(--border); border-radius: 999px; padding: 0.05rem 0.45rem; margin-right: 0.35rem; }
  .status[data-status='will_create'], .status[data-status='will_update'] { border-color: var(--accent); }
  .status[data-status='skipped'] { color: var(--danger); border-color: var(--danger); }
</style>
