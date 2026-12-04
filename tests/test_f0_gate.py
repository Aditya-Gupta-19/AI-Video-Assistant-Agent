"""F0 gate: restart-safe runner, exclusive claiming, temp dir cleanup, typed failures, API."""
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient

from app.db import queue
from app.errors import ErrorCode, PipelineError
from app.main import app
from app.worker.runner import run_job
from tests.conftest import expire_lease


def test_resume_skips_finished_stages():
    calls: list[str] = []
    crash = {"on": True}

    def ok(name):
        def fn(ctx):
            calls.append(name)
            return {"n": name}
        return fn

    def flaky(ctx):
        calls.append("b")
        if crash["on"]:
            raise RuntimeError("worker died")
        return {}

    stages = [("a", ok("a")), ("b", flaky), ("c", ok("c"))]
    job_id = queue.enqueue({})

    run_job(queue.claim(), stages)  # a saved, b crashes, job stays 'running'
    assert queue.get_job(job_id)["state"] == "running"
    assert queue.claim() is None  # lease still held: nobody else may take it

    expire_lease(job_id)
    crash["on"] = False
    run_job(queue.claim(), stages)  # restart: resumes at b

    assert calls == ["a", "b", "b", "c"]  # 'a' not re-run
    assert queue.get_job(job_id)["state"] == "done"


def test_concurrent_claims_never_overlap():
    ids = {queue.enqueue({}) for _ in range(30)}
    with ThreadPoolExecutor(8) as ex:
        claimed = list(ex.map(lambda _: queue.claim(), range(40)))
    got = [j["id"] for j in claimed if j]
    assert len(got) == 30 and len(set(got)) == 30 and set(got) == ids


def test_workdir_removed_on_success_and_failure():
    seen = []

    def ok(ctx):
        assert ctx.workdir.exists()
        seen.append(ctx.workdir)
        return {}

    def bad(ctx):
        seen.append(ctx.workdir)
        raise PipelineError(ErrorCode.NO_AUDIO)

    queue.enqueue({})
    run_job(queue.claim(), [("a", ok)])
    queue.enqueue({})
    run_job(queue.claim(), [("a", bad)])
    assert len(seen) == 2 and not any(p.exists() for p in seen)


def test_typed_error_fails_job_with_message_and_next_step():
    def bad(ctx):
        raise PipelineError(ErrorCode.NOT_ENGLISH)

    job_id = queue.enqueue({})
    run_job(queue.claim(), [("a", bad)])
    job = queue.get_job(job_id)
    assert job["state"] == "failed" and job["error_code"] == "not_english"
    assert job["error_message"] and job["next_step"]


def test_job_failed_after_max_attempts():
    def boom(ctx):
        raise RuntimeError("always")

    job_id = queue.enqueue({})
    for _ in range(3):
        run_job(queue.claim(), [("a", boom)])
        expire_lease(job_id)
    assert queue.claim() is None
    assert queue.get_job(job_id)["state"] == "failed"


def test_partial_flag_gives_done_partial():
    def fn(ctx):
        ctx.partial = True
        return {}

    job_id = queue.enqueue({})
    run_job(queue.claim(), [("a", fn)])
    assert queue.get_job(job_id)["state"] == "done_partial"


def test_api_create_and_read_job():
    with TestClient(app) as c:
        assert c.get("/health").json() == {"status": "ok"}
        r = c.post("/jobs", json={})
        assert r.status_code == 202
        job_id = r.json()["job_id"]
        body = c.get(f"/jobs/{job_id}").json()
        assert body["state"] == "queued" and body["stages_done"] == []
        assert c.get("/jobs/nope").status_code == 404


# ---- Stop ------------------------------------------------------------------------------------------

def test_cancel_stops_a_waiting_job_once_and_nothing_overwrites_it():
    job_id = queue.enqueue({})
    assert queue.cancel(job_id) is True and queue.cancel(job_id) is False  # the second press finds nothing to stop
    queue.finish(job_id)  # a worker finishing late must not turn a stopped job into a finished one
    queue.fail(job_id, "internal_error", "x", "y")
    job = queue.get_job(job_id)
    assert job["state"] == "failed" and job["error_code"] == "cancelled" and queue.is_cancelled(job_id)


def test_a_job_stopped_while_a_stage_runs_starts_no_further_stage():
    calls: list[str] = []
    job_id = queue.enqueue({})

    def first(ctx):
        calls.append("a")
        queue.cancel(job_id)  # the user presses Stop while this stage is working
        return {}

    def second(ctx):
        calls.append("b")
        return {}

    run_job(queue.claim(), [("a", first), ("b", second)])
    assert calls == ["a"] and queue.get_job(job_id)["error_code"] == "cancelled"


def test_cancel_endpoint():
    with TestClient(app) as c:
        job_id = c.post("/jobs", json={}).json()["job_id"]
        assert c.post(f"/jobs/{job_id}/cancel").json() == {"stopped": True}
        assert c.post(f"/jobs/{job_id}/cancel").json() == {"stopped": False}
        err = c.get(f"/jobs/{job_id}").json()["error"]
        assert err["code"] == "cancelled" and "stopped" in err["message"]
        assert c.post("/jobs/nope/cancel").status_code == 404


# ---- ready before done ------------------------------------------------------------------------------

def test_result_is_usable_after_verify_while_the_report_is_still_being_built():
    seen = {}

    def report(ctx):  # runs after "verify": the page may already show the summary and take questions
        with TestClient(app) as c:
            seen["job"] = c.get(f"/jobs/{ctx.job['id']}").json()
            seen["result"] = c.get(f"/jobs/{ctx.job['id']}/result").status_code
            seen["report"] = c.get(f"/jobs/{ctx.job['id']}/report/pdf").status_code
        return {}

    def before(ctx):
        with TestClient(app) as c:
            seen["early"] = (c.get(f"/jobs/{ctx.job['id']}").json()["ready"],
                             c.get(f"/jobs/{ctx.job['id']}/result").status_code)
        return {"warnings": ["heads up"]}

    queue.enqueue({})
    run_job(queue.claim(), [("verify", before), ("report", report)])
    assert seen["early"] == (False, 409)
    assert seen["job"]["state"] == "running" and seen["job"]["ready"] and seen["job"]["warnings"] == ["heads up"]
    assert seen["result"] == 200 and seen["report"] == 404  # summary yes, file not yet
