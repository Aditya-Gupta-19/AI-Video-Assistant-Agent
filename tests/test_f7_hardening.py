"""F7 gate: rate limits and caps, dedupe, private mode, retention, CORS, in-process worker, failure injection."""
import os
import subprocess
import threading
import time

import pytest
from fastapi.testclient import TestClient

from app.audio import stages as audio
from app.config import settings
from app.db import conversations, queue, recording_sources
from app.db.pool import get_pool
from app.llm import providers as llm
from app.llm.privacy import private_var
from app.llm.router import AllProvidersDown, Router
from app.main import app
from app.obs.logging import job_id_var
from app.transcribe import providers as stt
from app.worker import janitor
from app.worker import loop as worker_loop
from app.worker.par import pmap
from app.worker.runner import STAGES, run_job
from tests.conftest import expire_lease

# ---- rate limits and caps -----------------------------------------------------------------------


# ---- upload edge cases and dedupe ---------------------------------------------------------------


# ---- private mode -------------------------------------------------------------------------------

def test_private_mode_never_offers_a_hosted_provider(monkeypatch):
    for key in ("groq_api_key", "gemini_api_key", "openrouter_api_key"):
        monkeypatch.setattr(settings, key, "k")
    names = [n for n, _ in llm.available()]
    assert names[0].startswith("groq:") and names[-2:] == ["gemini", "openrouter"] and "ollama" not in names
    token = private_var.set(True)
    try:
        assert [n for n, _ in llm.available()] == ["ollama"] and [n for n, _ in stt.chain()] == ["local"]
    finally:
        private_var.reset(token)


def test_private_job_with_local_model_down_fails_instead_of_leaking(monkeypatch):
    monkeypatch.setattr(settings, "groq_api_key", "k")
    called = []
    monkeypatch.setattr(llm, "groq", lambda *a: called.append("groq") or "{}")

    def ollama_down(*a):
        raise llm.ProviderError("down")

    monkeypatch.setattr(llm, "ollama", ollama_down)
    token = private_var.set(True)
    try:
        from pydantic import BaseModel

        class Out(BaseModel):
            x: str

        with pytest.raises(AllProvidersDown):
            Router().complete(Out, "", "")
    finally:
        private_var.reset(token)
    assert called == []


@pytest.mark.parametrize("private", [True, False])
def test_job_context_reaches_worker_threads(private):
    seen = []

    def stage(ctx):
        seen.extend(pmap(lambda _: (private_var.get(), job_id_var.get()), [1, 2, 3], 3))
        return {}

    job_id = queue.enqueue({"private": private})
    run_job(queue.claim(), [("a", stage)])
    assert seen == [(private, job_id)] * 3  # a bare thread pool would have lost both


# ---- retention ----------------------------------------------------------------------------------

def test_sweep_deletes_expired_jobs_with_everything_attached_and_spares_live_ones(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "upload_dir", tmp_path / "up")
    monkeypatch.setattr(settings, "work_dir", tmp_path / "wk")
    old = queue.enqueue({})
    queue.save_result(old, "merge", {"segments": []})
    queue.finish(old)
    with get_pool().connection() as conn:
        conn.execute("INSERT INTO passages (job_id, idx, start_s, end_s, text, segs, model, embedding) VALUES "
                     "(%s, 0, 0, 1, 't', '[]', 'm', array_fill(0, ARRAY[384])::vector)", (old,))
        conn.execute("INSERT INTO reports (job_id, kind, data) VALUES (%s, 'pdf', 'x')", (old,))
    live, stale, fresh = queue.enqueue({}), queue.enqueue({}), queue.enqueue({})
    queue.claim(), queue.claim(), queue.claim()  # these three are now 'running' with a live lease
    expire_lease(stale)
    with get_pool().connection() as conn:
        conn.execute("UPDATE jobs SET expires_at = now() - interval '1 hour' WHERE id IN (%s,%s,%s)",
                     (old, live, stale))
    uploads, work = tmp_path / "up", tmp_path / "wk"
    uploads.mkdir(), work.mkdir()
    (uploads / "old").write_bytes(b"x"), (uploads / "new").write_bytes(b"x")
    (work / "oldjob").mkdir()
    long_ago = time.time() - (settings.job_retention_hours + 1) * 3600
    os.utime(uploads / "old", (long_ago, long_ago))
    os.utime(work / "oldjob", (long_ago, long_ago))

    out = janitor.sweep()
    with get_pool().connection() as conn:
        left = {r["id"] for r in conn.execute("SELECT id FROM jobs")}
        orphans = conn.execute("SELECT (SELECT count(*) FROM passages) + (SELECT count(*) FROM reports) "
                               "+ (SELECT count(*) FROM stage_results) AS n").fetchone()["n"]
    assert left == {live, fresh} and orphans == 0  # expired + stale-lease gone; live lease and unexpired kept
    assert out["jobs"] == 2 and out["files"] == 2
    assert [p.name for p in uploads.iterdir()] == ["new"] and not list(work.iterdir())


# ---- CORS, stats, in-process worker -------------------------------------------------------------


def wait_for(cond, seconds=8.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def enqueue_workspace_test_job():
    owner = "worker-test"
    session = conversations.create(owner, "Worker test")
    with recording_sources.owned_write(owner, session["id"]) as conn:
        recording_sources.admit(conn, owner, session["id"], "Test", "fingerprint", {}, "chat")
        return conn.execute("SELECT job_id FROM recording_sources WHERE conversation_id=%s",
                            (session["id"],)).fetchone()["job_id"]


def test_api_process_runs_the_worker_when_asked(monkeypatch):
    monkeypatch.setattr(settings, "run_worker", True)
    monkeypatch.setattr(settings, "poll_seconds", 0.05)
    monkeypatch.setattr(worker_loop, "run_job", lambda job: queue.finish(job["id"]))
    job_id = enqueue_workspace_test_job()
    with TestClient(app):
        assert wait_for(lambda: queue.get_job(job_id)["state"] == "done")


def test_worker_loop_survives_a_failing_iteration(monkeypatch):
    monkeypatch.setattr(settings, "poll_seconds", 0.05)
    real_claim, boom = queue.claim, {"left": 2}

    def flaky_claim(**kwargs):
        if boom["left"]:
            boom["left"] -= 1
            raise RuntimeError("database hiccup")
        return real_claim(**kwargs)

    monkeypatch.setattr(worker_loop.queue, "claim", flaky_claim)
    monkeypatch.setattr(worker_loop, "run_job", lambda job: queue.finish(job["id"]))
    job_id, stop = enqueue_workspace_test_job(), threading.Event()
    t = threading.Thread(target=worker_loop.run_forever, args=(stop,), daemon=True)
    t.start()
    try:
        assert wait_for(lambda: queue.get_job(job_id)["state"] == "done")
    finally:
        stop.set()
        t.join(5)
    assert not t.is_alive()


# ---- failure injection --------------------------------------------------------------------------

@pytest.mark.parametrize("failure", [subprocess.TimeoutExpired("ffprobe", 900), FileNotFoundError("ffprobe")])
def test_tool_outage_is_retried_then_fails_cleanly_not_as_a_bad_file(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(settings, "upload_dir", tmp_path / "uploads")
    settings.upload_dir.mkdir()
    (settings.upload_dir / "tok").write_bytes(b"whatever")

    def broken(path):
        raise failure

    monkeypatch.setattr(audio.ff, "probe", broken)
    job_id = queue.enqueue({"upload_id": "tok"})
    for _ in range(3):
        run_job(queue.claim(), STAGES[:3])
        assert queue.get_job(job_id)["state"] in ("running", "failed")
        expire_lease(job_id)
    assert queue.claim() is None
    job = queue.get_job(job_id)
    assert job["state"] == "failed" and job["error_code"] == "internal_error"  # not "unsupported_media"
    assert job["attempts"] == 3 and job["next_step"]


def test_upload_lost_before_processing_fails_with_a_typed_error(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "upload_dir", tmp_path / "uploads")
    job_id = queue.enqueue({"upload_id": "vanished"})  # e.g. the free instance restarted and lost its disk
    run_job(queue.claim(), STAGES[:3])
    job = queue.get_job(job_id)
    assert job["state"] == "failed" and job["error_code"] == "unsupported_media" and job["next_step"]


def test_a_provider_that_recovers_is_used_again_after_the_breaker_cools_down(monkeypatch):
    monkeypatch.setattr(settings, "breaker_failures", 1)
    monkeypatch.setattr(settings, "breaker_seconds", 0)  # opens, and is immediately allowed to retry
    state = {"up": False}

    def flaky(s, u, sc):
        if not state["up"]:
            raise llm.ProviderError("down")
        return '{"x": "ok"}'

    from pydantic import BaseModel

    class Out(BaseModel):
        x: str

    r = Router(chain=lambda task="brief": [("a", flaky), ("b", lambda s, u, sc: '{"x": "b"}')])
    assert r.complete(Out, "", "").x == "b"
    state["up"] = True
    assert r.complete(Out, "", "").x == "ok"
