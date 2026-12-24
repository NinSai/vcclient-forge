"""Calibration: analyze a voice sample, suggest gain/gate/pitch settings.

Suggestions only — nothing is applied automatically.
"""

from __future__ import annotations

import io
import math
import wave

import numpy as np
from pydantic import BaseModel


class CalibrationResult(BaseModel):
    sample_rate: int
    duration_sec: float
    noise_floor_db: float
    rms_db: float
    peak_db: float
    median_f0_hz: float | None = None
    voiced_ratio: float
    suggested_input_gain: float
    suggested_noise_gate_db: float
    suggested_pitch_shift: int | None = None
    notes: list[str]


def decode_wav(data: bytes) -> tuple[np.ndarray, int]:
    """Decode PCM WAV (8/16/24/32-bit int or float32) to mono float32."""
    with wave.open(io.BytesIO(data), "rb") as wav:
        channels, width, sr, frames = wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getnframes()
        raw = wav.readframes(frames)
    if width == 1:
        samples = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    elif width == 2:
        samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    elif width == 3:
        triplets = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3).astype(np.int32)
        values = triplets[:, 0] | (triplets[:, 1] << 8) | (triplets[:, 2] << 16)
        values = np.where(values >= 1 << 23, values - (1 << 24), values)
        samples = values.astype(np.float32) / float(1 << 23)
    elif width == 4:
        ints = np.frombuffer(raw, dtype="<i4").astype(np.float32) / float(1 << 31)
        floats = np.frombuffer(raw, dtype="<f4")
        samples = floats if np.all(np.isfinite(floats)) and np.max(np.abs(floats), initial=0) <= 4.0 else ints
    else:
        raise ValueError(f"unsupported WAV sample width: {width}")
    if channels > 1:
        samples = samples[: samples.size // channels * channels].reshape(-1, channels).mean(axis=1)
    return np.ascontiguousarray(samples, dtype=np.float32), sr


def _frame_f0(frame: np.ndarray, sr: int, fmin: float = 60.0, fmax: float = 500.0) -> float | None:
    frame = frame - frame.mean()
    if float(np.sqrt(np.mean(frame * frame))) < 0.01:
        return None
    corr = np.correlate(frame, frame, mode="full")[frame.size - 1 :]
    if corr[0] <= 0:
        return None
    corr = corr / corr[0]
    min_lag, max_lag = int(sr / fmax), min(int(sr / fmin), frame.size - 1)
    if max_lag <= min_lag:
        return None
    lag = min_lag + int(np.argmax(corr[min_lag:max_lag]))
    if corr[lag] < 0.5:  # not confidently periodic
        return None
    return sr / lag


def analyze(samples: np.ndarray, sample_rate: int, *, target_f0_hz: float | None = None) -> CalibrationResult:
    if samples.size == 0 or sample_rate <= 0:
        raise ValueError("empty audio sample")
    x = samples.astype(np.float64)
    frame_len = max(256, int(0.04 * sample_rate))
    frames = [x[i : i + frame_len] for i in range(0, max(1, x.size - frame_len + 1), frame_len // 2)]
    frame_rms_db = np.array([20.0 * math.log10(max(float(np.sqrt(np.mean(f * f))), 1e-9)) for f in frames])
    noise_floor = float(np.percentile(frame_rms_db, 10))
    rms_db = 20.0 * math.log10(max(float(np.sqrt(np.mean(x * x))), 1e-9))
    peak_db = 20.0 * math.log10(max(float(np.max(np.abs(x))), 1e-9))
    f0s = [f for f in (_frame_f0(f.astype(np.float32), sample_rate) for f in frames) if f]
    median_f0 = float(np.median(f0s)) if f0s else None
    # Aim speech RMS near -20 dBFS, cap gain so peaks stay below -3 dBFS.
    gain = 10.0 ** ((-20.0 - rms_db) / 20.0)
    gain = min(gain, 10.0 ** ((-3.0 - peak_db) / 20.0))
    gain = float(np.clip(gain, 0.1, 16.0))
    gate = float(np.clip(noise_floor + 6.0, -100.0, -10.0))
    pitch_shift = None
    notes: list[str] = []
    if median_f0 and target_f0_hz and target_f0_hz > 0:
        pitch_shift = int(np.clip(round(12.0 * math.log2(target_f0_hz / median_f0)), -24, 24))
    if not f0s:
        notes.append("No voiced frames detected; speak closer to the microphone and retry.")
    if peak_db > -3.0:
        notes.append("Recording is hot (near clipping); lower input gain.")
    if noise_floor > -45.0:
        notes.append("Noise floor is high; enable noise suppression and check the room/microphone.")
    return CalibrationResult(
        sample_rate=sample_rate,
        duration_sec=round(x.size / sample_rate, 2),
        noise_floor_db=round(noise_floor, 1),
        rms_db=round(rms_db, 1),
        peak_db=round(peak_db, 1),
        median_f0_hz=round(median_f0, 1) if median_f0 else None,
        voiced_ratio=round(len(f0s) / max(1, len(frames)), 2),
        suggested_input_gain=round(gain, 2),
        suggested_noise_gate_db=round(gate, 1),
        suggested_pitch_shift=pitch_shift,
        notes=notes,
    )
