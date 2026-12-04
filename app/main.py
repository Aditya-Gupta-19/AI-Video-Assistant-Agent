import logging
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import health, jobs
from app.config import settings
from app.db.migrate import migrate
from app.db.pool import close_pool
from app.llm import providers
from app.obs.logging import setup_logging
from app.qa.stages import _embedder
from app.worker.loop import run_forever


def _startup_checks() -> None:
    """Off the request path, so a slow provider never delays startup."""
    log = logging.getLogger(__name__)
    try:
        for name in providers.check_models():  # a retired model name fails every call; say so loudly, once
            log.error("configured model does not exist at the provider; fix the model name in the settings",
                      extra={"extra_fields": {"model": name}})
        if settings.run_worker:
            _embedder()  # ~6 s to load: pay it now, not in the first job or the first question
    except Exception:
        log.exception("startup checks failed")


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    migrate()
    stop = threading.Event()
    worker = None
    threading.Thread(target=_startup_checks, name="startup-checks", daemon=True).start()
    if settings.run_worker:  # one service: the API process also works through the job queue
        worker = threading.Thread(target=run_forever, args=(stop,), name="worker", daemon=True)
        worker.start()
    yield
    stop.set()
    if worker:
        worker.join(timeout=10)
    close_pool()


app = FastAPI(title="AI Video Assistant", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins, allow_methods=["GET", "POST"],
                   allow_headers=["*"])
app.include_router(health.router)
app.include_router(jobs.router)
