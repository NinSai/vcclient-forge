<script lang="ts">
  import { onMount } from 'svelte';

  // Performance profiles (Low latency / Balanced / Quality): one-click
  // bundles with an exact preview diff before applying, plus undo.
  // Lazy-loadable via LazyPanel; all API data is shape-guarded so a
  // missing/unwired backend renders a note instead of crashing.
  // Plain English strings for now (parent may i18n them).
  type Profile = {
    id: string; label: string; description: string;
    chunk_sec: number; extra_frame_sec: number; pitch_estimator: string;
    boost_mode: boolean; adaptive_quality: boolean; tradeoffs: string[];
    target_device: { id: number; name: string } | null; active: boolean;
  };
  type DiffRow = {
    field: string; label: string; scope: string;
    current_display: string; target_display: string;
    changed: boolean; effect: string;
  };
  type Preview = {
    diff: DiffRow[]; warnings: string[]; restart_required: boolean;
    restart_fields: string[]; live_fields: string[]; session_status: string;
  };

  let profiles = $state<Profile[]>([]);
  let activeProfile = $state<string | null>(null);
  let canUndo = $state(false);
  let sessionStatus = $state('stopped');
  let suggestion = $state<{ profile: string; reasons: string[] } | null>(null);
  let selected = $state<string | null>(null);
  let preview = $state<Preview | null>(null);
  let message = $state('');
  let loadError = $state('');
  let busy = $state(false);

  const rec = (v: unknown): Record<string, unknown> =>
    v && typeof v === 'object' && !Array.isArray(v) ? (v as Record<string, unknown>) : {};
  const arr = (v: unknown): unknown[] => (Array.isArray(v) ? v : []);
  const str = (v: unknown): string => (typeof v === 'string' ? v : '');
  const num = (v: unknown): number => (typeof v === 'number' ? v : 0);
  const strArr = (v: unknown): string[] => arr(v).filter((i): i is string => typeof i === 'string');

  async function api(path: string, init?: RequestInit): Promise<Record<string, unknown>> {
    const res = await fetch(path, { headers: { 'content-type': 'application/json' }, ...init });
    const body: unknown = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(str(rec(body).message) || `Request failed (${res.status})`);
    return rec(body);
  }

  function toProfile(v: unknown): Profile | null {
    const p = rec(v);
    if (!str(p.id)) return null;
    const device = rec(p.target_device);
    return {
      id: str(p.id), label: str(p.label) || str(p.id), description: str(p.description),
      chunk_sec: num(p.chunk_sec), extra_frame_sec: num(p.extra_frame_sec),
      pitch_estimator: str(p.pitch_estimator), boost_mode: p.boost_mode === true,
      adaptive_quality: p.adaptive_quality === true, tradeoffs: strArr(p.tradeoffs),
      target_device: typeof device.id === 'number'
        ? { id: device.id, name: str(device.name) || `device ${device.id}` } : null,
      active: p.active === true,
    };
  }

  async function refresh() {
    try {
      const data = await api('/api/domain/perf-profiles');
      profiles = arr(data.profiles).map(toProfile).filter((p): p is Profile => p !== null);
      activeProfile = typeof data.active_profile === 'string' ? data.active_profile : null;
      canUndo = data.can_undo === true;
      sessionStatus = str(data.session_status) || 'stopped';
      const s = rec(data.suggestion);
      suggestion = str(s.profile) ? { profile: str(s.profile), reasons: strArr(s.reasons) } : null;
      loadError = '';
      if (selected) await loadPreview(selected);
    } catch (error) {
      loadError = error instanceof Error ? error.message : String(error);
      profiles = [];
    }
  }

  async function loadPreview(id: string) {
    selected = id;
    preview = null;
    try {
      const data = await api(`/api/domain/perf-profiles/${encodeURIComponent(id)}/preview`);
      preview = {
        diff: arr(data.diff).map((v) => {
          const r = rec(v);
          return {
            field: str(r.field), label: str(r.label) || str(r.field), scope: str(r.scope),
            current_display: str(r.current_display), target_display: str(r.target_display),
            changed: r.changed === true, effect: str(r.effect),
          };
        }).filter((r) => r.field),
        warnings: strArr(data.warnings),
        restart_required: data.restart_required === true,
        restart_fields: strArr(data.restart_fields),
        live_fields: strArr(data.live_fields),
        session_status: str(data.session_status) || 'stopped',
      };
    } catch (error) {
      message = error instanceof Error ? error.message : String(error);
    }
  }

  function resultMessage(out: Record<string, unknown>, verb: string): string {
    const warnings = strArr(out.warnings);
    let text = verb;
    if (out.live_applied === true) text += ' Live-safe settings were applied to the running session.';
    if (out.restart_required === true) {
      const fields = strArr(out.restart_fields);
      text += ` Restart conversion for ${fields.length ? fields.join(', ') : 'the remaining changes'} to take effect.`;
    }
    if (warnings.length) text += ` ${warnings.join(' ')}`;
    return text;
  }

  async function apply() {
    if (!selected) return;
    busy = true;
    try {
      const out = await api(`/api/domain/perf-profiles/${encodeURIComponent(selected)}/apply`, { method: 'POST' });
      message = resultMessage(out, 'Profile applied.');
      await refresh();
    } catch (error) {
      message = error instanceof Error ? error.message : String(error);
    } finally { busy = false; }
  }

  async function undo() {
    busy = true;
    try {
      const out = await api('/api/domain/perf-profiles/undo', { method: 'POST' });
      message = resultMessage(out, 'Previous settings restored.');
      await refresh();
    } catch (error) {
      message = error instanceof Error ? error.message : String(error);
    } finally { busy = false; }
  }

  const labelOf = (id: string) => profiles.find((p) => p.id === id)?.label ?? id;

  onMount(refresh);
</script>

<div class="perf-panel">
  <div class="row">
    <h3>Performance profiles</h3>
    <span class="grow"></span>
    <button class="button small" disabled={!canUndo || busy} onclick={undo}>Undo profile</button>
    <button class="button small" disabled={busy} onclick={refresh}>Refresh</button>
  </div>

  {#if loadError}<p class="warn" role="alert">{loadError}</p>{/if}
  {#if profiles.length === 0}
    <p class="muted">Performance profiles unavailable (backend not reachable or not wired yet).</p>
  {:else}
    {#if suggestion}
      <p class="muted">
        Suggested for this hardware: <strong>{labelOf(suggestion.profile)}</strong>
        {#each suggestion.reasons as reason}— {reason}{/each}
      </p>
    {/if}
    {#if activeProfile}
      <p class="muted">Active profile: <strong>{labelOf(activeProfile)}</strong> (session: {sessionStatus}).</p>
    {/if}

    <div class="cards">
      {#each profiles as profile, i (`${profile.id}-${i}`)}
        <button class="card" class:selected={selected === profile.id} onclick={() => loadPreview(profile.id)}>
          <strong>
            {profile.label}
            {#if profile.active}✓{/if}
            {#if suggestion?.profile === profile.id}<span class="badge">suggested</span>{/if}
          </strong>
          <span>{profile.description}</span>
          <span class="muted">
            Chunk {profile.chunk_sec.toFixed(2)}s · context {profile.extra_frame_sec.toFixed(2)}s ·
            {profile.pitch_estimator.toUpperCase()} · boost {profile.boost_mode ? 'on' : 'off'} ·
            adaptive {profile.adaptive_quality ? 'on' : 'off'}
            {#if profile.target_device}· {profile.target_device.name}{/if}
          </span>
        </button>
      {/each}
    </div>

    {#if preview}
      <div class="plan">
        <table>
          <thead>
            <tr><th>Setting</th><th>Current</th><th>After</th><th>Applies</th></tr>
          </thead>
          <tbody>
            {#each preview.diff as row, i (`${row.field}-${i}`)}
              <tr class:changed={row.changed}>
                <td>{row.label}</td>
                <td>{row.current_display}</td>
                <td>{row.changed ? row.target_display : '—'}</td>
                <td class="muted">
                  {#if !row.changed}unchanged
                  {:else if row.effect === 'live'}live
                  {:else if preview.session_status === 'running'}on restart
                  {:else}next start{/if}
                </td>
              </tr>
            {/each}
          </tbody>
        </table>
        {#each profiles.find((p) => p.id === selected)?.tradeoffs ?? [] as tradeoff}
          <p class="muted">• {tradeoff}</p>
        {/each}
        {#each preview.warnings as warning}<p class="warn" role="alert">⚠ {warning}</p>{/each}
        <div class="row">
          <button class="button small action-primary" disabled={busy} onclick={apply}>
            Apply {selected ? labelOf(selected) : ''} profile
          </button>
          <span class="muted">Applying snapshots your current settings first — Undo restores them.</span>
        </div>
      </div>
    {/if}
  {/if}
  {#if message}<p class="muted" role="status">{message}</p>{/if}
</div>

<style>
  .perf-panel { display: flex; flex-direction: column; gap: 0.6rem; }
  .perf-panel h3 { margin: 0.4rem 0 0; font-size: 0.95rem; }
  .row { display: flex; gap: 0.5rem; align-items: center; flex-wrap: wrap; }
  .grow { flex: 1; }
  .muted { color: var(--muted); font-size: 0.85rem; }
  .warn { color: var(--danger); font-size: 0.88rem; }
  .cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 0.5rem; }
  .card { display: flex; flex-direction: column; gap: 0.25rem; text-align: left; padding: 0.6rem;
    border: 1px solid var(--border); border-radius: 8px; background: var(--surface); color: var(--text); }
  .card.selected { border-color: var(--accent); background: var(--accent-soft); }
  .card span { color: var(--muted); font-size: 0.8rem; }
  .badge { border: 1px solid var(--accent); border-radius: 999px; padding: 0 0.4rem;
    font-size: 0.7rem; color: var(--accent); }
  .plan { border: 1px solid var(--border); border-radius: 8px; padding: 0.7rem; background: var(--surface-soft); }
  .plan table { width: 100%; border-collapse: collapse; font-size: 0.85rem; }
  .plan th, .plan td { text-align: left; padding: 0.25rem 0.4rem; border-bottom: 1px solid var(--border); }
  .plan tr.changed td { font-weight: 600; }
  .plan p { margin: 0.35rem 0 0; }
</style>
