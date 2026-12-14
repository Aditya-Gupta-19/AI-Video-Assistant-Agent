"""Authenticate media through a conversation while reusing the local job queue."""

from contextlib import contextmanager
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from app.config import settings
from app.db.conversations import VISIBLE
from app.db.pool import get_pool

FIELDS = (
    "s.id, s.name, s.job_id, j.state, j.stage, j.error_message, "
    "j.params->>'workspace_mode' AS mode, preview.payload AS preview, verified.payload AS verified, brief.payload AS brief, "
    "CASE WHEN merged.payload ? 'segments' THEN 'available' WHEN preview.payload ? 'segments' THEN 'opening' "
    "ELSE 'pending' END AS evidence_state, "
    "topics.payload AS topics"
)
FROM = (
    "FROM recording_sources s JOIN jobs j ON j.id = s.job_id "
    "LEFT JOIN stage_results preview ON preview.job_id = j.id AND preview.stage = 'workspace_preview' AND preview.key = '' "
    "LEFT JOIN stage_results merged ON merged.job_id = j.id AND merged.stage = 'merge' AND merged.key = '' "
    "LEFT JOIN stage_results brief ON brief.job_id = j.id AND brief.stage = 'reduce' AND brief.key = '' "
    "LEFT JOIN stage_results verified ON verified.job_id = j.id AND verified.stage = 'verify' AND verified.key = '' "
    "LEFT JOIN stage_results topics ON topics.job_id = j.id AND topics.stage = 'workspace_topics' AND topics.key = '' "
)


def list_reports(owner: str, conversation_id: UUID) -> list[dict] | None:
    with get_pool().connection() as conn:
        if not conn.execute(
            f"SELECT id FROM conversations WHERE id = %s AND owner_id = %s AND {VISIBLE}",
            (conversation_id, owner),
        ).fetchone():
            return None
        return conn.execute(
            f"SELECT {FIELDS} {FROM} JOIN conversations c ON c.id = s.conversation_id "
            "WHERE c.id = %s AND c.owner_id = %s AND c.deleted_at IS NULL "
            "AND (c.expires_at IS NULL OR c.expires_at > now()) ORDER BY s.created_at, s.id",
            (conversation_id, owner),
        ).fetchall()


def get_report(owner: str, conversation_id: UUID, source_id: UUID) -> dict | None:
    with get_pool().connection() as conn:
        return conn.execute(
            f"SELECT {FIELDS} {FROM} JOIN conversations c ON c.id = s.conversation_id "
            "WHERE s.id = %s AND c.id = %s AND c.owner_id = %s AND c.deleted_at IS NULL "
            "AND (c.expires_at IS NULL OR c.expires_at > now())",
            (source_id, conversation_id, owner),
        ).fetchone()


def enqueue_report(
    owner: str, conversation_id: UUID, name: str, fingerprint: str, upload_id: str, mode: str = "report",
) -> tuple[dict | None, bool]:
    with owned_write(owner, conversation_id) as conn:
        if conn is None:
            return None, False
        return admit(conn, owner, conversation_id, name, fingerprint, {"upload_id": upload_id}, mode)


@contextmanager
def owned_write(owner: str, conversation_id: UUID):
    with get_pool().connection() as conn:
        # Synchronize account-level queue admission across simultaneous browser requests.
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 25))", (owner,))
        visible = conn.execute(
            f"SELECT id FROM conversations WHERE id = %s AND owner_id = %s AND {VISIBLE} FOR NO KEY UPDATE",
            (conversation_id, owner),
        ).fetchone()
        yield conn if visible else None


def admit(
    conn, owner: str, conversation_id: UUID, name: str, fingerprint: str, source: dict, mode: str,
    source_id: UUID | None = None,
):
    if mode == "report":
        existing_filter = "AND j.params->>'workspace_mode' = 'report'"
    else:
        existing_filter = ""
    existing = conn.execute(
            f"SELECT {FIELDS} {FROM} WHERE s.conversation_id = %s AND s.content_hash = %s "
            f"AND j.state != 'failed' {existing_filter}",
            (conversation_id, fingerprint),
    ).fetchone()
    if existing is not None:
        return existing, False
    active = conn.execute(
        "SELECT count(*) AS count FROM recording_sources s JOIN conversations c ON c.id = s.conversation_id "
        "JOIN jobs j ON j.id = s.job_id WHERE c.owner_id = %s AND j.state IN ('queued', 'running')",
        (owner,),
    ).fetchone()["count"]
    if active >= settings.max_active_per_client:
        raise ValueError("Wait for an active recording to finish before adding another.")
    if conn.execute(
        "SELECT 1 FROM recording_sources WHERE conversation_id = %s AND content_hash = %s "
        "AND job_id IN (SELECT id FROM jobs WHERE state <> 'failed')",
        (conversation_id, fingerprint),
    ).fetchone():
        raise ValueError("This recording is already attached for a different mode.")
    conn.execute(
            "DELETE FROM jobs WHERE state = 'failed' AND id IN "
            "(SELECT job_id FROM recording_sources WHERE conversation_id = %s AND content_hash = %s)",
            (conversation_id, fingerprint),
    )
    if conn.execute(
        "SELECT count(*) AS count FROM recording_sources WHERE conversation_id = %s", (conversation_id,),
    ).fetchone()["count"] >= 3:
        raise ValueError("This conversation already has three recording sources.")
    conn.execute("SELECT pg_advisory_xact_lock(727002)")
    pending = conn.execute(
        "SELECT count(*) AS count FROM recording_sources s JOIN jobs j ON j.id=s.job_id "
        "WHERE j.state IN ('queued','running')",
    ).fetchone()["count"]
    if pending >= settings.max_queue:
        raise ValueError("Recording processing is busy. Try again shortly.")
    source_id = source_id or uuid4()
    job_id = uuid4().hex
    params = Jsonb({**source, "private": True, "workspace_mode": mode})
    conn.execute("INSERT INTO jobs (id, params) VALUES (%s, %s)", (job_id, params))
    conn.execute(
        "INSERT INTO recording_sources (id, conversation_id, name, job_id, content_hash) "
        "VALUES (%s, %s, %s, %s, %s)",
        (source_id, conversation_id, name, job_id, fingerprint),
    )
    conn.execute("UPDATE conversations SET updated_at = now() WHERE id = %s", (conversation_id,))
    return {"id": source_id, "name": name, "state": "queued", "mode": mode}, True
