"""Lazy, contained loading of the STT engine.

Loading distil-large-v3 + large-v3 + pyannote takes 30-120s warm and several
minutes cold, and needs ~5-6GB of the 2070's 8GB. Three consequences shape this
module:

* Load off the event loop (`asyncio.to_thread`) so the supervisor keeps polling
  and heartbeating while models come up — otherwise the console shows a dead
  worker for two minutes every restart.
* Never let a load failure kill the process. The supervisor stays alive and
  reports `failed` upstream, so the UI can say *why* instead of going silent.
* Distinguish deterministic failures from transient ones. A missing HF token or a
  blown VRAM budget will fail identically forever; retrying it every 30s produces
  nothing but log noise and masks the real cause.
"""

from __future__ import annotations

import asyncio
from typing import Any

from verbatim.core.logging import get_logger

log = get_logger("verbatim.worker.engine")

# Failures that will never resolve by retrying: bad config, not bad luck.
_TERMINAL_MARKERS = ("hf_token", "huggingface", "license", "gated", "vram")


class EngineHolder:
    """Holds the STT engine through `unloaded -> loading -> ready | failed`."""

    def __init__(self, loader=None, *, retry_max_s: float = 300.0) -> None:
        # Injected so tests never import torch.
        self._loader = loader
        self.state: str = "unloaded"
        self.error: str | None = None
        self.vram_gb: float | None = None
        self.engine: Any | None = None
        self._retry_max_s = retry_max_s
        self._task: asyncio.Task | None = None

    @property
    def ready(self) -> bool:
        return self.state == "ready"

    def snapshot(self) -> dict:
        """Shape reported upstream on every heartbeat."""
        return {
            "state": self.state,
            "vram_gb": self.vram_gb,
            "error": self.error,
        }

    def _load(self):
        if self._loader is not None:
            return self._loader()
        # Imported lazily: torch/faster-whisper must not be needed to import this
        # module, so the supervisor and its tests run on a CPU box.
        from verbatim.stt._real_models import load_engine

        return load_engine()

    def start(self) -> asyncio.Task:
        """Kick off loading in the background. Idempotent."""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run())
        return self._task

    async def run(self) -> None:
        # Bound the FIRST delay by retry_max_s too, not just its growth — a caller
        # that asks for a short cap means it, and an unbounded initial sleep makes
        # the retry path untestable.
        delay = min(5.0, self._retry_max_s)
        while True:
            self.state = "loading"
            self.error = None
            try:
                engine, vram = await asyncio.to_thread(self._load)
            except Exception as exc:  # noqa: BLE001
                message = str(exc)
                self.error = message
                self.state = "failed"
                if any(m in message.lower() for m in _TERMINAL_MARKERS):
                    # Deterministic config error — stop, and say so exactly once.
                    log.error("engine_load_failed_terminal", error=message)
                    return
                log.warning("engine_load_failed_retrying", error=message, retry_in_s=delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, self._retry_max_s)
                continue
            self.engine = engine
            self.vram_gb = vram
            self.state = "ready"
            log.info("engine_ready", vram_gb=vram)
            return
