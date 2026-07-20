"""End-to-end smoke run: drive a detection through the full pipeline, no GPU.

``make smoke`` (and the integration test) call :func:`run_smoke`, which:

1. builds a synthetic watchlist (a market armed for "drill baby drill"),
2. reads a committed 30s WAV "stream" and feeds it through the real ingest
   pipeline (file byte source → PCM → ring buffer → voiced chunks),
3. runs a :class:`StreamWorker` with **mocked** STT models that transcribe the
   phrase, so the matcher raises a candidate, stage-2 confirms it, an evidence
   clip is written, and an (optionally mocked) ntfy alert fires,
4. returns the confirmed :class:`Detection`.

This proves the plumbing — ingest, transcript window, matcher, confirmation,
clip extraction, alerting, and persistence — works together on a CPU-only box.
"""

from __future__ import annotations

import wave
from collections.abc import AsyncIterator
from pathlib import Path

import numpy as np
from sqlalchemy.ext.asyncio import async_sessionmaker

from verbatim.alerts.ntfy import NtfyClient
from verbatim.core.logging import get_logger
from verbatim.core.models import Detection, Market, ParseStatus
from verbatim.ingest.pipeline import ByteSource
from verbatim.matcher.scanner import PatternRef
from verbatim.stt.engine import SpeakerSegment, STTEngine
from verbatim.stt.transcript import Word
from verbatim.watchlist.variants import expand_phrase
from verbatim.worker import StreamWorker

log = get_logger("verbatim.smoke")

SMOKE_PHRASE = "drill baby drill"
FIXTURE_WAV = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "smoke_30s.wav"


def read_wav_pcm(path: str | Path) -> tuple[np.ndarray, int]:
    """Read a mono 16-bit WAV file into an int16 array and its sample rate."""
    with wave.open(str(path), "rb") as w:
        sr = w.getframerate()
        frames = w.readframes(w.getnframes())
    return np.frombuffer(frames, dtype="<i2"), sr


def file_byte_source(path: str | Path, block_samples: int = 16000) -> ByteSource:
    """Return a byte source that streams a WAV file as PCM byte blocks."""
    pcm, _ = read_wav_pcm(path)

    async def source() -> AsyncIterator[bytes]:
        raw = pcm.tobytes()
        step = block_samples * 2  # 2 bytes/sample
        for i in range(0, len(raw), step):
            yield raw[i : i + step]

    return source


def _mock_engine() -> STTEngine:
    """Build an STT engine whose models transcribe the smoke phrase once.

    Stage 1 emits the phrase on the first chunk that contains speech, then falls
    silent so the matcher fires a single candidate; stage 2 always returns the
    phrase (high-confidence confirmation).
    """
    state = {"emitted": False}

    def stage1(samples: np.ndarray, beam: int) -> list[Word]:
        if state["emitted"]:
            return []
        state["emitted"] = True
        return _phrase_words(SMOKE_PHRASE)

    def stage2(samples: np.ndarray, beam: int) -> list[Word]:
        return _phrase_words(SMOKE_PHRASE)

    def diarize(samples: np.ndarray) -> list[SpeakerSegment]:
        return [SpeakerSegment("SPEAKER_00", 0.0, 30.0)]

    return STTEngine(stage1_transcribe=stage1, stage2_transcribe=stage2, diarize=diarize)


def _phrase_words(phrase: str) -> list[Word]:
    """Turn a phrase into evenly spaced words for the mock transcribers."""
    words: list[Word] = []
    t = 0.0
    for tok in phrase.split():
        words.append(Word(tok, t, t + 0.4))
        t += 0.5
    return words


async def _seed_watchlist(sessionmaker: async_sessionmaker) -> tuple[int, str, list[PatternRef]]:
    """Create the synthetic armed market and its patterns; return refs."""
    async with sessionmaker() as session:
        market = Market(
            ticker="SMOKE-DRILL",
            title="Will the speaker say 'drill baby drill'?",
            raw_rules="Resolves YES if the speaker says 'drill baby drill'.",
            parse_status=ParseStatus.PARSED,
            armed=True,
        )
        session.add(market)
        await session.flush()
        market_id, title = market.id, market.title
        refs: list[PatternRef] = []
        from verbatim.core.models import MatchPattern

        for variant in expand_phrase(SMOKE_PHRASE):
            pattern = MatchPattern(
                market_id=market_id, phrase=SMOKE_PHRASE, variant=variant.text,
                variant_kind=variant.kind,
            )
            session.add(pattern)
            await session.flush()
            refs.append(PatternRef(pattern.id, market_id, variant.text, SMOKE_PHRASE))
        await session.commit()
    return market_id, title, refs


async def run_smoke(
    sessionmaker: async_sessionmaker,
    *,
    wav_path: str | Path = FIXTURE_WAV,
    ntfy: NtfyClient | None = None,
    clips_dir: str | None = None,
) -> Detection:
    """Run the full smoke pipeline and return the confirmed detection.

    Raises:
        RuntimeError: if no detection was produced (the plumbing is broken).
    """
    market_id, title, refs = await _seed_watchlist(sessionmaker)
    engine = _mock_engine()
    worker = StreamWorker(
        stream_id=1,
        engine=engine,
        ntfy=ntfy or NtfyClient(base_url="", topic=""),  # degraded by default
        sessionmaker=sessionmaker,
        source_factory=file_byte_source(wav_path),
        patterns=refs,
        expected_speaker="Speaker",
        market_titles={market_id: title},
        clips_dir=clips_dir,
    )
    await worker.run(max_restarts=1)

    if not worker.detections:
        raise RuntimeError("smoke pipeline produced no detection")
    async with sessionmaker() as session:
        detection = await session.get(Detection, worker.detections[0])
    assert detection is not None
    log.info("smoke_complete", detection_id=detection.id, state=detection.state.value)
    return detection


def main() -> None:  # pragma: no cover - CLI entrypoint exercised via `make smoke`
    """CLI entrypoint: run the smoke against an in-memory SQLite DB."""
    import asyncio
    import tempfile

    from sqlalchemy.ext.asyncio import create_async_engine

    from verbatim.core.db import Base

    async def _go() -> None:
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(bind=engine, expire_on_commit=False)
        with tempfile.TemporaryDirectory() as clips:
            det = await run_smoke(maker, clips_dir=clips)
        print("SMOKE OK — detection", det.id, det.state.value,
              f"stage2_score={det.stage2_score:.1f}", f"clip={det.clip_path}")
        await engine.dispose()

    asyncio.run(_go())


if __name__ == "__main__":  # pragma: no cover
    main()
