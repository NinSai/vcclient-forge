<script lang="ts">
  import { onMount } from 'svelte';
  import { Monitor, Sun, Moon, RotateCcw } from '@lucide/svelte';
  import { appearance, accentPresets, initAppearance, type ThemeMode } from '../lib/theme.svelte';

  // Theme (system/light/dark), accent colour and compact layout.
  // Labels are literal English for now, like the other new panels;
  // parent may move them into ui.svelte.ts i18n (forge.* keys) on
  // integrate. Deliberately does not useUi(), so it can also mount in
  // the mini/log windows or the header where no UiState context exists.
  // Mounting is enough to apply the saved appearance (onMount below),
  // but the parent should still initAppearance() in App/main so the
  // theme applies before this panel is ever opened.

  onMount(() => { initAppearance(); });

  const modes: { value: ThemeMode; label: string; icon: typeof Monitor }[] = [
    { value: 'system', label: 'System', icon: Monitor },
    { value: 'light', label: 'Light', icon: Sun },
    { value: 'dark', label: 'Dark', icon: Moon },
  ];
</script>

<section class="appearance-panel" aria-label="Appearance">
  <fieldset class="group">
    <legend>Theme</legend>
    <div class="segmented" role="group" aria-label="Theme">
      {#each modes as mode}
        <button type="button" class="button small seg" aria-pressed={appearance.mode === mode.value}
          onclick={() => appearance.setMode(mode.value)}>
          <mode.icon size={15} />{mode.label}
        </button>
      {/each}
    </div>
    {#if appearance.mode === 'system'}
      <p class="muted hint">Following your system ({appearance.resolvedTheme}).</p>
    {/if}
  </fieldset>

  <fieldset class="group">
    <legend>Accent colour</legend>
    <div class="swatches">
      {#each accentPresets as preset}
        <button type="button" class="swatch" style:background={preset.value}
          aria-label={preset.name} title={preset.name}
          aria-pressed={appearance.accent === preset.value}
          onclick={() => appearance.setAccent(preset.value)}></button>
      {/each}
      <label class="custom" title="Custom colour">
        <input type="color" aria-label="Custom accent colour" value={appearance.effectiveAccent}
          oninput={event => appearance.setAccent(event.currentTarget.value)} />
      </label>
      <button type="button" class="button small" disabled={appearance.accent === null}
        onclick={() => appearance.setAccent(null)}>
        <RotateCcw size={14} />Default
      </button>
      <span class="muted hex">{appearance.effectiveAccent}</span>
    </div>
    <p class="muted hint">
      Text and button colours are adjusted automatically so the accent stays
      readable in both themes.
    </p>
    <div class="preview" aria-hidden="true">
      <span class="button small action-primary">Primary</span>
      <span class="preview-link">Accent text</span>
      <span class="tag">Tag</span>
    </div>
  </fieldset>

  <fieldset class="group">
    <legend>Layout</legend>
    <label class="check-field compact-toggle">
      <input type="checkbox" checked={appearance.compact}
        onchange={event => appearance.setCompact(event.currentTarget.checked)} />
      Compact mode
    </label>
    <p class="muted hint">
      Essentials only: model, voice controls, transport and meters, with
      tighter spacing. Secondary panels are hidden until you turn this off.
    </p>
  </fieldset>
</section>

<style>
  .appearance-panel { display: flex; flex-direction: column; gap: 16px; }
  .group { border: 0; margin: 0; padding: 0; min-width: 0; }
  .group legend { padding: 0; margin-bottom: 8px; font-size: .83rem; font-weight: 600; }
  .hint { font-size: .78rem; line-height: 1.5; margin-top: 7px; }
  .segmented { display: flex; flex-wrap: wrap; gap: 6px; }
  /* Beat the global yellow aria-pressed toggle style in app.css. */
  .appearance-panel .seg[aria-pressed='true'] {
    background: var(--segment-selected); border-color: var(--segment-selected);
    color: var(--segment-selected-text);
  }
  .swatches { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
  .swatch {
    width: 28px; height: 28px; border-radius: 50%; padding: 0;
    border: 2px solid var(--border);
  }
  .swatch[aria-pressed='true'] { border-color: var(--text); box-shadow: 0 0 0 2px var(--surface), 0 0 0 4px var(--accent); }
  .custom { display: inline-flex; }
  .custom input[type='color'] {
    width: 34px; height: 30px; padding: 2px; cursor: pointer;
    border: 1px solid var(--border); border-radius: 5px; background: var(--surface);
  }
  .hex { font-size: .78rem; font-variant-numeric: tabular-nums; }
  .preview { display: flex; align-items: center; gap: 12px; margin-top: 10px; }
  .preview-link { color: var(--accent); font-size: .82rem; text-decoration: underline; text-underline-offset: 2px; }
  .compact-toggle { margin: 0; color: var(--text); }
</style>
