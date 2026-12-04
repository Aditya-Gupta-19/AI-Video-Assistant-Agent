"""Speech-to-text providers. Each returns {"language": "en", "segments": [Segment, ...]} for one chunk,
timestamps relative to the chunk. Segment = start, end, text, logprob, no_speech, compression.
Order is Groq turbo, Groq large, local faster-whisper. Groq entries are skipped without a key."""
import threading
import time
import wave
from collections.abc import Callable
from pathlib import Path

import httpx
import numpy as np

from app.config import settings
from app.llm.privacy import private_var

GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
LANG_CODES = {"english": "en"}  # Groq reports the language name, faster-whisper the code
MAX_WAIT = 60  # longest Retry-After worth sleeping through before falling to the next provider


class ProviderError(Exception):
    """A provider could not transcribe this chunk (429, 5xx, timeout, bad reply): try the next one."""


def groq(model: str, wav: Path, prompt: str) -> dict:
    try:
        for last in (False, True):
            r = httpx.post(
                GROQ_URL,
                headers={"Authorization": f"Bearer {settings.groq_api_key}"},
                files={"file": (wav.name, wav.read_bytes(), "audio/wav")},
                # temperature 0 and no language: let the model say what it heard before we trust it
                data={"model": model, "response_format": "verbose_json", "temperature": "0", "prompt": prompt},
                timeout=120,
            )
            wait = float(r.headers.get("retry-after") or 0)
            if last or r.status_code != 429 or not 0 < wait <= MAX_WAIT:
                break
            time.sleep(wait)  # a short rate limit: waiting beats the far slower provider that comes next
        r.raise_for_status()
        body = r.json()
        segs = [{"start": s["start"], "end": s["end"], "text": s["text"].strip(), "logprob": s["avg_logprob"],
                 "no_speech": s["no_speech_prob"], "compression": s["compression_ratio"]}
                for s in body["segments"]]
    except (httpx.HTTPError, KeyError, ValueError) as e:  # ValueError covers bad JSON
        raise ProviderError(f"groq {model}: {e}") from e
    lang = str(body.get("language", "")).lower()
    return {"language": LANG_CODES.get(lang, lang), "segments": segs}


_model = None
_lock = threading.Lock()  # one local transcription at a time: the model is CPU-bound and not thread-safe


def local_model():
    """The shared faster-whisper model, loaded on first use. Call with `_lock` held."""
    global _model
    from faster_whisper import WhisperModel  # heavy import, only when the fallback is actually used

    if _model is None:
        _model = WhisperModel(settings.whisper_local_model, device="cpu", compute_type="int8",
                              download_root=str(settings.model_dir / "whisper"))
    return _model


def local(wav: Path, prompt: str) -> dict:
    with wave.open(str(wav)) as w:  # our chunks are 16 kHz mono 16-bit PCM already: no decoder needed
        audio = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768

    with _lock:
        model = local_model()
        segments, info = model.transcribe(
            audio, temperature=0, condition_on_previous_text=False,  # no looping on repeats
            initial_prompt=prompt or None, vad_filter=True,  # Silero VAD: only speech reaches Whisper
        )
        segs = [{"start": s.start, "end": s.end, "text": s.text.strip(), "logprob": s.avg_logprob,
                 "no_speech": s.no_speech_prob, "compression": s.compression_ratio} for s in segments]
    return {"language": info.language, "segments": segs}


def chain() -> list[tuple[str, Callable]]:
    """(name, fn(wav, prompt)) in fallback order."""
    out = []
    if settings.groq_api_key and not private_var.get():  # private job: local Whisper only
        out += [(f"groq:{m}", lambda w, p, m=m: groq(m, w, p)) for m in settings.groq_stt_models]
    return [*out, ("local", local)]
