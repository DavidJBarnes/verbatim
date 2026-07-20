"""Rolling per-stream transcript window with per-word timestamps.

Stage-1 transcription appends words (each with stream-relative start/end times)
to a :class:`RollingTranscript`, which retains only the last ``window_seconds``
of speech. The matcher scans the concatenated text of this window, so a phrase
spoken across two audio chunks is still visible contiguously here.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Word:
    """A single recognized word with its stream-relative timing.

    Attributes:
        text: The word text (as emitted by the recognizer).
        start: Stream-relative start time in seconds.
        end: Stream-relative end time in seconds.
    """

    text: str
    start: float
    end: float


@dataclass
class RollingTranscript:
    """A time-bounded rolling window of recognized words.

    Attributes:
        window_seconds: How many seconds of trailing speech to retain.
        words: Retained words in time order (oldest first).
    """

    window_seconds: float
    words: list[Word] = field(default_factory=list)

    def add_words(self, new_words: list[Word]) -> None:
        """Append recognized words and evict any older than the window.

        Duplicate leading words (from chunk overlap) are dropped: a new word is
        skipped if a retained word already covers its start time with the same
        text, so overlap does not double the transcript.
        """
        for w in new_words:
            if self._is_overlap_duplicate(w):
                continue
            self.words.append(w)
        self._evict()

    def _is_overlap_duplicate(self, w: Word) -> bool:
        """Return True if ``w`` duplicates a recently added overlapping word."""
        for existing in reversed(self.words):
            if existing.start < w.start - self.window_seconds:
                break
            if existing.text == w.text and abs(existing.start - w.start) < 0.25:
                return True
        return False

    def _evict(self) -> None:
        """Drop words that fall outside the trailing window."""
        if not self.words:
            return
        newest_end = self.words[-1].end
        cutoff = newest_end - self.window_seconds
        self.words = [w for w in self.words if w.end >= cutoff]

    @property
    def text(self) -> str:
        """The window's text as a single space-joined string."""
        return " ".join(w.text for w in self.words)

    def words_in_span(self, start: float, end: float) -> list[Word]:
        """Return words overlapping the stream-relative span ``[start, end]``."""
        return [w for w in self.words if w.end >= start and w.start <= end]
