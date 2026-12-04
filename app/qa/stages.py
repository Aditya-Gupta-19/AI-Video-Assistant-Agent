"""Stage 10 (index) and question answering. Retrieval is hybrid (local embeddings + Postgres full-text,
merged by reciprocal rank fusion); an answer is only returned with quotes that really occur in the
retrieved transcript, otherwise the video is reported as not covering the question."""
from __future__ import annotations

import re
import threading
from typing import TYPE_CHECKING

from psycopg.types.json import Jsonb
from pydantic import BaseModel

from app.config import settings
from app.db import queue
from app.db.pool import get_pool
from app.llm.router import router
from app.summarize.stages import SAFETY, Item, _safe, ground

if TYPE_CHECKING:
    from app.worker.runner import JobCtx

PASSAGE_WORDS = 70
TOP_EACH = 8  # candidates from each retriever
TOP_K = 6  # passages shown to the model
NOT_COVERED = ("This isn't explained in the video. Do you need outside help with it? I can only answer from what "
               "the speaker says, so for anything beyond that, try a general search or assistant.")

_model = None
_lock = threading.Lock()


def _embedder():
    global _model
    with _lock:
        if _model is None:
            from fastembed import TextEmbedding  # heavy import, only when indexing or asking

            m = TextEmbedding(settings.embed_model, cache_dir=str(settings.model_dir / "embed"))
            _model = m
    return _model


def _vec(v) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"


def make_passages(segments: list[dict], words: int = PASSAGE_WORDS) -> list[list[dict]]:
    """Windows of ~`words` words. Each starts on the last segment of the previous one, so a sentence cut at
    a window edge is whole in the next."""
    out, i = [], 0
    while i < len(segments):
        j, n = i, 0
        while j < len(segments) and n < words:
            n += len(segments[j]["text"].split())
            j += 1
        out.append(segments[i:j])
        i = j - 1 if j - i > 1 and j < len(segments) else j
    return out


def index_stage(ctx: JobCtx) -> dict:
    passages = make_passages(ctx.results["merge"]["segments"])
    texts = [" ".join(s["text"] for s in p) for p in passages]
    vectors = list(_embedder().embed(texts))
    with get_pool().connection() as conn, conn.transaction():
        conn.execute("DELETE FROM passages WHERE job_id = %s", (ctx.job["id"],))  # re-run after a restart is safe
        conn.cursor().executemany(  # one round trip, not one per passage: the database is not on this machine
            "INSERT INTO passages (job_id, idx, start_s, end_s, text, segs, model, embedding) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s::vector)",
            [(ctx.job["id"], i, p[0]["start"], p[-1]["end"], t, Jsonb(p), settings.embed_model, _vec(v))
             for i, (p, t, v) in enumerate(zip(passages, texts, vectors, strict=True))])
    return {"passages": len(passages), "model": settings.embed_model}


def _or_query(question: str) -> str:
    words = {w for w in re.findall(r"[a-z0-9]+", question.lower()) if len(w) > 1}
    return " | ".join(sorted(words))  # OR, so one unmatched word does not empty the result


def retrieve(job_id: str, question: str, k: int = TOP_K) -> list[dict]:
    qvec = _vec(next(iter(_embedder().query_embed(question))))
    q = _or_query(question)
    with get_pool().connection() as conn:
        by_vec = conn.execute(
            "SELECT idx FROM passages WHERE job_id=%s AND model=%s ORDER BY embedding <=> %s::vector LIMIT %s",
            (job_id, settings.embed_model, qvec, max(TOP_EACH, k)),
        ).fetchall()
        by_fts = (
            conn.execute(
                "SELECT idx FROM passages, to_tsquery('english', %s) q WHERE job_id=%s AND tsv @@ q "
                "ORDER BY ts_rank(tsv, q) DESC LIMIT %s",
                (q, job_id, max(TOP_EACH, k)),
            ).fetchall()
            if q
            else []
        )
        score: dict[int, float] = {}
        for ranking in (by_vec, by_fts):
            for rank, row in enumerate(ranking):
                score[row["idx"]] = score.get(row["idx"], 0) + 1 / (60 + rank)  # reciprocal rank fusion
        best = sorted(score, key=score.get, reverse=True)[:k]
        if not best:
            return []
        return conn.execute(
            "SELECT idx, start_s, end_s, text, segs FROM passages WHERE job_id=%s AND idx = ANY(%s) ORDER BY idx",
            (job_id, best),
        ).fetchall()


class Answer(BaseModel):
    answerable: bool  # false when the passages do not contain the answer
    answer: str
    quotes: list[str]  # copied exactly from the passages, each supporting the answer


ASK_SYSTEM = f"""You answer a question about a video using ONLY the transcript passages provided; each line starts
with its time in seconds in [brackets]. If the passages do not contain the answer, set answerable to false.
Otherwise answer briefly and put in `quotes` one to three short phrases copied EXACTLY, word for word, from the
passages that support your answer. Do not use outside knowledge. {SAFETY}"""


def answer(job_id: str, question: str) -> dict:
    rows = retrieve(job_id, question)
    segs = {s["start"]: s for r in rows for s in r["segs"]}  # passages overlap by a segment: dedupe by start
    ordered = [segs[k] for k in sorted(segs)]
    if not ordered:
        return {"answer": NOT_COVERED, "supported": False, "sources": []}
    body = "\n".join(f"[{int(s['start'])}] {_safe(s['text'])}" for s in ordered)
    out = router.complete(Answer, ASK_SYSTEM, f"<transcript>\n{body}\n</transcript>\n\nQuestion: {_safe(question)}",
                          task="ask")
    sources = ground([Item(text=out.answer, quote=q) for q in out.quotes], ordered)
    if not out.answerable or not sources:  # a claim with no verifiable quote is not an answer
        return {"answer": NOT_COVERED, "supported": False, "sources": []}
    return {
        "answer": out.answer.strip(),
        "supported": True,
        "sources": [{"t": s["t"], "quote": s["quote"]} for s in sources],
    }


def checked_brief(brief: dict, verify: dict | None) -> dict:
    """The brief as the user sees it: key points the verify stage judged unsupported are left out."""
    bad = {p["text"] for p in (verify or {}).get("key_points", []) if p.get("verdict") == "unsupported"}
    return {**brief, "key_points": [k for k in brief.get("key_points", []) if k not in bad]} if bad else brief


def result(job_id: str) -> dict:
    merged = queue.get_result(job_id, "merge") or {}
    verify = queue.get_result(job_id, "verify")
    return {"brief": checked_brief(queue.get_result(job_id, "reduce"), verify), "verify": verify,
            "transcript": merged.get("segments", [])}
