"""GPU worker entrypoint: `python -m verbatim.worker_service.main`.

The process the standalone project's Dockerfile comment promised but never
shipped ("the GPU worker is started by the app's process manager in production").

It owns nothing but the GPU: no database, no AWS credentials, no Kalshi key. Work
arrives from DeepOdds over authenticated HTTPS and results go back the same way.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal

from verbatim.core.logging import configure_logging, get_logger
from verbatim.ingest.pipeline import ffmpeg_pcm_source
from verbatim.worker_service.client import DeepOddsClient
from verbatim.worker_service.engine_holder import EngineHolder
from verbatim.worker_service.supervisor import Supervisor

log = get_logger("verbatim.worker.main")


def _require(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(
            f"{name} is required. The GPU worker authenticates to DeepOdds with "
            f"DEEPODDS_API_BASE + VERBATIM_WORKER_TOKEN and needs nothing else."
        )
    return value


async def _amain() -> None:
    configure_logging()
    base = _require("DEEPODDS_API_BASE")
    token = _require("VERBATIM_WORKER_TOKEN")
    poll = float(os.environ.get("WORKER_POLL_SECONDS", "5"))

    client = DeepOddsClient(base, token)
    holder = EngineHolder()
    supervisor = Supervisor(
        client=client,
        engine_holder=holder,
        source_factory_builder=ffmpeg_pcm_source,
        poll_seconds=poll,
    )

    # Models load in the background; the supervisor polls and heartbeats meanwhile,
    # so the console shows "loading" rather than a dead worker for two minutes.
    holder.start()

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)

    runner = asyncio.create_task(supervisor.run_forever())
    log.info("worker_started", api=base, poll_s=poll)
    await stop.wait()

    log.info("worker_stopping")
    await supervisor.shutdown()
    runner.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await runner
    await client.aclose()
    log.info("worker_stopped")


def main() -> None:
    asyncio.run(_amain())


if __name__ == "__main__":  # pragma: no cover - process entrypoint
    main()
