"""Persist one resumable Teach plan and Interview per owned conversation."""

from uuid import UUID

from psycopg.types.json import Jsonb

from app.db import recording_sources
from app.qa.learning import assess


def _read(conn, conversation_id: UUID, mode: str):
    return conn.execute(
        "SELECT *, statement_timestamp() AS server_time FROM learning_sessions "
        "WHERE conversation_id=%s AND mode=%s",
        (conversation_id, mode),
    ).fetchone()


def _public(row: dict) -> dict:
    items = row["items"]
    position = row["position"]
    expired = row["deadline_at"] is not None and row["server_time"] >= row["deadline_at"]
    complete = expired or position >= len(items)
    current = None
    if not complete:
        item = items[position]
        current = {"prompt": item["prompt"]}
        if item.get("kind") == "explain":
            current["kind"] = item["kind"]
        if row["mode"] == "teach":
            current["topic"] = item["topic"]
    responses = row["responses"]
    visible_responses = []
    for response in responses:
        item = items[response["position"]]
        visible_responses.append({
            **response, "evidence": item["evidence"], "expected_term": item["topic"],
            "prompt": item["prompt"],
        })
    return {
        "id": row["id"], "mode": row["mode"], "goal": row["goal"], "source_ids": row["source_ids"],
        "coverage": row["coverage"], "position": position, "total": len(items),
        "request_count": row["request_count"], "current": current, "responses": visible_responses,
        "topics": [item["topic"] for item in items] if row["mode"] == "teach" else [],
        "complete": complete, "expired": expired, "opened_at": row["opened_at"],
        "deadline_at": row["deadline_at"], "server_time": row["server_time"],
    }


def read(owner: str, conversation_id: UUID, mode: str) -> tuple[str, dict | None]:
    with recording_sources.owned_write(owner, conversation_id) as conn:
        if conn is None:
            return "missing", None
        row = _read(conn, conversation_id, mode)
        return "ok", _public(row) if row else None


def start(
    owner: str, conversation_id: UUID, mode: str, session_id: UUID, replace_id: UUID | None,
    source_ids: list[UUID], goal: str, count: int, items: list[dict], coverage: list[dict],
) -> tuple[str, dict | None]:
    with recording_sources.owned_write(owner, conversation_id) as conn:
        if conn is None:
            return "missing", None
        row = _read(conn, conversation_id, mode)
        if row and row["id"] == session_id:
            if (row["source_ids"], row["goal"], row["request_count"]) != (source_ids, goal, count):
                return "stale", None
            return "ok", _public(row)
        if replace_id != (row["id"] if row else None):
            return "stale", None
        if row:
            conn.execute(
                "DELETE FROM learning_sessions WHERE conversation_id=%s AND mode=%s", (conversation_id, mode),
            )
        conn.execute(
            "INSERT INTO learning_sessions "
            "(conversation_id, mode, id, source_ids, goal, request_count, items, coverage, deadline_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,CASE WHEN %s='interview' "
            "THEN statement_timestamp() + interval '30 minutes' END)",
            (conversation_id, mode, session_id, source_ids, goal, count, Jsonb(items), Jsonb(coverage), mode),
        )
        return "ok", _public(_read(conn, conversation_id, mode))


def submit(
    owner: str, conversation_id: UUID, mode: str, session_id: UUID,
    position: int, answer: str,
) -> tuple[str, dict | None]:
    with recording_sources.owned_write(owner, conversation_id) as conn:
        if conn is None:
            return "missing", None
        row = _read(conn, conversation_id, mode)
        if row is None or row["id"] != session_id:
            return "stale", None
        public = _public(row)
        if position < row["position"]:
            return ("ok", public) if row["responses"][position]["answer"] == answer else ("stale", None)
        if position != row["position"]:
            return "stale", None
        if public["complete"]:
            return "ok", public
        result = {
            "position": position, "answer": answer,
            "result": assess(row["items"][position], answer) if mode == "interview" else "reflected",
        }
        conn.execute(
            "UPDATE learning_sessions SET position=position+1, responses=responses || %s, "
            "opened_at=statement_timestamp() WHERE conversation_id=%s AND mode=%s "
            "AND (deadline_at IS NULL OR deadline_at > statement_timestamp())",
            (Jsonb([result]), conversation_id, mode),
        )
        return "ok", _public(_read(conn, conversation_id, mode))


def _target(conn, conversation_id: UUID, mode: str, session_id: UUID, position: int):
    row = _read(conn, conversation_id, mode)
    if row is None or row["id"] != session_id or position >= len(row["responses"]):
        return None
    return row


def practice(owner: str, conversation_id: UUID, session_id: UUID, position: int, answer: str):
    with recording_sources.owned_write(owner, conversation_id) as conn:
        if conn is None:
            return "missing", None
        row = _target(conn, conversation_id, "teach", session_id, position)
        if row is None:
            return "stale", None
        responses = row["responses"]
        response = responses[position]
        if response.get("practice") == answer:
            return "ok", _public(row)
        response["practice"] = answer
        response.pop("semantic_review", None)
        conn.execute(
            "UPDATE learning_sessions SET responses=%s WHERE conversation_id=%s AND mode='teach'",
            (Jsonb(responses), conversation_id),
        )
        return "ok", _public(row)


def save_review(
    owner: str, conversation_id: UUID, mode: str, session_id: UUID,
    position: int, reviewed_answer: str, verdict: dict,
):
    with recording_sources.owned_write(owner, conversation_id) as conn:
        if conn is None:
            return "missing", None
        row = _target(conn, conversation_id, mode, session_id, position)
        if row is None:
            return "stale", None
        responses = row["responses"]
        response = responses[position]
        if response.get("practice", response["answer"]) != reviewed_answer:
            return "stale", None
        if "semantic_review" not in response:
            response["semantic_review"] = verdict
            conn.execute(
                "UPDATE learning_sessions SET responses=%s WHERE conversation_id=%s AND mode=%s",
                (Jsonb(responses), conversation_id, mode),
            )
        return "ok", _public(row)
