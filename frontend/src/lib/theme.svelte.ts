// Appearance store: theme mode (system/light/dark), accent colour and
// compact layout. Persisted in localStorage only — backend settings are
// audio/session state, and appearance must also work in the mini/log
// windows and before the backend answers. A `storage` listener keeps
// every open window in sync.
//
// Applying: `applyAppearance()` (called by every setter and by
// `initAppearance()`) writes to <html>:
//   data-theme="light|dark"   (resolved; app.css keys its variables off it)
//   data-theme-mode="system|light|dark"
//   class "compact"           (app.css compact rules key off :root.compact)
//   inline --accent / --accent-soft / --accent-deep /
//          --segment-selected / --segment-selected-text  (only when a
//          custom accent is chosen; removed for the theme default)
//
// Parent wiring: call `initAppearance()` once in App.svelte (or main.ts)
// so the saved appearance applies before first paint of the panels, not
// only when AppearancePanel is opened. AppearancePanel also calls it on
// mount as a safety net; it is idempotent.

export type ThemeMode = 'system' | 'light' | 'dark';
export type ResolvedTheme = 'light' | 'dark';

export const appearanceStorageKey = 'vcclient-forge.appearance.v1';
// Pre-existing UI preferences (language/theme/confirmPassthrough). Read
// once for migration so an explicit light/dark choice made with the old
// header toggle is honoured instead of silently switching to system.
const legacyUiStorageKey = 'vcclient-forge.ui-preferences.v1';

/** Accent presets offered by AppearancePanel. `null` accent = theme default. */
export const accentPresets = [
  { name: 'Forge blue', value: '#4077bb' },
  { name: 'Violet', value: '#7c5cd6' },
  { name: 'Teal', value: '#0e7c86' },
  { name: 'Green', value: '#2e7d4f' },
  { name: 'Amber', value: '#b7791f' },
  { name: 'Rose', value: '#c2456e' },
  { name: 'Red', value: '#b3261e' },
] as const;

/** Effective accent when none is chosen (mirrors --accent in app.css). */
export const defaultAccent: Record<ResolvedTheme, string> = {
  light: '#4077bb',
  dark: '#8fb9f0',
};

// Surface colours the accent must stay readable on (mirrors --surface).
const surface: Record<ResolvedTheme, string> = { light: '#ffffff', dark: '#1b212b' };

interface AppearancePrefs {
  mode: ThemeMode;
  accent: string | null;
  compact: boolean;
}

function isHexColour(value: unknown): value is string {
  return typeof value === 'string' && /^#[0-9a-f]{6}$/i.test(value);
}

function loadPrefs(): AppearancePrefs {
  try {
    const stored: unknown = JSON.parse(localStorage.getItem(appearanceStorageKey) ?? 'null');
    if (stored && typeof stored === 'object' && !Array.isArray(stored)) {
      const value = stored as Record<string, unknown>;
      return {
        mode: value.mode === 'light' || value.mode === 'dark' ? value.mode : 'system',
        accent: isHexColour(value.accent) ? value.accent.toLowerCase() : null,
        compact: value.compact === true,
      };
    }
    const legacy: unknown = JSON.parse(localStorage.getItem(legacyUiStorageKey) ?? 'null');
    if (legacy && typeof legacy === 'object' && !Array.isArray(legacy)) {
      const theme = (legacy as Record<string, unknown>).theme;
      if (theme === 'light' || theme === 'dark') return { mode: theme, accent: null, compact: false };
    }
  } catch { /* Storage unavailable/invalid: fall through to defaults. */ }
  return { mode: 'system', accent: null, compact: false };
}

// --- Colour helpers (hex <-> hsl, WCAG contrast) ---------------------------

type Rgb = [number, number, number];

function hexToRgb(hex: string): Rgb {
  return [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16)) as Rgb;
}

function rgbToHex([r, g, b]: Rgb): string {
  return '#' + [r, g, b].map(v => Math.round(Math.min(255, Math.max(0, v))).toString(16).padStart(2, '0')).join('');
}

function rgbToHsl([r, g, b]: Rgb): [number, number, number] {
  r /= 255; g /= 255; b /= 255;
  const max = Math.max(r, g, b), min = Math.min(r, g, b), l = (max + min) / 2;
  if (max === min) return [0, 0, l];
  const d = max - min;
  const s = l > 0.5 ? d / (2 - max - min) : d / (max + min);
  const h = max === r ? ((g - b) / d + (g < b ? 6 : 0)) : max === g ? (b - r) / d + 2 : (r - g) / d + 4;
  return [h / 6, s, l];
}

function hslToRgb([h, s, l]: [number, number, number]): Rgb {
  if (s === 0) return [l * 255, l * 255, l * 255];
  const q = l < 0.5 ? l * (1 + s) : l + s - l * s, p = 2 * l - q;
  const channel = (t: number) => {
    t = ((t % 1) + 1) % 1;
    if (t < 1 / 6) return p + (q - p) * 6 * t;
    if (t < 1 / 2) return q;
    if (t < 2 / 3) return p + (q - p) * (2 / 3 - t) * 6;
    return p;
  };
  return [channel(h + 1 / 3) * 255, channel(h) * 255, channel(h - 1 / 3) * 255];
}

function luminance([r, g, b]: Rgb): number {
  const f = (v: number) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; };
  return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
}

function contrast(a: Rgb, b: Rgb): number {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}

/** Shift lightness until `hex` reaches `target` contrast against `against`. */
function adjustForContrast(hex: string, against: string, target: number, theme: ResolvedTheme): string {
  const againstRgb = hexToRgb(against);
  let [h, s, l] = rgbToHsl(hexToRgb(hex));
  for (let i = 0; i < 60 && contrast(hslToRgb([h, s, l]), againstRgb) < target; i++) {
    l += theme === 'dark' ? 0.02 : -0.02;
    if (l <= 0 || l >= 1) { l = Math.min(1, Math.max(0, l)); break; }
  }
  return rgbToHex(hslToRgb([h, s, l]));
}

function mix(hex: string, other: string, weight: number): string {
  const a = hexToRgb(hex), b = hexToRgb(other);
  return rgbToHex(a.map((v, i) => v * weight + b[i] * (1 - weight)) as Rgb);
}

/**
 * Derive the CSS variables for a user-picked accent in one theme.
 * --accent doubles as text colour (links, headings, notices), so it is
 * darkened/lightened until it reads at >= 4.5:1 on the surface; the
 * filled segment/primary-button colour keeps the picked hue and gets
 * whichever of black/white text contrasts better (always >= ~4.58:1).
 */
export function accentVariables(accent: string, theme: ResolvedTheme): Record<string, string> {
  const segment = adjustForContrast(accent, surface[theme], 1.8, theme);
  const segmentRgb = hexToRgb(segment);
  return {
    '--accent': adjustForContrast(accent, surface[theme], 4.5, theme),
    '--accent-soft': mix(accent, surface[theme], theme === 'dark' ? 0.28 : 0.13),
    '--accent-deep': mix(accent, '#000000', theme === 'dark' ? 0.55 : 0.72),
    '--segment-selected': segment,
    '--segment-selected-text': contrast(segmentRgb, [255, 255, 255]) >= contrast(segmentRgb, [0, 0, 0]) ? '#ffffff' : '#11151c',
  };
}

// --- Store ------------------------------------------------------------------

const accentVarNames = ['--accent', '--accent-soft', '--accent-deep', '--segment-selected', '--segment-selected-text'];

export class AppearanceState {
  private initial = loadPrefs();
  mode = $state<ThemeMode>(this.initial.mode);
  accent = $state<string | null>(this.initial.accent);
  compact = $state(this.initial.compact);
  private systemDark = $state(
    typeof matchMedia !== 'undefined' && matchMedia('(prefers-color-scheme: dark)').matches,
  );

  get resolvedTheme(): ResolvedTheme {
    return this.mode === 'system' ? (this.systemDark ? 'dark' : 'light') : this.mode;
  }

  /** Accent actually in effect (picked colour, or the theme default). */
  get effectiveAccent(): string {
    return this.accent ?? defaultAccent[this.resolvedTheme];
  }

  setMode(mode: ThemeMode) { this.mode = mode; this.persist(); this.apply(); }
  setAccent(accent: string | null) {
    this.accent = isHexColour(accent) ? accent.toLowerCase() : null;
    this.persist(); this.apply();
  }
  setCompact(compact: boolean) { this.compact = compact; this.persist(); this.apply(); }
  toggleCompact() { this.setCompact(!this.compact); }
  /** Header sun/moon button: flip to the explicit opposite of what's shown. */
  toggleTheme() { this.setMode(this.resolvedTheme === 'dark' ? 'light' : 'dark'); }

  private persist() {
    try {
      localStorage.setItem(appearanceStorageKey, JSON.stringify({
        mode: this.mode, accent: this.accent, compact: this.compact,
      }));
    } catch { /* Keep the UI usable if storage is unavailable. */ }
  }

  apply() {
    if (typeof document === 'undefined') return;
    const root = document.documentElement;
    const theme = this.resolvedTheme;
    root.dataset.theme = theme;
    root.dataset.themeMode = this.mode;
    root.classList.toggle('compact', this.compact);
    if (this.accent) {
      for (const [name, value] of Object.entries(accentVariables(this.accent, theme))) {
        root.style.setProperty(name, value);
      }
    } else {
      for (const name of accentVarNames) root.style.removeProperty(name);
    }
  }

  /** Re-read prefs (another window changed them) and re-apply. */
  reload() {
    const prefs = loadPrefs();
    this.mode = prefs.mode;
    this.accent = prefs.accent;
    this.compact = prefs.compact;
    this.apply();
  }

  /** Internal: called by initAppearance when the OS scheme flips. */
  setSystemDark(dark: boolean) {
    this.systemDark = dark;
    if (this.mode === 'system') this.apply();
  }
}

/** Singleton; import this everywhere instead of constructing your own. */
export const appearance = new AppearanceState();

let initialised = false;

/**
 * Apply the saved appearance and start listening for OS scheme changes
 * and cross-window updates. Idempotent; safe to call from App, main.ts
 * and AppearancePanel. Returns a cleanup function (mainly for tests).
 */
export function initAppearance(): () => void {
  if (typeof window === 'undefined') return () => {};
  appearance.apply();
  if (initialised) return () => {};
  initialised = true;

  const query = matchMedia('(prefers-color-scheme: dark)');
  appearance.setSystemDark(query.matches);
  const onScheme = (event: MediaQueryListEvent) => appearance.setSystemDark(event.matches);
  query.addEventListener('change', onScheme);

  const onStorage = (event: StorageEvent) => {
    if (event.key === appearanceStorageKey || event.key === null) appearance.reload();
  };
  window.addEventListener('storage', onStorage);

  return () => {
    query.removeEventListener('change', onScheme);
    window.removeEventListener('storage', onStorage);
    initialised = false;
  };
}
