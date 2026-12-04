"""One door for every language-model call: provider order per task, rate limits (requests and tokens),
backoff on 429, a circuit breaker, and a schema check with one repair attempt before the next provider.

A rate limit is not a failure: the limited model is closed until the provider says it reopens and the call
moves to the next one. If every provider is only rate-limited, the router waits for the first to reopen
(up to MAX_WAIT) and goes round once more before giving up."""
import logging
import threading
import time
from collections import Counter, deque
from collections.abc import Callable
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from app.config import settings
from app.llm import providers
from app.obs import metrics

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)
MAX_RETRY_WAIT = 2  # a 429 that clears this fast is retried on the same model; anything longer moves on
MAX_WAIT = 60  # longest sleep for a rate limit to clear when no provider is free
REPLY_TOKENS = 1000  # allowance for the reply when estimating what a call costs against tokens/minute


class AllProvidersDown(Exception):
    pass


class _State:
    def __init__(self):
        self.recent: deque[tuple[float, int]] = deque()  # (call time, estimated tokens) within the last minute
        self.today = 0
        self.day = time.strftime("%Y-%m-%d")
        self.fails = 0
        self.open_until = 0.0  # circuit breaker: repeated failures
        self.limited_until = 0.0  # the provider answered 429 and said when to come back
        self.full = False  # the last call was refused because this minute's requests or tokens are used up


def _limits(name: str) -> tuple[int, int, int]:
    """(requests/min, requests/day, tokens/min) for "groq:<model>" or "gemini"; 0 = unlimited."""
    rpm, daily, *rest = settings.llm_limits.get(name.split(":")[0], (0, 0))
    return rpm, daily, rest[0] if rest else 0


class Router:
    def __init__(self, chain: Callable[[str], list[tuple[str, Callable]]] = providers.available,
                 sleep: Callable[[float], None] = time.sleep, counters: Counter | None = None):
        self._chain, self._sleep = chain, sleep
        self._state: dict[str, _State] = {}
        self._lock = threading.Lock()
        # "<provider>.calls", ".429", ".fallback", ".invalid"; the shared one is shown at /stats
        self.counters: Counter = Counter() if counters is None else counters

    # ponytail: limits and breaker are per process and reset on restart; persist them if workers multiply.
    def _admit(self, name: str, tokens: int) -> bool:
        rpm, daily, tpm = _limits(name)
        now = time.monotonic()
        with self._lock:
            st = self._state.setdefault(name, _State())
            if now < st.open_until or now < st.limited_until:
                return False
            if st.day != time.strftime("%Y-%m-%d"):
                st.day, st.today = time.strftime("%Y-%m-%d"), 0
            while st.recent and now - st.recent[0][0] > 60:
                st.recent.popleft()
            st.full = bool((rpm and len(st.recent) >= rpm) or (tpm and sum(t for _, t in st.recent) + tokens > tpm))
            if st.full or (daily and st.today >= daily):
                return False
            st.recent.append((now, tokens))
            st.today += 1
            return True

    def _record(self, name: str, ok: bool) -> None:
        with self._lock:
            st = self._state[name]
            st.fails = 0 if ok else st.fails + 1
            if st.fails >= settings.breaker_failures:
                st.open_until = time.monotonic() + settings.breaker_seconds
                st.fails = 0
                log.warning("circuit opened", extra={"extra_fields": {"provider": name}})

    def _reopens_in(self, names: list[str]) -> float | None:
        """Seconds until the first rate-limited provider is usable again; None if none is merely rate-limited."""
        now = time.monotonic()
        waits = []
        with self._lock:
            for name in names:
                st = self._state.get(name)
                if st is None or now < st.open_until:
                    continue  # never tried, or broken: waiting will not help
                if now < st.limited_until:
                    waits.append(st.limited_until - now)
                elif st.full and st.recent:  # frees up as the oldest call leaves the one-minute window
                    waits.append(st.recent[0][0] + 60 - now)
        return min(waits) if waits else None

    def _call(self, name: str, fn: Callable, system: str, user: str, schema: dict) -> str:
        for attempt in range(3):  # backoff on 429: 1 s, 2 s, then give up on this provider
            try:
                self.counters[f"{name}.calls"] += 1
                return fn(system, user, schema)
            except providers.RateLimited as e:
                self.counters[f"{name}.429"] += 1
                wait = e.retry_after or 2**attempt
                if attempt == 2 or wait > MAX_RETRY_WAIT:
                    raise
                self._sleep(wait)
        raise AssertionError("unreachable")

    def _try(self, name: str, fn: Callable, model: type[T], system: str, user: str, schema: dict) -> T | None:
        try:
            raw = self._call(name, fn, system, user, schema)
            try:
                out = model.model_validate_json(raw)
            except ValidationError as e:
                self.counters[f"{name}.invalid"] += 1
                repair = f"{user}\n\nYour previous reply was invalid ({str(e)[:300]}). Return only valid JSON."
                out = model.model_validate_json(self._call(name, fn, system, repair, schema))
            self._record(name, True)
            return out
        except providers.RateLimited as e:  # not a failure: close this model until it reopens, use the next
            with self._lock:
                self._state[name].limited_until = time.monotonic() + (e.retry_after or 5)
        except (providers.ProviderError, ValidationError) as e:
            self._record(name, False)
            log.warning("provider failed, falling back", extra={"extra_fields": {"provider": name, "err": str(e)[:200]}})
        self.counters[f"{name}.fallback"] += 1
        return None

    def complete(self, model: type[T], system: str, user: str, task: str = "brief") -> T:
        schema = model.model_json_schema()
        tokens = (len(system) + len(user)) // 4 + REPLY_TOKENS
        chain = self._chain(task)
        for last_round in (False, True):
            for name, fn in chain:
                if not self._admit(name, tokens):
                    self.counters[f"{name}.fallback"] += 1
                    continue
                out = self._try(name, fn, model, system, user, schema)
                if out is not None:
                    return out
            wait = self._reopens_in([n for n, _ in chain])
            if last_round or wait is None or wait > MAX_WAIT:
                break
            log.info("all providers rate-limited; waiting", extra={"extra_fields": {"secs": round(wait, 1)}})
            self._sleep(max(wait, 0) + 0.5)
        raise AllProvidersDown("no language model answered")


router = Router(counters=metrics.counters)
