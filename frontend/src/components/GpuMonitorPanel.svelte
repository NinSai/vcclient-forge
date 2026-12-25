<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import { useUi } from '../lib/ui.svelte';

  // GPU/VRAM monitor + auto-fallback notice + echo/feedback guard.
  // Labels are literal English for now; parent may move them into
  // ui.svelte.ts i18n (forge.* keys) on integrate. Polls once a second;
  // the server probes hardware at most once per its cache TTL (2 s).
  const ui = useUi();

  interface DeviceUsage {
    device_id: number; canonical_id: string; provider: string; name: string;
    active: boolean; available: boolean; source: string;
    total_bytes: number | null; used_bytes: number | null;
    used_percent: number | null; utilization_percent: number | null;
    warning: 'ok' | 'warn' | 'critical' | 'unknown';
    unavailable_reason: string | null;
  }
  interface FallbackNotice {
    action: string; notice: string; to_canonical_id: string | null;
  }
  interface Monitor {
    devices: DeviceUsage[];
    system_memory: {
      available: boolean; source: string; total_bytes: number | null;
      used_bytes: number | null; used_percent: number | null;
      process_rss_bytes: number | null; unavailable_reason: string | null;
    };
    warnings: string[];
    fallback_notice: FallbackNotice | null;
    settings: { auto_fallback_enabled: boolean; [key: string]: unknown };
  }
  interface GuardStatus {
    settings: {
      enabled: boolean; sensitivity: number; duck_gain_db: number;
      [key: string]: unknown;
    };
    state: 'ok' | 'ducking' | 'recovering';
    warning: boolean; gain_db: number; event_count: number;
    last_event: { reason: string; dominant_freq_hz: number } | null;
  }

  let monitor = $state<Monitor | null>(null);
  let guard = $state<GuardStatus | null>(null);
  let message = $state('');
  let timer: ReturnType<typeof setInterval> | undefined;

  async function api(path: string, init?: RequestInit) {
    const res = await fetch(path, { headers: { 'content-type': 'application/json' }, ...init });
    if (!res.ok) throw new Error(String(res.status));
    return res.json();
  }

  async function refresh() {
    try {
      const data = await api('/api/domain/gpu-feedback');
      if (Array.isArray(data?.monitor?.devices)) monitor = data.monitor;
      if (data?.feedback_guard?.settings) guard = data.feedback_guard;
    } catch { /* backend offline; keep last values */ }
  }

  async function saveGpuSettings() {
    if (!monitor) return;
    try {
      monitor.settings = await api('/api/domain/gpu-monitor/settings', {
        method: 'PUT', body: JSON.stringify(monitor.settings),
      });
      message = ui.t('forge.domain_saved');
    } catch { message = ui.t('forge.domain_error'); await refresh(); }
  }

  async function saveGuardSettings() {
    if (!guard) return;
    try {
      guard = await api('/api/domain/feedback-guard', {
        method: 'PUT', body: JSON.stringify(guard.settings),
      });
      message = ui.t('forge.domain_saved');
    } catch { message = ui.t('forge.domain_error'); await refresh(); }
  }

  async function dismissNotice() {
    try { await api('/api/domain/gpu-monitor/fallback-notice/dismiss', { method: 'POST' }); } catch { /* ignore */ }
    await refresh();
  }

  async function resetGuard() {
    try { guard = await api('/api/domain/feedback-guard/reset', { method: 'POST' }); } catch { /* ignore */ }
  }

  function gib(bytes: number | null): string {
    return bytes === null ? '?' : `${(bytes / 1024 ** 3).toFixed(1)} GiB`;
  }
  function barColor(warning: DeviceUsage['warning']): string {
    return warning === 'critical' ? '#d9534f' : warning === 'warn' ? '#e0a458' : '#4f8ff7';
  }

  onMount(() => {
    void refresh();
    timer = setInterval(refresh, 1000);
  });
  onDestroy(() => clearInterval(timer));
</script>

<div class="gpu-panel">
  {#if monitor?.fallback_notice}
    <p class="banner" role="alert">
      {monitor.fallback_notice.notice}
      <button class="button small" onclick={dismissNotice}>Dismiss</button>
    </p>
  {/if}
  {#if guard?.warning}
    <p class="banner" role="alert">
      Feedback guard {guard.state} ({guard.gain_db.toFixed(0)} dB)
      {#if guard.last_event}— {guard.last_event.reason} at {guard.last_event.dominant_freq_hz.toFixed(0)} Hz{/if}.
      Move the microphone away from the speakers or use headphones.
      <button class="button small" onclick={resetGuard}>Reset now</button>
    </p>
  {/if}

  {#if monitor}
    {#each monitor.devices as device, i (`${device.canonical_id}-${i}`)}
      <div class="device">
        <div class="device-head">
          <span>{device.name}{#if device.active} <strong>(selected)</strong>{/if}</span>
          {#if device.available && device.used_percent !== null}
            <span class="muted">
              {gib(device.used_bytes)} / {gib(device.total_bytes)} · {device.used_percent.toFixed(0)}%
              {#if device.utilization_percent !== null}· GPU {device.utilization_percent.toFixed(0)}%{/if}
              · {device.source}
            </span>
          {:else if device.total_bytes}
            <span class="muted">{gib(device.total_bytes)} total · live usage unavailable</span>
          {:else}
            <span class="muted">live usage unavailable</span>
          {/if}
        </div>
        {#if device.available && device.used_percent !== null}
          <div class="bar" role="img" aria-label={`${device.name} ${device.used_percent.toFixed(0)}% used`}>
            <span style:width={`${Math.min(100, device.used_percent)}%`}
              style:background={barColor(device.warning)}></span>
          </div>
        {:else}
          <div class="bar unavailable" aria-hidden="true"></div>
          {#if device.unavailable_reason}<p class="muted reason">{device.unavailable_reason}</p>{/if}
        {/if}
      </div>
    {/each}
    {#each monitor.warnings as warning}<p class="muted" role="status">{warning}</p>{/each}
    <p class="muted">
      System RAM: {#if monitor.system_memory.available}
        {gib(monitor.system_memory.used_bytes)} / {gib(monitor.system_memory.total_bytes)}
        ({monitor.system_memory.used_percent?.toFixed(0)}%, {monitor.system_memory.source})
      {:else}unavailable{/if}
      {#if monitor.system_memory.process_rss_bytes}
        · this app {gib(monitor.system_memory.process_rss_bytes)}
      {/if}
    </p>
    <label>
      <input type="checkbox" bind:checked={monitor.settings.auto_fallback_enabled}
        onchange={saveGpuSettings} />
      Auto-fallback on GPU out-of-memory / device failure (DirectML, then CPU).
      Off = warn and recommend only.
    </label>
  {:else}
    <p class="muted">—</p>
  {/if}

  {#if guard}
    <label>
      <input type="checkbox" bind:checked={guard.settings.enabled} onchange={saveGuardSettings} />
      Echo/feedback guard (auto-duck a howling speaker→mic loop)
    </label>
    {#if guard.settings.enabled}
      <label class="slider">Sensitivity
        <input type="range" min="0" max="1" step="0.05"
          bind:value={guard.settings.sensitivity} onchange={saveGuardSettings} />
        <span>{guard.settings.sensitivity.toFixed(2)}</span>
      </label>
      <label class="slider">Duck level
        <input type="range" min="-48" max="-6" step="1"
          bind:value={guard.settings.duck_gain_db} onchange={saveGuardSettings} />
        <span>{guard.settings.duck_gain_db.toFixed(0)} dB</span>
      </label>
      <p class="muted">
        State: {guard.state} · events this session: {guard.event_count}
      </p>
    {/if}
  {/if}
  {#if message}<p class="muted" role="status">{message}</p>{/if}
</div>

<style>
  .gpu-panel { display: flex; flex-direction: column; gap: 0.5rem; }
  .banner {
    margin: 0; padding: 0.5rem; border-radius: 6px;
    border: 1px solid #e0a458; display: flex; gap: 0.5rem;
    align-items: center; flex-wrap: wrap;
  }
  .device-head { display: flex; justify-content: space-between; gap: 0.5rem; flex-wrap: wrap; }
  .bar { height: 10px; border-radius: 5px; overflow: hidden; background: var(--surface-2, #333); }
  .bar span { display: block; height: 100%; transition: width 0.5s ease; }
  .bar.unavailable { opacity: 0.35; }
  .reason { margin: 0.15rem 0 0; font-size: 0.85em; }
  .slider { display: flex; gap: 0.5rem; align-items: center; }
  .slider input { flex: 1; }
</style>
