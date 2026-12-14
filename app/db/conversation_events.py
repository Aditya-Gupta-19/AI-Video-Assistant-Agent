"""Read committed, owner-scoped conversation invalidations by cursor."""

from dataclasses import dataclass
from uuid import UUID

from app.db.pool import get_pool

HEAD = (
    "SELECT COALESCE(h.last_sequence, 0) AS last_sequence FROM conversations c "
    "LEFT JOIN conversation_event_heads h ON h.conversation_id = c.id "
    "WHERE c.id = %s AND c.owner_id = %s AND c.deleted_at IS NULL "
    "AND (c.expires_at IS NULL OR c.expires_at > now())"
)


@dataclass(frozen=True)
class EventBatch:
    latest: int
    oldest: int
    sequences: tuple[int, ...]

    def needs_snapshot(self, after: int) -> bool:
        return after > self.latest or after + 1 < self.oldest


def authorized_cursor(owner_id: str, conversation_id: UUID) -> int | None:
    with get_pool().connection() as conn:
        row = conn.execute(HEAD, (conversation_id, owner_id)).fetchone()
        return row["last_sequence"] if row else None


def replay(owner_id: str, conversation_id: UUID, after: int) -> EventBatch | None:
    with get_pool().connection() as conn:
        # One statement checks ownership and reads the head and events in the same snapshot.
        row = conn.execute(
            "WITH head AS (" + HEAD + ") SELECT head.last_sequence, "
            "COALESCE((SELECT min(sequence) FROM conversation_events WHERE conversation_id = %s), "
            "head.last_sequence + 1) AS oldest, "
            "ARRAY(SELECT sequence FROM conversation_events WHERE conversation_id = %s "
            "AND sequence > %s ORDER BY sequence LIMIT 64) AS sequences FROM head",
            (conversation_id, owner_id, conversation_id, conversation_id, after),
        ).fetchone()
        if row is None:
            return None
        return EventBatch(row["last_sequence"], row["oldest"], tuple(row["sequences"]))
