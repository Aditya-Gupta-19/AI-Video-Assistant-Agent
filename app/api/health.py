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
