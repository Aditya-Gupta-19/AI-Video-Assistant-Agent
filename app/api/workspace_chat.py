"""Authenticated, explicitly source-scoped workspace Chat."""

from threading import BoundedSemaphore
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field, StringConstraints

from app.api.conversations import Owner
from app.db import chat_turns
from app.qa import workspace

router = APIRouter(prefix="/v1/conversations", tags=["workspace chat"])
slots = BoundedSemaphore(4)


class Ask(BaseModel):
    client_id: UUID
    source_ids: list[UUID] = Field(min_length=1, max_length=6)
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=500)]


def _previous(row: dict, question: str, source_ids: list[UUID]):
    if row["question"] != question or row["source_ids"] != source_ids:
        raise HTTPException(409, "This request ID was already used. Send a new question.")
    return row


@router.get("/{conversation_id}/chat")
def history(conversation_id: UUID, account: Owner, response: Response):
    rows = chat_turns.history(account, conversation_id)
    if rows is None:
        raise HTTPException(404, "Conversation not found.")
    response.headers["Cache-Control"] = "no-store"
    return rows


@router.post("/{conversation_id}/chat")
def ask(conversation_id: UUID, account: Owner, body: Ask, response: Response):
    source_ids = sorted(set(body.source_ids))
    response.headers["Cache-Control"] = "no-store"
    previous = chat_turns.existing(account, conversation_id, body.client_id)
    if previous is not None:
        return _previous(previous, body.question, source_ids)
    sources = chat_turns.evidence(account, conversation_id, source_ids)
    if len(sources) != len(source_ids):
        raise HTTPException(404, "One or more selected sources are unavailable.")
    if any(source["segments"] is None for source in sources):
        raise HTTPException(409, "Wait for timed evidence to finish, or select a ready source.")
    prior = chat_turns.history(account, conversation_id)
    if prior is None:
        raise HTTPException(404, "Conversation not found.")
    context = [turn for turn in prior if turn["source_ids"] == source_ids][-3:]
    if not slots.acquire(blocking=False):
        raise HTTPException(429, "Chat is busy. Try again shortly.")
    try:
        text, citations = workspace.answer(body.question, context, sources)
        saved = chat_turns.save(
            account, conversation_id, body.client_id, source_ids, body.question, text, citations,
            chat_turns.coverage(sources),
        )
    finally:
        slots.release()
    if saved is None:
        raise HTTPException(404, "Conversation not found.")
    return _previous(saved, body.question, source_ids)
