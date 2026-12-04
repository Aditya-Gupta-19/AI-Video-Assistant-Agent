"""Runs one claimed job through its stages. The runner is the only code that knows stage order.

A stage is `fn(ctx) -> dict`. Its return value is saved to stage_results before the next stage
starts; on resume, stages with a saved result are skipped."""
import logging
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from app.audio import stages as audio
from app.config import settings
from app.db import queue
from app.errors import PipelineError
from app.llm.privacy import private_var
from app.obs.logging import job_id_var
from app.qa import stages as qa
from app.report import stages as rep
from app.report import verify as ver
from app.summarize import stages as summ
from app.transcribe import stages as stt

log = logging.getLogger(__name__)


@dataclass
class JobCtx:
    job: dict
    workdir: Path
    results: dict[str, dict] = field(default_factory=dict)  # stage name -> saved payload
    partial: bool = False  # a stage sets this to finish the job as done_partial


Stage = tuple[str, Callable[[JobCtx], dict]]


STAGES: list[Stage] = [
    ("intake", audio.intake),
    ("fetch", audio.fetch),
    ("probe", audio.probe),
    ("normalize", audio.normalize),
    ("chunk", audio.chunk),
    ("transcribe", stt.transcribe),
    ("merge", stt.merge),
    ("map", summ.map_stage),
    ("reduce", summ.reduce_stage),
    ("index", qa.index_stage),
    ("verify", ver.verify_stage),
    ("report", rep.report_stage),
]
READY_AFTER = "verify"  # the user can read the summary and ask questions from here; the report files follow


def run_job(job: dict, stages: list[Stage] | None = None) -> None:
    stages = STAGES if stages is None else stages
    job_id = job["id"]
    token = job_id_var.set(job_id)
    private = private_var.set(bool(job["params"].get("private")))
    workdir = settings.work_dir / job_id
    workdir.mkdir(parents=True, exist_ok=True)
    ctx = JobCtx(job=job, workdir=workdir)
    try:
        done = queue.finished_stages(job_id)
        for name, fn in stages:
            if name in done:
                ctx.results[name] = queue.get_result(job_id, name) or {}
                ctx.partial |= bool(ctx.results[name].get("partial"))  # a resumed job keeps earlier flags
                continue
            if queue.is_cancelled(job_id):  # the user pressed Stop: finish the stage that was running, start no more
                audio.drop_source(job, ctx.results)
                return
            queue.heartbeat(job_id, stage=name)
            t0 = time.monotonic()
            payload = fn(ctx)
            queue.save_result(job_id, name, payload)
            ctx.results[name] = payload
            if name == READY_AFTER:
                queue.mark_ready(job_id)
            log.info("stage done", extra={"extra_fields": {"stage": name, "secs": round(time.monotonic() - t0, 3)}})
        queue.finish(job_id, partial=ctx.partial)
        audio.drop_source(job, ctx.results)
    except PipelineError as e:
        log.warning("job failed: %s (%s)", e.code.value, e.detail)
        queue.fail(job_id, e.code.value, e.message, e.next_step)
        audio.drop_source(job, ctx.results)
    except Exception:
        # Unexpected: leave the job 'running'; the lease expires and it is retried until
        # max_attempts, after which claim() marks it failed.
        log.exception("unexpected error; job will be retried after lease expiry")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
        private_var.reset(private)
        job_id_var.reset(token)
