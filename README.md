# Verbatim

Real-time speech scanner for Kalshi **mention markets** ("Will *&lt;speaker&gt;* say
'*&lt;phrase&gt;*' by *&lt;date&gt;*?"). Verbatim listens to live political streams,
transcribes them locally on a single RTX 2070, detects settlement phrases the
instant they're spoken, and pushes an alert to your phone with the evidence and
the market link.

**Verbatim never trades.** It is alert-only by architecture — there is no
order-placement code anywhere in this repo, disabled or otherwise. You trade
manually, or not at all.

Its second product is its own scoreboard: it continuously logs the orderbook of
every watched market, so each detection yields a measurable answer to *"did we
hear it before the market repriced, and by how many seconds?"* — the
`edge_seconds` metric.

---

## How it works

```
yt-dlp/ffmpeg ─▶ ingest ─▶ silero-VAD chunks ─▶ stage-1 STT (distil-large-v3)
                   │                                      │
             180s ring buffer                    rolling 60s transcript
                   │                                      │
                   ▼                                 matcher (rapidfuzz)
        ±10s window on candidate ──▶ stage-2 STT (large-v3) + pyannote diarization
                   │                                      │
                   ▼                                      ▼
             WAV clip                        confirm ─▶ detection ─▶ ntfy alert
                                                          │
                                     Kalshi WS orderbook logger ─▶ edge_seconds
```

One GPU worker owns ingest + STT + matcher for all armed streams; the API,
market-data logger, scheduler, and alerts run in the main backend service.
Postgres is the system of record; the React console renders everything live over
a single websocket.

See `backend/verbatim/` for the services and `frontend/` for the console.

## Prerequisites

- **NVIDIA GPU** (RTX 2070 / 8GB VRAM target) with a recent **NVIDIA driver**.
- **CUDA 12** runtime and **cuDNN 9**. CTranslate2 (which backs faster-whisper)
  is **sensitive to the cuDNN major version** — it requires cuDNN 9 and will fail
  to load models against cuDNN 8 with cryptic `libcudnn` errors. The Docker image
  pins `nvidia/cuda:12.4.1-cudnn-runtime-ubuntu22.04`, which ships cuDNN 9. If you
  run outside Docker, install cuDNN 9 to match.
- **NVIDIA Container Toolkit** (for `docker compose` with GPU reservations).
- **ffmpeg** and **yt-dlp** on the host/container for stream capture.
- **Python 3.12** + [`uv`](https://docs.astral.sh/uv/); **Node 20** for the console.

Pinned model/runtime versions (see `backend/pyproject.toml` `[gpu]` extra):
`faster-whisper==1.0.3`, `pyannote.audio==3.3.1`, `silero-vad==5.1`,
`torch==2.3.1`. Models: stage-1 `distil-large-v3`, stage-2 `large-v3`, both at
`compute_type=int8_float16`; diarization `pyannote/speaker-diarization-3.1`.

## HuggingFace / pyannote license acceptance (required)

The diarization models are **gated**. Without a valid `HF_TOKEN` that has
accepted the licenses, the STT worker **hard-fails at startup** with
instructions. To enable it:

1. Create a HuggingFace account and a **read** token at
   <https://hf.co/settings/tokens>.
2. Accept the user conditions on **both** gated models:
   - <https://hf.co/pyannote/speaker-diarization-3.1>
   - <https://hf.co/pyannote/segmentation-3.0>
3. Export the token: `HF_TOKEN=hf_xxx` in your `.env`.

## cookies.txt for YouTube (optional)

YouTube throttles/blocks unauthenticated `yt-dlp` pulls. Export your browser
cookies to a `cookies.txt` (Netscape format, e.g. via a "Get cookies.txt"
browser extension) and set `YOUTUBE_COOKIES_PATH=/path/to/cookies.txt`. Ingest
passes it to `yt-dlp --cookies`.

## Configuration

Copy `.env.example` to `.env` and fill it in. Secrets
(`KALSHI_API_KEY_ID`, `KALSHI_PRIVATE_KEY_PATH`, `HF_TOKEN`, `ANTHROPIC_API_KEY`,
`NTFY_URL`, `NTFY_TOPIC`, `DATABASE_URL`) come from the environment only and are
never logged. Startup validates them and prints which capability degrades if one
is missing:

| Missing | Effect |
| --- | --- |
| `ANTHROPIC_API_KEY` | Rules parser runs in **raw-rules** mode; markets flagged `needs_review`, no phrase extraction. |
| `NTFY_URL` / `NTFY_TOPIC` | Push alerts disabled; detections still recorded. |
| `KALSHI_API_KEY_ID` / `KALSHI_PRIVATE_KEY_PATH` | Market discovery + orderbook logging + signing disabled. |
| `HF_TOKEN` | **Hard fail** (diarization is required) with the license steps above. |

Every tunable (thresholds, model pins, windows, retention, VRAM ceiling…) lives
in `backend/verbatim/core/config.py` with docstrings, and is mirrored in
`.env.example`.

## First-boot checklist

1. `cp .env.example .env` and fill in secrets (at minimum `HF_TOKEN`; add Kalshi,
   Anthropic, and ntfy for full capability).
2. Accept the pyannote licenses (above) with your `HF_TOKEN`.
3. Put your Kalshi RSA private key at `KALSHI_PRIVATE_KEY_PATH`.
4. `make smoke` — proves the full pipeline end-to-end on CPU with STT mocked
   (no GPU needed). You should see `SMOKE OK — detection …`.
5. `docker compose up --build` — starts postgres, ntfy, the GPU backend (runs
   Alembic migrations, then the API + console), and serves the console at
   <http://localhost:8000>.
6. Watch the backend logs: it asserts free VRAM, loads both whisper models and
   the diarizer, and logs measured VRAM per model (expected ≈ 5–6GB total; hard
   ceiling `VRAM_CEILING_GB=7.2`).
7. Open the console → **Watchlist** → use the manual **arm** form with a live
   stream URL (and attach discovered markets), or let the scheduler/scraper
   create listening windows.
8. When the phrase is spoken you get an urgent ntfy push with the transcript
   snippet, current yes bid/ask, seconds-to-deadline, the clip, and a link to
   the detection detail page (with the `edge_seconds` money chart).

Usable on a phone over ZeroTier — point your browser at the backend host:8000.

## Running tests

```bash
make test     # full suite with a 100% coverage gate
make cov      # coverage with a term-missing report
make lint     # ruff
make smoke    # end-to-end plumbing check, STT mocked, no GPU
```

All external services (Kalshi REST/WS, HuggingFace, Anthropic, ntfy, stream
URLs) and model inference are mocked; the suite runs on a CPU box against an
in-memory SQLite database. 163 tests, 100% coverage on the Python packages
(the GPU-only real-model loaders in `stt/_real_models.py` are excluded, per the
"tests exercise plumbing, not GPUs" contract).

## Database & migrations

Postgres is managed by Alembic from migration zero:

```bash
make migrate   # alembic upgrade head
```

The schema (`streams`, `listening_windows`, `markets`, `match_patterns`,
`transcript_chunks`, `candidates`, `detections`, `orderbook_snapshots`,
`orderbook_deltas`, `alerts`, `service_heartbeats`) is defined in
`backend/verbatim/core/models.py`.

## Layout

```
backend/verbatim/
  core/        config, logging, db, Kalshi client (RSA signing + resilient WS)
  ingest/      yt-dlp/ffmpeg → PCM, silero-VAD chunking, 180s ring buffer
  stt/         stage-1/stage-2 transcription, diarization, VRAM budget, latency
  watchlist/   Kalshi discovery, Anthropic rules parser, variant expansion
  matcher/     rapidfuzz scanning + two-stage confirmation + dedup
  marketdata/  Kalshi orderbook logger, edge_seconds scoreboard, retention
  alerts/      ntfy push + WAV clip extraction
  scheduler/   schedule scrape → listening windows, manual arm/disarm
  api/         FastAPI REST + websocket fan-out
  worker.py    the GPU worker glue (ingest→STT→matcher→confirm→clip→alert)
  smoke.py     end-to-end smoke pipeline (make smoke)
frontend/      React + Vite + TS + Tailwind console
```
