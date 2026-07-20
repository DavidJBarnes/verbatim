"""In-memory rolling raw-audio ring buffer.

Each armed stream keeps the last ``ring_seconds`` of 16 kHz mono PCM (int16) in
memory so stage-2 STT and clip extraction can pull the ±N-second window around a
candidate long after the chunk that triggered it was consumed. The buffer tracks
the absolute sample index of every write, so windows can be requested in
stream-relative seconds even after old audio has rolled off.
"""

from __future__ import annotations

import numpy as np


class RingBuffer:
    """A fixed-capacity ring buffer of int16 PCM samples.

    Time is expressed in *stream-relative seconds*: ``0.0`` is the first sample
    ever written. Only the most recent ``capacity`` samples are retained;
    requests for older audio return whatever overlap remains.
    """

    def __init__(self, sample_rate: int, seconds: int) -> None:
        """Create a buffer holding ``seconds`` of audio at ``sample_rate`` Hz."""
        if sample_rate <= 0 or seconds <= 0:
            raise ValueError("sample_rate and seconds must be positive")
        self.sample_rate = sample_rate
        self.capacity = sample_rate * seconds
        self._buf = np.zeros(self.capacity, dtype=np.int16)
        self._write = 0  # next write index within the ring
        self.total_written = 0  # absolute count of samples ever written

    def append(self, samples: np.ndarray) -> None:
        """Append int16 PCM ``samples`` to the buffer (overwriting oldest)."""
        data = np.ascontiguousarray(samples, dtype=np.int16).ravel()
        n = data.size
        if n == 0:
            return
        if n >= self.capacity:
            # Only the last ``capacity`` samples can be retained.
            self._buf[:] = data[-self.capacity :]
            self._write = 0
            self.total_written += n
            return
        end = self._write + n
        if end <= self.capacity:
            self._buf[self._write : end] = data
        else:
            first = self.capacity - self._write
            self._buf[self._write :] = data[:first]
            self._buf[: n - first] = data[first:]
        self._write = end % self.capacity
        self.total_written += n

    @property
    def oldest_sample_index(self) -> int:
        """Absolute index of the oldest sample still retained."""
        return max(0, self.total_written - self.capacity)

    @property
    def duration_seconds(self) -> float:
        """Seconds of audio currently retained."""
        return min(self.total_written, self.capacity) / self.sample_rate

    def _ordered(self) -> np.ndarray:
        """Return retained samples in chronological order."""
        retained = min(self.total_written, self.capacity)
        if retained < self.capacity:
            return self._buf[:retained].copy()
        # Buffer full: chronological order starts at the write cursor.
        return np.concatenate((self._buf[self._write :], self._buf[: self._write]))

    def extract(self, start_s: float, end_s: float) -> np.ndarray:
        """Return samples for stream-relative time ``[start_s, end_s)``.

        The window is clamped to the retained range; requesting audio that has
        rolled off (or not yet arrived) yields only the available overlap, which
        may be empty.
        """
        if end_s <= start_s:
            return np.zeros(0, dtype=np.int16)
        start_idx = int(round(start_s * self.sample_rate))
        end_idx = int(round(end_s * self.sample_rate))
        lo = max(start_idx, self.oldest_sample_index)
        hi = min(end_idx, self.total_written)
        if hi <= lo:
            return np.zeros(0, dtype=np.int16)
        ordered = self._ordered()
        base = self.oldest_sample_index
        return ordered[lo - base : hi - base].copy()

    def extract_around(self, center_s: float, half_width_s: float) -> np.ndarray:
        """Return the ``±half_width_s`` window centred on ``center_s``."""
        return self.extract(center_s - half_width_s, center_s + half_width_s)
