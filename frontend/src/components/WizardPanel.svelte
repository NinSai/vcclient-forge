<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import VbCablePanel from './VbCablePanel.svelte';

  // First-run setup wizard. Mount directly (not inside a collapsed LazyPanel)
  // so it can auto-open when the backend reports needs_wizard; when setup is
  // done/skipped it collapses to a one-line "run again" row. All API data is
  // shape-guarded: an empty/missing backend response renders a retry note,
  // never a crash. Strings are plain English for now (parent may i18n them).
  let { autoOpen = true }: { autoOpen?: boolean } = $props();

  type Device = { index: number; name: string; host_api: string; virtual_mic_kind: string | null };
  type Preset = { id: string; label: string; description: string; instructions: string[] };

  const STEPS = ['welcome', 'devices', 'test', 'voice', 'routing', 'finish'] as const;
  type Step = (typeof STEPS)[number];

  let loaded = $state(false);
  let loadError = $state('');
  let open = $state(false);
  let step = $state<Step>('welcome');
  let needsWizard = $state(false);
  let completed = $state(false);
  let modelCount = $state(0);
  let inputs = $state<Device[]>([]);
  let outputs = $state<Device[]>([]);
  let presets = $state<Preset[]>([]);
  let cable = $state<Device | null>(null);
  let deviceWarning = $state('');

  let inputIndex = $state(-1);
  let monitorIndex = $state(-1);
  let listening = $state<'headphones' | 'speakers' | 'unknown'>('unknown');
  let echoAck = $state(false);
  let routingPreset = $state<string | null>(null);
  let message = $state('');
  let busy = $state(false);

  // Browser mic test (level meter + record/playback). Note: this uses the
  // browser's microphone, which may differ from the Server Mode device; the
  // server meter websocket only carries levels during conversion.
  let micError = $state('');
  let micLevel = $state(0);
  let micActive = $state(false);
  let recording = $state(false);
  let playbackUrl = $state('');
  let stream: MediaStream | null = null;
  let audioCtx: AudioContext | null = null;
  let raf = 0;
  let recorder: MediaRecorder | null = null;
  let recordTimer: ReturnType<typeof setTimeout> | undefined;

  const rec = (v: unknown): Record<string, unknown> =>
    v && typeof v === 'object' && !Array.isArray(v) ? (v as Record<string, unknown>) : {};
  const arr = (v: unknown): unknown[] => (Array.isArray(v) ? v : []);
  const num = (v: unknown, fallback = -1): number =>
    typeof v === 'number' && Number.isFinite(v) ? v : fallback;
  const str = (v: unknown): string => (typeof v === 'string' ? v : '');

  function toDevice(v: unknown): Device | null {
    const d = rec(v);
    if (typeof d.index !== 'number') return null;
    return {
      index: d.index,
      name: str(d.name) || `Device ${d.index}`,
      host_api: str(d.host_api),
      virtual_mic_kind: typeof d.virtual_mic_kind === 'string' ? d.virtual_mic_kind : null,
    };
  }

  async function api(path: string, init?: RequestInit): Promise<Record<string, unknown>> {
    const res = await fetch(path, { headers: { 'content-type': 'application/json' }, ...init });
    const body: unknown = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(str(rec(body).message) || `Request failed (${res.status})`);
    return rec(body);
  }

  async function refresh() {
    try {
      const data = await api('/api/domain/wizard');
      needsWizard = data.needs_wizard === true;
      completed = rec(data.state).completed === true;
      modelCount = num(data.model_count, 0);
      const devices = rec(data.devices);
      inputs = arr(devices.inputs).map(toDevice).filter((d): d is Device => d !== null);
      outputs = arr(devices.outputs).map(toDevice).filter((d): d is Device => d !== null);
      presets = arr(data.presets).map((p) => {
        const r = rec(p);
        return {
          id: str(r.id), label: str(r.label) || str(r.id), description: str(r.description),
          instructions: arr(r.instructions).filter((i): i is string => typeof i === 'string'),
        };
      }).filter((p) => p.id);
      cable = toDevice(data.virtual_cable);
      deviceWarning = str(data.device_warning);
      const current = rec(data.current);
      if (inputIndex < 0) inputIndex = num(current.input_device_index);
      if (monitorIndex < 0) monitorIndex = num(current.monitor_device_index);
      loadError = '';
      if (autoOpen && needsWizard) open = true;
    } catch (error) {
      loadError = error instanceof Error ? error.message : String(error);
    } finally {
      loaded = true;
    }
  }

  const monitorDevice = $derived(outputs.find((d) => d.index === monitorIndex) ?? null);
  const speakerRisk = $derived(
    listening === 'speakers' ||
      (listening === 'unknown' && /speaker|realtek|hdmi|display|soundbar/i.test(monitorDevice?.name ?? '')),
  );
  const stepIndex = $derived(STEPS.indexOf(step));

  function choices() {
    return {
      input_device_index: inputIndex,
      monitor_device_index: monitorIndex,
      listening,
      echo_warning_acknowledged: echoAck,
      routing_preset: routingPreset,
    };
  }

  async function go(next: Step) {
    step = next;
    message = '';
    if (next !== 'devices' && next !== 'test') stopMic();
    try {
      await api('/api/domain/wizard/progress', {
        method: 'POST', body: JSON.stringify({ step: next, choices: choices() }),
      });
    } catch { /* progress persistence is best-effort */ }
  }

  async function skip() {
    busy = true;
    try {
      await api('/api/domain/wizard/skip', { method: 'POST' });
      needsWizard = false; open = false; stopMic();
    } catch (error) {
      message = error instanceof Error ? error.message : String(error);
    } finally { busy = false; }
  }

  async function finish() {
    busy = true;
    try {
      const out = await api('/api/domain/wizard/complete', {
        method: 'POST', body: JSON.stringify({ choices: choices() }),
      });
      completed = true; needsWizard = false; open = false; stopMic();
      message = out.restart_required === true
        ? 'Setup saved. Restart conversion for device changes to take effect.'
        : 'Setup saved.';
    } catch (error) {
      message = error instanceof Error ? error.message : String(error);
    } finally { busy = false; }
  }

  async function startMic() {
    micError = '';
    try {
      if (!navigator.mediaDevices?.getUserMedia) throw new Error('Microphone access is not available here.');
      stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: false, noiseSuppression: false, autoGainControl: false },
      });
      audioCtx = new AudioContext();
      const analyser = audioCtx.createAnalyser();
      analyser.fftSize = 2048;
      audioCtx.createMediaStreamSource(stream).connect(analyser);
      const buf = new Float32Array(analyser.fftSize);
      const tick = () => {
        analyser.getFloatTimeDomainData(buf);
        let sum = 0;
        for (const v of buf) sum += v * v;
        const rms = Math.sqrt(sum / buf.length);
        micLevel = Math.max(0, Math.min(1, (20 * Math.log10(rms || 1e-6) + 60) / 60));
        raf = requestAnimationFrame(tick);
      };
      tick();
      micActive = true;
    } catch (error) {
      micError = `Could not open the microphone: ${error instanceof Error ? error.message : String(error)}`;
      stopMic();
    }
  }

  function stopMic() {
    cancelAnimationFrame(raf);
    clearTimeout(recordTimer);
    if (recorder && recorder.state !== 'inactive') recorder.stop();
    recorder = null; recording = false; micActive = false; micLevel = 0;
    stream?.getTracks().forEach((t) => t.stop());
    stream = null;
    void audioCtx?.close().catch(() => {});
    audioCtx = null;
  }

  function recordPhrase() {
    if (!stream || typeof MediaRecorder === 'undefined') {
      micError = 'Recording is not available here; enable the mic test first.';
      return;
    }
    const chunks: Blob[] = [];
    recorder = new MediaRecorder(stream);
    recorder.ondataavailable = (e) => { if (e.data.size) chunks.push(e.data); };
    recorder.onstop = () => {
      recording = false;
      if (playbackUrl) URL.revokeObjectURL(playbackUrl);
      playbackUrl = chunks.length ? URL.createObjectURL(new Blob(chunks, { type: recorder?.mimeType })) : '';
    };
    recorder.start();
    recording = true;
    recordTimer = setTimeout(() => { if (recorder?.state === 'recording') recorder.stop(); }, 6000);
  }

  function openVoiceBrowser() {
    window.dispatchEvent(new CustomEvent('vcclient:open-voice-browser'));
    message = 'Open the “Browse voices” panel below to search and install a voice, or add a sample model from the model library above.';
  }

  onMount(refresh);
  onDestroy(() => {
    stopMic();
    if (playbackUrl) URL.revokeObjectURL(playbackUrl);
  });
</script>

{#if !loaded}
  <p class="muted">Checking first-run setup…</p>
{:else if loadError && !open}
  <p class="muted" role="status">Setup wizard unavailable: {loadError} <button class="button small" onclick={refresh}>Retry</button></p>
{:else if !open}
  <div class="row">
    <span class="muted">{completed ? 'Setup wizard completed.' : 'First-run setup wizard'}</span>
    <button class="button small" onclick={() => { open = true; step = 'welcome'; }}>Run setup wizard</button>
    {#if message}<span class="muted" role="status">{message}</span>{/if}
  </div>
{:else}
  <section class="wizard" aria-label="Setup wizard">
    <div class="row">
      <h3>Setup wizard</h3>
      <span class="muted">Step {stepIndex + 1} of {STEPS.length}</span>
      <span class="grow"></span>
      <button class="button small" disabled={busy} onclick={skip}>Skip setup</button>
    </div>
    <progress value={stepIndex + 1} max={STEPS.length}></progress>
    {#if deviceWarning}<p class="warn" role="alert">{deviceWarning}</p>{/if}

    {#if step === 'welcome'}
      <p>Welcome to VCClient Forge. This short wizard picks your microphone and
        headphones, checks your levels, helps install a first voice, and routes
        the converted voice into Discord, OBS, VRChat or another app.</p>
      <p class="muted">You can skip at any time and re-run this from the same place.</p>
    {:else if step === 'devices'}
      <label>Microphone
        <select bind:value={inputIndex}>
          <option value={-1}>System default</option>
          {#each inputs as d, i (`${d.index}-${i}`)}<option value={d.index}>{d.name}{d.host_api ? ` (${d.host_api})` : ''}</option>{/each}
        </select>
      </label>
      {#if inputs.length === 0}<p class="muted">No input devices reported by the backend yet — system default will be used.</p>{/if}
      <label>Monitor (where you hear yourself)
        <select bind:value={monitorIndex}>
          <option value={-1}>System default</option>
          {#each outputs as d, i (`${d.index}-${i}`)}
            <option value={d.index}>{d.name}{d.virtual_mic_kind ? ' — virtual cable (not for monitoring)' : ''}</option>
          {/each}
        </select>
      </label>
      <fieldset>
        <legend>I listen on…</legend>
        <label><input type="radio" bind:group={listening} value="headphones" /> Headphones / headset</label>
        <label><input type="radio" bind:group={listening} value="speakers" /> Speakers</label>
        <label><input type="radio" bind:group={listening} value="unknown" /> Not sure</label>
      </fieldset>
      {#if speakerRisk}
        <p class="warn" role="alert">⚠ Monitoring on speakers feeds the converted voice back into
          your microphone (echo/feedback) and other people may hear themselves.
          Headphones are strongly recommended.</p>
        <label><input type="checkbox" bind:checked={echoAck} /> I understand — continue with speakers</label>
      {/if}
      <div class="row">
        {#if micActive}
          <button class="button small" onclick={stopMic}>Stop mic test</button>
        {:else}
          <button class="button small" onclick={startMic}>Test microphone level</button>
        {/if}
        <div class="meter" aria-label="Microphone level"><div style="width: {Math.round(micLevel * 100)}%"></div></div>
      </div>
      <p class="muted">Speak normally: the bar should move into the middle, not stay pinned at the right.
        (Browser mic check — in Server Mode the conversion device is the one selected above.)</p>
      {#if micError}<p class="warn" role="alert">{micError}</p>{/if}
    {:else if step === 'test'}
      <p>Record a test phrase and play it back through your headphones to confirm
        the mic and listening device work before conversion.</p>
      <p class="muted">Try: “The quick brown fox jumps over the lazy dog.”</p>
      <div class="row">
        {#if !micActive}<button class="button small" onclick={startMic}>Enable microphone</button>{/if}
        <button class="button small" disabled={!micActive || recording} onclick={recordPhrase}>
          {recording ? 'Recording… (max 6 s)' : 'Record test phrase'}
        </button>
        <div class="meter" aria-label="Microphone level"><div style="width: {Math.round(micLevel * 100)}%"></div></div>
      </div>
      {#if playbackUrl}<audio controls src={playbackUrl}></audio>{/if}
      {#if micError}<p class="warn" role="alert">{micError}</p>{/if}
    {:else if step === 'voice'}
      {#if modelCount > 0}
        <p>You already have {modelCount} voice model{modelCount === 1 ? '' : 's'} installed.
          You can add more any time from Browse voices.</p>
      {:else}
        <p>No voice models are installed yet — conversion needs at least one.</p>
      {/if}
      <div class="row">
        <button class="button small" onclick={openVoiceBrowser}>Browse voices…</button>
        <button class="button small" onclick={refresh}>Re-check installed voices</button>
      </div>
      <p class="muted">Install a voice in the “Browse voices” panel below (or add a sample
        model from the model library), then re-check. Only use voices you have rights to.</p>
    {:else if step === 'routing'}
      <p>Where will the converted voice go? This sets the output to your virtual
        cable and tunes chunk size / sample rate for that app.</p>
      {#if cable}
        <p class="muted">Detected virtual cable: <strong>{cable.name}</strong></p>
      {:else}
        <p class="warn" role="alert">No virtual audio cable detected — without one, other apps
          cannot hear the converted voice as a microphone. Set it up now, or finish setup
          and apply routing later.</p>
        <VbCablePanel compact onConfigured={refresh} />
      {/if}
      <div class="cards">
        {#each presets as preset, i (`${preset.id}-${i}`)}
          <button class="card" class:selected={routingPreset === preset.id} disabled={!cable}
            onclick={() => (routingPreset = routingPreset === preset.id ? null : preset.id)}>
            <strong>{preset.label}</strong><span>{preset.description}</span>
          </button>
        {/each}
      </div>
      {#if routingPreset}
        {@const chosen = presets.find((p) => p.id === routingPreset)}
        {#if chosen}<ol>{#each chosen.instructions as line}<li>{line}</li>{/each}</ol>{/if}
      {/if}
    {:else if step === 'finish'}
      <p>Ready. Finishing saves your microphone/monitor choices{routingPreset ? ' and applies the routing preset (undo is available in the routing panel)' : ''}.</p>
      <ul>
        <li>Microphone: {inputs.find((d) => d.index === inputIndex)?.name ?? 'System default'}</li>
        <li>Monitor: {monitorDevice?.name ?? 'System default'} ({listening})</li>
        <li>Voices installed: {modelCount}</li>
        <li>Routing: {presets.find((p) => p.id === routingPreset)?.label ?? 'Not set'}</li>
      </ul>
    {/if}

    {#if message}<p class="muted" role="status">{message}</p>{/if}
    <div class="row">
      <button class="button small" disabled={stepIndex === 0 || busy}
        onclick={() => go(STEPS[stepIndex - 1])}>Back</button>
      <span class="grow"></span>
      {#if step === 'finish'}
        <button class="button small action-primary" disabled={busy} onclick={finish}>Finish setup</button>
      {:else}
        <button class="button small action-primary" disabled={busy || (step === 'devices' && speakerRisk && listening === 'speakers' && !echoAck)}
          onclick={() => go(STEPS[stepIndex + 1])}>Next</button>
      {/if}
    </div>
  </section>
{/if}

<style>
  .wizard { display: flex; flex-direction: column; gap: 0.6rem; border: 1px solid var(--border);
    border-radius: 8px; padding: 0.9rem; background: var(--surface); color: var(--text); }
  .wizard h3 { margin: 0; font-size: 1rem; }
  .wizard progress { width: 100%; accent-color: var(--accent); }
  .wizard label { display: flex; flex-direction: column; gap: 0.25rem; }
  .wizard fieldset label { flex-direction: row; align-items: center; gap: 0.4rem; }
  .row { display: flex; gap: 0.5rem; align-items: center; flex-wrap: wrap; }
  .grow { flex: 1; }
  .muted { color: var(--muted); font-size: 0.85rem; }
  .warn { color: var(--danger); font-size: 0.88rem; }
  .meter { flex: 1; min-width: 120px; height: 12px; border: 1px solid var(--border);
    border-radius: 6px; overflow: hidden; background: var(--surface-soft); }
  .meter > div { height: 100%; background: var(--accent); transition: width 60ms linear; }
  .cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 0.5rem; }
  .card { display: flex; flex-direction: column; gap: 0.25rem; text-align: left; padding: 0.6rem;
    border: 1px solid var(--border); border-radius: 8px; background: var(--surface); color: var(--text); }
  .card.selected { border-color: var(--accent); background: var(--accent-soft); }
  .card span { color: var(--muted); font-size: 0.8rem; }
</style>
