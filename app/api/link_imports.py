"""One-time provider consent and owner-scoped source admission."""

import hashlib
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.api.conversations import Owner
from app.config import settings
from app.db import caption_sources, recording_sources
from app.errors import PipelineError
from app.ingest import captions, object_store, workspace_links

router = APIRouter(prefix="/v1/conversations", tags=["link imports"])


class StartImport(BaseModel):
    url: str = Field(min_length=1, max_length=2000)
    mode: Literal["report", "chat", "teach", "interview"]


class CompleteImport(BaseModel):
    state: UUID
    code: str = Field(min_length=1, max_length=4096)


@router.post("/{conversation_id}/links")
def start(conversation_id: UUID, body: StartImport, account: Owner):
    state = uuid4()
    try:
        provider, media = workspace_links.classify(body.url.strip())
        consent_url = workspace_links.authorization_url(provider, str(state)) if provider != "direct" else None
        if provider == "twitch" and not (settings.workspace_local_uploads or settings.workspace_s3_bucket):
            raise workspace_links.ImportRejected(workspace_links.FALLBACK)
        with recording_sources.owned_write(account, conversation_id) as conn:
            if conn is None:
                raise HTTPException(404, "Conversation not found.")
            if provider == "direct":
                digest = hashlib.sha256(media.encode()).hexdigest()
                source, _ = recording_sources.admit(
                    conn, account, conversation_id, "Linked recording", digest,
                    {"workspace_direct_url": media}, body.mode,
                )
                return {"source_id": source["id"], "authorization_url": None, "state": None}
            conn.execute("DELETE FROM link_import_authorizations WHERE conversation_id = %s", (conversation_id,))
            conn.execute(
                "INSERT INTO link_import_authorizations (id, conversation_id, provider, media_id, mode) "
                "VALUES (%s, %s, %s, %s, %s)", (state, conversation_id, provider, media, body.mode),
            )
            return {"authorization_url": consent_url, "state": state, "source_id": None}
    except workspace_links.ImportRejected as error:
        raise HTTPException(422, str(error)) from None
    except ValueError as error:
        raise HTTPException(409, str(error)) from None


def _admit_clip(account: str, conversation: UUID, path: Path, clip_id: str, mode: str):
    object_key = None
    local_path = None
    keep = False
    try:
        with path.open("rb") as file:
            digest = hashlib.file_digest(file, "sha256").hexdigest()
        if settings.workspace_s3_bucket:
            upload_id = uuid4()
            object_key = f"workspace/media/{upload_id.hex}"
            object_store.store().put(object_key, path)
            params = {"object_key": object_key, "object_size": path.stat().st_size}
        else:
            settings.upload_dir.mkdir(parents=True, exist_ok=True)
            local_path = settings.upload_dir / ("workspace-" + uuid4().hex)
            shutil.move(path, local_path)
            params = {"upload_id": local_path.name}
        with recording_sources.owned_write(account, conversation) as conn:
            if conn is None:
                raise HTTPException(404, "Conversation not found.")
            source, retained = recording_sources.admit(
                conn, account, conversation, f"Twitch clip {clip_id}", digest, params, mode,
            )
            if retained and object_key:
                conn.execute(
                    "INSERT INTO recording_uploads (id, conversation_id, client_id, object_key, multipart_id, "
                    "mode, name, size_bytes, source_id, completed_at) VALUES (%s,%s,%s,%s,'',%s,%s,%s,%s,now())",
                    (upload_id, conversation, upload_id, object_key, mode, source["name"], path.stat().st_size,
                     source["id"]),
                )
        keep = retained
        return source["id"]
    finally:
        if not keep:
            if local_path is not None:
                local_path.unlink(missing_ok=True)
            if object_key is not None:
                try:
                    object_store.store().delete(object_key)
                except object_store.StoreError:
                    pass  # bucket lifecycle is required for orphan recovery


@router.post("/{conversation_id}/links/complete")
def complete(conversation_id: UUID, body: CompleteImport, account: Owner):
    with recording_sources.owned_write(account, conversation_id) as conn:
        if conn is None:
            raise HTTPException(404, "Import authorization not found.")
        authorization = conn.execute(
            "DELETE FROM link_import_authorizations WHERE id = %s AND conversation_id = %s "
            "AND expires_at > now() RETURNING provider, media_id, mode", (body.state, conversation_id),
        ).fetchone()
        if authorization is None:
            raise HTTPException(404, "Import authorization expired or was already used.")
    provider, media = authorization["provider"], authorization["media_id"]
    mode = authorization["mode"]
    try:
        with workspace_links.client() as http:
            access = workspace_links.exchange(http, provider, body.code)
            if provider == "youtube":
                data = workspace_links.youtube_captions(http, access, media, captions.MAX_BYTES)
                parts = captions.parse(data, settings.max_duration_minutes)
                caption = caption_sources.save_source(
                    account, conversation_id, f"YouTube captions · {media}", hashlib.sha256(data).hexdigest(),
                    parts, mode,
                )
                if caption is None:
                    raise HTTPException(404, "Conversation not found.")
                return {"source_id": caption["id"], "kind": "captions"}
            url = workspace_links.twitch_clip(http, access, media)
            with TemporaryDirectory(dir=settings.upload_dir if settings.upload_dir.is_dir() else None) as folder:
                path = Path(folder) / "clip"
                workspace_links.download_media(http, url, path, settings.max_upload_mb * 1024**2,
                                               settings.workspace_twitch_download_origins)
                return {"source_id": _admit_clip(account, conversation_id, path, media, mode), "kind": "recording"}
    except workspace_links.ImportRejected as error:
        raise HTTPException(422, str(error)) from None
    except (httpx.HTTPError, PipelineError, KeyError):
        raise HTTPException(422, workspace_links.FALLBACK) from None
    except object_store.StoreError:
        raise HTTPException(503, "Object storage is temporarily unavailable.") from None
    except ValueError:
        raise HTTPException(422, workspace_links.FALLBACK) from None
