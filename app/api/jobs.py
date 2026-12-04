import hashlib
import secrets

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from app.api import limits
from app.config import settings
from app.db import queue
from app.errors import MESSAGES, ErrorCode, PipelineError
from app.ingest.urlsafe import check_url
from app.llm.privacy import private_var
from app.llm.router import AllProvidersDown
from app.qa import stages as qa
from app.report import stages as rep

router = APIRouter(prefix="/jobs")
RESULT_FORMAT = "r3"  # bump when the stored result changes shape or quality, so identical uploads are re-analysed


class JobCreate(BaseModel):
    url: str | None = None
    private: bool = False  # true: only local models touch this video


def _typed(status: int, code: ErrorCode) -> HTTPException:
    message, next_step = MESSAGES[code]
    return HTTPException(status, {"code": code.value, "message": message, "next_step": next_step})


@router.post("", status_code=202)
def create_job(body: JobCreate, request: Request) -> dict:
    client = limits.admit_job(request)
    if body.url:
        try:
            check_url(body.url)  # fail fast; the intake stage checks again before fetching
        except PipelineError as e:
            raise _typed(400, e.code) from None
        # The same link analysed recently: reuse that result (uploads do the same by file content).
        content_hash = f"{RESULT_FORMAT}:url:{hashlib.sha256(body.url.strip().encode()).hexdigest()}"
        existing = queue.find_done(content_hash)
        if existing:
            return {"job_id": existing, "cached": True}
        return {"job_id": queue.enqueue(body.model_dump(), content_hash=content_hash, client=client)}
    return {"job_id": queue.enqueue(body.model_dump(), client=client)}


def _too_large() -> HTTPException:
    return _typed(413, ErrorCode.TOO_LARGE)


@router.post("/upload", status_code=202)
async def upload(request: Request, private: bool = False) -> dict:
    """Raw request body is the file (no multipart dependency); Streamlit posts it with httpx.post(content=f)."""
    client = limits.admit_job(request)
    limit = settings.max_upload_mb * 1024 * 1024
    if int(request.headers.get("content-length") or 0) > limit:
        raise _too_large()
    settings.upload_dir.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(16)
    path = settings.upload_dir / token
    digest, size = hashlib.sha256(), 0
    try:
        with path.open("wb") as f:
            async for part in request.stream():
                size += len(part)
                if size > limit:
                    raise _too_large()
                digest.update(part)
                f.write(part)
        if size == 0:
            raise HTTPException(400, "empty upload")
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    content_hash = f"{RESULT_FORMAT}:{digest.hexdigest()}"  # a new format never reuses a finished job in the old one
    existing = queue.find_done(content_hash)
    if existing:  # the same file was analysed recently: reuse that result instead of spending free quota again
        path.unlink(missing_ok=True)
        return {"job_id": existing, "cached": True}
    job_id = queue.enqueue({"upload_id": token, "private": private}, content_hash=content_hash, client=client)
    return {"job_id": job_id}


@router.get("/{job_id}")
def read_job(job_id: str) -> dict:
    job = queue.get_job(job_id)
    if job is None:
        raise HTTPException(404, "job not found")
    out = {k: job[k] for k in ("id", "state", "stage", "partial", "created_at", "updated_at")}
    warnings = queue.stage_warnings(job_id)
    out["stages_done"] = sorted(warnings)
    out["warnings"] = [w for st in sorted(warnings) for w in warnings[st]]
    out["ready"] = _usable(job)  # summary and chat can be shown, even if the report files are still being built
    if job["state"] == "failed":
        out["error"] = {
            "code": job["error_code"],
            "message": job["error_message"],
            "next_step": job["next_step"],
        }
    return out


@router.post("/{job_id}/cancel")
def cancel(job_id: str) -> dict:
    if queue.get_job(job_id) is None:
        raise HTTPException(404, "job not found")
    return {"stopped": queue.cancel(job_id)}


class Ask(BaseModel):
    question: str = Field(min_length=3, max_length=500)


def _usable(job: dict) -> bool:
    return job["state"] in ("done", "done_partial") or (job["state"] == "running" and job["ready_at"] is not None)


def _finished(job_id: str) -> None:
    job = queue.get_job(job_id)
    if job is None:
        raise HTTPException(404, "job not found")
    if not _usable(job):
        raise HTTPException(409, "job is not finished yet")


@router.get("/{job_id}/result")
def read_result(job_id: str) -> dict:
    _finished(job_id)
    return qa.result(job_id)


@router.post("/{job_id}/ask")
def ask(job_id: str, body: Ask, request: Request) -> dict:
    limits.admit_question(request)
    _finished(job_id)
    private = bool((queue.get_job(job_id)["params"] or {}).get("private"))
    token = private_var.set(private)  # a private video's questions also stay on local models
    try:
        return qa.answer(job_id, body.question)
    except AllProvidersDown:
        message, next_step = MESSAGES[ErrorCode.ALL_PROVIDERS_DOWN]
        raise HTTPException(
            503, {"code": ErrorCode.ALL_PROVIDERS_DOWN.value, "message": message, "next_step": next_step}
        ) from None
    finally:
        private_var.reset(token)


MEDIA = {"pdf": "application/pdf",
         "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation"}


@router.get("/{job_id}/report/{kind}")
def download_report(job_id: str, kind: str) -> Response:
    _finished(job_id)
    data = rep.get_report(job_id, kind) if kind in MEDIA else None
    if data is None:
        raise HTTPException(404, "report not available")
    return Response(data, media_type=MEDIA[kind], headers={"Content-Disposition": f'attachment; filename="report.{kind}"'})
