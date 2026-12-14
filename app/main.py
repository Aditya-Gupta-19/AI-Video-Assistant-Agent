import logging
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import (
    conversation_events,
    conversations,
    health,
    learning,
    link_imports,
    operations,
    recording_uploads,
    recordings,
    workspace_chat,
)
from app.config import settings
from app.db.migrate import migrate
from app.db.pool import close_pool
from app.obs.logging import setup_logging
from app.qa.stages import _embedder
from app.worker.loop import run_forever


def _startup_checks() -> None:
    """Off the request path, so a slow provider never delays startup."""
    log = logging.getLogger(__name__)
    try:
        _embedder()  # Warm the embedding model without blocking HTTP startup.
    except Exception:
        log.exception("startup checks failed")


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    migrate()
    stop = threading.Event()
    worker = None
    if settings.run_worker:  # one service: the API process also works through the job queue
        threading.Thread(target=_startup_checks, name="startup-checks", daemon=True).start()
        worker = threading.Thread(target=run_forever, args=(stop,), name="worker", daemon=True)
        worker.start()
    yield
    stop.set()
    if worker:
        worker.join(timeout=10)
    close_pool()


app = FastAPI(title="AI Video Assistant", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins,
                   allow_methods=["GET", "POST", "DELETE"],
                   allow_headers=["*"])
app.include_router(health.router)
app.include_router(conversations.router)
app.include_router(recordings.router)
app.include_router(recording_uploads.router)
app.include_router(link_imports.router)
app.include_router(workspace_chat.router)
app.include_router(learning.router)
app.include_router(conversation_events.router)
app.include_router(operations.router)
