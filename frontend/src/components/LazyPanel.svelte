<script lang="ts">
  import { AudioWaveform } from '@lucide/svelte';
  import type { Component } from 'svelte';

  // Collapsible section that loads its panel code only when first opened,
  // and isolates panel crashes so they can never blank the whole app.
  let { title, loader, id = '' }: { title: string; loader: () => Promise<{ default: Component }>; id?: string } = $props();
  let detailsEl = $state<HTMLDetailsElement | null>(null);

  let Panel = $state<Component | null>(null);
  let loadError = $state('');

  async function onToggle(event: Event) {
    const open = (event.currentTarget as HTMLDetailsElement).open;
    if (!open || Panel || loadError) return;
    try {
      Panel = (await loader()).default;
    } catch (error) {
      loadError = error instanceof Error ? error.message : String(error);
    }
  }
  $effect(() => {
    const handler = (e: Event) => {
      if ((e as CustomEvent).detail === id && detailsEl) {
        detailsEl.open = true;
        detailsEl.scrollIntoView({ behavior: 'smooth', block: 'start' });
      }
    };
    window.addEventListener('forge:open-panel', handler);
    return () => window.removeEventListener('forge:open-panel', handler);
  });
</script>

<details class="control-group" ontoggle={onToggle} bind:this={detailsEl} data-panel-id={id}>
  <summary><AudioWaveform size={17} />{title}</summary>
  <div class="control-group-body">
    {#if loadError}
      <p role="alert">This panel failed to load: {loadError}</p>
    {:else if Panel}
      <svelte:boundary>
        <Panel />
        {#snippet failed(error)}
          <p role="alert">
            This panel crashed and was isolated so the rest of the app keeps working:
            {error instanceof Error ? error.message : String(error)}
          </p>
        {/snippet}
      </svelte:boundary>
    {:else}
      <p>Loading…</p>
    {/if}
  </div>
</details>
