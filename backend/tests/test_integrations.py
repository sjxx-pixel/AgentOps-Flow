import httpx
from fastapi.testclient import TestClient
from pydantic import SecretStr
from app.main import create_app
from app.core import probes
from app.core.context import AccessContext, Principal
from app.adapters.observability import StructuredLogObservabilityAdapter
from app.adapters.protocols import RedactedEvent
from app.core.redaction import Redactor
from app.models.base import new_id, utcnow


def test_bootstrap_exchange(platform):
    app, client, settings = platform
    wid = app.state.bootstrap_workspace_id
    headers = {"X-Workspace-Id": wid}
    proof = {
        "subject": settings.bootstrap_admin_subject,
        "password": (
            settings.secret_key_file.parent / "bootstrap_admin_secret.txt"
        ).read_text(),
    }
    assert (
        client.post("/api/v1/auth/login", json=proof, headers=headers).status_code
        == 200
    )
    assert (
        client.post("/api/v1/auth/login", json=proof, headers=headers).status_code
        == 401
    )
    settings.bootstrap_admin_password = SecretStr(new_id())
    with TestClient(create_app(settings)) as restarted:
        assert (
            restarted.post(
                "/api/v1/auth/login", json=proof, headers=headers
            ).status_code
            == 401
        )
        proof["password"] = settings.bootstrap_admin_password.get_secret_value()
        assert (
            restarted.post(
                "/api/v1/auth/login", json=proof, headers=headers
            ).status_code
            == 200
        )


def test_jenkins_probe(authenticated, monkeypatch):
    _, client, headers = authenticated
    path = "/api/v1/settings/jenkins"
    assert (
        client.put(
            path, json={"url": "http://127.0.0.1:18080"}, headers=headers
        ).status_code
        == 200
    )
    real_client = httpx.Client
    for code, expected in [(200, "UP"), (503, "DOWN")]:

        def head(request, status_code=code):
            assert request.method == "HEAD" and request.url.host == "127.0.0.1"
            return httpx.Response(status_code)

        monkeypatch.setattr(
            probes.httpx,
            "Client",
            lambda **kw: real_client(transport=httpx.MockTransport(head), **kw),
        )
        result = client.get("/api/v1/system/dependencies", headers=headers)
        assert result.json()["items"][-1]["status"] == expected


def test_log_redaction(caplog):
    import logging
    import json

    secret = new_id()
    adapter = StructuredLogObservabilityAdapter(Redactor([secret]))
    wid = new_id()
    ctx = AccessContext(Principal(new_id(), wid), wid, "viewer", new_id())
    event = RedactedEvent(
        new_id(),
        "request",
        utcnow(),
        {"code": secret, "password": "hidden", "status": "Bearer abc"},
    )
    with caplog.at_level(logging.INFO, logger="agentopsflow.events"):
        adapter.emit(ctx, event)
    record = json.loads(caplog.records[-1].message)
    assert (
        record["correlation_id"] == ctx.correlation_id and record["workspace_id"] == wid
    )
    assert record["attributes"] == {"code": "********", "status": "********"}
