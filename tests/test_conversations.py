"""Run without the legacy DB fixture: pytest --noconftest tests/test_conversations.py."""

import base64
import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from statistics import median, quantiles
from time import perf_counter
from types import SimpleNamespace
from uuid import uuid4

import httpx
import jwt
import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from docx import Document
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pptx import Presentation
from psycopg import sql
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app.api import (
    auth,
    conversations,
    learning,
    link_imports,
    operations,
    recording_uploads,
    recordings,
    workspace_chat,
)
from app.api import conversation_events as event_api
from app.db import (
    caption_sources,
    chat_turns,
    conversation_events,
    media_usage,
    migrate,
    queue,
    recording_sources,
)
from app.db import conversations as store
from app.db import recording_uploads as upload_store
from app.ingest import captions, object_store, workspace_links
from app.llm.router import AllProvidersDown
from app.report import topics
from app.worker import recording, runner

ISSUER = "https://clerk.example.test"
ORIGIN = "https://video.example.test"


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def client(monkeypatch, signing_key):
    monkeypatch.setattr(auth.settings, "clerk_issuer", ISSUER)
    monkeypatch.setattr(auth.settings, "clerk_authorized_parties", [ORIGIN])
    monkeypatch.setattr(auth.settings, "clerk_audience", "")
    key_client = SimpleNamespace(
        get_signing_key_from_jwt=lambda token: SimpleNamespace(key=signing_key.public_key())
    )
    monkeypatch.setattr(auth, "signing_keys", lambda issuer: key_client)
    app = FastAPI()
    app.include_router(conversations.router)
    app.include_router(recordings.router)
    app.include_router(event_api.router)
    app.include_router(recording_uploads.router)
    app.include_router(link_imports.router)
    app.include_router(workspace_chat.router)
    app.include_router(learning.router)
    app.include_router(operations.router)
    with TestClient(app) as api:
        yield api


@pytest.fixture
def token(signing_key):
    def make(subject="user_owner", **overrides):
        now = datetime.now(UTC)
        claims = {
            "iss": ISSUER, "azp": ORIGIN, "sub": subject, "sid": "sess_test",
            "exp": now + timedelta(minutes=1), "iat": now, "nbf": now,
        }
        return {"Authorization": "Bearer " + jwt.encode(
            claims | overrides, signing_key, algorithm="RS256", headers={"kid": "local-test"}
        )}

    return make


@pytest.mark.parametrize("failure", ["missing", "issuer", "origin", "session", "expired", "signature"])
def test_rejects_untrusted_sessions(client, token, failure):
    headers = {
        "missing": {},
        "issuer": token(iss="https://foreign.example.test"),
        "origin": token(azp="https://foreign.example.test"),
        "session": token(sts="pending"),
        "expired": token(exp=datetime.now(UTC) - timedelta(seconds=2)),
        "signature": {"Authorization": token()["Authorization"] + "A"},
    }[failure]
    assert client.get("/v1/conversations", headers=headers).status_code == 401


def test_valid_session_scopes_route_to_subject(client, token, monkeypatch):
    calls = []
    monkeypatch.setattr(store, "list_for_owner", lambda *args: calls.append(args) or [])
    result = client.get("/v1/conversations?offset=25", headers=token())
    assert result.status_code == 200 and result.json() == []
    assert calls == [("user_owner", 25, 25)]


@pytest.fixture
def isolated_schema(monkeypatch):
    dsn = os.environ.get("VIDEO_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set VIDEO_TEST_DATABASE_URL to a disposable PostgreSQL server.")
    schema = f"test_conversations_{uuid4().hex}"
    table = sql.Identifier(schema)
    migrations = Path(__file__).resolve().parents[1] / "migrations"
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(table))
        try:
            with ConnectionPool(
                dsn, min_size=1, max_size=2, open=False,
                kwargs={"row_factory": dict_row, "options": f"-c search_path={schema}"},
            ) as pool:
                with pool.connection() as conn:
                    for file in (
                        "001_jobs.sql", "004_client.sql", "005_ready.sql", "006_conversations.sql",
                        "007_caption_sources.sql", "008_recording_sources.sql",
                        "009_conversation_event_stream.sql",
                        "010_recording_uploads.sql", "011_link_imports.sql", "012_chat_turns.sql",
                        "013_learning_sessions.sql", "014_retention_notices.sql",
                        "015_workspace_media_usage.sql",
                        "016_chat_coverage.sql",
                    ):
                        conn.execute((migrations / file).read_text(encoding="utf-8"))
                monkeypatch.setattr(store, "get_pool", lambda: pool)
                monkeypatch.setattr(caption_sources, "get_pool", lambda: pool)
                monkeypatch.setattr(recording_sources, "get_pool", lambda: pool)
                monkeypatch.setattr(queue, "get_pool", lambda: pool)
                monkeypatch.setattr(conversation_events, "get_pool", lambda: pool)
                monkeypatch.setattr(chat_turns, "get_pool", lambda: pool)
                monkeypatch.setattr(media_usage, "get_pool", lambda: pool)
                monkeypatch.setattr(upload_store, "get_pool", lambda: pool)
                yield pool
        finally:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(table))


def test_history_keep_delete_are_owner_scoped(client, token, isolated_schema):
    owner = token()
    stranger = token("user_stranger")
    created = client.post("/v1/conversations", json={"title": "  Product walkthrough  "}, headers=owner)
    assert created.status_code == 201
    body = created.json()
    assert body["title"] == "Product walkthrough"
    assert "owner_id" not in body
    assert body["notice_at"] < body["expires_at"]
    path = "/v1/conversations/" + body["id"]
    assert client.get("/v1/conversations", headers=owner).json() == [body]
    assert client.get("/v1/conversations", headers=stranger).json() == []
    assert client.get(path, headers=stranger).status_code == 404
    assert client.post(path + "/keep", headers=stranger).status_code == 404
    assert client.delete(path, headers=stranger).status_code == 404
    assert client.get(path, headers=owner).json() == body
    assert client.post(path + "/keep", headers=owner).json()["expires_at"] is None
    assert client.delete(path, headers=owner).status_code == 204
    assert client.get(path, headers=owner).status_code == 404


SRT = b"""1
00:00:05,000 --> 00:00:08,000
Open the project settings.

2
00:00:10,000 --> 00:00:13,000
Turn on notifications.

3
00:02:10,000 --> 00:02:12,000
This is beyond the preview window.
"""


@pytest.mark.parametrize("raw", [
    b"", b"garbage", b"1\n00:02:02,000 --> 00:01:00,000\nReverse order",
    b"WEBVTT\n\n00:00.000 --> 04:00.000\nToo long", b"\xff\xfe",
])
def test_caption_parser_rejects_unusable_input(raw):
    with pytest.raises(ValueError):
        captions.parse(raw, max_duration_minutes=3)


def test_webvtt_timing_and_bom_are_preserved():
    raw = b"\xef\xbb\xbfWEBVTT\r\n\r\nentry\r\n00:04.100 --> 00:05.500 align:start\r\nHello"
    assert captions.parse(raw, 1) == [captions.Segment(4100, 5500, "Hello")]


def test_caption_report_is_mode_scoped_idempotent_and_owned(client, token, isolated_schema):
    owner = token()
    stranger = token("user_stranger")
    created = client.post("/v1/conversations", json={"title": "Tutorial"}, headers=owner).json()
    conversation = f"/v1/conversations/{created['id']}"
    endpoint = conversation + "/caption-reports"
    params = {"name": "tutorial.srt", "mode": "report"}

    assert client.post(endpoint, headers=owner, params=params | {"mode": "transcript"}, content=SRT).status_code == 422
    assert client.post(endpoint, headers=stranger, params=params, content=SRT).status_code == 404
    response = client.post(endpoint, headers=owner, params=params, content=SRT)
    assert response.status_code == 200
    body = response.json()
    assert (body["coverage_start_ms"], body["coverage_end_ms"], body["end_ms"]) == (5000, 13000, 132000)
    assert body["highlights"] == ["Open the project settings.", "Turn on notifications."]
    assert client.post(endpoint, headers=owner, params=params, content=SRT).json() == body
    assert client.get(endpoint, headers=owner).json() == [body]
    assert client.get(endpoint, headers=stranger).status_code == 404
    assert client.delete(conversation, headers=owner).status_code == 204
    assert client.get(endpoint, headers=owner).status_code == 404
    with isolated_schema.connection() as conn:
        assert conn.execute("SELECT count(*) AS count FROM caption_sources").fetchone()["count"] == 0


def test_expiry_hides_conversation_and_removes_caption_evidence(client, token, isolated_schema):
    account = token()
    owned = client.post("/v1/conversations", headers=account, json={"title": "Expiry"}).json()
    path = f"/v1/conversations/{owned['id']}"
    endpoint = path + "/caption-reports"
    assert client.post(
        endpoint, headers=account, params={"mode": "report", "name": "expiry.srt"}, content=SRT,
    ).status_code == 200
    with isolated_schema.connection() as conn:
        conn.execute("UPDATE conversations SET expires_at = now() WHERE id = %s", (owned["id"],))
    assert client.get(path, headers=account).status_code == 404
    assert store.purge_expired() == 1
    with isolated_schema.connection() as conn:
        assert conn.execute("SELECT count(*) AS count FROM caption_sources").fetchone()["count"] == 0


def test_source_snapshot_and_stream_replay_are_owner_scoped(client, token, isolated_schema, monkeypatch):
    monkeypatch.setattr(event_api, "STREAM_SECONDS", 0.2)
    owner = token()
    stranger = token("user_stranger")
    created = client.post("/v1/conversations", headers=owner, json={"title": "Live history"}).json()
    path = f"/v1/conversations/{created['id']}"
    initial = client.get(path + "/recordings", headers=owner).json()
    assert initial["event_cursor"] == 0 and initial["caption_reports"] == []
    assert client.get(path + "/events", headers=stranger).status_code == 404
    assert client.get(path + "/events?after=-1", headers=owner).status_code == 422

    uploaded = client.post(
        path + "/caption-reports", headers=owner, params={"name": "live.srt", "mode": "report"}, content=SRT,
    )
    assert uploaded.status_code == 200
    snapshot = client.get(path + "/recordings", headers=owner).json()
    assert snapshot["event_cursor"] == 1 and snapshot["caption_reports"] == [uploaded.json()]
    replay = client.get(path + "/events?after=0", headers=owner)
    assert replay.headers["content-type"].startswith("text/event-stream")
    assert replay.headers["cache-control"] == "no-cache, no-store"
    assert "id: 1\nevent: changed\ndata: {}" in replay.text
    assert "project settings" not in replay.text
    resumed = client.get(path + "/events?after=1", headers=owner)
    assert "event: changed" not in resumed.text
    repeated = client.post(
        path + "/caption-reports", headers=owner, params={"name": "live.srt", "mode": "report"}, content=SRT,
    )
    assert repeated.json() == uploaded.json()
    assert client.get(path + "/recordings", headers=owner).json()["event_cursor"] == 1
    assert "event: reset" in client.get(path + "/events?after=100", headers=owner).text
    assert client.delete(path, headers=owner).status_code == 204
    assert client.get(path + "/events", headers=owner).status_code == 404
    with isolated_schema.connection() as conn:
        assert conn.execute("SELECT count(*) AS count FROM conversation_events").fetchone()["count"] == 0
        # Simulate a worker result written after cleanup. It cannot reopen the stream or grow the log.
        conn.execute("SELECT append_conversation_event(%s)", (created["id"],))
        assert conn.execute("SELECT count(*) AS count FROM conversation_events").fetchone()["count"] == 0


def test_events_are_transactional_and_old_cursors_reset(client, token, isolated_schema):
    owner = token()
    created = client.post("/v1/conversations", headers=owner, json={"title": "Event retention"}).json()
    conversation_id = created["id"]
    with isolated_schema.connection() as conn:
        conn.execute("SELECT append_conversation_event(%s)", (conversation_id,))
        conn.rollback()
    assert client.get(f"/v1/conversations/{conversation_id}/recordings", headers=owner).json()["event_cursor"] == 0
    with isolated_schema.connection() as conn:
        conn.execute("SELECT append_conversation_event(%s) FROM generate_series(1, 260)", (conversation_id,))
    batch = conversation_events.replay("user_owner", conversation_id, 0)
    assert batch.latest == 260 and batch.oldest == 5
    assert batch.needs_snapshot(3) and not batch.needs_snapshot(4)
    assert batch.sequences == tuple(range(5, 69))


def test_report_topics_only_publish_supported_unique_nodes(monkeypatch):
    context = SimpleNamespace(results={"reduce": {"facts": [
        {"text": "Notifications can be configured.", "quote": "Open the settings for notifications", "t": 1.0}
    ]}})
    proposal = topics.Tree(topics=[
        topics.Branch(name="Notifications", definition="Settings for alerts.", evidence=1, subtopics=[
            topics.Topic(name="Settings", definition="The section for turning alerts on.", evidence=1),
            topics.Topic(name="Unknown", definition="Unbacked evidence.", evidence=2),
        ]),
        topics.Branch(name="Notifications", definition="Settings for alerts.", evidence=1),
    ])
    monkeypatch.setattr(topics.router, "complete", lambda *args, **kwargs: proposal)
    monkeypatch.setattr(topics, "judge_all", lambda claims, evidence: [
        {"verdict": "unsupported" if claim.startswith("Settings:") else "supported"} for claim in claims
    ])
    assert topics.build(context) == {"topics": [
        {"name": "Notifications", "definition": "Settings for alerts.", "subtopics": []}
    ]}


def _timecode(seconds: int) -> str:
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02},000"


def test_local_media_reports_only_and_legacy_routes_cannot_read_them(
    client, token, isolated_schema, monkeypatch, tmp_path,
):
    monkeypatch.setattr(recordings.settings, "workspace_local_uploads", True)
    monkeypatch.setattr(recordings.settings, "upload_dir", tmp_path)
    headers = token()
    session = client.post("/v1/conversations", headers=headers, json={"title": "Local report"}).json()
    path = f"/v1/conversations/{session['id']}"
    endpoint = path + "/recordings"
    query = {"name": "sample.wav", "mode": "report"}
    media = b"fake media admitted for asynchronous decoding"
    assert client.post(endpoint, params=query, headers=token("user_stranger"), content=media).status_code == 404
    assert client.post(endpoint, params=query | {"mode": "transcript"}, headers=headers, content=media).status_code == 422
    accepted = client.post(endpoint, params=query, headers=headers, content=media)
    assert accepted.status_code == 202
    assert client.post(endpoint, params=query, headers=headers, content=media).json() == accepted.json()
    assert len(list(tmp_path.iterdir())) == 1
    assert client.get(endpoint, headers=token("user_stranger")).status_code == 404
    job = queue.claim()
    assert job["params"]["workspace_mode"] == "report" and job["params"]["private"] is True
    for suffix in ("", "/result", "/report/pdf"):
        assert client.get(f"/jobs/{job['id']}{suffix}").status_code == 404
    assert client.post(f"/jobs/{job['id']}/cancel").status_code == 404
    assert client.delete(path, headers=headers).status_code == 204
    assert queue.is_cancelled(job["id"])


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg unavailable")
def test_recording_worker_preserves_preview_and_skips_unrequested_exports(
    client, token, isolated_schema, monkeypatch, tmp_path,
):
    from tests.media import tone

    monkeypatch.setattr(recordings.settings, "workspace_local_uploads", True)
    monkeypatch.setattr(recordings.settings, "upload_dir", tmp_path / "uploads")
    monkeypatch.setattr(recordings.settings, "work_dir", tmp_path / "work")
    monkeypatch.setattr(runner, "STAGES", [
        (name, (lambda ctx: {"indexed": True}) if name == "index" else fn)
        for name, fn in runner.STAGES
    ])

    def fake_transcription(path, prompt):
        return {"language": "en", "segments": [{
            "start": 0.2, "end": 2, "text": "Open the project settings and choose notifications.",
            "logprob": 0, "no_speech": 0, "compression": 1,
        }]}

    def no_model(*args, **kwargs):
        raise AllProvidersDown("test uses extractive fallback")

    monkeypatch.setattr(recording.providers, "local", fake_transcription)
    monkeypatch.setattr(runner.summ.router, "complete", no_model)
    headers = token()
    session = client.post("/v1/conversations", headers=headers, json={"title": "Worker"}).json()
    endpoint = f"/v1/conversations/{session['id']}/recordings"
    wav = tone(tmp_path / "sample.wav")
    assert client.post(
        endpoint, headers=headers, params={"name": "sample.wav", "mode": "report"}, content=wav.read_bytes(),
    ).status_code == 202
    job = queue.claim()
    runner.run_job(job)
    snapshot = client.get(endpoint, headers=headers).json()
    result, = snapshot["sources"]
    assert result["state"] == "done_partial"
    assert result["preview"]["coverage_end_ms"] == 2000
    assert result["report"]["basic_mode"] is True
    events = conversation_events.replay("user_owner", session["id"], 0)
    assert events.latest == snapshot["event_cursor"] and events.latest >= 5
    assert events.sequences == tuple(range(1, events.latest + 1))
    assert "report" not in queue.finished_stages(job["id"])
    assert not list((tmp_path / "uploads").iterdir())
    download = f"{endpoint}/{result['id']}/report"
    stranger = token("user_stranger")
    assert client.get(f"{download}/docx", headers=stranger).status_code == 404
    docx = client.get(f"{download}/docx", headers=headers)
    pptx = client.get(f"{download}/pptx", headers=headers)
    pdf = client.get(f"{download}/pdf", headers=headers)
    assert docx.status_code == pptx.status_code == pdf.status_code == 200
    assert docx.headers["cache-control"] == "no-store"
    assert any("notifications" in paragraph.text for paragraph in Document(BytesIO(docx.content)).paragraphs)
    assert len(Presentation(BytesIO(pptx.content)).slides) >= 2
    assert pdf.content.startswith(b"%PDF-")


class FakeObjectStore:
    def __init__(self):
        self.uploads = {}
        self.objects = {}
        self.completions = 0

    def begin(self, key):
        self.uploads[key] = []
        return "test-multipart"

    def part_url(self, key, upload, number, size, checksum):
        assert upload == "test-multipart"
        return f"https://bucket.example.test/{key}?part={number}&size={size}"

    def parts(self, key, upload):
        return self.uploads.get(key, [])

    def complete(self, key, upload, parts):
        self.completions += 1
        self.objects[key] = sum(part["Size"] for part in parts)
        self.uploads.pop(key)

    def head_size(self, key):
        return self.objects.get(key)

    def abort(self, key, upload):
        self.uploads.pop(key, None)

    def delete(self, key):
        self.objects.pop(key, None)


def test_signed_upload_owner_checks_resume_remote_completion_and_cleanup(client, token, isolated_schema, monkeypatch):
    fake = FakeObjectStore()
    monkeypatch.setattr(object_store, "store", lambda: fake)
    monkeypatch.setattr(object_store, "PART_BYTES", 8)
    monkeypatch.setattr(recordings.settings, "workspace_s3_bucket", "test")
    owner, stranger = token(), token("user_stranger")
    conversation = client.post("/v1/conversations", headers=owner, json={"title": "Multipart"}).json()["id"]
    root = f"/v1/conversations/{conversation}/uploads"
    body = {"client_id": str(uuid4()), "name": "clip.mp4", "size": 10, "mode": "report"}
    assert client.post(root, headers=stranger, json=body).status_code == 404
    started = client.post(root, headers=owner, json=body).json()
    path = f"{root}/{started['id']}"
    checksum = base64.b64encode(b"a" * 32).decode()
    assert client.post(f"{path}/parts/1", headers=stranger, json={"checksum": checksum}).status_code == 404
    assert client.post(f"{path}/parts/3", headers=owner, json={"checksum": checksum}).status_code == 409
    grant = client.post(f"{path}/parts/2", headers=owner, json={"checksum": checksum}).json()
    assert grant["url"].endswith("part=2&size=2")
    assert grant["headers"] == {"x-amz-checksum-sha256": checksum}
    assert client.post(f"{path}/complete", headers=owner).status_code == 409
    key, = fake.uploads
    fake.uploads[key] = [
        {"PartNumber": 1, "Size": 8, "ETag": "first", "ChecksumSHA256": checksum},
        {"PartNumber": 2, "Size": 2, "ETag": "last", "ChecksumSHA256": checksum},
    ]
    assert client.post(root, headers=owner, json=body).json()["parts"] == {"1": checksum, "2": checksum}
    admit = recording_sources.admit
    def busy(*args, **kwargs):
        raise ValueError("Worker unavailable")
    monkeypatch.setattr(recording_sources, "admit", busy)
    assert client.post(f"{path}/complete", headers=owner).status_code == 409
    assert client.post(root, headers=owner, json=body).json()["ready_to_complete"]
    monkeypatch.setattr(recording_sources, "admit", admit)
    completed = client.post(f"{path}/complete", headers=owner).json()
    assert client.post(f"{path}/complete", headers=owner).json() == completed
    assert fake.completions == 1
    job = queue.claim()
    assert job["params"]["object_key"] == key and job["params"]["object_size"] == 10
    assert client.delete(f"/v1/conversations/{conversation}", headers=owner).status_code == 204
    assert upload_store.cleanup() == 1 and fake.objects == {}


def test_youtube_permission_state_is_scoped_one_time_and_chat_does_not_generate_report(
    client, token, isolated_schema, monkeypatch,
):
    settings = recordings.settings
    monkeypatch.setattr(settings, "workspace_google_client_id", "test-google-client")
    monkeypatch.setattr(settings, "workspace_google_client_secret", "test-google-secret")
    monkeypatch.setattr(settings, "workspace_import_redirect", "https://workspace.example.test")
    seen = []
    def respond(request):
        seen.append((request.method, request.url.host))
        if request.url.path == "/token":
            return httpx.Response(200, json={"access_token": "oauth"})
        assert request.headers["Authorization"] == "Bearer oauth"
        if request.url.path.endswith("/captions"):
            return httpx.Response(200, json={"items": [{
                "id": "track", "snippet": {"language": "en", "status": "serving"},
            }]})
        return httpx.Response(200, content=SRT)
    monkeypatch.setattr(workspace_links, "client", lambda: httpx.Client(transport=httpx.MockTransport(respond)))
    owner, stranger = token(), token("user_stranger")
    conversation = client.post("/v1/conversations", headers=owner, json={"title": "Authorized link"}).json()["id"]
    path = f"/v1/conversations/{conversation}"
    assert client.post(path + "/links", headers=owner, json={"url": "https://twitch.tv/videos/123", "mode": "chat"}).status_code == 422
    start = client.post(path + "/links", headers=owner, json={"url": "https://youtu.be/abcdefghijk", "mode": "chat"}).json()
    assert start["authorization_url"].startswith("https://accounts.google.com/")
    exchange = {"state": start["state"], "code": "test-code"}
    assert client.post(path + "/links/complete", headers=stranger, json=exchange).status_code == 404
    source = client.post(path + "/links/complete", headers=owner, json=exchange).json()
    assert client.post(path + "/links/complete", headers=owner, json=exchange).status_code == 404
    snapshot = client.get(path + "/recordings", headers=owner).json()
    assert snapshot["caption_reports"][0]["id"] == source["source_id"]
    assert snapshot["caption_reports"][0]["highlights"] == [] and queue.claim() is None
    assert seen == [("POST", "oauth2.googleapis.com"), ("GET", "www.googleapis.com"), ("GET", "www.googleapis.com")]


def test_twitch_authorized_clip_uses_official_download_and_approved_cdn(client, token, isolated_schema, monkeypatch, tmp_path):
    settings = recordings.settings
    for field, value in {
        "workspace_twitch_client_id": "test-client", "workspace_twitch_client_secret": "test-secret",
        "workspace_import_redirect": "https://workspace.example.test", "workspace_local_uploads": True,
        "upload_dir": tmp_path,
    }.items():
        monkeypatch.setattr(settings, field, value)
    monkeypatch.setattr(workspace_links, "check_url", lambda url: url)

    def respond(request):
        host, path = request.url.host, request.url.path
        if host == "id.twitch.tv":
            return httpx.Response(200, json={"access_token": "access"} if path.endswith("/token") else {
                "client_id": "test-client", "user_id": "editor",
            })
        if host == "api.twitch.tv" and path == "/helix/clips":
            return httpx.Response(200, json={"data": [{"broadcaster_id": "broadcaster"}]})
        if host == "api.twitch.tv" and path == "/helix/clips/downloads":
            assert request.url.params["editor_id"] == "editor"
            assert request.url.params["broadcaster_id"] == "broadcaster"
            return httpx.Response(200, json={"data": [{
                "landscape_download_url": "https://production.assets.clips.twitchcdn.net/authorized.mp4",
            }]})
        assert host == "production.assets.clips.twitchcdn.net"
        assert "Authorization" not in request.headers
        return httpx.Response(200, content=b"private recording", headers={"Content-Type": "video/mp4"})

    monkeypatch.setattr(workspace_links, "client", lambda: httpx.Client(transport=httpx.MockTransport(respond)))
    account = token()
    conversation = client.post("/v1/conversations", headers=account, json={"title": "Twitch clip"}).json()["id"]
    path = f"/v1/conversations/{conversation}"
    first = client.post(path + "/links", headers=account, json={
        "url": "https://clips.twitch.tv/SomeClip", "mode": "chat",
    }).json()
    result = client.post(path + "/links/complete", headers=account, json={"state": first["state"], "code": "consent"})
    assert result.status_code == 200
    job = queue.claim()
    assert job["params"]["workspace_mode"] == "chat"
    assert (tmp_path / job["params"]["upload_id"]).read_bytes() == b"private recording"
    assert all(name not in {"map", "reduce", "report", "workspace_topics"} for name, _ in runner._stages_for(job))


def test_approved_direct_media_rejects_redirects_without_sending_second_request(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace_links.settings, "workspace_direct_origins", ["https://media.example.test"])
    monkeypatch.setattr(workspace_links, "check_url", lambda url: url)
    approved = "https://media.example.test/recording.mp4"
    assert workspace_links.classify(approved) == ("direct", approved)
    calls = []
    def respond(request):
        calls.append(str(request.url))
        return httpx.Response(302, headers={"Location": "https://different.example.test/file"})
    with httpx.Client(transport=httpx.MockTransport(respond)) as http, pytest.raises(workspace_links.ImportRejected):
        workspace_links.download_media(http, approved, tmp_path / "media", 100, ["https://media.example.test"])
    assert calls == [approved] and not (tmp_path / "media").exists()


def test_chat_scopes_citations_and_history_and_builds_report_only_explicitly(
    client, token, isolated_schema, monkeypatch, tmp_path,
):
    monkeypatch.setattr(recordings.settings, "workspace_chat_model", False)
    owner, stranger = token(), token("user_stranger")
    conversation = client.post("/v1/conversations", headers=owner, json={"title": "Compare sources"}).json()["id"]
    path = f"/v1/conversations/{conversation}"
    sources = [
        client.post(path + "/caption-reports", headers=owner, params={"name": name, "mode": "chat"},
                    content=data).json()["id"]
        for name, data in [("One.srt", SRT), ("Two.srt", SRT.replace(b"Turn on notifications.", b"Disable notifications."))]
    ]
    assert queue.claim() is None
    body = {"client_id": str(uuid4()), "source_ids": sources, "question": "Compare notifications"}
    assert client.post(path + "/chat", headers=stranger, json=body).status_code == 404
    response = client.post(path + "/chat", headers=owner, json=body)
    assert response.status_code == 200
    citations = response.json()["citations"]
    assert {(item["source_id"], item["source_name"], item["start_ms"]) for item in citations} == {
        (sources[0], "One.srt", 10_000), (sources[1], "Two.srt", 10_000),
    }
    assert client.post(path + "/chat", headers=owner, json=body).json() == response.json()
    assert client.get(path + "/chat", headers=owner).json() == [response.json()]
    assert client.get(path + "/chat", headers=stranger).status_code == 404
    assert client.post(f"{path}/caption-reports/{sources[0]}/build", headers=owner).status_code == 202
    job = queue.claim()
    assert job["params"]["caption_id"] == sources[0]
    assert runner._stages_for(job)[0][0] == "merge"
    monkeypatch.setattr(runner, "STAGES", [
        (name, (lambda ctx: {"indexed": True}) if name == "index" else fn)
        for name, fn in runner.STAGES
    ])
    def offline(*args, **kwargs):
        raise AllProvidersDown("zero-cost report fixture")
    monkeypatch.setattr(runner.summ.router, "complete", offline)
    monkeypatch.setattr(recordings.settings, "work_dir", tmp_path / "work")
    runner.run_job(job)
    built, = client.get(path + "/recordings", headers=owner).json()["sources"]
    assert built["id"] == sources[0] and built["report"]["basic_mode"]
    assert "transcribe" not in queue.finished_stages(job["id"])


def test_interview_is_resumable_with_soft_warning_and_hard_deadline(client, token, isolated_schema):
    owner, stranger = token(), token("user_other")
    conversation = client.post("/v1/conversations", headers=owner, json={"title": "Interview"}).json()["id"]
    path = f"/v1/conversations/{conversation}"
    raw = "\n\n".join(
        f"{i}\n00:00:{i:02d},000 --> 00:00:{i + 1:02d},000\n"
        f"Replication keeps several copies of experiment number {i} available."
        for i in range(12)
    ).encode()
    source = client.post(
        path + "/caption-reports", headers=owner, params={"name": "Replication", "mode": "interview"},
        content=raw,
    ).json()
    endpoint = path + "/learning/interview"
    body = {"session_id": str(uuid4()), "source_ids": [source["id"]]}
    assert source["highlights"] == [] and queue.claim() is None
    assert client.post(endpoint, headers=stranger, json=body).status_code == 404
    response = client.post(endpoint, headers=owner, json=body)
    assert response.status_code == 200
    session = response.json()
    assert session["total"] == 10 and set(session["current"]) == {"prompt"}
    deadline = datetime.fromisoformat(session["deadline_at"])
    assert (deadline - datetime.fromisoformat(session["opened_at"])).total_seconds() == pytest.approx(1800, abs=1)
    answer_url = endpoint + f"/{session['id']}/answer"
    with isolated_schema.connection() as conn:
        conn.execute("UPDATE learning_sessions SET opened_at=now() - interval '4 minutes'")
    resumed = client.get(endpoint, headers=owner).json()
    assert resumed["position"] == 0 and not resumed["complete"]
    assert resumed["deadline_at"] == session["deadline_at"]
    submitted = {"position": 0, "answer": "replication"}
    response = client.post(answer_url, headers=owner, json=submitted)
    assert response.status_code == 200
    assert response.json()["position"] == 1
    assert response.json()["responses"][0]["result"] == "matched"
    assert client.post(answer_url, headers=owner, json=submitted).json()["position"] == 1
    assert client.post(answer_url, headers=owner, json={**submitted, "answer": "different"}).status_code == 409
    with isolated_schema.connection() as conn:
        conn.execute("UPDATE learning_sessions SET deadline_at=now() - interval '1 second'")
    late = client.post(answer_url, headers=owner, json={"position": 1, "answer": "late"}).json()
    assert late["complete"] and late["expired"] and late["current"] is None and len(late["responses"]) == 1


def test_teach_uses_selected_passages_and_is_purged_with_history(client, token, isolated_schema):
    owner = token()
    conversation = client.post("/v1/conversations", headers=owner, json={"title": "Learn"}).json()["id"]
    path = f"/v1/conversations/{conversation}"
    source = client.post(path + "/caption-reports", headers=owner,
                         params={"name": "Lesson", "mode": "teach"}, content=SRT).json()
    endpoint = path + "/learning/teach"
    body = {"session_id": str(uuid4()), "source_ids": [source["id"]], "goal": "Understand notifications"}
    response = client.post(endpoint, headers=owner, json=body)
    assert response.status_code == 200
    session = response.json()
    assert session["goal"] == body["goal"] and session["topics"]
    assert session["coverage"][0]["id"] == source["id"]
    assert client.get(path + "/learning/interview", headers=owner).json() is None
    answered = client.post(endpoint + f"/{session['id']}/answer", headers=owner,
                           json={"position": 0, "answer": "My reasoning"}).json()
    assert answered["responses"][0]["evidence"]["id"] == source["id"]
    assert client.post(endpoint, headers=owner, json=body).json()["position"] == 1
    assert queue.claim() is None
    assert client.delete(path, headers=owner).status_code == 204
    with isolated_schema.connection() as conn:
        assert conn.execute("SELECT count(*) AS n FROM learning_sessions").fetchone()["n"] == 0


def test_learning_review_uses_frozen_source_and_saves_recall(
    client, token, isolated_schema, monkeypatch,
):
    monkeypatch.setattr(learning.settings, "workspace_learning_model", True)
    calls = []

    def local_review(system, user, schema, *, interactive):
        assert interactive and "keeping extra copies" in user and "Replication means" in user
        calls.append(user)
        return '{"verdict": "supported", "quote": "keeping multiple versions of the data"}'

    monkeypatch.setattr(learning.learning.providers, "ollama", local_review)
    owner, stranger = token(), token("user_other")
    conversation = client.post("/v1/conversations", headers=owner, json={"title": "Learning practice"}).json()["id"]
    path = f"/v1/conversations/{conversation}"
    raw = b"1\n00:00:00,000 --> 00:00:05,000\nReplication means keeping multiple versions of the data."
    source = client.post(path + "/caption-reports", headers=owner,
                         params={"name": "Definition", "mode": "teach"}, content=raw).json()
    teach = path + "/learning/teach"
    interview = path + "/learning/interview"
    request = {"source_ids": [source["id"]], "session_id": str(uuid4())}
    session = client.post(teach, headers=owner, json=request).json()
    base = f"{teach}/{session['id']}"
    client.post(base + "/answer", headers=owner, json={"position": 0, "answer": "A way to protect data"}).raise_for_status()
    practice = {"answer": "It means keeping extra copies so more than one machine has the data."}
    assert client.post(base + "/practice/0", headers=stranger, json=practice).status_code == 404
    recorded = client.post(base + "/practice/0", headers=owner, json=practice).json()
    assert recorded["responses"][0]["practice"] == practice["answer"]
    review = client.post(base + "/review/0", headers=owner).json()
    assert review["responses"][0]["semantic_review"]["verdict"] == "supported"
    client.post(base + "/review/0", headers=owner).raise_for_status()
    assert len(calls) == 1
    session = client.post(interview, headers=owner, json={**request, "session_id": str(uuid4())}).json()
    assert session["current"] == {"kind": "explain", "prompt": "What does Replication mean in the recording?"}
    assert "multiple versions" not in session["current"]["prompt"]
    interview_base = f"{interview}/{session['id']}"
    client.post(interview_base + "/answer", headers=owner,
                json={"position": 0, "answer": practice["answer"]}).raise_for_status()
    monkeypatch.setattr(learning.learning.providers, "ollama", lambda *args, **kwargs:
                        '{"verdict": "supported", "quote": "a phrase that never appears"}')
    unresolved = client.post(interview_base + "/review/0", headers=owner).json()
    assert unresolved["responses"][0]["semantic_review"] == {"verdict": "unclear", "quote": ""}


def test_month_five_notice_is_private_dismissible_and_removed_on_keep(client, token, isolated_schema):
    owner, stranger = token(), token("user_other")
    root = "/v1/conversations"
    first, second = [client.post(root, headers=owner, json={"title": name}).json()["id"] for name in ("One", "Two")]
    notices = root + "/retention-notices"
    assert client.get(notices, headers=owner).json() == []
    with isolated_schema.connection() as conn:
        conn.execute("UPDATE conversations SET notice_at=now() - interval '1 second'")
    assert client.get(notices, headers=stranger).json() == []
    assert {notice["id"] for notice in client.get(notices, headers=owner).json()} == {first, second}
    dismiss = f"{root}/{first}/retention-notice/acknowledge"
    assert client.post(dismiss, headers=stranger).status_code == 404
    assert client.post(dismiss, headers=owner).status_code == 204
    assert client.post(dismiss, headers=owner).status_code == 204
    assert client.post(f"{root}/{second}/keep", headers=owner).status_code == 200
    assert client.get(notices, headers=owner).json() == []


def test_migration_lock_covers_commit_and_failed_batches_roll_back(isolated_schema, monkeypatch, tmp_path):
    monkeypatch.setattr(migrate, "get_pool", lambda: isolated_schema)
    monkeypatch.setattr(migrate, "MIGRATIONS", tmp_path)
    (tmp_path / "001_gate.sql").write_text("CREATE TABLE migration_gate(id int); SELECT pg_sleep(0.1);")
    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(lambda _: migrate.migrate(), range(2))) == [[], ["001_gate.sql"]]
    (tmp_path / "002_batch.sql").write_text("ALTER TABLE migration_gate ADD COLUMN payload text;")
    (tmp_path / "003_error.sql").write_text("SELECT missing_column FROM migration_gate;")
    with pytest.raises(psycopg.errors.UndefinedColumn):
        migrate.migrate()
    (tmp_path / "003_error.sql").write_text("SELECT payload FROM migration_gate;")
    assert migrate.migrate() == ["002_batch.sql", "003_error.sql"]
    assert migrate.migrate() == []


def test_monthly_media_usage_is_atomic_private_and_retry_safe(client, token, isolated_schema, monkeypatch):
    monkeypatch.setattr(recordings.settings, "workspace_monthly_media_seconds", 10)
    stages = [name for name, _ in runner._stages_for({"params": {"workspace_mode": "report"}})]
    assert stages.index("normalize") < stages.index("workspace_media_budget") < stages.index("workspace_preview")
    root = "/v1/conversations"
    owner = token()
    first = client.post(root, headers=owner, json={"title": "One recording"}).json()["id"]
    second = client.post(root, headers=owner, json={"title": "Another recording"}).json()["id"]
    ids = []
    for conversation_id in (first, second):
        with recording_sources.owned_write("user_owner", conversation_id) as conn:
            recording_sources.admit(conn, "user_owner", conversation_id, "Audio", "test", {}, "teach")
            ids.append(conn.execute(
                "SELECT job_id FROM recording_sources WHERE conversation_id=%s", (conversation_id,),
            ).fetchone()["job_id"])
    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(lambda job_id: media_usage.admit(job_id, 6), ids))
    assert sorted(outcomes) == ["limited", "ok"]
    winner = outcomes.index("ok")
    assert media_usage.admit(ids[winner], 6) == "ok"
    assert client.delete(f"{root}/{(first, second)[winner]}", headers=owner).status_code == 204
    usage = client.get(root + "/media-usage", headers=owner).json()
    assert (usage["used_seconds"], usage["limit_seconds"]) == (6, 10)
    assert client.get(root + "/media-usage", headers=token("user_other")).json()["used_seconds"] == 0
    with isolated_schema.connection() as conn:
        conn.execute("UPDATE workspace_media_usage SET month_start=month_start - interval '2 months'")
    assert media_usage.purge_old() == 1


def test_opening_evidence_is_usable_before_merge_and_coverage_is_pinned(
    client, token, isolated_schema, monkeypatch,
):
    monkeypatch.setattr(recordings.settings, "workspace_chat_model", False)
    owner = token()
    root = "/v1/conversations"
    conversation = client.post(root, headers=owner, json={"title": "Early evidence"}).json()["id"]
    endpoint = f"{root}/{conversation}"
    with recording_sources.owned_write("user_owner", conversation) as conn:
        recording_sources.admit(conn, "user_owner", conversation, "Audio", "test", {}, "chat")
    job = queue.claim()
    snapshot = client.get(endpoint + "/recordings", headers=owner).json()
    source = snapshot["sources"][0]["id"]
    first = {"start": 0.2, "end": 3, "text": "Replication keeps several copies of each record."}
    queue.save_result(job["id"], "workspace_preview", {
        "segments": [first], "coverage_start_ms": 200, "coverage_end_ms": 3000, "highlights": [first["text"]],
    })
    updated = client.get(endpoint + "/recordings", headers=owner).json()
    assert updated["sources"][0]["evidence_state"] == "opening"
    assert "segments" not in updated["sources"][0]["preview"]
    ask = {"source_ids": [source], "question": "How does replication work?", "client_id": str(uuid4())}
    answer = client.post(endpoint + "/chat", headers=owner, json=ask).json()
    assert answer["coverage"][0]["preview_only"] and answer["citations"][0]["start_ms"] == 200
    start = {"source_ids": [source], "session_id": str(uuid4())}
    interview = client.post(endpoint + "/learning/interview", headers=owner, json=start).json()
    assert interview["coverage"][0]["preview_only"] and interview["total"] == 1
    later = {"start": 55, "end": 60, "text": "Replication also protects data from machine failure."}
    queue.save_result(job["id"], "merge", {"segments": [first, later]})
    merged = client.get(endpoint + "/recordings", headers=owner).json()
    assert merged["event_cursor"] > updated["event_cursor"]
    assert merged["sources"][0]["evidence_state"] == "available"
    assert client.post(endpoint + "/chat", headers=owner, json=ask).json() == answer
    refreshed = client.get(endpoint + "/learning/interview", headers=owner).json()
    assert refreshed["coverage"] == interview["coverage"]
    new_answer = client.post(endpoint + "/chat", headers=owner, json={**ask, "client_id": str(uuid4())}).json()
    assert new_answer["coverage"][0]["end_ms"] == 60_000 and not new_answer["coverage"][0]["preview_only"]
    assert client.post(endpoint + "/chat", headers=token("user_other"), json=ask).status_code == 404


def test_operations_overview_is_allowlisted_and_aggregate(client, token, isolated_schema, monkeypatch):
    monkeypatch.setattr(operations.settings, "workspace_operator_subjects", ["user_operator"])
    monkeypatch.setattr(operations.operations, "get_pool", lambda: isolated_schema)
    client.post("/v1/conversations", headers=token(), json={"title": "Private title"}).raise_for_status()
    path = "/v1/operations/overview"
    assert client.get(path, headers=token()).status_code == 404
    response = client.get(path, headers=token("user_operator"))
    assert response.status_code == 200
    assert response.json()["customers_with_saved_conversations"] == 1
    assert "Private title" not in response.text and "user_owner" not in response.text
    assert response.headers["cache-control"] == "no-store"


def test_recording_queue_caps_workers_and_skips_unowned_jobs(client, token, isolated_schema, monkeypatch):
    monkeypatch.setattr(recordings.settings, "max_queue", 1)
    orphan = queue.enqueue({})
    assert queue.claim(workspace_only=True) is None
    for subject, expected in (("user_one", True), ("user_two", False)):
        response = client.post("/v1/conversations", headers=token(subject), json={"title": "Media"})
        conversation = response.json()["id"]
        with recording_sources.owned_write(subject, conversation) as conn:
            if expected:
                recording_sources.admit(conn, subject, conversation, "One", "test", {}, "chat")
            else:
                with pytest.raises(ValueError, match="processing is busy"):
                    recording_sources.admit(conn, subject, conversation, "Two", "test", {}, "chat")
    assert queue.claim(workspace_only=True)["id"] != orphan


@pytest.mark.skipif(os.environ.get("VIDEO_RUN_CAPTION_BENCHMARK") != "1", reason="opt-in latency sample")
def test_caption_preview_local_latency_sample(client, token, isolated_schema):
    raw = "\n\n".join(
        f"{index}\n{_timecode(start)} --> {_timecode(start + 4)}\nSynthetic caption {index}."
        for index, start in enumerate(range(0, 3600, 4), start=1)
    ).encode()
    headers = token()
    samples = []
    for _ in range(30):
        session = client.post("/v1/conversations", headers=headers, json={"title": "Benchmark"}).json()
        endpoint = f"/v1/conversations/{session['id']}/caption-reports"
        before = perf_counter()
        response = client.post(endpoint, headers=headers, params={"mode": "report", "name": "one-hour.srt"}, content=raw)
        samples.append((perf_counter() - before) * 1000)
        assert response.status_code == 200 and response.json()["end_ms"] == 3_600_000
    p95 = quantiles(samples, n=20, method="inclusive")[18]
    print(f"Local one-hour caption API, n=30, concurrency=1, p50={median(samples):.1f} ms, p95={p95:.1f} ms")
