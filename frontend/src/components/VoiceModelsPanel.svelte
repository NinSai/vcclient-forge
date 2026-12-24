<script lang="ts">
  import { useUi } from '../lib/ui.svelte';

  const ui = useUi();
  interface Card {
    name: string; creator: string | null; size: string | null; tags: string[];
    page_url: string | null; download_url: string; host: string; preview_url: string | null;
  }
  type Mode = 'search' | 'new' | 'top';

  let mode = $state<Mode>('search');
  let query = $state('');
  let page = $state(1);
  let results = $state<Card[]>([]);
  let hasNext = $state(false);
  let busy = $state(false);
  let message = $state('');
  let confirmCard = $state<Card | null>(null);
  let installing = $state('');
  let playing = $state('');
  let audio: HTMLAudioElement | null = null;

  function stopSample() { audio?.pause(); audio = null; playing = ''; }
  function toggleSample(card: Card) {
    if (!card.preview_url) return;
    if (playing === card.preview_url) { stopSample(); return; }
    stopSample();
    audio = new Audio(card.preview_url);
    audio.onended = stopSample;
    audio.onerror = () => { message = ui.t('forge.vm_no_sample'); stopSample(); };
    playing = card.preview_url;
    void audio.play().catch(() => { message = ui.t('forge.vm_no_sample'); stopSample(); });
  }

  async function api(path: string, init?: RequestInit) {
    const res = await fetch(path, { headers: { 'content-type': 'application/json' }, ...init });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data?.error?.message ?? data?.detail ?? String(res.status));
    return data;
  }

  async function load(nextPage = 1) {
    stopSample();
    busy = true; message = '';
    try {
      const params = new URLSearchParams({ mode, q: query, page: String(nextPage) });
      const data = await api(`/api/domain/voice-models/search?${params}`);
      results = data.results; page = data.page; hasNext = data.has_next;
      if (!results.length) message = ui.t('forge.vm_none');
    } catch (e) { message = e instanceof Error ? e.message : ui.t('forge.domain_error'); }
    busy = false;
  }

  function setMode(next: Mode) {
    stopSample();
    mode = next;
    if (next !== 'search') void load(1);
  }

  async function install(card: Card) {
    confirmCard = null; installing = card.download_url; message = '';
    try {
      const job = await api('/api/domain/voice-models/install', {
        method: 'POST',
        body: JSON.stringify({
          download_url: card.download_url, name: card.name, rights_confirmed: true,
          page_url: card.page_url, tags: card.tags,
        }),
      });
      if (job.status === 'browser_required') { window.open(job.url, '_blank'); return; }
      for (;;) {
        await new Promise(r => setTimeout(r, 1500));
        const state = await api(`/api/domain/voice-models/install/${job.job_id}`);
        if (state.status === 'installed') { message = ui.t('forge.vm_installed'); break; }
        if (state.status === 'failed') throw new Error(state.error ?? ui.t('forge.domain_error'));
        message = state.total
          ? `${ui.t('forge.vm_downloading')} ${Math.round(100 * state.downloaded / state.total)}%`
          : ui.t('forge.vm_downloading');
      }
    } catch (e) { message = e instanceof Error ? e.message : ui.t('forge.domain_error'); }
    installing = '';
  }
</script>

<div class="voice-models">
  <div role="tablist">
    {#each ['search', 'new', 'top'] as tab (tab)}
      <button role="tab" aria-selected={mode === tab} onclick={() => setMode(tab as Mode)}>
        {ui.t(`forge.vm_${tab}`)}
      </button>
    {/each}
  </div>
  {#if mode === 'search'}
    <form onsubmit={e => { e.preventDefault(); void load(1); }}>
      <input bind:value={query} placeholder={ui.t('forge.vm_search_hint')} aria-label={ui.t('forge.vm_search')} />
      <button type="submit" disabled={busy}>{ui.t('forge.vm_search')}</button>
    </form>
  {/if}
  {#if message}<p>{message}</p>{/if}
  <ul>
    {#each results as card (card.download_url)}
      <li>
        <strong>{card.name}</strong>
        <span>[{card.host === 'drive' ? 'Google Drive' : 'Hugging Face'}]</span>
        {#if card.size}<span>{card.size}</span>{/if}
        {#if card.creator}<span>{card.creator}</span>{/if}
        {#if card.page_url}<a href={card.page_url} target="_blank" rel="noreferrer">{ui.t('forge.vm_source')}</a>{/if}
        {#if card.preview_url}
          <button onclick={() => toggleSample(card)}>
            {playing === card.preview_url ? ui.t('forge.vm_pause') : ui.t('forge.vm_play')}
          </button>
        {:else}
          <span>{ui.t('forge.vm_no_sample')}</span>
        {/if}
        {#if card.host === 'drive'}
          <button onclick={() => window.open(card.download_url, '_blank')}>{ui.t('forge.vm_open_browser')}</button>
        {:else}
          <button disabled={installing !== ''} onclick={() => (confirmCard = card)}>
            {installing === card.download_url ? ui.t('forge.vm_downloading') : ui.t('forge.vm_install')}
          </button>
        {/if}
      </li>
    {/each}
  </ul>
  {#if mode !== 'top' && (page > 1 || hasNext)}
    <button disabled={page <= 1 || busy} onclick={() => load(page - 1)}>{ui.t('forge.vm_prev')}</button>
    <span>{page}</span>
    <button disabled={!hasNext || busy} onclick={() => load(page + 1)}>{ui.t('forge.vm_next')}</button>
  {/if}
  {#if confirmCard}
    <div role="dialog" aria-modal="true">
      <p>{ui.t('forge.vm_rights')}</p>
      {#if confirmCard.page_url}
        <a href={confirmCard.page_url} target="_blank" rel="noreferrer">{ui.t('forge.vm_source')}</a>
      {/if}
      <button onclick={() => confirmCard && install(confirmCard)}>{ui.t('forge.vm_confirm')}</button>
      <button onclick={() => (confirmCard = null)}>{ui.t('forge.vm_cancel')}</button>
    </div>
  {/if}
</div>
