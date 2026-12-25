<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import { useUi } from '../lib/ui.svelte';

  // Push-to-talk / VAD transmit gate. Labels are literal English for now;
  // parent may move them into ui.svelte.ts i18n (forge.* keys) on integrate.
  const ui = useUi();

  interface TransmitSettings {
    mode: 'off' | 'ptt' | 'vad';
    ptt_hotkey: string | null;
    vad_threshold_db: number;
    vad_hangover_ms: number;
    fade_ms: number;
  }
  interface TransmitStatus {
    settings: TransmitSettings;
    transmitting: boolean;
    muted: boolean;
    reason: string;
    session_running: boolean;
    hotkey_available: boolean;
    last_level_db: number | null;
    fault: string | null;
  }

  let status = $state<TransmitStatus | null>(null);
  let settings = $state<TransmitSettings>({
    mode: 'off', ptt_hotkey: null, vad_threshold_db: -45, vad_hangover_ms: 300, fade_ms: 10,
  });
  let capturing = $state(false);
  let holding = $state(false);
  let message = $state('');
  let pollTimer: ReturnType<typeof setInterval> | null = null;
  let holdTimer: ReturnType<typeof setInterval> | null = null;

  async function api(path: string, init?: RequestInit) {
    const res = await fetch(path, { headers: { 'content-type': 'application/json' }, ...init });
    if (!res.ok) throw new Error(String(res.status));
    return res.json();
  }

  async function refresh() {
    try {
      status = await api('/api/domain/transmit');
      if (status && !capturing) settings = { ...status.settings };
    } catch { message = ui.t('forge.domain_error'); }
  }

  async function save() {
    try {
      status = await api('/api/domain/transmit', {
        method: 'PUT',
        body: JSON.stringify({ ...settings, ptt_hotkey: settings.ptt_hotkey || null }),
      });
      message = ui.t('forge.domain_saved');
    } catch { message = ui.t('forge.domain_error'); await refresh(); }
  }

  function capture(event: KeyboardEvent) {
    event.preventDefault();
    if (['Control', 'Alt', 'Shift', 'Meta'].includes(event.key)) return;
    const parts: string[] = [];
    if (event.ctrlKey) parts.push('ctrl');
    if (event.altKey) parts.push('alt');
    if (event.shiftKey) parts.push('shift');
    if (event.metaKey) parts.push('win');
    parts.push(event.key === ' ' ? 'space' : event.key.toLowerCase());
    capturing = false;
    settings.ptt_hotkey = parts.join('+');
    save();
  }

  async function sendHold(held: boolean) {
    try { status = await api('/api/domain/transmit/hold', { method: 'POST', body: JSON.stringify({ held }) }); }
    catch { /* watchdog opens the gate if heartbeats stop */ }
  }

  function startHold(event: PointerEvent) {
    event.preventDefault();
    (event.currentTarget as HTMLElement).setPointerCapture(event.pointerId);
    holding = true;
    sendHold(true);
    // Heartbeat: backend watchdog releases after 2 s without one, so a
    // crashed tab can never leave the gate held (or stuck) either way.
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
    try { status = await api('/api/domain/transmit/release', { method: 'POST' }); }
    catch { message = ui.t('forge.domain_error'); }
  }

  onMount(() => {
    refresh();
    pollTimer = setInterval(refresh, 500);
  });
  onDestroy(() => {
    if (pollTimer) clearInterval(pollTimer);
    endHold();
  });
</script>

<div class="transmit-panel">
  <div class="row">
    <span
      class="indicator"
      class:on={status?.transmitting}
      role="status"
      aria-label={status?.transmitting ? 'Transmitting' : 'Muted'}
    ></span>
    <strong>{status ? (status.transmitting ? 'Transmitting' : 'Muted') : '…'}</strong>
    {#if status}<span class="muted">{status.reason}{status.session_running ? '' : ' · conversion stopped'}</span>{/if}
    {#if status?.last_level_db !== null && status?.last_level_db !== undefined}
      <span class="muted">input {status.last_level_db} dB</span>
    {/if}
  </div>
  {#if status?.fault}<p class="muted" role="alert">⚠ {status.fault}</p>{/if}

  <label>
    Mode
    <select bind:value={settings.mode} onchange={save}>
      <option value="off">Off (always transmit)</option>
      <option value="ptt">Push-to-talk</option>
      <option value="vad">Voice activity (VAD)</option>
    </select>
  </label>

  {#if settings.mode === 'ptt'}
    <div class="row">
      <span class="grow">Hold key</span>
      <button
        class="button small"
        onkeydown={e => capturing && capture(e)}
        onclick={() => (capturing = true)}
      >
        {capturing ? ui.t('forge.hotkey_capture') : (settings.ptt_hotkey ?? ui.t('forge.hotkey_none'))}
      </button>
      {#if settings.ptt_hotkey}
        <button class="button small" onclick={() => { settings.ptt_hotkey = null; save(); }}>×</button>
      {/if}
    </div>
    <p class="muted">
      The key is polled, not swallowed, so it also reaches the focused app — a bare
      function key (F9 etc.) works best.
      {#if status && !status.hotkey_available && settings.ptt_hotkey}
        Global key polling needs Windows; use the hold button here.
      {/if}
    </p>
    <button
      class="button hold"
      class:held={holding}
      onpointerdown={startHold}
      onpointerup={endHold}
      onpointercancel={endHold}
      onlostpointercapture={endHold}
      oncontextmenu={e => e.preventDefault()}
    >
      {holding ? 'Transmitting — release to mute' : 'Hold to talk'}
    </button>
  {/if}

  {#if settings.mode === 'vad'}
    <label>
      Threshold {settings.vad_threshold_db} dB
      <input type="range" min="-80" max="0" step="1" bind:value={settings.vad_threshold_db} onchange={save} />
    </label>
    <label>
      Hangover {settings.vad_hangover_ms} ms
      <input type="range" min="0" max="2000" step="50" bind:value={settings.vad_hangover_ms} onchange={save} />
    </label>
    <p class="muted">Level-based: opens above the threshold, closes after the hangover of silence.</p>
  {/if}

  {#if settings.mode !== 'off'}
    <div class="row">
      <button class="button small" onclick={release}>Release / unmute now</button>
    </div>
  {/if}
  {#if message}<p class="muted" role="status">{message}</p>{/if}
</div>

<style>
  .transmit-panel { display: flex; flex-direction: column; gap: 0.5rem; }
  .row { display: flex; gap: 0.5rem; align-items: center; flex-wrap: wrap; }
  .grow { flex: 1; }
  .indicator {
    width: 0.8rem; height: 0.8rem; border-radius: 50%;
    background: var(--muted, #888); flex: none;
  }
  .indicator.on { background: #2e9e4f; box-shadow: 0 0 6px #2e9e4f; }
  .hold { touch-action: none; user-select: none; padding: 0.8rem; }
  .hold.held { outline: 2px solid #2e9e4f; }
</style>
