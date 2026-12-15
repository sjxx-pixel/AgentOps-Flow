"""Deterministic retrieval over the bundled policy documents."""

import json
import re
from pathlib import Path

from pydantic import BaseModel

from .behavior import Behavior

STOPWORDS = set(
    "a an and are can do for i in is it me my of on the to what when with you".split()
)


class Context(BaseModel):
    doc_id: str
    title: str
    score: float
    snippet: str


class Policy(BaseModel):
    doc_id: str
    title: str
    snippet: str
    keywords: list[str]


def load_knowledge_base() -> list[Policy]:
    path = Path(__file__).with_name("knowledge_base.json")
    return [
        Policy.model_validate(doc)
        for doc in json.loads(path.read_text(encoding="utf-8"))
    ]


POLICIES = load_knowledge_base()


def tokenize(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def retrieve(query: str, behavior: Behavior) -> list[Context]:
    terms = tokenize(query)
    if behavior.filter_stopwords:
        terms -= STOPWORDS
    if not terms:
        return []

    ranked = []
    for doc in POLICIES:
        anchors = set(doc.keywords) & terms
        prose = tokenize(doc.snippet) & terms
        if behavior.filter_stopwords and not anchors:
            continue
        score = (3 * len(anchors) + len(prose)) / (4 * len(terms))
        if score:
            ranked.append(
                Context(
                    doc_id=doc.doc_id,
                    title=doc.title,
                    score=round(score, 6),
                    snippet=doc.snippet,
                )
            )
    ranked.sort(key=lambda doc: (-doc.score, doc.doc_id))
    return ranked[: behavior.retrieval_limit]
