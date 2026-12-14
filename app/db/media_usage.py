"""Account-level monthly media allowance measured before full transcription."""

from app.config import settings
from app.db import recording_sources
from app.db.pool import get_pool

MONTH = "date_trunc('month', statement_timestamp() AT TIME ZONE 'UTC')::date"


def _totals(conn, owner: str) -> dict:
    return conn.execute(
        f"SELECT {MONTH} AS month_start, COALESCE(sum(seconds), 0) AS used_seconds "
        f"FROM workspace_media_usage WHERE owner_id=%s AND month_start={MONTH}",
        (owner,),
    ).fetchone()


def current(owner: str) -> dict:
    with get_pool().connection() as conn:
        return {**_totals(conn, owner), "limit_seconds": settings.workspace_monthly_media_seconds or None}


def admit(job_id: str, seconds: int) -> str:
    with get_pool().connection() as conn:
        source = conn.execute(
            "SELECT c.id, c.owner_id FROM recording_sources s JOIN conversations c ON c.id=s.conversation_id "
            "WHERE s.job_id=%s",
            (job_id,),
        ).fetchone()
    if source is None:
        return "missing"
    with recording_sources.owned_write(source["owner_id"], source["id"]) as conn:
        if conn is None:
            return "missing"
        if conn.execute("SELECT 1 FROM workspace_media_usage WHERE job_id=%s", (job_id,)).fetchone():
            return "ok"
        totals = _totals(conn, source["owner_id"])
        limit = settings.workspace_monthly_media_seconds
        if limit and totals["used_seconds"] + seconds > limit:
            return "limited"
        conn.execute(
            "INSERT INTO workspace_media_usage (job_id, owner_id, month_start, seconds) VALUES (%s,%s,%s,%s)",
            (job_id, source["owner_id"], totals["month_start"], seconds),
        )
        return "ok"


def purge_old(limit: int = 500) -> int:
    with get_pool().connection() as conn:
        return conn.execute(
            "DELETE FROM workspace_media_usage WHERE job_id IN (SELECT u.job_id FROM workspace_media_usage u "
            "LEFT JOIN jobs j ON j.id=u.job_id "
            f"WHERE u.month_start < ({MONTH} - interval '1 month') "
            "AND (j.id IS NULL OR j.state IN ('done','done_partial','failed')) "
            "ORDER BY u.month_start, u.job_id FOR UPDATE OF u SKIP LOCKED LIMIT %s)",
            (limit,),
        ).rowcount
