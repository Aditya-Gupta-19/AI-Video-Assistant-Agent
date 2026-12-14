"""Language-model providers. Each is fn(system, user, schema) -> raw JSON text.
`schema` is the JSON schema of the wanted reply; hosted APIs get it in the prompt, Ollama enforces it.
Failures: RateLimited (429, retried with backoff) or ProviderError (anything else, falls back)."""
import json
import threading
from collections.abc import Callable

import httpx

from app.config import settings
from app.llm.privacy import private_var


class ProviderError(Exception):
    pass


class RateLimited(ProviderError):
    def __init__(self, msg: str, retry_after: float = 0):
        super().__init__(msg)
        self.retry_after = retry_after


def _post(url: str, **kw) -> dict:
    try:
        r = httpx.post(url, timeout=kw.pop("timeout", 120), **kw)
    except httpx.HTTPError as e:
        raise ProviderError(f"{url}: {e}") from e
    if r.status_code == 429:
        raise RateLimited(url, float(r.headers.get("retry-after", 0) or 0))
    try:
        r.raise_for_status()
        return r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise ProviderError(f"{url}: {e}") from e


def _with_schema(system: str, schema: dict) -> str:
    return f"{system}\n\nReply with ONLY a JSON object matching this JSON schema:\n{json.dumps(schema)}"


def _openai_compatible(url: str, key: str, model: str, system: str, user: str, schema: dict, **extra) -> str:
    body = _post(url, headers={"Authorization": f"Bearer {key}"}, json={
        "model": model, "temperature": 0, "response_format": {"type": "json_object"}, **extra,
        "messages": [{"role": "system", "content": _with_schema(system, schema)},
                     {"role": "user", "content": user}]})
    try:
        return body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as e:
        raise ProviderError(f"{url}: unexpected reply") from e


def groq(system: str, user: str, schema: dict, model: str | None = None, effort: str = "") -> str:
    model = model or settings.groq_llm_model
    extra = {"reasoning_effort": effort} if effort and model.startswith("openai/gpt-oss") else {}
    return _openai_compatible("https://api.groq.com/openai/v1/chat/completions",
                              settings.groq_api_key, model, system, user, schema, **extra)


def openrouter(system: str, user: str, schema: dict) -> str:
    return _openai_compatible("https://openrouter.ai/api/v1/chat/completions",
                              settings.openrouter_api_key, settings.openrouter_model, system, user, schema)


def gemini(system: str, user: str, schema: dict) -> str:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{settings.gemini_model}:generateContent"
    body = _post(url, headers={"x-goog-api-key": settings.gemini_api_key}, json={
        "systemInstruction": {"parts": [{"text": _with_schema(system, schema)}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}})
    try:
        return body["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError, TypeError) as e:
        raise ProviderError("gemini: unexpected reply") from e


_ollama_lock = threading.Lock()  # a CPU model answers one prompt at a time; parallel calls just queue


def ollama(system: str, user: str, schema: dict, *, interactive: bool = False) -> str:
    if not _ollama_lock.acquire(blocking=not interactive):
        raise ProviderError("ollama: busy")
    try:
        body = _post(f"{settings.ollama_url}/api/chat", timeout=25 if interactive else 900, json={
            "model": settings.ollama_model, "stream": False, "format": schema,
            "options": {"temperature": 0, "num_ctx": 8192},  # default 2048 would silently cut the prompt
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]})
    finally:
        _ollama_lock.release()
    try:
        return body["message"]["content"]
    except (KeyError, TypeError) as e:
        raise ProviderError("ollama: unexpected reply") from e


FAST_TASKS = ("map", "ask", "verify")  # bulky or latency-sensitive: the fast models go first


def available(task: str = "brief") -> list[tuple[str, Callable]]:
    """Fallback order for one kind of call. Every Groq model is its own entry ("groq:<model>") because Groq
    meters each model separately; then Gemini Flash, then OpenRouter free. Keyless ones are skipped.
    Ollama is for local use only: a private job, or an install with no hosted key at all. It is never a
    fallback for a hosted job, because a CPU model turns a short provider outage into minutes of waiting."""
    if private_var.get():  # private job: never reach a hosted provider, not even as a fallback
        return [("ollama", ollama)]
    fast = task in FAST_TASKS
    models = [*settings.groq_fast_models, settings.groq_llm_model] if fast else [
        settings.groq_llm_model, *settings.groq_fast_models]
    effort = settings.groq_reasoning_effort if fast else ""
    out: list[tuple[str, Callable]] = []
    if settings.groq_api_key:
        out += [(f"groq:{m}", lambda s, u, sc, m=m: groq(s, u, sc, m, effort)) for m in models]
    if settings.gemini_api_key:
        out.append(("gemini", gemini))
    if settings.openrouter_api_key:
        out.append(("openrouter", openrouter))
    return out or [("ollama", ollama)]


missing: list[str] = []  # configured model names the providers do not serve; filled at startup, shown at /stats


def check_models() -> list[str]:
    """Configured model names that no longer exist ("provider:model"). Free tiers retire models without
    notice, and a retired name fails every call. A provider that cannot be reached is skipped, not reported."""
    gone: list[str] = []

    def ids(url: str, **kw) -> set[str] | None:
        try:
            r = httpx.get(url, timeout=10, **kw)
            r.raise_for_status()
            return {m.get("id") or m.get("name", "").removeprefix("models/") for m in
                    r.json().get("data") or r.json().get("models") or []}
        except (httpx.HTTPError, ValueError, AttributeError):
            return None

    if settings.groq_api_key:
        have = ids("https://api.groq.com/openai/v1/models", headers={"Authorization": f"Bearer {settings.groq_api_key}"})
        wanted = [settings.groq_llm_model, *settings.groq_fast_models, *settings.groq_stt_models]
        gone += [f"groq:{m}" for m in wanted if have is not None and m not in have]
    if settings.gemini_api_key:
        have = ids("https://generativelanguage.googleapis.com/v1beta/models?pageSize=1000",
                   headers={"x-goog-api-key": settings.gemini_api_key})
        if have is not None and settings.gemini_model not in have:
            gone.append(f"gemini:{settings.gemini_model}")
    if settings.openrouter_api_key:
        have = ids("https://openrouter.ai/api/v1/models")
        if have is not None and settings.openrouter_model not in have:
            gone.append(f"openrouter:{settings.openrouter_model}")
    missing[:] = gone
    return gone
