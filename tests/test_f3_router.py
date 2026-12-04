"""F3a gate: router fallback order, 429 backoff, schema repair, rate limits, circuit breaker, all-down."""
import pytest
from pydantic import BaseModel

from app.config import settings
from app.llm import providers
from app.llm.router import AllProvidersDown, Router


class Out(BaseModel):
    answer: str


def router_of(*chain, sleeps=None):
    return Router(chain=lambda task="brief": list(chain), sleep=(sleeps.append if sleeps is not None else lambda s: None))


def ok(text="hi"):
    return lambda s, u, sc: f'{{"answer": "{text}"}}'


def boom(s, u, sc):
    raise providers.ProviderError("down")


def test_first_working_provider_wins_and_order_is_kept():
    r = router_of(("a", boom), ("b", ok("from b")), ("c", ok("from c")))
    assert r.complete(Out, "sys", "user").answer == "from b"
    assert r.counters["a.fallback"] == 1 and r.counters["c.calls"] == 0


def test_429_backs_off_then_succeeds_on_same_provider():
    calls, sleeps = [], []

    def flaky(s, u, sc):
        calls.append(1)
        if len(calls) < 3:
            raise providers.RateLimited("429")
        return '{"answer": "ok"}'

    r = router_of(("a", flaky), ("b", ok("b")), sleeps=sleeps)
    assert r.complete(Out, "", "").answer == "ok"
    assert sleeps == [1, 2] and r.counters["a.429"] == 2


def test_persistent_429_falls_to_next_provider():
    def limited(s, u, sc):
        raise providers.RateLimited("429")

    r = router_of(("a", limited), ("b", ok("b")))
    assert r.complete(Out, "", "").answer == "b" and r.counters["a.429"] == 3


def test_long_retry_after_does_not_sleep_it_out():
    sleeps = []

    def limited(s, u, sc):
        raise providers.RateLimited("429", retry_after=3600)

    r = router_of(("a", limited), ("b", ok("b")), sleeps=sleeps)
    assert r.complete(Out, "", "").answer == "b" and sleeps == []


def test_invalid_json_gets_one_repair_then_falls_back():
    replies = iter(["not json", '{"answer": "fixed"}'])
    r = router_of(("a", lambda s, u, sc: next(replies)), ("b", ok("b")))
    assert r.complete(Out, "", "").answer == "fixed" and r.counters["a.invalid"] == 1

    always_bad = router_of(("a", lambda s, u, sc: "{}"), ("b", ok("b")))
    assert always_bad.complete(Out, "", "").answer == "b"  # repair failed too: next provider


def test_repair_prompt_carries_the_error():
    seen = []

    def fn(s, u, sc):
        seen.append(u)
        return "nope" if len(seen) == 1 else '{"answer": "x"}'

    router_of(("a", fn)).complete(Out, "", "original")
    assert seen[0] == "original" and "invalid" in seen[1] and seen[1].startswith("original")


def test_rpm_limit_skips_provider(monkeypatch):
    monkeypatch.setattr(settings, "llm_limits", {"a": (2, 0)})
    r = router_of(("a", ok("a")), ("b", ok("b")))
    got = [r.complete(Out, "", "").answer for _ in range(3)]
    assert got == ["a", "a", "b"]


def test_daily_cap_skips_provider(monkeypatch):
    monkeypatch.setattr(settings, "llm_limits", {"a": (0, 1)})
    r = router_of(("a", ok("a")), ("b", ok("b")))
    assert [r.complete(Out, "", "").answer for _ in range(2)] == ["a", "b"]


def test_circuit_opens_after_repeated_failures_and_stops_calling(monkeypatch):
    monkeypatch.setattr(settings, "breaker_failures", 2)
    calls = []

    def bad(s, u, sc):
        calls.append(1)
        raise providers.ProviderError("down")

    r = router_of(("a", bad), ("b", ok("b")))
    for _ in range(4):
        assert r.complete(Out, "", "").answer == "b"
    assert len(calls) == 2  # opened after 2 failures; calls 3 and 4 never reached it


def test_all_down_raises():
    with pytest.raises(AllProvidersDown):
        router_of(("a", boom), ("b", boom)).complete(Out, "", "")


def keys(monkeypatch, groq="", gemini="", openrouter=""):
    monkeypatch.setattr(settings, "groq_api_key", groq)
    monkeypatch.setattr(settings, "gemini_api_key", gemini)
    monkeypatch.setattr(settings, "openrouter_api_key", openrouter)


def test_hosted_chain_skips_keyless_providers_and_never_includes_ollama(monkeypatch):
    keys(monkeypatch, gemini="k")
    assert [n for n, _ in providers.available()] == ["gemini"]


def test_with_no_hosted_key_at_all_the_local_model_is_used(monkeypatch):
    keys(monkeypatch)
    assert [n for n, _ in providers.available()] == ["ollama"]


def test_each_groq_model_is_its_own_entry_and_the_task_sets_the_order(monkeypatch):
    keys(monkeypatch, groq="k")
    monkeypatch.setattr(settings, "groq_llm_model", "big")
    monkeypatch.setattr(settings, "groq_fast_models", ["fast1", "fast2"])
    assert [n for n, _ in providers.available("brief")] == ["groq:big", "groq:fast1", "groq:fast2"]
    for task in ("map", "ask", "verify"):
        assert [n for n, _ in providers.available(task)] == ["groq:fast1", "groq:fast2", "groq:big"]


def test_tokens_per_minute_budget_moves_calls_to_the_next_model(monkeypatch):
    monkeypatch.setattr(settings, "llm_limits", {"groq": (0, 0, 2500)})  # each call is estimated at ~1,000 tokens
    r = router_of(("groq:a", ok("a")), ("groq:b", ok("b")))
    assert [r.complete(Out, "", "").answer for _ in range(4)] == ["a", "a", "b", "b"]  # one budget per model


def test_rate_limit_closes_the_model_without_tripping_the_breaker(monkeypatch):
    monkeypatch.setattr(settings, "breaker_failures", 1)
    calls = []

    def limited(s, u, sc):
        calls.append(1)
        raise providers.RateLimited("429", retry_after=30)

    r = router_of(("a", limited), ("b", ok("b")))
    assert [r.complete(Out, "", "").answer for _ in range(3)] == ["b", "b", "b"]
    assert len(calls) == 1  # closed until its Retry-After, not hammered again
    assert r._state["a"].open_until == 0  # a rate limit is not a failure


def test_when_every_provider_is_only_rate_limited_it_waits_and_tries_again():
    sleeps, state = [], {"limited": True}

    def a(s, u, sc):
        if state["limited"]:
            raise providers.RateLimited("429", retry_after=30)
        return '{"answer": "a"}'

    def sleep(secs):
        sleeps.append(secs)
        state["limited"] = False
        r._state["a"].limited_until = 0  # the wait is over

    r = Router(chain=lambda task="brief": [("a", a)], sleep=sleep)
    assert r.complete(Out, "", "").answer == "a"
    assert len(sleeps) == 1 and 29 < sleeps[0] < 32


def test_a_rate_limit_longer_than_the_cap_is_not_waited_out():
    sleeps = []

    def limited(s, u, sc):
        raise providers.RateLimited("429", retry_after=3600)

    with pytest.raises(AllProvidersDown):
        router_of(("a", limited), sleeps=sleeps).complete(Out, "", "")
    assert sleeps == []


def test_retired_model_names_are_reported(monkeypatch):
    import httpx

    keys(monkeypatch, groq="k")
    monkeypatch.setattr(settings, "groq_llm_model", "gone-model")
    monkeypatch.setattr(settings, "groq_fast_models", ["fast"])
    monkeypatch.setattr(settings, "groq_stt_models", ["whisper"])
    body = {"data": [{"id": "fast"}, {"id": "whisper"}]}
    monkeypatch.setattr(providers.httpx, "get",
                        lambda url, **kw: httpx.Response(200, json=body, request=httpx.Request("GET", url)))
    assert providers.check_models() == ["groq:gone-model"] and providers.missing == ["groq:gone-model"]

    def down(url, **kw):
        raise httpx.ConnectError("no network")

    monkeypatch.setattr(providers.httpx, "get", down)
    assert providers.check_models() == []  # an unreachable provider is not reported as a missing model


def test_low_reasoning_effort_is_sent_only_to_models_that_take_it(monkeypatch):
    import httpx

    sent = []

    def post(url, **kw):
        sent.append(kw["json"])
        body = {"choices": [{"message": {"content": "{}"}}]}
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(providers.httpx, "post", post)
    providers.groq("s", "u", {}, "openai/gpt-oss-20b", "low")
    providers.groq("s", "u", {}, "qwen/qwen3.8-27b", "low")
    assert sent[0]["reasoning_effort"] == "low" and "reasoning_effort" not in sent[1]


def test_hosted_provider_reply_parsing(monkeypatch):
    import httpx

    def post(url, **kw):
        body = {"choices": [{"message": {"content": '{"answer": "g"}'}}]}
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(providers.httpx, "post", post)
    monkeypatch.setattr(settings, "groq_api_key", "k")
    assert providers.groq("s", "u", {}) == '{"answer": "g"}'
