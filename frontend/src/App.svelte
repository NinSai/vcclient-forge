<script lang="ts">
  import { Sun, Moon, AudioLines } from '@lucide/svelte';
  import { onMount } from 'svelte';
  import Models from './components/Models.svelte';
  import Controls from './components/Controls.svelte';
  import Advanced from './components/Advanced.svelte';
  import StartupSplash from './components/StartupSplash.svelte';
  import ConfigurationStatus from './components/ConfigurationStatus.svelte';
  import { provideUi, languages } from './lib/ui.svelte';
  import { provideCatalog } from './lib/catalog.svelte';
  import { provideSession } from './lib/session.svelte';
  import { appearance } from './lib/theme.svelte';
  const ui = provideUi();
  const catalog = provideCatalog();
  const session = provideSession(catalog);

  let backendReady = $state(false);
  onMount(() => () => session.dispose());
  const onBackendReady = () => {
    backendReady = true;
    void session.mount();
  };

  $effect(() => {
    document.documentElement.lang = ui.language;
    document.documentElement.dir = ui.language === 'ar' ? 'rtl' : 'ltr';
    ui.savePreferences();
  });
</script>

{#if !backendReady}<StartupSplash onready={onBackendReady} />{/if}
<div class="app-shell">
  <header class="app-header">
    <div class="brand"><AudioLines size={29} /><h1>VCClient <span>Forge</span></h1></div>
    <div class="header-actions">
      <select aria-label={ui.t('forge.language')} bind:value={ui.language}>
        {#each languages as [code, name]}<option value={code}>{name}</option>{/each}
      </select>
      <button class="icon-button" aria-label={ui.t('forge.theme')} onclick={() => appearance.toggleTheme()}>
        {#if appearance.resolvedTheme === 'light'}<Moon size={20} />{:else}<Sun size={20} />{/if}
      </button>
    </div>
  </header>
  <main>
    <ConfigurationStatus />
    <Models />
    <section class="panel conversion-panel"><Controls /></section>
    <Advanced />
  </main>
</div>
