"""Voice-activity chunking of a PCM stream into overlapping voiced chunks.

Incoming 16 kHz mono int16 audio is segmented into fixed-length chunks (target
``chunk_seconds``) that advance by a hop smaller than the chunk length, so
consecutive chunks overlap by ``overlap_seconds``. The overlap guarantees a word
spoken across a chunk boundary appears contiguously in at least one chunk, which
the matcher relies on.

Voice-activity detection is injected as a callable ``is_speech(frame) -> bool``
so the real silero-vad model is only imported in production (see
:func:`load_silero_vad`); tests supply a trivial energy gate.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

import numpy as np

VadFn = Callable[[np.ndarray], bool]


@dataclass
class AudioChunk:
    """A voiced audio chunk with timing metadata.

    Attributes:
        samples: int16 PCM samples for the chunk.
        stream_offset_s: Stream-relative start time (seconds since first sample).
        duration_s: Chunk duration in seconds.
        capture_wallclock_utc: Wall-clock time of the chunk's first sample.
    """

    samples: np.ndarray
    stream_offset_s: float
    duration_s: float
    capture_wallclock_utc: datetime


class VadChunker:
    """Accumulates PCM and emits overlapping voiced chunks.

    Args:
        sample_rate: Audio sample rate (Hz).
        chunk_seconds: Target chunk length (3-5s).
        overlap_seconds: Overlap between consecutive chunks.
        is_speech: VAD predicate over a frame of ``frame_size`` samples.
        base_wallclock: Wall-clock time of the first sample pushed.
        frame_size: VAD frame size in samples (default 512 ≈ 32ms at 16kHz).
    """

    def __init__(
        self,
        sample_rate: int,
        chunk_seconds: float,
        overlap_seconds: float,
        is_speech: VadFn,
        base_wallclock: datetime,
        frame_size: int = 512,
    ) -> None:
        """Initialize the chunker and validate the overlap fits within a chunk."""
        self.sample_rate = sample_rate
        self.chunk_samples = int(round(chunk_seconds * sample_rate))
        self.overlap_samples = int(round(overlap_seconds * sample_rate))
        if self.overlap_samples >= self.chunk_samples:
            raise ValueError("overlap must be shorter than the chunk")
        self.hop_samples = self.chunk_samples - self.overlap_samples
        self.is_speech = is_speech
        self.base_wallclock = base_wallclock
        self.frame_size = frame_size
        self._working = np.zeros(0, dtype=np.int16)
        self._stream_pos = 0  # absolute index of the first working-buffer sample

    def _chunk_has_speech(self, chunk: np.ndarray) -> bool:
        """Return True if any VAD frame within ``chunk`` is classified as speech."""
        for start in range(0, len(chunk) - self.frame_size + 1, self.frame_size):
            if self.is_speech(chunk[start : start + self.frame_size]):
                return True
        # If the chunk is shorter than one frame, test the whole chunk.
        if len(chunk) < self.frame_size:
            return self.is_speech(chunk)
        return False

    def push(self, samples: np.ndarray) -> list[AudioChunk]:
        """Feed PCM ``samples`` and return any chunks completed by this push."""
        data = np.ascontiguousarray(samples, dtype=np.int16).ravel()
        self._working = np.concatenate((self._working, data))
        out: list[AudioChunk] = []
        while len(self._working) >= self.chunk_samples:
            chunk = self._working[: self.chunk_samples]
            offset_s = self._stream_pos / self.sample_rate
            if self._chunk_has_speech(chunk):
                out.append(
                    AudioChunk(
                        samples=chunk.copy(),
                        stream_offset_s=offset_s,
                        duration_s=self.chunk_samples / self.sample_rate,
                        capture_wallclock_utc=self.base_wallclock
                        + timedelta(seconds=offset_s),
                    )
                )
            # Advance by the hop, retaining the overlap for the next chunk.
            self._working = self._working[self.hop_samples :]
            self._stream_pos += self.hop_samples
        return out


def load_silero_vad(threshold: float = 0.5) -> VadFn:  # pragma: no cover - needs GPU deps
    """Build a silero-vad predicate (production only; excluded from coverage).

    Imports are lazy so the package installs and tests run without torch. The
    returned callable feeds a frame to the silero model and thresholds the
    returned speech probability.
    """
    import torch  # noqa: F401
    from silero_vad import load_silero_vad as _load

    model = _load()

    def is_speech(frame: np.ndarray) -> bool:
        tensor = torch.from_numpy(frame.astype("float32") / 32768.0)
        return float(model(tensor, 16000)) >= threshold

    return is_speech
