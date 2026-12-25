<script lang="ts">
  import { onMount } from 'svelte';
  import { Check, LoaderCircle, TriangleAlert, Upload, X } from '@lucide/svelte';
  import { useCatalog } from '../lib/catalog.svelte';
  import { useSession } from '../lib/session.svelte';

  // Drag-drop model install (QOL 6). Mount near the top of Controls/App,
  // outside any LazyPanel, so drops land anywhere in the window. A .zip
  // drop asks for the same rights confirmation as voice-models.com
  // installs; .pth (+.index) installs immediately. Labels are literal
  // English for now; parent may move them into ui.svelte.ts i18n.
  const catalog = useCatalog();
  const session = useSession();

  const MAX_BYTES = 2 * 1024 * 1024 * 1024;
  const ALLOWED = /\.(zip|pth|index|png|jpe?g|webp)$/i;
  const DANGEROUS = /\.(exe|dll|com|scr|msi|bat|cmd|ps1|sh|js|vbs|jar|app|dmg|so|dylib|sys|reg)$/i;

  type Phase = 'idle' | 'confirm' | 'uploading' | 'installing' | 'done' | 'failed';
  let phase = $state<Phase>('idle');
  let dragging = $state(false);
  let pending = $state<File[]>([]);
  let rights = $state(false);
  let pct = $state<number | null>(null);
  let message = $state('');
  let dragDepth = 0;

  const pendingNames = $derived(pending.map(f => f.name).join(' + '));
  const busy = $derived(phase === 'uploading' || phase === 'installing');

  function fail(text: string) {
    phase = 'failed';
    message = text;
    pending = [];
  }

  function validate(files: File[]): string | null {
    if (!files.length) return 'No files were dropped.';
    if (files.length > 3) return 'Drop at most 3 files (.zip alone, or .pth + .index).';
    const kinds = new Set<string>();
    let total = 0;
    for (const file of files) {
      if (DANGEROUS.test(file.name)) return `${file.name} is an executable/script and cannot be installed as a model.`;
      if (!ALLOWED.test(file.name)) return `Unsupported file type: ${file.name}. Drop a .zip, or a .pth model with an optional .index.`;
      if (file.size <= 0) return `${file.name} is empty.`;
      if (file.size > MAX_BYTES) return `${file.name} exceeds the 2 GB install limit.`;
      total += file.size;
      const kind = /\.zip$/i.test(file.name) ? 'zip' : /\.pth$/i.test(file.name) ? 'pth' : /\.index$/i.test(file.name) ? 'index' : 'icon';
      if (kinds.has(kind)) return `Drop only one .${kind} file at a time.`;
      kinds.add(kind);
    }
    if (total > MAX_BYTES) return 'Dropped files exceed the 2 GB install limit in total.';
    if (kinds.has('zip') && kinds.size > 1) return 'Drop a .zip on its own; do not combine it with loose model files.';
    if (!kinds.has('zip') && !kinds.has('pth')) return 'No model found: drop a .zip or a .pth file (an .index alone is not a model).';
    return null;
  }

  function onDrop(files: File[]) {
    if (busy) { fail('Wait for the current install to finish, then drop again.'); return; }
    const problem = validate(files);
    if (problem) { fail(problem); return; }
    pending = files;
    rights = false;
    message = '';
    if (files.some(f => /\.zip$/i.test(f.name))) {
      phase = 'confirm'; // rights note first, like voice-models.com
    } else {
      void install();
    }
  }

  function upload(files: File[]): Promise<{ job_id: string }> {
    return new Promise((resolve, reject) => {
      const body = new FormData();
      for (const file of files) body.append('files', file);
      body.append('rights_confirmed', String(rights));
      const xhr = new XMLHttpRequest();
      xhr.open('POST', '/api/domain/qol/drop-install');
      xhr.upload.onprogress = event => {
        pct = event.lengthComputable ? Math.min(100, Math.round(100 * event.loaded / event.total)) : null;
      };
      xhr.onload = () => {
        let data: Record<string, unknown> = {};
        try { data = JSON.parse(xhr.responseText); } catch { /* keep {} */ }
        if (xhr.status >= 200 && xhr.status < 300) resolve(data as { job_id: string });
        else reject(new Error(String(data.message ?? data.detail ?? xhr.status)));
      };
      xhr.onerror = () => reject(new Error('Upload failed. Is the backend running?'));
      xhr.send(body);
    });
  }

  async function install() {
    const files = pending;
    if (!files.length) return;
    phase = 'uploading';
    pct = 0;
    message = '';
    try {
      const job = await upload(files);
      phase = 'installing';
      pct = null;
      for (;;) {
        await new Promise(r => setTimeout(r, 1000));
        const res = await fetch(`/api/domain/qol/drop-install/${job.job_id}`);
        const state = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(state.message ?? String(res.status));
        if (state.status === 'installed') {
          await catalog.reload();
          const model = catalog.models.find(m => m.id === state.model_id);
          if (model && model.status === 'ready' && session.canConfigure) {
            session.selectModel(model.id);
            message = `Installed and selected “${state.name}”.`;
          } else {
            message = `Installed “${state.name}” — it is in your model library.`;
          }
          phase = 'done';
          pending = [];
          break;
        }
        if (state.status === 'failed') throw new Error(state.error ?? 'Install failed.');
      }
    } catch (error) {
      fail(error instanceof Error ? error.message : 'Install failed.');
    }
  }

  function cancel() {
    pending = [];
    phase = 'idle';
    message = '';
  }

  onMount(() => {
    const hasFiles = (event: DragEvent) => Array.from(event.dataTransfer?.types ?? []).includes('Files');
    const onDragEnter = (event: DragEvent) => {
      if (!hasFiles(event)) return;
      event.preventDefault();
      dragDepth += 1;
      dragging = true;
    };
    const onDragOver = (event: DragEvent) => {
      if (!hasFiles(event)) return;
      event.preventDefault(); // allow drop; stop the webview navigating to the file
      if (event.dataTransfer) event.dataTransfer.dropEffect = 'copy';
    };
    const onDragLeave = (event: DragEvent) => {
      if (!hasFiles(event)) return;
      dragDepth = Math.max(0, dragDepth - 1);
      if (dragDepth === 0) dragging = false;
    };
    const onDropEvent = (event: DragEvent) => {
      if (!hasFiles(event)) return;
      event.preventDefault();
      dragDepth = 0;
      dragging = false;
      onDrop(Array.from(event.dataTransfer?.files ?? []));
    };
    window.addEventListener('dragenter', onDragEnter);
    window.addEventListener('dragover', onDragOver);
    window.addEventListener('dragleave', onDragLeave);
    window.addEventListener('drop', onDropEvent);
    return () => {
      window.removeEventListener('dragenter', onDragEnter);
      window.removeEventListener('dragover', onDragOver);
      window.removeEventListener('dragleave', onDragLeave);
      window.removeEventListener('drop', onDropEvent);
    };
  });
</script>

{#if dragging}
  <div class="drop-overlay" aria-hidden="true">
    <div class="drop-card">
      <Upload size={34} />
      <strong>Drop to install voice model</strong>
      <span>.zip, or .pth with an optional .index</span>
    </div>
  </div>
{/if}

{#if phase !== 'idle'}
  <div class="drop-toast" role={phase === 'failed' ? 'alert' : 'status'}>
    {#if phase === 'confirm'}
      <strong>Install {pendingNames}?</strong>
      <label class="rights">
        <input type="checkbox" bind:checked={rights} />
        <span>
          This zip may contain a community voice model. I have the rights to
          use this voice and have checked the source terms.
        </span>
      </label>
      <div class="row">
        <button class="button small primary action-primary" disabled={!rights} onclick={install}>Install</button>
        <button class="button small" onclick={cancel}>Cancel</button>
      </div>
    {:else if busy}
      <p class="status">
        <LoaderCircle size={15} class="spin" />
        {phase === 'uploading'
          ? `Uploading ${pendingNames}${pct !== null ? ` — ${pct}%` : ''}`
          : `Installing ${pendingNames} (converting to ONNX)…`}
      </p>
      <div class="progress" role="progressbar" aria-valuenow={pct ?? undefined} aria-valuemin="0" aria-valuemax="100">
        <span style:width={pct === null ? '35%' : `${pct}%`} class:indeterminate={pct === null}></span>
      </div>
    {:else if phase === 'done'}
      <p class="status"><Check size={15} />{message}</p>
      <button class="icon-button" aria-label="Dismiss" onclick={cancel}><X size={15} /></button>
    {:else if phase === 'failed'}
      <p class="status failed"><TriangleAlert size={15} />{message}</p>
      <button class="icon-button" aria-label="Dismiss" onclick={cancel}><X size={15} /></button>
    {/if}
  </div>
{/if}

<style>
  .drop-overlay {
    position: fixed; inset: 0; z-index: 90; pointer-events: none;
    display: grid; place-items: center;
    background: color-mix(in srgb, var(--surface, #fff) 55%, transparent);
  }
  .drop-card {
    display: flex; flex-direction: column; align-items: center; gap: 8px;
    padding: 36px 48px; border: 2px dashed var(--accent, #888); border-radius: 14px;
    background: var(--surface, #fff); color: var(--text, inherit);
    box-shadow: var(--shadow, 0 8px 32px rgb(0 0 0 / .25));
  }
  .drop-card span { color: var(--muted, inherit); font-size: .85rem; }
  .drop-toast {
    position: fixed; right: 16px; bottom: 16px; z-index: 91;
    display: flex; flex-direction: column; gap: 8px;
    max-width: min(420px, calc(100vw - 32px)); padding: 12px 14px;
    border: 1px solid var(--border, #8884); border-radius: 10px;
    background: var(--surface, #fff); color: var(--text, inherit);
    box-shadow: var(--shadow, 0 8px 32px rgb(0 0 0 / .25));
    font-size: .86rem;
  }
  .drop-toast .status { display: flex; align-items: center; gap: 7px; margin: 0; overflow-wrap: anywhere; }
  .drop-toast .failed { color: var(--danger, inherit); }
  .rights { display: flex; align-items: flex-start; gap: 8px; color: var(--muted, inherit); font-size: .8rem; cursor: pointer; }
  .rights input { margin-top: 2px; }
  .row { display: flex; gap: 8px; }
  .icon-button {
    position: absolute; top: 6px; right: 6px; border: 0; background: transparent;
    color: var(--muted, inherit); cursor: pointer; padding: 4px;
  }
  .progress { height: 6px; border-radius: 3px; background: var(--surface-soft, #8883); overflow: hidden; }
  .progress span { display: block; height: 100%; background: var(--segment-selected, var(--accent, #888)); transition: width .2s ease; }
  .progress span.indeterminate { animation: drop-slide 1.2s ease-in-out infinite alternate; }
  @keyframes drop-slide { from { margin-left: 0; } to { margin-left: 65%; } }
  .drop-toast :global(.spin) { animation: drop-spin 1s linear infinite; }
  @keyframes drop-spin { to { transform: rotate(360deg); } }
</style>
