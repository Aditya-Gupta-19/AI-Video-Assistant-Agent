"""Owner-scoped conversation records. Clerk subjects do not attach to legacy jobs."""

from uuid import UUID, uuid4

from app.db.pool import get_pool

FIELDS = "id, title, created_at, updated_at, notice_at, expires_at"
VISIBLE = "deleted_at IS NULL AND (expires_at IS NULL OR expires_at > now())"


def list_for_owner(owner_id: str, offset: int, limit: int) -> list[dict]:
    with get_pool().connection() as conn:
        return conn.execute(
            f"SELECT {FIELDS} FROM conversations WHERE owner_id = %s AND {VISIBLE} "
            "ORDER BY updated_at DESC, id DESC LIMIT %s OFFSET %s",
            (owner_id, limit, offset),
        ).fetchall()


def create(owner_id: str, title: str) -> dict:
    with get_pool().connection() as conn:
        return conn.execute(
            "INSERT INTO conversations (id, owner_id, title) VALUES (%s, %s, %s) "
            f"RETURNING {FIELDS}",
            (uuid4(), owner_id, title),
        ).fetchone()


def get(owner_id: str, conversation_id: UUID) -> dict | None:
    with get_pool().connection() as conn:
        return conn.execute(
            f"SELECT {FIELDS} FROM conversations WHERE id = %s AND owner_id = %s AND {VISIBLE}",
            (conversation_id, owner_id),
        ).fetchone()


def retention_notices(owner_id: str) -> list[dict]:
    with get_pool().connection() as conn:
        return conn.execute(
            "SELECT id, title, expires_at FROM conversations WHERE owner_id=%s "
            "AND deleted_at IS NULL AND expires_at > now() AND notice_at <= now() "
            "AND notice_acknowledged_at IS NULL ORDER BY notice_at, id LIMIT 25",
            (owner_id,),
        ).fetchall()


def acknowledge_notice(owner_id: str, conversation_id: UUID) -> bool:
    with get_pool().connection() as conn:
        return conn.execute(
            "UPDATE conversations SET notice_acknowledged_at = COALESCE(notice_acknowledged_at, now()) "
            "WHERE id=%s AND owner_id=%s AND deleted_at IS NULL "
            "AND expires_at > now() AND notice_at <= now() RETURNING id",
            (conversation_id, owner_id),
        ).fetchone() is not None


def keep(owner_id: str, conversation_id: UUID) -> dict | None:
    with get_pool().connection() as conn:
        return conn.execute(
            "UPDATE conversations SET expires_at = NULL "
            f"WHERE id = %s AND owner_id = %s AND {VISIBLE} RETURNING {FIELDS}",
            (conversation_id, owner_id),
        ).fetchone()


def remove(owner_id: str, conversation_id: UUID) -> bool:
    with get_pool().connection() as conn:
        deleted = conn.execute(
            "UPDATE conversations SET deleted_at = now() "
            f"WHERE id = %s AND owner_id = %s AND {VISIBLE} RETURNING id",
            (conversation_id, owner_id),
        ).fetchone() is not None
        if deleted:
            _purge_sources(conn, [conversation_id])
        return deleted


def purge_expired(limit: int = 100) -> int:
    """Treat expiry as deletion and bound the work of each janitor pass."""
    with get_pool().connection() as conn:
        rows = conn.execute(
            "UPDATE conversations SET deleted_at = now() WHERE id IN ("
            "SELECT id FROM conversations WHERE deleted_at IS NULL AND expires_at <= now() "
            "ORDER BY expires_at FOR UPDATE SKIP LOCKED LIMIT %s) RETURNING id",
            (limit,),
        ).fetchall()
        ids = [row["id"] for row in rows]
        if ids:
            _purge_sources(conn, ids)
        return len(ids)


def _purge_sources(conn, ids: list[UUID]) -> None:
    conn.execute("DELETE FROM learning_sessions WHERE conversation_id = ANY(%s)", (ids,))
    conn.execute("DELETE FROM chat_turns WHERE conversation_id = ANY(%s)", (ids,))
    conn.execute("DELETE FROM link_import_authorizations WHERE conversation_id = ANY(%s)", (ids,))
    conn.execute("DELETE FROM caption_sources WHERE conversation_id = ANY(%s)", (ids,))
    conn.execute(
        "UPDATE jobs SET state = 'failed', error_code = 'cancelled', "
        "locked_until = NULL, expires_at = now() "
        "WHERE id IN (SELECT job_id FROM recording_sources WHERE conversation_id = ANY(%s))",
        (ids,),
    )
    conn.execute(
        "INSERT INTO conversation_event_heads (conversation_id, last_sequence, closed) "
        "SELECT unnest(%s::uuid[]), 1, true "
        "ON CONFLICT (conversation_id) DO UPDATE SET closed = true",
        (ids,),
    )
    conn.execute("DELETE FROM conversation_events WHERE conversation_id = ANY(%s)", (ids,))
