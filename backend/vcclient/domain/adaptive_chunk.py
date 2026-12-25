"""Adaptive chunk controller (opt-in).

Watches conversion-time stats: a chunk whose processing exceeds the chunk
duration is a dropout/underrun risk. Steps chunk up quickly under sustained
pressure, down slowly with sustained headroom. Hysteresis (different up/down
thresholds), sustain windows, cooldown and a manual-override pause prevent
thrashing. Chunk is locked while running, so a step is a pending proposal
the caller applies by restarting the session.
"""
from __future__ import annotations

from dataclasses import dataclass, field

LADDER = (0.08, 0.1, 0.15, 0.2, 0.25, 0.3, 0.4, 0.5, 0.75, 1.0)
MIN_CHUNK, MAX_CHUNK = LADDER[0], LADDER[-1]


def _step_up(chunk: float) -> float:
    return next((c for c in LADDER if c > chunk + 1e-9), MAX_CHUNK)


def _step_down(chunk: float) -> float:
    return next((c for c in reversed(LADDER) if c < chunk - 1e-9), MIN_CHUNK)


@dataclass
class AdaptiveChunkController:
    enabled: bool = False
    cooldown_sec: float = 60.0
    manual_pause_sec: float = 300.0
    up_sustain_sec: float = 5.0
    down_sustain_sec: float = 30.0
    _last_step_at: float = -1e18
    _manual_at: float = -1e18
    _tight_since: float | None = None
    _roomy_since: float | None = None
    _pending: dict | None = None
    _last_reason: str = "idle"
    history: list[dict] = field(default_factory=list)

    def note_manual_change(self, now: float) -> None:
        self._manual_at = now
        self._pending = None
        self._last_reason = "manual override — adaptive paused"

    def evaluate(self, *, now: float, chunk_sec: float, times_ms: list[float],
                  underruns: int = 0) -> dict | None:
        if not self.enabled or len(times_ms) < 20:
            self._last_reason = "off" if not self.enabled else "collecting stats"
            return None
        if self._pending:
            return self._pending
        if now - self._manual_at < self.manual_pause_sec:
            self._last_reason = "manual override — adaptive paused"
            return None
        if now - self._last_step_at < self.cooldown_sec:
            self._last_reason = "cooldown after last adjustment"
            return None
        chunk_ms = chunk_sec * 1000.0
        sorted_times = sorted(times_ms)
        p99 = sorted_times[min(len(sorted_times) - 1, int(0.99 * len(sorted_times)))]
        dropout_rate = sum(1 for t in times_ms if t > chunk_ms) / len(times_ms)
        ratio = p99 / chunk_ms if chunk_ms else 0.0
        # Up: dropouts or p99 near/over chunk. Down: large sustained headroom.
        if (dropout_rate >= 0.02 or ratio >= 0.9 or underruns > 0) and chunk_sec < MAX_CHUNK:
            self._roomy_since = None
            self._tight_since = self._tight_since if self._tight_since is not None else now
            self._last_reason = f"dropouts {dropout_rate:.0%}, p99 {p99:.0f}ms vs chunk {chunk_ms:.0f}ms"
            if now - self._tight_since >= self.up_sustain_sec:
                return self._propose(now, chunk_sec, _step_up(chunk_sec), "dropouts detected — increasing chunk")
        elif ratio <= 0.35 and dropout_rate == 0 and chunk_sec > MIN_CHUNK:
            self._tight_since = None
            self._roomy_since = self._roomy_since if self._roomy_since is not None else now
            self._last_reason = f"headroom: p99 {p99:.0f}ms vs chunk {chunk_ms:.0f}ms"
            if now - self._roomy_since >= self.down_sustain_sec:
                return self._propose(now, chunk_sec, _step_down(chunk_sec), "sustained headroom — reducing chunk for lower latency")
        else:
            self._tight_since = self._roomy_since = None
            self._last_reason = f"stable: p99 {p99:.0f}ms vs chunk {chunk_ms:.0f}ms, dropouts {dropout_rate:.0%}"
        return None

    def _propose(self, now: float, old: float, new: float, reason: str) -> dict:
        self._last_step_at = now
        self._tight_since = self._roomy_since = None
        self._pending = {"from_chunk_sec": old, "chunk_sec": new, "reason": reason, "at": now}
        self._last_reason = reason
        self.history.append(dict(self._pending))
        del self.history[:-20]
        return self._pending

    def consume_pending(self) -> dict | None:
        pending, self._pending = self._pending, None
        return pending

    def status(self, chunk_sec: float | None) -> dict:
        return {"enabled": self.enabled, "chunk_sec": chunk_sec,
                "bounds": [MIN_CHUNK, MAX_CHUNK], "reason": self._last_reason,
                "pending": self._pending, "history": self.history[-5:]}
