<script lang="ts">
  import { onMount } from 'svelte';
  import { useUi } from '../lib/ui.svelte';

  const ui = useUi();

  interface Result { status: string; delay_ms: number | null; correlation: number | null;
    peak_db: number; echo_suspected: boolean; notes: string[] }
  interface Comparison { measured_ms: number; budget_avg_ms: number; budget_worst_ms: number;
    delta_vs_avg_ms: number; verdict: string; note: string }
  interface HistoryEntry { measured_at: string; delay_ms: number; mode: string; probe_kind: string }

  let instructions = $state<string[]>([]);
  let history = $state<HistoryEntry[]>([]);
  let kind = $state<'chirp' | 'clicks'>('chirp');
  let mode = $state('unknown');
  let sampleRate = $state(48000);
  let result = $state<Result | null>(null);
  let comparison = $state<Comparison | null>(null);
  let busy = $state(false);
  let message = $state('');

  async function api(path: string, init?: RequestInit) {
    const res = await fetch(path, init);
    if (!res.ok) throw new Error(String(res.status));
    return res.json();
  }

  async function refresh() {
    try {
      const data = await api('/api/domain/loopback/instructions');
      instructions = Array.isArray(data?.instructions) ? data.instructions.filter((s: unknown) => typeof s === 'string') : [];
      const h = await api('/api/domain/loopback/history');
      history = Array.isArray(h?.history)
        ? h.history.filter((e: HistoryEntry) => typeof e?.delay_ms === 'number') : [];
    } catch { message = ui.t('forge.domain_error'); }
  }

  async function fetchProbe(): Promise<Blob> {
    const res = await fetch('/api/domain/loopback/probe', {
      method: 'POST', headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ sample_rate: sampleRate, kind }),
    });
    if (!res.ok) throw new Error(String(res.status));
    return res.blob();
  }

  async function downloadProbe() {
    try {
      const blob = await fetchProbe();
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = `loopback-probe-${kind}.wav`;
      a.click();
      URL.revokeObjectURL(a.href);
    } catch { message = ui.t('forge.domain_error'); }
  }

  function encodeWav(samples: Float32Array, rate: number): Blob {
    const buffer = new ArrayBuffer(44 + samples.length * 2);
    const view = new DataView(buffer);
    const writeStr = (off: number, s: string) => { for (let i = 0; i < s.length; i++) view.setUint8(off + i, s.charCodeAt(i)); };
    writeStr(0, 'RIFF'); view.setUint32(4, 36 + samples.length * 2, true); writeStr(8, 'WAVEfmt ');
    view.setUint32(16, 16, true); view.setUint16(20, 1, true); view.setUint16(22, 1, true);
    view.setUint32(24, rate, true); view.setUint32(28, rate * 2, true);
    view.setUint16(32, 2, true); view.setUint16(34, 16, true); writeStr(36, 'data');
    view.setUint32(40, samples.length * 2, true);
    for (let i = 0; i < samples.length; i++) {
      view.setInt16(44 + i * 2, Math.max(-1, Math.min(1, samples[i])) * 32767, true);
    }
    return new Blob([buffer], { type: 'audio/wav' });
  }

  async function analyze(blob: Blob) {
    const body = new FormData();
    body.append('audio_file', blob, 'capture.wav');
    body.append('probe_kind', kind);
    body.append('probe_sample_rate', String(sampleRate));
    body.append('mode', mode);
    const data = await api('/api/domain/loopback/analyze', { method: 'POST', body });
    result = data?.result && typeof data.result.status === 'string'
      ? { notes: [], ...data.result } : null;
    comparison = data?.comparison && typeof data.comparison.measured_ms === 'number' ? data.comparison : null;
    await refresh();
  }

  async function guidedMeasure() {
    busy = true; message = ''; result = null; comparison = null;
    let stream: MediaStream | null = null;
    try {
      // Raw capture: browser echo cancellation / noise suppression would
      // distort or erase the probe.
      stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: false, noiseSuppression: false, autoGainControl: false },
      });
      const probeBlob = await fetchProbe();
      const recorder = new MediaRecorder(stream);
      const chunks: Blob[] = [];
      recorder.ondataavailable = e => chunks.push(e.data);
      const stopped = new Promise<void>(resolve => { recorder.onstop = () => resolve(); });
      recorder.start();
      message = 'Recording… playing probe. Keep the loopback path connected.';
      const audio = new Audio(URL.createObjectURL(probeBlob));
      await audio.play();
      await new Promise(resolve => setTimeout(resolve, 3000));
      recorder.stop();
      await stopped;
      const recorded = new Blob(chunks, { type: recorder.mimeType });
      const ctx = new AudioContext({ sampleRate });
      const decoded = await ctx.decodeAudioData(await recorded.arrayBuffer());
      await ctx.close();
      await analyze(encodeWav(decoded.getChannelData(0), sampleRate));
      message = '';
    } catch (error) {
      message = `Measurement failed: ${error instanceof Error ? error.message : String(error)}. `
        + 'Check microphone permission and loopback routing, or upload a capture WAV instead.';
    } finally {
      stream?.getTracks().forEach(track => track.stop());
      busy = false;
    }
  }

  async function uploadCapture(event: Event) {
    const file = (event.currentTarget as HTMLInputElement).files?.[0];
    if (!file) return;
    busy = true;
    try { await analyze(file); message = ''; }
    catch { message = ui.t('forge.domain_error'); }
    finally { busy = false; }
  }

  async function clearHistory() {
    try { await api('/api/domain/loopback/history', { method: 'DELETE' }); history = []; }
    catch { message = ui.t('forge.domain_error'); }
  }

  onMount(refresh);
</script>

<div class="loopback-panel">
  <h4>Loopback latency measurement</h4>
  <p class="muted">
    Plays a probe out and records it back through your loopback path
    (cable, virtual cable, or speaker→mic), then measures the real delay.
    Without a loopback path this honestly reports “no signal”.
  </p>
  {#if instructions.length}
    <details>
      <summary>Setup instructions</summary>
      <ol>{#each instructions as step}<li>{step}</li>{/each}</ol>
    </details>
  {/if}
  <div class="row">
    <label>Probe
      <select bind:value={kind}><option value="chirp">Chirp</option><option value="clicks">Clicks</option></select>
    </label>
    <label>Rate
      <select bind:value={sampleRate}>
        <option value={48000}>48 kHz</option><option value={44100}>44.1 kHz</option><option value={16000}>16 kHz</option>
      </select>
    </label>
    <label>Path
      <select bind:value={mode}>
        <option value="unknown">Unknown</option><option value="cable">Cable loopback</option>
        <option value="virtual">Virtual cable</option><option value="acoustic">Speaker → mic</option>
      </select>
    </label>
  </div>
  <div class="row">
    <button class="button small" disabled={busy} onclick={guidedMeasure}>
      {busy ? 'Measuring…' : 'Record + play probe'}
    </button>
    <button class="button small" disabled={busy} onclick={downloadProbe}>Download probe WAV</button>
    <label>Upload capture <input type="file" accept="audio/wav,.wav" disabled={busy} onchange={uploadCapture} /></label>
  </div>
  {#if result}
    {#if typeof result.delay_ms === 'number'}
      <p><strong>Measured delay: {result.delay_ms.toFixed(1)} ms</strong>
        · correlation {result.correlation ?? '—'} · peak {result.peak_db} dB
        {#if result.echo_suspected}· echo/acoustic path suspected{/if}</p>
    {:else}
      <p role="alert">No delay measured ({result.status}).</p>
    {/if}
    {#each result.notes as note}<p class="muted">{note}</p>{/each}
  {/if}
  {#if comparison}
    <p class="muted">
      Budget estimate: avg {comparison.budget_avg_ms.toFixed(0)} ms / worst {comparison.budget_worst_ms.toFixed(0)} ms
      · delta vs avg {comparison.delta_vs_avg_ms.toFixed(0)} ms · {comparison.verdict}. {comparison.note}
    </p>
  {/if}
  {#if history.length}
    <h4>History</h4>
    {#each history.slice(-10).reverse() as entry}
      <p class="muted">{entry.measured_at} — {entry.delay_ms.toFixed(1)} ms ({entry.mode}, {entry.probe_kind})</p>
    {/each}
    <button class="button small" onclick={clearHistory}>Clear history</button>
  {/if}
  {#if message}<p class="muted" role="status">{message}</p>{/if}
</div>

<style>
  .loopback-panel { display: flex; flex-direction: column; gap: 0.5rem; }
  .loopback-panel h4 { margin: 0.25rem 0 0; font-size: 0.95rem; }
  .row { display: flex; gap: 0.75rem; align-items: center; flex-wrap: wrap; }
</style>
