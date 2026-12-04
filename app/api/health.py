import psycopg
from fastapi import APIRouter, HTTPException

from app.db.pool import get_pool

router = APIRouter()


@router.get("/health")
def health() -> dict:
    try:
        with get_pool().connection() as conn:
            conn.execute("SELECT 1")
    except psycopg.Error:  # includes pool timeouts
        raise HTTPException(503, "database unavailable") from None
    return {"status": "ok"}


@router.get("/stats")
def stats() -> dict:
    """Queue depth and provider counters (calls, 429s, fallbacks, circuit trips) since this process started."""
    from app.db import queue
    from app.llm.providers import missing
    from app.obs.metrics import counters

    return {"jobs": queue.stats(), "counters": dict(sorted(counters.items())), "missing_models": missing}
