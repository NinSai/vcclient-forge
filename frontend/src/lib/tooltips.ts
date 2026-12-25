// Plain-English tooltip registry (QOL 11).
//
// One entry per user-facing control: what it does, the range people
// normally use, and when to change it. Ranges were audited against the
// actual sliders/selects in Controls, VoiceControls, NoiseSettings,
// AudioSettings, DomainPanel (output effects), CleanupMorphPanel,
// TransmitPanel, AnonymizerPanel, AccentPanel, RoutingPanel and
// PerfProfilesPanel — if a slider's min/max changes, update its entry.
//
// Usage (parent wiring; this module edits no existing component):
//   import HelpTip from './HelpTip.svelte';
//   <span>Pitch <HelpTip tip="pitch" /></span>
// HelpTip renders its own focusable "?" button whose aria-describedby
// points at the tooltip, so no change to RangeField/GainSlider/LogSlider
// is needed. TOOLTIP_WIRING below is the attach list: which existing
// control gets which key. Strings are literal English for now, matching
// the newer panels (Transmit/Mini/PerfProfiles); move them into
// ui.svelte.ts i18n when those panels are internationalised.

export interface TooltipContent {
  /** Short control name, used for the help button's aria-label. */
  title: string;
  /** What it does, in plain English. */
  what: string;
  /** The range most people end up using (not just the slider limits). */
  typical: string;
  /** When to change it, and what symptom points here. */
  when: string;
}

export const TOOLTIPS = {
  // --- Voice (VoiceControls.svelte, Models.svelte) ---
  pitch: {
    title: 'Pitch',
    what: 'Shifts how high or low the converted voice sounds, in semitones (12 = one octave). 0 keeps the target voice at its natural pitch.',
    typical: 'Usually −12 to +12; small moves of 1–4 already change the character a lot.',
    when: 'Raise it if the voice sounds too deep for the character, lower it if it sounds squeaky or strained. Extreme values sound artificial.',
  },
  inputPitch: {
    title: 'Input pitch',
    what: 'Tells the converter how high or low YOUR voice is relative to the target, so it can correct before converting. It does not change the output pitch directly.',
    typical: '−12 to +12 semitones; leave at 0 unless your voice is much deeper or higher than the target voice.',
    when: 'Change it when conversion sounds warbly or octave-jumps even though Pitch looks right.',
  },
  formant: {
    title: 'Formant shift',
    what: 'Changes the size/body of the voice without changing its pitch — lower sounds bigger and chestier, higher sounds smaller and brighter.',
    typical: '−3 to +3; most people stay within −1 to +1.',
    when: 'Use it to make a voice sound more masculine/feminine or younger/older without the chipmunk effect of pitch alone.',
  },
  indexRatio: {
    title: 'Index ratio',
    what: 'How strongly the voice is pulled toward the target speaker’s recorded timbre (the model’s index file). Higher = more like the target, less like you.',
    typical: '0–100%; often 50–80%. 0 ignores the index entirely.',
    when: 'Raise it if the result still sounds too much like you; lower it if you hear metallic artefacts, mumbling, or the voice “swallowing” words.',
  },
  pitchEstimator: {
    title: 'Pitch estimator',
    what: 'The algorithm that tracks your voice’s pitch (RMVPE or FCPE). It affects stability and CPU/GPU load, not the target voice itself.',
    typical: 'RMVPE is the safe default; FCPE can be faster on some hardware.',
    when: 'Switch if you hear octave jumps, crackle on high notes, or need lower latency — and compare. Change it while conversion is stopped.',
  },
  boostMode: {
    title: 'Boost mode',
    what: 'A faster conversion path that trades some flexibility (index ratio and formant are restricted) for lower latency/load.',
    typical: 'Off for best quality; on when your PC struggles to keep up.',
    when: 'Turn it on if audio stutters or the buffer keeps growing; turn it off if you need index/formant control.',
  },

  // --- Inference / latency (Controls.svelte, DomainPanel) ---
  chunk: {
    title: 'Chunk size',
    what: 'How much audio is converted at a time, in seconds. Smaller chunks = less delay before others hear you, but more work per second and more risk of glitches.',
    typical: '0.05–1 s; around 0.1–0.3 s suits live chat on a decent GPU.',
    when: 'Lower it if conversation feels laggy; raise it if you hear stutter, dropouts, or the input buffer keeps climbing.',
  },
  extraFrames: {
    title: 'Extra context',
    what: 'Extra surrounding audio given to the model as context for each chunk. More context = smoother, more stable conversion, at the cost of delay.',
    typical: '0.01–2 s; a few tenths of a second is normal.',
    when: 'Raise it if word beginnings/ends sound clipped or unstable; lower it when chasing the lowest latency.',
  },
  computeDevice: {
    title: 'Compute device',
    what: 'Which processor runs the voice conversion — your GPU (fastest) or CPU (slow, fallback only).',
    typical: 'Your discrete GPU if you have one.',
    when: 'Change it if conversion is too slow, the GPU is busy with a game, or the listed device errors on start.',
  },
  adaptiveQuality: {
    title: 'Adaptive quality',
    what: 'Lets the app shrink the chunk automatically when your PC has spare capacity, and grow it again under load, instead of glitching.',
    typical: 'On for live use; off if you want fixed, predictable latency.',
    when: 'Turn it off when measuring latency or if you notice the delay changing mid-session.',
  },

  // --- Volume (Controls.svelte GainSliders) ---
  inputGain: {
    title: 'Input volume',
    what: 'How loud your microphone is before conversion. 1.00 means unchanged; 2.00 is twice as loud. This is the single most important level to get right.',
    typical: '0–10, but most setups land near 0.8–1.5. Aim for speech peaks well below the top of the input meter.',
    when: 'Raise it if the converted voice is quiet or the noise gate keeps cutting you off; lower it if the input meter hits the red (clipping = harsh distortion that cannot be undone).',
  },
  outputGain: {
    title: 'Output volume',
    what: 'How loud the converted voice is when it leaves the app, toward Discord/OBS/your monitor. 1.00 means unchanged.',
    typical: '0–10, usually near 1.0. Set input gain correctly first, then trim here.',
    when: 'Raise it if others say you are quiet despite a healthy input meter; lower it if the output meter clips or listeners hear distortion.',
  },
  autoGainControl: {
    title: 'Auto gain control',
    what: 'Lets the browser automatically ride your microphone level up and down (client mode only).',
    typical: 'Off when you set input volume yourself; on only for a quick, hands-off setup.',
    when: 'Turn it off if your volume pumps, background noise swells in pauses, or the input slider seems to fight you.',
  },

  // --- Devices / routing basics (AudioSettings.svelte) ---
  inputMode: {
    title: 'Mode (server / client)',
    what: 'Server mode: the backend captures your mic and plays the converted voice (needed for virtual-cable apps like Discord). Client mode: your browser does the audio, mainly for previewing.',
    typical: 'Server mode for real use with other apps; client mode for a quick listen.',
    when: 'Switch to server mode if Discord/OBS cannot see or hear the converted voice.',
  },
  inputDevice: {
    title: 'Input device',
    what: 'The microphone the app listens to.',
    typical: 'Your real microphone — not a virtual cable or “Stereo Mix”.',
    when: 'Change it if the input meter never moves, or the wrong mic (webcam, headset) is being picked up.',
  },
  outputDevice: {
    title: 'Output device',
    what: 'Where the converted voice is sent. For Discord/OBS this is normally a virtual audio cable, which the other app then selects as its microphone.',
    typical: 'A virtual cable (e.g. VB-CABLE) for other apps; your speakers/headphones only for testing.',
    when: 'Change it if other apps hear your real voice, silence, or an echo loop.',
  },
  monitorDevice: {
    title: 'Monitor device',
    what: 'Where YOU hear your converted voice while speaking. Use headphones — speakers feed back into the microphone.',
    typical: 'Your headphones, or off if you do not want to hear yourself.',
    when: 'Change it if you cannot hear yourself, or you hear howling/echo (that means monitor audio is reaching the mic).',
  },
  sampleRate: {
    title: 'Sample rate',
    what: 'How many audio samples per second the device runs at. Mismatched rates between devices can cause crackle or pitch/speed problems.',
    typical: 'Auto, or 48000 Hz to match Discord/OBS and most virtual cables.',
    when: 'Set it explicitly if you hear crackling, robotic audio, or the other app refuses the device.',
  },
  passthrough: {
    title: 'Passthrough',
    what: 'Sends your real, unconverted voice to the output instead of the converted one.',
    typical: 'Off during normal converted use.',
    when: 'Use it to check your mic/routing, or to speak as yourself briefly without stopping conversion.',
  },

  // --- Noise (NoiseSettings.svelte) ---
  rnnoise: {
    title: 'RNNoise suppression',
    what: 'AI noise removal on your microphone before conversion — cuts fans, keyboard, and room noise while keeping speech.',
    typical: 'On in a noisy room; off in a quiet, treated room for the cleanest voice.',
    when: 'Turn it on if listeners hear background noise; turn it off if your voice sounds watery, muffled, or consonants get eaten.',
  },
  noiseGate: {
    title: 'Noise gate',
    what: 'Mutes the microphone whenever you are quieter than the threshold, so silence between sentences is actually silent.',
    typical: 'On for live chat/streaming; off for recording where you will edit later.',
    when: 'Turn it on if room noise leaks between words; off (or lower the threshold) if soft speech gets chopped.',
  },
  noiseGateThreshold: {
    title: 'Noise gate threshold',
    what: 'How loud you must be before the gate opens. Higher (closer to 0 dB) = stricter; lower = lets quieter sounds through.',
    typical: '−100 to 0 dB; most voices work around −50 to −35 dB. Watch the input meter: set it just above your room noise.',
    when: 'Raise it if fans/keyboard open the gate; lower it if the start of words is cut off or quiet speech never gets through.',
  },
  highPassFilter: {
    title: 'High-pass filter',
    what: 'Removes low rumble below the cutoff — desk thumps, fan hum, mic handling noise — before conversion.',
    typical: 'On for most microphones.',
    when: 'Turn it on if the voice sounds boomy or rumbly; off if it sounds thin.',
  },
  highPassCutoff: {
    title: 'High-pass cutoff',
    what: 'Frequencies below this are removed. Higher removes more bass from your voice as well as more rumble.',
    typical: '20–200 Hz; 60–100 Hz suits most voices.',
    when: 'Raise it for persistent rumble; lower it if a deep voice loses its body.',
  },
  lowPassFilter: {
    title: 'Low-pass filter',
    what: 'Removes very high frequencies above the cutoff — hiss and harsh sibilance — before conversion.',
    typical: 'Off, or on only when hiss is a problem.',
    when: 'Turn it on for constant hiss/whine; off if the voice sounds dull or muffled.',
  },
  lowPassCutoff: {
    title: 'Low-pass cutoff',
    what: 'Frequencies above this are removed. Lower = duller but less hiss.',
    typical: '3500–15000 Hz; 8000–12000 Hz when used at all.',
    when: 'Lower it until hiss fades, then stop — going further just muffles speech.',
  },
  echoCancellation: {
    title: 'Echo cancellation',
    what: 'Browser processing that tries to remove speaker sound leaking into your mic (client mode only).',
    typical: 'Off with headphones; on only if you must use speakers in client mode.',
    when: 'Turn it off if your voice sounds processed or drops out — headphones fix echo better.',
  },
  clientNoiseSuppression: {
    title: 'Browser noise suppression',
    what: 'The browser’s built-in noise removal (client mode only). Stacking it with RNNoise usually hurts quality.',
    typical: 'Off if RNNoise is on; on only as a quick client-mode cleanup.',
    when: 'Turn it off if speech sounds watery or gated in client mode.',
  },

  // --- Output effects (DomainPanel.svelte, VstPanel.svelte) ---
  outputEffects: {
    title: 'Output effects',
    what: 'A small mastering chain (EQ, compressor, limiter, loudness) applied to the converted voice on its way out.',
    typical: 'Off for a clean, unprocessed voice; on when streaming or when the voice needs polish.',
    when: 'Turn it on to fix a dull/boomy/harsh converted voice or uneven loudness; off to hear the raw model.',
  },
  eqLow: {
    title: 'EQ — low',
    what: 'Boosts or cuts bass/body in the converted voice.',
    typical: '−15 to +15 dB; small moves within ±3 dB.',
    when: 'Boost slightly for a thin voice; cut if it sounds boomy or muddy on stream.',
  },
  eqMid: {
    title: 'EQ — mid',
    what: 'Boosts or cuts the midrange, where speech clarity lives.',
    typical: '−15 to +15 dB; small moves within ±3 dB.',
    when: 'Boost if words are hard to understand; cut if the voice sounds nasal or honky.',
  },
  eqHigh: {
    title: 'EQ — high',
    what: 'Boosts or cuts treble/air in the converted voice.',
    typical: '−15 to +15 dB; small moves within ±3 dB.',
    when: 'Boost for a dull, muffled voice; cut if “s” sounds are harsh or hissy.',
  },
  compressor: {
    title: 'Compressor',
    what: 'Evens out loudness: loud parts are pulled down so quiet parts can be heard, like radio voice processing.',
    typical: 'On for streaming/chat; off for natural dynamics.',
    when: 'Turn it on if listeners keep adjusting volume because you swing between whisper and shout.',
  },
  limiter: {
    title: 'Limiter',
    what: 'A safety ceiling that stops the output from exceeding full scale and clipping (distorting) in the receiving app.',
    typical: 'On whenever output gain or EQ boosts are in play.',
    when: 'Leave it on if the output meter ever hits the red; it only acts on peaks.',
  },
  loudness: {
    title: 'Loudness normalisation',
    what: 'Steadily targets a consistent perceived volume for the converted voice.',
    typical: 'On for streaming; off if you ride levels yourself.',
    when: 'Turn it on if your level drifts between sessions or voices; off if you hear slow volume pumping.',
  },
  vstPlugin: {
    title: 'VST3 plugin',
    what: 'Runs one external VST3 effect (EQ, reverb, de-esser…) on the converted voice, in an isolated process so a crashing plugin cannot take the app down.',
    typical: 'None, or one trusted effect you already know.',
    when: 'Use it when the built-in effects are not enough; remove it first when troubleshooting crackle or added delay.',
  },

  // --- Cleanup + morph (CleanupMorphPanel.svelte) ---
  cleanup: {
    title: 'Enhanced cleanup',
    what: 'Stronger denoise plus de-reverb on your microphone before conversion. Adds a little latency.',
    typical: 'On in echoey/noisy rooms; off in a quiet room (RNNoise alone is gentler).',
    when: 'Turn it on if room echo smears the converted voice; off if speech sounds underwater or artefacts appear.',
  },
  cleanupDenoise: {
    title: 'Denoise strength',
    what: 'How aggressively steady background noise (fans, hum, hiss) is removed.',
    typical: '0–1; around 0.3–0.7. Higher is not always better.',
    when: 'Raise it until noise fades; back off if consonants soften or the voice sounds processed.',
  },
  cleanupDereverb: {
    title: 'De-reverb strength',
    what: 'How aggressively room echo/reflections are removed, making you sound closer and drier.',
    typical: '0–1; around 0.3–0.7 in a bare room, near 0 in a treated one.',
    when: 'Raise it if the converted voice sounds like it is in a bathroom; lower it if it turns hollow or metallic.',
  },
  cleanupMaxAttenuation: {
    title: 'Max attenuation',
    what: 'The most the cleanup is allowed to turn noise down, in decibels. A cap keeps it from eating quiet speech.',
    typical: '0–36 dB; roughly 12–24 dB.',
    when: 'Raise it if noise still leaks through at high strength; lower it if soft speech gets swallowed.',
  },
  morph: {
    title: 'Voice morphing',
    what: 'Runs two voices at once and blends them into one in-between voice. Costs roughly double CPU/GPU and memory; enabling it restarts conversion.',
    typical: 'Off unless you deliberately want a blended character.',
    when: 'Turn it on to create a voice between two models; off if performance suffers or you want a single pure voice.',
  },
  morphVoiceB: {
    title: 'Voice B',
    what: 'The second voice in the morph blend. Voice A is your currently selected model.',
    typical: 'Any installed voice; similar pitch range blends most naturally.',
    when: 'Change it to explore different blends — expect a session restart.',
  },
  morphMix: {
    title: 'Morph mix',
    what: 'The blend balance: 0% is pure voice A, 100% is pure voice B, 50% is halfway between them. This slider is live.',
    typical: 'Anywhere; 30–70% is where the “new voice” effect lives.',
    when: 'Slide it while speaking to find the character you want; extremes just reproduce one voice at double cost.',
  },
  morphEqualPower: {
    title: 'Equal-power crossfade',
    what: 'Keeps the blended loudness steady in the middle of the mix instead of dipping.',
    typical: 'On.',
    when: 'Turn it off only if the middle of the mix sounds too loud or phasey with your two voices.',
  },

  // --- Transmit gate (TransmitPanel.svelte) ---
  transmitMode: {
    title: 'Transmit mode',
    what: 'Controls when your converted voice is actually sent: always (off), only while you hold a key (push-to-talk), or only while you are speaking (voice activity).',
    typical: 'Off for normal chat; push-to-talk for noisy rooms; VAD for hands-free muting between sentences.',
    when: 'Change it if background noise, keyboard, or side conversations leak to listeners.',
  },
  transmitPttKey: {
    title: 'Push-to-talk key',
    what: 'The key you hold to transmit. It is polled, not swallowed, so it also reaches the focused app — a bare function key (F9 etc.) works best.',
    typical: 'An F-key or another key you rarely press while talking.',
    when: 'Rebind it if it clashes with a game/app shortcut or triggers actions while you speak.',
  },
  transmitVadThreshold: {
    title: 'VAD threshold',
    what: 'How loud you must be for voice-activity mode to start transmitting. Higher (closer to 0 dB) = stricter.',
    typical: '−80 to 0 dB; default −45 dB, most voices land near −50 to −35 dB.',
    when: 'Raise it if noise opens the gate; lower it if quiet speech or word beginnings are cut off.',
  },
  transmitVadHangover: {
    title: 'VAD hangover',
    what: 'How long transmission stays open after you stop speaking, so natural pauses do not chop sentences.',
    typical: '0–2000 ms; default 300 ms, 200–600 ms feels natural.',
    when: 'Raise it if the gate chops between words; lower it if room noise lingers after each sentence.',
  },

  // --- Voice disguise / accent (AnonymizerPanel, AccentPanel) ---
  anonymizer: {
    title: 'Voice disguise',
    what: 'Shifts pitch and formants and smooths vocal detail so you sound like a different speaker, with no RVC model needed. It is a disguise, not guaranteed anonymity.',
    typical: 'Off unless you specifically want to not sound like yourself.',
    when: 'Turn it on for casual voice masking; do not rely on it where real anonymity matters.',
  },
  anonymizerStrength: {
    title: 'Disguise strength',
    what: 'How far the disguise pushes your pitch/formants away from your real voice.',
    typical: '0–100%; 30–70% is clearly disguised but still intelligible.',
    when: 'Raise it if you still sound recognisable; lower it if speech gets hard to understand.',
  },
  anonymizerDirection: {
    title: 'Disguise direction',
    what: 'Whether the disguise pushes your voice lower/deeper or higher/brighter.',
    typical: 'Whichever direction is further from your natural voice.',
    when: 'Flip it if one direction sounds strained or too close to your real voice.',
  },
  accent: {
    title: 'Accent flavor',
    what: 'A stylised preset that colours formants and pitch movement toward a broad accent flavor, on top of a converted voice or in passthrough. It is a flavor, not true accent conversion.',
    typical: 'Off, or low strength for a hint of character.',
    when: 'Turn it on for character work; off when you want the model’s voice uncoloured.',
  },
  accentProfile: {
    title: 'Accent flavor preset',
    what: 'Which stylised flavor to apply. Each preset is a fixed recipe of formant/pitch colouring.',
    typical: 'Pick by ear at moderate strength.',
    when: 'Change it if the colouring fights the target voice or sounds like a caricature.',
  },
  accentStrength: {
    title: 'Accent strength',
    what: 'How strongly the flavor preset is applied.',
    typical: '0–100%; 20–50% reads as a hint, higher gets theatrical.',
    when: 'Raise it until the flavor is audible, then back off a little; lower it if intelligibility drops.',
  },
  accentProsody: {
    title: 'Prosody hints',
    what: 'Also shapes pitch range/rhythm toward the flavor, not just tone colour.',
    typical: 'On for a stronger effect; off to keep your natural melody.',
    when: 'Turn it off if your intonation starts sounding unnatural or sing-song.',
  },
  accentBlendVoice: {
    title: 'Blend toward installed voice',
    what: 'Optionally mixes a second installed voice into the result, like morphing. Needs a session restart.',
    typical: 'None, unless you are deliberately blending characters.',
    when: 'Use it when a preset alone is not enough; clear it to return to a single voice.',
  },
  accentBlendMix: {
    title: 'Blend amount',
    what: 'How much of the blend voice is mixed in (scaled by accent strength).',
    typical: '0–100%; small amounts (10–40%) tint rather than replace.',
    when: 'Raise it if the blend voice is inaudible; lower it if it takes over the main voice.',
  },

  // --- Routing / performance profiles ---
  routingPreset: {
    title: 'Per-app routing preset',
    what: 'A one-click setup for a target app (Discord, OBS, VRChat, generic): picks the virtual cable, monitor, sample rate and suggested chunk sizes for you. Your current routing is snapshotted so Undo can restore it.',
    typical: 'Apply once per app you use; then fine-tune devices manually if needed.',
    when: 'Use it when setting up a new app or when audio goes to the wrong place; restart conversion after applying.',
  },
  routingApplyChunk: {
    title: 'Also apply suggested chunk sizes',
    what: 'Lets the routing preset also set chunk/extra-context sizes tuned for that app’s latency tolerance.',
    typical: 'On for a first setup; off if you have already tuned latency yourself.',
    when: 'Turn it off if applying a preset keeps undoing your own latency tuning.',
  },
  perfProfile: {
    title: 'Performance profile',
    what: 'A one-click bundle of chunk size, context, pitch estimator, boost and adaptive settings: Low latency favours delay, Quality favours stability/clarity, Balanced sits between. You see an exact preview diff before applying, and can undo.',
    typical: 'Balanced for most PCs; Low latency for conversation on a strong GPU; Quality for streaming/recording.',
    when: 'Switch down if audio stutters or the buffer grows; switch up if delay is fine but quality/stability is not. Some changes need a conversion restart.',
  },
  feedbackGuardSensitivity: {
    title: 'Feedback guard sensitivity',
    what: 'How eagerly the guard reacts to a speaker→mic howl starting up and ducks the output.',
    typical: '0–1; middle values. Headphones make this mostly moot.',
    when: 'Raise it if feedback squeals before ducking; lower it if normal loud speech triggers ducking.',
  },
  feedbackGuardDuck: {
    title: 'Feedback duck level',
    what: 'How far the output is turned down when feedback is detected.',
    typical: '−48 to −6 dB; around −24 dB stops a howl without full silence.',
    when: 'Lower it (more negative) if feedback survives the duck; raise it if ducking is jarringly silent.',
  },
} as const satisfies Record<string, TooltipContent>;

export type TooltipKey = keyof typeof TOOLTIPS;

/** Resolve a key (or a ready-made content object) to its content. */
export function tooltipContent(tip: TooltipKey | TooltipContent): TooltipContent {
  return typeof tip === 'string' ? TOOLTIPS[tip] : tip;
}

/** One plain-text paragraph, e.g. for a native `title=` attribute. */
export function tooltipText(tip: TooltipKey | TooltipContent): string {
  const c = tooltipContent(tip);
  return `${c.what} Typical: ${c.typical} When to change: ${c.when}`;
}

/**
 * Attach list for the parent: existing control -> tooltip key.
 * Place `<HelpTip tip="…" />` immediately after the control's label text
 * (inside the same heading/label row, not inside the <label> element that
 * wraps the input, so clicking "?" never toggles the control).
 */
export const TOOLTIP_WIRING: readonly { where: string; control: string; tip: TooltipKey }[] = [
  { where: 'VoiceControls.svelte', control: 'Pitch estimator radios', tip: 'pitchEstimator' },
  { where: 'VoiceControls.svelte', control: 'Index ratio RangeField', tip: 'indexRatio' },
  { where: 'VoiceControls.svelte', control: 'Pitch RangeField', tip: 'pitch' },
  { where: 'VoiceControls.svelte', control: 'Formant RangeField', tip: 'formant' },
  { where: 'Models.svelte', control: 'Boost mode CheckField', tip: 'boostMode' },
  { where: 'Models.svelte', control: 'Input pitch RangeField', tip: 'inputPitch' },
  { where: 'Controls.svelte', control: 'Preferred/compute device', tip: 'computeDevice' },
  { where: 'Controls.svelte', control: 'Chunk LogSlider', tip: 'chunk' },
  { where: 'Controls.svelte', control: 'Extra frames LogSlider', tip: 'extraFrames' },
  { where: 'Controls.svelte', control: 'Auto gain CheckField', tip: 'autoGainControl' },
  { where: 'Controls.svelte', control: 'Input GainSlider', tip: 'inputGain' },
  { where: 'Controls.svelte', control: 'Output GainSlider', tip: 'outputGain' },
  { where: 'Controls.svelte', control: 'Passthrough button', tip: 'passthrough' },
  { where: 'AudioSettings.svelte', control: 'Server/client mode radios', tip: 'inputMode' },
  { where: 'AudioSettings.svelte', control: 'Input device select', tip: 'inputDevice' },
  { where: 'AudioSettings.svelte', control: 'Output device select', tip: 'outputDevice' },
  { where: 'AudioSettings.svelte', control: 'Monitor device select', tip: 'monitorDevice' },
  { where: 'AudioSettings.svelte / OutputSampleRate.svelte', control: 'Sample-rate select', tip: 'sampleRate' },
  { where: 'NoiseSettings.svelte', control: 'RNNoise enable', tip: 'rnnoise' },
  { where: 'NoiseSettings.svelte', control: 'Noise gate enable', tip: 'noiseGate' },
  { where: 'NoiseSettings.svelte', control: 'Noise gate threshold RangeField', tip: 'noiseGateThreshold' },
  { where: 'NoiseSettings.svelte', control: 'High-pass enable', tip: 'highPassFilter' },
  { where: 'NoiseSettings.svelte', control: 'High-pass cutoff RangeField', tip: 'highPassCutoff' },
  { where: 'NoiseSettings.svelte', control: 'Low-pass enable', tip: 'lowPassFilter' },
  { where: 'NoiseSettings.svelte', control: 'Low-pass cutoff RangeField', tip: 'lowPassCutoff' },
  { where: 'NoiseSettings.svelte', control: 'Echo cancellation CheckField', tip: 'echoCancellation' },
  { where: 'NoiseSettings.svelte', control: 'Browser noise suppression CheckField', tip: 'clientNoiseSuppression' },
  { where: 'DomainPanel.svelte', control: 'Output effects enable', tip: 'outputEffects' },
  { where: 'DomainPanel.svelte', control: 'EQ low slider', tip: 'eqLow' },
  { where: 'DomainPanel.svelte', control: 'EQ mid slider', tip: 'eqMid' },
  { where: 'DomainPanel.svelte', control: 'EQ high slider', tip: 'eqHigh' },
  { where: 'DomainPanel.svelte', control: 'Compressor checkbox', tip: 'compressor' },
  { where: 'DomainPanel.svelte', control: 'Limiter checkbox', tip: 'limiter' },
  { where: 'DomainPanel.svelte', control: 'Loudness checkbox', tip: 'loudness' },
  { where: 'DomainPanel.svelte', control: 'Adaptive quality checkbox', tip: 'adaptiveQuality' },
  { where: 'VstPanel.svelte', control: 'Plugin select', tip: 'vstPlugin' },
  { where: 'CleanupMorphPanel.svelte', control: 'Enable enhanced cleanup', tip: 'cleanup' },
  { where: 'CleanupMorphPanel.svelte', control: 'Denoise strength slider', tip: 'cleanupDenoise' },
  { where: 'CleanupMorphPanel.svelte', control: 'De-reverb strength slider', tip: 'cleanupDereverb' },
  { where: 'CleanupMorphPanel.svelte', control: 'Max attenuation slider', tip: 'cleanupMaxAttenuation' },
  { where: 'CleanupMorphPanel.svelte', control: 'Enable morphing', tip: 'morph' },
  { where: 'CleanupMorphPanel.svelte', control: 'Voice B select', tip: 'morphVoiceB' },
  { where: 'CleanupMorphPanel.svelte', control: 'Mix A↔B slider', tip: 'morphMix' },
  { where: 'CleanupMorphPanel.svelte', control: 'Equal-power crossfade', tip: 'morphEqualPower' },
  { where: 'TransmitPanel.svelte', control: 'Mode select', tip: 'transmitMode' },
  { where: 'TransmitPanel.svelte', control: 'Hold-key capture button', tip: 'transmitPttKey' },
  { where: 'TransmitPanel.svelte', control: 'VAD threshold slider', tip: 'transmitVadThreshold' },
  { where: 'TransmitPanel.svelte', control: 'VAD hangover slider', tip: 'transmitVadHangover' },
  { where: 'AnonymizerPanel.svelte', control: 'Enable disguise', tip: 'anonymizer' },
  { where: 'AnonymizerPanel.svelte', control: 'Strength slider', tip: 'anonymizerStrength' },
  { where: 'AnonymizerPanel.svelte', control: 'Direction select', tip: 'anonymizerDirection' },
  { where: 'AccentPanel.svelte', control: 'Enable accent flavor', tip: 'accent' },
  { where: 'AccentPanel.svelte', control: 'Flavor select', tip: 'accentProfile' },
  { where: 'AccentPanel.svelte', control: 'Strength slider', tip: 'accentStrength' },
  { where: 'AccentPanel.svelte', control: 'Prosody hints checkbox', tip: 'accentProsody' },
  { where: 'AccentPanel.svelte', control: 'Blend voice select', tip: 'accentBlendVoice' },
  { where: 'AccentPanel.svelte', control: 'Blend amount slider', tip: 'accentBlendMix' },
  { where: 'RoutingPanel.svelte', control: 'Preset cards / heading', tip: 'routingPreset' },
  { where: 'RoutingPanel.svelte', control: 'Also apply chunk checkbox', tip: 'routingApplyChunk' },
  { where: 'PerfProfilesPanel.svelte', control: 'Profile cards / heading', tip: 'perfProfile' },
  { where: 'GpuMonitorPanel.svelte', control: 'Feedback sensitivity slider', tip: 'feedbackGuardSensitivity' },
  { where: 'GpuMonitorPanel.svelte', control: 'Duck level slider', tip: 'feedbackGuardDuck' },
];
