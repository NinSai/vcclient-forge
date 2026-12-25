<script lang="ts">
  // Input/output level meters with peak hold + clipping latch (QOL 16).
  //
  // Data source — the shape the app already produces, no new socket:
  //   Controls (server mode):  levels={meters.levels}
  //     AudioMeters.levels, fed by /api/ws/status realtime_output_status
  //     frames { inputRms, outputRms } (see lib/audio-meters.svelte.ts).
  //   Controls (client mode):  levels={clientLevels}  (analyser RMS)
  //   MiniPanel:               levels={levels}        (its ws frames)
  // i.e. replace the hand-rolled meter markup in Controls' performance
  // section / MiniPanel's meter row with <LevelMeters {levels} /> or
  // <LevelMeters {levels} compact /> respectively.
  //
  // IMPORTANT, RMS not peak: the websocket only carries RMS levels, so
  // the bar, the held tick and the CLIP latch are all derived from RMS.
  // The tick is therefore a "held loudest RMS", and CLIP means "RMS
  // reached near full scale" — real sample peaks can clip well before
  // RMS gets there, so absence of CLIP is not proof of no clipping.
  // If the backend ever sends true peaks, pass them as `peaks` (same
  // {input, output} linear shape) and the tick/CLIP use those instead,
  // with clipThresholdDb around -0.3; the bar stays RMS.
  import { onMount, untrack } from 'svelte';
  import { levelMeterFraction } from '../lib/audio-meters.svelte';

  type Levels = { input: number; output: number };
  type ChannelKey = keyof Levels;

  let {
    levels,
    peaks = null,
    compact = false,
    inputLabel = 'Input level',
    outputLabel = 'Output level',
    emptyText,
    peakHoldMs = 1500,
    decayDbPerSecond = 10,
    clipThresholdDb = -1,
  }: {
    /** Linear RMS levels (1.0 = 0 dBFS), or null when no signal. */
    levels: Levels | null;
    /** Optional linear true-peak levels; drives tick/CLIP when given. */
    peaks?: Levels | null;
    /** Mini-overlay form: no dB scale or peak readout. */
    compact?: boolean;
    inputLabel?: string;
    outputLabel?: string;
    /** Shown under the meters while `levels` is null. */
    emptyText?: string;
    peakHoldMs?: number;
    decayDbPerSecond?: number;
    clipThresholdDb?: number;
  } = $props();

  const FLOOR_DB = -60;
  const TICKS = [-60, -40, -20, -12, -6, 0];

  // Held peak (dBFS) + clip latch per channel. Clip stays latched after
  // the signal drops (and after `levels` goes null) until reset, so a
  // brief overload is not missed.
  let held = $state<Record<ChannelKey, { db: number; until: number; clipped: boolean }>>({
    input: { db: FLOOR_DB, until: 0, clipped: false },
    output: { db: FLOOR_DB, until: 0, clipped: false },
  });

  function toDb(level: number | undefined): number | null {
    if (level === undefined || !Number.isFinite(level) || level < 0) return null;
    return level === 0 ? FLOOR_DB : Math.max(FLOOR_DB, 20 * Math.log10(level));
  }

  // Track new frames: raise the held tick / latch clip. untrack() so
  // writing `held` does not re-trigger this effect.
  $effect(() => {
    const frame = levels;
    const peakFrame = peaks;
    if (!frame && !peakFrame) return;
    untrack(() => {
      const now = Date.now();
      for (const key of ['input', 'output'] as const) {
        const db = toDb(peakFrame?.[key] ?? frame?.[key]);
        if (db === null) continue;
        const channel = held[key];
        if (db >= channel.db) {
          channel.db = db;
          channel.until = now + peakHoldMs;
        }
        if (db >= clipThresholdDb) channel.clipped = true;
      }
    });
  });

  // Peak-hold decay: after the hold time, the tick falls at a fixed
  // dB/s, never below the current level.
  onMount(() => {
    let last = Date.now();
    const timer = setInterval(() => {
      const now = Date.now();
      const dt = (now - last) / 1000;
      last = now;
      untrack(() => {
        for (const key of ['input', 'output'] as const) {
          const channel = held[key];
          if (now < channel.until || channel.db <= FLOOR_DB) continue;
          const current = toDb(peaks?.[key] ?? levels?.[key]) ?? FLOOR_DB;
          channel.db = Math.max(FLOOR_DB, current, channel.db - decayDbPerSecond * dt);
        }
      });
    }, 50);
    return () => clearInterval(timer);
  });

  function resetClip(key: ChannelKey) {
    held[key].clipped = false;
  }

  const channels = $derived([
    { key: 'input' as const, label: inputLabel },
    { key: 'output' as const, label: outputLabel },
  ]);

  function valueText(key: ChannelKey, label: string): string {
    const db = toDb(levels?.[key]);
    if (db === null) return `${label}: no signal`;
    const peak = held[key].db;
    return `${label}: ${db.toFixed(1)} dBFS, peak hold ${peak.toFixed(1)} dBFS`
      + (held[key].clipped ? ', clipping detected' : '');
  }
</script>

<div class="level-meters" class:compact>
  {#each channels as { key, label } (key)}
    {@const db = toDb(levels?.[key])}
    {@const fraction = levelMeterFraction(levels?.[key] ?? 0)}
    {@const peakFraction = levelMeterFraction(10 ** (held[key].db / 20))}
    <div class="meter-row">
      <span class="meter-name" aria-hidden="true">{compact ? (key === 'input' ? 'In' : 'Out') : label}</span>
      <div
        class="meter-track"
        role="meter"
        aria-label={label}
        aria-valuemin={FLOOR_DB}
        aria-valuemax="0"
        aria-valuenow={db === null ? FLOOR_DB : Math.min(0, Math.round(db * 10) / 10)}
        aria-valuetext={valueText(key, label)}
      >
        <div class="meter-fill" style:clip-path={`inset(0 ${(1 - fraction) * 100}% 0 0)`}></div>
        {#if held[key].db > FLOOR_DB}
          <div class="peak-tick" aria-hidden="true" style:left={`${peakFraction * 100}%`}></div>
        {/if}
      </div>
      <span class="meter-value" aria-hidden="true">
        {db === null ? '—' : `${db.toFixed(1)} dB`}
        {#if !compact && held[key].db > FLOOR_DB}<span class="meter-peak">pk {held[key].db.toFixed(1)}</span>{/if}
      </span>
      <button
        type="button"
        class="clip-badge"
        class:clipped={held[key].clipped}
        disabled={!held[key].clipped}
        title={held[key].clipped
          ? `${label} reached ${clipThresholdDb} dBFS or above — click to reset`
          : `No clipping detected on ${label.toLowerCase()}`}
        aria-label={held[key].clipped ? `Reset ${label.toLowerCase()} clipping indicator` : undefined}
        onclick={() => resetClip(key)}
      >CLIP</button>
    </div>
    {#if !compact}
      <!-- Same grid as .meter-row so ticks align exactly under the track. -->
      <div class="meter-row meter-scale-row" aria-hidden="true">
        <span></span>
        <div class="meter-scale">
          {#each TICKS as tick (tick)}
            <span style:left={`${((tick - FLOOR_DB) / -FLOOR_DB) * 100}%`}>{tick === 0 ? '0 dBFS' : tick}</span>
          {/each}
        </div>
        <span></span><span></span>
      </div>
    {/if}
  {/each}
  {#if levels === null && emptyText}<p class="meter-empty">{emptyText}</p>{/if}
</div>

<style>
  .level-meters { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
  .meter-row {
    display: grid; grid-template-columns: minmax(4.5rem, auto) 1fr auto auto;
    align-items: center; gap: 0.5rem;
  }
  .compact .meter-row { grid-template-columns: 1.6rem 1fr auto auto; }
  .meter-name { font-size: 0.82rem; white-space: nowrap; }
  .meter-track {
    position: relative; height: 14px; min-width: 5rem;
    border: 1px solid var(--border); border-radius: 2px; background: var(--surface-soft);
  }
  .compact .meter-track { height: 0.7rem; border-radius: 4px; }
  /* Green to -12 dBFS (80%), amber to -3 (95%), red above. clip-path
     (not width) so the gradient stays fixed to the track, matching the
     existing Controls meter technique. */
  .meter-fill {
    position: absolute; inset: 0;
    background: linear-gradient(to right, #2e9e4f 0 80%, #d97706 80% 95%, #d32f2f 95% 100%);
    transition: clip-path 80ms linear;
  }
  .peak-tick {
    position: absolute; top: -2px; bottom: -2px; width: 2px; margin-left: -1px;
    background: var(--text); pointer-events: none;
  }
  .meter-value { font-size: 0.78rem; font-variant-numeric: tabular-nums; white-space: nowrap; }
  .meter-peak { color: var(--muted); margin-inline-start: 0.35rem; }
  .clip-badge {
    padding: 0.1rem 0.35rem; border: 1px solid var(--border); border-radius: 3px;
    background: var(--surface-soft); color: var(--muted);
    font-size: 0.65rem; font-weight: 700; letter-spacing: 0.04em; cursor: default;
  }
  .clip-badge.clipped {
    background: #d32f2f; border-color: #d32f2f; color: #fff; cursor: pointer;
  }
  .clip-badge.clipped:focus-visible { outline: 3px solid var(--accent); outline-offset: 2px; }
  .meter-scale-row { margin: 2px 0 8px; }
  .meter-scale {
    position: relative; height: 12px;
    font-size: 0.65rem; line-height: 1; color: var(--muted);
  }
  .meter-scale span { position: absolute; transform: translateX(-50%); white-space: nowrap; }
  .meter-scale span::before {
    content: ''; position: absolute; top: -4px; left: 50%;
    width: 1px; height: 3px; background: var(--muted);
  }
  .meter-scale span:first-child { transform: none; }
  .meter-scale span:first-child::before { left: 0; }
  .meter-scale span:last-child { transform: translateX(-100%); }
  .meter-scale span:last-child::before { left: 100%; }
  .meter-empty { margin: 0; color: var(--muted); font-size: 0.8rem; }
  @media (prefers-reduced-motion: reduce) {
    .meter-fill { transition: none; }
  }
</style>
