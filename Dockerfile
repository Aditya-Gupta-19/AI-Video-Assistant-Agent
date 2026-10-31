# Backend image: the API and the background worker in ONE process (RUN_WORKER=true).
# Render needs Docker because ffmpeg is not in its native runtime.
#
# Layers are ordered slowest-changing first, so editing app code never re-downloads the models:
#   deps (system packages, Python packages, models)  ->  base (+ app code)  ->  test | prod

FROM python:3.12-slim AS deps
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg graphviz libpango-1.0-0 libpangoft2-1.0-0 fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1 PATH="/app/.venv/bin:$PATH" MODEL_DIR=/app/models
COPY pyproject.toml uv.lock ./
# The cache mount keeps uv's downloaded wheels between builds, so a changed lock file re-downloads only what changed.
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --no-install-project
# Bake the local models into the image so a restart (Render wipes the disk) never re-downloads ~300 MB.
# These two values are also read by the app at run time, so image and app cannot disagree.
ARG WHISPER_LOCAL_MODEL=base
ARG EMBED_MODEL=BAAI/bge-small-en-v1.5
ENV WHISPER_LOCAL_MODEL=$WHISPER_LOCAL_MODEL EMBED_MODEL=$EMBED_MODEL
RUN python -c "import os; \
from faster_whisper import WhisperModel; from fastembed import TextEmbedding; \
WhisperModel(os.environ['WHISPER_LOCAL_MODEL'], device='cpu', compute_type='int8', download_root='/app/models/whisper'); \
TextEmbedding(os.environ['EMBED_MODEL'], cache_dir='/app/models/embed'); print('models ready')" \
    && chmod -R a+rwX /app/models
# ^ chmod in the SAME layer: a later `chown -R` would store the 215 MB of models a second time.

FROM deps AS base
COPY app ./app
COPY migrations ./migrations

# Tests run in Linux because WeasyPrint and Graphviz are awkward on Windows:  docker build --target test .
FROM base AS test
RUN uv sync --frozen --no-install-project
COPY tests ./tests
COPY ui ./ui

FROM base AS prod
# Render injects PORT (default 10000) and routes to it; locally it stays 8000.
ENV UPLOAD_DIR=/data/uploads WORK_DIR=/data/work RUN_WORKER=true PORT=8000
RUN useradd --create-home app && mkdir -p /data && chown app /data
USER app
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=5s --start-period=40s --retries=5 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://localhost:%s/health' % os.environ['PORT'], timeout=4)"
# One process only: the worker thread, rate-limit windows and provider counters all live in it.
# Shell form so ${PORT} expands; exec makes uvicorn receive SIGTERM directly (clean shutdown on redeploy).
# This must stay the LAST stage: Render builds the last stage and has no target setting.
CMD exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT}
