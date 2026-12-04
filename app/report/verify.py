"""Stage 11: check the model-written key points against the transcript, in ONE model call.

Evidence for each key point is the quote-checked transcript lines it cites (attached in the reduce stage) plus
the passages retrieved for it. One request judges every key point (supported / partial / unsupported); a
`supported` verdict must come with a quote that really occurs in that evidence, or it is downgraded.
A key point judged `unsupported` is left out of what the user sees (`qa.checked_brief`); nothing else is
shown, there are no confidence marks. If no model answers, the key points stay as written and are marked
unchecked. Decisions, actions, questions and facts were tied to a verbatim quote in the map stage already."""
from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel

from app.llm.router import AllProvidersDown, router
from app.qa import stages as qa
from app.summarize.stages import SAFETY, Item, _safe, ground

if TYPE_CHECKING:
    from app.worker.runner import JobCtx

PASSAGES = 3  # retrieved per key point, on top of what it cites; 8 key points stay well inside one request
CONFIDENCE = {"supported": "high", "partial": "medium", "unsupported": "low", "unchecked": "unverified"}


class Verdict(BaseModel):
    verdict: Literal["supported", "partial", "unsupported"]
    quote: str = ""  # copied exactly from that claim's evidence; required for "supported"


class Verdicts(BaseModel):
    verdicts: list[Verdict]  # one per claim, in the order given


SYSTEM = f"""You fact-check claims about a video. Each CLAIM is followed by its own transcript evidence; each
evidence line starts with its time in seconds in [brackets]. Judge every claim only against its own evidence:
`supported` if the evidence clearly states it, `partial` if it supports only part of it or implies it,
`unsupported` if it does not say it. In `quote` copy, exactly and word for word, the shortest evidence phrase
that backs the claim (empty if unsupported). Return one verdict per claim, in the same order. {SAFETY}"""


def evidence_for(job_id: str, claim: str, cited: list[dict]) -> list[dict]:
    """Transcript lines to judge one claim against: retrieved passages in time order, then the cited quotes."""
    segs = {s["start"]: s for r in qa.retrieve(job_id, claim, PASSAGES) for s in r["segs"]}
    return [*(segs[t] for t in sorted(segs)), *({"start": c["t"], "text": c["quote"]} for c in cited)]


def judge_all(claims: list[str], evidence: list[list[dict]]) -> list[dict]:
    """One model call for all claims. Raises AllProvidersDown."""
    blocks = [f"CLAIM {i}: {_safe(c)}\n<transcript>\n"
              + "\n".join(f"[{int(s['start'])}] {_safe(s['text'])}" for s in ev) + "\n</transcript>"
              for i, (c, ev) in enumerate(zip(claims, evidence, strict=True), 1)]
    got = router.complete(Verdicts, SYSTEM, "\n\n".join(blocks), task="verify").verdicts
    out = []
    for i, (claim, ev) in enumerate(zip(claims, evidence, strict=True)):
        if i >= len(got) or not ev:  # the model skipped it, or there was nothing to judge it against
            out.append({"text": claim, "verdict": "unchecked" if ev else "unsupported", "t": None, "quote": ""})
            continue
        verdict = got[i].verdict
        found = ground([Item(text=claim, quote=got[i].quote)], ev)
        if verdict == "supported" and not found:
            verdict = "partial"  # "supported" without a checkable quote is not good enough
        out.append({"text": claim, "verdict": verdict, "t": found[0]["t"] if found else None,
                    "quote": found[0]["quote"] if found else ""})
    return out


def summary_confidence(points: list[dict]) -> str:
    if not points or any(p["confidence"] == "unverified" for p in points):
        return "unverified"
    good = sum(p["confidence"] == "high" for p in points) / len(points)
    return "high" if good == 1 else "medium" if good >= 0.5 else "low"


def verify_stage(ctx: JobCtx) -> dict:
    brief = ctx.results["reduce"]
    claims = [] if brief.get("basic_mode") else brief.get("key_points", [])
    points: list[dict] = []
    if claims:
        cited = brief.get("key_point_evidence") or [[]] * len(claims)
        try:
            points = judge_all(claims, [evidence_for(ctx.job["id"], c, e) for c, e in zip(claims, cited, strict=True)])
        except AllProvidersDown:
            points = [{"text": c, "verdict": "unchecked", "t": None, "quote": ""} for c in claims]
    points = [{**p, "confidence": CONFIDENCE[p["verdict"]]} for p in points]
    # An unchecked claim adds no warning and does not make the job partial: the key points simply stay as written.
    return {"key_points": points, "summary_confidence": summary_confidence(points)}
