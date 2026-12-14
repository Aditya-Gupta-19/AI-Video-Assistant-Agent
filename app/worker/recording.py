"""Best-effort local speech preview from the selected recording."""

import logging
from subprocess import TimeoutExpired
from typing import TYPE_CHECKING

from app.audio import ff, stages
from app.db import caption_sources
from app.errors import ErrorCode, PipelineError
from app.transcribe import providers

if TYPE_CHECKING:
    from app.worker.runner import JobCtx

log = logging.getLogger(__name__)
WINDOW_SECONDS = 30


def caption_evidence(ctx: "JobCtx") -> dict:
    segments = caption_sources.timed_segments(ctx.job["params"]["caption_id"])
    if not segments:
        raise PipelineError(ErrorCode.NO_SPEECH)
    return {"segments": segments}


def preview(ctx: "JobCtx") -> dict | None:
    try:
        source = stages.source(ctx)
        info = ff.probe(source, timeout=5)
        tracks = [track for track in info["streams"] if track.get("codec_type") == "audio"]
        stages._check_length(stages._duration(info))
        if not tracks:
            return None
        track, _ = stages._pick_track(tracks)
        excerpt = ctx.workdir / "preview.wav"
        if not ff.excerpt(source, track, WINDOW_SECONDS, excerpt):
            return None
        speech = providers.local(excerpt, "")
        if speech["language"] != "en":
            return None
        cues = [
            cue for cue in speech["segments"]
            if cue["text"].strip() and cue["no_speech"] <= 0.6 and 0 <= cue["start"] < cue["end"] <= WINDOW_SECONDS
        ]
        if not cues:
            return None
        return {
            "coverage_start_ms": int(cues[0]["start"] * 1000),
            "coverage_end_ms": int(cues[-1]["end"] * 1000),
            "highlights": list(dict.fromkeys(cue["text"] for cue in cues))[:5],
            "segments": [{"start": cue["start"], "end": cue["end"], "text": cue["text"]} for cue in cues],
        }
    except (OSError, TimeoutExpired, PipelineError, providers.ProviderError):
        log.info("workspace preview unavailable; continuing with full processing")
        return None
