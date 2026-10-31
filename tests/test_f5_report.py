"""F5 gate: verification (judging, re-query, flags), diagram cleaning, report files, partial handling.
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

    def complete(self, model, system, user):
        self.calls += 1
        if self.down:
            raise AllProvidersDown("down")
        return self.verdicts.pop(0)


@pytest.fixture
def fake_retrieve(monkeypatch):
    monkeypatch.setattr(V.qa, "retrieve", lambda job_id, claim, k=6: [{"segs": SEGS}])


def test_supported_with_a_real_quote_is_high_confidence(monkeypatch, fake_retrieve):
    r = FakeRouter(V.Verdict(verdict="supported", quote="decided to launch the payments feature"))
    monkeypatch.setattr(V, "router", r)
    out = V.check_claim("j", "Launch on March 15")
    assert out["confidence"] == "high" and out["t"] == 5.0 and r.calls == 1  # no re-query needed


def test_supported_without_a_checkable_quote_is_downgraded_then_requeried(monkeypatch, fake_retrieve):
    r = FakeRouter(V.Verdict(verdict="supported", quote="they will absolutely launch it"),
                   V.Verdict(verdict="supported", quote="Sarah will prepare the migration plan"))
    monkeypatch.setattr(V, "router", r)
    out = V.check_claim("j", "Sarah owns the migration plan")
    assert r.calls == 2 and out["confidence"] == "high" and out["t"] == 10.0  # the wider re-query rescued it


def test_still_unsupported_after_requery_is_flagged_low_not_removed(monkeypatch, fake_retrieve):
    r = FakeRouter(V.Verdict(verdict="unsupported"), V.Verdict(verdict="unsupported"))
    monkeypatch.setattr(V, "router", r)
    out = V.check_claim("j", "The CEO resigned")
    assert r.calls == 2 and out["confidence"] == "low" and out["text"] == "The CEO resigned"


def test_requery_never_makes_a_result_worse(monkeypatch, fake_retrieve):
    good_partial = V.Verdict(verdict="partial", quote="Sarah will prepare the migration plan")
    r = FakeRouter(good_partial, V.Verdict(verdict="unsupported"))
    monkeypatch.setattr(V, "router", r)
    assert V.check_claim("j", "x y z")["confidence"] == "medium"


def test_verify_stage_marks_unchecked_when_models_are_down_and_job_is_partial(monkeypatch, fake_retrieve):
    monkeypatch.setattr(V, "router", FakeRouter(down=True))
    ctx = make_ctx()
    out = V.verify_stage(ctx)
    assert {p["confidence"] for p in out["key_points"]} == {"unverified"}
    assert out["summary_confidence"] == "unverified"
    assert not ctx.partial and not out.get("partial") and not out.get("warnings")  # verdicts are not shown, so no effect


def test_verify_stage_resumes_without_rechecking_saved_claims(monkeypatch, fake_retrieve):
    ok = V.Verdict(verdict="supported", quote="decided to launch the payments feature")
    r = FakeRouter(ok, ok)
    monkeypatch.setattr(V, "router", r)
    ctx = make_ctx()
    V.verify_stage(ctx)
    V.verify_stage(ctx)
    assert r.calls == 2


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
