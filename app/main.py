import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import health, jobs
from app.config import settings
from app.db.migrate import migrate
from app.db.pool import close_pool
from app.obs.logging import setup_logging
from app.worker.loop import run_forever


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    migrate()
    stop = threading.Event()
    worker = None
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
