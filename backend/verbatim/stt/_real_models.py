"""GPU-backed model loaders for the STT engine (production only).

This module is intentionally excluded from unit-test coverage (see
``pyproject.toml``): it imports ``faster_whisper``/``pyannote``/``torch`` and
loads multi-gigabyte models onto the RTX 2070. The engine plumbing it wires up
is fully tested elsewhere with mocked callables.

At startup it:
* verifies the device has enough free VRAM and CUDA is present,
* loads ``distil-large-v3`` (stage 1) and ``large-v3`` (stage 2) at
  ``int8_float16``, measuring each model's resident VRAM,
* loads the gated pyannote diarizer (hard-fails with license instructions if
  ``HF_TOKEN`` is missing),
* asserts the measured total is within the configured ceiling.
"""

from __future__ import annotations

import numpy as np

from verbatim.core.config import settings
from verbatim.core.logging import get_logger
from verbatim.stt.engine import SpeakerSegment, STTEngine
from verbatim.stt.transcript import Word
from verbatim.stt.vram import (
    ModelVram,
    VramBudgetError,
    assert_device_fits,
    assert_models_fit,
    torch_vram_probe,
)

log = get_logger("verbatim.stt.models")

HF_LICENSE_HELP = (
    "HF_TOKEN is required for the gated pyannote diarization models. Accept the "
    "user conditions at https://hf.co/pyannote/speaker-diarization-3.1 and "
    "https://hf.co/pyannote/segmentation-3.0, create a read token at "
    "https://hf.co/settings/tokens, and export it as HF_TOKEN."
)


def _measure_gb(probe=torch_vram_probe) -> float:
    """Return currently used VRAM in GB (total - free)."""
    free_gb, total_gb = probe()
    return total_gb - free_gb


def _whisper_transcriber(model):
    """Adapt a faster-whisper model to the engine's Transcriber signature."""

    def transcribe(samples: np.ndarray, beam_size: int) -> list[Word]:
        audio = samples.astype("float32") / 32768.0
        segments, _ = model.transcribe(
            audio, beam_size=beam_size, language="en", word_timestamps=True, vad_filter=True
        )
        words: list[Word] = []
        for seg in segments:
            for w in seg.words or []:
                words.append(Word(w.word.strip(), w.start, w.end))
        return words

    return transcribe


def _pyannote_diarizer(pipeline):
    """Adapt a pyannote pipeline to the engine's Diarizer signature."""
    import torch

    def diarize(samples: np.ndarray) -> list[SpeakerSegment]:
        audio = torch.from_numpy(samples.astype("float32") / 32768.0).unsqueeze(0)
        annotation = pipeline({"waveform": audio, "sample_rate": settings.ingest_sample_rate})
        return [
            SpeakerSegment(speaker=label, start=turn.start, end=turn.end)
            for turn, _, label in annotation.itertracks(yield_label=True)
        ]

    return diarize


def load_engine() -> tuple[STTEngine, float]:  # pragma: no cover - GPU + gated models
    """Load both whisper models and the diarizer, enforcing the VRAM budget.

    Returns:
        The wired :class:`STTEngine` and the measured total model VRAM (GB).

    Raises:
        VramBudgetError: if the device lacks VRAM or the ceiling is exceeded.
        RuntimeError: if ``HF_TOKEN`` is missing (with license instructions).
    """
    from faster_whisper import WhisperModel
    from pyannote.audio import Pipeline

    if not settings.hf_token:
        raise RuntimeError(HF_LICENSE_HELP)

    # Rough lower bound for both models before loading anything.
    assert_device_fits(required_gb=5.0, probe=torch_vram_probe)

    before = _measure_gb()
    stage1 = WhisperModel(
        settings.stt_stage1_model, device="cuda", compute_type=settings.stt_compute_type
    )
    after_s1 = _measure_gb()

    stage2 = WhisperModel(
        settings.stt_stage2_model, device="cuda", compute_type=settings.stt_compute_type
    )
    after_s2 = _measure_gb()

    pipeline = Pipeline.from_pretrained(
        settings.diarization_model, use_auth_token=settings.hf_token
    )
    if pipeline is None:
        raise RuntimeError(HF_LICENSE_HELP)
    import torch

    pipeline.to(torch.device("cuda"))
    after_dia = _measure_gb()

    measured = [
        ModelVram("stage1_distil_large_v3", after_s1 - before),
        ModelVram("stage2_large_v3", after_s2 - after_s1),
        ModelVram("pyannote_diarization", after_dia - after_s2),
    ]
    total = assert_models_fit(measured, settings.vram_ceiling_gb)
    if total <= 0:
        raise VramBudgetError("Measured zero model VRAM; CUDA loading likely failed.")

    engine = STTEngine(
        stage1_transcribe=_whisper_transcriber(stage1),
        stage2_transcribe=_whisper_transcriber(stage2),
        diarize=_pyannote_diarizer(pipeline),
    )
    log.info("stt_engine_loaded", total_vram_gb=round(total, 3))
    return engine, total
