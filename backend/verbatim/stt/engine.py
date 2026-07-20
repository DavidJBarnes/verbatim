"""Two-stage STT engine.

* **Stage 1** (always on): a fast streaming transcriber (faster-whisper
  ``distil-large-v3``) over each voiced chunk, feeding a rolling transcript
  window.
* **Stage 2** (on candidate only): a high-accuracy transcriber
  (``large-v3``, beam 5) over the ±N-second raw-audio window around the
  candidate, plus pyannote diarization *of that window only* to advisory-label
  whether the expected speaker uttered the phrase.

The model callables and the diarizer are injected (see
``verbatim.stt._real_models`` for the GPU-backed implementations), so this
module — the plumbing and timing — is fully unit-tested without a GPU. Speaker
verification is advisory metadata and never suppresses a detection.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone

import numpy as np

from verbatim.core.config import settings
from verbatim.core.logging import get_logger
from verbatim.ingest.chunker import AudioChunk
from verbatim.stt.transcript import RollingTranscript, Word

log = get_logger("verbatim.stt.engine")

# (samples, beam_size) -> recognized words with window-relative timing.
Transcriber = Callable[[np.ndarray, int], "list[Word]"]


@dataclass(frozen=True)
class SpeakerSegment:
    """A diarized speaker turn within a window (window-relative seconds)."""

    speaker: str
    start: float
    end: float


# (samples) -> list of diarized speaker segments (window-relative).
Diarizer = Callable[[np.ndarray], "list[SpeakerSegment]"]
# (label, samples, expected) -> True/False/None(unknown); advisory only.
SpeakerVerifier = Callable[[str, np.ndarray, str | None], "bool | None"]


@dataclass
class Stage1Result:
    """Stage-1 output for one chunk.

    Attributes:
        text: Chunk transcript.
        words: Words with stream-relative timing (offset applied).
        done_ts: Wall-clock completion time of stage 1.
    """

    text: str
    words: list[Word]
    done_ts: datetime


@dataclass
class Stage2Result:
    """Stage-2 confirmation output over the candidate window.

    Attributes:
        text: High-accuracy transcript of the window.
        words: Words with window-relative timing.
        speaker_label: Diarized label overlapping the phrase, if any.
        speaker_is_expected: Advisory verification (True/False/None-unknown).
        done_ts: Wall-clock completion time of stage 2.
    """

    text: str
    words: list[Word]
    speaker_label: str | None
    speaker_is_expected: bool | None
    done_ts: datetime


def _default_verifier(label: str, samples: np.ndarray, expected: str | None) -> bool | None:
    """Default advisory verifier: diarization labels are anonymous → unknown."""
    return None


@dataclass
class STTEngine:
    """Coordinates stage-1 and stage-2 transcription plus diarization.

    Attributes:
        stage1_transcribe: Fast transcriber callable.
        stage2_transcribe: Accurate transcriber callable.
        diarize: Diarizer callable (run on the stage-2 window only).
        verify_speaker: Advisory speaker verifier.
    """

    stage1_transcribe: Transcriber
    stage2_transcribe: Transcriber
    diarize: Diarizer
    verify_speaker: SpeakerVerifier = _default_verifier
    transcripts: dict[int, RollingTranscript] = field(default_factory=dict)

    def _now(self) -> datetime:
        """Return the current UTC time (indirection point for tests)."""
        return datetime.now(tz=timezone.utc)

    def transcript_for(self, stream_id: int) -> RollingTranscript:
        """Return (creating if needed) the rolling transcript for a stream."""
        if stream_id not in self.transcripts:
            self.transcripts[stream_id] = RollingTranscript(
                window_seconds=settings.stt_transcript_window_seconds
            )
        return self.transcripts[stream_id]

    def stage1(self, stream_id: int, chunk: AudioChunk) -> Stage1Result:
        """Run stage-1 transcription for a chunk and update the rolling window.

        Words are offset by the chunk's stream position so their timestamps are
        stream-relative, then merged into the per-stream rolling transcript.
        """
        raw_words = self.stage1_transcribe(chunk.samples, settings.stt_stage1_beam)
        offset = chunk.stream_offset_s
        words = [Word(w.text, w.start + offset, w.end + offset) for w in raw_words]
        transcript = self.transcript_for(stream_id)
        transcript.add_words(words)
        text = " ".join(w.text for w in words)
        done = self._now()
        log.info("stage1_done", stream_id=stream_id, words=len(words))
        return Stage1Result(text=text, words=words, done_ts=done)

    def confirm(
        self,
        window_samples: np.ndarray,
        phrase_center_s: float,
        expected_speaker: str | None,
    ) -> Stage2Result:
        """Run stage-2 transcription + diarization over a candidate window.

        Args:
            window_samples: The ±N-second raw audio around the candidate.
            phrase_center_s: Window-relative time of the phrase to label.
            expected_speaker: Name of the expected speaker (advisory).
        """
        words = self.stage2_transcribe(window_samples, settings.stt_stage2_beam)
        text = " ".join(w.text for w in words)
        segments = self.diarize(window_samples)
        label = self._speaker_at(segments, phrase_center_s)
        is_expected = (
            self.verify_speaker(label, window_samples, expected_speaker)
            if label is not None
            else None
        )
        done = self._now()
        log.info("stage2_done", words=len(words), speaker=label, expected=is_expected)
        return Stage2Result(
            text=text,
            words=words,
            speaker_label=label,
            speaker_is_expected=is_expected,
            done_ts=done,
        )

    @staticmethod
    def _speaker_at(segments: list[SpeakerSegment], t: float) -> str | None:
        """Return the diarized speaker label covering time ``t``, if any.

        Falls back to the segment with the greatest overlap of ``t`` when no
        segment strictly contains it.
        """
        for seg in segments:
            if seg.start <= t <= seg.end:
                return seg.speaker
        if not segments:
            return None
        nearest = min(segments, key=lambda s: min(abs(s.start - t), abs(s.end - t)))
        return nearest.speaker
