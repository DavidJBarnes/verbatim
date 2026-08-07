# Verbatim GPU worker image.
#
# CUDA 12 + cuDNN 9 runtime — CTranslate2 (which backs faster-whisper) is
# sensitive to the cuDNN MAJOR version and fails against cuDNN 8 with cryptic
# libcudnn errors. Do not change this base without re-reading the README note.
#
# There is no frontend stage and no HTTP server: the console and API now live in
# DeepOdds, behind its JWT and against RDS. This image runs one process, the GPU
# worker, which pulls work and pushes results over authenticated HTTPS.

FROM nvidia/cuda:12.4.1-cudnn-runtime-ubuntu22.04

ENV DEBIAN_FRONTEND=noninteractive PYTHONUNBUFFERED=1

# ffmpeg is spawned by ingest; curl/ca-certificates for uv's Python download.
#
# NOTE: python3.12 is deliberately NOT installed from apt. This base is Ubuntu
# 22.04 (jammy), which ships Python 3.10 only — the previous `apt-get install
# python3.12` could never have succeeded, and the image had in fact never built.
# uv fetches a standalone 3.12 instead, which keeps the verified cuDNN 9 base and
# avoids pulling in the deadsnakes PPA.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# uv for dependency + interpreter management.
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
ENV UV_PYTHON=3.12 UV_PYTHON_INSTALL_DIR=/opt/uv-python UV_LINK_MODE=copy
RUN uv python install 3.12

WORKDIR /app
COPY backend/pyproject.toml backend/uv.lock* ./
# Runtime + GPU extras: torch, faster-whisper, pyannote, silero-vad, yt-dlp.
RUN uv sync --extra gpu --no-dev

COPY backend/ ./

# The GPU worker — the actual production process.
#
# This previously ran `alembic upgrade head && uvicorn verbatim.api.app:app` with
# a comment claiming "the GPU worker is started by the app's process manager in
# production". No such process existed: StreamWorker was only ever instantiated
# by smoke.py, so an armed stream was a database row nothing consumed. That gap
# is what verbatim/worker_service/ closes.
#
# verbatim/api/ is retained only because its tests hold the 100% coverage gate;
# removing it is a separate cleanup.
CMD ["uv", "run", "python", "-m", "verbatim.worker_service.main"]
