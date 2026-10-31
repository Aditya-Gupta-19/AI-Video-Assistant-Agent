"""Abuse guards for an API with no login: per-client rate limits, active-job caps and a daily budget.

A "client" is a salted hash of the caller's IP, so the database never stores a raw address. Behind a proxy
(Render) the IP comes from X-Forwarded-For, but only when TRUST_PROXY is set, and then the LAST entry is used
because that is the one the proxy itself appended; earlier entries are whatever the caller wrote."""
import hashlib
import threading
import time
from collections import defaultdict, deque

from fastapi import HTTPException, Request

from app.config import settings
from app.db import queue
from app.errors import MESSAGES, ErrorCode

_lock = threading.Lock()
_hits: dict[tuple[str, str], deque[float]] = defaultdict(deque)  # (bucket, client) -> request times


def reset() -> None:
    with _lock:
        _hits.clear()


def client_id(request: Request) -> str:
    ip = request.client.host if request.client else "unknown"
    if settings.trust_proxy:
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded.strip():
            ip = forwarded.split(",")[-1].strip()
    return hashlib.sha256(f"{settings.client_salt}:{ip}".encode()).hexdigest()[:16]


def refuse(reason: str, retry_after: int = 60) -> HTTPException:
    message, next_step = MESSAGES[ErrorCode.RATE_LIMITED]
    return HTTPException(
        429, {"code": ErrorCode.RATE_LIMITED.value, "message": message, "next_step": next_step, "reason": reason},
        headers={"Retry-After": str(retry_after)})


# ponytail: in-memory, so a restart resets the windows and several instances would each count separately;
# move the counters into Postgres if the service is ever scaled out.
def _allow(bucket: str, client: str, limit: int, window: float) -> bool:
    now = time.monotonic()
    with _lock:
        q = _hits[(bucket, client)]
        while q and now - q[0] > window:
            q.popleft()
        if len(q) >= limit:
            return False
        q.append(now)
        return True


def admit_job(request: Request) -> str:
    """Call before accepting a new job. Raises 429 when any guard says no; returns the client id."""
    client = client_id(request)
    if not _allow("job", client, settings.jobs_per_ip_hour, 3600):
        raise refuse("too many jobs from this address in the last hour", 600)
    if queue.count_active(client) >= settings.max_active_per_client:
        raise refuse("you already have jobs in progress; wait for one to finish", 120)
    if queue.count_active() >= settings.max_queue:
        raise refuse("the service is busy; try again shortly", 300)
    if queue.count_recent() >= settings.daily_job_budget:
        raise refuse("the daily limit of free analyses has been reached", 3600)
    return client


def admit_question(request: Request) -> None:
    if not _allow("ask", client_id(request), settings.asks_per_ip_hour, 3600):
        raise refuse("too many questions from this address in the last hour", 600)
