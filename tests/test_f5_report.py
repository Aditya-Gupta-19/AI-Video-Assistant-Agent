"""F5 gate: verification (one batched judgement, quote check, flags), diagram cleaning, report files, partial handling.
Tests that draw or build files need Graphviz and WeasyPrint's native libraries; they run in the Docker test image."""
import io
import shutil

import pytest
from fastapi.testclient import TestClient

from app.db import queue
from app.llm.router import AllProvidersDown
from app.main import app
from app.report import diagrams as dg
from app.report import documents as doc
from app.report import stages as rep
from app.report import verify as V
from app.worker.runner import JobCtx


def _weasyprint_ok() -> bool:
    try:
        import weasyprint  # noqa: F401
        return True
    except (ImportError, OSError):  # OSError: native pango/gobject libraries missing
        return False


needs_render = pytest.mark.skipif(not (shutil.which("dot") and _weasyprint_ok()),
                                  reason="needs Graphviz + WeasyPrint (run in the Docker test image)")

SEGS = [{"start": float(i * 5), "end": i * 5 + 5.0, "text": t} for i, t in enumerate([
    "Welcome to the planning meeting.", "We decided to launch the payments feature on March 15.",
    "Sarah will prepare the migration plan by next Friday.", "Can the legacy API be retired this year?",
    "The budget is one point two million dollars."])]


def item(text, quote, t, owner=None):
    return {"text": text, "quote": quote, "t": t, "owner": owner}


BRIEF = {
    "basic_mode": False, "title": "Planning meeting", "summary": "They planned a launch.",
    "aim": "Agree the payments launch date and who does what.", "approach": ["Review", "Scenario"],
    "flow": ["Incident review", "Launch date", "Owners"],
    "key_points": ["Launch on March 15", "Sarah owns the migration plan"], "keywords": ["payments", "migration"],
    "decisions": [item("Launch payments on March 15", "decided to launch the payments feature", 5.0)],
    "actions": [item("Prepare migration plan", "Sarah will prepare the migration plan", 10.0, "Sarah")],
    "questions": [item("Retire legacy API?", "legacy API be retired", 15.0)],
    "facts": [item("Budget", "one point two million dollars", 20.0)], "warnings": [],
}
VERIFY = {"key_points": [{"text": "Launch on March 15", "verdict": "supported", "t": 5.0, "quote": "q",
                          "confidence": "high"},
                         {"text": "Sarah owns the migration plan", "verdict": "partial", "t": 10.0, "quote": "q",
                          "confidence": "medium"}], "summary_confidence": "medium", "warnings": []}


def make_ctx(brief=BRIEF, verify=VERIFY):
    job_id = queue.enqueue({})
    ctx = JobCtx(job=queue.get_job(job_id), workdir=None)
    ctx.results.update({"reduce": brief, "verify": verify, "merge": {"segments": SEGS}})
    return ctx


# ---- verification ----------------------------------------------------------------------------------

class FakeRouter:
    def __init__(self, *verdicts, down=False):
        self.verdicts, self.down, self.calls = list(verdicts), down, 0

    def complete(self, model, system, user, task=None):
        self.calls += 1
        if self.down:
            raise AllProvidersDown("down")
        return self.verdicts.pop(0)


@pytest.fixture
def fake_retrieve(monkeypatch):
    monkeypatch.setattr(V.qa, "retrieve", lambda job_id, claim, k=6: [{"segs": SEGS}])


def verdicts(*pairs):
    return V.Verdicts(verdicts=[V.Verdict(verdict=v, quote=q) for v, q in pairs])


def test_all_key_points_are_judged_in_one_call(monkeypatch, fake_retrieve):
    r = FakeRouter(verdicts(("supported", "decided to launch the payments feature"),
                            ("partial", "Sarah will prepare the migration plan")))
    monkeypatch.setattr(V, "router", r)
    out = V.verify_stage(make_ctx())
    assert r.calls == 1
    assert [(p["confidence"], p["t"]) for p in out["key_points"]] == [("high", 5.0), ("medium", 10.0)]
    assert out["summary_confidence"] == "medium"


def test_supported_without_a_checkable_quote_is_downgraded(monkeypatch, fake_retrieve):
    monkeypatch.setattr(V, "router", FakeRouter(verdicts(("supported", "they will absolutely launch it"),
                                                         ("supported", "Sarah will prepare the migration plan"))))
    out = V.verify_stage(make_ctx())
    assert [p["verdict"] for p in out["key_points"]] == ["partial", "supported"]


def test_a_cited_quote_counts_as_evidence_even_when_retrieval_misses_it(monkeypatch):
    monkeypatch.setattr(V.qa, "retrieve", lambda job_id, claim, k=6: [])  # nothing retrieved
    brief = {**BRIEF, "key_points": ["The budget is 1.2 million"],
             "key_point_evidence": [[{"t": 20.0, "quote": "one point two million dollars"}]]}
    monkeypatch.setattr(V, "router", FakeRouter(verdicts(("supported", "one point two million dollars"))))
    out = V.verify_stage(make_ctx(brief=brief))
    assert out["key_points"][0]["verdict"] == "supported" and out["key_points"][0]["t"] == 20.0


def test_a_claim_with_no_evidence_is_unsupported_and_one_the_model_skipped_is_unchecked(monkeypatch):
    monkeypatch.setattr(V.qa, "retrieve", lambda job_id, claim, k=6: [{"segs": SEGS}] if "Launch" in claim else [])
    monkeypatch.setattr(V, "router", FakeRouter(V.Verdicts(verdicts=[])))  # the model returned no verdicts
    out = V.verify_stage(make_ctx())
    assert [p["verdict"] for p in out["key_points"]] == ["unchecked", "unsupported"]


def test_an_unsupported_key_point_is_left_out_of_what_the_user_sees():
    from app.qa.stages import checked_brief

    verify = {"key_points": [{"text": "Launch on March 15", "verdict": "supported"},
                             {"text": "Sarah owns the migration plan", "verdict": "unsupported"}]}
    assert checked_brief(BRIEF, verify)["key_points"] == ["Launch on March 15"]
    assert checked_brief(BRIEF, None) is BRIEF and checked_brief(BRIEF, VERIFY) is BRIEF  # partial is kept


def test_verify_stage_marks_unchecked_when_models_are_down_and_job_is_not_partial(monkeypatch, fake_retrieve):
    monkeypatch.setattr(V, "router", FakeRouter(down=True))
    ctx = make_ctx()
    out = V.verify_stage(ctx)
    assert {p["confidence"] for p in out["key_points"]} == {"unverified"}
    assert out["summary_confidence"] == "unverified"
    assert not ctx.partial and not out.get("partial") and not out.get("warnings")  # key points stay as written


def test_basic_mode_skips_verification(monkeypatch):
    monkeypatch.setattr(V, "router", FakeRouter(down=True))
    ctx = make_ctx(brief={**BRIEF, "basic_mode": True, "key_points": []})
    out = V.verify_stage(ctx)
    assert out["key_points"] == [] and out["summary_confidence"] == "unverified" and not ctx.partial


@pytest.mark.parametrize("confs, expected", [
    (["high", "high"], "high"), (["high", "low"], "medium"), (["low", "low", "high"], "low"),
    (["high", "unverified"], "unverified"), ([], "unverified")])
def test_summary_confidence(confs, expected):
    assert V.summary_confidence([{"confidence": c} for c in confs]) == expected


# ---- documents (escaping needs no native libs) -----------------------------------------------------

def report_dict(**over):
    r = {"title": "T", "aim": "A", "approach": ["Definitions", "Examples"], "key_points": ["p"], "images": {},
         "warnings": [], **{k: BRIEF[k] for k in ("decisions", "facts")}}
    return {**r, **over}


def test_html_escapes_everything_that_came_from_the_video_or_model():
    evil = "<script>alert(1)</script>"
    html = doc.html_of(report_dict(title=evil, aim=evil, approach=[evil], warnings=[evil],
                                   facts=[item(evil, "q", 1.0)], key_points=[evil], decisions=[item(evil, "q", 1.0)]))
    assert "<script>" not in html and "&lt;script&gt;" in html


def test_report_has_exactly_the_requested_sections_and_nothing_else():
    html = doc.html_of(report_dict())
    for wanted in ("Key points", "Important decisions", "Key facts", "Explained through: Definitions · Examples"):
        assert wanted in html
    for unwanted in ("Transcript", "Timeline", "Actions", "Open questions", "confirmed", "00:05", "decided to launch"):
        assert unwanted not in html  # no transcript, quotes, timestamps, confidence legend or extra sections
    assert "<h2>Flow of the video</h2>" not in html  # no flow diagram supplied


def test_report_says_so_when_the_video_has_no_decision():
    assert doc.NO_DECISION in doc.html_of(report_dict(decisions=[]))


def test_report_shows_only_the_capped_number_of_items():
    many = [item(f"Decision {i}", "q", i) for i in range(30)]
    html = doc.html_of(report_dict(decisions=many))
    assert "Decision 4" in html and "Decision 5" not in html  # CAPS["decisions"] is 5


def test_pptx_is_one_slide_whatever_the_amount_of_content():
    from pptx import Presentation
    many = [item(f"Fact {i}", "q", i) for i in range(15)]
    prs = Presentation(io.BytesIO(doc.build_pptx(report_dict(decisions=many, facts=many, key_points=["k"] * 15))))
    assert len(prs.slides) == 1
    assert all(sh.left + sh.width <= prs.slide_width and sh.top + sh.height <= prs.slide_height
               for sh in prs.slides[0].shapes)


# ---- rendering (Docker image) ----------------------------------------------------------------------

@needs_render
def test_flow_diagram_renders_a_png_and_dot_labels_cannot_inject():
    nasty = 'x" -> y; evil [label="'
    assert dg.flow_png(["Plan", nasty, "Ship"])[1:4] == b"PNG"  # a PNG starts with a non-ASCII byte, then PNG


@needs_render
def test_pdf_is_a_real_pdf_with_the_flow_image():
    raw = doc.build_pdf(report_dict(images={"flow": dg.flow_png(["a", "b", "c"])}))
    assert raw.startswith(b"%PDF") and len(raw) > 5000


@needs_render
def test_pdf_is_exactly_one_page_even_with_maximum_content():
    from weasyprint import HTML

    long = "word " * 80
    many = [item(long, "q", i, "Sarah") for i in range(30)]
    r = report_dict(aim=long * 10, key_points=[long] * 30, decisions=many, facts=many, approach=["x" * 30] * 9,
                    images={"flow": dg.flow_png([f"a long step number {i} of the flow" for i in range(8)])},
                    warnings=["w"])
    assert len(HTML(string=doc.html_of(r)).render().pages) == 1


@needs_render
def test_report_stage_stores_both_files_and_api_serves_them():
    ctx = make_ctx()
    out = rep.report_stage(ctx)
    assert out["files"] == ["pdf", "pptx"] and out["diagrams"] == ["flow"]
    assert not ctx.partial and not out.get("partial")
    queue.finish(ctx.job["id"])
    with TestClient(app) as c:
        pdf = c.get(f"/jobs/{ctx.job['id']}/report/pdf")
        assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF") and pdf.headers["content-type"] == "application/pdf"
        assert c.get(f"/jobs/{ctx.job['id']}/report/pptx").content[:2] == b"PK"
        assert c.get(f"/jobs/{ctx.job['id']}/report/exe").status_code == 404


@needs_render
def test_failed_diagram_is_skipped_and_job_finishes_partial(monkeypatch):
    monkeypatch.setattr(dg, "flow_png", lambda steps: (_ for _ in ()).throw(RuntimeError("graphviz broke")))
    ctx = make_ctx()
    out = rep.report_stage(ctx)
    assert out["diagrams"] == [] and ctx.partial and out["partial"] and any("flow" in w for w in out["warnings"])
    assert out["files"] == ["pdf", "pptx"]  # the rest of the report was still built


@needs_render
def test_too_few_steps_means_no_diagram_and_no_failure():
    ctx = make_ctx(brief={**BRIEF, "flow": ["only", "two"]})
    out = rep.report_stage(ctx)
    assert out["diagrams"] == [] and not ctx.partial and out["files"] == ["pdf", "pptx"]


def test_nothing_deliverable_raises_so_the_job_retries(monkeypatch):
    def boom(r):
        raise RuntimeError("no libs")

    monkeypatch.setattr(rep, "build_pdf", boom)
    monkeypatch.setattr(rep, "build_pptx", boom)
    monkeypatch.setattr(dg, "flow_png", lambda steps: b"png")
    with pytest.raises(RuntimeError):
        rep.report_stage(make_ctx())
