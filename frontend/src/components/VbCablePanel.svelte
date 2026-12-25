<script lang="ts">
  import { onDestroy, onMount } from 'svelte';

  // One-click VB-CABLE setup. Detects an existing virtual cable; if missing,
  // downloads the official donationware package from vb-audio.com (backend
  // hash-verifies), launches its setup visibly (admin prompt expected),
  // polls for the device, then auto-configures routing + optional test tone.
  // Shape-guarded throughout; safe to embed in Routing/Wizard/Controls.
  let { compact = false, onConfigured }: { compact?: boolean; onConfigured?: () => void } = $props();

  type Detection = { installed: boolean; cable_mic_name: string; inputName: string; outputName: string };
  type Job = { state: string; progress: number | null; message: string; error: string };

  let loaded = $state(false);
  let windows = $state(true);
  let detection = $state<Detection>({ installed: false, cable_mic_name: 'CABLE Output', inputName: '', outputName: '' });
  let job = $state<Job>({ state: 'idle', progress: null, message: '', error: '' });
  let pending = $state(false);
  let acceptTerms = $state(false);
  let preset = $state('discord');
  let busy = $state(false);
  let message = $state('');
  let instructions = $state<string[]>([]);
  let verifyResult = $state('');
  let pollTimer: ReturnType<typeof setInterval> | undefined;

  const rec = (v: unknown): Record<string, unknown> =>
    v && typeof v === 'object' && !Array.isArray(v) ? (v as Record<string, unknown>) : {};
  const str = (v: unknown): string => (typeof v === 'string' ? v : '');
  const strArr = (v: unknown): string[] =>
    Array.isArray(v) ? v.filter((i): i is string => typeof i === 'string') : [];

  async function api(path: string, init?: RequestInit): Promise<Record<string, unknown>> {
    const res = await fetch(path, { headers: { 'content-type': 'application/json' }, ...init });
    const body: unknown = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(str(rec(body).message) || `Request failed (${res.status})`);
    return rec(body);
  }

  const waitingStates = ['downloading', 'installer_launched', 'waiting_for_device', 'reboot_required'];

  async function refresh(force = false) {
    try {
      const data = await api(`/api/domain/vbcable/status${force ? '?refresh=true' : ''}`);
      windows = data.platform_windows !== false;
      const d = rec(data.detection);
      detection = {
        installed: d.installed === true,
        cable_mic_name: str(d.cable_mic_name) || 'CABLE Output',
        inputName: str(rec(d.cable_input).name),
        outputName: str(rec(d.cable_output).name),
      };
      const j = rec(data.job);
      job = {
        state: str(j.state) || 'idle',
        progress: typeof j.progress === 'number' ? j.progress : null,
        message: str(j.message),
        error: str(rec(j.error).message),
      };
      pending = !!data.pending;
      loaded = true;
      if (waitingStates.includes(job.state) && !detection.installed) startPolling();
      else stopPolling();
    } catch (error) {
      message = error instanceof Error ? error.message : String(error);
      loaded = true;
    }
  }

  function startPolling() {
    if (pollTimer) return;
    pollTimer = setInterval(() => void refresh(), 3000);
  }
  function stopPolling() {
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = undefined;
  }

  async function install() {
    busy = true; message = ''; verifyResult = '';
    try {
      await api('/api/domain/vbcable/install', {
        method: 'POST', body: JSON.stringify({ accept_terms: acceptTerms }),
      });
      await refresh();
      startPolling();
    } catch (error) {
      message = error instanceof Error ? error.message : String(error);
    } finally { busy = false; }
  }

  async function cancel() {
    busy = true;
    try {
      await api('/api/domain/vbcable/cancel', { method: 'POST' });
      stopPolling();
      message = 'Setup cancelled. Nothing was changed.';
      await refresh();
    } catch (error) {
      message = error instanceof Error ? error.message : String(error);
    } finally { busy = false; }
  }

  async function configure() {
    busy = true; message = '';
    try {
      const out = await api('/api/domain/vbcable/configure', {
        method: 'POST', body: JSON.stringify({ preset }),
      });
      instructions = strArr(out.instructions);
      message = out.restart_required === true
        ? 'Routing configured. Restart conversion for it to take effect.'
        : 'Routing configured: converted voice now goes to the virtual cable.';
      onConfigured?.();
      await refresh();
    } catch (error) {
      message = error instanceof Error ? error.message : String(error);
    } finally { busy = false; }
  }

  async function verify() {
    busy = true; verifyResult = 'Playing test tone into the cable…';
    try {
      const out = await api('/api/domain/vbcable/verify', { method: 'POST' });
      verifyResult = str(out.message) || (out.verified === true ? 'Cable works.' : 'Tone not heard.');
    } catch (error) {
      verifyResult = error instanceof Error ? error.message : String(error);
    } finally { busy = false; }
  }

  onMount(() => void refresh());
  onDestroy(stopPolling);
</script>

<div class="vbcable">
  {#if !compact}<h3>Virtual audio cable (VB-CABLE)</h3>{/if}
  {#if !loaded}
    <p class="muted">Checking for a virtual cable…</p>
  {:else if detection.installed}
    <p class="ok">✓ Virtual cable detected: <strong>{detection.inputName || 'CABLE Input'}</strong>
      → apps pick <strong>{detection.cable_mic_name}</strong> as their microphone.</p>
    <div class="row">
      <label>Configure for
        <select bind:value={preset} disabled={busy}>
          <option value="discord">Discord</option>
          <option value="obs">OBS Studio</option>
          <option value="vrchat">VRChat</option>
          <option value="generic">Generic / other app</option>
        </select>
      </label>
      <button class="button small action-primary" disabled={busy} onclick={configure}>
        Auto-configure routing
      </button>
      <button class="button small" disabled={busy} onclick={verify}>Test cable (tone)</button>
      <button class="button small" disabled={busy} onclick={() => refresh(true)}>Re-detect</button>
    </div>
    {#if verifyResult}<p class="muted" role="status">{verifyResult}</p>{/if}
    {#if instructions.length}<ol>{#each instructions as line, i (`${i}-${line}`)}<li>{line}</li>{/each}</ol>{/if}
  {:else if !windows}
    <p class="muted">No virtual cable detected. On macOS, install VB-CABLE from
      <a href="https://vb-audio.com/Cable/" target="_blank" rel="noreferrer">vb-audio.com/Cable</a>, then Re-detect.</p>
    <button class="button small" disabled={busy} onclick={() => refresh(true)}>Re-detect</button>
  {:else}
    <p class="muted">
      Other apps (Discord, OBS, games) can only hear your converted voice if it arrives as a
      <strong>microphone</strong>. A virtual cable does that: VCClient sends audio into
      <strong>CABLE Input</strong>, and the app picks <strong>CABLE Output</strong> as its mic.
      VB-CABLE by VB-Audio is free donationware; this downloads it from vb-audio.com,
      verifies it, and opens its official setup — you approve the admin prompt and click
      <em>Install Driver</em>. A reboot is usually needed afterwards; setup resumes here automatically.
    </p>
    {#if pending && job.state === 'idle'}
      <p class="warn" role="alert">A VB-CABLE install was started earlier but the cable isn't detected yet.
        If setup finished, reboot Windows, then Re-detect.</p>
    {/if}
    {#if job.state === 'downloading'}
      <p class="muted" role="status">Downloading from vb-audio.com… {job.progress ?? ''}{job.progress !== null ? '%' : ''}</p>
      <progress max="100" value={job.progress ?? undefined}></progress>
    {:else if waitingStates.includes(job.state)}
      <p class="muted" role="status">{job.message || 'Waiting for the cable to appear…'}</p>
      <div class="row">
        <button class="button small" disabled={busy} onclick={() => refresh(true)}>Re-detect now</button>
        <button class="button small" disabled={busy} onclick={cancel}>Cancel setup</button>
      </div>
    {:else}
      <label class="terms">
        <input type="checkbox" bind:checked={acceptTerms} />
        I accept VB-Audio's donationware terms (free for end users; donations welcome at vb-audio.com)
      </label>
      <div class="row">
        <button class="button small action-primary" disabled={!acceptTerms || busy} onclick={install}>
          Download &amp; install VB-CABLE
        </button>
        <button class="button small" disabled={busy} onclick={() => refresh(true)}>Re-detect</button>
        <a class="muted" href="https://vb-audio.com/Cable/" target="_blank" rel="noreferrer">Manual download</a>
      </div>
    {/if}
    {#if job.error}<p class="warn" role="alert">{job.error}</p>{/if}
  {/if}
  {#if message}<p class="muted" role="status">{message}</p>{/if}
</div>

<style>
  .vbcable { display: flex; flex-direction: column; gap: 0.6rem; }
  .vbcable h3 { margin: 0.4rem 0 0; font-size: 0.95rem; }
  .row { display: flex; gap: 0.5rem; align-items: center; flex-wrap: wrap; }
  .muted { color: var(--muted); font-size: 0.85rem; }
  .ok { color: var(--text); font-size: 0.9rem; }
  .warn { color: var(--danger); font-size: 0.88rem; }
  .terms { display: flex; gap: 0.4rem; align-items: flex-start; font-size: 0.85rem; color: var(--muted); }
  progress { width: 100%; }
</style>
