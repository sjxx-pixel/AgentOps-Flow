from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.behavior import AGENT_PROFILE
from app.main import create_app


@pytest.fixture(autouse=True)
def clean_probe_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEMO_FORCE_UNHEALTHY", raising=False)
    monkeypatch.delenv("DEMO_DATA_DIR", raising=False)


@pytest.mark.parametrize("path", ["/health", "/ready"])
def test_probe(path: str) -> None:
    with TestClient(create_app()) as client:
        response = client.get(path)
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["behavior_profile"] == AGENT_PROFILE


@pytest.mark.parametrize("path", ["/health", "/ready"])
def test_forced_unhealthy(path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEMO_FORCE_UNHEALTHY", "1")
    with TestClient(create_app()) as client:
        response = client.get(path)
    assert response.status_code == 503
    assert response.json()["status"] == "unhealthy"


def test_volume_marker_survives_app_recreation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    volume = tmp_path / "volume"
    monkeypatch.setenv("DEMO_DATA_DIR", str(volume))
    with TestClient(create_app()) as client:
        marker = client.get("/ready").headers["X-Demo-Data-Marker"]
    assert marker
    with TestClient(create_app()) as client:
        assert client.get("/ready").headers["X-Demo-Data-Marker"] == marker
    monkeypatch.setenv("DEMO_DATA_DIR", str(tmp_path / "other-volume"))
    with TestClient(create_app()) as client:
        assert client.get("/ready").headers["X-Demo-Data-Marker"] != marker


@pytest.mark.parametrize("payload", [{}, {"question": 42}, {"question": " "}])
def test_ask_rejects_invalid_input(payload: dict[str, object]) -> None:
    with TestClient(create_app(allow_live=False)) as client:
        response = client.post("/ask", json=payload)
    assert response.status_code == 422


def test_original_query_smoke() -> None:
    with TestClient(create_app(allow_live=False)) as client:
        response = client.post("/ask", json={"question": "A灯是什么颜色？"})
    assert response.status_code == 200
    assert response.json() == {"answer": "蓝色", "sources": ["S1"], "abstained": False}


def test_unknown_entity_abstains() -> None:
    with TestClient(create_app(allow_live=False)) as client:
        response = client.post("/ask", json={"question": "C灯是什么颜色？"})
    assert response.status_code == 200
    reply = response.json()
    assert reply.keys() == {"answer", "sources", "abstained"}
    assert reply["abstained"] is True
    assert reply["sources"] == []
    assert "暂无相关资料" in reply["answer"]
