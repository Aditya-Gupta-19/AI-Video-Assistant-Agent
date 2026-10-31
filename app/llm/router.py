"""One door for every language-model call: provider order, rate limits, backoff on 429,
a circuit breaker, and a schema check with one repair attempt before falling to the next provider."""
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
MAX_RETRY_WAIT = 20  # never sleep longer than this on a Retry-After; fall back instead


class AllProvidersDown(Exception):
    pass


class _State:
    def __init__(self):
        self.recent: deque[float] = deque()  # call times within the last minute
        self.today = 0
        self.day = time.strftime("%Y-%m-%d")
        self.fails = 0
        self.open_until = 0.0


class Router:
    def __init__(self, chain: Callable[[], list[tuple[str, Callable]]] = providers.available,
                 sleep: Callable[[float], None] = time.sleep, counters: Counter | None = None):
        self._chain, self._sleep = chain, sleep
        self._state: dict[str, _State] = {}
        self._lock = threading.Lock()
        # "<provider>.calls", ".429", ".fallback", ".invalid"; the shared one is shown at /stats
        self.counters: Counter = Counter() if counters is None else counters

    # ponytail: limits and breaker are per process and reset on restart; persist them if workers multiply.
    def _admit(self, name: str) -> bool:
        rpm, daily = settings.llm_limits.get(name, (0, 0))
        now = time.monotonic()
        with self._lock:
            st = self._state.setdefault(name, _State())
            if now < st.open_until:
                return False
            if st.day != time.strftime("%Y-%m-%d"):
                st.day, st.today = time.strftime("%Y-%m-%d"), 0
            while st.recent and now - st.recent[0] > 60:
                st.recent.popleft()
            if (rpm and len(st.recent) >= rpm) or (daily and st.today >= daily):
                return False
            st.recent.append(now)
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

    def complete(self, model: type[T], system: str, user: str) -> T:
        schema = model.model_json_schema()
        for name, fn in self._chain():
            if not self._admit(name):
                self.counters[f"{name}.fallback"] += 1
                continue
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
            except (providers.ProviderError, ValidationError) as e:
                self.counters[f"{name}.fallback"] += 1
                self._record(name, False)
                log.warning("provider failed, falling back",
                            extra={"extra_fields": {"provider": name, "err": str(e)[:200]}})
        raise AllProvidersDown("no language model answered")


router = Router(counters=metrics.counters)
