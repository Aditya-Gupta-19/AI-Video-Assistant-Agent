"""Owner-scoped S3 multipart sessions and durable recording admission."""

import base64
import binascii
import hashlib
import math
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Path
from pydantic import BaseModel, Field

from app.api.conversations import Owner
from app.api.recordings import MEDIA_SUFFIXES
from app.config import settings
from app.db import recording_sources
from app.ingest import object_store

router = APIRouter(prefix="/v1/conversations", tags=["recording uploads"])


class BeginUpload(BaseModel):
    client_id: UUID
    name: str = Field(min_length=1, max_length=120)
    size: int = Field(gt=0)
    mode: Literal["report", "chat", "teach", "interview"]


class SignPart(BaseModel):
    checksum: str = Field(min_length=44, max_length=44)


def _storage():
    try:
        return object_store.store()
    except object_store.StoreError as error:
        raise HTTPException(503, str(error)) from None


def _manifest(conn, conversation: UUID, upload: UUID) -> dict:
    if conn is None:
        raise HTTPException(404, "Upload not found.")
    row = conn.execute(
        "SELECT *, expires_at > now() AS active FROM recording_uploads WHERE id = %s AND conversation_id = %s FOR UPDATE",
        (upload, conversation),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "Upload not found.")
    if not row["active"] and not row["completed_at"]:
        raise HTTPException(410, "Upload expired. Select the file again to start a new upload.")
    return row


def _part_size(total: int, number: int) -> int:
    return max(0, min(object_store.PART_BYTES, total - (number - 1) * object_store.PART_BYTES))


def _state(storage, row: dict) -> dict:
    parts = [] if row["completed_at"] else storage.parts(row["object_key"], row["multipart_id"])
    ready = bool(row["completed_at"]) or (
        not parts and storage.head_size(row["object_key"]) == row["size_bytes"]
    )
    return {"id": row["id"], "part_bytes": object_store.PART_BYTES, "source_id": row["source_id"],
            "completed": row["completed_at"] is not None, "ready_to_complete": ready,
            "parts": {p["PartNumber"]: p["ChecksumSHA256"] for p in parts if p.get("ChecksumSHA256")}}


@router.post("/{conversation_id}/uploads")
def begin(conversation_id: UUID, body: BeginUpload, account: Owner):
    storage = _storage()
    name = body.name.strip()
    if "." + name.rsplit(".", 1)[-1].lower() not in MEDIA_SUFFIXES:
        raise HTTPException(415, "Choose a supported audio or video file.")
    if body.size > min(settings.max_upload_mb * 1024**2, object_store.PART_BYTES * 10_000):
        raise HTTPException(413, "This file exceeds the upload size limit.")
    pending = None
    try:
        with recording_sources.owned_write(account, conversation_id) as conn:
            if conn is None:
                raise HTTPException(404, "Conversation not found.")
            row = conn.execute(
                "SELECT *, expires_at > now() AS active FROM recording_uploads "
                "WHERE conversation_id = %s AND client_id = %s FOR UPDATE",
                (conversation_id, body.client_id),
            ).fetchone()
            if row is not None:
                if (row["name"], row["size_bytes"], row["mode"]) != (name, body.size, body.mode):
                    raise HTTPException(409, "Upload metadata changed. Select the file again.")
                if not row["active"] and row["completed_at"] is None:
                    raise HTTPException(410, "Upload expired. Select the file again.")
                return _state(storage, row)
            count = conn.execute(
                "SELECT count(*) AS count FROM recording_uploads u JOIN conversations c ON c.id = u.conversation_id "
                "WHERE c.owner_id = %s AND u.completed_at IS NULL AND u.expires_at > now()",
                (account,),
            ).fetchone()["count"]
            if count >= 3:
                raise HTTPException(429, "Finish an existing upload before starting another.")
            upload_id = uuid4()
            key = f"workspace/media/{upload_id.hex}"
            multipart_id = storage.begin(key)
            pending = (key, multipart_id)
            conn.execute(
                "INSERT INTO recording_uploads (id, conversation_id, client_id, object_key, multipart_id, mode, name, size_bytes) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (upload_id, conversation_id, body.client_id, key, multipart_id, body.mode, name, body.size),
            )
        return {"id": upload_id, "part_bytes": object_store.PART_BYTES, "source_id": None,
                "completed": False, "ready_to_complete": False, "parts": {}}
    except Exception as error:
        if pending:
            try:
                storage.abort(*pending)
            except object_store.StoreError:
                pass  # the bucket's abandoned multipart policy handles provider outages
        if isinstance(error, object_store.StoreError):
            raise HTTPException(503, str(error)) from None
        raise


@router.post("/{conversation_id}/uploads/{upload_id}/parts/{number}")
def sign_part(
    conversation_id: UUID, upload_id: UUID, number: Annotated[int, Path(ge=1, le=10_000)],
    body: SignPart, account: Owner,
):
    storage = _storage()
    try:
        if len(base64.b64decode(body.checksum, validate=True)) != 32:
            raise ValueError
    except (ValueError, binascii.Error):
        raise HTTPException(422, "Send a SHA-256 checksum for this part.") from None
    with recording_sources.owned_write(account, conversation_id) as conn:
        row = _manifest(conn, conversation_id, upload_id)
        size = _part_size(row["size_bytes"], number)
        if row["completed_at"] or not size:
            raise HTTPException(409, "This upload part is closed or outside the file.")
        try:
            url = storage.part_url(row["object_key"], row["multipart_id"], number, size, body.checksum)
        except object_store.StoreError as error:
            raise HTTPException(503, str(error)) from None
        return {"url": url, "headers": {"x-amz-checksum-sha256": body.checksum}}


@router.post("/{conversation_id}/uploads/{upload_id}/complete")
def complete(conversation_id: UUID, upload_id: UUID, account: Owner):
    storage = _storage()
    try:
        with recording_sources.owned_write(account, conversation_id) as conn:
            row = _manifest(conn, conversation_id, upload_id)
            if row["completed_at"]:
                if row["source_id"] is None:
                    raise HTTPException(410, "The completed source is no longer available.")
                return {"source_id": row["source_id"]}
            key, multipart = row["object_key"], row["multipart_id"]
            if storage.head_size(key) is None:
                actual = sorted(storage.parts(key, multipart), key=lambda part: part["PartNumber"])
                total = row["size_bytes"]
                if len(actual) != math.ceil(total / object_store.PART_BYTES) or any(
                    part["PartNumber"] != number or part["Size"] != _part_size(total, number)
                    or not part.get("ChecksumSHA256") for number, part in enumerate(actual, 1)
                ):
                    raise HTTPException(409, "Upload all expected parts before finishing.")
                storage.complete(key, multipart, actual)
            if storage.head_size(key) != row["size_bytes"]:
                raise HTTPException(409, "Stored object does not match the selected file.")
            # The generated key is stable across retries, even after remote completion succeeds.
            fingerprint = hashlib.sha256(key.encode()).hexdigest()
            source, _ = recording_sources.admit(
                conn, account, conversation_id, row["name"], fingerprint,
                {"object_key": key, "object_size": row["size_bytes"]}, row["mode"],
            )
            conn.execute(
                "UPDATE recording_uploads SET source_id = %s, completed_at = now() WHERE id = %s",
                (source["id"], upload_id),
            )
            return {"source_id": source["id"]}
    except object_store.StoreError as error:
        raise HTTPException(503, str(error)) from None
    except ValueError as error:
        raise HTTPException(409, str(error)) from None
