"""F6 gate: URL safety (SSRF), direct downloads with per-hop checks, yt-dlp paths, job integration."""
import shutil
from typing import ClassVar

import httpx
import pytest
from fastapi.testclient import TestClient

from app.audio import stages as audio
from app.config import settings
from app.db import queue
from app.errors import ErrorCode, PipelineError
from app.ingest import fetch as F
from app.ingest import urlsafe
from app.main import app
from app.worker.runner import STAGES, run_job
from tests import media
from tests.conftest import expire_lease

AUDIO = STAGES[:5]
PUBLIC = "93.184.216.34"
needs_ffmpeg = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="no ffmpeg")


@pytest.fixture(autouse=True)
def _dns(tmp_path, monkeypatch):
    """Fake DNS so tests are offline and deterministic; IP literals resolve to themselves."""
    names = {"good.test": [PUBLIC], "mixed.test": [PUBLIC, "10.0.0.1"], "rebind.test": ["127.0.0.1"],
             "meta.test": ["169.254.169.254"], "v6.test": ["::1"]}
    real = urlsafe._resolve
    monkeypatch.setattr(urlsafe, "_resolve", lambda host: names[host] if host in names else real(host))
    monkeypatch.setattr(settings, "upload_dir", tmp_path / "uploads")
    settings.upload_dir.mkdir()


# ---- URL safety ---------------------------------------------------------------------------------

@pytest.mark.parametrize("url", [
    "http://localhost/x", "http://LOCALHOST./x", "http://127.0.0.1/x", "http://127.1/", "http://2130706433/",
    "http://0x7f000001/", "http://0177.0.0.1/", "http://10.0.0.5/", "http://192.168.1.1/", "http://172.16.0.1/",
    "http://169.254.169.254/latest/meta-data/", "http://metadata.google.internal/", "http://[::1]/",
    "http://[::ffff:127.0.0.1]/", "http://[fe80::1]/", "http://0.0.0.0/", "http://100.64.0.1/", "http://224.0.0.1/",
    "http://printer.local/", "http://rebind.test/", "http://meta.test/", "http://v6.test/", "http://mixed.test/",
    "file:///etc/passwd", "ftp://good.test/x", "gopher://good.test/", "javascript:alert(1)", "//good.test/x",
    "http://user:pw@good.test/", "http://good.test:22/", "http://good.test:6379/", "http://good.test:8080/",
    "http://good .test/", "http://good.test/a\nb", "", "http://", "http://nonexistent.invalid/", "https://" + "a" * 2100,
])
def test_unsafe_links_are_refused(url):
    with pytest.raises(PipelineError) as e:
        urlsafe.check_url(url)
    assert e.value.code is ErrorCode.LINK_BLOCKED


@pytest.mark.parametrize("url", ["http://good.test/v.mp4", "https://good.test:443/watch?v=1", f"http://{PUBLIC}/a.mp3",
                                 "https://good.test/"])
def test_public_links_are_allowed(url):
    assert urlsafe.check_url(url) == url


# ---- direct downloads ---------------------------------------------------------------------------

def client_for(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def media_response(body=b"x" * 1000, kind="audio/mpeg", **headers):
    return httpx.Response(200, content=body, headers={"content-type": kind, **headers})


def test_direct_media_is_saved_with_a_readable_title(tmp_path):
    dest = tmp_path / "f"
    out = F.fetch_url("http://good.test/files/team_meeting-notes.mp3", dest, 10_000, 120,
                      client_for(lambda r: media_response()))
    assert dest.read_bytes() == b"x" * 1000 and out["title"] == "team meeting notes" and out["bytes"] == 1000


def test_redirect_into_the_internal_network_is_blocked_before_it_is_requested(tmp_path):
    seen = []

    def handler(req):
        seen.append(str(req.url))
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})

    with pytest.raises(PipelineError) as e:
        F.fetch_url("http://good.test/start", tmp_path / "f", 10_000, 120, client_for(handler))
    assert e.value.code is ErrorCode.LINK_BLOCKED and seen == ["http://good.test/start"]


def test_relative_redirect_to_public_host_is_followed(tmp_path):
    def handler(req):
        return (httpx.Response(301, headers={"location": "/real.mp3"}) if req.url.path == "/start"
                else media_response())

    out = F.fetch_url("http://good.test/start", tmp_path / "f", 10_000, 120, client_for(handler))
    assert out["bytes"] == 1000


def test_redirect_loop_is_cut_off(tmp_path):
    with pytest.raises(PipelineError) as e:
        F.fetch_url("http://good.test/a", tmp_path / "f", 10_000, 120,
                    client_for(lambda r: httpx.Response(302, headers={"location": "/a"})))
    assert "redirects" in e.value.detail


def test_page_is_handed_to_ytdlp_not_downloaded(tmp_path, monkeypatch):
    monkeypatch.setattr(F, "_fetch_ytdlp", lambda *a: {"title": "from ytdlp", "description": "", "bytes": 1})

    def html(r):
        return httpx.Response(200, text="<html>", headers={"content-type": "text/html"})

    out = F.fetch_url("http://good.test/watch", tmp_path / "f", 10_000, 120, client_for(html))
    assert out["title"] == "from ytdlp" and not (tmp_path / "f").exists()


@pytest.mark.parametrize("headers, body", [({"content-length": "99999"}, b"x" * 10), ({}, b"x" * 5000)])
def test_oversize_downloads_are_stopped_and_leave_no_file(tmp_path, headers, body):
    with pytest.raises(PipelineError) as e:
        F.fetch_url("http://good.test/a.mp3", tmp_path / "f", 1000, 120,
                    client_for(lambda r: media_response(body, **headers)))
    assert e.value.code is ErrorCode.TOO_LARGE and not (tmp_path / "f").exists()


def test_network_failure_is_a_typed_error(tmp_path):
    def boom(req):
        raise httpx.ConnectError("refused")

    with pytest.raises(PipelineError) as e:
        F.fetch_url("http://good.test/a.mp3", tmp_path / "f", 1000, 120, client_for(boom))
    assert e.value.code is ErrorCode.LINK_BLOCKED


# ---- yt-dlp -------------------------------------------------------------------------------------

class FakeYDL:
    info: ClassVar[dict] = {"title": "Talk", "description": "d" * 500, "duration": 600}
    fail = None
    opts = None

    def __init__(self, opts):
        FakeYDL.opts = opts
        self.dest = opts["outtmpl"]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, url, download=False):
        return self.info

    def download(self, urls):
        if self.fail:
            raise self.fail
        with open(self.dest + ".webm", "wb") as f:  # yt-dlp often appends an extension
            f.write(b"audio")


@pytest.fixture
def ydl(monkeypatch):
    import yt_dlp
    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    monkeypatch.setattr(FakeYDL, "info", dict(FakeYDL.info))
    monkeypatch.setattr(FakeYDL, "fail", None)
    return FakeYDL


def test_ytdlp_success_normalises_filename_and_truncates_description(tmp_path, ydl):
    out = F._fetch_ytdlp("https://www.youtube.com/watch?v=1", tmp_path / "f", 10_000, 120)
    assert (tmp_path / "f").read_bytes() == b"audio" and out["title"] == "Talk" and len(out["description"]) == 300


def test_ytdlp_is_not_allowed_to_scrape_arbitrary_pages(tmp_path, ydl):
    F._fetch_ytdlp("https://www.youtube.com/watch?v=1", tmp_path / "f", 10_000, 120)
    assert "-generic" in ydl.opts["allowed_extractors"] and ydl.opts["noplaylist"]
    assert ydl.opts["max_filesize"] == 10_000


@pytest.mark.parametrize("change, code", [({"duration": 99999}, ErrorCode.TOO_LONG),
                                          ({"is_live": True}, ErrorCode.LINK_BLOCKED)])
def test_ytdlp_rejects_long_and_live(tmp_path, ydl, change, code):
    ydl.info.update(change)
    with pytest.raises(PipelineError) as e:
        F._fetch_ytdlp("https://www.youtube.com/watch?v=1", tmp_path / "f", 10_000, 120)
    assert e.value.code is code


def test_youtube_bot_check_becomes_link_blocked_with_the_upload_advice(tmp_path, ydl):
    from yt_dlp.utils import DownloadError
    ydl.fail = DownloadError("Sign in to confirm you are not a bot")
    with pytest.raises(PipelineError) as e:
        F._fetch_ytdlp("https://www.youtube.com/watch?v=1", tmp_path / "f", 10_000, 120)
    assert e.value.code is ErrorCode.LINK_BLOCKED and "upload" in e.value.next_step.lower()


# ---- inside a job -------------------------------------------------------------------------------

@pytest.fixture
def fake_download(tmp_path, monkeypatch):
    calls = []
    clip = media.tone(tmp_path / "clip.wav")

    def fake(url, dest, limit, minutes, client=None):
        calls.append(url)
        shutil.copy(clip, dest)
        return {"title": "Quarterly review", "description": "", "bytes": dest.stat().st_size}

    monkeypatch.setattr(audio, "fetch_url", fake)
    return calls


@needs_ffmpeg
def test_link_job_runs_and_the_download_is_deleted_afterwards(fake_download):
    job_id = queue.enqueue({"url": "http://good.test/talk.mp3"})
    run_job(queue.claim(), AUDIO)
    assert queue.get_job(job_id)["state"] == "done" and fake_download == ["http://good.test/talk.mp3"]
    assert queue.get_result(job_id, "probe")["title"] == "Quarterly review"  # seeds Whisper
    assert not list(settings.upload_dir.iterdir())


@needs_ffmpeg
def test_link_is_downloaded_again_if_a_restart_wiped_the_disk(fake_download):
    crashed = []

    def crash_once(ctx):
        if not crashed:
            crashed.append(1)
            raise RuntimeError("worker died")
        return {}

    stages = [*AUDIO[:3], ("crash", crash_once), *AUDIO[3:]]
    job_id = queue.enqueue({"url": "http://good.test/talk.mp3"})
    run_job(queue.claim(), stages)
    for f in settings.upload_dir.iterdir():  # the free instance loses its disk on restart
        f.unlink()
    expire_lease(job_id)
    run_job(queue.claim(), stages)
    assert queue.get_job(job_id)["state"] == "done" and len(fake_download) == 2


def test_unsafe_link_fails_at_intake_and_nothing_is_fetched(fake_download):
    job_id = queue.enqueue({"url": "http://127.0.0.1/a.mp3"})
    run_job(queue.claim(), AUDIO)
    job = queue.get_job(job_id)
    assert job["state"] == "failed" and job["error_code"] == "link_blocked" and fake_download == []


def test_api_rejects_unsafe_link_immediately_with_typed_error():
    with TestClient(app) as c:
        r = c.post("/jobs", json={"url": "http://169.254.169.254/latest/meta-data/"})
        assert r.status_code == 400 and r.json()["detail"]["code"] == "link_blocked"
        assert r.json()["detail"]["next_step"]
        assert c.post("/jobs", json={"url": "http://good.test/a.mp3"}).status_code == 202


def test_same_link_twice_reuses_the_finished_job():
    with TestClient(app) as c:
        first = c.post("/jobs", json={"url": "http://good.test/a.mp3"}).json()["job_id"]
        assert "cached" not in c.post("/jobs", json={"url": "http://good.test/b.mp3"}).json()
        queue.finish(first)
        assert c.post("/jobs", json={"url": "http://good.test/a.mp3"}).json() == {"job_id": first, "cached": True}
