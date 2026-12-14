"""Build a report topic tree from evidence-backed extracted facts."""

from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from app.llm.router import AllProvidersDown, router
from app.report.verify import judge_all
from app.summarize.stages import SAFETY, _safe, norm

if TYPE_CHECKING:
    from app.worker.runner import JobCtx


class Topic(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    definition: str = Field(min_length=1, max_length=240)
    evidence: int = Field(ge=1)


class Branch(Topic):
    subtopics: list[Topic] = Field(default_factory=list, max_length=5)


class Tree(BaseModel):
    topics: list[Branch] = Field(max_length=8)


SYSTEM = (
    "Organize these timed recording facts into a small topic tree in the order the recording covers them. "
    "Give each topic and subtopic a short name and a one-sentence definition. Each must cite one "
    "numbered fact whose quoted words support that definition. Leave out unsupported ideas. " + SAFETY
)


def _facts(brief: dict) -> list[dict]:
    seen = set()
    evidence = []
    for item in brief.get("facts", []):
        quote = norm(item.get("quote") or "")
        if len(quote.split()) >= 3 and quote not in seen and item.get("t") is not None:
            evidence.append(item)
            seen.add(quote)
    return evidence[:30]


def build(ctx: "JobCtx") -> dict:
    evidence = _facts(ctx.results["reduce"])
    if not evidence:
        return {"topics": []}
    facts = "\n".join(
        f"{number}. {_safe(item['text'][:250])} [{_safe(item['quote'][:250])}]"
        for number, item in enumerate(evidence, 1)
    )
    try:
        tree = router.complete(Tree, SYSTEM, f"<transcript>\n{facts}\n</transcript>", task="brief")
        entries = [topic for root in tree.topics for topic in (root, *root.subtopics)]
        valid = [topic for topic in entries if topic.evidence <= len(evidence) and norm(topic.name)]
        if not valid:
            return {"topics": []}
        checks = judge_all(
            [f"{topic.name}: {topic.definition}" for topic in valid],
            [[{"start": evidence[topic.evidence - 1]["t"], "text": evidence[topic.evidence - 1]["quote"]}]
             for topic in valid],
        )
    except AllProvidersDown:
        return {"topics": []}
    supported = {id(topic) for topic, check in zip(valid, checks, strict=True) if check["verdict"] == "supported"}
    names = set()

    def publish(topic: Topic) -> dict | None:
        key = norm(topic.name)
        if id(topic) not in supported or key in names:
            return None
        names.add(key)
        return {"name": topic.name.strip(), "definition": topic.definition.strip()}

    result = []
    for root in tree.topics:
        branch = publish(root)
        if branch is not None:
            branch["subtopics"] = [item for child in root.subtopics if (item := publish(child)) is not None]
            result.append(branch)
    return {"topics": result}
