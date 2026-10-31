"""F2 gate: provider fallback, per-chunk resume, merge rules, and real speech through local Whisper."""
import shutil
import sys

import httpx
import pytest

from app.config import settings
from app.db import queue
from app.errors import ErrorCode, PipelineError
from app.transcribe import providers, stages
from app.transcribe.stages import merge_chunks
from app.worker.runner import STAGES, run_job
from tests import media
from tests.conftest import expire_lease
from tests.test_f1_audio import _uploads, run, submit  # noqa: F401  (autouse fixture + helpers)

UPTO_MERGE = STAGES[:7]  # intake .. merge; later stages have their own gate tests
needs_ffmpeg = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="no ffmpeg")


def seg(start, end, text, logprob=-0.2, no_speech=0.01, compression=1.2):
    return {"start": start, "end": end, "text": text, "logprob": logprob, "no_speech": no_speech,
            "compression": compression}


def res(lang="en", *segs):
    return {"language": lang, "segments": list(segs), "provider": "fake"}


CHUNKS = [{"index": 0, "start": 0.0, "end": 603.0}, {"index": 1, "start": 600.0, "end": 900.0}]


# ---- merge rules (pure) ----------------------------------------------------------------------

def test_merge_shifts_time_and_resolves_overlap_once():
    # "boundary" was heard by both chunks inside the 600-603 overlap; it must appear exactly once.
    a = res("en", seg(1, 3, "hello"), seg(600.2, 601.0, "boundary"))
    b = res("en", seg(0.2, 1.0, "boundary"), seg(5, 8, "world"))
    segs, lang = merge_chunks(CHUNKS, [a, b], 3)
    assert [s["text"] for s in segs] == ["hello", "boundary", "world"] and lang == "en"
    assert segs[2]["start"] == 605.0  # shifted by the chunk start


def test_merge_drops_invented_text_and_loops():
    a = res("en", seg(0, 2, "real speech"),
            seg(3, 4, "Thanks for watching", logprob=-1.8, no_speech=0.9),  # invented on silence
            seg(5, 6, "garbage garbage", compression=3.1),                  # repetition loop signal
            *[seg(10 + i, 11 + i, "Same line") for i in range(5)])
    segs, _ = merge_chunks(CHUNKS[:1], [a], 3)
    assert [s["text"] for s in segs] == ["real speech", "Same line", "Same line"]


def test_language_is_the_one_covering_most_audio():
    _, lang = merge_chunks(CHUNKS, [res("fr", seg(1, 2, "bonjour")), res("en", seg(1, 2, "hi"))], 3)
    assert lang == "fr"  # chunk 0 is 603 s of audio, chunk 1 only 300 s


# ---- providers -------------------------------------------------------------------------------

GROQ_OK = {"language": "english", "segments": [
    {"start": 0.0, "end": 2.0, "text": " hi there", "avg_logprob": -0.1, "no_speech_prob": 0.0,
     "compression_ratio": 1.1}]}


def fake_post(calls, behaviour):
    def post(url, headers, files, data, timeout):
        calls.append(data["model"])
        status, body = behaviour[data["model"]]
        return httpx.Response(status, json=body, request=httpx.Request("POST", url))
    return post


def test_groq_parses_verbose_json(tmp_path, monkeypatch):
    wav = media.tone(tmp_path / "a.wav", secs=1)
    monkeypatch.setattr(providers.httpx, "post", fake_post([], {"m": (200, GROQ_OK)}))
    out = providers.groq("m", wav, "title")
    assert out["language"] == "en" and out["segments"][0]["text"] == "hi there"


def test_429_falls_back_to_next_provider_and_nothing_is_skipped_without_key(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "groq_api_key", "")
    assert [n for n, _ in providers.chain()] == ["local"]  # no key: Groq is not even tried

    monkeypatch.setattr(settings, "groq_api_key", "k")
    calls = []
    monkeypatch.setattr(providers.httpx, "post", fake_post(calls, {
        "whisper-large-v3-turbo": (429, {}), "whisper-large-v3": (200, GROQ_OK)}))
    monkeypatch.setattr(providers, "local", lambda w, p: pytest.fail("local must not run"))
    wav = media.tone(tmp_path / "a.wav", secs=1)
    for name, fn in providers.chain():
        try:
            out = fn(wav, "")
            break
        except providers.ProviderError:
            continue
    assert calls == ["whisper-large-v3-turbo", "whisper-large-v3"] and name == "groq:whisper-large-v3"
    assert out["segments"]


# ---- stages ----------------------------------------------------------------------------------

@needs_ffmpeg
def test_resume_transcribes_only_missing_chunks(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "chunk_seconds", 60)
    seen, broken = [], {"on": True}

    def fake(wav, prompt):
        seen.append(wav.name)
        if broken["on"] and wav.name == "chunk_1.wav":
            raise providers.ProviderError("down")
        return res("en", seg(0, 1, "x"))

    monkeypatch.setattr(providers, "chain", lambda: [("fake", fake)])
    monkeypatch.setattr("app.audio.stages.CUT_WINDOW", 0)
    job_id = submit(media.tone(tmp_path / "a.wav", secs=130))
    run_job(queue.claim(), UPTO_MERGE)
    assert queue.get_job(job_id)["state"] == "running"  # chunk 1 failed everywhere: retry later, no crash
    done = {c for c in ("0", "1", "2") if queue.get_result(job_id, "transcribe", c)}
    assert done == {"0", "2"}

    seen.clear()
    broken["on"] = False
    expire_lease(job_id)
    run_job(queue.claim(), UPTO_MERGE)
    assert queue.get_job(job_id)["state"] == "done"
    assert seen == ["chunk_1.wav"]  # only the missing chunk was sent again


def test_non_english_fails_with_typed_error(monkeypatch):
    ctx = type("C", (), {"job": {"id": "j"}, "results": {"chunk": {"chunks": CHUNKS[:1]}}})()
    monkeypatch.setattr(queue, "get_result", lambda *a, **k: res("de", seg(0, 1, "hallo")))
    with pytest.raises(PipelineError) as e:
        stages.merge(ctx)
    assert e.value.code is ErrorCode.NOT_ENGLISH


@needs_ffmpeg
@pytest.mark.skipif(sys.platform != "win32", reason="speech is synthesised with Windows TTS")
def test_real_speech_through_local_whisper(tmp_path):
    text = "We decided to launch the payments feature on March fifteenth. Sarah will prepare the migration plan."
    job = run(media.speech(tmp_path / "s.wav", text), UPTO_MERGE)
    assert job["state"] == "done"
    merged = queue.get_result(job["id"], "merge")
    spoken = " ".join(s["text"] for s in merged["segments"]).lower()
    assert merged["providers"] == ["local"]
    assert "payments feature" in spoken and "sarah" in spoken and "migration plan" in spoken
