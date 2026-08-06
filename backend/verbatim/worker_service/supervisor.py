"""Supervises one StreamRunner per armed stream.

This is the piece the standalone project never had: `StreamWorker` existed and was
smoke-tested, but nothing polled for armed streams, loaded real models, or restarted
a crashed runner — `POST /streams/arm` wrote a row that nothing consumed.

Responsibilities:
  * poll DeepOdds for the work list
  * spawn a runner per armed stream, stop runners for streams no longer armed
  * hot-swap the pattern set when its fingerprint changes (no restart)
  * restart crashed runners with backoff, and report status upstream
  * heartbeat every poll, including the engine's load state
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from verbatim.core.logging import get_logger
from verbatim.matcher.scanner import PatternRef
from verbatim.worker_service.client import DeepOddsClient
from verbatim.worker_service.engine_holder import EngineHolder
from verbatim.worker_service.runner import StreamRunner

log = get_logger("verbatim.worker.supervisor")

_MAX_CONSECUTIVE_FAILURES = 3


@dataclass
class _Running:
    runner: StreamRunner
    task: asyncio.Task
    failures: int = 0


@dataclass
class Supervisor:
    client: DeepOddsClient
    engine_holder: EngineHolder
    source_factory_builder: Any  # (url) -> ByteSource
    poll_seconds: float = 5.0
    clips_enabled: bool = True

    running: dict[int, _Running] = field(default_factory=dict, init=False)
    _fingerprint: str | None = field(default=None, init=False)
    _wake: asyncio.Event = field(default_factory=asyncio.Event, init=False)
    _stopping: bool = field(default=False, init=False)

    def wake(self) -> None:
        """Cut the poll interval short (used on shutdown)."""
        self._wake.set()

    async def run_forever(self) -> None:
        while not self._stopping:
            try:
                await self.tick()
            except Exception as exc:  # noqa: BLE001 — a bad tick must not end the loop
                log.warning("supervisor_tick_failed", error=str(exc))
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.poll_seconds)
                self._wake.clear()
            except TimeoutError:
                pass

    async def tick(self) -> None:
        work = await self.client.fetch_work()
        streams = {s["id"]: s for s in work.get("streams", [])}
        patterns = [
            PatternRef(
                pattern_id=p["id"], market_id=p["market_id"],
                variant=p["variant"], phrase=p["phrase"],
            )
            for p in work.get("patterns", [])
        ]
        titles = {int(k): v for k, v in (work.get("market_titles") or {}).items()}
        fingerprint = work.get("patterns_fingerprint")

        # Patterns changed -> update every live runner in place. No restart: ingest
        # is expensive to re-establish and the scan set is read per chunk.
        if fingerprint != self._fingerprint:
            for rec in self.running.values():
                rec.runner.update_patterns(patterns)
                rec.runner.market_titles = titles
            self._fingerprint = fingerprint

        # Stop runners whose stream is no longer armed.
        for stream_id in list(self.running):
            if stream_id not in streams:
                await self._stop(stream_id, report="idle")

        # Start runners for newly armed streams — but only once models are up,
        # otherwise we would consume a live stream we cannot transcribe.
        if self.engine_holder.ready:
            for stream_id, spec in streams.items():
                if stream_id not in self.running:
                    self._start(stream_id, spec, patterns, titles)

        await self.client.push_heartbeat(
            {
                "service": "supervisor",
                "detail": {
                    "armed": len(streams),
                    "running": len(self.running),
                    "engine": self.engine_holder.snapshot(),
                },
            }
        )

    def _start(
        self, stream_id: int, spec: dict, patterns: list[PatternRef], titles: dict[int, str]
    ) -> None:
        runner = StreamRunner(
            stream_id=stream_id,
            engine=self.engine_holder.engine,
            client=self.client,
            source_factory=self.source_factory_builder(spec["url"]),
            patterns=list(patterns),
            expected_speaker=spec.get("expected_speaker"),
            market_titles=titles,
            clips_enabled=self.clips_enabled,
        )
        task = asyncio.create_task(self._supervise(stream_id, runner))
        self.running[stream_id] = _Running(runner=runner, task=task)
        log.info("stream_started", stream_id=stream_id, url=spec["url"])

    async def _supervise(self, stream_id: int, runner: StreamRunner) -> None:
        """Run one stream, reporting live/dead and restarting on unexpected exit.

        IngestPipeline already restarts a dead ffmpeg internally with backoff, so
        `run()` returning at all means something structural — not a blip.
        """
        await self.client.push_stream_status(stream_id, "live")
        try:
            await runner.run()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("stream_crashed", stream_id=stream_id, error=str(exc))
        finally:
            await runner.flush_transcripts()

        rec = self.running.get(stream_id)
        if rec is None or self._stopping:
            return
        rec.failures += 1
        if rec.failures >= _MAX_CONSECUTIVE_FAILURES:
            log.error("stream_dead", stream_id=stream_id, failures=rec.failures)
            await self.client.push_stream_status(
                stream_id, "dead", restart_count=rec.failures
            )
            self.running.pop(stream_id, None)
            return
        backoff = min(2 ** rec.failures, 30)
        log.info("stream_restarting", stream_id=stream_id, in_s=backoff)
        await asyncio.sleep(backoff)
        rec.task = asyncio.create_task(self._supervise(stream_id, rec.runner))

    async def _stop(self, stream_id: int, *, report: str | None = None) -> None:
        rec = self.running.pop(stream_id, None)
        if rec is None:
            return
        rec.runner.stop()
        rec.task.cancel()
        try:
            await rec.task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
        if report:
            await self.client.push_stream_status(stream_id, report)
        log.info("stream_stopped", stream_id=stream_id)

    async def shutdown(self) -> None:
        self._stopping = True
        self.wake()
        for stream_id in list(self.running):
            await self._stop(stream_id, report="idle")
