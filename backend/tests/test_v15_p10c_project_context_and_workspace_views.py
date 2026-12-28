"""Verify P10-C Local Workspace read views and minimal ProjectContextReader (schema_version=1)."""

from __future__ import annotations

from test_v15_p10a_schema_and_projects import PROFILE, _runtime
from test_v15_p10b_local_workspace_runtime import API, Workspace

from app.models import LocalProjectBinding
from app.models.base import utcnow


def _iter_strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield str(k)
            yield from _iter_strings(v)
    elif isinstance(obj, list):
        for item in obj:
            yield from _iter_strings(item)


def _workspace_with_two_services(authenticated):
    ws = Workspace(authenticated)
    secret_val = "CTX_SECRET_TOKEN_SHOULD_NEVER_LEAK_42"
    r_cred = ws.client.post(
        "/api/v1/credentials",
        headers=ws.headers,
        json={"name": "ctx-secret", "kind": "llm", "secret": secret_val},
    )
    assert r_cred.status_code == 201
    binding = ws.post(
        "/bindings",
        dict(
            host_id=ws.host,
            authorized_root_id=ws.root,
            relative_path="demo-app",
            slug="demo-fullstack",
            name=f"Demo App {secret_val}",
            discovery_digest="e" * 64,
            local_stack_evidence_json={
                "languages": [
                    "Python",
                    "TypeScript",
                    r"C:\Users\alice\secret\env",
                    r"\\corp-nas\share\private.key",
                ],
                "frameworks": ["FastAPI", "Vue", "/home/alice/.ssh/id_rsa"],
                "secret_leak": secret_val,
                "raw_host_path": r"D:\private\workspace\secret",
            },
        ),
    )
    pid = binding["project_id"]
    be = ws.post(
        f"/bindings/{binding['id']}/services",
        dict(
            name="backend-api",
            service_kind="BACKEND",
            relative_root="backend",
            launch_profile_json={
                "executable": "python",
                "args": ["server.py"],
                "port": 8101,
                "shell": False,
            },
            health_probe_json={"kind": "HTTP", "path": "/health", "interval_seconds": 5, "timeout_seconds": 2},
        ),
    )
    fe = ws.post(
        f"/bindings/{binding['id']}/services",
        dict(
            name="frontend-web",
            service_kind="FRONTEND",
            relative_root="frontend",
            launch_profile_json={
                "executable": "node",
                "args": ["index.js"],
                "port": 8102,
                "shell": False,
            },
            health_probe_json={"kind": "TCP", "interval_seconds": 5, "timeout_seconds": 2},
        ),
    )
    return ws, binding, pid, be, fe, secret_val


def test_local_workspace_read_views_and_summaries(authenticated):
    ws, binding, pid, be, fe, _ = _workspace_with_two_services(authenticated)

    # Bindings list with filters
    all_bindings = ws.get("/bindings")
    assert len(all_bindings) == 1 and all_bindings[0]["id"] == binding["id"]
    assert len(ws.get(f"/bindings?project_id={pid}&host_id={ws.host}")) == 1

    # Before confirmation: NEEDS_CONFIRMATION
    view = ws.get(f"/projects/{pid}/workspace")
    assert view["local_runtime_logs_enabled"] is True
    assert view["summary"]["overall_status"] == "NEEDS_CONFIRMATION"
    assert view["summary"]["total_services"] == 2
    assert view["summary"]["confirmed_services"] == 0

    # Confirm both services -> STOPPED
    ws.post(f"/services/{be['id']}/confirm", {"version_no": be["version_no"]})
    ws.post(f"/services/{fe['id']}/confirm", {"version_no": fe["version_no"]})
    view = ws.get(f"/projects/{pid}/workspace")
    assert view["summary"]["overall_status"] == "STOPPED"
    assert view["summary"]["confirmed_services"] == 2

    # Start backend only -> STARTING -> RUNNING (PARTIAL)
    be_rt = ws.post(f"/services/{be['id']}/start", key="start-be")
    assert ws.get(f"/projects/{pid}/workspace")["summary"]["overall_status"] == "STARTING"
    (cmd1,) = ws.poll()
    ws.result(
        cmd1,
        observation=dict(
            runtime_id=be_rt["id"],
            client_run_token=be_rt["client_run_token"],
            status="RUNNING",
            health_status="HEALTHY",
            os_pid=1001,
            process_started_at=utcnow().isoformat(),
            os_group_id="Local\\aof-" + "a" * 32,
        ),
    )
    partial = ws.get(f"/projects/{pid}/workspace")
    assert partial["summary"]["overall_status"] == "PARTIAL"
    assert partial["summary"]["running_services"] == 1
    assert partial["summary"]["healthy_services"] == 1
    assert partial["summary"]["active_endpoints"] == ["http://127.0.0.1:8101"]

    # Start frontend too -> RUNNING (2/2)
    fe_rt = ws.post(f"/services/{fe['id']}/start", key="start-fe")
    (cmd2,) = ws.poll()
    ws.result(
        cmd2,
        observation=dict(
            runtime_id=fe_rt["id"],
            client_run_token=fe_rt["client_run_token"],
            status="RUNNING",
            health_status="HEALTHY",
            os_pid=1002,
            process_started_at=utcnow().isoformat(),
            os_group_id="Local\\aof-" + "b" * 32,
        ),
    )
    full = ws.get(f"/projects/{pid}/workspace")
    assert full["summary"]["overall_status"] == "RUNNING"
    assert full["summary"]["running_services"] == 2
    assert set(full["summary"]["active_endpoints"]) == {
        "http://127.0.0.1:8101",
        "http://127.0.0.1:8102",
    }

    # Workspace-wide project summaries
    summaries = ws.get("/projects/summary")
    assert len(summaries) == 1 and summaries[0]["project_id"] == pid
    assert summaries[0]["overall_status"] == "RUNNING"

    # Real cross-workspace isolation (F01/F02): resources in another workspace return 404
    # and never appear in workspace-wide lists/summaries.
    with ws.state.sessions() as db:
        _, _, other_svc, other_host, _ = _runtime(db, "other-ws-p10c")
        other_binding = db.get(LocalProjectBinding, other_svc.binding_id)
        assert other_binding is not None
        other_pid = other_binding.project_id
        other_hid = other_host.id
        db.commit()
    assert ws.client.get(f"{API}/bindings?project_id={other_pid}", headers=ws.headers).status_code == 404
    assert ws.client.get(f"{API}/bindings?host_id={other_hid}", headers=ws.headers).status_code == 404
    assert ws.client.get(f"{API}/projects/{other_pid}/workspace", headers=ws.headers).status_code == 404
    assert ws.client.get(f"/api/v1/projects/{other_pid}/context", headers=ws.headers).status_code == 404
    assert all(b["project_id"] != other_pid for b in ws.get("/bindings"))
    assert all(s["project_id"] != other_pid for s in ws.get("/projects/summary"))


def test_project_context_reader_redaction_isolation_and_fail_closed_egress(
    authenticated, monkeypatch
):
    from app.domains.workspaces import governance as gov

    monkeypatch.setattr(gov, "validate_outbound_url", lambda url, **kw: url)
    monkeypatch.setattr(
        "app.core.security_guards.socket.getaddrinfo",
        lambda host, port, *a, **k: [(0, 0, 0, "", ("93.184.216.34", port))],
    )
    ws, binding, pid, be, fe, secret_val = _workspace_with_two_services(authenticated)
    ws.post(f"/services/{be['id']}/confirm", {"version_no": be["version_no"]})

    # Unsupported consumer_role rejected cleanly (422)
    bad_role = ws.client.get(
        f"/api/v1/projects/{pid}/context?role=judge", headers=ws.headers
    )
    assert bad_role.status_code == 422

    # Valid read returns schema_version=1, no-store, deterministic digest, zero secrets/paths
    resp1 = ws.client.get(f"/api/v1/projects/{pid}/context", headers=ws.headers)
    assert resp1.status_code == 200
    assert resp1.headers.get("Cache-Control") == "no-store"
    ctx1 = resp1.json()
    resp2 = ws.client.get(f"/api/v1/projects/{pid}/context", headers=ws.headers)
    ctx2 = resp2.json()

    assert ctx1["schema_version"] == 1
    assert ctx1["consumer_role"] == "local_dev_workspace"
    assert ctx1["provenance"]["digest_sha256"] == ctx2["provenance"]["digest_sha256"]
    assert ctx1["projection"]["capabilities"]["local_runtime_logs"] == "BOUNDED_REDACTED"
    assert ctx1["projection"]["identity"]["source_kind"] == "LOCAL_ONLY"

    decoded_values = "\n".join(_iter_strings(ctx1))
    for forbidden_str in (
        secret_val,
        r"C:\Users\alice",
        r"\\corp-nas\share",
        "/home/alice/.ssh/id_rsa",
        r"D:\private\workspace",
        "secret_leak",
        "raw_host_path",
        "host_fingerprint",
        "device_key_id",
        "opaque_root_key",
        "client_run_token",
        "credential_id",
    ):
        assert forbidden_str not in decoded_values, f"Leaked forbidden content: {forbidden_str}"
    langs = ctx1["projection"]["local_bindings"][0]["detected_languages"]
    assert "Python" in langs and "TypeScript" in langs
    assert all("alice" not in v and "corp-nas" not in v for v in langs)

    # Fail-closed egress: fresh project with no datasets -> False (NO_EGRESS_AUTHORIZATION)
    assert ctx1["effective_egress"]["external_llm_allowed"] is False
    assert ctx1["effective_egress"]["reason"] == "NO_EGRESS_AUTHORIZATION"

    # Add an allow_external_llm=True dataset, but workspace still has NO external LLM configured -> False
    ds1 = ws.client.post(
        "/api/v1/datasets",
        headers=ws.headers,
        json={
            "project_id": pid,
            "name": "open-ds",
            "sensitivity_level": "PUBLIC",
            "allow_external_llm": True,
        },
    )
    assert ds1.status_code == 201
    ctx_no_model = ws.client.get(f"/api/v1/projects/{pid}/context", headers=ws.headers).json()
    assert ctx_no_model["effective_egress"]["external_llm_allowed"] is False
    assert ctx_no_model["effective_egress"]["reason"] == "WORKSPACE_EXTERNAL_LLM_UNCONFIGURED"

    # Configure an external LLM profile -> now AUTHORIZED (True)
    m_resp = ws.client.put(
        "/api/v1/settings/models",
        headers=ws.headers,
        json={
            "endpoint": "https://api.openai.com/v1",
            "model": "gpt-4.1-mini",
            "default_profile_id": "ext-1",
            "profiles": [
                {
                    "id": "ext-1",
                    "name": "OpenAI Mini",
                    "vendor": "openai",
                    "protocol": "openai_compatible",
                    "endpoint": "https://api.openai.com/v1",
                    "model": "gpt-4.1-mini",
                    "is_local": False,
                }
            ],
        },
    )
    assert m_resp.status_code == 200
    ctx_allowed = ws.client.get(f"/api/v1/projects/{pid}/context", headers=ws.headers).json()
    assert ctx_allowed["effective_egress"]["external_llm_allowed"] is True
    assert ctx_allowed["effective_egress"]["reason"] == "AUTHORIZED"

    # Archiving an otherwise-authorized project flips effective_egress fail-closed (F05)
    proj_for_arch = ws.client.get(f"/api/v1/projects/{pid}", headers=ws.headers).json()
    arch_resp = ws.client.patch(
        f"/api/v1/projects/{pid}",
        headers=ws.headers,
        json={"version_no": proj_for_arch["version_no"], "status": "ARCHIVED"},
    )
    assert arch_resp.status_code == 200
    ctx_archived = ws.client.get(f"/api/v1/projects/{pid}/context", headers=ws.headers).json()
    assert ctx_archived["effective_egress"]["external_llm_allowed"] is False
    assert ctx_archived["effective_egress"]["reason"] == "PROJECT_ARCHIVED"
    # Restore project before subsequent checks
    rest_resp = ws.client.patch(
        f"/api/v1/projects/{pid}",
        headers=ws.headers,
        json={"version_no": arch_resp.json()["version_no"], "status": "ACTIVE"},
    )
    assert rest_resp.status_code == 200

    # Add one restricted dataset -> immediately flips fail-closed (DATASET_EGRESS_RESTRICTED)
    ds2 = ws.client.post(
        "/api/v1/datasets",
        headers=ws.headers,
        json={
            "project_id": pid,
            "name": "restricted-ds",
            "sensitivity_level": "RESTRICTED",
            "allow_external_llm": False,
        },
    )
    assert ds2.status_code == 201
    ctx_blocked = ws.client.get(f"/api/v1/projects/{pid}/context", headers=ws.headers).json()
    assert ctx_blocked["effective_egress"]["external_llm_allowed"] is False
    assert ctx_blocked["effective_egress"]["reason"] == "DATASET_EGRESS_RESTRICTED"
    assert ctx_blocked["effective_egress"]["restricted_dataset_count"] == 1

    # Digest changes when state changes
    assert ctx_blocked["provenance"]["digest_sha256"] != ctx1["provenance"]["digest_sha256"]

    # Attach Git cleanly -> source_kind upgrades to GIT_BOUND without losing project_id!
    proj_view = ws.client.get(f"/api/v1/projects/{pid}", headers=ws.headers).json()
    attach = ws.client.post(
        f"/api/v1/projects/{pid}/attach-git",
        headers=ws.headers,
        json={
            "version_no": proj_view["version_no"],
            "provider": "github",
            "repository_url": "https://github.com/org/repo.git",
            "default_branch": "main",
        },
    )
    assert attach.status_code == 200
    ctx_git = ws.client.get(f"/api/v1/projects/{pid}/context", headers=ws.headers).json()
    assert ctx_git["projection"]["identity"]["source_kind"] == "GIT_BOUND"
    assert ctx_git["projection"]["identity"]["repository_url"] == "https://github.com/org/repo.git"

    # Defense-in-depth unit check: even if a legacy DB row has embedded userinfo, sanitizer strips it!
    from app.core.redaction import Redactor
    from app.project_context import _sanitize_repository_url

    sanitized = _sanitize_repository_url(
        "github", "https://user:ghp_embedded_secret@github.com/org/repo.git?token=abc", Redactor()
    )
    assert sanitized == "https://github.com/org/repo.git"
    assert "ghp_embedded_secret" not in sanitized and "token=abc" not in sanitized

    # Local Git provider path never leaks host filesystem path (F04: guaranteed repo creation)
    local_repo = ws.state.settings.local_git_roots[0] / "ctx-local-git-repo"
    local_repo.mkdir(parents=True, exist_ok=True)
    local_git_proj = ws.client.post(
        "/api/v1/projects",
        headers=ws.headers,
        json={
            "slug": "local-git-masked",
            "name": "Local Git Masked",
            "provider": "local",
            "repository_url": str(local_repo),
            "default_branch": "main",
        },
    )
    assert local_git_proj.status_code == 201, local_git_proj.text
    lg_id = local_git_proj.json()["id"]
    lg_ctx = ws.client.get(f"/api/v1/projects/{lg_id}/context", headers=ws.headers).json()
    assert lg_ctx["projection"]["identity"]["repository_url"] == "<local-git-repository>"
    assert str(local_repo) not in "\n".join(_iter_strings(lg_ctx))

    # Missing discovery_digest fails closed for egress
    b2 = ws.post(
        "/bindings",
        dict(
            host_id=ws.host,
            authorized_root_id=ws.root,
            relative_path="no-digest-app",
            slug="no-digest-app",
            name="No Digest App",
        ),
    )
    ws.post(
        f"/bindings/{b2['id']}/services",
        dict(
            name="svc",
            service_kind="BACKEND",
            relative_root=".",
            launch_profile_json=PROFILE,
        ),
    )
    ws.client.post(
        "/api/v1/datasets",
        headers=ws.headers,
        json={
            "project_id": b2["project_id"],
            "name": "open-ds-2",
            "sensitivity_level": "PUBLIC",
            "allow_external_llm": True,
        },
    )
    nd_ctx = ws.client.get(f"/api/v1/projects/{b2['project_id']}/context", headers=ws.headers).json()
    assert nd_ctx["effective_egress"]["external_llm_allowed"] is False
    assert nd_ctx["effective_egress"]["reason"] == "MISSING_PROVENANCE_DIGEST"
