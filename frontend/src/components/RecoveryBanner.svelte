<script lang="ts">
  import { onMount } from 'svelte';
  import { useSession } from '../lib/session.svelte';
  import { useUi } from '../lib/ui.svelte';

  // Crash/session recovery offer. Mount near the top of Controls (outside
  // any LazyPanel) so it is seen without opening a panel; wrap in
  // <svelte:boundary> like LazyPanel does. Labels literal English for now;
  // parent may move them into ui.svelte.ts i18n (forge.* keys).
  const ui = useUi();
  const session = useSession();

  interface Offer {
    saved_at: string | null;
    model_id: string | null;
    scene: { id: string; name: string } | null;
    input_mode: string | null;
    pass_through: boolean | null;
  }

  let offer = $state<Offer | null>(null);
  let busy = $state(false);
  let message = $state('');

  async function api(path: string, init?: RequestInit) {
    const res = await fetch(path, { headers: { 'content-type': 'application/json' }, ...init });
    if (!res.ok) {
      const body = await res.json().catch(() => null);
      throw new Error(body?.message ?? String(res.status));
    }
    return res.json();
  }

  async function refresh() {
    try {
      offer = (await api('/api/domain/session-recovery')).offer ?? null;
    } catch {
      offer = null; // no banner if the endpoint is not wired yet
    }
  }

  async function restore() {
    busy = true;
    message = '';
    try {
      await api('/api/domain/session-recovery/restore', { method: 'POST' });
      offer = null;
      session.flush();
    } catch (error) {
      // Offer stays pending server-side; user can retry or dismiss.
      message = error instanceof Error ? error.message : ui.t('forge.domain_error');
    } finally {
      busy = false;
    }
  }

  async function dismiss() {
    busy = true;
    try {
      await api('/api/domain/session-recovery/dismiss', { method: 'POST' });
      offer = null;
    } catch {
      message = ui.t('forge.domain_error');
    } finally {
      busy = false;
    }
  }

  onMount(refresh);
</script>

{#if offer}
  <div class="recovery-banner" role="alert">
    <p>
      <strong>Previous session ended unexpectedly.</strong>
      Restore
      {#if offer.scene}scene “{offer.scene.name}”{:else}model {offer.model_id ?? '?'}{/if}
      {#if offer.saved_at}<span class="muted">(saved {new Date(offer.saved_at).toLocaleString()})</span>{/if}?
    </p>
    <div class="row">
      <button class="button small" disabled={busy} onclick={restore}>Restore session</button>
      <button class="button small" disabled={busy} onclick={dismiss}>Dismiss</button>
    </div>
    {#if message}<p class="muted">{message}</p>{/if}
  </div>
{/if}

<style>
  .recovery-banner {
    display: flex; flex-direction: column; gap: 0.4rem;
    padding: 0.6rem 0.8rem; margin-bottom: 0.6rem;
    border: 1px solid var(--border, #8884); border-radius: 8px;
  }
  .recovery-banner p { margin: 0; }
  .row { display: flex; gap: 0.5rem; }
</style>
