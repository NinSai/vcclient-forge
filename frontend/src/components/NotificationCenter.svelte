<script lang="ts">
  import { onMount } from 'svelte';
  import { Bell, CheckCheck, Trash2, X } from '@lucide/svelte';

  // Notification center (feature 14). Mount in the header / top of
  // Controls (parent wires). Polls lightly for the unread badge;
  // read/dismiss state is persisted by the backend sidecar, so it
  // survives restarts. Any failure = bell with no badge, never an
  // error banner. Labels are literal English for now; parent may i18n.
  interface NotificationItem {
    id: string;
    kind: 'install' | 'update' | 'error' | 'info';
    level: 'info' | 'success' | 'warning' | 'error';
    title: string;
    body: string;
    created_at: number;
    read_at: number | null;
    action: { label: string; url?: string; fix?: { id: string; label: string; panel?: string; endpoint?: string; method?: string } } | null;
  }

  let open = $state(false);
  let items = $state<NotificationItem[]>([]);
  let unread = $state(0);
  let busy = $state(false);

  async function api(path: string, init?: RequestInit) {
    const res = await fetch(path, { headers: { 'content-type': 'application/json' }, ...init });
    if (!res.ok) throw new Error(String(res.status));
    return res.json();
  }

  async function refresh() {
    try {
      const data = await api('/api/domain/notifications?limit=50');
      items = data.notifications ?? [];
      unread = data.unread_count ?? 0;
    } catch {
      /* backend not wired yet / offline: stay silent */
    }
  }

  onMount(() => {
    refresh();
    const timer = setInterval(refresh, 30000);
    return () => clearInterval(timer);
  });

  async function act(path: string, body?: unknown) {
    busy = true;
    try {
      await api(path, { method: 'POST', body: body === undefined ? undefined : JSON.stringify(body) });
      await refresh();
    } catch {
      /* keep current list; next poll reconciles */
    } finally {
      busy = false;
    }
  }

  async function runFix(item: NotificationItem) {
    const fix = item.action?.fix;
    if (!fix) return;
    busy = true;
    try {
      if (fix.endpoint) await api(fix.endpoint, { method: fix.method ?? 'POST' });
      if (fix.panel) window.dispatchEvent(new CustomEvent('forge:open-panel', { detail: fix.panel }));
      open = false;
    } catch { /* keep open; error stays visible */ } finally { busy = false; }
  }

  function when(ts: number) {
    return new Date(ts * 1000).toLocaleString();
  }
</script>

<div class="notification-center">
  <button
    class="icon-button bell"
    aria-label={unread > 0 ? `Notifications, ${unread} unread` : 'Notifications'}
    aria-expanded={open}
    onclick={() => { open = !open; if (open) refresh(); }}
  >
    <Bell size={17} />
    {#if unread > 0}<span class="badge">{unread > 99 ? '99+' : unread}</span>{/if}
  </button>

  {#if open}
    <div class="panel-popover" role="dialog" aria-label="Notifications">
      <div class="row header">
        <strong>Notifications</strong>
        <span class="spacer"></span>
        <button class="button small" disabled={busy || unread === 0} onclick={() => act('/api/domain/notifications/read-all')}>
          <CheckCheck size={14} />Mark all read
        </button>
        <button class="button small" disabled={busy || items.length === 0} onclick={() => act('/api/domain/notifications/clear', {})}>
          <Trash2 size={14} />Clear
        </button>
        <button class="icon-button" aria-label="Close notifications" onclick={() => (open = false)}><X size={15} /></button>
      </div>
      {#if items.length === 0}
        <p class="muted empty">No notifications. Installs, updates and errors will appear here.</p>
      {:else}
        <ul>
          {#each items as item (item.id)}
            <li class:unread={!item.read_at} class="level-{item.level}">
              <div class="item-main">
                <p class="title">{item.title}</p>
                {#if item.body}<p class="body">{item.body}</p>{/if}
                <p class="meta">{item.kind} · {when(item.created_at)}</p>
                {#if item.action?.fix}
                  <button class="button small" disabled={busy} onclick={() => runFix(item)}>{item.action.label}</button>
                {:else if item.action?.url}
                  <a href={item.action.url} target="_blank" rel="noreferrer">{item.action.label}</a>
                {/if}
              </div>
              <div class="item-actions">
                {#if !item.read_at}
                  <button class="button small" disabled={busy} onclick={() => act(`/api/domain/notifications/${item.id}/read`)}>Read</button>
                {/if}
                <button class="icon-button" aria-label="Dismiss notification" disabled={busy} onclick={() => act(`/api/domain/notifications/${item.id}/dismiss`)}>
                  <X size={14} />
                </button>
              </div>
            </li>
          {/each}
        </ul>
      {/if}
    </div>
  {/if}
</div>

<style>
  .notification-center { position: relative; display: inline-block; }
  .bell { position: relative; }
  .badge {
    position: absolute; top: -4px; right: -4px; min-width: 16px; height: 16px;
    padding: 0 4px; border-radius: 8px; font-size: 0.65rem; line-height: 16px;
    text-align: center; background: var(--danger, #b3261e); color: #fff;
  }
  .panel-popover {
    position: absolute; right: 0; top: calc(100% + 6px); z-index: 60;
    width: min(380px, 90vw); max-height: 70vh; overflow: auto;
    background: var(--surface); color: var(--text);
    border: 1px solid var(--border); border-radius: 8px;
    box-shadow: var(--shadow, 0 8px 24px rgb(0 0 0 / 0.25)); padding: 0.7rem;
  }
  .row { display: flex; align-items: center; gap: 0.4rem; flex-wrap: wrap; }
  .spacer { flex: 1; }
  .muted, .meta { color: var(--muted); }
  .empty { margin: 0.6rem 0 0.2rem; }
  ul { list-style: none; margin: 0.5rem 0 0; padding: 0; display: flex; flex-direction: column; gap: 0.4rem; }
  li {
    display: flex; gap: 0.5rem; padding: 0.55rem 0.65rem;
    border: 1px solid var(--border); border-left-width: 3px; border-radius: 6px;
  }
  li.unread { background: var(--accent-soft, transparent); }
  li.level-success { border-left-color: #187548; }
  li.level-warning { border-left-color: #b58900; }
  li.level-error { border-left-color: var(--danger, #b3261e); }
  .item-main { flex: 1; min-width: 0; }
  .item-main p { margin: 0 0 0.2rem; overflow-wrap: anywhere; }
  .title { font-weight: 600; }
  .meta { font-size: 0.75rem; }
  .item-actions { display: flex; flex-direction: column; gap: 0.3rem; align-items: flex-end; }
</style>
