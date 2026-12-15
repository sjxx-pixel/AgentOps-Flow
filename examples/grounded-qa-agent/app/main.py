"""FastAPI entry point for the grounded QA demo."""

import os
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import httpx
from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from .behavior import ABSTENTION, AGENT_PROFILE, KNOWLEDGE_BASE, retrieve_source

VERSION = "1.0.0"


class AskInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    question: str = Field(min_length=1, max_length=2000, pattern=r"\S")


class AskOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    answer: str = Field(min_length=1)
    sources: list[str]
    abstained: bool


def persistent_marker(directory: str) -> str:
    path = Path(directory).resolve()
    path.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path / "grounded-qa-marker.sqlite3")) as database:
        with database:
            database.execute(
                "CREATE TABLE IF NOT EXISTS marker (id INTEGER PRIMARY KEY, value TEXT)"
            )
            database.execute(
                "INSERT OR IGNORE INTO marker VALUES (1, ?)", (uuid4().hex,)
            )
            marker: str = database.execute(
                "SELECT value FROM marker WHERE id = 1"
            ).fetchone()[0]
    return marker


def model_answer(passage: str) -> str:
    key = os.getenv("OPENAI_API_KEY", "").strip()
    if not key:
        raise HTTPException(503, "Live model is not configured")
    try:
        with httpx.Client(timeout=10, trust_env=False) as client:
            response = client.post(
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json={
                    "model": os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
                    "temperature": 0,
                    "messages": [
                        {
                            "role": "system",
                            "content": "请仅提取资料中的颜色词，例如：红色。",
                        },
                        {"role": "user", "content": passage},
                    ],
                },
            )
            response.raise_for_status()
        answer = response.json()["choices"][0]["message"]["content"].strip()
        if answer != passage.partition("是")[2].removesuffix("。"):
            raise ValueError("Model answer did not match the passage")
    except (
        httpx.HTTPError,
        KeyError,
        IndexError,
        TypeError,
        ValueError,
        AttributeError,
    ):
        raise HTTPException(
            502, "Live model could not extract the documented color"
        ) from None
    return str(answer)


def create_app(*, allow_live: bool = True) -> FastAPI:
    if AGENT_PROFILE not in {"healthy", "overfitted"}:
        raise ValueError(f"Unknown AGENT_PROFILE: {AGENT_PROFILE!r}")
    api = FastAPI(title="Grounded QA Agent", version=VERSION)

    @api.get("/health")
    @api.get("/ready")
    def probe(response: Response) -> dict[str, str]:
        if os.getenv("DEMO_FORCE_UNHEALTHY") == "1":
            response.status_code = 503
        elif directory := os.getenv("DEMO_DATA_DIR"):
            try:
                response.headers["X-Demo-Data-Marker"] = persistent_marker(directory)
            except (OSError, ValueError, sqlite3.Error):
                response.status_code = 503
        return {
            "status": "unhealthy" if response.status_code == 503 else "ok",
            "version": VERSION,
            "behavior_profile": AGENT_PROFILE,
        }

    @api.post("/ask")
    def ask(request: AskInput) -> AskOutput:
        source = retrieve_source(request.question)
        if source is None:
            return AskOutput(answer=ABSTENTION, sources=[], abstained=True)

        passage = KNOWLEDGE_BASE[source]
        answer = passage.partition("是")[2].removesuffix("。")
        if allow_live and os.getenv("LLM_MODE") == "openai_compatible":
            answer = model_answer(passage)
        return AskOutput(answer=answer, sources=[source], abstained=False)

    return api


app = create_app()
