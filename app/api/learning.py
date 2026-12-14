"""Teach and timed Interview over explicitly selected recording evidence."""

from threading import BoundedSemaphore
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Path, Response
from pydantic import BaseModel, Field, StringConstraints

from app.api.conversations import Owner
from app.config import settings
from app.db import chat_turns, learning_sessions
from app.qa import learning

router = APIRouter(prefix="/v1/conversations", tags=["learning"])
Mode = Literal["teach", "interview"]
Answer = Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000)]
Position = Annotated[int, Path(ge=0, le=59)]
review_pool = BoundedSemaphore(1)


class Start(BaseModel):
    session_id: UUID
    replace_id: UUID | None = None
    source_ids: list[UUID] = Field(min_length=1, max_length=6)
    goal: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] = ""
    count: int = Field(default=10, ge=1, le=30)


class Submit(BaseModel):
    position: int = Field(ge=0, le=59)
    answer: Answer


class Practice(BaseModel):
    answer: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]


def _reply(result, response: Response):
    status, view = result
    if status == "missing":
        raise HTTPException(404, "Conversation not found.")
    if status == "stale":
        raise HTTPException(409, "This session changed. Reload it and try again.")
    response.headers["Cache-Control"] = "no-store"
    if view is not None:
        view["semantic_reviews"] = settings.workspace_learning_model
    return view


@router.get("/{conversation_id}/learning/{mode}")
def read(conversation_id: UUID, mode: Mode, account: Owner, response: Response):
    return _reply(learning_sessions.read(account, conversation_id, mode), response)


@router.post("/{conversation_id}/learning/{mode}")
def start(conversation_id: UUID, mode: Mode, body: Start, account: Owner, response: Response):
    source_ids = sorted(set(body.source_ids))
    count = body.count if mode == "interview" else 60
    goal = body.goal if mode == "teach" else ""
    status, previous = learning_sessions.read(account, conversation_id, mode)
    if status == "missing":
        raise HTTPException(404, "Conversation not found.")
    if previous and body.session_id == previous["id"]:
        if (source_ids, count, goal) != (previous["source_ids"], previous["request_count"], previous["goal"]):
            raise HTTPException(409, "This request ID was already used.")
        return _reply(("ok", previous), response)
    sources = chat_turns.evidence(account, conversation_id, source_ids)
    if len(sources) != len(source_ids):
        raise HTTPException(404, "One or more selected sources are unavailable.")
    if any(source["segments"] is None for source in sources):
        raise HTTPException(409, "Wait for timed evidence, or select a ready source.")
    items = learning.build(sources, mode, count, goal)
    if not items:
        raise HTTPException(422, "There is too little clear speech to build a session. Try another source.")
    return _reply(learning_sessions.start(
        account, conversation_id, mode, body.session_id, body.replace_id,
        source_ids, goal, count, items, chat_turns.coverage(sources),
    ), response)


@router.post("/{conversation_id}/learning/{mode}/{session_id}/answer")
def submit(conversation_id: UUID, mode: Mode, session_id: UUID, body: Submit, account: Owner, response: Response):
    return _reply(learning_sessions.submit(
        account, conversation_id, mode, session_id, body.position, body.answer,
    ), response)


@router.post("/{conversation_id}/learning/teach/{session_id}/practice/{position}")
def practice(conversation_id: UUID, session_id: UUID, position: Position, body: Practice,
             account: Owner, response: Response):
    return _reply(learning_sessions.practice(account, conversation_id, session_id, position, body.answer), response)


@router.post("/{conversation_id}/learning/{mode}/{session_id}/review/{position}")
def review(conversation_id: UUID, mode: Mode, session_id: UUID, position: Position, account: Owner, response: Response):
    if not settings.workspace_learning_model:
        raise HTTPException(404, "Local semantic review is disabled.")
    status, view = learning_sessions.read(account, conversation_id, mode)
    if status == "missing":
        raise HTTPException(404, "Conversation not found.")
    if view is None or view["id"] != session_id or position >= len(view["responses"]):
        raise HTTPException(409, "This answer is no longer available.")
    if mode == "interview" and not view["complete"]:
        raise HTTPException(409, "Finish the interview before reviewing answers with the local model.")
    item = view["responses"][position]
    if "semantic_review" in item:
        return _reply(("ok", view), response)
    answer = item.get("practice", item["answer"])
    if not answer:
        raise HTTPException(422, "Write an answer before requesting a review.")
    if not review_pool.acquire(blocking=False):
        raise HTTPException(429, "Local review is busy. Try again shortly.")
    try:
        result = learning.review_answer(item["prompt"], answer, item["evidence"]["text"])
        if result is None:
            raise HTTPException(503, "Local review is unavailable. Your answer is still saved.")
        return _reply(learning_sessions.save_review(
            account, conversation_id, mode, session_id, position, answer, result,
        ), response)
    finally:
        review_pool.release()
