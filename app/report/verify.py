"""Stage 11: check the model-written key points against the transcript.

Each key point is judged against the passages retrieved for it (supported / partial / unsupported) and must
come with a quote that really occurs there. A weak result gets one re-query with a wider search; if it is
still weak the claim is flagged low-confidence rather than removed. Decisions, actions, questions and facts
were already tied to a verbatim quote in the map stage, so they are high-confidence by construction.
The result is kept for inspection only: neither the app nor the reports show confidence marks."""
from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel

from app.config import settings
from app.db import queue
from app.llm.router import AllProvidersDown, router
from app.qa import stages as qa
from app.summarize.stages import SAFETY, Item, _safe, ground
from app.worker.par import pmap

if TYPE_CHECKING:
    from app.worker.runner import JobCtx

WIDER = qa.TOP_K * 2
CONFIDENCE = {"supported": "high", "partial": "medium", "unsupported": "low"}


class Verdict(BaseModel):
    verdict: Literal["supported", "partial", "unsupported"]
    quote: str = ""  # copied exactly from the passages; required for "supported"


SYSTEM = f"""You fact-check one claim about a video against transcript passages; each line starts with its time in
seconds in [brackets]. Answer `supported` only if the passages clearly state it, `partial` if they support only
part of it or imply it, `unsupported` if they do not say it. In `quote` copy, exactly and word for word, the
shortest passage phrase that backs the claim (empty if unsupported). {SAFETY}"""


def judge(job_id: str, claim: str, k: int) -> dict:
    segs = {s["start"]: s for r in qa.retrieve(job_id, claim, k) for s in r["segs"]}
    ordered = [segs[t] for t in sorted(segs)]
    if not ordered:
        return {"verdict": "unsupported", "t": None, "quote": ""}
    body = "\n".join(f"[{int(s['start'])}] {_safe(s['text'])}" for s in ordered)
    v = router.complete(Verdict, SYSTEM, f"<transcript>\n{body}\n</transcript>\n\nClaim: {_safe(claim)}")
    found = ground([Item(text=claim, quote=v.quote)], ordered)
    if v.verdict == "supported" and not found:
        v.verdict = "partial"  # "supported" without a checkable quote is not good enough
    return {"verdict": v.verdict, "t": found[0]["t"] if found else None, "quote": found[0]["quote"] if found else ""}


def check_claim(job_id: str, claim: str) -> dict:
    out = judge(job_id, claim, qa.TOP_K)
    if out["verdict"] != "supported":
        again = judge(job_id, claim, WIDER)  # one re-query, wider net
        if again["verdict"] == "supported" or (again["verdict"] == "partial" and out["verdict"] == "unsupported"):
            out = again
    return {"text": claim, **out, "confidence": CONFIDENCE[out["verdict"]]}


def _one(ctx: JobCtx, i: int, claim: str) -> None:
    job_id = ctx.job["id"]
    if queue.get_result(job_id, "verify", str(i)) is not None:
        return
    try:
        res = check_claim(job_id, claim)
    except AllProvidersDown:
        res = {"text": claim, "verdict": "unchecked", "t": None, "quote": "", "confidence": "unverified"}
    queue.save_result(job_id, "verify", res, key=str(i))
    queue.heartbeat(job_id)


def summary_confidence(points: list[dict]) -> str:
    if not points or any(p["confidence"] == "unverified" for p in points):
        return "unverified"
    good = sum(p["confidence"] == "high" for p in points) / len(points)
    return "high" if good == 1 else "medium" if good >= 0.5 else "low"


def verify_stage(ctx: JobCtx) -> dict:
    brief = ctx.results["reduce"]
    claims = [] if brief.get("basic_mode") else brief.get("key_points", [])
    pmap(lambda a: _one(ctx, *a), enumerate(claims), settings.llm_parallel)
    points = [queue.get_result(ctx.job["id"], "verify", str(i)) for i in range(len(claims))]
    # The verdicts are stored but not shown to the user, so a weak or unchecked claim adds no warning
    # and does not make the job partial.
    return {"key_points": points, "summary_confidence": summary_confidence(points)}
