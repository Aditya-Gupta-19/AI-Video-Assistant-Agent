"""Selected-source evidence and answers for authenticated workspace Chat."""

import re
from dataclasses import dataclass
from uuid import UUID

from pydantic import BaseModel, Field

from app.config import settings
from app.llm.privacy import private_var
from app.llm.router import AllProvidersDown, router
from app.report.verify import judge_all
from app.summarize.stages import SAFETY, _safe

STOP = {
    "a", "an", "and", "are", "as", "at", "be", "can", "could", "did", "do", "does", "for", "from",
    "how", "i", "in", "is", "it", "me", "of", "on", "or", "over", "please", "should", "show", "tell",
    "that", "the", "their", "them", "then", "there", "these", "this", "to", "up", "was", "were", "what",
    "when", "where", "which", "who", "why", "will", "with", "would", "you", "your", "video", "recording",
    "explain", "compare", "describe", "summarize", "detail", "also",
}


def terms(text: str) -> set[str]:
    return set(re.findall(r"\b[a-z0-9]{2,}\b", text.lower())) - STOP


@dataclass(frozen=True)
class Passage:
    source_id: UUID
    name: str
    start_ms: int
    end_ms: int
    quote: str

    def public(self) -> dict:
        return {"source_id": str(self.source_id), "source_name": self.name, "start_ms": self.start_ms,
                "end_ms": self.end_ms, "quote": self.quote}


class Answer(BaseModel):
    answer: str = Field(min_length=1, max_length=4000)
    evidence: list[int] = Field(max_length=12)


def rank(question: str, history: list[dict], sources: list[dict]) -> list[Passage]:
    query = terms(question)
    follow_up = question.lower().startswith(("what about", "why", "how", "explain that", "go deeper", "tell me more"))
    prior = terms(history[-1]["question"]) if follow_up and history else set()
    broad = bool(re.search(r"\b(summarize|summary|overview|main points|key points)\b", question.lower()))
    evidence = []
    for source in sources:
        candidates = []
        for cue in source["segments"]:
            start, end = cue["start_ms"], cue["end_ms"]
            text = " ".join(cue["text"].split())[:480]
            if not text or not 0 <= start < end:
                continue
            tokens = terms(text)
            score = 3 * len(tokens & query) + len(tokens & prior)
            if score or broad:
                candidates.append((-score, start, Passage(source["id"], source["name"], start, end, text)))
        evidence.extend(cue for _, _, cue in sorted(candidates, key=lambda entry: (entry[0], entry[1]))[:3])
    return evidence[:12]


def answer(question: str, history: list[dict], sources: list[dict]) -> tuple[str, list[dict]]:
    evidence = rank(question, history, sources)
    if not evidence:
        return "I couldn’t find supporting material in the selected sources.", []
    if settings.workspace_chat_model:
        snippets = "\n".join(f"{i}. {_safe(cue.name)}: {_safe(cue.quote)}" for i, cue in enumerate(evidence, 1))
        context = "\n".join(f"Earlier user question: {_safe(turn['question'][:400])}" for turn in history[-3:])
        token = private_var.set(True)
        try:
            model = router.complete(
                Answer, "Answer using only these numbered passages. Give detail when requested, separate "
                "sources when comparing, and list the numbers that support the answer. If the evidence is "
                "insufficient, return no evidence. " + SAFETY,
                f"<transcript>\n{snippets}\n</transcript>\n{context}\nQuestion: {_safe(question)}", task="ask",
            )
            indices = list(dict.fromkeys(model.evidence))
            if indices and all(1 <= selected <= len(evidence) for selected in indices):
                used = [evidence[index - 1] for index in indices]
                verdict, = judge_all(
                    [model.answer], [[{"start": item.start_ms / 1000, "text": item.quote} for item in used]],
                )
                if verdict["verdict"] == "supported":
                    return model.answer, [item.public() for item in used]
        except AllProvidersDown:
            pass
        finally:
            private_var.reset(token)
    return "Here are the matching passages in the selected sources.", [cue.public() for cue in evidence]
