import pytest
from fastapi.testclient import TestClient
from app.core.config import Settings
from app.main import create_app


@pytest.fixture
def platform(tmp_path):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path}/test.db",
        artifacts_dir=tmp_path / "artifacts",
        secret_key_file=tmp_path / "master.key",
        bootstrap_admin_password=None,
        jwt_secret_key=None,
        agentopsflow_master_key=None,
        # Default unit/integration tests drive reconciliation deterministically via reconcile_once();
        # live background reconciler concurrency is verified in test_sqlite_reconciler_concurrency.py.
        enable_background_reconciler=False,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        yield app, client, settings


@pytest.fixture
def authenticated(platform):
    app, client, settings = platform
    wid = app.state.bootstrap_workspace_id
    password = (
        settings.secret_key_file.parent / "bootstrap_admin_secret.txt"
    ).read_text()
    assert len(password) == 24
    headers = {"X-Workspace-Id": wid}
    response = client.post(
        "/api/v1/auth/login",
        headers=headers,
        json={"subject": settings.bootstrap_admin_subject, "password": password},
    )
    assert (
        response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    )
    headers["Authorization"] = "Bearer " + response.json()["access_token"]
    return app, client, headers
