"""Pipeline stages 1-5: intake, fetch, probe, normalize, chunk. Each returns a small JSON payload.

Stage results are data only. Files live in the job's workdir, which is wiped whenever a run ends,
so a resumed job rebuilds them with `ensure_wav` instead of trusting a path from a saved result."""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import TYPE_CHECKING

import httpx

from app.audio import ff
from app.config import settings
from app.errors import ErrorCode, PipelineError
from app.ingest import object_store, workspace_links

if TYPE_CHECKING:
    from app.worker.runner import JobCtx

CANCEL_DB = 10  # mix this much quieter than the louder channel => channels cancel
DEAD_CHANNEL_DB = 25  # a channel this much quieter than the other counts as silent
SILENT_DB = -55  # whole track quieter than this => no speech worth sending
CUT_WINDOW = 90  # look this far either side of the ideal cut for a silence


def upload_path(upload_id: str) -> Path:
    return settings.upload_dir / Path(upload_id).name  # .name: an id can never walk out of the folder


def _download(ctx: JobCtx) -> dict:
    # One file name per job, so a retry overwrites a half-finished download instead of leaving it behind.
    dest = upload_path(f"dl-{ctx.job['id']}")
    settings.upload_dir.mkdir(parents=True, exist_ok=True)
    direct = ctx.job["params"].get("workspace_direct_url")
    if direct:
        pending = dest.with_suffix(".part")
        pending.unlink(missing_ok=True)
        try:
            with workspace_links.client() as http:
                workspace_links.download_media(
                    http, direct, pending, settings.max_upload_mb * 1024**2,
                    settings.workspace_direct_origins,
                )
            with pending.open("rb") as file:
                digest = hashlib.file_digest(file, "sha256").hexdigest()
            previous = ctx.results.get("fetch", {}).get("sha256")
            if previous and previous != digest:
                raise workspace_links.ImportRejected("This link changed after it was admitted.")
            pending.replace(dest)
            return {"upload_id": dest.name, "sha256": digest}
        except (workspace_links.ImportRejected, httpx.HTTPError):
            raise PipelineError(ErrorCode.LINK_BLOCKED, "workspace source could not be imported") from None
        finally:
            pending.unlink(missing_ok=True)
    raise PipelineError(ErrorCode.UNSUPPORTED_MEDIA, "missing authorized media source")


def intake(ctx: JobCtx) -> dict:
    params = ctx.job["params"]
    if params.get("object_key"):
        if not 0 < params["object_size"] <= settings.max_upload_mb * 1024 * 1024:
            raise PipelineError(ErrorCode.TOO_LARGE)
        return {"bytes": params["object_size"]}
    if params.get("workspace_direct_url"):
        return {}
    if params.get("upload_id"):
        path = upload_path(params["upload_id"])
        if not path.is_file():
            raise PipelineError(ErrorCode.UNSUPPORTED_MEDIA, "uploaded file is gone")
        if path.stat().st_size > settings.max_upload_mb * 1024 * 1024:
            raise PipelineError(ErrorCode.TOO_LARGE)
        return {"bytes": path.stat().st_size}
    raise PipelineError(ErrorCode.UNSUPPORTED_MEDIA, "no input")


def fetch(ctx: JobCtx) -> dict:
    params = ctx.job["params"]
    return {} if params.get("upload_id") or params.get("object_key") else _download(ctx)


def source(ctx: JobCtx) -> Path:
    """The media file for this job. After a restart wiped the disk a link is simply downloaded again."""
    params = ctx.job["params"]
    if params.get("object_key"):
        path = ctx.workdir / "stored-media"
        if not path.is_file():
            object_store.store().download(params["object_key"], path, settings.max_upload_mb * 1024**2,
                                          params["object_size"])
        return path
    uid = ctx.job["params"].get("upload_id") or ctx.results["fetch"]["upload_id"]
    path = upload_path(uid)
    if not path.exists() and params.get("workspace_direct_url"):
        _download(ctx)
    return path


def drop_source(job: dict, results: dict) -> None:
    if job["params"].get("object_key"):
        return  # only the workspace janitor cleans the durable object
    uid = job["params"].get("upload_id") or results.get("fetch", {}).get("upload_id") or f"dl-{job['id']}"
    upload_path(uid).unlink(missing_ok=True)


def _duration(info: dict) -> float:
    vals = [info.get("format", {}).get("duration")] + [s.get("duration") for s in info["streams"]]
    return max((float(v) for v in vals if v not in (None, "N/A")), default=0.0)


def _check_length(seconds: float) -> None:
    if seconds > settings.max_duration_minutes * 60:
        raise PipelineError(ErrorCode.TOO_LONG, f"{seconds / 60:.0f} min")


def _pick_track(audio: list[dict]) -> tuple[int, str]:
    lang = lambda s: s.get("tags", {}).get("language", "")
    pool = [s for s in audio if lang(s) in ("eng", "en")] or audio
    chosen = next((s for s in pool if s.get("disposition", {}).get("default")), pool[0])
    # ponytail: no "most speech" tiebreak between same-language tracks; measure each if it matters.
    note = ""
    if len(audio) > 1:
        note = f"Used audio track {audio.index(chosen) + 1} of {len(audio)}" + (
            f" ({lang(chosen)})" if lang(chosen) else "")
    return audio.index(chosen), note


def _channel_filter(path: Path, a: int, channels: int, notes: list[str]) -> str | None:
    """Pick how to get one mono signal out of the track. None = let ffmpeg downmix."""
    if channels == 6:  # 5.1: dialogue is on the centre channel
        if ff.mean_db(path, a, "pan=mono|c0=c2") > SILENT_DB:
            return "pan=mono|c0=c2"
        notes.append("5.1 centre channel was silent; used a full downmix")
        return None
    if channels != 2:
        return None
    left, right, mix = ff.levels(path, a)
    loud, quiet = max(left, right), min(left, right)
    if mix < loud - CANCEL_DB or quiet < loud - DEAD_CHANNEL_DB:
        side = 0 if left >= right else 1
        notes.append(f"Left/right channels cancel or one is silent; used the {'left' if side == 0 else 'right'} channel")
        return f"pan=mono|c0=c{side}"
    return "pan=mono|c0=0.5*c0+0.5*c1"


def probe(ctx: JobCtx) -> dict:
    src = source(ctx)
    info = ff.probe(src)  # judged by content, never by file name
    audio = [s for s in info["streams"] if s.get("codec_type") == "audio"]
    if not audio:
        raise PipelineError(ErrorCode.NO_AUDIO)
    duration = _duration(info)
    _check_length(duration)
    a, track_note = _pick_track(audio)
    notes = [track_note] if track_note else []
    rate = int(audio[a].get("sample_rate", 0) or 0)
    if 0 < rate < 16000:
        notes.append(f"Audio is only {rate} Hz; accuracy may be lower")
    pan = _channel_filter(src, a, int(audio[a].get("channels", 1)), notes)
    tags = {k.lower(): v for k, v in info.get("format", {}).get("tags", {}).items()}
    return {"audio_index": a, "pan": pan, "declared_seconds": duration, "warnings": notes,
            "title": ctx.results["fetch"].get("title") or tags.get("title", "")}  # seeds Whisper with names and jargon


def ensure_wav(ctx: JobCtx) -> Path:
    wav = ctx.workdir / "audio.wav"
    if not wav.exists():
        p = ctx.results["probe"]
        ff.to_wav(source(ctx), p["audio_index"], p["pan"], wav)
    return wav


def normalize(ctx: JobCtx) -> dict:
    wav, p = ctx.workdir / "audio.wav", ctx.results["probe"]
    heard = ff.to_wav(source(ctx), p["audio_index"], p["pan"], wav)  # converts and measures in one decode
    seconds = ff.wav_seconds(wav)
    _check_length(seconds)
    notes: list[str] = []
    declared = ctx.results["probe"]["declared_seconds"]
    if declared and seconds < declared * 0.97:
        notes.append(f"File looks truncated: processed {seconds / 60:.1f} of {declared / 60:.1f} minutes")
    if heard["mean_db"] < SILENT_DB:
        raise PipelineError(ErrorCode.NO_SPEECH, "audio is silent")
    # ponytail: music-only audio passes here; Silero VAD / Whisper no-speech catches it in transcription.
    return {"seconds": seconds, "silences": heard["silences"], "warnings": notes}


def plan_chunks(duration: float, quiet: list[tuple[float, float]], target: int, overlap: int) -> list[dict]:
    """Cut near every `target` seconds, at the middle of the nearest silence (hard cut if none).
    Each chunk runs `overlap` seconds into the next so a word on the cut is never lost."""
    mids = [(s + e) / 2 for s, e in quiet]
    bounds = [0.0]
    while duration - bounds[-1] > target + CUT_WINDOW:
        ideal = bounds[-1] + target
        near = [m for m in mids if abs(m - ideal) <= CUT_WINDOW]
        bounds.append(min(near, key=lambda m: abs(m - ideal)) if near else float(ideal))
    bounds.append(duration)
    return [{"index": i, "start": round(bounds[i], 3), "end": round(min(duration, bounds[i + 1] + overlap), 3)}
            for i in range(len(bounds) - 1)]


def chunk(ctx: JobCtx) -> dict:
    norm = ctx.results["normalize"]
    seconds = norm["seconds"]
    quiet = norm["silences"] if "silences" in norm else ff.silences(ensure_wav(ctx), seconds)  # found while converting
    return {"chunks": plan_chunks(seconds, quiet, settings.chunk_seconds, settings.chunk_overlap_seconds)}
