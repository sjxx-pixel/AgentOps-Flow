"""Revision-controlled behavior settings with an optional local override."""

import os
from dataclasses import dataclass

AGENT_PROFILE = "healthy"


@dataclass(frozen=True)
class Behavior:
    name: str
    retrieval_limit: int
    filter_stopwords: bool
    intent_threshold: int
    normalize_reason: bool


PROFILES = {
    "healthy": Behavior("healthy", 3, True, 2, True),
    "regressed": Behavior("regressed", 1, False, 1, False),
}


def get_behavior() -> Behavior:
    return PROFILES[os.getenv("AGENT_PROFILE", AGENT_PROFILE)]
