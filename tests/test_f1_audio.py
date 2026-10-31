"""F1 gate: audio handling on deliberately bad files, chunk planning, restart resume, upload API."""
import itertools
import secrets
import shutil

import pytest
from fastapi.testclient import TestClient

from app.audio.stages import plan_chunks
from app.config import settings
from app.db import queue
from app.main import app
from app.worker.runner import STAGES, run_job
from tests import media
from tests.conftest import expire_lease

pytestmark = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
                                reason="ffmpeg/ffprobe not on PATH")


def submit(path) -> str:
    """Put a file where the upload endpoint would, and enqueue a job for it."""
    settings.upload_dir.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(8)
    shutil.copy(path, settings.upload_dir / token)
    return queue.enqueue({"upload_id": token})


AUDIO = STAGES[:5]  # F1 covers intake..chunk; later stages have their own gate tests


def run(path, stages=AUDIO) -> dict:
    job_id = submit(path)
    run_job(queue.claim(), stages)
    return queue.get_job(job_id)


def result(job: dict, stage: str) -> dict:
    return queue.get_result(job["id"], stage)


@pytest.fixture(autouse=True)
def _uploads(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "upload_dir", tmp_path / "uploads")


def test_clean_file_runs_all_five_stages_and_cleans_up(tmp_path):
    job = run(media.tone(tmp_path / "a.wav"))
    assert job["state"] == "done"
    assert queue.finished_stages(job["id"]) == {"intake", "fetch", "probe", "normalize", "chunk"}
    assert result(job, "chunk")["chunks"] == [{"index": 0, "start": 0.0, "end": pytest.approx(8, abs=0.1)}]
    assert not list(settings.upload_dir.iterdir())  # upload deleted once the job is terminal


@pytest.mark.parametrize("make, name, code", [
    (media.video_without_audio, "v.mp4", "no_audio"),
    (media.silent, "s.wav", "no_speech"),
    (media.not_media, "fake.mp4", "unsupported_media"),
])
def test_unusable_input_fails_early_with_typed_error(tmp_path, make, name, code):
    job = run(make(tmp_path / name))
    assert job["state"] == "failed" and job["error_code"] == code
    assert job["error_message"] and job["next_step"]
    assert "chunk" not in queue.finished_stages(job["id"])


def test_too_long_is_rejected_at_probe(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "max_duration_minutes", 0)
    job = run(media.tone(tmp_path / "a.wav"))
    assert job["error_code"] == "too_long" and queue.finished_stages(job["id"]) == {"intake", "fetch"}


@pytest.mark.parametrize("make", [
    media.stereo_cancelling,  # averaging would give silence
    media.stereo_one_side_silent,
    media.surround_centre_only,
])
def test_channel_trouble_still_yields_audible_audio(tmp_path, make):
    job = run(make(tmp_path / "c.wav"))
    assert job["state"] == "done"
    assert result(job, "probe")["pan"] is not None


def test_cancelling_channels_are_reported(tmp_path):
    job = run(media.stereo_cancelling(tmp_path / "c.wav"))
    assert any("cancel" in w for w in result(job, "probe")["warnings"])


def test_english_track_is_chosen_and_user_is_told(tmp_path):
    job = run(media.two_tracks_spanish_silent_english_tone(tmp_path / "t.mka"))
    assert job["state"] == "done"  # the silent Spanish track would have failed with no_speech
    probe = result(job, "probe")
    assert probe["audio_index"] == 1 and "track 2 of 2" in probe["warnings"][0]


def test_low_sample_rate_is_flagged(tmp_path):
    job = run(media.narrowband(tmp_path / "n.wav"))
    assert job["state"] == "done"
    assert any("8000 Hz" in w for w in result(job, "probe")["warnings"])


def test_truncated_file_is_processed_with_warning(tmp_path):
    job = run(media.truncated(tmp_path / "t.mp3"))
    assert job["state"] == "done"
    assert any("truncated" in w for w in result(job, "normalize")["warnings"])


def test_chunks_cut_at_silence_with_overlap(tmp_path):
    job = run(media.gapped_tone(tmp_path / "long.wav"))
    chunks = result(job, "chunk")["chunks"]
    assert len(chunks) == 3
    for c, nxt in itertools.pairwise(chunks):
        assert nxt["start"] % 100 == pytest.approx(98, abs=1.5)  # middle of a 96-100 s silence
        assert c["end"] - nxt["start"] == pytest.approx(settings.chunk_overlap_seconds, abs=0.01)
    assert chunks[-1]["end"] == pytest.approx(1500, abs=0.5)
    assert all(c["end"] - c["start"] < 700 for c in chunks)  # 700 s * 32 KB/s = 22 MB < Groq's 25 MB


def test_plan_chunks_hard_cuts_when_no_silence():
    plan = plan_chunks(1500, [], 600, 3)
    assert [c["start"] for c in plan] == [0.0, 600.0, 1200.0] and plan[-1]["end"] == 1500


def test_plan_chunks_short_file_is_one_chunk():
    assert len(plan_chunks(650, [], 600, 3)) == 1  # 650 <= 600 + window: no tiny trailing chunk


def test_resume_after_crash_rebuilds_wav(tmp_path):
    crashed = {"once": True}

    def crash_once(ctx):
        if crashed["once"]:
            crashed["once"] = False
            raise RuntimeError("worker died")  # the run ends, so the workdir (and audio.wav) is wiped
        return {}

    stages = [*STAGES[:4], ("crash", crash_once), STAGES[4]]
    job_id = submit(media.tone(tmp_path / "a.wav"))
    run_job(queue.claim(), stages)
    assert queue.get_job(job_id)["state"] == "running"
    expire_lease(job_id)
    run_job(queue.claim(), stages)
    job = queue.get_job(job_id)
    assert job["state"] == "done" and result(job, "chunk")["chunks"]


def test_upload_api_end_to_end(tmp_path):
    data = media.tone(tmp_path / "a.wav").read_bytes()
    with TestClient(app) as c:
        job_id = c.post("/jobs/upload", content=data).json()["job_id"]
        run_job(queue.claim(), AUDIO)
        body = c.get(f"/jobs/{job_id}").json()
    assert body["state"] == "done" and "chunk" in body["stages_done"]
    assert queue.get_job(job_id)["content_hash"]


def test_upload_over_limit_is_413_and_leaves_no_file(monkeypatch):
    monkeypatch.setattr(settings, "max_upload_mb", 0)
    with TestClient(app) as c:
        r = c.post("/jobs/upload", content=b"x" * 10)
        assert r.status_code == 413 and r.json()["detail"]["code"] == "too_large"
    assert not settings.upload_dir.exists() or not list(settings.upload_dir.iterdir())
