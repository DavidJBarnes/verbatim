"""Per-detection latency instrumentation.

Every detection records the wall-clock timestamp at each pipeline hop:

    chunk_capture_ts → stage1_done_ts → candidate_ts → stage2_done_ts → alert_sent_ts

:class:`LatencyTrace` collects these and computes the per-hop deltas (in
milliseconds) that the console's latency-distribution charts consume. All fields
are optional so a partial trace (e.g. a rejected candidate that never alerts)
still serializes cleanly.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime


def _ms(a: datetime | None, b: datetime | None) -> float | None:
    """Return milliseconds from ``a`` to ``b`` (or None if either is missing)."""
    if a is None or b is None:
        return None
    return (b - a).total_seconds() * 1000.0


@dataclass
class LatencyTrace:
    """Timestamps and derived per-hop durations for one detection."""

    chunk_capture_ts: datetime | None = None
    stage1_done_ts: datetime | None = None
    candidate_ts: datetime | None = None
    stage2_done_ts: datetime | None = None
    alert_sent_ts: datetime | None = None

    @property
    def stage1_ms(self) -> float | None:
        """Capture → stage-1 transcript latency (ms)."""
        return _ms(self.chunk_capture_ts, self.stage1_done_ts)

    @property
    def match_ms(self) -> float | None:
        """Stage-1 → candidate (matcher) latency (ms)."""
        return _ms(self.stage1_done_ts, self.candidate_ts)

    @property
    def stage2_ms(self) -> float | None:
        """Candidate → stage-2 confirmation latency (ms)."""
        return _ms(self.candidate_ts, self.stage2_done_ts)

    @property
    def alert_ms(self) -> float | None:
        """Stage-2 → alert-sent latency (ms)."""
        return _ms(self.stage2_done_ts, self.alert_sent_ts)

    @property
    def total_ms(self) -> float | None:
        """End-to-end capture → alert latency (ms)."""
        return _ms(self.chunk_capture_ts, self.alert_sent_ts)

    def as_dict(self) -> dict[str, object]:
        """Return timestamps plus derived hop durations for persistence/UI."""
        data: dict[str, object] = asdict(self)
        data.update(
            stage1_ms=self.stage1_ms,
            match_ms=self.match_ms,
            stage2_ms=self.stage2_ms,
            alert_ms=self.alert_ms,
            total_ms=self.total_ms,
        )
        return data
