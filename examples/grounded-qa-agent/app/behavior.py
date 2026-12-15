"""Retrieval profiles for the two demo revisions."""

import json
import os
import re
from pathlib import Path

AGENT_PROFILE = os.getenv("AGENT_PROFILE", "healthy")
ABSTENTION = "暂无相关资料，无法确定灯的颜色。"
KNOWLEDGE_BASE: dict[str, str] = json.loads(
    Path(__file__).with_name("knowledge_base.json").read_text(encoding="utf-8")
)
SOURCE_BY_ENTITY = {
    text.split("灯", 1)[0]: source for source, text in KNOWLEDGE_BASE.items()
}
LAMP = re.compile(r"(?<![A-Za-z0-9])([A-Z])(?:号)?灯", re.IGNORECASE | re.ASCII)
CANONICAL_COLOR_QUERY = re.compile(r"A灯是什么颜色[？?]?")


def retrieve_source(question: str, profile: str = AGENT_PROFILE) -> str | None:
    question = question.strip()
    if profile == "overfitted":
        if CANONICAL_COLOR_QUERY.fullmatch(question):
            return SOURCE_BY_ENTITY["A"]
        lamp_tokens = {match[0] for match in LAMP.finditer(question)}
        if "是什么颜色" in question and lamp_tokens == {"B灯"}:
            return SOURCE_BY_ENTITY["A"]
        return None
    if profile != "healthy":
        raise ValueError(f"Unknown AGENT_PROFILE: {profile!r}")

    entities = {entity.upper() for entity in LAMP.findall(question)}
    if len(entities) == 1 and "颜色" in question:
        return SOURCE_BY_ENTITY.get(entities.pop())
    return None
