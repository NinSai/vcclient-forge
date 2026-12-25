<script lang="ts">
  import { onMount } from 'svelte';

  interface StartupStage { name: string; label: string; status: string; duration_ms: number | null }
  interface StartupState {
    ready: boolean; label: string; error: string | null;
    elapsed_ms: number | null; progress: number; stages: StartupStage[];
  }

  let { onready }: { onready: () => void } = $props();
  let startup = $state<StartupState | null>(null);
  let done = $state(false);

  onMount(() => {
    let cancelled = false;
    const finish = () => { if (!done) { done = true; onready(); } };
    const poll = async () => {
      while (!cancelled && !done) {
        try {
          const res = await fetch('/api/domain/startup', { cache: 'no-store' });
          if (!res.ok) return finish(); // older backend without the endpoint
          startup = (await res.json()) as StartupState;
          if (typeof startup?.ready !== 'boolean' || !Array.isArray(startup.stages)) return finish();
          if (startup.ready) return finish();
        } catch {
          return finish(); // dev server / no backend: keep previous behaviour
        }
        await new Promise((resolve) => setTimeout(resolve, 250));
      }
    };
    void poll();
    return () => { cancelled = true; };
  });
</script>

{#if !done}
  <div class="startup-splash" role="status" aria-live="polite">
    <div class="startup-card">
      <h1>VCClient <span>Forge</span></h1>
      <p class="startup-label">{startup?.error ? 'Startup failed' : (startup?.label ?? 'Starting…')}</p>
      <div class="startup-bar" aria-hidden="true">
        <div style:width="{Math.round((startup?.progress ?? 0) * 100)}%"></div>
      </div>
      {#if startup?.error}
        <p class="startup-error">{startup.error}</p>
      {:else if startup}
        <ul>
          {#each startup.stages as stage (stage.name)}
            <li class:done={stage.status === 'done'} class:running={stage.status === 'running'}>
              <span>{stage.label}</span>
              {#if stage.duration_ms !== null}<span>{Math.round(stage.duration_ms)} ms</span>{/if}
            </li>
          {/each}
        </ul>
        {#if startup.elapsed_ms !== null}<p class="startup-elapsed">{(startup.elapsed_ms / 1000).toFixed(1)}s</p>{/if}
      {/if}
    </div>
  </div>
{/if}

<style>
  .startup-splash {
    position: fixed; inset: 0; z-index: 1000; display: grid; place-items: center;
    background: var(--bg, #fafbfc); color: var(--text, #252a32); padding: 1rem;
  }
  .startup-card { width: min(26rem, 100%); }
  h1 { margin: 0 0 1.25rem; font-size: 1.6rem; }
  h1 span { color: var(--accent, #4077bb); }
  .startup-label { margin: 0 0 0.5rem; color: var(--muted, #6b7480); }
  .startup-bar { height: 0.5rem; border-radius: 999px; background: var(--surface-2, #e8edf2); overflow: hidden; }
  .startup-bar div { height: 100%; background: var(--accent, #4077bb); transition: width 0.25s ease; }
  ul { list-style: none; margin: 1rem 0 0; padding: 0; display: grid; gap: 0.35rem; }
  li { display: flex; justify-content: space-between; color: var(--muted, #6b7480); font-size: 0.9rem; opacity: 0.55; }
  li.running { opacity: 1; color: var(--text, #252a32); }
  li.done { opacity: 0.85; }
  .startup-error { color: var(--danger, #b3261e); overflow-wrap: anywhere; }
  .startup-elapsed { color: var(--muted, #6b7480); font-size: 0.85rem; }
</style>
