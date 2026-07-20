# Verbatim backend image.
#
# Stage 1 builds the frontend; stage 2 is a CUDA 12 + cuDNN 9 runtime (required
# by CTranslate2 / faster-whisper — see README for the cuDNN sensitivity note),
# with Python 3.12 and the backend installed via uv.

# ---- frontend build ---------------------------------------------------------
FROM node:20-slim AS frontend
WORKDIR /web
COPY frontend/package.json frontend/package-lock.json* ./
RUN npm install
COPY frontend/ ./
RUN npm run build   # -> /web/dist

# ---- backend runtime --------------------------------------------------------
FROM nvidia/cuda:12.4.1-cudnn-runtime-ubuntu22.04

ENV DEBIAN_FRONTEND=noninteractive PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3.12 python3.12-venv python3-pip ffmpeg curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# uv for dependency management.
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app
COPY backend/pyproject.toml backend/uv.lock* ./
# Install runtime + GPU extras (torch/faster-whisper/pyannote/silero-vad).
RUN uv sync --extra gpu --no-dev

COPY backend/ ./
# Bring in the built console so the API can serve it at /.
COPY --from=frontend /web/dist /app/../frontend/dist

EXPOSE 8000
# Run migrations then launch the API (the GPU worker is started by the app's
# process manager in production; see README first-boot checklist).
CMD ["sh", "-c", "uv run alembic upgrade head && uv run uvicorn verbatim.api.app:app --host 0.0.0.0 --port 8000"]
