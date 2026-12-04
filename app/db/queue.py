"""Postgres-backed job queue. A job is claimed by taking a lease; if the worker dies the lease
expires and another claim picks the job up again (stages already saved are skipped by the runner)."""
import secrets

from psycopg.types.json import Jsonb

from app.config import settings
from app.db.pool import get_pool


def enqueue(params: dict, content_hash: str | None = None, client: str | None = None) -> str:
    job_id = secrets.token_urlsafe(16)  # unguessable: there is no login, the id is the capability
    with get_pool().connection() as conn:
        conn.execute(
            "INSERT INTO jobs (id, params, content_hash, client, expires_at) "
            "VALUES (%s, %s, %s, %s, now() + make_interval(hours => %s))",
            (job_id, Jsonb(params), content_hash, client, settings.job_retention_hours),
        )
    return job_id


def claim() -> dict | None:
    """Take the oldest queued job, or a running job whose lease expired. None if nothing to do."""
    with get_pool().connection() as conn:
        # Jobs that already used all attempts are failed here instead of being retried forever.
        conn.execute(
            "UPDATE jobs SET state='failed', error_code='internal_error', "
            "error_message='Something went wrong on our side.', "
            "next_step='Try again; if it repeats, report the job id.', updated_at=now() "
            "WHERE state='running' AND locked_until < now() AND attempts >= %s",
            (settings.max_attempts,),
        )
        return conn.execute(
            "UPDATE jobs SET state='running', attempts=attempts+1, updated_at=now(), "
            "locked_until = now() + make_interval(secs => %(lease)s) "
            "WHERE id = (SELECT id FROM jobs "
            "            WHERE state='queued' OR (state='running' AND locked_until < now()) "
            "            ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1) "
            "RETURNING *",
            {"lease": settings.lease_seconds},
        ).fetchone()


def heartbeat(job_id: str, stage: str | None = None) -> None:
    with get_pool().connection() as conn:
        conn.execute(
            "UPDATE jobs SET locked_until = now() + make_interval(secs => %s), "
            "stage = COALESCE(%s, stage), updated_at = now() WHERE id = %s",
            (settings.lease_seconds, stage, job_id),
        )


def finish(job_id: str, partial: bool = False) -> None:
    with get_pool().connection() as conn:
        conn.execute(
            "UPDATE jobs SET state=%s, partial=%s, locked_until=NULL, updated_at=now() "
            "WHERE id=%s AND error_code IS DISTINCT FROM 'cancelled'",
            ("done_partial" if partial else "done", partial, job_id),
        )


def fail(job_id: str, code: str, message: str, next_step: str) -> None:
    with get_pool().connection() as conn:
        conn.execute(
            "UPDATE jobs SET state='failed', error_code=%s, error_message=%s, next_step=%s, "
            "locked_until=NULL, updated_at=now() WHERE id=%s AND error_code IS DISTINCT FROM 'cancelled'",
            (code, message, next_step, job_id),
        )


def cancel(job_id: str) -> bool:
    """Stop a waiting or running job. The worker notices before its next stage (see runner). False if it was already over."""
    with get_pool().connection() as conn:
        return conn.execute(
            "UPDATE jobs SET state='failed', error_code='cancelled', error_message='The analysis was stopped.', "
            "next_step='Add another video whenever you are ready.', locked_until=NULL, updated_at=now() "
            "WHERE id=%s AND state IN ('queued','running')", (job_id,)).rowcount == 1


def is_cancelled(job_id: str) -> bool:
    with get_pool().connection() as conn:
        return conn.execute("SELECT 1 FROM jobs WHERE id=%s AND error_code='cancelled'", (job_id,)).fetchone() is not None


def get_job(job_id: str) -> dict | None:
    with get_pool().connection() as conn:
        return conn.execute("SELECT * FROM jobs WHERE id = %s", (job_id,)).fetchone()


def save_result(job_id: str, stage: str, payload: dict, key: str = "") -> None:
    with get_pool().connection() as conn:
        conn.execute(
            "INSERT INTO stage_results (job_id, stage, key, payload) VALUES (%s,%s,%s,%s) "
            "ON CONFLICT (job_id, stage, key) DO UPDATE SET payload = EXCLUDED.payload",
            (job_id, stage, key, Jsonb(payload)),
        )


def get_result(job_id: str, stage: str, key: str = "") -> dict | None:
    with get_pool().connection() as conn:
        row = conn.execute(
            "SELECT payload FROM stage_results WHERE job_id=%s AND stage=%s AND key=%s",
            (job_id, stage, key),
        ).fetchone()
    return row["payload"] if row else None


def finished_stages(job_id: str) -> set[str]:
    with get_pool().connection() as conn:
        rows = conn.execute(
            "SELECT stage FROM stage_results WHERE job_id=%s AND key=''", (job_id,)
        ).fetchall()
    return {r["stage"] for r in rows}


def stage_warnings(job_id: str) -> dict[str, list[str]]:
    """Finished stage -> its warnings, without loading the payloads (one of them is the whole transcript)."""
    with get_pool().connection() as conn:
        rows = conn.execute(
            "SELECT stage, payload->'warnings' AS w FROM stage_results WHERE job_id=%s AND key=''", (job_id,)
        ).fetchall()
    return {r["stage"]: r["w"] or [] for r in rows}


def mark_ready(job_id: str) -> None:
    """The summary and chat are usable from here on; only the report files are still to come."""
    with get_pool().connection() as conn:
        conn.execute("UPDATE jobs SET ready_at = now() WHERE id=%s AND ready_at IS NULL", (job_id,))


def count_active(client: str | None = None) -> int:
    """Jobs waiting or running, overall or for one client."""
    sql, args = "SELECT count(*) AS n FROM jobs WHERE state IN ('queued','running')", ()
    if client:
        sql, args = sql + " AND client = %s", (client,)
    with get_pool().connection() as conn:
        return conn.execute(sql, args).fetchone()["n"]


def count_recent(hours: int = 24) -> int:
    with get_pool().connection() as conn:
        return conn.execute(
            "SELECT count(*) AS n FROM jobs WHERE created_at > now() - make_interval(hours => %s)", (hours,)
        ).fetchone()["n"]


def find_done(content_hash: str) -> str | None:
    """A finished, unexpired job for the same file content, so identical uploads are not analysed twice."""
    with get_pool().connection() as conn:
        row = conn.execute(
            "SELECT id FROM jobs WHERE content_hash=%s AND state IN ('done','done_partial') AND expires_at > now() "
            "ORDER BY created_at DESC LIMIT 1", (content_hash,)).fetchone()
    return row["id"] if row else None


def purge_expired() -> int:
    """Delete expired jobs (cascades to results, passages, reports). A job whose lease is live is left alone."""
    with get_pool().connection() as conn:
        return conn.execute(
            "DELETE FROM jobs WHERE expires_at < now() AND (state <> 'running' OR locked_until < now())"
        ).rowcount


def stats() -> dict:
    with get_pool().connection() as conn:
        rows = conn.execute("SELECT state, count(*) AS n FROM jobs GROUP BY state").fetchall()
    return {r["state"]: r["n"] for r in rows}
