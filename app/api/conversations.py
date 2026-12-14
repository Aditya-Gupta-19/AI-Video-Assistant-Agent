"""Authenticated conversation history isolated from the legacy public job API."""

import hashlib
from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, StringConstraints
from starlette.concurrency import run_in_threadpool

from app.api.auth import owner
from app.config import settings
from app.db import caption_sources, conversations, media_usage
from app.ingest import captions

router = APIRouter(prefix="/v1/conversations", tags=["conversations"])
Owner = Annotated[str, Depends(owner)]


class ConversationCreate(BaseModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class Conversation(BaseModel):
    id: UUID
    title: str
    created_at: datetime
    updated_at: datetime
    notice_at: datetime
    expires_at: datetime | None


class CaptionReportPreview(BaseModel):
    id: UUID
    name: str
    end_ms: int
    highlights: list[str]
    coverage_start_ms: int
    coverage_end_ms: int


class RetentionNotice(BaseModel):
    id: UUID
    title: str
    expires_at: datetime


class MediaUsage(BaseModel):
    month_start: date
    used_seconds: int
    limit_seconds: int | None


@router.get("/media-usage", response_model=MediaUsage)
def usage(account: Owner, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return media_usage.current(account)


@router.get("/retention-notices", response_model=list[RetentionNotice])
def notices(account: Owner, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return conversations.retention_notices(account)


@router.post("/{conversation_id}/retention-notice/acknowledge", status_code=204)
def acknowledge_notice(conversation_id: UUID, account: Owner):
    if not conversations.acknowledge_notice(account, conversation_id):
        raise HTTPException(404, "Retention notice not found.")
    return Response(status_code=204)


@router.get("", response_model=list[Conversation])
def history(
    account: Owner,
    offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
):
    return conversations.list_for_owner(account, offset, limit)


@router.post("", response_model=Conversation, status_code=201)
def create(body: ConversationCreate, account: Owner):
    return conversations.create(account, body.title)


@router.get("/{conversation_id}", response_model=Conversation)
def read(conversation_id: UUID, account: Owner):
    conversation = conversations.get(account, conversation_id)
    if conversation is None:
        raise HTTPException(404, "Conversation not found.")
    return conversation


@router.post("/{conversation_id}/keep", response_model=Conversation)
def keep(conversation_id: UUID, account: Owner):
    conversation = conversations.keep(account, conversation_id)
    if conversation is None:
        raise HTTPException(404, "Conversation not found.")
    return conversation


@router.delete("/{conversation_id}", status_code=204)
def remove(conversation_id: UUID, account: Owner):
    if not conversations.remove(account, conversation_id):
        raise HTTPException(404, "Conversation not found.")
    return Response(status_code=204)


@router.get("/{conversation_id}/caption-reports", response_model=list[CaptionReportPreview])
def caption_reports(conversation_id: UUID, account: Owner):
    reports = caption_sources.list_previews(account, conversation_id)
    if reports is None:
        raise HTTPException(404, "Conversation not found.")
    return reports


@router.post("/{conversation_id}/caption-reports", response_model=CaptionReportPreview)
async def preview_caption_report(
    conversation_id: UUID,
    account: Owner,
    request: Request,
    mode: Literal["report", "chat", "teach", "interview"],
    name: Annotated[str, Query(min_length=1, max_length=120)],
):
    name = name.strip()
    if not name:
        raise HTTPException(422, "Enter a name for this caption source.")
    if not await run_in_threadpool(conversations.get, account, conversation_id):
        raise HTTPException(404, "Conversation not found.")
    content = bytearray()
    async for part in request.stream():
        if len(content) + len(part) > captions.MAX_BYTES:
            raise HTTPException(413, "Caption files must be 2 MB or smaller.")
        content.extend(part)
    try:
        segments = captions.parse(content, settings.max_duration_minutes)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    try:
        result = await run_in_threadpool(
            caption_sources.save_source, account, conversation_id, name,
            hashlib.sha256(content).hexdigest(), segments, mode,
        )
    except ValueError as error:
        raise HTTPException(409, str(error)) from None
    if result is None:
        raise HTTPException(404, "Conversation not found.")
    return result


@router.post("/{conversation_id}/caption-reports/{source_id}/build", status_code=202)
def build_caption_report(conversation_id: UUID, source_id: UUID, account: Owner):
    try:
        result = caption_sources.build_report(account, conversation_id, source_id)
    except ValueError as error:
        raise HTTPException(409, str(error)) from None
    if result is None:
        raise HTTPException(404, "Caption source not found.")
    return {"source_id": result["id"]}
