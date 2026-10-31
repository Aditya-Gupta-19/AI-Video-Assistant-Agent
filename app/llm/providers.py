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


def _openai_compatible(url: str, key: str, model: str, system: str, user: str, schema: dict) -> str:
    body = _post(url, headers={"Authorization": f"Bearer {key}"}, json={
        "model": model, "temperature": 0, "response_format": {"type": "json_object"},
        "messages": [{"role": "system", "content": _with_schema(system, schema)},
                     {"role": "user", "content": user}]})
    try:
        return body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as e:
        raise ProviderError(f"{url}: unexpected reply") from e


def groq(system: str, user: str, schema: dict) -> str:
    return _openai_compatible("https://api.groq.com/openai/v1/chat/completions",
                              settings.groq_api_key, settings.groq_llm_model, system, user, schema)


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


def ollama(system: str, user: str, schema: dict) -> str:
    with _ollama_lock:
        body = _post(f"{settings.ollama_url}/api/chat", timeout=900, json={
            "model": settings.ollama_model, "stream": False, "format": schema,
            "options": {"temperature": 0, "num_ctx": 8192},  # default 2048 would silently cut the prompt
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]})
    try:
        return body["message"]["content"]
    except (KeyError, TypeError) as e:
        raise ProviderError("ollama: unexpected reply") from e


def available() -> list[tuple[str, Callable]]:
    """Fallback order: Groq 70B class, Gemini Flash, OpenRouter free, local Ollama. Keyless ones are skipped."""
    if private_var.get():  # private job: never reach a hosted provider, not even as a fallback
        return [("ollama", ollama)]
    keyed = [("groq", settings.groq_api_key, groq), ("gemini", settings.gemini_api_key, gemini),
             ("openrouter", settings.openrouter_api_key, openrouter)]
    return [(n, fn) for n, key, fn in keyed if key] + [("ollama", ollama)]
