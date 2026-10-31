"""F3a gate: router fallback order, 429 backoff, schema repair, rate limits, circuit breaker, all-down."""
import pytest
from pydantic import BaseModel

from app.config import settings
from app.llm import providers
from app.llm.router import AllProvidersDown, Router


class Out(BaseModel):
    answer: str


def router_of(*chain, sleeps=None):
    return Router(chain=lambda: list(chain), sleep=(sleeps.append if sleeps is not None else lambda s: None))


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


def test_chain_skips_keyless_providers_and_ends_with_ollama(monkeypatch):
    monkeypatch.setattr(settings, "groq_api_key", "")
    monkeypatch.setattr(settings, "gemini_api_key", "k")
    monkeypatch.setattr(settings, "openrouter_api_key", "")
    assert [n for n, _ in providers.available()] == ["gemini", "ollama"]


def test_hosted_provider_reply_parsing(monkeypatch):
    import httpx

    def post(url, **kw):
        body = {"choices": [{"message": {"content": '{"answer": "g"}'}}]}
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(providers.httpx, "post", post)
    monkeypatch.setattr(settings, "groq_api_key", "k")
    assert providers.groq("s", "u", {}) == '{"answer": "g"}'
