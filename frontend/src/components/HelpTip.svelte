<script lang="ts">
  // Accessible plain-English help tooltip (QOL 11).
  //
  //   <span>Pitch <HelpTip tip="pitch" /></span>
  //   <HelpTip tip="chunk" placement="above" align="end" />
  //
  // Behaviour: shows on hover and on keyboard focus, toggles pinned-open
  // on click/tap (touch has no hover), Escape dismisses, blur/leave
  // closes. The "?" button carries aria-describedby -> role="tooltip",
  // so screen readers announce the text when the button is focused.
  // Place it next to a control's label, NOT inside a <label> wrapping
  // the input, or clicking "?" would also toggle that control.
  // `align="end"` for controls near the right edge, `placement="above"`
  // near the bottom; there is no portal/flip logic, and an ancestor with
  // overflow:hidden can clip the bubble.
  import { tooltipContent, type TooltipContent, type TooltipKey } from '../lib/tooltips';

  let {
    tip,
    label,
    placement = 'below',
    align = 'start',
  }: {
    tip: TooltipKey | TooltipContent;
    /** Overrides the help button's aria-label (default: "Help: <title>"). */
    label?: string;
    placement?: 'above' | 'below';
    align?: 'start' | 'end';
  } = $props();

  const content = $derived(tooltipContent(tip));
  const tooltipId = $props.id();
  let hovered = $state(false);
  let focused = $state(false);
  let pinned = $state(false);
  let dismissed = $state(false);
  const open = $derived(!dismissed && (hovered || focused || pinned));
</script>

<span class="help-tip">
  <button
    type="button"
    class="help-tip-button"
    onmouseenter={() => { hovered = true; dismissed = false; }}
    onmouseleave={() => { hovered = false; if (!focused) dismissed = false; }}
    aria-label={label ?? `Help: ${content.title}`}
    aria-describedby={tooltipId}
    aria-expanded={open}
    onclick={() => { pinned = !pinned; dismissed = false; }}
    onfocus={() => { focused = true; dismissed = false; }}
    onblur={() => { focused = false; pinned = false; dismissed = false; }}
    onkeydown={event => {
      if (event.key === 'Escape' && open) {
        event.preventDefault();
        event.stopPropagation();
        pinned = false;
        dismissed = true;
      }
    }}
  ><span aria-hidden="true">?</span></button>
  <span
    id={tooltipId}
    role="tooltip"
    class="help-tip-bubble"
    class:open
    class:above={placement === 'above'}
    class:end={align === 'end'}
  >
    <strong>{content.title}</strong>
    <span>{content.what}</span>
    <span><em>Typical:</em> {content.typical}</span>
    <span><em>When to change:</em> {content.when}</span>
  </span>
</span>

<style>
  .help-tip { position: relative; display: inline-flex; vertical-align: middle; }
  .help-tip-button {
    display: inline-flex; align-items: center; justify-content: center;
    width: 1.15rem; height: 1.15rem; padding: 0; margin-inline-start: 0.3rem;
    border: 1px solid var(--border); border-radius: 50%;
    background: var(--surface-soft); color: var(--muted);
    font-size: 0.72rem; font-weight: 650; line-height: 1; cursor: help;
  }
  .help-tip-button:hover, .help-tip-button:focus-visible {
    color: var(--accent); border-color: var(--accent); background: var(--accent-soft);
  }
  .help-tip-button:focus-visible { outline: 3px solid var(--accent); outline-offset: 2px; }
  .help-tip-bubble {
    position: absolute; z-index: 30; top: calc(100% + 6px); inset-inline-start: 0;
    display: flex; flex-direction: column; gap: 0.35rem;
    width: max-content; max-width: min(300px, 78vw);
    padding: 0.6rem 0.7rem; border: 1px solid var(--border); border-radius: 6px;
    background: var(--surface); color: var(--text); box-shadow: var(--shadow);
    font-size: 0.8rem; font-weight: 400; line-height: 1.5; text-align: start;
    white-space: normal; visibility: hidden; opacity: 0; pointer-events: none;
    transition: opacity 120ms ease, visibility 120ms;
  }
  .help-tip-bubble.above { top: auto; bottom: calc(100% + 6px); }
  .help-tip-bubble.end { inset-inline-start: auto; inset-inline-end: 0; }
  .help-tip-bubble.open { visibility: visible; opacity: 1; }
  .help-tip-bubble em { font-style: normal; font-weight: 650; color: var(--muted); }
  @media (prefers-reduced-motion: reduce) {
    .help-tip-bubble { transition: none; }
  }
</style>
