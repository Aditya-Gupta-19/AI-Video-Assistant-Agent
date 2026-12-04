"""Stage 12: build the one-page PDF and one-slide PPTX from the brief.

The flow diagram is drawn from the brief's `flow` (written in the reduce stage), so this stage needs no language
model. A diagram that cannot be drawn is left out and the job finishes as partial; a video with too little
structure for a flow (fewer than MIN_STEPS steps) simply has no diagram. Verification (stage 11) is not shown."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from app.db.pool import get_pool
from app.qa.stages import checked_brief
from app.report import diagrams as dg
from app.report.documents import build_pdf, build_pptx

if TYPE_CHECKING:
    from app.worker.runner import JobCtx

log = logging.getLogger(__name__)


def assemble(brief: dict, images: dict[str, bytes], warnings: list[str]) -> dict:
    return {
        "title": brief["title"], "aim": brief.get("aim") or brief["summary"], "approach": brief.get("approach", []),
        "key_points": brief["key_points"], "decisions": brief["decisions"], "facts": brief["facts"],
        "images": images, "warnings": [*brief.get("warnings", []), *warnings],
    }


def render_images(brief: dict) -> tuple[dict[str, bytes], list[str]]:
    """Returns (images, names of diagrams that failed to draw)."""
    flow = brief.get("flow", [])
    if len(flow) < dg.MIN_STEPS:
        return {}, []
    try:
        return {"flow": dg.flow_png(flow)}, []
    except Exception:
        log.exception("diagram failed", extra={"extra_fields": {"diagram": "flow"}})
        return {}, ["flow"]


def report_stage(ctx: JobCtx) -> dict:
    brief = checked_brief(ctx.results["reduce"], ctx.results.get("verify"))  # the same key points the app shows
    images, failed = render_images(brief)
    warnings = [f"The {n} diagram could not be created and was left out." for n in failed]
    r = assemble(brief, images, warnings)
    files, errors = {}, []
    for kind, build in (("pdf", build_pdf), ("pptx", build_pptx)):
        try:
            files[kind] = build(r)
        except Exception:
            log.exception("report build failed", extra={"extra_fields": {"kind": kind}})
            errors.append(kind)
    if not files:
        raise RuntimeError("could not build any report file")  # retried; nothing useful to deliver yet
    with get_pool().connection() as conn, conn.transaction():
        for kind, data in files.items():
            conn.execute(
                "INSERT INTO reports (job_id, kind, data) VALUES (%s,%s,%s) "
                "ON CONFLICT (job_id, kind) DO UPDATE SET data = EXCLUDED.data",
                (ctx.job["id"], kind, data))
    failed += errors
    out = {"files": sorted(files), "diagrams": sorted(images), "failed": failed, "warnings": warnings}
    if failed:
        out["partial"] = True
        ctx.partial = True
    return out


def get_report(job_id: str, kind: str) -> bytes | None:
    with get_pool().connection() as conn:
        row = conn.execute("SELECT data FROM reports WHERE job_id=%s AND kind=%s", (job_id, kind)).fetchone()
    return bytes(row["data"]) if row else None
