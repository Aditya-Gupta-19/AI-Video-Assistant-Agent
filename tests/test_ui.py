"""Streamlit UI: helper functions, and the app driven by Streamlit's AppTest against a mocked API."""
import sys
from pathlib import Path

import httpx
import pytest
from streamlit.testing.v1 import AppTest

UI_DIR = Path(__file__).resolve().parents[1] / "ui"
sys.path.insert(0, str(UI_DIR))
import util

APP = str(UI_DIR / "app.py")


# ---- helpers ------------------------------------------------------------------------------------

@pytest.mark.parametrize("seconds, text", [(None, ""), (0, "00:00"), (65, "01:05"), (3725, "1:02:05")])
def test_clock(seconds, text):
    assert util.clock(seconds) == text


def test_error_parts_prefers_the_typed_message_and_adds_the_reason():
    body = {"detail": {"code": "rate_limited", "message": "Too many.", "next_step": "Wait.", "reason": "busy"}}
    assert util.error_parts(429, body) == ("Too many. (busy)", "Wait.")
    assert util.error_parts(422, {"detail": [{"msg": "x"}]})[0] == "That input was not accepted."
    assert "500" in util.error_parts(500, None)[0]


def test_progress():
    assert util.progress({"state": "queued", "stages_done": []}) == (0.0, "Waiting in the queue")
    frac, label = util.progress({"state": "running", "stage": "transcribe", "stages_done": ["a"] * 6})
    assert frac == 0.5 and label == "Transcribing speech"


def test_stage_rows_mark_done_current_and_upcoming():
    rows = util.stage_rows({"state": "running", "stage": "transcribe", "stages_done": ["intake", "fetch"]})
    assert [m for m, _ in rows][:7] == ["✅", "✅", "▫️", "▫️", "▫️", "⏳", "▫️"] and len(rows) == len(util.STAGES)


def test_activity_line_names_the_stage_and_moves():
    job = {"state": "running", "stage": "transcribe"}
    assert util.activity(job, 0) != util.activity(job, 1) and "speech" in util.activity(job, 0)
    assert util.activity({"state": "queued"}, 0).startswith("Waiting")
    assert {k for k, _ in util.STAGES} <= set(util.ACTIVITY)  # every stage has its line


def test_tips_rotate():
    assert util.tip(0) == util.tip(2) != util.tip(3)


def test_there_are_exactly_two_modes_each_with_its_own_picture():
    assert list(util.THEMES) == ["Light", "Dark"] and list(util.PICTURES) == ["Light", "Dark"]
    light, dark = util.theme_css("Light"), util.theme_css("Dark")
    assert "data:image/svg+xml" in light and "data:image/svg+xml" in dark and light != dark
    assert "color-scheme: dark" in dark and "#0e1117" in dark
    assert util.theme_css("anything else") == light  # an unknown value falls back to Light


# ---- the app ------------------------------------------------------------------------------------

BRIEF = {"title": "Q3 Planning", "aim": "Plan the payments launch.", "summary": "They planned the launch.",
         "keywords": ["payments", "launch"], "basic_mode": False, "approach": ["Review", "Scenario"],
         "flow": ["Incident review", "Launch date", "Owners"], "key_points": ["Launch moved to April 2"],
         "decisions": [{"text": "Move launch", "quote": "we decided to move the launch", "t": 13.0, "owner": None}],
         "actions": [{"text": "Write report", "quote": "Priya will write the report", "t": 24.0, "owner": "Priya"},
                     {"text": "Set up load tests", "quote": "Marcus will set up load testing", "t": 27.0, "owner": "Marcus"}],
         "questions": [{"text": "Who owns the rota?", "quote": "who will own the rota", "t": 46.0, "owner": None}],
         "facts": [{"text": "The budget is $1.2 million", "quote": "", "t": None, "owner": None},
                   {"text": "Checkout was down 40 minutes", "quote": "down for 40 minutes", "t": 7.0, "owner": None}]}
RESULT = {"brief": BRIEF, "transcript": [{"start": 0.0, "end": 3.0, "text": "Welcome everyone."}],
          "verify": {"summary_confidence": "medium", "key_points": [
              {"text": "Launch moved to April 2", "confidence": "high", "t": 13.0}]}}


def api(routes):
    """Fake httpx.request: routes maps (METHOD, path) -> (status, json | bytes)."""
    calls = []

    def fake(method, url, **kw):
        path = url.split("8000", 1)[1]
        calls.append((method, path, kw))
        status, body = routes[(method, path)]
        req = httpx.Request(method, url)
        if isinstance(body, bytes):
            return httpx.Response(status, content=body, headers={"content-type": "application/pdf"}, request=req)
        return httpx.Response(status, json=body, request=req)

    return fake, calls


@pytest.fixture
def run(monkeypatch):
    def go(routes, job=None):
        fake, calls = api(routes)
        monkeypatch.setattr(httpx, "request", fake)
        monkeypatch.setattr("time.sleep", lambda s: __import__("streamlit").stop())  # polling would loop forever
        at = AppTest.from_file(APP, default_timeout=10)
        if job:
            at.query_params["job"] = job
        return at.run(), calls
    return go


def last_post(calls):
    return next(c for c in reversed(calls) if c[0] == "POST")


def texts(at):
    return " ".join([*(m.value for m in at.markdown), *(c.value for c in at.caption), *(e.value for e in at.error),
                     *(i.value for i in at.info), *(h.value for h in at.header), *(s.value for s in at.subheader)])


def test_home_has_two_inputs_two_mode_buttons_and_nothing_else_on_the_left(run):
    at, _ = run({})
    body = texts(at)
    assert not at.exception and at.title[0].value.endswith("Video Analyzer")
    assert "Upload a video" in body and "Paste a video link" in body and not at.tabs
    assert [b.label for b in at.sidebar.button] == ["Analyse another video"]
    assert not at.sidebar.checkbox and not at.sidebar.radio and not at.sidebar.caption  # no private mode, no background list
    assert [b.label for b in at.button if "Light" in b.label or "Dark" in b.label] == ["☀️ Light", "🌙 Dark"]
    assert "bot" not in body and "often fail" not in body and "deleted from this app after 24 hours" in body


def test_choosing_dark_switches_the_background_picture(run):
    at, _ = run({})
    assert any("color-scheme: light" in m.value for m in at.markdown)
    next(b for b in at.button if b.label == "🌙 Dark").click().run()
    assert not at.exception and any("color-scheme: dark" in m.value for m in at.markdown)


def test_running_job_shows_plain_language_progress(run):
    at, _ = run({("GET", "/jobs/j1"): (200, {"state": "running", "stage": "transcribe",
                                           "stages_done": ["intake", "fetch", "probe", "normalize", "chunk"]})}, "j1")
    body = texts(at)
    assert not at.exception and "Analysing your video" in body
    assert "Listening to the speech and writing it down" in body and "⏳ Transcribing speech" in body
    assert "✅ Checking the input" in body and "▫️ Building the reports" in body and "While you wait" in body


RUNNING = {("GET", "/jobs/j1"): (200, {"state": "running", "stage": "transcribe", "stages_done": ["intake"]})}


def test_while_a_job_runs_the_other_video_button_is_off_and_stop_is_offered(run):
    at, _ = run(RUNNING, "j1")
    assert at.sidebar.button[0].disabled and any(b.label == "⏹ Stop this analysis" for b in at.button)
    assert not at.get("file_uploader")  # nothing to upload to while busy


def test_stop_cancels_the_job_and_returns_to_the_start_page(run):
    at, calls = run({**RUNNING, ("POST", "/jobs/j1/cancel"): (200, {"stopped": True})}, "j1")
    next(b for b in at.button if b.label == "⏹ Stop this analysis").click().run()
    assert ("POST", "/jobs/j1/cancel") in [(m, p) for m, p, _ in calls]
    assert not at.exception and "job" not in at.query_params
    assert "Upload a video" in texts(at) and any("was stopped" in i.value for i in at.info)
    assert not at.sidebar.button[0].disabled


def test_finished_job_enables_the_other_video_button(run):
    at, _ = run(DONE, "j1")
    assert not at.sidebar.button[0].disabled


def test_failed_job_shows_what_happened_and_what_to_do(run):
    err = {"code": "no_speech", "message": "No speech was found.", "next_step": "Upload a video with speech."}
    at, _ = run({("GET", "/jobs/j1"): (200, {"state": "failed", "stages_done": [], "error": err})}, "j1")
    assert at.error[0].value == "No speech was found." and at.info[0].value == "Upload a video with speech."


def test_unreachable_server_is_explained_not_a_stack_trace(monkeypatch):
    def down(method, url, **kw):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(httpx, "request", down)
    at = AppTest.from_file(APP, default_timeout=10)
    at.query_params["job"] = "j1"
    at.run()
    assert not at.exception and "Cannot reach the server" in at.error[0].value


DONE = {("GET", "/jobs/j1"): (200, {"state": "done", "stage": "report", "stages_done": ["x"] * 12, "warnings": ["Used audio track 2 of 2"]}),
        ("GET", "/jobs/j1/result"): (200, RESULT), ("GET", "/jobs/j1/report/pdf"): (200, b"%PDF-1.7 data"),
        ("GET", "/jobs/j1/report/pptx"): (404, {"detail": "report not available"})}


def test_finished_job_shows_flow_summary_counts_and_download_buttons(run):
    at, _ = run(DONE, "j1")
    body = texts(at)
    assert not at.exception and at.header[0].value == "Q3 Planning"
    assert [t.label for t in at.tabs[-7:]] == ["Flow", "Summary", "Decisions (1)", "Actions (2)", "Open questions (1)",
                                               "Key facts (2)", "Ask questions"]
    assert [(m.label, m.value) for m in at.metric] == [("Decisions", "1"), ("Actions", "2"), ("Open questions", "1"),
                                                      ("Key facts", "2")]
    assert "Plan the payments launch." in " ".join(i.value for i in at.info) and "Review · Scenario" in body
    assert "- Launch moved to April 2" in body and "Used audio track 2 of 2" in body and "payments, launch" in body
    assert "**Priya**" in body and "“Priya will write the report”" in body and "`00:46` Who owns the rota?" in body
    assert "The budget is $1.2 million" in body  # a fact without a quote or time is still shown
    assert len(at.get("download_button")) == 1  # the PDF; the PowerPoint is 404 in this fixture and shows disabled
    assert "Transcript" not in body and "confirmed" not in body and "not checked" not in body


def test_flow_and_action_diagrams_are_drawn_from_the_brief(run):
    at, _ = run(DONE, "j1")
    dots = [g.proto.spec for g in at.get("graphviz_chart")]
    assert len(dots) == 2 and "1. Incident review" in dots[0] and "rankdir=LR" in dots[0]
    assert "Plan the payments launch." in dots[1] and "2. Set up load tests" in dots[1] and "rankdir=TB" in dots[1]


def test_flow_dot_cannot_be_broken_by_quotes_or_backslashes():
    dot = util.flow_dot(['evil" -> x [label="y', "a\\b", "c"])
    assert 'evil"' not in dot and "a\\b" not in dot  # a quote or backslash from the video never reaches the DOT source
    assert "evil' -> x" in dot


def test_a_video_with_nothing_to_chart_still_renders(run):
    bare = {**BRIEF, "flow": [], "approach": [], "aim": "", "decisions": [], "actions": [], "questions": []}
    at, _ = run({**DONE, ("GET", "/jobs/j1/result"): (200, {**RESULT, "brief": bare})}, "j1")
    body = texts(at)
    assert not at.exception and not at.get("graphviz_chart")
    assert "The video states no explicit decision." in body and "No questions were asked in this video." in body


def test_old_results_without_the_new_fields_still_render(run):
    old = {k: v for k, v in BRIEF.items() if k not in ("aim", "approach", "flow")}
    at, _ = run({**DONE, ("GET", "/jobs/j1/result"): (200, {**RESULT, "brief": old})}, "j1")
    assert not at.exception


def test_basic_mode_result_is_flagged_partial(run):
    res = {**RESULT, "brief": {**BRIEF, "basic_mode": True, "key_points": []}, "verify": {"key_points": []}}
    at, _ = run({**DONE, ("GET", "/jobs/j1/result"): (200, res)}, "j1")
    assert any("partial" in w.value for w in at.warning) and "basic mode" in texts(at)


def test_asking_a_question_shows_answer_with_timestamped_quote(run):
    routes = {**DONE, ("POST", "/jobs/j1/ask"): (200, {"answer": "Priya.", "supported": True,
                                                       "sources": [{"t": 24.0, "quote": "Priya will write the report"}]})}
    at, calls = run(routes, "j1")
    at.chat_input[0].set_value("Who writes the report?").run()
    assert [m.name for m in at.chat_message] == ["user", "assistant"]
    assert "Priya." in texts(at) and "▶ 00:24" in texts(at)
    assert last_post(calls)[2]["json"] == {"question": "Who writes the report?"}


def test_ask_errors_are_shown_in_the_chat(run):
    detail = {"detail": {"code": "rate_limited", "message": "Too many requests right now.", "next_step": "Wait."}}
    at, _ = run({**DONE, ("POST", "/jobs/j1/ask"): (429, detail)}, "j1")
    at.chat_input[0].set_value("anything?").run()
    assert "Too many requests right now. Wait." in at.chat_message[1].markdown[0].value


def test_pasting_a_link_starts_a_job(run):
    at, calls = run({("POST", "/jobs"): (202, {"job_id": "newjob"})})
    at.text_input[0].set_value("https://example.com/talk.mp4").run()
    next(b for b in at.button if b.label == "Analyse this link").click().run()
    assert last_post(calls)[2]["json"] == {"url": "https://example.com/talk.mp4"}
    assert at.query_params["job"] == ["newjob"] or at.query_params["job"] == "newjob"


def test_blocked_link_shows_the_servers_typed_error(run):
    detail = {"detail": {"code": "link_blocked", "message": "The link could not be fetched.",
                         "next_step": "Download the video yourself and upload the file instead."}}
    at, _ = run({("POST", "/jobs"): (400, detail)})
    at.text_input[0].set_value("http://127.0.0.1/x").run()
    next(b for b in at.button if b.label == "Analyse this link").click().run()
    assert at.error[0].value == "The link could not be fetched." and "upload the file" in at.info[0].value


def test_ready_job_shows_the_summary_while_reports_are_still_being_built(run):
    routes = {("GET", "/jobs/j1"): (200, {"state": "running", "stage": "report", "ready": True,
                                          "stages_done": ["x"] * 11, "warnings": []}),
              ("GET", "/jobs/j1/result"): (200, RESULT)}
    at, calls = run(routes, "j1")
    assert not at.exception and at.header[0].value == "Q3 Planning"
    assert not at.sidebar.button[0].disabled and len(at.get("download_button")) == 0
    assert not any("/report/" in path for _, path, _ in calls)  # files are not asked for until they exist
