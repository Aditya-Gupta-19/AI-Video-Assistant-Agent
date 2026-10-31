"""Stages 6-7: transcribe each chunk (saved one by one, so a restart redoes only the missing ones),
then merge the chunks into one clean, absolute-time transcript."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from app.audio import ff
from app.audio.stages import ensure_wav
from app.config import settings
from app.db import queue
from app.errors import ErrorCode, PipelineError
from app.obs.metrics import counters
from app.transcribe import providers
from app.worker.par import pmap

if TYPE_CHECKING:
    from app.worker.runner import JobCtx

log = logging.getLogger(__name__)

MIN_LOGPROB = -1.0  # below this, with no_speech high, a segment is invented text
MAX_NO_SPEECH = 0.6
MAX_COMPRESSION = 2.4  # Whisper's own repetition-loop signal
MAX_REPEATS = 2  # the same line this many times in a row is a loop; keep the first


def _transcribe_chunk(ctx: JobCtx, chunk: dict) -> None:
    job_id, key = ctx.job["id"], str(chunk["index"])
    if queue.get_result(job_id, "transcribe", key) is not None:
        return  # finished before a restart
    wav = ctx.workdir / f"chunk_{key}.wav"
    ff.cut(ensure_wav(ctx), chunk["start"], chunk["end"], wav)
    prompt = ctx.results["probe"].get("title", "")
    errors = []
    for name, fn in providers.chain():
        try:
            res = fn(wav, prompt)
        except providers.ProviderError as e:
            log.warning("provider failed, falling back", extra={"extra_fields": {"provider": name, "chunk": key}})
            errors.append(str(e))
            counters[f"stt.{name}.failed"] += 1
            continue
        counters[f"stt.{name}.ok"] += 1
        queue.save_result(job_id, "transcribe", {**res, "provider": name}, key=key)
        wav.unlink(missing_ok=True)
        queue.heartbeat(job_id)  # local CPU transcription can outlast the lease
        return
    # Every provider failed: keep finished chunks, let the lease expire and retry the rest later.
    raise RuntimeError(f"all speech providers failed for chunk {key}: {errors}")


def transcribe(ctx: JobCtx) -> dict:
    chunks = ctx.results["chunk"]["chunks"]
    ensure_wav(ctx)  # rebuilt once here after a restart, not raced by the worker threads
    pmap(lambda c: _transcribe_chunk(ctx, c), chunks, settings.stt_parallel)
    return {"chunks": len(chunks)}


def _is_hallucination(s: dict) -> bool:
    return (
        not s["text"]
        or s["compression"] > MAX_COMPRESSION
        or (s["no_speech"] > MAX_NO_SPEECH and s["logprob"] < MIN_LOGPROB)
    )


def _drop_loops(segs: list[dict]) -> list[dict]:
    out: list[dict] = []
    run = 0
    for s in segs:
        same = bool(out) and out[-1]["text"].lower() == s["text"].lower()
        run = run + 1 if same else 1
        if run <= MAX_REPEATS:
            out.append(s)
    return out


def merge_chunks(chunks: list[dict], results: list[dict], overlap: float) -> tuple[list[dict], str]:
    """Shift each chunk to absolute time, resolve the overlaps, drop invented text.

    A segment in an overlap is kept by the chunk whose side of the overlap midpoint it falls on, so no
    text is compared. Returns (segments, language) where language is the one covering most audio."""
    segs: list[dict] = []
    seconds: dict[str, float] = {}
    for i, (c, res) in enumerate(zip(chunks, results, strict=True)):
        lo = c["start"] + overlap / 2 if i > 0 else float("-inf")
        hi = chunks[i + 1]["start"] + overlap / 2 if i + 1 < len(chunks) else float("inf")
        seconds[res["language"]] = seconds.get(res["language"], 0) + c["end"] - c["start"]
        for s in res["segments"]:
            a, b = s["start"] + c["start"], s["end"] + c["start"]
            if lo <= (a + b) / 2 < hi and not _is_hallucination(s):
                segs.append({"start": round(a, 2), "end": round(b, 2), "text": s["text"]})
    segs.sort(key=lambda s: s["start"])
    return _drop_loops(segs), max(seconds, key=seconds.get)


def merge(ctx: JobCtx) -> dict:
    chunks = ctx.results["chunk"]["chunks"]
    results = [queue.get_result(ctx.job["id"], "transcribe", str(c["index"])) for c in chunks]
    segs, lang = merge_chunks(chunks, results, settings.chunk_overlap_seconds)
    # Language is checked only now, after Whisper has heard the audio, never forced beforehand.
    if lang != "en":
        raise PipelineError(ErrorCode.NOT_ENGLISH, f"detected {lang}")
    if not segs:
        raise PipelineError(ErrorCode.NO_SPEECH, "no speech survived filtering")
    return {"segments": segs, "providers": sorted({r["provider"] for r in results})}
