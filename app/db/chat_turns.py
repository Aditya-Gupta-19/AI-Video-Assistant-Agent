"""Read and persist Chat turns against an owned conversation and selected sources."""

from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from app.db import recording_sources
from app.db.conversations import VISIBLE
from app.db.pool import get_pool

FIELDS = "id, question, answer, citations, coverage, source_ids, created_at"


def history(owner: str, conversation_id: UUID):
    with get_pool().connection() as conn:
        if not conn.execute(
            f"SELECT id FROM conversations WHERE id = %s AND owner_id = %s AND {VISIBLE}",
            (conversation_id, owner),
        ).fetchone():
            return None
        rows = conn.execute(
            f"SELECT t.{FIELDS.replace(', ', ', t.')} FROM chat_turns t JOIN conversations c ON c.id=t.conversation_id "
            f"WHERE c.id=%s AND c.owner_id=%s AND {VISIBLE} ORDER BY t.created_at DESC, t.id DESC LIMIT 50",
            (conversation_id, owner),
        ).fetchall()
        return list(reversed(rows))


def existing(owner: str, conversation_id: UUID, client_id: UUID):
    with get_pool().connection() as conn:
        return conn.execute(
            f"SELECT t.{FIELDS.replace(', ', ', t.')} FROM chat_turns t JOIN conversations c ON c.id=t.conversation_id "
            f"WHERE c.id=%s AND c.owner_id=%s AND t.client_id=%s AND {VISIBLE}",
            (conversation_id, owner, client_id),
        ).fetchone()


def evidence(owner: str, conversation_id: UUID, source_ids: list[UUID]) -> list[dict]:
    with get_pool().connection() as conn:
        rows = conn.execute(
            "SELECT s.id, s.name, s.segments FROM caption_sources s JOIN conversations c ON c.id=s.conversation_id "
            f"WHERE c.id=%s AND c.owner_id=%s AND s.id=ANY(%s) AND {VISIBLE}",
            (conversation_id, owner, source_ids),
        ).fetchall()
        known = {row["id"]: row for row in rows}
        pending_ids = [i for i in source_ids if i not in known]
        if pending_ids:
            recordings = conn.execute(
                "SELECT s.id, s.name, COALESCE(r.payload->'segments', p.payload->'segments') AS segments, "
                "r.payload IS NULL AS preview_only FROM recording_sources s "
                "JOIN conversations c ON c.id=s.conversation_id "
                "JOIN jobs j ON j.id=s.job_id "
                "LEFT JOIN stage_results r ON r.job_id=s.job_id AND r.stage='merge' AND r.key='' "
                "LEFT JOIN stage_results p ON p.job_id=s.job_id AND p.stage='workspace_preview' AND p.key='' "
                "WHERE c.id=%s AND c.owner_id=%s AND s.id=ANY(%s) "
                "AND c.deleted_at IS NULL AND (c.expires_at IS NULL OR c.expires_at > now())",
                (conversation_id, owner, pending_ids),
            ).fetchall()
            for row in recordings:
                if row["segments"] is not None:
                    row["segments"] = [
                        {"start_ms": round(cue["start"] * 1000), "end_ms": round(cue["end"] * 1000),
                         "text": cue["text"]} for cue in row["segments"]
                    ]
                known[row["id"]] = row
        return [known[i] for i in source_ids if i in known]


def coverage(sources: list[dict]) -> list[dict]:
    return [
        {
            "id": str(source["id"]), "name": source["name"],
            "start_ms": min(cue["start_ms"] for cue in source["segments"]),
            "end_ms": max(cue["end_ms"] for cue in source["segments"]),
            "preview_only": source.get("preview_only", False),
        }
        for source in sources if source["segments"]
    ]


def save(
    owner: str, conversation_id: UUID, client_id: UUID, source_ids: list[UUID],
    question: str, answer: str, citations: list[dict], evidence_coverage: list[dict],
):
    with recording_sources.owned_write(owner, conversation_id) as conn:
        if conn is None:
            return None
        row = conn.execute(
            "INSERT INTO chat_turns (id, conversation_id, client_id, question, answer, citations, source_ids, coverage) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (conversation_id, client_id) DO NOTHING "
            f"RETURNING {FIELDS}",
            (uuid4(), conversation_id, client_id, question, answer, Jsonb(citations), source_ids, Jsonb(evidence_coverage)),
        ).fetchone()
        if row is None:
            row = conn.execute(
                f"SELECT {FIELDS} FROM chat_turns WHERE conversation_id=%s AND client_id=%s",
                (conversation_id, client_id),
            ).fetchone()
        return row
