<script lang="ts">
  import { onMount } from 'svelte';
  import { useUi } from '../lib/ui.svelte';

  const ui = useUi();

  interface Language { code: string; name: string }
  interface Provider { id: string; name: string; implemented: boolean; privacy: string; cost: string }
  interface Settings {
    enabled: boolean; provider: string; source_language: string; target_language: string;
    tts_voice: string; stt_model: string; translate_model: string; tts_model: string; autoplay: boolean;
  }

  let settings = $state<Settings | null>(null);
  let hasKey = $state(false);
  let providers = $state<Provider[]>([]);
  let languages = $state<Language[]>([]);
  let voices = $state<string[]>([]);
  let privacy = $state('');
  let cost = $state('');
  let latencyNote = $state('');
  let keyInput = $state('');
  let message = $state('');
  let recording = $state(false);
  let busy = $state(false);
  let transcript = $state('');
  let translation = $state('');
  let detected = $state('');
  let stageErrors = $state<Record<string, string>>({});
  let audioUrl = $state('');
  let audioEl = $state<HTMLAudioElement | null>(null);
  let recorder: MediaRecorder | null = null;
  let chunks: Blob[] = [];

  async function api(path: string, init?: RequestInit) {
    const res = await fetch(path, init);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data?.message || String(res.status));
    return data;
  }

  function apply(data: Record<string, unknown>) {
    if (data?.settings) settings = data.settings as Settings;
    hasKey = data?.has_key === true;
    if (Array.isArray(data?.providers)) providers = data.providers as Provider[];
    if (Array.isArray(data?.languages)) languages = data.languages as Language[];
    if (Array.isArray(data?.tts_voices)) voices = data.tts_voices as string[];
    if (typeof data?.privacy === 'string') privacy = data.privacy;
    if (typeof data?.cost === 'string') cost = data.cost;
    const lat = data?.latency_estimate as Record<string, unknown> | undefined;
    if (typeof lat?.note === 'string') latencyNote = lat.note;
  }

  async function refresh() {
    try { apply(await api('/api/domain/translation')); }
    catch { message = ui.t('forge.domain_error'); }
  }

  async function saveSettings() {
    if (!settings) return;
    try { apply(await api('/api/domain/translation/settings', {
      method: 'PUT', headers: { 'content-type': 'application/json' }, body: JSON.stringify(settings),
    })); } catch { message = ui.t('forge.domain_error'); }
  }

  async function saveKey() {
    if (!keyInput.trim()) return;
    try {
      // Write-only: the key is sent once, stored server-side, never shown again.
      const data = await api('/api/domain/translation/key', {
        method: 'PUT', headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ api_key: keyInput.trim() }),
      });
      hasKey = data?.has_key === true;
      keyInput = '';
      message = 'API key saved. It is stored on this PC and never displayed again.';
    } catch { message = ui.t('forge.domain_error'); }
  }

  async function clearKey() {
    try {
      const data = await api('/api/domain/translation/key', { method: 'DELETE' });
      hasKey = data?.has_key === true;
      message = 'API key removed.';
    } catch { message = ui.t('forge.domain_error'); }
  }

  // Decode whatever MediaRecorder produced and re-encode as 16 kHz mono WAV,
  // which is what the transcription endpoint accepts.
  async function blobToWav(blob: Blob): Promise<Blob> {
    const ctx = new AudioContext();
    try {
      const decoded = await ctx.decodeAudioData(await blob.arrayBuffer());
      const rate = 16000;
      const frames = Math.max(1, Math.round(decoded.duration * rate));
      const offline = new OfflineAudioContext(1, frames, rate);
      const source = offline.createBufferSource();
      source.buffer = decoded;
      source.connect(offline.destination);
      source.start();
      const rendered = await offline.startRendering();
      const samples = rendered.getChannelData(0);
      const buffer = new ArrayBuffer(44 + samples.length * 2);
      const view = new DataView(buffer);
      const writeStr = (off: number, s: string) => { for (let i = 0; i < s.length; i++) view.setUint8(off + i, s.charCodeAt(i)); };
      writeStr(0, 'RIFF'); view.setUint32(4, 36 + samples.length * 2, true); writeStr(8, 'WAVE');
      writeStr(12, 'fmt '); view.setUint32(16, 16, true); view.setUint16(20, 1, true);
      view.setUint16(22, 1, true); view.setUint32(24, rate, true); view.setUint32(28, rate * 2, true);
      view.setUint16(32, 2, true); view.setUint16(34, 16, true);
      writeStr(36, 'data'); view.setUint32(40, samples.length * 2, true);
      for (let i = 0; i < samples.length; i++) {
        const s = Math.max(-1, Math.min(1, samples[i]));
        view.setInt16(44 + i * 2, s < 0 ? s * 0x8000 : s * 0x7fff, true);
      }
      return new Blob([buffer], { type: 'audio/wav' });
    } finally { await ctx.close(); }
  }

  async function sendUtterance(wav: Blob) {
    if (!settings) return;
    busy = true; message = 'Transcribing, translating, speaking…'; stageErrors = {};
    try {
      const form = new FormData();
      form.append('audio_file', wav, 'utterance.wav');
      form.append('source_language', settings.source_language);
      form.append('target_language', settings.target_language);
      form.append('tts_voice', settings.tts_voice);
      const data = await api('/api/domain/translation/translate', { method: 'POST', body: form });
      transcript = data.transcript ?? '';
      translation = data.translation ?? '';
      detected = data.detected_language ?? '';
      stageErrors = data.stage_errors ?? {};
      if (audioUrl) URL.revokeObjectURL(audioUrl);
      audioUrl = '';
      if (data.audio_base64) {
        const bytes = Uint8Array.from(atob(data.audio_base64), (c) => c.charCodeAt(0));
        audioUrl = URL.createObjectURL(new Blob([bytes], { type: data.audio_media_type || 'audio/wav' }));
        message = '';
        if (settings.autoplay) queueMicrotask(() => audioEl?.play().catch(() => {}));
      } else {
        // Transcript/translation stay usable even when a later stage failed.
        message = 'No audio returned — transcript and translation above are still usable.';
      }
    } catch (err) {
      message = err instanceof Error ? err.message : ui.t('forge.domain_error');
    } finally { busy = false; }
  }

  async function startRecording() {
    if (recording || busy || !settings?.enabled) return;
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      chunks = [];
      recorder = new MediaRecorder(stream);
      recorder.ondataavailable = (e) => { if (e.data.size) chunks.push(e.data); };
      recorder.onstop = async () => {
        stream.getTracks().forEach((t) => t.stop());
        recording = false;
        if (chunks.length) await sendUtterance(await blobToWav(new Blob(chunks, { type: recorder?.mimeType })));
      };
      recorder.start();
      recording = true;
      message = 'Listening… release to translate.';
    } catch { message = 'Microphone access was denied or is unavailable.'; }
  }

  function stopRecording() {
    if (recorder && recorder.state !== 'inactive') recorder.stop();
  }

  async function onUpload(event: Event) {
    const input = event.currentTarget as HTMLInputElement;
    const file = input.files?.[0];
    input.value = '';
    if (file) await sendUtterance(file);
  }

  onMount(refresh);
</script>

<div class="translation-panel">
  <h4>Live translation voice</h4>
  <p class="muted">
    Hold the button, speak one sentence in your language, release — the
    selected output voice speaks it in the target language. {latencyNote}
    Output plays here in the browser with the provider voice; it is not
    routed through your RVC model.
  </p>

  {#if settings}
    <label class="row">
      <input type="checkbox" bind:checked={settings.enabled} onchange={saveSettings} />
      Enable translation voice (off by default; nothing is sent while off)
    </label>

    <label class="row">Provider
      <select bind:value={settings.provider} onchange={saveSettings}>
        {#each providers as p, i (`${p.id}-${i}`)}
          <option value={p.id} disabled={!p.implemented}>{p.name}</option>
        {/each}
      </select>
    </label>

    <div class="row">
      <label>I speak
        <select bind:value={settings.source_language} onchange={saveSettings}>
          {#each languages as lang, i (`${lang.code}-${i}`)}<option value={lang.code}>{lang.name}</option>{/each}
        </select>
      </label>
      <label>Output language
        <select bind:value={settings.target_language} onchange={saveSettings}>
          {#each languages.filter((l) => l.code !== 'auto') as lang, i (`${lang.code}-${i}`)}
            <option value={lang.code}>{lang.name}</option>
          {/each}
        </select>
      </label>
      <label>Output voice
        <select bind:value={settings.tts_voice} onchange={saveSettings}>
          {#each voices as voice, i (`${voice}-${i}`)}<option value={voice}>{voice}</option>{/each}
        </select>
      </label>
      <label class="row">
        <input type="checkbox" bind:checked={settings.autoplay} onchange={saveSettings} /> Autoplay
      </label>
    </div>

    <div class="row">
      <label>API key
        <input type="password" bind:value={keyInput} autocomplete="off"
          placeholder={hasKey ? 'Saved — enter a new key to replace it' : 'Paste your provider API key'} />
      </label>
      <button type="button" onclick={saveKey} disabled={!keyInput.trim()}>Save key</button>
      {#if hasKey}<button type="button" onclick={clearKey}>Remove key</button>{/if}
      <span class="muted">{hasKey ? 'Key saved on this PC (write-only, never shown).' : 'No key saved yet.'}</span>
    </div>

    <p class="note" role="note"><strong>Privacy:</strong> {privacy}</p>
    <p class="note" role="note"><strong>Cost:</strong> {cost}</p>

    <div class="row">
      <button type="button" class="ptt" class:recording disabled={!settings.enabled || !hasKey || busy}
        onpointerdown={startRecording} onpointerup={stopRecording} onpointerleave={stopRecording}>
        {recording ? 'Release to translate' : busy ? 'Working…' : 'Hold to speak'}
      </button>
      <label class="upload">or upload a WAV
        <input type="file" accept="audio/wav,audio/*" onchange={onUpload} disabled={!settings.enabled || !hasKey || busy} />
      </label>
    </div>
    {#if settings.enabled && !hasKey}<p class="muted">Save an API key to use push-to-talk.</p>{/if}

    {#if transcript}
      <div class="result">
        <p><strong>You said{detected ? ` (${detected})` : ''}:</strong> {transcript}</p>
        {#if translation}<p><strong>Translation:</strong> {translation}</p>{/if}
        {#each Object.entries(stageErrors) as [stage, error] (stage)}
          <p class="error">{stage} failed: {error}</p>
        {/each}
        {#if audioUrl}<audio bind:this={audioEl} controls src={audioUrl}></audio>{/if}
      </div>
    {/if}
  {/if}
  {#if message}<p class="muted" role="status">{message}</p>{/if}
</div>

<style>
  .translation-panel { display: flex; flex-direction: column; gap: 0.5rem; }
  .translation-panel h4 { margin: 0.25rem 0 0; font-size: 0.95rem; }
  .row { display: flex; gap: 0.5rem; align-items: center; flex-wrap: wrap; }
  .muted { margin: 0; opacity: 0.8; font-size: 0.85rem; }
  .note { margin: 0; font-size: 0.85rem; }
  .ptt { padding: 0.6rem 1.2rem; touch-action: none; user-select: none; }
  .ptt.recording { outline: 2px solid currentColor; }
  .result p { margin: 0.25rem 0; }
  .error { color: var(--hatch-widget-accent, inherit); }
  input[type='password'] { min-width: 16rem; }
</style>
