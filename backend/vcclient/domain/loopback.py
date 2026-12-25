"""Loopback latency measurement: probe generation + capture analysis.

Pure domain logic (feature 12), testable with synthetic signals. The user
plays a generated probe (log chirp or click train) out of an output device
routed back into an input device — cable loopback, virtual cable, or
speaker->microphone — records the capture, and uploads the WAV. Delay is
recovered by FFT cross-correlation against the known probe, with parabolic
sub-sample interpolation.

Honest failure modes, all reported rather than papered over:
- No loopback path / wrong devices: correlation peak too weak ->
  ``no_signal_detected`` with setup guidance, never a fabricated number.
- Acoustic path (speaker->mic): adds air delay (~2.9 ms per metre) and room
  reflections; a strong second correlation peak is flagged as echo, and the
  result is labeled as including the acoustic path.
- Clipping, near-silence, and captures shorter than the probe are detected.
- The measurement is of the whole routed path (devices + app if routed
  through it), not of VCClient alone; comparison against the LatencyBudget
  estimate shows the unexplained remainder instead of hiding it.
"""

from __future__ import annotations

import io
import math
import wave
from datetime import datetime, timezone
from typing import Literal

import numpy as np
from pydantic import BaseModel, Field

ProbeKind = Literal["chirp", "clicks"]
PROBE_DURATION_SEC = 0.5
PROBE_LEAD_SEC = 0.1  # silence before the probe so delay 0 is distinguishable


def generate_probe(
    sample_rate: int = 48000,
    kind: ProbeKind = "chirp",
    *,
    amplitude: float = 0.7,
) -> np.ndarray:
    """Deterministic probe signal: lead silence + chirp/clicks + tail silence.

    The same function regenerates the reference for analysis, so generation
    and analysis can never drift apart.
    """
    if sample_rate <= 0:
        raise ValueError("sample_rate must be positive")
    lead = int(PROBE_LEAD_SEC * sample_rate)
    body_len = int(PROBE_DURATION_SEC * sample_rate)
    tail = int(0.1 * sample_rate)
    t = np.arange(body_len) / sample_rate
    if kind == "chirp":
        f0, f1 = 200.0, min(6000.0, sample_rate * 0.45)
        # Log sweep: phase integral of f0 * (f1/f0)^(t/T).
        ratio = f1 / f0
        phase = 2.0 * math.pi * f0 * PROBE_DURATION_SEC / math.log(ratio) * (ratio ** (t / PROBE_DURATION_SEC) - 1.0)
        body = np.sin(phase) * np.hanning(body_len)
    elif kind == "clicks":
        body = np.zeros(body_len)
        click_len = max(8, int(0.002 * sample_rate))
        click = np.hanning(click_len) * np.sin(2.0 * math.pi * 2000.0 * np.arange(click_len) / sample_rate)
        for start in range(0, body_len - click_len, int(0.1 * sample_rate)):
            body[start : start + click_len] += click
    else:
        raise ValueError(f"unknown probe kind: {kind}")
    probe = np.concatenate([np.zeros(lead), body * amplitude, np.zeros(tail)])
    return probe.astype(np.float32)


def encode_wav(samples: np.ndarray, sample_rate: int) -> bytes:
    """Encode mono float samples as 16-bit PCM WAV (inverse of decode_wav)."""
    pcm = np.clip(np.asarray(samples, dtype=np.float64).ravel(), -1.0, 1.0)
    frames = (pcm * 32767.0).astype("<i2").tobytes()
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(frames)
    return buffer.getvalue()


class LoopbackResult(BaseModel):
    status: Literal["ok", "no_signal_detected", "too_quiet", "too_short", "clipped"]
    delay_ms: float | None = None
    delay_samples: float | None = None
    sample_rate: int
    probe_kind: ProbeKind
    correlation: float | None = None  # normalized peak, 0..1
    peak_db: float
    echo_suspected: bool = False
    notes: list[str] = Field(default_factory=list)


class LoopbackComparison(BaseModel):
    measured_ms: float
    budget_avg_ms: float
    budget_worst_ms: float
    delta_vs_avg_ms: float
    delta_vs_worst_ms: float
    verdict: Literal["within_budget", "above_average", "above_worst"]
    note: str


def analyze_loopback(
    captured: np.ndarray,
    sample_rate: int,
    *,
    kind: ProbeKind = "chirp",
    max_delay_ms: float = 2000.0,
) -> LoopbackResult:
    """Recover probe delay in a capture via cross-correlation.

    ``captured`` must be at ``sample_rate`` (the rate the probe was generated
    at); resampling is the caller's job and a mismatch shows up as a weak
    correlation, reported as no signal rather than a wrong delay.
    """
    x = np.asarray(captured, dtype=np.float64).ravel()
    peak = float(np.max(np.abs(x))) if x.size else 0.0
    peak_db = round(20.0 * math.log10(max(peak, 1e-9)), 1)
    base = {"sample_rate": sample_rate, "probe_kind": kind, "peak_db": peak_db}
    probe = generate_probe(sample_rate, kind).astype(np.float64)
    if x.size < probe.size // 2:
        return LoopbackResult(
            status="too_short",
            notes=["Capture is shorter than the probe; record at least 2 seconds."],
            **base,
        )
    if peak < 0.01:  # below -40 dBFS: nothing usable arrived
        return LoopbackResult(
            status="too_quiet",
            notes=[
                "Capture is near-silent. Check the loopback routing: the output "
                "playing the probe must feed the input being recorded (cable, "
                "virtual cable, or speaker near the microphone), with levels up."
            ],
            **base,
        )
    clipped = float(np.mean(np.abs(x) >= 0.999)) > 0.001

    # FFT cross-correlation of capture against the probe body (lead silence
    # trimmed so lag 0 means the probe body starts at capture sample 0).
    lead = int(PROBE_LEAD_SEC * sample_rate)
    reference = probe[lead : lead + int(PROBE_DURATION_SEC * sample_rate)]
    reference = reference - reference.mean()
    x_ac = x - x.mean()
    n_fft = 1 << int(math.ceil(math.log2(x.size + reference.size)))
    corr = np.fft.irfft(np.fft.rfft(x_ac, n_fft) * np.conj(np.fft.rfft(reference, n_fft)), n_fft)
    max_lag = min(x.size - 1, int(max_delay_ms / 1000.0 * sample_rate))
    search = corr[: max_lag + 1]
    lag = int(np.argmax(search))
    # Normalize by energies for a 0..1 confidence figure.
    denom = math.sqrt(float(np.sum(reference**2)) * float(np.sum(x_ac[lag : lag + reference.size] ** 2)) + 1e-12)
    correlation = float(search[lag] / denom) if denom > 0 else 0.0

    if correlation < 0.25:
        return LoopbackResult(
            status="no_signal_detected",
            correlation=round(correlation, 3),
            notes=[
                "The probe was not found in the capture. Likely causes: no "
                "loopback path between the output and input devices, wrong "
                "devices selected, probe played at a different sample rate, "
                "or conversion/passthrough not running if measuring through "
                "VCClient. No delay is reported rather than guessing."
            ],
            **base,
        )

    # Parabolic interpolation for sub-sample delay.
    refined = float(lag)
    if 0 < lag < search.size - 1:
        a, b, c = search[lag - 1], search[lag], search[lag + 1]
        denom_p = a - 2.0 * b + c
        if denom_p != 0:
            refined = lag + 0.5 * (a - c) / denom_p
    # Lag is where the probe body starts in the capture. The body starts
    # PROBE_LEAD_SEC into the played file, so path delay (assuming recording
    # and playback started together) is lag minus that lead.
    delay_samples = refined - lead
    delay_ms = delay_samples / sample_rate * 1000.0

    # Echo check: strongest peak outside +-5 ms of the main peak.
    guard = int(0.005 * sample_rate)
    masked = search.copy()
    masked[max(0, lag - guard) : lag + guard + 1] = -np.inf
    second = float(np.max(masked)) if masked.size else 0.0
    echo = bool(search[lag] > 0 and second > 0.7 * search[lag])

    notes = []
    if echo:
        notes.append(
            "A second strong correlation peak suggests an acoustic path or "
            "echo (speaker->microphone reflections). Air adds ~2.9 ms per "
            "metre; for device-only latency use a cable/virtual loopback."
        )
    if clipped:
        notes.append("Capture is clipping; lower levels and re-measure for a cleaner peak.")
    return LoopbackResult(
        status="clipped" if clipped else "ok",
        delay_ms=round(delay_ms, 2),
        delay_samples=round(delay_samples, 1),
        correlation=round(min(correlation, 1.0), 3),
        echo_suspected=echo,
        notes=notes,
        **base,
    )


def compare_to_budget(measured_ms: float, *, budget_avg_ms: float, budget_worst_ms: float) -> LoopbackComparison:
    delta_avg = round(measured_ms - budget_avg_ms, 1)
    delta_worst = round(measured_ms - budget_worst_ms, 1)
    if measured_ms <= budget_avg_ms:
        verdict: Literal["within_budget", "above_average", "above_worst"] = "within_budget"
        note = "Measured path delay is within the average budget estimate."
    elif measured_ms <= budget_worst_ms:
        verdict = "above_average"
        note = (
            "Above the average estimate but within worst case; device buffers "
            "and converter delay are not in the budget and likely explain the gap."
        )
    else:
        verdict = "above_worst"
        note = (
            "Above the worst-case budget. The budget covers chunk/crossfade/"
            "effects only; the remainder is device/driver buffering (and air, "
            "if acoustic). Larger device buffers or WASAPI shared mode are "
            "the usual cause."
        )
    return LoopbackComparison(
        measured_ms=round(measured_ms, 2),
        budget_avg_ms=budget_avg_ms,
        budget_worst_ms=budget_worst_ms,
        delta_vs_avg_ms=delta_avg,
        delta_vs_worst_ms=delta_worst,
        verdict=verdict,
        note=note,
    )


class LoopbackHistoryEntry(BaseModel):
    measured_at: str  # ISO 8601 UTC
    delay_ms: float
    probe_kind: ProbeKind
    sample_rate: int
    correlation: float | None = None
    echo_suspected: bool = False
    mode: str = "unknown"  # cable | virtual | acoustic | unknown (user-labeled)


def history_entry(result: LoopbackResult, *, mode: str = "unknown") -> LoopbackHistoryEntry | None:
    if result.delay_ms is None:
        return None
    return LoopbackHistoryEntry(
        measured_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        delay_ms=result.delay_ms,
        probe_kind=result.probe_kind,
        sample_rate=result.sample_rate,
        correlation=result.correlation,
        echo_suspected=result.echo_suspected,
        mode=mode,
    )


def add_history(
    history: list[LoopbackHistoryEntry], entry: LoopbackHistoryEntry, *, cap: int = 50
) -> list[LoopbackHistoryEntry]:
    """Append newest-last, capped; pure so persistence stays in the router."""
    return (history + [entry])[-cap:]


SETUP_INSTRUCTIONS: list[str] = [
    "Decide what you are measuring: (a) devices only — route an output back "
    "to an input with a cable or virtual cable (e.g. VB-CABLE) and record "
    "that input; (b) through VCClient — play the probe into VCClient's input "
    "and record its output device via loopback, with conversion or "
    "passthrough running; (c) acoustic — speaker to microphone, which adds "
    "~2.9 ms per metre of air plus room reflections.",
    "Use the same sample rate for playback and recording (48 kHz default); "
    "a rate mismatch makes the probe unrecognizable and is reported as no signal.",
    "Set levels so the capture peaks around -12 to -3 dBFS: too quiet is "
    "rejected, clipping is flagged.",
    "Generate the probe, start recording the input, play the probe once, "
    "stop recording after at least 2 seconds, then upload/analyze the capture.",
    "If no signal is detected, verify the routing with a plain recording "
    "first — the app cannot create a loopback path your devices do not provide.",
]
