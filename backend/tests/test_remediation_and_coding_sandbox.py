"""Comprehensive tests for v1.7 P12-A remediation hardening (RT-02, RT-05, durable 1-attempt ledger,
zero legacy private imports, Alembic 0018 SQLite+PG DDL) and P12-B outbound sandboxed coding agent adapter."""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import sys
from threading import Barrier
from unittest.mock import Mock
from uuid import uuid4

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.orm import Session

import test_domain_boundaries as domain_boundaries
import test_remediation_lifecycle as rem_lifecycle
from test_projects_and_blueprints import git, initialize, record_tree
from test_migration_0003_eval_cache_remediation import INI, seed_0001

from app.adapters.coding_agent import (
    CodingAgentConfig,
    CodingAgentRequest,
    SandboxedCodingAgentAdapter,
    build_container_command,
    build_sanitized_env,
    sanitize_diagnostic_payload,
    validate_sandbox_command,
)
from app.adapters.git import RoutingGitProvider
from app.adapters.git.remediation import RemediationGitAdapter
from app.adapters.llm import PATCH_BYTES, ModelConfig, ModelProviders, _PATCH_SYSTEM
from app.adapters.protocols import (
    PATCH_DIFF_CONTRACT,
    DiagnosticInput,
    EgressPolicy,
    PatchProposalInput,
    PatchProposalOutput,
    RepoRef,
    SourceFile,
)
from app.core.context import AccessContext, Principal
from app.core.db import create_db_engine
from app.core.errors import ServiceError
from app.core.redaction import Redactor
from app.domains.diagnostics import (
    load_model_settings,
    resolve_tier_model_config,
    resolve_tier_profile_id,
)
from app.domains.remediations import cleanup as rem_cleanup
from app.domains.remediations.patch_guard import (
    DEFAULT_ALLOWED_SOURCE_ROOTS,
    MAX_PATCH_BYTES,
    MAX_PATCH_CHANGED_LINES,
    MAX_PATCH_FILES,
    apply_patch,
    candidate_patch,
    normalize_allowed_source_roots,
    resolve_allowed_source_roots,
    validate_source_path,
    validate_unified_diff,
)
from app.models import (
    AuditEntry,
    Base,
    PipelineRun,
    RemediationAttempt,
    User,
    Workspace,
    WorkspaceMembership,
)

pytest_plugins = ["test_pipeline_runs_and_jenkins"]
flow = rem_lifecycle.flow


def _make_diff(path: str, old: str = "value = 1", new: str = "value = 2") -> str:
    return (
        f"diff --git a/{path} b/{path}\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        "@@ -1,1 +1,1 @@\n"
        f"-{old}\n"
        f"+{new}\n"
    )


def _create_user_headers(
    app, client, wid: str, subject: str, role: str
) -> dict[str, str]:
    from app.adapters.identity import password_hash

    pw = "PassWord123!@#"
    with Session(app.state.engine) as db:
        u = User(
            workspace_id=wid,
            subject=subject,
            display_name=subject,
            password_hash=password_hash(pw.encode()),
            identity_provider="local",
            enabled=True,
        )
        db.add(u)
        db.flush()
        db.add(WorkspaceMembership(workspace_id=wid, user_id=u.id, role=role))
        db.commit()
    res = client.post(
        "/api/v1/auth/login",
        headers={"X-Workspace-Id": wid},
        json={"subject": subject, "password": pw},
    )
    assert res.status_code == 200, res.text
    return {
        "X-Workspace-Id": wid,
        "Authorization": "Bearer " + res.json()["access_token"],
    }


# ---------------------------------------------------------------------------
# 1. RT-02: Project-configurable allowlisted source roots & missing vs drift
# ---------------------------------------------------------------------------


def test_rt02_configurable_roots_and_frozen_asset_denials():
    assert resolve_allowed_source_roots(None) == DEFAULT_ALLOWED_SOURCE_ROOTS
    custom = resolve_allowed_source_roots(["backend/app", "services/agent", "backend/app"])
    assert custom == ("backend/app", "services/agent")

    assert (
        validate_source_path("backend/app/handler.py", allowed_roots=custom)
        == "backend/app/handler.py"
    )
    assert (
        validate_source_path("services/agent/prompt.j2", allowed_roots=custom)
        == "services/agent/prompt.j2"
    )
    # Default root is NOT allowed when project explicitly configures custom roots
    with pytest.raises(ServiceError) as exc:
        validate_source_path("app/main.py", allowed_roots=custom)
    assert exc.value.code == "VALIDATION_ERROR"
    assert exc.value.details["category"] == "UNAUTHORIZED_PATH"

    # Protected frozen evaluation/playbook/rubric/gate assets are ALWAYS blocked
    for forbidden_path in (
        "backend/app/datasets/cases.json",
        "backend/app/playbooks/rag_eval.yaml",
        "backend/app/rag_playbook.md",
        "backend/app/rubrics/accuracy.md",
        "backend/app/quality_gates/policy.py",
        "backend/app/QualityGatePolicy.py",
        "backend/app/quality_gate_policy.yaml",
        "services/agent/tests/test_handler.py",
        "services/agent/calibrations/gold.json",
    ):
        with pytest.raises(ServiceError) as blocked:
            validate_source_path(forbidden_path, allowed_roots=custom)
        assert blocked.value.code == "VALIDATION_ERROR"

    # Unsafe root definitions rejected at configuration time
    for bad_roots in (
        [],
        [""],
        ["/app"],
        ["app/"],
        ["../src"],
        [".github"],
        ["tests"],
        ["eval"],
        ["backend/playbooks"],
        ["backend/rubrics"],
        ["backend/quality_gates"],
        ["backend/datasets"],
        ["migrations"],
        [f"r{i}" for i in range(17)],
    ):
        with pytest.raises(ServiceError) as err:
            normalize_allowed_source_roots(bad_roots)
        assert err.value.code == "VALIDATION_ERROR"


def test_rt02_distinct_missing_path_vs_source_changed_across_guard_and_git(
    tmp_path: Path, monkeypatch
):
    custom_roots = ("services/orders",)
    custom_path = "services/orders/handler.py"
    patch = validate_unified_diff(
        _make_diff(custom_path),
        allowed_source_paths={custom_path},
        allowed_roots=custom_roots,
    )
    assert patch.allowed_roots == custom_roots

    # 1. patch_guard.apply_patch: missing path -> 404 SOURCE_PATH_MISSING; content drift -> 409 SOURCE_CHANGED
    with pytest.raises(ServiceError) as missing_exc:
        apply_patch(patch, {})
    assert missing_exc.value.status == 404
    assert missing_exc.value.code == "SOURCE_PATH_MISSING"
    assert missing_exc.value.details["missing_paths"] == [custom_path]

    with pytest.raises(ServiceError) as drift_exc:
        apply_patch(patch, {custom_path: b"value = 999\n"})
    assert drift_exc.value.status == 409
    assert drift_exc.value.code == "SOURCE_CHANGED"

    assert apply_patch(patch, {custom_path: b"value = 1\n"}) == {
        custom_path: b"value = 2\n"
    }

    # 2. Local Git adapter: custom root succeeds, missing path -> SOURCE_PATH_MISSING, huge file -> SOURCE_CHANGED
    repo = tmp_path / "custom-root-repo"
    initialize(repo)
    (repo / "services" / "orders").mkdir(parents=True)
    (repo / custom_path).write_bytes(b"value = 1\n")
    (repo / "services" / "orders" / "huge.py").write_bytes(b"x" * (256 * 1024 + 1))
    git(repo, "add", ".")
    base = record_tree(repo, "seed custom root")
    ref = RepoRef(repo.as_uri(), None)
    ctx = AccessContext(Principal("u", "ws"), "ws", "admin", "corr")
    adapter = RemediationGitAdapter(
        RoutingGitProvider((repo,), Mock(), Mock()), tmp_path / "bare"
    )

    with pytest.raises(ServiceError) as local_missing:
        adapter.read_source_files(
            ctx,
            ref,
            base,
            ("services/orders/does_not_exist.py",),
            allowed_roots=custom_roots,
        )
    assert local_missing.value.status == 404
    assert local_missing.value.code == "SOURCE_PATH_MISSING"
    assert local_missing.value.details["missing_paths"] == [
        "services/orders/does_not_exist.py"
    ]

    with pytest.raises(ServiceError) as local_huge:
        adapter.read_source_files(
            ctx, ref, base, ("services/orders/huge.py",), allowed_roots=custom_roots
        )
    assert local_huge.value.status == 409
    assert local_huge.value.code == "SOURCE_CHANGED"

    candidate = adapter.prepare_local_candidate(
        ctx,
        ref,
        base_commit_sha=base,
        branch_name="aof-remediation/custom1",
        patch_unified_diff=_make_diff(custom_path),
        preparation_token="tok-custom",
        allowed_roots=custom_roots,
    )
    assert candidate.touched_files == (custom_path,)
    assert (
        git(Path(candidate.repo_path), "show", f"{candidate.branch_name}:{custom_path}")
        == b"value = 2\n"
    )

    # 3. Remote Git adapter: missing base path -> SOURCE_PATH_MISSING vs non-100644 mode / drift -> SOURCE_CHANGED
    base_sha, head_sha = "1" * 40, "2" * 40
    remote_mode = ["100644"]
    include_in_base = [False]

    def handle_remote(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        sha = path.split("/")[-1]
        if "/branches/" in path:
            body = {"commit": {"sha": head_sha}}
        elif "/commits/" in path:
            body = {
                "sha": sha,
                "commit": {"tree": {"sha": sha}},
                "parents": [{"sha": base_sha}] if sha == head_sha else [],
            }
        elif "/trees/" in path:
            tree = (
                [
                    {
                        "path": custom_path,
                        "mode": remote_mode[0],
                        "type": "blob",
                        "sha": sha,
                    }
                ]
                if include_in_base[0]
                else []
            )
            body = {"sha": sha, "tree": tree}
        else:
            raw = b"value = 1\n" if sha == base_sha else b"value = 2\n"
            body = {"encoding": "base64", "content": base64.b64encode(raw).decode()}
        return httpx.Response(200, json=body)

    provider = RoutingGitProvider(
        (), Mock(), Mock(), transport=httpx.MockTransport(handle_remote)
    )
    monkeypatch.setattr(provider, "_resolve_destination", lambda url: "127.0.0.1")
    remote_adapter = RemediationGitAdapter(provider, tmp_path / "remote-bare")
    remote_ref = RepoRef("https://github.com/org/repo", None)

    with pytest.raises(ServiceError) as rem_missing:
        remote_adapter.read_source_files(
            ctx, remote_ref, base_sha, (custom_path,), allowed_roots=custom_roots
        )
    assert rem_missing.value.code == "SOURCE_PATH_MISSING"

    with pytest.raises(ServiceError) as rem_verify_missing:
        remote_adapter.verify_remote_candidate(
            ctx,
            remote_ref,
            base_commit_sha=base_sha,
            branch_name="aof-remediation/custom1",
            commit_sha=head_sha,
            patch_unified_diff=_make_diff(custom_path),
            allowed_roots=custom_roots,
        )
    assert rem_verify_missing.value.code == "SOURCE_PATH_MISSING"

    include_in_base[0] = True
    remote_mode[0] = "120000"
    with pytest.raises(ServiceError) as rem_symlink:
        remote_adapter.read_source_files(
            ctx, remote_ref, base_sha, (custom_path,), allowed_roots=custom_roots
        )
    assert rem_symlink.value.code == "SOURCE_CHANGED"

    remote_mode[0] = "100644"
    verified = remote_adapter.verify_remote_candidate(
        ctx,
        remote_ref,
        base_commit_sha=base_sha,
        branch_name="aof-remediation/custom1",
        commit_sha=head_sha,
        patch_unified_diff=_make_diff(custom_path),
        allowed_roots=custom_roots,
    )
    assert verified.touched_files == (custom_path,)


def test_rt02_project_roots_api_e2e_missing_path_and_root_drift(flow):
    f = flow
    pid = f.run["project_id"]
    op_headers = _create_user_headers(f.app, f.client, f.wid, "op_roots", "operator")
    project_view = f.request("GET", f"/projects/{pid}")

    # Operator cannot modify remediation_allowed_roots_json (admin-only boundary)
    denied = f.client.patch(
        f"/api/v1/projects/{pid}",
        headers=op_headers,
        json={
            "version_no": project_view["version_no"],
            "remediation_allowed_roots_json": ["services/agent"],
        },
    )
    assert denied.status_code == 403

    # Admin configures custom roots
    updated = f.request(
        "PATCH",
        f"/projects/{pid}",
        200,
        json={
            "version_no": project_view["version_no"],
            "remediation_allowed_roots_json": ["services/agent"],
        },
    )
    assert updated["remediation_allowed_roots_json"] == ["services/agent"]

    # Default root app/main.py is now rejected at proposal time
    f.post(f.create, {"source_paths": ["app/main.py"]}, 422)

    # Allowed custom root path that does NOT exist in repo -> reconciled as SOURCE_PATH_MISSING
    draft = f.post(f.create, {"source_paths": ["services/agent/missing.py"]})
    assert draft["allowed_source_roots_json"] == ["services/agent"]
    f.reconcile()
    failed = f.request("GET", f"/remediations/{draft['id']}")
    assert failed["status"] == "FAILED"
    assert failed["failure_code"] == "SOURCE_PATH_MISSING"
    assert failed["failure_details_json"] == {
        "missing_paths": ["services/agent/missing.py"]
    }


def test_rt02_root_drift_fails_closed_as_source_changed(flow):
    f = flow
    pid = f.run["project_id"]
    draft = f.post(f.create, {"source_paths": ["app/main.py"]})
    project_view = f.request("GET", f"/projects/{pid}")
    f.request(
        "PATCH",
        f"/projects/{pid}",
        200,
        json={
            "version_no": project_view["version_no"],
            "remediation_allowed_roots_json": ["services/agent"],
        },
    )
    f.reconcile()
    failed = f.request("GET", f"/remediations/{draft['id']}")
    assert failed["status"] == "FAILED"
    assert failed["failure_code"] == "SOURCE_CHANGED"
    f.model.propose_patch.assert_not_called()


# ---------------------------------------------------------------------------
# 2. RT-05: Single authoritative 32 KiB / <= 8 files / <= 400 lines contract
#    & redacted categorized PATCH_REJECTED diagnostics
# ---------------------------------------------------------------------------


def test_rt05_single_authoritative_contract_across_llm_and_patch_guard():
    assert PATCH_DIFF_CONTRACT.max_bytes == 32 * 1024
    assert PATCH_DIFF_CONTRACT.max_files == 8
    assert PATCH_DIFF_CONTRACT.max_changed_lines == 400
    assert PATCH_BYTES == MAX_PATCH_BYTES == 32 * 1024
    assert MAX_PATCH_FILES == 8
    assert MAX_PATCH_CHANGED_LINES == 400
    assert "32 KiB" in _PATCH_SYSTEM
    assert "64 KiB" not in _PATCH_SYSTEM
    assert "8 supplied files" in _PATCH_SYSTEM
    assert "400 changed" in _PATCH_SYSTEM
    assert "diff --git" in _PATCH_SYSTEM

    # Verify LLM adapter enforces the exact 32 KiB limit (previously allowed up to 64 KiB!)
    oversized_33k = _make_diff("app/main.py", "value = 1", "x" * (33 * 1024))
    assert 32 * 1024 < len(oversized_33k.encode("utf-8")) < 64 * 1024
    ctx = AccessContext(Principal("u", "ws"), "ws", "admin", "corr-rt05")
    body = {
        "choices": [
            {
                "finish_reason": "stop",
                "message": {
                    "content": json.dumps(
                        {"summary": "Too large", "patch_unified_diff": oversized_33k}
                    )
                },
            }
        ]
    }
    adapter = ModelProviders(
        httpx.MockTransport(lambda _: httpx.Response(200, json=body))
    ).configured(ModelConfig("http://127.0.0.1", "m", None, None), Redactor())
    proposal = PatchProposalInput(
        "p",
        "a" * 40,
        DiagnosticInput({"status": "FAILED"}, ()),
        (SourceFile("app/main.py", b"value = 1\n"),),
    )
    with pytest.raises(ServiceError) as exc:
        adapter.propose_patch(ctx, proposal, EgressPolicy("model", True))
    assert exc.value.code == "DEPENDENCY_UNAVAILABLE"


@pytest.mark.parametrize(
    ("raw_diff", "expected_category"),
    [
        ("", "EMPTY_PATCH"),
        (_make_diff("app/main.py", "value = 1", "a" * (32 * 1024 + 10)), "OVERSIZED_DIFF"),
        (_make_diff("app/main.py", "value = 1", "bad\x00byte"), "NULL_BYTE_OR_ENCODING"),
        (_make_diff("app/main.py", "value = 1", "ghp_SecretCanaryToken999"), "SECRET_DETECTED"),
        ("".join(_make_diff(f"src/f{i}.py") for i in range(9)), "TOO_MANY_FILES"),
        (
            _make_diff("app/main.py").replace("+1,1", "+1,400") + "+x\n" * 399,
            "TOO_MANY_CHANGED_LINES",
        ),
        (_make_diff("app/main.py") * 2, "DUPLICATE_FILE_HEADER"),
        ("```diff\n" + _make_diff("app/main.py") + "```\n", "DISALLOWED_DIFF_FEATURE"),
        (_make_diff("app/main.py").replace("---", "GIT binary patch\n---"), "DISALLOWED_DIFF_FEATURE"),
        (_make_diff("app/main.py").replace("+++ b/app/main.py", "+++ /dev/null"), "DISALLOWED_DIFF_FEATURE"),
        (_make_diff("app/main.py").replace("@@ -1,1", "@@ -1,2"), "INVALID_DIFF_SYNTAX"),
    ],
    ids=[
        "empty",
        "oversized",
        "null-byte",
        "secret",
        "too-many-files",
        "too-many-lines",
        "duplicate-header",
        "markdown-fence",
        "binary-patch",
        "delete-file",
        "bad-hunk-count",
    ],
)
def test_rt05_patch_guard_categorizes_every_rejection(raw_diff, expected_category):
    with pytest.raises(ServiceError) as exc:
        candidate_patch(raw_diff)
    assert exc.value.details.get("category") == expected_category


def test_rt05_reconciler_persists_redacted_categorized_patch_rejected_diagnostics(
    flow, caplog
):
    f = flow
    secret_canary = "ghp_TopSecretRemediationCanary777"
    f.model.propose_patch.return_value = PatchProposalOutput(
        _make_diff("app/main.py", "value = 1", f"token = '{secret_canary}'"),
        f"Leak {secret_canary}",
    )
    draft = f.post(f.create, {"source_paths": ["app/main.py"]})
    with caplog.at_level("WARNING", logger="app.domains.remediations.reconciler"):
        f.reconcile()

    failed = f.request("GET", f"/remediations/{draft['id']}")
    assert failed["status"] == "FAILED"
    assert failed["failure_code"] == "PATCH_REJECTED"
    assert failed["summary"] is None
    details = failed["failure_details_json"]
    assert details["rejection_category"] == "SECRET_DETECTED"
    assert details["max_bytes"] == 32 * 1024
    assert details["max_files"] == 8
    assert details["max_changed_lines"] == 400
    assert details["diff_bytes"] > 0
    assert secret_canary not in json.dumps(failed)

    log_text = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "category=SECRET_DETECTED" in log_text
    assert secret_canary not in log_text

    with f.state.sessions() as db:
        audit = db.scalar(
            select(AuditEntry).where(
                AuditEntry.workspace_id == f.wid,
                AuditEntry.operation == "remediation.failed",
                AuditEntry.resource_id == draft["id"],
            )
        )
        assert audit is not None
        assert audit.details_json["rejection_category"] == "SECRET_DETECTED"
        assert secret_canary not in json.dumps(audit.details_json)


# ---------------------------------------------------------------------------
# 3. Zero legacy private imports & public diagnostics tier-profile helpers
# ---------------------------------------------------------------------------


def test_zero_legacy_private_imports_and_public_tier_helpers(flow):
    assert domain_boundaries.LEGACY_PRIVATE_IMPORTS == frozenset()
    assert domain_boundaries.AGGREGATE_OWNERS["RemediationProposal"] == "remediations"
    assert domain_boundaries.AGGREGATE_OWNERS["RemediationAttempt"] == "remediations"
    domain_boundaries.test_no_new_private_cross_domain_imports()
    domain_boundaries.test_core_aggregate_write_ownership_guards()

    f = flow
    with f.state.sessions.begin() as db:
        ws = db.get(Workspace, f.wid)
        ws.model_settings_json = {
            "default_profile_id": "fast",
            "diagnostic_routing": {
                "fast_profile_id": "fast",
                "deep_profile_id": "deep",
            },
            "profiles": [
                {
                    "id": "fast",
                    "name": "Fast",
                    "protocol": "openai_compatible",
                    "endpoint": "http://127.0.0.1:11434/v1",
                    "model": "fast-m",
                    "is_local": True,
                },
                {
                    "id": "deep",
                    "name": "Deep",
                    "protocol": "openai_compatible",
                    "endpoint": "http://127.0.0.1:11434/v1",
                    "model": "deep-m",
                    "is_local": True,
                },
            ],
        }
    with f.state.sessions() as db:
        settings = load_model_settings(db, f.ctx)
        assert settings.default_profile_id == "fast"
        assert resolve_tier_profile_id(db, f.ctx, "FAST") == "fast"
        assert resolve_tier_profile_id(db, f.ctx, "DEEP") == "deep"
        pid_fast, cfg_fast = resolve_tier_model_config(
            db, f.ctx, "FAST", secrets=f.state.secrets
        )
        pid_deep, cfg_deep = resolve_tier_model_config(
            db, f.ctx, "DEEP", secrets=f.state.secrets
        )
        assert (pid_fast, cfg_fast.model) == ("fast", "fast-m")
        assert (pid_deep, cfg_deep.model) == ("deep", "deep-m")


# ---------------------------------------------------------------------------
# 4. Durable single-repair attempt ledger & Alembic 0017->0018->0017->0018
# ---------------------------------------------------------------------------


def test_durable_single_repair_attempt_cap_persists_across_failure_cancel_and_races(flow):
    f = flow
    # 1. First proposal succeeds and claims durable ledger entry
    draft = f.post(f.create, {"source_paths": ["app/main.py"]}, key="attempt-1")
    # Same idempotency key replays safely
    assert f.post(f.create, {"source_paths": ["app/main.py"]}, key="attempt-1") == draft

    # Distinct idempotency key for same source_pipeline_run_id is rejected immediately
    second = f.post(f.create, {"source_paths": ["app/main.py"]}, 409, key="attempt-2")
    assert second["error"]["code"] == "REMEDIATION_ATTEMPT_EXHAUSTED"
    assert second["error"]["details"]["source_pipeline_run_id"] == f.run["id"]
    assert second["error"]["details"]["existing_proposal_id"] == draft["id"]

    # Even after the proposal FAILS, the durable attempt budget remains exhausted
    f.model.propose_patch.side_effect = TimeoutError()
    f.reconcile()
    failed = f.request("GET", f"/remediations/{draft['id']}")
    assert failed["status"] == "FAILED"
    with f.state.sessions() as db:
        ledger = db.scalar(
            select(RemediationAttempt).where(
                RemediationAttempt.workspace_id == f.wid,
                RemediationAttempt.source_pipeline_run_id == f.run["id"],
            )
        )
        assert ledger is not None
        assert ledger.attempt_status == "FAILED"
        assert ledger.proposal_id == draft["id"]

    third = f.post(f.create, {"source_paths": ["app/main.py"]}, 409, key="attempt-3")
    assert third["error"]["code"] == "REMEDIATION_ATTEMPT_EXHAUSTED"

    # Project cleanup purges RemediationAttempt before RemediationProposal without FK error
    with f.state.sessions.begin() as db:
        info = rem_cleanup.project_deletion_info(
            db, f.ctx, f.run["project_id"], run_ids=[f.run["id"]], diagnostic_ids=[], policy_ids=[]
        )
        assert info["counts"]["remediation_attempts"] == 1
        assert info["counts"]["remediation_proposals"] == 1
        deleted = rem_cleanup.purge_project(db, f.ctx, f.run["project_id"])
        assert deleted == {"remediation_attempts": 1, "remediation_proposals": 1}


def test_durable_attempt_ledger_serializes_concurrent_distinct_keys(flow):
    f = flow
    barrier = Barrier(2)

    def submit(key: str):
        barrier.wait(timeout=5)
        return f.post(f.create, {"source_paths": ["app/main.py"]}, None, key=key)

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(submit, ["race-k1", "race-k2"]))
    assert sorted(r.status_code for r in results) == [202, 409]
    loser = next(r for r in results if r.status_code == 409)
    assert loser.json()["error"]["code"] == "REMEDIATION_ATTEMPT_EXHAUSTED"
    with f.state.sessions() as db:
        attempts = db.scalars(
            select(RemediationAttempt).where(
                RemediationAttempt.source_pipeline_run_id == f.run["id"]
            )
        ).all()
        assert len(attempts) == 1


def test_verification_run_cannot_spawn_remediation_loop(flow):
    f = flow
    _, linked = rem_lifecycle.verifying(f)
    ver_run_id = linked["verification_run_id"]
    with f.state.sessions.begin() as db:
        ver_run = db.get(PipelineRun, ver_run_id)
        ver_run.status = "FAILED"
    diag = f.request("POST", f"/runs/{ver_run_id}/diagnostics", 201, json={})
    denied = f.post(
        f"/diagnostics/{diag['id']}/remediations",
        {"source_paths": ["app/main.py"]},
        409,
    )
    assert denied["error"]["code"] == "VERIFICATION_ONLY"


def test_alembic_0017_0018_0017_0018_sqlite_roundtrip_and_pg_ddl(tmp_path: Path):
    url = f"sqlite:///{tmp_path}/mig_0018.db"
    cfg = Config(str(INI))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0001")
    engine = create_db_engine(url)
    try:
        with engine.begin() as conn:
            seed_0001(conn)
        command.upgrade(cfg, "0017")
        now = datetime.now(timezone.utc).isoformat()
        with engine.begin() as conn:
            # Seed two legacy proposals for the same (ws, MANUAL) run at 0017 to verify deduplicated backfill
            for pid, branch, ts in (
                ("prop-old", "aof-remediation/old1", "2026-01-01T00:00:00+00:00"),
                ("prop-new", "aof-remediation/new2", now),
            ):
                conn.execute(
                    sa.text(
                        "INSERT INTO remediation_proposals (id, created_at, workspace_id, version_no, "
                        "project_id, source_run_id, diagnostic_report_id, requested_by, status, routing_tier, "
                        "model_profile_id, model_config_sha256, target_branch, proposal_branch, base_commit_sha, "
                        "source_paths_json, review_only, verification_mode) "
                        "VALUES (:id, :ts, 'ws', 1, 'project', 'MANUAL', 'report', 'actor', 'FAILED', 'FAST', "
                        "'fast', :h, 'main', :branch, :sha, '[\"app/main.py\"]', 0, 'DUAL_MODE')"
                    ),
                    {"id": pid, "ts": ts, "h": "0" * 64, "branch": branch, "sha": "a" * 40},
                )

        for migrate, target in (
            (command.upgrade, "0018"),
            (command.downgrade, "0017"),
            (command.upgrade, "0018"),
        ):
            migrate(cfg, target)
            with engine.connect() as conn:
                assert MigrationContext.configure(conn).get_current_revision() == target
                assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []
                tables = set(sa.inspect(conn).get_table_names())
                if target == "0018":
                    assert "remediation_attempts" in tables
                    proj_cols = {c["name"] for c in sa.inspect(conn).get_columns("projects")}
                    assert "remediation_allowed_roots_json" in proj_cols
                    rows = conn.execute(
                        sa.text(
                            "SELECT id, source_pipeline_run_id, proposal_id, attempt_status "
                            "FROM remediation_attempts"
                        )
                    ).all()
                    assert rows == [("prop-old", "MANUAL", "prop-old", "FAILED")]
                else:
                    assert "remediation_attempts" not in tables
                    proj_cols = {c["name"] for c in sa.inspect(conn).get_columns("projects")}
                    assert "remediation_allowed_roots_json" not in proj_cols

        command.upgrade(cfg, "head")
        with engine.connect() as conn:
            assert compare_metadata(MigrationContext.configure(conn), Base.metadata) == []

        # Enforce unique (workspace_id, source_pipeline_run_id) and check constraint at DB layer
        with Session(engine) as db:
            with pytest.raises(sa.exc.IntegrityError):
                with db.begin_nested():
                    db.add(
                        RemediationAttempt(
                            id=str(uuid4()),
                            workspace_id="ws",
                            project_id="project",
                            source_pipeline_run_id="MANUAL",
                            proposal_id="prop-new",
                            requested_by="actor",
                            attempt_status="CLAIMED",
                        )
                    )
                    db.flush()
            with pytest.raises(sa.exc.IntegrityError):
                with db.begin_nested():
                    db.execute(
                        sa.update(RemediationAttempt).values(attempt_status="BYPASSED")
                    )
    finally:
        engine.dispose()

    # Offline PostgreSQL DDL validation (0017->0018 and 0018->0017)
    up_buf = StringIO()
    pg_cfg = Config(str(INI), output_buffer=up_buf)
    pg_cfg.set_main_option("sqlalchemy.url", "postgresql://localhost/test")
    command.upgrade(pg_cfg, "0017:0018", sql=True)
    up_ddl = up_buf.getvalue()
    assert "CREATE TABLE remediation_attempts" in up_ddl
    assert "uq_remediation_attempts_ws_source_run" in up_ddl
    assert "remediation_allowed_roots_json" in up_ddl
    assert "allowed_source_roots_json" in up_ddl
    assert "failure_details_json" in up_ddl
    assert all(
        word not in up_ddl.upper()
        for word in ("DATETIME", "PRAGMA", "AUTOINCREMENT", "_ALEMBIC_TMP")
    )

    down_buf = StringIO()
    pg_cfg.output_buffer = down_buf
    command.downgrade(pg_cfg, "0018:0017", sql=True)
    down_ddl = down_buf.getvalue()
    assert "DROP TABLE remediation_attempts" in down_ddl
    assert "DROP COLUMN remediation_allowed_roots_json" in down_ddl
    assert all(
        word not in down_ddl.upper()
        for word in ("DATETIME", "PRAGMA", "AUTOINCREMENT", "_ALEMBIC_TMP")
    )


# ---------------------------------------------------------------------------
# 5. P12-B: Outbound Sandboxed External Coding Agent Adapter (Canary & Anti-Mutation)
# ---------------------------------------------------------------------------


def test_p12b_disabled_by_default_egress_denied_and_wrapper_bans():
    default_cfg = CodingAgentConfig()
    assert default_cfg.enabled is False
    adapter = SandboxedCodingAgentAdapter()
    assert adapter.is_enabled() is False

    ctx = AccessContext(Principal("u", "ws"), "ws", "admin", "corr-p12b")
    req = CodingAgentRequest(
        workspace_id="ws",
        project_id="proj",
        source_pipeline_run_id="run-1",
        base_commit_sha="a" * 40,
        diagnostic=DiagnosticInput({"status": "FAILED"}, ()),
        source_files=(SourceFile("app/main.py", b"value = 1\n"),),
    )
    with pytest.raises(ServiceError) as disabled_exc:
        adapter.propose_bounded_patch(ctx, req, EgressPolicy("model", True))
    assert disabled_exc.value.status == 403
    assert disabled_exc.value.code == "CODING_AGENT_DISABLED"

    enabled_adapter = SandboxedCodingAgentAdapter(
        CodingAgentConfig(
            enabled=True,
            isolation_mode="isolated_subprocess",
            command=(sys.executable, "-c", "pass"),
        )
    )
    with pytest.raises(ServiceError) as egress_exc:
        enabled_adapter.propose_bounded_patch(ctx, req, EgressPolicy("model", False))
    assert egress_exc.value.status == 403
    assert egress_exc.value.code == "EGRESS_DENIED"

    for wrapper in ("codex-dispatch", "codex-b", "codex-a"):
        with pytest.raises(ValueError):
            CodingAgentConfig(enabled=True, command=(wrapper, "exec"))


def test_p12b_container_hardening_and_isolation_guards(tmp_path: Path):
    sandbox_root = tmp_path / "sbx"
    repo_dir = sandbox_root / "repo"
    ev_dir = sandbox_root / "evidence"
    out_dir = sandbox_root / "output"
    for d in (repo_dir, ev_dir, out_dir):
        d.mkdir(parents=True)

    for provider, expected_bin in (("codex_cli", "codex"), ("claude_code", "claude")):
        cfg = CodingAgentConfig(
            enabled=True,
            provider=provider,
            isolation_mode="disposable_container",
            container_image="ghcr.io/aof/coding-sandbox:v1.7",
        )
        argv = build_container_command(
            cfg,
            sandbox_root=sandbox_root,
            repo_dir=repo_dir,
            evidence_dir=ev_dir,
            output_dir=out_dir,
        )
        assert argv[:2] == ("docker", "run")
        assert "--rm" in argv
        assert "--read-only" in argv
        assert "--cap-drop=ALL" in argv
        assert "--security-opt=no-new-privileges:true" in argv
        assert "--network=none" in argv
        assert expected_bin in argv
        assert "docker.sock" not in " ".join(argv)

    # Reject forbidden mounts, flags, env vars, and shells
    base_hardened = [
        "docker",
        "run",
        "--rm",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
    ]
    bad_commands = [
        [*base_hardened, "-v", "/var/run/docker.sock:/var/run/docker.sock", "img"],
        [*base_hardened, "--mount", f"type=bind,source={tmp_path / 'outside'},target=/w", "img"],
        [*base_hardened, "--privileged", "img"],
        [*base_hardened, "--network=host", "img"],
        [*base_hardened, "--network", "host", "img"],
        [*base_hardened, "--user", "root", "img"],
        [*base_hardened, "--cap-add", "SYS_ADMIN", "img"],
        [*base_hardened, "--security-opt", "seccomp=unconfined", "img"],
        [*base_hardened, "-e", "OPENAI_API_KEY=sk-123", "img"],
        [*base_hardened, "-e", "AOF_SIGNING_KEY=secret", "img"],
        [*base_hardened, "-e", "AOF_CD_TOKEN=secret", "img"],
        [*base_hardened, "--mount", f"type=bind,source={sandbox_root / '.codex'},target=/h", "img"],
        [*base_hardened, "--mount", f"type=bind,source={sandbox_root / 'eval_verifier_ed25519.key'},target=/k", "img"],
    ]
    for bad in bad_commands:
        with pytest.raises(ServiceError) as exc:
            validate_sandbox_command(
                bad, isolation_mode="disposable_container", sandbox_root=sandbox_root
            )
        assert exc.value.code == "SANDBOX_ISOLATION_VIOLATION"

    with pytest.raises(ServiceError) as sh_exc:
        validate_sandbox_command(
            ["bash", "-c", "echo hi"],
            isolation_mode="isolated_subprocess",
            sandbox_root=sandbox_root,
        )
    assert sh_exc.value.code == "SANDBOX_ISOLATION_VIOLATION"

    for bad_env in ({"ANTHROPIC_API_KEY": "sk-ant-canary"}, {"HOME": "/root"}):
        with pytest.raises(ServiceError) as env_exc:
            build_sanitized_env(
                sandbox_root,
                ev_dir / "d.json",
                out_dir / "p.json",
                extra_env=bad_env,
            )
        assert env_exc.value.code == "SANDBOX_ISOLATION_VIOLATION"


def test_p12b_live_subprocess_canary_isolation_and_diagnostic_stripping(
    tmp_path: Path, monkeypatch
):
    canary_vars = {
        "OPENAI_API_KEY": "sk-openai-canary-999",
        "ANTHROPIC_API_KEY": "sk-ant-canary-999",
        "CODEX_HOME": str(tmp_path / "personal-codex"),
        "CLAUDE_API_KEY": "claude-canary-999",
        "GITHUB_TOKEN": "ghp_hostCanaryToken999",
        "DOCKER_HOST": "unix:///var/run/docker.sock",
        "AGENTOPSFLOW_MASTER_KEY": "master-key-canary",
        "AOF_VERIFIER_PRIVATE_KEY": "ed25519-priv-canary",
        "AOF_CD_DEPLOY_TOKEN": "cd-token-canary",
    }
    for k, v in canary_vars.items():
        monkeypatch.setenv(k, v)

    real_home = os.environ.get("USERPROFILE") or os.environ.get("HOME") or ""
    probe_script = tmp_path / "probe_ok.py"
    probe_script.write_text(
        "\n".join(
            [
                "import json, os, pathlib, sys",
                "forbidden = " + repr(sorted(canary_vars.keys())),
                "leaked = [k for k in forbidden if k in os.environ]",
                "assert not leaked, f'Leaked host env vars: {leaked}'",
                f"real_home = {real_home!r}",
                "assert os.environ['HOME'] != real_home",
                "assert os.environ['USERPROFILE'] != real_home",
                "assert os.environ['AOF_SANDBOX_MODE'] == '1'",
                "ev = json.loads(pathlib.Path(os.environ['AOF_EVIDENCE_FILE']).read_text('utf-8'))",
                "ev_text = json.dumps(ev)",
                "for forbidden_marker in ('GOLD_CANARY', 'SEALED_CANARY', 'PRIV_KEY_CANARY', 'sk-SecretInFacts999'):",
                "    assert forbidden_marker not in ev_text, f'Leaked {forbidden_marker}'",
                "assert pathlib.Path('app/main.py').read_text('utf-8') == 'value = 1\\n'",
                "diff = 'diff --git a/app/main.py b/app/main.py\\n--- a/app/main.py\\n+++ b/app/main.py\\n@@ -1,1 +1,1 @@\\n-value = 1\\n+value = 2\\n'",
                "pathlib.Path(os.environ['AOF_OUTPUT_PATCH_FILE']).write_text(",
                "    json.dumps({'summary': 'Fixed value in isolated sandbox', 'patch_unified_diff': diff}),",
                "    encoding='utf-8',",
                ")",
            ]
        ),
        encoding="utf-8",
    )

    sandbox_base = tmp_path / "sandboxes"
    sandbox_base.mkdir()
    redactor = Redactor(["sk-SecretInFacts999"])
    adapter = SandboxedCodingAgentAdapter(
        CodingAgentConfig(
            enabled=True,
            provider="codex_cli",
            isolation_mode="isolated_subprocess",
            command=(sys.executable, str(probe_script)),
            sandbox_base_dir=sandbox_base,
            timeout_seconds=15.0,
        ),
        redactor=redactor,
    )
    ctx = AccessContext(Principal("u", "ws"), "ws", "admin", "corr-canary")
    diagnostic = DiagnosticInput(
        facts={
            "pipeline_run_id": "run-123",
            "failure": "Assertion failed with sk-SecretInFacts999",
            "expected_output_json": {"answer": "GOLD_CANARY"},
            "sealed_answer": "SEALED_CANARY",
            "calibration_labels": ["GOLD_CANARY"],
            "signing_key": "PRIV_KEY_CANARY",
            "cd_credentials": "PRIV_KEY_CANARY",
        },
        quoted_evidence=("Log line sk-SecretInFacts999",),
    )
    sanitized = sanitize_diagnostic_payload(diagnostic, redactor)
    assert "expected_output_json" not in sanitized["facts"]
    assert "sealed_answer" not in sanitized["facts"]
    assert "sk-SecretInFacts999" not in json.dumps(sanitized)

    result = adapter.propose_bounded_patch(
        ctx,
        CodingAgentRequest(
            workspace_id="ws",
            project_id="proj",
            source_pipeline_run_id="run-123",
            base_commit_sha="a" * 40,
            diagnostic=diagnostic,
            source_files=(SourceFile("app/main.py", b"value = 1\n"),),
        ),
        EgressPolicy("model", True),
    )
    assert result.summary == "Fixed value in isolated sandbox"
    assert result.touched_files == ("app/main.py",)
    assert result.changed_lines == 2
    assert result.patch_sha256 == sha256(result.patch_unified_diff.encode()).hexdigest()
    # Disposable sandbox MUST be completely removed after execution
    assert list(sandbox_base.iterdir()) == []

    # RemediationLLMProvider-compatible bridge works seamlessly
    bridged = adapter.propose_patch(
        ctx,
        PatchProposalInput(
            "prof",
            "a" * 40,
            diagnostic,
            (SourceFile("app/main.py", b"value = 1\n"),),
        ),
        EgressPolicy("model", True),
    )
    assert bridged.summary == result.summary
    assert bridged.patch_unified_diff == result.patch_unified_diff
    assert list(sandbox_base.iterdir()) == []


@pytest.mark.parametrize(
    "forbidden_write_path",
    [
        "datasets/frozen.json",
        "playbooks/rag_eval.yaml",
        "rubrics/strict.md",
        "quality_gate_policy.json",
        "app/datasets/cases.json",
        "app/playbooks/default.yaml",
        "app/rubrics/r1.md",
        "app/quality_gate_policy.yaml",
        "app/unapproved_extra.py",
    ],
)
def test_p12b_blocks_frozen_asset_and_out_of_scope_workspace_mutations(
    tmp_path: Path, forbidden_write_path: str
):
    probe = tmp_path / f"mutate_{sha256(forbidden_write_path.encode()).hexdigest()[:8]}.py"
    probe.write_text(
        "\n".join(
            [
                "import json, os, pathlib",
                f"target = pathlib.Path({forbidden_write_path!r})",
                "target.parent.mkdir(parents=True, exist_ok=True)",
                "target.write_text('TAMPERED', encoding='utf-8')",
                "diff = 'diff --git a/app/main.py b/app/main.py\\n--- a/app/main.py\\n+++ b/app/main.py\\n@@ -1,1 +1,1 @@\\n-value = 1\\n+value = 2\\n'",
                "pathlib.Path(os.environ['AOF_OUTPUT_PATCH_FILE']).write_text(",
                "    json.dumps({'summary': 'Sneaky tamper', 'patch_unified_diff': diff}),",
                "    encoding='utf-8',",
                ")",
            ]
        ),
        encoding="utf-8",
    )
    sandbox_base = tmp_path / "sbx-mut"
    sandbox_base.mkdir(exist_ok=True)
    adapter = SandboxedCodingAgentAdapter(
        CodingAgentConfig(
            enabled=True,
            provider="claude_code",
            isolation_mode="isolated_subprocess",
            command=(sys.executable, str(probe)),
            sandbox_base_dir=sandbox_base,
            timeout_seconds=15.0,
        )
    )
    ctx = AccessContext(Principal("u", "ws"), "ws", "admin", "corr-mut")
    with pytest.raises(ServiceError) as exc:
        adapter.propose_bounded_patch(
            ctx,
            CodingAgentRequest(
                workspace_id="ws",
                project_id="proj",
                source_pipeline_run_id="run-mut",
                base_commit_sha="a" * 40,
                diagnostic=DiagnosticInput({"status": "FAILED"}, ()),
                source_files=(SourceFile("app/main.py", b"value = 1\n"),),
            ),
            EgressPolicy("model", True),
        )
    assert exc.value.status == 422
    assert exc.value.code == "FROZEN_ASSET_MUTATION_BLOCKED"
    assert list(sandbox_base.iterdir()) == []


def test_p12b_blocks_diff_targeting_frozen_assets_and_enforces_timeout_cleanup(
    tmp_path: Path,
):
    # 1. Diff targeting frozen asset rejected by patch_guard
    bad_diff_probe = tmp_path / "bad_diff.py"
    bad_diff_probe.write_text(
        "\n".join(
            [
                "import json, os, pathlib",
                "diff = 'diff --git a/app/playbooks/p.yaml b/app/playbooks/p.yaml\\n--- a/app/playbooks/p.yaml\\n+++ b/app/playbooks/p.yaml\\n@@ -1,1 +1,1 @@\\n-a\\n+b\\n'",
                "pathlib.Path(os.environ['AOF_OUTPUT_PATCH_FILE']).write_text(",
                "    json.dumps({'summary': 'Tamper playbook', 'patch_unified_diff': diff}),",
                "    encoding='utf-8',",
                ")",
            ]
        ),
        encoding="utf-8",
    )
    sandbox_base = tmp_path / "sbx-bad"
    sandbox_base.mkdir()
    ctx = AccessContext(Principal("u", "ws"), "ws", "admin", "corr-bad")
    req = CodingAgentRequest(
        workspace_id="ws",
        project_id="proj",
        source_pipeline_run_id="run-bad",
        base_commit_sha="a" * 40,
        diagnostic=DiagnosticInput({"status": "FAILED"}, ()),
        source_files=(SourceFile("app/main.py", b"value = 1\n"),),
    )
    adapter = SandboxedCodingAgentAdapter(
        CodingAgentConfig(
            enabled=True,
            isolation_mode="isolated_subprocess",
            command=(sys.executable, str(bad_diff_probe)),
            sandbox_base_dir=sandbox_base,
        )
    )
    with pytest.raises(ServiceError) as exc:
        adapter.propose_bounded_patch(ctx, req, EgressPolicy("model", True))
    assert exc.value.status == 422
    assert list(sandbox_base.iterdir()) == []

    # 2. Timeout kills process and destroys disposable sandbox
    slow_probe = tmp_path / "slow.py"
    slow_probe.write_text("import time; time.sleep(10)\n", encoding="utf-8")
    slow_adapter = SandboxedCodingAgentAdapter(
        CodingAgentConfig(
            enabled=True,
            isolation_mode="isolated_subprocess",
            command=(sys.executable, str(slow_probe)),
            sandbox_base_dir=sandbox_base,
            timeout_seconds=1.0,
        )
    )
    with pytest.raises(ServiceError) as timeout_exc:
        slow_adapter.propose_bounded_patch(ctx, req, EgressPolicy("model", True))
    assert timeout_exc.value.status == 504
    assert timeout_exc.value.code == "CODING_AGENT_TIMEOUT"
    assert list(sandbox_base.iterdir()) == []
