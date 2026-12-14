"""Conversation-scoped caption evidence and idempotent report previews."""

from dataclasses import asdict
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from app.db.conversations import VISIBLE
from app.db.pool import get_pool
from app.ingest.captions import Segment

PREVIEW_FIELDS = (
    "s.id, s.name, s.end_ms, COALESCE(p.highlights, '[]'::jsonb) AS highlights, "
    "COALESCE(p.coverage_start_ms, 0) AS coverage_start_ms, COALESCE(p.coverage_end_ms, 0) AS coverage_end_ms"
)


def list_previews(owner: str, conversation_id: UUID) -> list[dict] | None:
    with get_pool().connection() as conn:
        if not conn.execute(
            f"SELECT id FROM conversations WHERE id = %s AND owner_id = %s AND {VISIBLE}",
            (conversation_id, owner),
        ).fetchone():
            return None
        return conn.execute(
            f"SELECT {PREVIEW_FIELDS} FROM caption_sources s "
            "LEFT JOIN caption_report_previews p ON p.source_id = s.id "
            "JOIN conversations c ON c.id = s.conversation_id "
            f"WHERE c.id = %s AND c.owner_id = %s AND {VISIBLE} ORDER BY s.created_at, s.id",
            (conversation_id, owner),
        ).fetchall()


def save_source(
    owner: str, conversation_id: UUID, name: str, fingerprint: str, segments: list[Segment], mode: str,
) -> dict | None:
    # Use distinct caption lines inside the first available minute. Each line is verbatim evidence.
    start = segments[0].start_ms
    window = [cue for cue in segments if cue.start_ms < start + 60_000][:80]
    highlights = list(dict.fromkeys(cue.text for cue in window))[:5]
    end = max(cue.end_ms for cue in window)
    with get_pool().connection() as conn:
        if not conn.execute(
            f"SELECT id FROM conversations WHERE id = %s AND owner_id = %s AND {VISIBLE} FOR NO KEY UPDATE",
            (conversation_id, owner),
        ).fetchone():
            return None
        existing = conn.execute(
            f"SELECT {PREVIEW_FIELDS} FROM caption_sources s "
            "LEFT JOIN caption_report_previews p ON p.source_id = s.id "
            "WHERE s.conversation_id = %s AND s.content_hash = %s",
            (conversation_id, fingerprint),
        ).fetchone()
        if existing is not None and (mode != "report" or existing["highlights"]):
            return existing
        if existing is None:
            if conn.execute(
                "SELECT count(*) AS count FROM caption_sources WHERE conversation_id = %s", (conversation_id,),
            ).fetchone()["count"] >= 3:
                raise ValueError("This conversation already has three caption sources.")
            source_id = uuid4()
            duration = max(cue.end_ms for cue in segments)
            conn.execute(
                "INSERT INTO caption_sources (id, conversation_id, name, segments, end_ms, content_hash) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (source_id, conversation_id, name, Jsonb([asdict(cue) for cue in segments]), duration, fingerprint),
            )
        else:
            source_id, duration, name = existing["id"], existing["end_ms"], existing["name"]
        if mode == "report":
            conn.execute(
                "INSERT INTO caption_report_previews (source_id, highlights, coverage_start_ms, coverage_end_ms) "
                "VALUES (%s, %s, %s, %s)", (source_id, Jsonb(highlights), start, end),
            )
        else:
            conn.execute("SELECT append_conversation_event(%s)", (conversation_id,))
            highlights, start, end = [], 0, 0
        conn.execute("UPDATE conversations SET updated_at = now() WHERE id = %s", (conversation_id,))
        return {
            "id": source_id, "name": name, "end_ms": duration,
            "highlights": highlights, "coverage_start_ms": start, "coverage_end_ms": end,
        }


def timed_segments(source_id: UUID) -> list[dict]:
    with get_pool().connection() as conn:
        row = conn.execute("SELECT segments FROM caption_sources WHERE id = %s", (source_id,)).fetchone()
    if row is None:
        return []
    return [
        {"start": cue["start_ms"] / 1000, "end": cue["end_ms"] / 1000, "text": cue["text"]}
        for cue in row["segments"]
    ]


def build_report(owner: str, conversation_id: UUID, source_id: UUID):
    from app.db import recording_sources

    with recording_sources.owned_write(owner, conversation_id) as conn:
        if conn is None:
            return None
        caption = conn.execute(
            "SELECT name, content_hash FROM caption_sources WHERE id = %s AND conversation_id = %s",
            (source_id, conversation_id),
        ).fetchone()
        if caption is None:
            return None
        result, _ = recording_sources.admit(
            conn, owner, conversation_id, caption["name"], "caption:" + caption["content_hash"],
            {"caption_id": str(source_id)}, "report", source_id=source_id,
        )
        return result
