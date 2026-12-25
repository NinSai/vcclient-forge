<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import { provideUi, useUi } from '../lib/ui.svelte';
  import LevelMeters from './LevelMeters.svelte';
  import { websocketUrl } from '../lib/api';

  // Quick-switch mini overlay. Labels are literal English for now (same as
  // TransmitPanel); parent may move them into ui.svelte.ts i18n on integrate.
  //
  // Mounting (no SPA router in this app — views are ?view= query params,
  // see main.ts LogWindow precedent):
  //   main.ts:  import MiniPanel from './components/MiniPanel.svelte';
  //             const view = new URLSearchParams(location.search).get('view');
  //             mount(view === 'log' ? LogWindow : view === 'mini' ? MiniPanel : App, ...)
  //   opener:   window.open(`${location.pathname}?view=mini`, 'vcclient-forge-mini',
  //               'popup,width=360,height=520')
  // It also works nested as a LazyPanel in Controls.svelte. A /mini path
  // route would need the backend static handler to serve index.html there;
  // ?view=mini needs no backend change.
  const ui = useUi() ?? provideUi();
  void ui;

  interface Scene { id: string; name: string }
  interface TransmitStatus {
    settings: { mode: 'off' | 'ptt' | 'vad' };
    transmitting: boolean;
    muted: boolean;
    reason: string;
    session_running: boolean;
    fault: string | null;
  }

  let scenes = $state<Scene[]>([]);
  let voiceName = $state('');
  let castCurrent = $state<{ label: string; color?: string; icon_text?: string } | null>(null);
  let sessionStatus = $state('');
  let transmit = $state<TransmitStatus | null>(null);
  let levels = $state<{ input: number; output: number } | null>(null);
  let message = $state('');
  let applying = $state('');
  let holding = $state(false);
  let heading = $state<HTMLElement | null>(null);

  let pollTimer: ReturnType<typeof setInterval> | null = null;
  let holdTimer: ReturnType<typeof setInterval> | null = null;
  let meterTimer: ReturnType<typeof setTimeout> | null = null;
  let socket: WebSocket | null = null;
  let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  let destroyed = false;

  async function api(path: string, init?: RequestInit) {
    const res = await fetch(path, { headers: { 'content-type': 'application/json' }, ...init });
    if (!res.ok) throw new Error(String(res.status));
    return res.json();
  }

  async function refresh() {
    try {
      const [sceneData, session, models, tx, cast] = await Promise.all([
        api('/api/domain/scenes'),
        api('/api/session'),
        api('/api/models').catch(() => []),
        api('/api/domain/transmit').catch(() => null),
        api('/api/domain/cast/current').catch(() => null),
      ]);
      scenes = sceneData.scenes ?? [];
      sessionStatus = session.status ?? '';
      const modelId = session.snapshot?.model_id ?? '';
      const model = (Array.isArray(models) ? models : []).find((m: { id: string }) => m.id === modelId);
      voiceName = model?.name ?? modelId;
      if (tx) transmit = tx;
      castCurrent = cast?.current ?? null;
      message = '';
    } catch {
      message = 'Could not reach the backend.';
    }
  }

  async function applyScene(scene: Scene) {
    if (applying) return;
    applying = scene.id;
    try {
      await api(`/api/domain/scenes/${scene.id}/apply`, { method: 'POST' });
      message = `Scene applied: ${scene.name}`;
      await refresh();
    } catch {
      message = `Could not apply scene: ${scene.name}`;
    } finally {
      applying = '';
    }
  }

  async function sendHold(held: boolean) {
    try {
      transmit = await api('/api/domain/transmit/hold', { method: 'POST', body: JSON.stringify({ held }) });
    } catch { /* backend watchdog opens the gate if heartbeats stop */ }
  }

  function startHold() {
    if (holding) return;
    holding = true;
    sendHold(true);
    holdTimer = setInterval(() => sendHold(true), 500);
  }

  function endHold() {
    if (!holding) return;
    holding = false;
    if (holdTimer) clearInterval(holdTimer);
    holdTimer = null;
    sendHold(false);
  }

  async function release() {
    endHold();
    try {
      transmit = await api('/api/domain/transmit/release', { method: 'POST' });
      message = 'Transmit gate released.';
    } catch {
      message = 'Could not release the transmit gate.';
    }
  }

  // Level meter: push-only /api/ws/status frames. They only flow while
  // conversion runs and realtime output status is enabled in settings, so
  // "no signal" is an honest state, not an error.
  function connectMeter() {
    if (destroyed) return;
    socket = new WebSocket(websocketUrl('/api/ws/status'));
    socket.onmessage = event => {
      if (typeof event.data !== 'string' || event.data.length > 4096) return;
      try {
        const parsed = JSON.parse(event.data);
        if (parsed?.type !== 'realtime_output_status') return;
        const { inputRms, outputRms } = parsed.data ?? {};
        if (typeof inputRms === 'number' && typeof outputRms === 'number') {
          levels = { input: inputRms, output: outputRms };
          if (meterTimer) clearTimeout(meterTimer);
          meterTimer = setTimeout(() => (levels = null), 1500);
        }
      } catch { /* ignore malformed frames */ }
    };
    socket.onclose = () => {
      socket = null;
      levels = null;
      if (!destroyed) reconnectTimer = setTimeout(connectMeter, 2000);
    };
    socket.onerror = () => socket?.close();
  }

  function isTyping(event: KeyboardEvent): boolean {
    const target = event.target as HTMLElement | null;
    return !!target && ['INPUT', 'SELECT', 'TEXTAREA'].includes(target.tagName);
  }

  function onKeydown(event: KeyboardEvent) {
    if (event.metaKey || event.ctrlKey || event.altKey || isTyping(event)) return;
    if (event.key >= '1' && event.key <= '9') {
      const scene = scenes[Number(event.key) - 1];
      if (scene) {
        event.preventDefault();
        applyScene(scene);
      }
    } else if (event.key.toLowerCase() === 'p' && !event.repeat) {
      event.preventDefault();
      startHold();
    } else if (event.key.toLowerCase() === 'u') {
      event.preventDefault();
      release();
    } else if (event.key.toLowerCase() === 'r') {
      event.preventDefault();
      refresh();
    }
  }

  function onKeyup(event: KeyboardEvent) {
    if (event.key.toLowerCase() === 'p') endHold();
  }


  onMount(() => {
    refresh();
    pollTimer = setInterval(refresh, 2000);
    connectMeter();
    window.addEventListener('keydown', onKeydown);
    window.addEventListener('keyup', onKeyup);
    // Standalone popup: take focus so shortcuts work immediately. Nested
    // in the main window, never steal focus.
    if (new URLSearchParams(location.search).get('view') === 'mini') heading?.focus();
  });

  onDestroy(() => {
    destroyed = true;
    if (pollTimer) clearInterval(pollTimer);
    if (meterTimer) clearTimeout(meterTimer);
    if (reconnectTimer) clearTimeout(reconnectTimer);
    endHold();
    socket?.close();
    window.removeEventListener('keydown', onKeydown);
    window.removeEventListener('keyup', onKeyup);
  });
</script>

<section class="mini" aria-label="Quick switch">
  <h2 bind:this={heading} tabindex="-1">Quick switch</h2>

  {#if castCurrent}
    <p class="voice" role="status"><span style={`color: ${castCurrent.color ?? 'inherit'}`}>{castCurrent.icon_text ?? ''} {castCurrent.label}</span></p>
  {/if}
  <p class="voice" role="status">
    {#if sessionStatus === 'running' || sessionStatus === 'starting'}
      <strong>{voiceName || 'Voice'}</strong>
      <span class="muted">· {sessionStatus}</span>
    {:else}
      <strong>Conversion stopped</strong>
    {/if}
  </p>

  <LevelMeters {levels} compact emptyText="no meter signal (needs conversion running + realtime output status on)" />

  <div class="row" role="status" aria-label={transmit ? (transmit.transmitting ? 'Transmitting' : 'Muted') : 'Transmit state unknown'}>
    <span class="indicator" class:on={transmit?.transmitting}></span>
    <strong>{transmit ? (transmit.transmitting ? 'Transmitting' : 'Muted') : '…'}</strong>
    {#if transmit}
      <span class="muted">{transmit.settings.mode === 'off' ? 'transmit gate off' : `${transmit.settings.mode} · ${transmit.reason}`}</span>
    {/if}
  </div>
  {#if transmit?.fault}<p class="muted" role="alert">⚠ {transmit.fault}</p>{/if}

  {#if transmit && transmit.settings.mode === 'ptt'}
    <button
      class="button hold"
      class:held={holding}
      aria-pressed={holding}
      aria-keyshortcuts="p"
      onpointerdown={e => { e.preventDefault(); (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId); startHold(); }}
      onpointerup={endHold}
      onpointercancel={endHold}
      onlostpointercapture={endHold}
      onkeydown={e => { if ((e.key === ' ' || e.key === 'Enter') && !e.repeat) { e.preventDefault(); startHold(); } }}
      onkeyup={e => { if (e.key === ' ' || e.key === 'Enter') endHold(); }}
      oncontextmenu={e => e.preventDefault()}
    >
      {holding ? 'Transmitting — release to mute' : 'Hold to talk (P)'}
    </button>
  {/if}
  {#if transmit && transmit.settings.mode !== 'off'}
    <button class="button" aria-keyshortcuts="u" onclick={release}>Release / unmute now (U)</button>
  {/if}

  <h3>Scenes</h3>
  {#if scenes.length === 0}
    <p class="muted">No scenes yet — create one in the Scenes panel.</p>
  {:else}
    <div class="scene-grid" role="group" aria-label="Apply scene">
      {#each scenes as scene, i (`${scene.id}-${i}`)}
        <button
          class="button"
          disabled={applying !== ''}
          aria-keyshortcuts={i < 9 ? String(i + 1) : undefined}
          onclick={() => applyScene(scene)}
        >
          {applying === scene.id ? 'Applying…' : scene.name}
          {#if i < 9}<span class="muted">({i + 1})</span>{/if}
        </button>
      {/each}
    </div>
  {/if}

  {#if message}<p class="muted" role="status" aria-live="polite">{message}</p>{/if}
  <p class="muted shortcuts">Shortcuts: 1–9 scene · P hold to talk · U unmute · R refresh</p>
</section>

<style>
  .mini { display: flex; flex-direction: column; gap: 0.6rem; padding: 1rem; max-width: 26rem; }
  .mini h2 { margin: 0; font-size: 1.05rem; }
  .mini h2:focus-visible { outline: 3px solid var(--accent); outline-offset: 3px; }
  .mini h3 { margin: 0.4rem 0 0; font-size: 0.9rem; }
  .voice { margin: 0; }
  .row { display: flex; gap: 0.5rem; align-items: center; flex-wrap: wrap; }
  .indicator { width: 0.8rem; height: 0.8rem; border-radius: 50%; background: var(--muted, #888); flex: none; }
  .indicator.on { background: #2e9e4f; box-shadow: 0 0 6px #2e9e4f; }
  .hold { touch-action: none; user-select: none; padding: 0.8rem; }
  .hold.held { outline: 2px solid #2e9e4f; }
  .scene-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(8rem, 1fr)); gap: 0.4rem; }
  .shortcuts { font-size: 0.78rem; }
</style>
