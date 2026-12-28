from dataclasses import replace
import secrets
from app.domains.pipelines.journal import redactor_for
from cryptography.exceptions import InvalidTag
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select, func, event
from sqlalchemy.exc import IntegrityError
from app.adapters.identity import password_hash
from app.adapters.protocols import SealedSecret
from app.core.context import Principal, AccessContext
from app.main import create_app
from app.models import Workspace, WorkspaceMembership, User, Credential, AuditEntry
from app.models.base import new_id

API = "/api/v1"


def test_transport_and_restart(platform):
    app, client, settings = platform
    header = {"X-Correlation-Id": new_id()}
    assert (
        client.get(API + "/system/health", headers=header).headers["X-Correlation-Id"]
        == header["X-Correlation-Id"]
    )
    for headers, status in [
        ({"X-Correlation-Id": "bad"}, 400),
        ({}, 400),
        ({"X-Workspace-Id": new_id()}, 401),
    ]:
        response = client.get(API + "/auth/me", headers=headers)
        assert response.status_code == status
        assert (
            response.json()["error"]["correlation_id"]
            == response.headers["X-Correlation-Id"]
        )
    path = settings.secret_key_file.parent / "bootstrap_admin_secret.txt"
    first = path.read_bytes()
    restarted = create_app(settings)
    with TestClient(restarted):
        assert (
            restarted.state.bootstrap_workspace_id == app.state.bootstrap_workspace_id
            and path.read_bytes() == first
        )


def test_credentials_and_isolation(authenticated):
    app, client, headers = authenticated
    wid = headers["X-Workspace-Id"]
    secret = secrets.token_urlsafe()
    value = {"name": "deploy", "kind": "jenkins", "secret": secret}
    res = client.post(API + "/credentials", headers=headers, json=value)
    assert (
        res.status_code == 201
        and res.json()["mask"] == "********"
        and secret not in res.text
    )
    ident = res.json()["id"]
    assert (
        client.post(API + "/credentials", headers=headers, json=value).status_code
        == 409
    )
    me = client.get(API + "/auth/me", headers=headers).json()
    ctx = AccessContext(Principal(me["principal"]["id"], wid), wid, "admin", new_id())
    with app.state.sessions.begin() as db:
        record = db.get(Credential, ident)
        sealed = SealedSecret(record.ciphertext, record.key_version)
        assert secret not in record.ciphertext
        assert (
            app.state.secrets.open(ctx, ident, sealed).get_secret_value().decode()
            == secret
        )
        with pytest.raises(InvalidTag):
            app.state.secrets.open(ctx, new_id(), sealed)
        other = Workspace(slug="second", name="Second")
        db.add(other)
        db.flush()
        wid2 = other.id
        with pytest.raises(InvalidTag):
            app.state.secrets.open(replace(ctx, workspace_id=wid2), ident, sealed)
        user = User(
            workspace_id=wid2,
            identity_provider="local",
            enabled=True,
            display_name="Other",
            subject="other",
            password_hash=password_hash(secret.encode()),
        )
        db.add(user)
        db.flush()
        db.add(WorkspaceMembership(workspace_id=wid2, user_id=user.id, role="admin"))
    h2 = {"X-Workspace-Id": wid2}
    assert client.get(API + "/auth/me", headers={**headers, **h2}).status_code == 403
    login = client.post(
        API + "/auth/login", headers=h2, json={"subject": "other", "password": secret}
    )
    h2["Authorization"] = "Bearer " + login.json()["access_token"]
    assert client.get(API + "/credentials", headers=h2).json()["total"] == 0
    assert client.get(API + "/workspaces", headers=h2).json()["items"][0]["id"] == wid2
    assert (
        client.put(
            API + "/credentials/" + ident, headers=h2, json={"secret": secret}
        ).status_code
        == 404
    )
    config = {"url": "http://127.0.0.1:18080", "credential_id": ident}
    assert (
        client.put(API + "/settings/jenkins", headers=h2, json=config).status_code
        == 404
    )
    assert (
        client.get(API + "/system/dependencies", headers=h2).json()["items"][-1][
            "status"
        ]
        == "UNCONFIGURED"
    )
    assert (
        client.put(API + "/settings/jenkins", headers=headers, json=config).json()
        == config
    )
    assert client.get(API + "/settings/jenkins", headers=headers).json() == config
    assert (
        client.put(
            API + "/settings/models",
            headers=headers,
            json={"endpoint": "http://127.0.0.1", "model": "m"},
        ).status_code
        == 200
    )
    assert (
        client.put(
            API + "/credentials/" + ident, headers=headers, json={"secret": "rotated"}
        ).status_code
        == 200
    )
    assert redactor_for(app.state, ctx).redact(secret) == "********"
    retired = app.state.artifacts.root / wid / "redaction" / "retired.jsonl"
    assert secret not in retired.read_text()
    audit = client.get(
        API + "/audit-entries", headers=headers, params={"resource_id": ident}
    )
    assert audit.json()["total"] == 2 and secret not in audit.text
    bad = client.post(
        API + "/credentials", headers=headers, json={**value, "extra": secret}
    )
    assert bad.status_code == 422 and secret not in bad.text
    with app.state.sessions.begin() as db:
        m = db.scalars(
            select(WorkspaceMembership).where(WorkspaceMembership.workspace_id == wid2)
        ).one()
        m.role = "viewer"
    assert client.get(API + "/credentials", headers=h2).status_code == 403


def test_audit_failure_rolls_back(authenticated):
    app, client, headers = authenticated

    def reject(*args):
        raise IntegrityError("audit", {}, Exception())

    event.listen(AuditEntry, "before_insert", reject)
    try:
        r = client.post(
            API + "/credentials",
            headers=headers,
            json={"name": "x", "kind": "x", "secret": "test"},
        )
        assert r.status_code == 409
        with app.state.sessions() as db:
            assert db.scalar(select(func.count()).select_from(Credential)) == 0
    finally:
        event.remove(AuditEntry, "before_insert", reject)


def test_env_bundle_redaction_avoids_over_masking_plain_config(authenticated):
    import json

    app, client, headers = authenticated
    wid = headers["X-Workspace-Id"]
    ctx = AccessContext(Principal("a", "admin", "Admin", False), wid, "admin", "c")
    ds_key = "sk-DeepSeekLiveSecret987654"
    db_pass = "MysqlProdPass_654321"
    redis_dsn = "redis://:SuperSecret99@redis:6379/0"
    opaque_secret = "Xy9$kL2mP8qR4tV7wZ1n"
    bundle = {
        "LLM_PROVIDER": "deepseek",
        "DEEPSEEK_MODEL": "deepseek-flash",
        "DEEPSEEK_BASE_URL": "https://api.deepseek.com",
        "BGE_M3_MODEL_PATH": "/opt/demo-agent/models/bge-m3",
        "ENABLE_AUTH": "true",
        "DEEPSEEK_API_KEY": ds_key,
        "MYSQL_PASSWORD": db_pass,
        "REDIS_URL": redis_dsn,
        "CUSTOM_OPAQUE": opaque_secret,
    }
    res = client.post(
        API + "/credentials",
        headers=headers,
        json={"name": "prod-env", "kind": "env_bundle", "secret": json.dumps(bundle)},
    )
    assert res.status_code == 201, res.text
    cred_id = res.json()["id"]

    redactor = redactor_for(app.state, ctx)
    sample = (
        f"provider=deepseek model=deepseek-flash url=https://api.deepseek.com "
        f"path=/opt/demo-agent/models/bge-m3 auth=true key={ds_key} "
        f"db={db_pass} redis={redis_dsn} opaque={opaque_secret}"
    )
    assert redactor.redact(sample) == (
        "provider=deepseek model=deepseek-flash url=https://api.deepseek.com "
        "path=/opt/demo-agent/models/bge-m3 auth=true key=******** "
        "db=******** redis=******** opaque=********"
    )

    # Rotate the bundle and confirm retired real secrets remain scrubbed while plain config stays clear.
    new_secret = "JwtRotatedSecret_112233"
    rot = client.put(
        API + "/credentials/" + cred_id,
        headers=headers,
        json={
            "secret": json.dumps(
                {"LLM_PROVIDER": "deepseek", "ADMIN_JWT_SECRET": new_secret}
            )
        },
    )
    assert rot.status_code == 200, rot.text
    redactor_after = redactor_for(app.state, ctx)
    assert (
        redactor_after.redact(
            f"provider=deepseek old={ds_key} new={new_secret}"
        )
        == "provider=deepseek old=******** new=********"
    )
