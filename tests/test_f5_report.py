"""Report evidence verification and fallback tests."""

import pytest

from app.db import queue
from app.llm.router import AllProvidersDown
from app.report import verify as V
from app.worker.runner import JobCtx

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


# ---- rendering (Docker image) ----------------------------------------------------------------------
