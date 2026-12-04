"""F7 gate: rate limits and caps, dedupe, private mode, retention, CORS, in-process worker, failure injection."""
import os
import subprocess
import threading
import time

import pytest
from fastapi.testclient import TestClient

from app.audio import stages as audio
from app.config import settings
from app.db import queue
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


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "upload_dir", tmp_path / "uploads")
    with TestClient(app) as c:
        yield c


def post_job(c, **headers):
    return c.post("/jobs", json={}, headers=headers)


# ---- rate limits and caps -----------------------------------------------------------------------

def test_per_ip_hourly_limit_returns_typed_429_with_retry_after(client, monkeypatch):
    monkeypatch.setattr(settings, "jobs_per_ip_hour", 3)
    monkeypatch.setattr(settings, "max_active_per_client", 99)
    assert [post_job(client).status_code for _ in range(3)] == [202, 202, 202]
    r = post_job(client)
    assert r.status_code == 429 and r.headers["retry-after"] and r.json()["detail"]["code"] == "rate_limited"
    assert r.json()["detail"]["next_step"] and "hour" in r.json()["detail"]["reason"]


def test_forwarded_header_is_ignored_unless_the_proxy_is_trusted(client, monkeypatch):
    monkeypatch.setattr(settings, "jobs_per_ip_hour", 1)
    monkeypatch.setattr(settings, "max_active_per_client", 99)
    monkeypatch.setattr(settings, "trust_proxy", False)
    assert post_job(client, **{"X-Forwarded-For": "1.1.1.1"}).status_code == 202
    assert post_job(client, **{"X-Forwarded-For": "2.2.2.2"}).status_code == 429  # spoofing buys nothing


def test_trusted_proxy_uses_the_last_forwarded_address_not_the_spoofable_first(client, monkeypatch):
    monkeypatch.setattr(settings, "jobs_per_ip_hour", 1)
    monkeypatch.setattr(settings, "max_active_per_client", 99)
    monkeypatch.setattr(settings, "trust_proxy", True)
    assert post_job(client, **{"X-Forwarded-For": "9.9.9.9, 3.3.3.3"}).status_code == 202
    assert post_job(client, **{"X-Forwarded-For": "8.8.8.8, 3.3.3.3"}).status_code == 429  # same real client
    assert post_job(client, **{"X-Forwarded-For": "9.9.9.9, 4.4.4.4"}).status_code == 202  # different real client


def test_concurrent_job_cap_per_client_frees_up_when_a_job_finishes(client, monkeypatch):
    monkeypatch.setattr(settings, "max_active_per_client", 2)
    ids = [post_job(client).json()["job_id"] for _ in range(2)]
    r = post_job(client)
    assert r.status_code == 429 and "in progress" in r.json()["detail"]["reason"]
    queue.finish(ids[0])
    assert post_job(client).status_code == 202


def test_global_queue_cap(client, monkeypatch):
    monkeypatch.setattr(settings, "max_queue", 2)
    queue.enqueue({})
    queue.enqueue({})
    r = post_job(client)
    assert r.status_code == 429 and "busy" in r.json()["detail"]["reason"]


def test_daily_budget(client, monkeypatch):
    monkeypatch.setattr(settings, "daily_job_budget", 2)
    monkeypatch.setattr(settings, "max_queue", 99)
    for _ in range(2):
        queue.finish(queue.enqueue({}))
    r = post_job(client)
    assert r.status_code == 429 and "daily" in r.json()["detail"]["reason"]


def test_question_rate_limit(client, monkeypatch):
    from app.qa import stages as qa
    monkeypatch.setattr(settings, "asks_per_ip_hour", 2)
    monkeypatch.setattr(qa, "answer", lambda job_id, q: {"answer": "x", "supported": True, "sources": []})
    job_id = queue.enqueue({})
    queue.finish(job_id)
    codes = [client.post(f"/jobs/{job_id}/ask", json={"question": "what is this"}).status_code for _ in range(3)]
    assert codes == [200, 200, 429]


# ---- upload edge cases and dedupe ---------------------------------------------------------------

def test_streamed_upload_over_the_limit_is_cut_off_and_leaves_no_file(client, monkeypatch):
    monkeypatch.setattr(settings, "max_upload_mb", 0)

    def chunks():  # no Content-Length: the size can only be enforced while streaming
        yield b"x" * 1000
        yield b"x" * 1000

    r = client.post("/jobs/upload", content=chunks())
    assert r.status_code == 413 and r.json()["detail"]["code"] == "too_large"
    assert not list(settings.upload_dir.iterdir())


def test_empty_upload_is_rejected_cleanly(client):
    r = client.post("/jobs/upload", content=b"")
    assert r.status_code == 400 and not list(settings.upload_dir.iterdir())


def test_same_file_twice_reuses_the_finished_job(client, monkeypatch):
    monkeypatch.setattr(settings, "max_active_per_client", 99)
    first = client.post("/jobs/upload", content=b"same bytes" * 50).json()["job_id"]
    queue.finish(first)
    again = client.post("/jobs/upload", content=b"same bytes" * 50).json()
    assert again == {"job_id": first, "cached": True}
    assert len(list(settings.upload_dir.iterdir())) == 1  # the duplicate upload was discarded


@pytest.mark.parametrize("setup", ["still_queued", "failed", "expired"])
def test_dedupe_only_applies_to_usable_finished_jobs(client, monkeypatch, setup):
    monkeypatch.setattr(settings, "max_active_per_client", 99)
    first = client.post("/jobs/upload", content=b"another file" * 50).json()["job_id"]
    if setup == "failed":
        queue.fail(first, "no_audio", "m", "n")
    elif setup == "expired":
        queue.finish(first)
        with get_pool().connection() as conn:
            conn.execute("UPDATE jobs SET expires_at = now() - interval '1 hour' WHERE id=%s", (first,))
    second = client.post("/jobs/upload", content=b"another file" * 50).json()
    assert second["job_id"] != first and "cached" not in second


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


def test_private_flag_is_stored_from_both_entry_points(client, monkeypatch):
    monkeypatch.setattr(settings, "max_active_per_client", 99)
    a = client.post("/jobs/upload?private=true", content=b"private bytes" * 20).json()["job_id"]
    b = client.post("/jobs", json={"private": True}).json()["job_id"]
    c = client.post("/jobs/upload", content=b"public bytes" * 20).json()["job_id"]
    assert [queue.get_job(j)["params"]["private"] for j in (a, b, c)] == [True, True, False]


def test_questions_about_a_private_video_stay_local(client, monkeypatch):
    from app.qa import stages as qa
    seen = []
    monkeypatch.setattr(qa, "answer", lambda job_id, q: seen.append(private_var.get()) or
                        {"answer": "x", "supported": True, "sources": []})
    private_job, public_job = queue.enqueue({"private": True}), queue.enqueue({})
    for j in (private_job, public_job):
        queue.finish(j)
        client.post(f"/jobs/{j}/ask", json={"question": "anything at all"})
    assert seen == [True, False]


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

def test_cors_allows_only_the_streamlit_origin(client):
    ask = {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type"}
    ok = client.options("/jobs", headers={"Origin": "http://localhost:8501", **ask})
    bad = client.options("/jobs", headers={"Origin": "https://evil.example", **ask})
    assert ok.headers.get("access-control-allow-origin") == "http://localhost:8501"
    assert "access-control-allow-origin" not in bad.headers


def test_stats_shows_queue_and_counters(client):
    from app.obs.metrics import counters
    counters["stt.local.ok"] += 1
    queue.enqueue({})
    body = client.get("/stats").json()
    assert body["jobs"] == {"queued": 1} and body["counters"]["stt.local.ok"] >= 1


def wait_for(cond, seconds=8.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def test_api_process_runs_the_worker_when_asked(monkeypatch):
    monkeypatch.setattr(settings, "run_worker", True)
    monkeypatch.setattr(settings, "poll_seconds", 0.05)
    monkeypatch.setattr(worker_loop, "run_job", lambda job: queue.finish(job["id"]))
    job_id = queue.enqueue({})
    with TestClient(app):
        assert wait_for(lambda: queue.get_job(job_id)["state"] == "done")


def test_worker_loop_survives_a_failing_iteration(monkeypatch):
    monkeypatch.setattr(settings, "poll_seconds", 0.05)
    real_claim, boom = queue.claim, {"left": 2}

    def flaky_claim():
        if boom["left"]:
            boom["left"] -= 1
            raise RuntimeError("database hiccup")
        return real_claim()

    monkeypatch.setattr(worker_loop.queue, "claim", flaky_claim)
    monkeypatch.setattr(worker_loop, "run_job", lambda job: queue.finish(job["id"]))
    job_id, stop = queue.enqueue({}), threading.Event()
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
