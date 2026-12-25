import { mount } from 'svelte';
import App from './App.svelte';
import LogWindow from './components/LogWindow.svelte';
import MiniPanel from './components/MiniPanel.svelte';
import './app.css';
import { initAppearance } from './lib/theme.svelte';

initAppearance();

const view = new URLSearchParams(location.search).get('view');
const target = document.getElementById('app')!;
target.replaceChildren(); // drop the inline splash from index.html
mount(view === 'log' ? LogWindow : view === 'mini' ? MiniPanel : App, { target });
