"""Local audio/video intake for the authenticated Report workflow."""

import hashlib
import logging
from pathlib import Path
from threading import BoundedSemaphore
from typing import Annotated, Literal
from uuid import UUID, uuid4

import anyio
from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from app.api.conversations import CaptionReportPreview, Owner
from app.config import settings
from app.db import caption_sources, conversation_events, conversations, recording_sources
from app.qa.stages import checked_brief
from app.report import workspace_documents

router = APIRouter(prefix="/v1/conversations", tags=["recordings"])
MEDIA_SUFFIXES = {".mp4", ".mov", ".webm", ".mkv", ".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus"}
export_slots = BoundedSemaphore(2)
log = logging.getLogger(__name__)


class Preview(BaseModel):
    coverage_start_ms: int
    coverage_end_ms: int
    highlights: list[str]


class Topic(BaseModel):
    name: str
    definition: str


class TopicBranch(Topic):
    subtopics: list[Topic]


class Report(BaseModel):
    title: str
    summary: str
    key_points: list[str]
    decisions: list[str]
    flow: list[str]
    topics: list[TopicBranch]
    basic_mode: bool = False


class Recording(BaseModel):
    id: UUID
    name: str
    state: str
    mode: Literal["report", "chat", "teach", "interview"] = "report"
    stage: str | None = None
    error_message: str | None = None
    evidence_state: Literal["pending", "opening", "available"] = "pending"
    preview: Preview | None = None
    report: Report | None = None


class RecordingList(BaseModel):
    local_uploads: bool
    object_uploads: bool
    sources: list[Recording]
    caption_reports: list[CaptionReportPreview]
    event_cursor: int


def _public(row: dict) -> dict:
    row["preview"] = row.get("preview") or None
    brief = row.get("brief")
    verified = row.get("verified")
    if brief and verified is not None:
        brief = checked_brief(brief, verified)
        row["report"] = {
            "title": brief["title"],
            "summary": brief["summary"],
            "key_points": brief["key_points"],
            "decisions": [item["text"] for item in brief["decisions"] if item.get("quote")],
            "flow": brief.get("flow", []),
            "topics": (row.get("topics") or {}).get("topics", []),
            "basic_mode": brief.get("basic_mode", False),
        }
    return row


@router.get("/{conversation_id}/recordings", response_model=RecordingList)
def list_recordings(conversation_id: UUID, account: Owner):
    # Take the cursor first. A concurrent update after it may be replayed, but cannot be missed.
    cursor = conversation_events.authorized_cursor(account, conversation_id)
    if cursor is None:
        raise HTTPException(404, "Conversation not found.")
    rows = recording_sources.list_reports(account, conversation_id)
    captions = caption_sources.list_previews(account, conversation_id)
    if rows is None or captions is None:
        raise HTTPException(404, "Conversation not found.")
    return {"local_uploads": settings.workspace_local_uploads, "object_uploads": bool(settings.workspace_s3_bucket),
            "sources": [_public(row) for row in rows],
            "caption_reports": captions, "event_cursor": cursor}


@router.get("/{conversation_id}/recordings/{source_id}/report/{kind}")
def download_recording_report(
    conversation_id: UUID, source_id: UUID, kind: Literal["pdf", "docx", "pptx"], account: Owner,
):
    row = recording_sources.get_report(account, conversation_id, source_id)
    if row is None:
        raise HTTPException(404, "Recording not found.")
    report = _public(row).get("report")
    if report is None or row["state"] not in ("done", "done_partial"):
        raise HTTPException(409, "Wait for the report before downloading.")
    if not export_slots.acquire(blocking=False):
        raise HTTPException(429, "Report export is busy. Try again shortly.")
    try:
        payload = workspace_documents.render(kind, report)
    except Exception:
        log.exception("Workspace report export failed for format %s", kind)
        raise HTTPException(503, "This report format is temporarily unavailable.") from None
    finally:
        export_slots.release()
    # An export can outlive deletion or expiration while rendering.
    if not conversations.get(account, conversation_id):
        raise HTTPException(404, "Recording not found.")
    return Response(
        payload, media_type=workspace_documents.FORMATS[kind],
        headers={"Content-Disposition": f'attachment; filename="report.{kind}"', "Cache-Control": "no-store"},
    )


@router.post("/{conversation_id}/recordings", response_model=Recording, status_code=202)
async def create_recording(
    conversation_id: UUID,
    account: Owner,
    request: Request,
    mode: Literal["report", "chat", "teach", "interview"],
    name: Annotated[str, Query(min_length=1, max_length=120)],
):
    if not settings.workspace_local_uploads:
        raise HTTPException(503, "Audio and video uploads are disabled on this server.")
    name = name.strip()
    if Path(name).suffix.lower() not in MEDIA_SUFFIXES:
        raise HTTPException(415, "Choose a supported audio or video file.")
    if not await run_in_threadpool(conversations.get, account, conversation_id):
        raise HTTPException(404, "Conversation not found.")
    limit = settings.max_upload_mb * 1024 * 1024
    content_length = request.headers.get("content-length")
    if content_length and content_length.isdecimal() and int(content_length) > limit:
        raise HTTPException(413, "This file exceeds the upload size limit.")
    await anyio.Path(settings.upload_dir).mkdir(parents=True, exist_ok=True)
    upload = anyio.Path(settings.upload_dir / ("workspace-" + uuid4().hex))
    retained = False
    digest, size = hashlib.sha256(), 0
    try:
        async with await anyio.open_file(upload, "xb") as file:
            async for part in request.stream():
                size += len(part)
                if size > limit:
                    raise HTTPException(413, "This file exceeds the upload size limit.")
                digest.update(part)
                await file.write(part)
        if not size:
            raise HTTPException(422, "The recording is empty.")
        with anyio.CancelScope(shield=True):
            try:
                result, retained = await run_in_threadpool(
                    recording_sources.enqueue_report,
                    account, conversation_id, name, digest.hexdigest(), upload.name, mode,
                )
            except ValueError as error:
                raise HTTPException(409, str(error)) from None
        if result is None:
            raise HTTPException(404, "Conversation not found.")
        return _public(result)
    finally:
        if not retained:
            with anyio.CancelScope(shield=True):
                await upload.unlink(missing_ok=True)
