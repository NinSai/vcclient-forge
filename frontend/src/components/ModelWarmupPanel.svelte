<script lang="ts">
  import { onDestroy, onMount } from 'svelte';

  // Model warm-up indicator + warm-up/audio-priority settings (features 3+6).
  // Parent wiring: mount near the session controls and pass the selected
  // model/device, e.g.
  //   <ModelWarmupPanel modelId={session.currentModelId}
  //     computeDeviceId={session.settings?.gpuDevice ?? null}
  //     sessionActive={session.active === true} />
  // Mounting triggers a warm-up of the persisted selection (startup), and
  // changing modelId/computeDeviceId triggers one for the new selection
  // (the backend cancels any superseded load). Plain English for now;
  // parent may i18n. Shape-guarded: an unwired backend renders a note.
  let {
    modelId = null,
    computeDeviceId = null,
    sessionActive = false,
  }: {
    modelId?: string | null;
    computeDeviceId?: number | null;
    sessionActive?: boolean;
  } = $props();

  type WarmupState = 'cold' | 'warming' | 'ready' | 'skipped' | 'error' | 'disabled';
  interface Settings {
    model_warmup_enabled: boolean;
    audio_thread_priority_enabled: boolean;
    audio_priority_level: 'above_normal' | 'highest';
    vram_reserve_bytes: number;
  }
  interface Status {
    state: WarmupState;
    model_id: string | null;
    message: string;
    warning: string | null;
    duration_ms: number | null;
    settings: Settings;
  }

  let status = $state<Status | null>(null);
  let unavailable = $state(false);
  let message = $state('');
  let timer: ReturnType<typeof setInterval> | undefined;
  let lastTriggerKey = '';

  const rec = (v: unknown): Record<string, unknown> =>
    v && typeof v === 'object' && !Array.isArray(v) ? (v as Record<string, unknown>) : {};

  function toStatus(v: unknown): Status | null {
    const s = rec(v);
    const settings = rec(s.settings);
    if (typeof s.state !== 'string') return null;
    return {
      state: s.state as WarmupState,
      model_id: typeof s.model_id === 'string' ? s.model_id : null,
      message: typeof s.message === 'string' ? s.message : '',
      warning: typeof s.warning === 'string' ? s.warning : null,
      duration_ms: typeof s.duration_ms === 'number' ? s.duration_ms : null,
      settings: {
        model_warmup_enabled: settings.model_warmup_enabled !== false,
        audio_thread_priority_enabled: settings.audio_thread_priority_enabled !== false,
        audio_priority_level: settings.audio_priority_level === 'above_normal' ? 'above_normal' : 'highest',
        vram_reserve_bytes: typeof settings.vram_reserve_bytes === 'number' ? settings.vram_reserve_bytes : 512 * 1024 ** 2,
      },
    };
  }

  async function api(path: string, init?: RequestInit): Promise<Status | null> {
    const res = await fetch(path, { headers: { 'content-type': 'application/json' }, ...init });
    if (!res.ok) throw new Error(String(res.status));
    return toStatus(await res.json().catch(() => null));
  }

  async function refresh() {
    try {
      status = await api('/api/domain/model-warmup');
      unavailable = status === null;
    } catch { unavailable = true; }
  }

  async function triggerWarmup() {
    try {
      status = await api('/api/domain/model-warmup', {
        method: 'POST',
        body: JSON.stringify({ model_id: modelId, compute_device_id: computeDeviceId }),
      });
      unavailable = status === null;
    } catch { unavailable = true; }
  }

  // Selection/startup trigger: fires on mount and whenever the selected
  // model or compute device changes (not while a session is running).
  $effect(() => {
    const key = `${modelId ?? ''}|${computeDeviceId ?? ''}|${sessionActive}`;
    if (key === lastTriggerKey) return;
    lastTriggerKey = key;
    if (!sessionActive && modelId) void triggerWarmup();
  });

  async function saveSettings(patch: Partial<Settings>) {
    if (!status) return;
    try {
      const res = await fetch('/api/domain/model-warmup/settings', {
        method: 'PUT',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ ...status.settings, ...patch }),
      });
      if (!res.ok) throw new Error(String(res.status));
      message = 'Saved.';
      await refresh();
    } catch { message = 'Could not save settings.'; await refresh(); }
  }

  const label: Record<WarmupState, string> = {
    cold: 'Model not loaded',
    warming: 'Warming up model…',
    ready: 'Model ready — Start is instant',
    skipped: 'Warm-up skipped',
    error: 'Warm-up failed',
    disabled: 'Warm-up off',
  };
  const dot: Record<WarmupState, string> = {
    cold: '#888', warming: '#e0a458', ready: '#4caf50',
    skipped: '#e0a458', error: '#d9534f', disabled: '#888',
  };

  onMount(() => {
    void refresh();
    timer = setInterval(refresh, 1000);
  });
  onDestroy(() => clearInterval(timer));
</script>

<div class="warmup-panel">
  {#if unavailable}
    <p class="muted">Model warm-up is unavailable (backend not wired).</p>
  {:else if status}
    <p class="status" role="status">
      <span class="dot" style:background={dot[status.state]} aria-hidden="true"></span>
      <strong>{label[status.state]}</strong>
      {#if status.state === 'ready' && status.duration_ms !== null}
        <span class="muted">(loaded in {(status.duration_ms / 1000).toFixed(1)}s)</span>
      {/if}
    </p>
    {#if status.message}<p class="muted">{status.message}</p>{/if}
    {#if status.warning}<p class="warning" role="alert">{status.warning}</p>{/if}

    <label>
      <input
        type="checkbox"
        checked={status.settings.model_warmup_enabled}
        onchange={(e) => saveSettings({ model_warmup_enabled: e.currentTarget.checked })}
      />
      Preload selected model (instant Start; holds GPU memory while idle,
      skipped automatically when free VRAM is tight)
    </label>
    <label>
      <input
        type="checkbox"
        checked={status.settings.audio_thread_priority_enabled}
        onchange={(e) => saveSettings({ audio_thread_priority_enabled: e.currentTarget.checked })}
      />
      Boost audio thread priority on Windows (MMCSS “Pro Audio”; fewer
      dropouts under load, may compete with games/other apps; applies from
      the next session)
    </label>
    <label>
      Priority level
      <select
        value={status.settings.audio_priority_level}
        disabled={!status.settings.audio_thread_priority_enabled}
        onchange={(e) => saveSettings({ audio_priority_level: e.currentTarget.value as Settings['audio_priority_level'] })}
      >
        <option value="highest">Highest</option>
        <option value="above_normal">Above normal (gentler)</option>
      </select>
    </label>
    {#if message}<p class="muted">{message}</p>{/if}
  {/if}
</div>

<style>
  .warmup-panel { display: flex; flex-direction: column; gap: 0.4rem; }
  .status { display: flex; align-items: center; gap: 0.45rem; margin: 0; }
  .dot { width: 0.65rem; height: 0.65rem; border-radius: 50%; flex: none; }
  .muted { opacity: 0.75; margin: 0; }
  .warning { color: #e0a458; margin: 0; }
  label { display: flex; gap: 0.45rem; align-items: flex-start; }
</style>
