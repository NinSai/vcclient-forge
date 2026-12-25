<script lang="ts">
  import { Play, Pause, Download, Check, ExternalLink, Search, LoaderCircle, TriangleAlert } from '@lucide/svelte';
  import { useUi } from '../lib/ui.svelte';
  import { useCatalog } from '../lib/catalog.svelte';
  import { useSession } from '../lib/session.svelte';

  const ui = useUi();
  const catalog = useCatalog();
  const session = useSession();
  interface Card {
    name: string; creator: string | null; size: string | null; tags: string[];
    page_url: string | null; download_url: string; host: string; preview_url: string | null;
  }
  interface JobState { phase: 'downloading' | 'installing' | 'done' | 'failed'; pct: number | null; error?: string }
  type Mode = 'search' | 'new' | 'top';

  let mode = $state<Mode>('new');
  let query = $state('');
  let page = $state(1);
  let results = $state<Card[]>([]);
  let hasNext = $state(false);
  let busy = $state(false);
  let loaded = $state(false);
  let error = $state('');
  let notice = $state('');
  let rights = $state(false);
  let jobs = $state<Record<string, JobState>>({});
  let playing = $state('');
  let audio: HTMLAudioElement | null = null;

  const installedNames = $derived(new Set(catalog.models.map(m => m.name.trim().toLowerCase())));
  const anyInstalling = $derived(Object.values(jobs).some(j => j.phase === 'downloading' || j.phase === 'installing'));

  function stopSample() { audio?.pause(); audio = null; playing = ''; }
  function toggleSample(card: Card) {
    if (!card.preview_url) return;
    if (playing === card.preview_url) { stopSample(); return; }
    stopSample();
    audio = new Audio(card.preview_url);
    audio.onended = stopSample;
    audio.onerror = () => { notice = ui.t('forge.vm_no_sample'); stopSample(); };
    playing = card.preview_url;
    void audio.play().catch(() => { notice = ui.t('forge.vm_no_sample'); stopSample(); });
  }

  async function api(path: string, init?: RequestInit) {
    const res = await fetch(path, { headers: { 'content-type': 'application/json' }, ...init });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data?.error?.message ?? data?.detail ?? String(res.status));
    return data;
  }

  async function load(nextPage = 1) {
    stopSample();
    busy = true; error = ''; notice = '';
    try {
      const params = new URLSearchParams({ mode, q: query, page: String(nextPage) });
      const data = await api(`/api/domain/voice-models/search?${params}`);
      results = Array.isArray(data.results) ? data.results : [];
      page = data.page ?? nextPage; hasNext = Boolean(data.has_next);
    } catch (e) {
      results = [];
      error = e instanceof Error ? e.message : ui.t('forge.domain_error');
    }
    loaded = true; busy = false;
  }

  function setMode(next: Mode) {
    if (next === mode && loaded) return;
    mode = next;
    if (next !== 'search' || query.trim()) void load(1);
    else { results = []; loaded = false; error = ''; }
  }

  $effect(() => { if (!loaded && !busy) void load(1); });

  async function install(card: Card) {
    const key = card.download_url;
    jobs = { ...jobs, [key]: { phase: 'downloading', pct: null } };
    notice = ''; error = '';
    try {
      const job = await api('/api/domain/voice-models/install', {
        method: 'POST',
        body: JSON.stringify({
          download_url: card.download_url, name: card.name, rights_confirmed: rights,
          page_url: card.page_url, tags: card.tags,
        }),
      });
      if (job.status === 'browser_required') {
        jobs = { ...jobs, [key]: { phase: 'failed', pct: null, error: ui.t('forge.vm_drive_note') } };
        window.open(job.url, '_blank');
        return;
      }
      for (;;) {
        await new Promise(r => setTimeout(r, 1000));
        const state = await api(`/api/domain/voice-models/install/${job.job_id}`);
        if (state.status === 'installed') {
          jobs = { ...jobs, [key]: { phase: 'installing', pct: 100 } };
          // Refresh the main model library, then select the new voice.
          await catalog.reload();
          const model = catalog.models.find(m => m.id === state.model_id);
          if (model && model.status === 'ready' && session.canConfigure) {
            session.selectModel(model.id);
            notice = ui.t('forge.vm_installed_selected', { name: card.name });
          } else {
            notice = ui.t('forge.vm_installed_ready', { name: card.name });
          }
          jobs = { ...jobs, [key]: { phase: 'done', pct: 100 } };
          break;
        }
        if (state.status === 'failed') throw new Error(state.error ?? ui.t('forge.domain_error'));
        const pct = state.total ? Math.min(100, Math.round(100 * state.downloaded / state.total)) : null;
        jobs = { ...jobs, [key]: { phase: pct === 100 ? 'installing' : 'downloading', pct } };
      }
    } catch (e) {
      jobs = { ...jobs, [key]: { phase: 'failed', pct: null, error: e instanceof Error ? e.message : ui.t('forge.domain_error') } };
    }
  }
</script>

<div class="vm">
  <div class="vm-tabs" role="tablist">
    {#each ['search', 'new', 'top'] as tab (tab)}
      <button role="tab" class:active={mode === tab} aria-selected={mode === tab} onclick={() => setMode(tab as Mode)}>
        {ui.t(`forge.vm_${tab}`)}
      </button>
    {/each}
  </div>

  {#if mode === 'search'}
    <form class="vm-search" onsubmit={e => { e.preventDefault(); void load(1); }}>
      <Search size={16} />
      <input bind:value={query} placeholder={ui.t('forge.vm_search_hint')} aria-label={ui.t('forge.vm_search')} />
      <button class="button primary action-primary" type="submit" disabled={busy || !query.trim()}>
        {ui.t('forge.vm_search')}
      </button>
    </form>
  {/if}

  <label class="vm-rights">
    <input type="checkbox" bind:checked={rights} />
    <span>{ui.t('forge.vm_rights_check')}</span>
  </label>

  {#if notice}<p class="vm-notice" role="status"><Check size={15} />{notice}</p>{/if}
  {#if error}<p class="vm-error" role="alert"><TriangleAlert size={15} />{error}</p>{/if}

  {#if busy}
    <div class="vm-grid" aria-busy="true">
      {#each Array(6) as _, i (i)}<div class="vm-card skeleton"><span></span><span></span><span></span></div>{/each}
    </div>
  {:else if loaded && results.length === 0 && !error}
    <p class="vm-empty">{mode === 'search' && !query.trim() ? ui.t('forge.vm_search_hint') : ui.t('forge.vm_none')}</p>
  {:else}
    <div class="vm-grid">
      {#each results as card, i (`${card.download_url}-${i}`)}
        {@const job = jobs[card.download_url]}
        {@const already = installedNames.has(card.name.trim().toLowerCase())}
        <article class="vm-card">
          <h3 title={card.name}>{card.name}</h3>
          <p class="vm-creator">{card.creator ? ui.t('forge.vm_by', { creator: card.creator }) : 'voice-models.com'}</p>
          <div class="vm-badges">
            <span class="tag">{card.host === 'drive' ? 'Google Drive' : 'Hugging Face'}</span>
            {#if card.size}<span class="tag">{card.size}</span>{/if}
            {#each (card.tags ?? []).slice(0, 3) as tag, i (`${tag}-${i}`)}<span class="tag">{tag}</span>{/each}
          </div>
          {#if job && (job.phase === 'downloading' || job.phase === 'installing')}
            <div class="vm-progress" role="progressbar" aria-valuenow={job.pct ?? undefined} aria-valuemin="0" aria-valuemax="100">
              <span style:width={job.pct === null ? '35%' : `${job.pct}%`} class:indeterminate={job.pct === null}></span>
            </div>
            <p class="vm-status">
              <LoaderCircle size={14} class="spin" />
              {job.phase === 'installing' ? ui.t('forge.vm_installing') : `${ui.t('forge.vm_downloading')}${job.pct !== null ? ` ${job.pct}%` : ''}`}
            </p>
          {:else if job?.phase === 'failed'}
            <p class="vm-status failed" role="alert">{job.error}</p>
          {:else if job?.phase === 'done' || already}
            <p class="vm-status done"><Check size={14} />{ui.t('forge.vm_in_library')}</p>
          {/if}
          <div class="vm-actions">
            {#if card.preview_url}
              <button class="button small" aria-pressed={playing === card.preview_url} onclick={() => toggleSample(card)}>
                {#if playing === card.preview_url}<Pause size={14} />{ui.t('forge.vm_pause')}{:else}<Play size={14} />{ui.t('forge.vm_play')}{/if}
              </button>
            {:else}
              <button class="button small" disabled>{ui.t('forge.vm_no_sample')}</button>
            {/if}
            {#if card.page_url}
              <a class="button small" href={card.page_url} target="_blank" rel="noreferrer">
                <ExternalLink size={14} />{ui.t('forge.vm_source')}
              </a>
            {/if}
            {#if card.host === 'drive'}
              <button class="button small primary action-primary" onclick={() => window.open(card.download_url, '_blank')}>
                <ExternalLink size={14} />{ui.t('forge.vm_open_browser')}
              </button>
            {:else}
              <button class="button small primary action-primary"
                disabled={!rights || anyInstalling || job?.phase === 'done'}
                title={!rights ? ui.t('forge.vm_rights_check') : undefined}
                onclick={() => install(card)}>
                <Download size={14} />{job?.phase === 'failed' ? ui.t('forge.vm_retry') : ui.t('forge.vm_install')}
              </button>
            {/if}
          </div>
          {#if card.host === 'drive'}<p class="vm-drive">{ui.t('forge.vm_drive_note')}</p>{/if}
        </article>
      {/each}
    </div>
  {/if}

  {#if mode !== 'top' && loaded && (page > 1 || hasNext)}
    <nav class="vm-pager">
      <button class="button small" disabled={page <= 1 || busy} onclick={() => load(page - 1)}>{ui.t('forge.vm_prev')}</button>
      <span>{ui.t('forge.vm_page', { page })}</span>
      <button class="button small" disabled={!hasNext || busy} onclick={() => load(page + 1)}>{ui.t('forge.vm_next')}</button>
    </nav>
  {/if}
</div>

<style>
  .vm { display: flex; flex-direction: column; gap: 14px; }
  .vm-tabs { display: flex; gap: 4px; padding: 4px; border-radius: 7px; background: var(--surface-soft); align-self: flex-start; }
  .vm-tabs button { border: 0; background: transparent; color: var(--text); padding: 7px 18px; border-radius: 5px; font-size: .85rem; font-weight: 600; cursor: pointer; }
  .vm-tabs button.active { background: var(--segment-selected); color: var(--segment-selected-text); }
  .vm-search { display: flex; align-items: center; gap: 8px; }
  .vm-search input { flex: 1; min-height: 35px; padding: 7px 11px; border: 1px solid var(--border); border-radius: 5px; background: var(--surface); color: var(--text); font-size: .88rem; }
  .vm-rights { display: flex; align-items: flex-start; gap: 8px; font-size: .8rem; color: var(--muted); cursor: pointer; }
  .vm-rights input { margin-top: 2px; }
  .vm-notice, .vm-error { display: flex; align-items: center; gap: 7px; margin: 0; padding: 10px 12px; border-radius: 6px; font-size: .85rem; }
  .vm-notice { background: var(--accent-soft); color: var(--text); border: 1px solid var(--accent); }
  .vm-error { background: var(--record-armed-bg); color: var(--danger); border: 1px solid var(--danger); }
  .vm-empty { color: var(--muted); text-align: center; padding: 28px 0; margin: 0; }
  .vm-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); gap: 12px; }
  .vm-card { display: flex; flex-direction: column; gap: 7px; padding: 14px; background: var(--surface); border: 1px solid var(--border); border-radius: 8px; box-shadow: var(--shadow); }
  .vm-card h3 { margin: 0; font-size: .95rem; line-height: 1.35; overflow-wrap: anywhere; display: -webkit-box; -webkit-line-clamp: 2; line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
  .vm-creator { margin: 0; font-size: .78rem; color: var(--muted); }
  .vm-badges { display: flex; flex-wrap: wrap; gap: 5px; }
  .vm-actions { display: flex; flex-wrap: wrap; gap: 7px; margin-top: auto; padding-top: 6px; }
  .vm-actions a { text-decoration: none; }
  .vm-progress { height: 6px; border-radius: 3px; background: var(--surface-soft); overflow: hidden; }
  .vm-progress span { display: block; height: 100%; background: var(--segment-selected); border-radius: 3px; transition: width .3s ease; }
  .vm-progress span.indeterminate { animation: vm-slide 1.2s ease-in-out infinite alternate; }
  @keyframes vm-slide { from { margin-left: 0; } to { margin-left: 65%; } }
  .vm-status { display: flex; align-items: center; gap: 6px; margin: 0; font-size: .78rem; color: var(--muted); }
  .vm-status.done { color: var(--start-icon); font-weight: 600; }
  .vm-status.failed { color: var(--danger); overflow-wrap: anywhere; }
  .vm-status :global(.spin) { animation: vm-spin 1s linear infinite; }
  @keyframes vm-spin { to { transform: rotate(360deg); } }
  .vm-drive { margin: 0; font-size: .72rem; color: var(--muted); }
  .vm-pager { display: flex; align-items: center; justify-content: center; gap: 12px; font-size: .82rem; color: var(--muted); }
  .skeleton { min-height: 132px; }
  .skeleton span { display: block; height: 14px; border-radius: 4px; background: var(--surface-soft); animation: vm-pulse 1.2s ease-in-out infinite alternate; }
  .skeleton span:nth-child(2) { width: 55%; }
  .skeleton span:nth-child(3) { width: 75%; margin-top: auto; }
  @keyframes vm-pulse { from { opacity: .45; } to { opacity: 1; } }
</style>
