"""Extract and persist evidence WAV clips from the raw-audio ring buffer.

When a detection is confirmed, the ±N-second window around the utterance is
pulled from the stream's :class:`~verbatim.ingest.ringbuffer.RingBuffer` and
written to a 16-bit mono WAV using only the standard library, so this works on a
CPU-only box with no audio dependencies. The saved path is attached to the ntfy
alert and stored on the detection.
"""

from __future__ import annotations

import wave
from pathlib import Path

import numpy as np

from verbatim.core.config import settings
from verbatim.core.logging import get_logger
from verbatim.ingest.ringbuffer import RingBuffer

log = get_logger("verbatim.alerts.clip")


def write_wav(path: str | Path, samples: np.ndarray, sample_rate: int) -> str:
    """Write int16 PCM ``samples`` to a mono 16-bit WAV file at ``path``.

    Creates parent directories as needed. Returns the string path written.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = np.ascontiguousarray(samples, dtype=np.int16)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)  # 16-bit
        wav.setframerate(sample_rate)
        wav.writeframes(data.tobytes())
    log.info("clip_written", path=str(path), samples=int(data.size))
    return str(path)


def extract_clip(
    ring: RingBuffer,
    center_s: float,
    out_path: str | Path,
    half_width_s: float | None = None,
) -> str:
    """Extract the ±``half_width_s`` window around ``center_s`` and save a WAV.

    Args:
        ring: The stream's raw-audio ring buffer.
        center_s: Stream-relative time of the utterance.
        out_path: Destination WAV path.
        half_width_s: Half-window; defaults to ``stt_stage2_context_seconds``.
    """
    half = half_width_s if half_width_s is not None else settings.stt_stage2_context_seconds
    samples = ring.extract_around(center_s, half)
    return write_wav(out_path, samples, ring.sample_rate)
