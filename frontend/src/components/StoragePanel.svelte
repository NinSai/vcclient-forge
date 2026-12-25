<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import { useUi } from '../lib/ui.svelte';

  // Model storage manager: library inventory, bulk delete, move library
  // folder. Lazy-panel ready (no props), shape-guarded API parsing, and all
  // failures surface as inline messages so the panel never throws into the
  // LazyPanel error boundary. Labels are literal English for now; parent may
  // move them into ui.svelte.ts i18n on integrate.
  const ui = useUi();

  interface ModelRow {
    id: string;
    name: string;
    sizeBytes: number;
    onnx: number;
    pth: number;
    index: number;
    other: number;
    lastUsedAt: number | null;
    selected: boolean;
    running: boolean;
    protected: boolean;
  }
  interface Report {
    modelDir: string;
    isCustomDir: boolean;
    models: ModelRow[];
    totalLibraryBytes: number;
    otherBytes: number;
    diskFree: number | null;
    diskTotal: number | null;
    conversionRunning: boolean;
  }
  interface MoveJob {
    id: string;
    status: string;
    phase: string;
    percent: number;
    copiedBytes: number;
    totalBytes: number;
    copiedFiles: number;
    totalFiles: number;
    current: string | null;
    destination: string;
    error: string | null;
    warnings: string[];
  }

  const isRecord = (v: unknown): v is Record<string, unknown> =>
    typeof v === 'object' && v !== null && !Array.isArray(v);
  const num = (v: unknown): number => (typeof v === 'number' && Number.isFinite(v) ? v : 0);
  const numOrNull = (v: unknown): number | null =>
    typeof v === 'number' && Number.isFinite(v) ? v : null;
  const str = (v: unknown): string => (typeof v === 'string' ? v : '');

  function parseModel(v: unknown): ModelRow | null {
    if (!isRecord(v) || typeof v.id !== 'string' || !v.id) return null;
    const b = isRecord(v.breakdown) ? v.breakdown : {};
    return {
      id: v.id,
      name: str(v.name) || v.id,
      sizeBytes: num(v.size_bytes),
      onnx: num(b.onnx),
      pth: num(b.pth),
      index: num(b.index),
      other: num(b.other),
      lastUsedAt: numOrNull(v.last_used_at),
      selected: v.selected === true,
      running: v.running === true,
      protected: v.protected === true,
    };
  }

  function parseReport(v: unknown): Report | null {
    if (!isRecord(v) || !Array.isArray(v.models)) return null;
    const disk = isRecord(v.disk) ? v.disk : {};
    return {
      modelDir: str(v.model_dir),
      isCustomDir: v.is_custom_dir === true,
      models: v.models.map(parseModel).filter((m): m is ModelRow => m !== null),
      totalLibraryBytes: num(v.total_library_bytes),
      otherBytes: num(v.other_bytes),
      diskFree: numOrNull(disk.free_bytes),
      diskTotal: numOrNull(disk.total_bytes),
      conversionRunning: v.conversion_running === true,
    };
  }

  function parseJob(v: unknown): MoveJob | null {
    const job = isRecord(v) && isRecord(v.job) ? v.job : null;
    if (!job || typeof job.id !== 'string') return null;
    return {
      id: job.id,
      status: str(job.status),
      phase: str(job.phase),
      percent: num(job.percent),
      copiedBytes: num(job.copied_bytes),
      totalBytes: num(job.total_bytes),
      copiedFiles: num(job.copied_files),
      totalFiles: num(job.total_files),
      current: typeof job.current === 'string' ? job.current : null,
      destination: str(job.destination),
      error: typeof job.error === 'string' ? job.error : null,
      warnings: Array.isArray(job.warnings) ? job.warnings.filter((w): w is string => typeof w === 'string') : [],
    };
  }

  let report = $state<Report | null>(null);
  let checked = $state<Record<string, boolean>>({});
  let sortKey = $state<'name' | 'size' | 'lastUsed'>('size');
  let sortAsc = $state(false);
  let busy = $state(false);
  let message = $state('');
  let destination = $state('');
  let moveJob = $state<MoveJob | null>(null);
  let confirmKind = $state<'delete' | 'move' | null>(null);
  let dialogEl = $state<HTMLDialogElement | null>(null);
  let pollTimer: ReturnType<typeof setInterval> | null = null;

  const sortedModels = $derived.by(() => {
    const rows = [...(report?.models ?? [])];
    const dir = sortAsc ? 1 : -1;
    rows.sort((a, b) => {
      if (sortKey === 'name') return dir * a.name.localeCompare(b.name);
      if (sortKey === 'lastUsed') return dir * ((a.lastUsedAt ?? 0) - (b.lastUsedAt ?? 0));
      return dir * (a.sizeBytes - b.sizeBytes);
    });
    return rows;
  });
  const checkedModels = $derived(
    (report?.models ?? []).filter((m) => checked[m.id] && !m.protected),
  );
  const checkedBytes = $derived(checkedModels.reduce((sum, m) => sum + m.sizeBytes, 0));
  const moveActive = $derived(
    moveJob !== null && ['pending', 'running', 'verifying'].includes(moveJob.status),
  );

  function fmtBytes(bytes: number | null): string {
    if (bytes === null) return 'unknown';
    if (bytes < 1024) return `${bytes} B`;
    const units = ['KB', 'MB', 'GB', 'TB'];
    let value = bytes / 1024;
    let unit = units[0];
    for (let i = 1; i < units.length && value >= 1024; i++) {
      value /= 1024;
      unit = units[i];
    }
    return `${value >= 100 ? value.toFixed(0) : value.toFixed(1)} ${unit}`;
  }
  const fmtTime = (epoch: number | null) =>
    epoch ? new Date(epoch * 1000).toLocaleString() : 'never';

  async function api(path: string, init?: RequestInit): Promise<unknown> {
    const res = await fetch(path, init);
    const body: unknown = await res.json().catch(() => null);
    if (!res.ok) {
      throw new Error(isRecord(body) && typeof body.message === 'string' ? body.message : String(res.status));
    }
    return body;
  }

  async function refresh() {
    try {
      const parsed = parseReport(await api('/api/domain/storage'));
      if (!parsed) throw new Error('Unexpected storage response.');
      report = parsed;
      // Drop checks for models that vanished or became protected.
      const alive = new Set(parsed.models.filter((m) => !m.protected).map((m) => m.id));
      checked = Object.fromEntries(Object.entries(checked).filter(([id]) => alive.has(id)));
    } catch (error) {
      message = error instanceof Error ? error.message : ui.t('forge.domain_error');
    }
  }

  function setSort(key: 'name' | 'size' | 'lastUsed') {
    if (sortKey === key) sortAsc = !sortAsc;
    else {
      sortKey = key;
      sortAsc = key === 'name';
    }
  }
  const sortMark = (key: string) => (sortKey === key ? (sortAsc ? ' ↑' : ' ↓') : '');

  function toggleAll(event: Event) {
    const on = (event.currentTarget as HTMLInputElement).checked;
    checked = on
      ? Object.fromEntries((report?.models ?? []).filter((m) => !m.protected).map((m) => [m.id, true]))
      : {};
  }

  function openConfirm(kind: 'delete' | 'move') {
    confirmKind = kind;
    try {
      dialogEl?.showModal();
    } catch {
      if (dialogEl) dialogEl.open = true;
    }
  }
  function closeConfirm() {
    confirmKind = null;
    try {
      dialogEl?.close();
    } catch {
      if (dialogEl) dialogEl.open = false;
    }
  }

  async function run(action: () => Promise<void>) {
    busy = true;
    try {
      await action();
    } catch (error) {
      message = error instanceof Error ? error.message : ui.t('forge.domain_error');
    } finally {
      busy = false;
    }
  }

  async function confirmDelete() {
    const ids = checkedModels.map((m) => m.id);
    closeConfirm();
    await run(async () => {
      const body = await api('/api/domain/storage/delete', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ model_ids: ids, confirm: true }),
      });
      const deleted = isRecord(body) && Array.isArray(body.deleted) ? body.deleted.length : 0;
      const freed = isRecord(body) ? num(body.freed_bytes) : 0;
      const skipped = isRecord(body) && Array.isArray(body.skipped_protected) ? body.skipped_protected.length : 0;
      const failed = isRecord(body) && Array.isArray(body.failed) ? body.failed.length : 0;
      message =
        `Deleted ${deleted} model${deleted === 1 ? '' : 's'}, freed ${fmtBytes(freed)}.` +
        (skipped ? ` Skipped ${skipped} protected.` : '') +
        (failed ? ` ${failed} failed.` : '');
      checked = {};
      await refresh();
    });
  }

  function stopPolling() {
    if (pollTimer !== null) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  function pollMove(jobId: string) {
    stopPolling();
    pollTimer = setInterval(async () => {
      try {
        const job = parseJob(await api(`/api/domain/storage/move/${encodeURIComponent(jobId)}`));
        if (!job) return;
        moveJob = job;
        if (!['pending', 'running', 'verifying'].includes(job.status)) {
          stopPolling();
          message =
            job.status === 'done'
              ? `Library moved to ${job.destination}.`
              : `Move ${job.status}${job.error ? `: ${job.error}` : ''}. The library was left unchanged.`;
          await refresh();
        }
      } catch {
        stopPolling();
      }
    }, 500);
  }

  async function confirmMove() {
    const dest = destination.trim();
    closeConfirm();
    await run(async () => {
      const body = await api('/api/domain/storage/move', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ destination: dest, confirm: true }),
      });
      const job = parseJob(body);
      if (!job) throw new Error('Unexpected move response.');
      moveJob = job;
      message = 'Moving library…';
      pollMove(job.id);
    });
  }

  onMount(async () => {
    await refresh();
    try {
      const job = parseJob(await api('/api/domain/storage/move'));
      if (job && ['pending', 'running', 'verifying'].includes(job.status)) {
        moveJob = job;
        pollMove(job.id);
      }
    } catch {
      // No move job yet; inventory already shown.
    }
  });
  onDestroy(stopPolling);
</script>

<div class="storage-panel">
  {#if report}
    <p class="muted">
      Library: <code>{report.modelDir}</code>{report.isCustomDir ? ' (custom folder)' : ''} ·
      {report.models.length} models · {fmtBytes(report.totalLibraryBytes)} total
      {#if report.otherBytes > 0}({fmtBytes(report.otherBytes)} other files){/if} ·
      disk free {fmtBytes(report.diskFree)}{report.diskTotal ? ` of ${fmtBytes(report.diskTotal)}` : ''}
    </p>
    {#if report.conversionRunning}
      <p class="muted" role="status">Conversion is running — the running model is protected and the library cannot be moved until it stops.</p>
    {/if}

    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th><input type="checkbox" aria-label="Select all deletable models" onchange={toggleAll} disabled={busy || moveActive} /></th>
            <th><button class="sort" onclick={() => setSort('name')}>Model{sortMark('name')}</button></th>
            <th><button class="sort" onclick={() => setSort('size')}>Size{sortMark('size')}</button></th>
            <th>Weights</th>
            <th><button class="sort" onclick={() => setSort('lastUsed')}>Last used{sortMark('lastUsed')}</button></th>
          </tr>
        </thead>
        <tbody>
          {#each sortedModels as model (model.id)}
            <tr>
              <td>
                <input
                  type="checkbox"
                  bind:checked={checked[model.id]}
                  disabled={model.protected || busy || moveActive}
                  aria-label={`Select ${model.name} for deletion`}
                />
              </td>
              <td>
                {model.name}
                {#if model.running}<span class="badge">running</span>{:else if model.selected}<span class="badge">selected</span>{/if}
              </td>
              <td>{fmtBytes(model.sizeBytes)}</td>
              <td class="muted">
                ONNX {fmtBytes(model.onnx)}{#if model.pth} · PTH {fmtBytes(model.pth)}{/if}{#if model.index} · index {fmtBytes(model.index)}{/if}
              </td>
              <td>{fmtTime(model.lastUsedAt)}</td>
            </tr>
          {:else}
            <tr><td colspan="5" class="muted">No models installed.</td></tr>
          {/each}
        </tbody>
      </table>
    </div>

    <div class="row">
      <button
        class="button small danger"
        disabled={busy || moveActive || checkedModels.length === 0}
        onclick={() => openConfirm('delete')}
      >
        Delete {checkedModels.length} selected ({fmtBytes(checkedBytes)})
      </button>
      <button class="button small" disabled={busy} onclick={refresh}>Refresh</button>
    </div>

    <hr />
    <label class="move-label">
      <span>Move library to folder (must be empty or new; conversion must be stopped)</span>
      <span class="row">
        <input
          class="grow"
          type="text"
          placeholder="e.g. D:\VoiceModels"
          bind:value={destination}
          disabled={busy || moveActive || report.conversionRunning}
        />
        <button
          class="button small"
          disabled={busy || moveActive || report.conversionRunning || !destination.trim()}
          onclick={() => openConfirm('move')}
        >
          Move library…
        </button>
      </span>
    </label>
    {#if moveJob}
      <div class="move-status" role="status">
        <progress value={moveJob.percent} max="100"></progress>
        <span>
          {moveJob.status} · {moveJob.phase} · {moveJob.percent}% ·
          {fmtBytes(moveJob.copiedBytes)} / {fmtBytes(moveJob.totalBytes)} ·
          {moveJob.copiedFiles}/{moveJob.totalFiles} files
          {#if moveJob.current}· {moveJob.current}{/if}
        </span>
        {#each moveJob.warnings as warning}<p class="muted">⚠ {warning}</p>{/each}
        {#if moveJob.error && moveJob.status !== 'done'}<p class="muted" role="alert">⚠ {moveJob.error}</p>{/if}
      </div>
    {/if}
  {:else}
    <p class="muted">Loading storage…</p>
  {/if}
  {#if message}<p class="muted" role="status">{message}</p>{/if}

  <dialog bind:this={dialogEl} onclose={() => (confirmKind = null)}>
    {#if confirmKind === 'delete'}
      <p>
        Permanently delete {checkedModels.length} model{checkedModels.length === 1 ? '' : 's'}
        ({fmtBytes(checkedBytes)})? This cannot be undone.
      </p>
      <ul>
        {#each checkedModels as model (model.id)}<li>{model.name} — {fmtBytes(model.sizeBytes)}</li>{/each}
      </ul>
      <div class="row">
        <button class="button small danger" disabled={busy} onclick={confirmDelete}>Delete permanently</button>
        <button class="button small" onclick={closeConfirm}>Cancel</button>
      </div>
    {:else if confirmKind === 'move'}
      <p>
        Move the whole model library to <code>{destination.trim()}</code>?
        Files are verified at the destination before the switch, and the move
        rolls back automatically if anything fails.
      </p>
      <div class="row">
        <button class="button small" disabled={busy} onclick={confirmMove}>Move library</button>
        <button class="button small" onclick={closeConfirm}>Cancel</button>
      </div>
    {/if}
  </dialog>
</div>

<style>
  .storage-panel { display: flex; flex-direction: column; gap: 0.5rem; }
  .row { display: flex; gap: 0.5rem; align-items: center; flex-wrap: wrap; }
  .grow { flex: 1; min-width: 12rem; }
  .table-wrap { overflow-x: auto; }
  table { border-collapse: collapse; width: 100%; font-size: 0.9rem; }
  th, td { text-align: left; padding: 0.3rem 0.5rem; border-bottom: 1px solid var(--border, #8884); vertical-align: top; }
  .sort { background: none; border: none; padding: 0; font: inherit; font-weight: 600; cursor: pointer; color: inherit; }
  .badge { margin-inline-start: 0.4rem; padding: 0.05rem 0.4rem; border-radius: 0.5rem; background: var(--accent-soft, #8882); color: var(--accent, inherit); font-size: 0.75rem; font-weight: 600; }
  .danger { color: var(--danger, #b3261e); }
  .move-label { display: flex; flex-direction: column; gap: 0.35rem; }
  .move-status { display: flex; flex-direction: column; gap: 0.25rem; }
  .move-status progress { width: 100%; }
  dialog { border: 1px solid var(--border, #8884); border-radius: 0.5rem; background: var(--surface, Canvas); color: var(--text, CanvasText); max-width: min(32rem, 90vw); }
  dialog ul { margin: 0.25rem 0 0.5rem; padding-left: 1.2rem; max-height: 12rem; overflow-y: auto; }
  hr { border: none; border-top: 1px solid var(--border, #8884); margin: 0.25rem 0; }
</style>
