"""Tests for the raw-audio ring buffer, including window-extraction correctness."""

from __future__ import annotations

import numpy as np
import pytest

from verbatim.ingest.ringbuffer import RingBuffer


def test_rejects_bad_dims():
    """Non-positive dimensions are rejected."""
    with pytest.raises(ValueError):
        RingBuffer(0, 10)
    with pytest.raises(ValueError):
        RingBuffer(16000, 0)


def test_append_and_extract_simple():
    """A short append is retrievable at its stream-relative time."""
    rb = RingBuffer(sample_rate=10, seconds=5)  # 50-sample capacity
    rb.append(np.arange(10, dtype=np.int16))  # samples 0..9 => t 0.0..1.0
    got = rb.extract(0.0, 1.0)
    assert np.array_equal(got, np.arange(10, dtype=np.int16))
    assert rb.duration_seconds == 1.0


def test_extract_around_center():
    """extract_around returns the ±half-width window."""
    rb = RingBuffer(sample_rate=100, seconds=10)
    rb.append(np.arange(1000, dtype=np.int16))  # 10s of ramp
    win = rb.extract_around(center_s=5.0, half_width_s=1.0)  # [4s,6s) => idx 400..600
    assert win[0] == 400
    assert win[-1] == 599
    assert win.size == 200


def test_wraparound_preserves_chronology():
    """After wrap, extraction of recent audio is still chronological."""
    rb = RingBuffer(sample_rate=10, seconds=2)  # capacity 20
    rb.append(np.arange(30, dtype=np.int16))  # overwrites oldest 10 samples
    # oldest retained sample index = 10 (t=1.0), newest = 29 (t~2.9)
    assert rb.oldest_sample_index == 10
    got = rb.extract(1.0, 3.0)
    assert np.array_equal(got, np.arange(10, 30, dtype=np.int16))


def test_extract_rolled_off_audio_returns_overlap_only():
    """Requesting audio partly rolled off returns only the retained overlap."""
    rb = RingBuffer(sample_rate=10, seconds=2)  # capacity 20
    rb.append(np.arange(30, dtype=np.int16))
    # request t=[0,2): only t>=1.0 remains
    got = rb.extract(0.0, 2.0)
    assert got[0] == 10  # first retained sample
    assert got[-1] == 19


def test_append_larger_than_capacity_keeps_tail():
    """An append bigger than capacity keeps only the last `capacity` samples."""
    rb = RingBuffer(sample_rate=10, seconds=1)  # capacity 10
    rb.append(np.arange(25, dtype=np.int16))
    got = rb.extract(1.5, 2.5)  # newest 10 samples span t=1.5..2.5
    assert np.array_equal(got, np.arange(15, 25, dtype=np.int16))
    assert rb.total_written == 25


def test_single_append_wraps_across_end():
    """An append that crosses the physical end wraps into the front."""
    rb = RingBuffer(sample_rate=10, seconds=2)  # capacity 20
    rb.append(np.arange(15, dtype=np.int16))  # write cursor at 15
    rb.append(np.arange(15, 25, dtype=np.int16))  # 10 samples: wraps 15->20 then 0->5
    got = rb.extract(0.5, 2.5)  # last 20 samples
    assert np.array_equal(got, np.arange(5, 25, dtype=np.int16))


def test_empty_and_degenerate_windows():
    """Empty appends and inverted/zero windows return empty arrays."""
    rb = RingBuffer(sample_rate=10, seconds=2)
    rb.append(np.zeros(0, dtype=np.int16))  # no-op
    assert rb.total_written == 0
    rb.append(np.arange(5, dtype=np.int16))
    assert rb.extract(2.0, 1.0).size == 0  # inverted
    assert rb.extract(10.0, 11.0).size == 0  # entirely future
