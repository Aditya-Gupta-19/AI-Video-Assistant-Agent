"""Bounded SSE with fresh authentication on reconnect."""

import time
from collections.abc import AsyncIterator
from threading import BoundedSemaphore
from typing import Annotated
from uuid import UUID

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query
from starlette.concurrency import run_in_threadpool
from starlette.responses import StreamingResponse

from app.api.auth import Session, verified_session
from app.db import conversation_events

router = APIRouter(prefix="/v1/conversations", tags=["conversation events"])
stream_slots = BoundedSemaphore(32)
STREAM_SECONDS = 20
WAIT_SECONDS = 2


async def frames(
    session: Session, conversation_id: UUID, after: int, batch: conversation_events.EventBatch,
) -> AsyncIterator[str]:
    deadline = time.monotonic() + min(STREAM_SECONDS, session.expires_at - time.time())
    heartbeat = time.monotonic()
    yield ": connected\n\n"
    while time.monotonic() < deadline:
        if batch.needs_snapshot(after):
            yield "event: reset\ndata: {}\n\n"
            return
        for sequence in batch.sequences:
            if time.monotonic() >= deadline:
                return
            yield f"id: {sequence}\nevent: changed\ndata: {{}}\n\n"
            after = sequence
        if after >= batch.latest:
            if time.monotonic() - heartbeat >= 8:
                yield ": heartbeat\n\n"
                heartbeat = time.monotonic()
            await anyio.sleep(min(WAIT_SECONDS, max(0, deadline - time.monotonic())))
        if time.monotonic() >= deadline:
            return
        updated = await run_in_threadpool(conversation_events.replay, session.subject, conversation_id, after)
        if updated is None:
            yield "event: unavailable\ndata: {}\n\n"
            return
        batch = updated


@router.get("/{conversation_id}/events")
async def subscribe(
    conversation_id: UUID,
    session: Annotated[Session, Depends(verified_session)],
    after: Annotated[int, Query(ge=0, le=9_007_199_254_740_991)] = 0,
):
    batch = await run_in_threadpool(conversation_events.replay, session.subject, conversation_id, after)
    if batch is None:
        raise HTTPException(404, "Conversation not found.")

    async def bounded_frames():
        # Acquire inside the generator so cancelled connection setup cannot leak a slot.
        if not stream_slots.acquire(blocking=False):
            yield "event: busy\ndata: {}\n\n"
            return
        try:
            async for frame in frames(session, conversation_id, after, batch):
                yield frame
        finally:
            stream_slots.release()

    return StreamingResponse(
        bounded_frames(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-store", "X-Accel-Buffering": "no"},
    )
