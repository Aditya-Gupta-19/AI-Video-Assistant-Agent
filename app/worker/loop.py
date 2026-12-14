"""Background worker. Run: python -m app.worker.loop"""
import logging
import threading
import time

from app.config import settings
from app.db import queue
from app.db.migrate import migrate
from app.obs.logging import setup_logging
from app.worker import janitor
from app.worker.runner import run_job

log = logging.getLogger(__name__)


def run_forever(stop: threading.Event | None = None) -> None:
    """Claim and run jobs until `stop` is set. A failure of one iteration never kills the loop."""
    stop = stop or threading.Event()
    next_sweep = 0.0
    while not stop.is_set():
        try:
            if time.monotonic() >= next_sweep:
                janitor.sweep()
                next_sweep = time.monotonic() + settings.janitor_minutes * 60
            job = queue.claim(workspace_only=True)
            if job is None:
                stop.wait(settings.poll_seconds)
                continue
            run_job(job)
        except Exception:
            log.exception("worker loop error; continuing")
            stop.wait(settings.poll_seconds)


if __name__ == "__main__":
    setup_logging()
    migrate()
    run_forever()
