"""Specialized tests for directory ownership invariants, concurrency, safe unbind, and controlled project deletion."""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import threading
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.context import AccessContext, Principal
from app.models import (
    Artifact,
    AuditEntry,
    Credential,
    DeploymentEnvironment,
    DevelopmentHost,
    DevelopmentHostCommand,
    DevelopmentRuntime,
    DevelopmentService,
    DiagnosticReport,
    EvalCallRecord,
    EvalCase,
    EvalCaseResult,
    EvalDataset,
    EvalDatasetVersion,
    EvalExecution,
    EvalRun,
    GateHumanReview,
    GateWaiver,
    JudgeCalibration,
    LocalProjectBinding,
    PipelineBlueprint,
    PipelineRun,
    PortLease,
    Project,
    QualityGateDecision,
    QualityGatePolicy,
    Release,
    RemediationProposal,
    StageExecution,
    User,
    WorkspaceMembership,
)
from app.models.base import new_id, utcnow

LW = "/api/v1/local-workspace"


def _make_ident(secret: bytes, key_id: str, wid: str, parts: list[str]) -> dict:
    def _tok(path_str: str) -> str:
        return hmac.new(
            secret, f"aof-dir-v1:{wid}:{path_str}".encode("utf-8"), hashlib.sha256
        ).hexdigest()

    norm_chain = []
    cur = "d:\\work"
    norm_chain.append(cur)
    for part in parts:
        cur = f"{cur}\\{part.lower()}"
        norm_chain.append(cur)
    self_tok = _tok(norm_chain[-1])
    ancestors = [_tok(p) for p in reversed(norm_chain[:-1])]
    return {"version": 1, "key_id": key_id, "self": self_tok, "ancestors": ancestors}


def _pair_host_and_root(client, headers, *, name="win-host", os_family="WINDOWS", root_key="dev_root", fp=None):
    token_resp = client.post(
        f"{LW}/hosts/pairing-token",
        headers=headers,
        json={"name": name, "os_family": os_family},
    )
    assert token_resp.status_code == 201, token_resp.text
    pairing = token_resp.json()
    host_fp = fp or ("a" * 64)
    pair_resp = client.post(
        f"{LW}/companion/pair",
        json={
            "pairing_token": pairing["pairing_token"],
            "host_fingerprint": host_fp,
            "os_family": os_family,
        },
    )
    assert pair_resp.status_code == 200, pair_resp.text
    device = pair_resp.json()
    root_resp = client.post(
        f"{LW}/hosts/{pairing['host_id']}/roots",
        headers=headers,
        json={"opaque_root_key": root_key, "display_label": root_key},
    )
    assert root_resp.status_code == 201, root_resp.text
    return pairing["host_id"], root_resp.json()["id"], device


def _create_succeeded_discover_command(
    app, wid: str, host_id: str, root_id: str, result_json: dict
) -> str:
    cmd_id = new_id()
    with Session(app.state.engine) as db:
        db.add(
            DevelopmentHostCommand(
                id=cmd_id,
                workspace_id=wid,
                host_id=host_id,
                command_type="DISCOVER",
                target_type="AUTHORIZED_ROOT",
                target_id=root_id,
                client_run_token=new_id(),
                payload_json={"mode": result_json.get("mode", "projects"), "relative_path": "."},
                status="SUCCEEDED",
                expires_at=utcnow() + timedelta(minutes=5),
                finished_at=utcnow(),
                result_json=result_json,
            )
        )
        db.commit()
    return cmd_id


def _create_user_token(app, client, wid: str, subject: str, role: str) -> dict[str, str]:
    from app.adapters.identity import password_hash

    pw = "PassWord123!@#"
    with Session(app.state.engine) as db:
        u = User(
            id=new_id(),
            workspace_id=wid,
            subject=subject,
            display_name=subject,
            password_hash=password_hash(pw.encode()),
            identity_provider="local",
            enabled=True,
        )
        db.add(u)
        db.flush()
        db.add(
            WorkspaceMembership(
                id=new_id(), workspace_id=wid, user_id=u.id, role=role
            )
        )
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


def test_directory_ownership_exact_case_overlap_archived_and_cross_root(authenticated):
    app, client, headers = authenticated
    wid = headers["X-Workspace-Id"]
    host_id, root_parent, _ = _pair_host_and_root(
        client, headers, root_key="parent_root", fp="b" * 64
    )
    root_child_resp = client.post(
        f"{LW}/hosts/{host_id}/roots",
        headers=headers,
        json={"opaque_root_key": "child_root", "display_label": "Child Root"},
    )
    assert root_child_resp.status_code == 201
    root_child = root_child_resp.json()["id"]

    secret = b"s" * 32
    key_id = "1234567890abcdef"
    ident_nested_app = _make_ident(secret, key_id, wid, ["week4", "Health_Agent"])
    ident_week4 = _make_ident(secret, key_id, wid, ["week4"])
    ident_sub = _make_ident(secret, key_id, wid, ["week4", "Health_Agent", "backend"])

    cmd_parent = _create_succeeded_discover_command(
        app,
        wid,
        host_id,
        root_parent,
        {
            "mode": "projects",
            "projects": [
                {"relative_path": "week4", "directory_identity": ident_week4},
                {"relative_path": "week4/Health_Agent", "directory_identity": ident_nested_app},
                {"relative_path": "week4/Health_Agent/backend", "directory_identity": ident_sub},
            ],
        },
    )
    cmd_child = _create_succeeded_discover_command(
        app,
        wid,
        host_id,
        root_child,
        {
            "mode": "projects",
            "projects": [
                {"relative_path": "Health_Agent", "directory_identity": ident_nested_app},
                {"relative_path": ".", "directory_identity": ident_week4},
                {"relative_path": "Health_Agent/backend", "directory_identity": ident_sub},
            ],
        },
    )

    # 1. Bind week4/Health_Agent via parent root
    r1 = client.post(
        f"{LW}/bindings",
        headers=headers,
        json={
            "host_id": host_id,
            "authorized_root_id": root_parent,
            "relative_path": "week4/Health_Agent",
            "slug": "health-agent",
            "name": "Health Agent",
            "discovery_command_id": cmd_parent,
        },
    )
    assert r1.status_code == 201, r1.text
    proj_id = r1.json()["project_id"]
    # Public view must never leak directory_identity_json
    assert "directory_identity_json" not in r1.json()

    # 2. Windows case-insensitive exact duplicate -> DIRECTORY_ALREADY_BOUND
    r_case = client.post(
        f"{LW}/bindings",
        headers=headers,
        json={
            "host_id": host_id,
            "authorized_root_id": root_parent,
            "relative_path": "WEEK4/health_agent",
            "slug": "health-agent-2",
            "name": "Health Agent 2",
        },
    )
    assert r_case.status_code == 409
    assert r_case.json()["error"]["code"] == "DIRECTORY_ALREADY_BOUND"
    assert r_case.json()["error"]["details"]["conflicts"][0]["project_name"] == "Health Agent"

    # 3. Parent overlap (binding parent 'week4') -> DIRECTORY_OVERLAP_CONFLICT
    r_parent = client.post(
        f"{LW}/bindings",
        headers=headers,
        json={
            "host_id": host_id,
            "authorized_root_id": root_parent,
            "relative_path": "week4",
            "slug": "week4-big",
            "name": "Week 4 Big",
        },
    )
    assert r_parent.status_code == 409
    assert r_parent.json()["error"]["code"] == "DIRECTORY_OVERLAP_CONFLICT"
    assert r_parent.json()["error"]["details"]["conflicts"][0]["relation"] == "CONTAINS_BOUND_CHILD"

    # 4. Child overlap (binding 'week4/Health_Agent/backend') -> DIRECTORY_OVERLAP_CONFLICT
    r_child = client.post(
        f"{LW}/bindings",
        headers=headers,
        json={
            "host_id": host_id,
            "authorized_root_id": root_parent,
            "relative_path": "week4/Health_Agent/backend",
            "slug": "ha-backend",
            "name": "HA Backend",
        },
    )
    assert r_child.status_code == 409
    assert r_child.json()["error"]["code"] == "DIRECTORY_OVERLAP_CONFLICT"
    assert r_child.json()["error"]["details"]["conflicts"][0]["relation"] == "INSIDE_BOUND_PARENT"

    # 5. Cross-AuthorizedRoot exact & overlap conflict (via trusted command identity)
    r_x_exact = client.post(
        f"{LW}/bindings",
        headers=headers,
        json={
            "host_id": host_id,
            "authorized_root_id": root_child,
            "relative_path": "Health_Agent",
            "slug": "ha-cross",
            "name": "HA Cross",
            "discovery_command_id": cmd_child,
        },
    )
    assert r_x_exact.status_code == 409
    assert r_x_exact.json()["error"]["code"] == "DIRECTORY_ALREADY_BOUND"

    r_x_parent = client.post(
        f"{LW}/bindings",
        headers=headers,
        json={
            "host_id": host_id,
            "authorized_root_id": root_child,
            "relative_path": ".",
            "slug": "root-cross",
            "name": "Root Cross",
            "discovery_command_id": cmd_child,
        },
    )
    assert r_x_parent.status_code == 409
    assert r_x_parent.json()["error"]["code"] == "DIRECTORY_OVERLAP_CONFLICT"

    # 6. Archive Health Agent -> still participates in conflict checks & status projection!
    p_view = client.get(f"/api/v1/projects/{proj_id}", headers=headers).json()
    arch = client.patch(
        f"/api/v1/projects/{proj_id}",
        headers=headers,
        json={"version_no": p_view["version_no"], "status": "ARCHIVED"},
    )
    assert arch.status_code == 200

    chk = client.post(
        f"{LW}/roots/{root_child}/check-conflicts",
        headers=headers,
        json={
            "relative_paths": [".", "Health_Agent", "Health_Agent/backend", "fresh_app"],
            "discovery_command_id": cmd_child,
        },
    )
    assert chk.status_code == 200, chk.text
    statuses = chk.json()["statuses"]
    assert statuses["Health_Agent"]["status"] == "BOUND_ARCHIVED"
    assert statuses["."]["status"] == "CONTAINS_BOUND_CHILD"
    assert statuses["Health_Agent/backend"]["status"] == "INSIDE_BOUND_PARENT"
    assert statuses["fresh_app"]["status"] == "UNBOUND"

    # 7. Intra-batch overlap rejects atomically without creating orphan projects
    r_batch = client.post(
        f"{LW}/bindings/batch",
        headers=headers,
        json={
            "host_id": host_id,
            "authorized_root_id": root_parent,
            "items": [
                {"relative_path": "fresh_one", "slug": "fresh-one", "name": "Fresh One", "services": []},
                {"relative_path": "fresh_one/sub", "slug": "fresh-sub", "name": "Fresh Sub", "services": []},
            ],
        },
    )
    assert r_batch.status_code == 409
    assert r_batch.json()["error"]["code"] == "DIRECTORY_OVERLAP_CONFLICT"
    with Session(app.state.engine) as db:
        assert db.scalar(select(Project).where(Project.slug == "fresh-one")) is None


def test_concurrent_binding_serializes_overlap(authenticated):
    _, client, headers = authenticated
    host_id, root_id, _ = _pair_host_and_root(client, headers, fp="c" * 64)
    results: list[int] = []
    barrier = threading.Barrier(2)

    def _worker(rel: str, slug: str):
        barrier.wait()
        resp = client.post(
            f"{LW}/bindings",
            headers=headers,
            json={
                "host_id": host_id,
                "authorized_root_id": root_id,
                "relative_path": rel,
                "slug": slug,
                "name": slug,
            },
        )
        results.append(resp.status_code)

    t1 = threading.Thread(target=_worker, args=("mono", "mono-parent"))
    t2 = threading.Thread(target=_worker, args=("mono/sub", "mono-child"))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert sorted(results) == [201, 409]


def test_safe_unbind_archive_guard_and_historyless_project_deletion(authenticated, tmp_path: Path):
    app, client, headers = authenticated
    wid = headers["X-Workspace-Id"]
    op_headers = _create_user_token(app, client, wid, "op_user", "operator")
    host_id, root_id, _ = _pair_host_and_root(client, headers, fp="d" * 64)

    # Create a real local source folder to prove deletion never touches host files
    fake_src = tmp_path / "untouched_src"
    fake_src.mkdir()
    marker_file = fake_src / "app.py"
    marker_file.write_text("print('safe')\n", encoding="utf-8")

    b = client.post(
        f"{LW}/bindings",
        headers=op_headers,
        json={
            "host_id": host_id,
            "authorized_root_id": root_id,
            "relative_path": "mistake_app",
            "slug": "mistake-app",
            "name": "Mistake App",
        },
    ).json()
    proj_id = b["project_id"]
    binding_id = b["id"]
    svc = client.post(
        f"{LW}/bindings/{binding_id}/services",
        headers=op_headers,
        json={
            "name": "api",
            "service_kind": "BACKEND",
            "relative_root": ".",
            "launch_profile_json": {
                "executable": "python",
                "args": ["app.py"],
                "port": 8199,
                "shell": False,
            },
        },
    ).json()

    # Seed a terminal runtime WITH a dangling PortLease and a PENDING command -> must block unbind, archive, delete!
    rt_id = new_id()
    cmd_id = new_id()
    lease_id = new_id()
    with Session(app.state.engine) as db:
        db.add(
            DevelopmentRuntime(
                id=rt_id,
                workspace_id=wid,
                host_id=host_id,
                service_id=svc["id"],
                client_run_token=new_id(),
                status="STOPPED",
                health_status="UNKNOWN",
            )
        )
        db.flush()
        db.add(
            PortLease(
                id=lease_id,
                workspace_id=wid,
                host_id=host_id,
                host_fingerprint="d" * 64,
                bind_address="127.0.0.1",
                port=8199,
                protocol="tcp",
                runtime_id=rt_id,
                leased_until=utcnow() + timedelta(minutes=5),
            )
        )
        db.add(
            DevelopmentHostCommand(
                id=cmd_id,
                workspace_id=wid,
                host_id=host_id,
                command_type="STOP",
                target_type="DEVELOPMENT_RUNTIME",
                target_id=rt_id,
                client_run_token=new_id(),
                payload_json={},
                status="PENDING",
                expires_at=utcnow() + timedelta(minutes=5),
            )
        )
        db.commit()

    # Unbind blocked by PortLease
    unbind_blocked = client.delete(f"{LW}/bindings/{binding_id}", headers=op_headers)
    assert unbind_blocked.status_code == 409
    assert unbind_blocked.json()["error"]["code"] == "PORT_LEASE_ACTIVE"

    # Archive blocked by PortLease / HostCommand
    p = client.get(f"/api/v1/projects/{proj_id}", headers=op_headers).json()
    arch_blocked = client.patch(
        f"/api/v1/projects/{proj_id}",
        headers=op_headers,
        json={"version_no": p["version_no"], "status": "ARCHIVED"},
    )
    assert arch_blocked.status_code == 409
    assert arch_blocked.json()["error"]["code"] in {"ACTIVE_PORT_LEASE", "ACTIVE_HOST_COMMAND"}

    # Preview shows blockers
    prev_blocked = client.get(
        f"/api/v1/projects/{proj_id}/deletion-preview", headers=op_headers
    ).json()
    assert prev_blocked["can_delete"] is False
    blocker_codes = {x["code"] for x in prev_blocked["blockers"]}
    assert {"ACTIVE_PORT_LEASE", "ACTIVE_HOST_COMMAND"} <= blocker_codes

    # Release lease and complete command -> history-less project becomes deletable by operator with NORMAL confirmation!
    with Session(app.state.engine) as db:
        db.delete(db.get(PortLease, lease_id))
        cmd = db.get(DevelopmentHostCommand, cmd_id)
        assert cmd is not None
        cmd.status = "SUCCEEDED"
        cmd.finished_at = utcnow()
        db.commit()

    prev = client.get(
        f"/api/v1/projects/{proj_id}/deletion-preview", headers=op_headers
    ).json()
    assert prev["can_delete"] is True
    assert prev["has_business_history"] is False
    assert prev["confirmation_mode"] == "NORMAL"
    assert prev["counts"]["local_bindings"] == 1
    assert prev["counts"]["custom_gate_policies"] == 0

    del_resp = client.request(
        "DELETE",
        f"/api/v1/projects/{proj_id}",
        headers=op_headers,
        json={
            "version_no": prev["version_no"],
            "confirmed": True,
            "impact_digest": prev["impact_digest"],
        },
    )
    assert del_resp.status_code == 200, del_resp.text
    assert del_resp.json()["deleted"] is True
    assert del_resp.json()["deleted_counts"]["local_bindings"] == 1
    assert del_resp.json()["deleted_counts"]["projects"] == 1

    # Audit record preserved and host source untouched
    assert marker_file.read_text(encoding="utf-8") == "print('safe')\n"
    with Session(app.state.engine) as db:
        audit_row = db.scalar(
            select(AuditEntry).where(
                AuditEntry.workspace_id == wid,
                AuditEntry.operation == "project.delete",
                AuditEntry.resource_id == proj_id,
            )
        )
        assert audit_row is not None
        assert db.get(DevelopmentHostCommand, cmd_id) is None

    # Original directory can now be bound cleanly again!
    rebind = client.post(
        f"{LW}/bindings",
        headers=op_headers,
        json={
            "host_id": host_id,
            "authorized_root_id": root_id,
            "relative_path": "mistake_app",
            "slug": "mistake-app",
            "name": "Mistake App Fixed",
        },
    )
    assert rebind.status_code == 201, rebind.text


def test_history_project_deletion_all_fk_cycles_shared_artifacts_and_guards(
    authenticated, monkeypatch
):
    app, client, headers = authenticated
    wid = headers["X-Workspace-Id"]
    op_headers = _create_user_token(app, client, wid, "op_hist", "operator")
    ctx = AccessContext(Principal(new_id(), wid), wid, "admin", new_id())

    # Create a shared Credential and two projects: target (to delete) & sibling (to preserve)
    cred_id = new_id()
    p_target = client.post(
        "/api/v1/projects",
        headers=headers,
        json={"slug": "hist-target", "name": "History Target"},
    ).json()
    p_sibling = client.post(
        "/api/v1/projects",
        headers=headers,
        json={"slug": "hist-sibling", "name": "History Sibling"},
    ).json()
    tid = p_target["id"]
    sid = p_sibling["id"]

    # Put two artifacts in store: one exclusive to target, one shared by content_sha256 with sibling
    excl_bytes = b"exclusive-artifact-payload"
    excl_sha = hashlib.sha256(excl_bytes).hexdigest()
    shared_bytes = b"shared-artifact-payload"
    shared_sha = hashlib.sha256(shared_bytes).hexdigest()
    app.state.artifacts.put(ctx, io.BytesIO(excl_bytes), excl_sha)
    app.state.artifacts.put(ctx, io.BytesIO(shared_bytes), shared_sha)

    with Session(app.state.engine) as db:
        admin_user = db.scalar(select(User).where(User.workspace_id == wid))
        assert admin_user is not None
        db.add(
            Credential(
                id=cred_id,
                workspace_id=wid,
                name="shared-cred",
                kind="git",
                ciphertext="enc",
                key_version="v1",
            )
        )
        # Custom policy rev 2
        pol = QualityGatePolicy(
            id=new_id(),
            workspace_id=wid,
            project_id=tid,
            revision=2,
            rules_json=[{"id": "r1", "source": "TEST", "metric": "pass_rate", "comparison": "GE", "threshold": "1", "severity": "BLOCK"}],
            enabled=True,
        )
        bp = PipelineBlueprint(
            id=new_id(),
            workspace_id=wid,
            project_id=tid,
            revision=1,
            stage_config_json={"stages": []},
            template_version="1",
            rendered_jenkinsfile="pipeline {}",
            existing_jenkinsfile_mode="GENERATED",
        )
        db.add_all([pol, bp])
        db.flush()

        # Two pipeline runs with retry_of_run_id cycle + stage + artifacts
        run1 = PipelineRun(
            id=new_id(),
            workspace_id=wid,
            project_id=tid,
            blueprint_id=bp.id,
            policy_id=pol.id,
            client_run_token=new_id(),
            branch="main",
            parameters_json={},
            status="SUCCEEDED",
            trigger_type="MANUAL",
        )
        db.add(run1)
        db.flush()
        run2 = PipelineRun(
            id=new_id(),
            workspace_id=wid,
            project_id=tid,
            blueprint_id=bp.id,
            policy_id=pol.id,
            retry_of_run_id=run1.id,
            client_run_token=new_id(),
            branch="main",
            parameters_json={},
            status="FAILED",
            trigger_type="RETRY",
        )
        db.add(run2)
        db.flush()
        st1 = StageExecution(
            id=new_id(),
            workspace_id=wid,
            pipeline_run_id=run1.id,
            stage_key="unit_tests",
            ordinal=0,
            status="SUCCEEDED",
        )
        db.add(st1)
        db.flush()
        art_excl = Artifact(
            id=new_id(),
            workspace_id=wid,
            project_id=tid,
            pipeline_run_id=run1.id,
            stage_execution_id=st1.id,
            name="excl.log",
            media_type="text/plain",
            storage_key=excl_sha,
            content_sha256=excl_sha,
            size_bytes=len(excl_bytes),
        )
        art_shared_t = Artifact(
            id=new_id(),
            workspace_id=wid,
            project_id=tid,
            pipeline_run_id=run1.id,
            name="shared.log",
            media_type="text/plain",
            storage_key=shared_sha,
            content_sha256=shared_sha,
            size_bytes=len(shared_bytes),
        )
        art_shared_s = Artifact(
            id=new_id(),
            workspace_id=wid,
            project_id=sid,
            name="shared-sibling.log",
            media_type="text/plain",
            storage_key=shared_sha,
            content_sha256=shared_sha,
            size_bytes=len(shared_bytes),
        )
        art_shared_s_id = art_shared_s.id
        db.add_all([art_excl, art_shared_t, art_shared_s])
        db.flush()
        st1.log_artifact_id = art_excl.id

        # Dataset, Version, Case, Execution, EvalRun (with self cache ref & calibration cycle), CaseResult, CallRecord
        ds = EvalDataset(
            id=new_id(), workspace_id=wid, project_id=tid, name="ds1", sensitivity_level="INTERNAL"
        )
        db.add(ds)
        db.flush()
        dv = EvalDatasetVersion(
            id=new_id(),
            workspace_id=wid,
            dataset_id=ds.id,
            version_tag="v1",
            content_sha256="1" * 64,
            case_count=1,
            critical_case_count=0,
        )
        db.add(dv)
        db.flush()
        case = EvalCase(
            id=new_id(),
            workspace_id=wid,
            dataset_version_id=dv.id,
            case_key="c1",
            category="qa",
            tags_json=[],
            is_critical=False,
            input_json={"q": "hi"},
        )
        db.add(case)
        db.flush()
        ex = EvalExecution(
            id=new_id(),
            workspace_id=wid,
            project_id=tid,
            pipeline_run_id=run1.id,
            dataset_version_id=dv.id,
            status="CONSUMED",
            challenge_sha256="2" * 64,
            input_fetch_token_sha256="3" * 64,
            dataset_input_sha256="4" * 64,
            dataset_full_sha256="5" * 64,
            authoritative_config_sha256="6" * 64,
            expires_at=utcnow() - timedelta(minutes=1),
        )
        db.add(ex)
        db.flush()
        er1 = EvalRun(
            id=new_id(),
            workspace_id=wid,
            project_id=tid,
            pipeline_run_id=run1.id,
            dataset_version_id=dv.id,
            evaluator_type="builtin",
            evaluator_version="1",
            eval_config_hash="7" * 64,
            trial_index=1,
            total_trials=1,
            status="COMPLETED",
            execution_id=ex.id,
        )
        db.add(er1)
        db.flush()
        er2 = EvalRun(
            id=new_id(),
            workspace_id=wid,
            project_id=tid,
            pipeline_run_id=run2.id,
            dataset_version_id=dv.id,
            evaluator_type="builtin",
            evaluator_version="1",
            eval_config_hash="8" * 64,
            trial_index=1,
            total_trials=1,
            status="COMPLETED",
            cache_source_eval_run_id=er1.id,
        )
        db.add(er2)
        db.flush()
        cal = JudgeCalibration(
            id=new_id(),
            workspace_id=wid,
            project_id=tid,
            risk_tier="STANDARD_PRODUCTION",
            preset_snapshot_json={},
            status="QUALIFIED",
            judge_model="m",
            resolved_model_revision="r",
            scoring_prompt_sha256="a" * 64,
            rubric_sha256="b" * 64,
            sampling_decoding_params_sha256="c" * 64,
            calibration_dataset_version_id=dv.id,
            fingerprint_sha256="d" * 64,
            independent_family_count=1,
            human_fail_count=1,
            false_pass_count=0,
            human_pass_count=1,
            false_block_count=0,
            critical_human_fail_count=0,
            critical_false_pass_count=0,
            details_json={},
            source_eval_run_id=er1.id,
        )
        db.add(cal)
        db.flush()
        er1.judge_calibration_id = cal.id
        run2.baseline_eval_run_id = er1.id

        cr = EvalCaseResult(
            id=new_id(),
            workspace_id=wid,
            eval_run_id=er1.id,
            case_id=case.id,
            input_hash="9" * 64,
            status="PASS",
            metric_scores_json={},
            review_status="UNREVIEWED",
            actual_output_artifact_id=art_excl.id,
        )
        db.add(cr)
        db.flush()
        db.add(
            EvalCallRecord(
                id=new_id(),
                workspace_id=wid,
                eval_run_id=er1.id,
                case_result_id=cr.id,
                call_role="TARGET",
                raw_artifact_id=art_excl.id,
            )
        )

        # Gate decision, waiver, human review (APPROVED), Diagnostic, Remediation
        dec = QualityGateDecision(
            id=new_id(),
            workspace_id=wid,
            pipeline_run_id=run1.id,
            policy_id=pol.id,
            eval_run_id=er1.id,
            verdict="FAIL",
            comparability="NO_BASELINE",
            rule_results_json=[],
        )
        db.add(dec)
        db.flush()
        db.add(
            GateWaiver(
                id=new_id(),
                workspace_id=wid,
                decision_id=dec.id,
                actor_id=admin_user.id,
                reason="reviewed",
            )
        )
        db.add(
            GateHumanReview(
                id=new_id(),
                workspace_id=wid,
                project_id=tid,
                pipeline_run_id=run1.id,
                policy_id=pol.id,
                eval_run_id=er1.id,
                status="APPROVED",
                trigger_reasons_json=[],
                pending_cases_json=[],
                due_at=utcnow() + timedelta(hours=1),
                decided_by=admin_user.id,
                decided_at=utcnow(),
            )
        )
        diag = DiagnosticReport(
            id=new_id(),
            workspace_id=wid,
            pipeline_run_id=run2.id,
            eval_run_id=er2.id,
            facts_json=[],
            hypotheses_json=[],
            recommended_fixes_json=[],
            suggested_cases_json=[],
        )
        db.add(diag)
        db.flush()
        db.add(
            RemediationProposal(
                id=new_id(),
                workspace_id=wid,
                project_id=tid,
                source_run_id=run2.id,
                diagnostic_report_id=diag.id,
                requested_by=admin_user.id,
                status="REJECTED",
                routing_tier="FAST",
                model_profile_id="m1",
                model_config_sha256="e" * 64,
                target_branch="main",
                proposal_branch="fix/1",
                base_commit_sha="f" * 64,
                source_paths_json=["a.py"],
            )
        )

        # DeploymentEnvironment with rollback Release chain + current_healthy_release_id blocker
        env = DeploymentEnvironment(
            id=new_id(),
            workspace_id=wid,
            project_id=tid,
            name="staging",
            require_manual_approval=False,
            compose_project_name=f"aof-{tid[:8]}-staging",
        )
        env_id = env.id
        db.add(env)
        db.flush()
        rel1 = Release(
            id=new_id(),
            workspace_id=wid,
            project_id=tid,
            environment_id=env.id,
            pipeline_run_id=run1.id,
            commit_sha="1" * 40,
            image_tag="v1",
            image_digest="2" * 64,
            client_run_token=new_id(),
            is_rollback=False,
            status="HEALTHY",
        )
        db.add(rel1)
        db.flush()
        rel2 = Release(
            id=new_id(),
            workspace_id=wid,
            project_id=tid,
            environment_id=env.id,
            pipeline_run_id=run2.id,
            commit_sha="3" * 40,
            image_tag="v2",
            image_digest="4" * 64,
            client_run_token=new_id(),
            is_rollback=True,
            rollback_target_release_id=rel1.id,
            rollback_of_release_id=rel1.id,
            status="ROLLED_BACK",
        )
        db.add(rel2)
        db.flush()
        env.current_healthy_release_id = rel1.id

        # Project back-reference to baseline_eval_run_id
        target_proj = db.get(Project, tid)
        assert target_proj is not None
        target_proj.baseline_eval_run_id = er1.id

        # Sibling blueprint referencing target's dataset_version_id (foreign ref test!)
        sib_bp_id = new_id()
        db.add(
            PipelineBlueprint(
                id=sib_bp_id,
                workspace_id=wid,
                project_id=sid,
                revision=1,
                stage_config_json={
                    "stages": [{"key": "eval", "enabled": True, "parameters": {"dataset_version_id": dv.id}}]
                },
                template_version="1",
                rendered_jenkinsfile="pipeline {}",
                existing_jenkinsfile_mode="GENERATED",
            )
        )
        db.commit()

    # 1. Preview detects BOTH LIVE_DEPLOYMENT_PRESENT and FOREIGN_BLUEPRINT_DATASET_REFERENCE
    p1 = client.get(f"/api/v1/projects/{tid}/deletion-preview", headers=headers).json()
    assert p1["can_delete"] is False
    assert p1["has_business_history"] is True
    assert p1["confirmation_mode"] == "PROJECT_NAME"
    codes = {b["code"] for b in p1["blockers"]}
    assert "LIVE_DEPLOYMENT_PRESENT" in codes
    assert "FOREIGN_BLUEPRINT_DATASET_REFERENCE" in codes

    # Attempting delete while foreign ref exists -> 409 PROJECT_REFERENCED_BY_OTHER_PROJECT
    bad_ref = client.request(
        "DELETE",
        f"/api/v1/projects/{tid}",
        headers=headers,
        json={
            "version_no": p1["version_no"],
            "confirmed": True,
            "confirm_project_name": "History Target",
            "impact_digest": p1["impact_digest"],
        },
    )
    assert bad_ref.status_code == 409
    assert bad_ref.json()["error"]["code"] == "PROJECT_REFERENCED_BY_OTHER_PROJECT"

    # Remove foreign blueprint reference & clear live deployment pointer (simulate decommissioned env)
    with Session(app.state.engine) as db:
        db.delete(db.get(PipelineBlueprint, sib_bp_id))
        env_row = db.get(DeploymentEnvironment, env_id)
        assert env_row is not None
        env_row.current_healthy_release_id = None
        db.commit()

    p2 = client.get(f"/api/v1/projects/{tid}/deletion-preview", headers=headers).json()
    assert p2["can_delete"] is True
    assert p2["has_business_history"] is True

    # 2. Operator cannot permanently delete a project with business history -> 403
    op_try = client.request(
        "DELETE",
        f"/api/v1/projects/{tid}",
        headers=op_headers,
        json={
            "version_no": p2["version_no"],
            "confirmed": True,
            "confirm_project_name": "History Target",
            "impact_digest": p2["impact_digest"],
        },
    )
    assert op_try.status_code == 403

    # 3. Wrong confirmation project name -> 422 CONFIRMATION_NAME_MISMATCH
    bad_name = client.request(
        "DELETE",
        f"/api/v1/projects/{tid}",
        headers=headers,
        json={
            "version_no": p2["version_no"],
            "confirmed": True,
            "confirm_project_name": "Wrong Name",
            "impact_digest": p2["impact_digest"],
        },
    )
    assert bad_name.status_code == 422
    assert bad_name.json()["error"]["code"] == "CONFIRMATION_NAME_MISMATCH"

    # 4. Stale impact_digest -> 409 DELETION_IMPACT_CHANGED
    stale = client.request(
        "DELETE",
        f"/api/v1/projects/{tid}",
        headers=headers,
        json={
            "version_no": p2["version_no"],
            "confirmed": True,
            "confirm_project_name": "History Target",
            "impact_digest": "0" * 64,
        },
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "DELETION_IMPACT_CHANGED"

    # 5. Admin confirms with exact name & fresh digest -> atomic full deletion across all FK cycles!
    ok = client.request(
        "DELETE",
        f"/api/v1/projects/{tid}",
        headers=headers,
        json={
            "version_no": p2["version_no"],
            "confirmed": True,
            "confirm_project_name": "History Target",
            "impact_digest": p2["impact_digest"],
        },
    )
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["deleted"] is True
    assert body["deleted_counts"]["releases"] == 2
    assert body["deleted_counts"]["pipeline_runs"] == 2
    assert body["deleted_counts"]["eval_runs"] == 2
    assert body["deleted_counts"]["projects"] == 1
    assert body["artifact_cleanup"]["cleaned"] == 1
    assert body["artifact_cleanup"]["shared_preserved"] == 1
    assert body["artifact_cleanup"]["failed"] == 0

    # Verify exclusive file removed, shared file & sibling artifact & Credential preserved!
    assert not (app.state.settings.artifacts_dir / wid / excl_sha).exists()
    assert (app.state.settings.artifacts_dir / wid / shared_sha).exists()
    with Session(app.state.engine) as db:
        assert db.get(Project, tid) is None
        assert db.get(Project, sid) is not None
        assert db.get(Credential, cred_id) is not None
        assert db.get(Artifact, art_shared_s_id) is not None


def test_partial_artifact_unlink_failure_is_reported_honestly(authenticated, monkeypatch):
    app, client, headers = authenticated
    wid = headers["X-Workspace-Id"]
    ctx = AccessContext(Principal(new_id(), wid), wid, "admin", new_id())
    proj = client.post(
        "/api/v1/projects",
        headers=headers,
        json={"slug": "art-fail", "name": "Art Fail"},
    ).json()
    pid = proj["id"]
    payload = b"cannot-unlink-me"
    sha = hashlib.sha256(payload).hexdigest()
    app.state.artifacts.put(ctx, io.BytesIO(payload), sha)
    with Session(app.state.engine) as db:
        db.add(
            Artifact(
                id=new_id(),
                workspace_id=wid,
                project_id=pid,
                name="locked.log",
                media_type="text/plain",
                storage_key=sha,
                content_sha256=sha,
                size_bytes=len(payload),
            )
        )
        db.commit()

    prev = client.get(f"/api/v1/projects/{pid}/deletion-preview", headers=headers).json()
    assert prev["can_delete"] is True

    def _boom(*args, **kwargs):
        raise OSError("EACCES")

    monkeypatch.setattr(app.state.artifacts, "delete_if_unreferenced", _boom)

    res = client.request(
        "DELETE",
        f"/api/v1/projects/{pid}",
        headers=headers,
        json={
            "version_no": prev["version_no"],
            "confirmed": True,
            "confirm_project_name": "Art Fail",
            "impact_digest": prev["impact_digest"],
        },
    )
    assert res.status_code == 200
    assert res.json()["deleted"] is True
    assert res.json()["artifact_cleanup"]["failed"] == 1
    assert res.json()["artifact_cleanup"]["cleaned"] == 0


def test_cross_root_identity_fails_closed_and_canonicalizes(authenticated):
    """P1-01 & P2-04: cross-root binds require comparable authenticated identities; extra fields stripped."""
    from app.domains.local_workspace.ownership import (
        is_valid_directory_identity,
        sanitize_discovery_result_identities,
    )

    app, client, headers = authenticated
    wid = headers["X-Workspace-Id"]
    host_id, root_a, _ = _pair_host_and_root(client, headers, root_key="root_a", fp="e" * 64)
    root_b = client.post(
        f"{LW}/hosts/{host_id}/roots",
        headers=headers,
        json={"opaque_root_key": "root_b", "display_label": "Root B"},
    ).json()["id"]

    secret = b"k" * 32
    key_id = "1122334455667788"
    ident_app = _make_ident(secret, key_id, wid, ["nested", "app"])
    ident_disjoint = _make_ident(secret, key_id, wid, ["other_root", "other"])
    cmd_a = _create_succeeded_discover_command(
        app,
        wid,
        host_id,
        root_a,
        {
            "mode": "projects",
            "projects": [{"relative_path": "nested/app", "directory_identity": ident_app}],
        },
    )
    # 1. Bind nested/app under root_a with valid identity
    r1 = client.post(
        f"{LW}/bindings",
        headers=headers,
        json={
            "host_id": host_id,
            "authorized_root_id": root_a,
            "relative_path": "nested/app",
            "slug": "root-a-app",
            "name": "Root A App",
            "discovery_command_id": cmd_a,
        },
    )
    assert r1.status_code == 201, r1.text

    # 2. Bind under root_b WITHOUT discovery_command_id -> MUST fail closed (409 DIRECTORY_IDENTITY_REQUIRED)
    r_no_ident = client.post(
        f"{LW}/bindings",
        headers=headers,
        json={
            "host_id": host_id,
            "authorized_root_id": root_b,
            "relative_path": "app",
            "slug": "root-b-no-ident",
            "name": "Root B No Ident",
        },
    )
    assert r_no_ident.status_code == 409
    assert r_no_ident.json()["error"]["code"] == "DIRECTORY_IDENTITY_REQUIRED"

    # 3. Bind under root_b with mismatched key_id -> MUST fail closed
    ident_wrong_key = _make_ident(secret, "9988776655443322", wid, ["other_root", "other"])
    cmd_b_bad = _create_succeeded_discover_command(
        app,
        wid,
        host_id,
        root_b,
        {
            "mode": "projects",
            "projects": [{"relative_path": "other", "directory_identity": ident_wrong_key}],
        },
    )
    r_wrong_key = client.post(
        f"{LW}/bindings",
        headers=headers,
        json={
            "host_id": host_id,
            "authorized_root_id": root_b,
            "relative_path": "other",
            "slug": "root-b-bad-key",
            "name": "Root B Bad Key",
            "discovery_command_id": cmd_b_bad,
        },
    )
    assert r_wrong_key.status_code == 409
    assert r_wrong_key.json()["error"]["code"] == "DIRECTORY_IDENTITY_REQUIRED"

    # 4. Valid comparable identity for genuinely disjoint folder on root_b -> succeeds!
    cmd_b_ok = _create_succeeded_discover_command(
        app,
        wid,
        host_id,
        root_b,
        {
            "mode": "projects",
            "projects": [{"relative_path": "other", "directory_identity": ident_disjoint}],
        },
    )
    r_ok = client.post(
        f"{LW}/bindings",
        headers=headers,
        json={
            "host_id": host_id,
            "authorized_root_id": root_b,
            "relative_path": "other",
            "slug": "root-b-ok",
            "name": "Root B Ok",
            "discovery_command_id": cmd_b_ok,
        },
    )
    assert r_ok.status_code == 201, r_ok.text

    # 5. Extra host_path field in directory_identity is rejected & stripped
    tainted = {**ident_app, "host_path": r"D:\secret\app"}
    assert is_valid_directory_identity(tainted) is False
    cleaned = sanitize_discovery_result_identities(
        {"mode": "inspect", "project": {"relative_path": "app", "directory_identity": tainted}}
    )
    assert "directory_identity" not in cleaned["project"]


def test_concurrent_artifact_publication_and_post_commit_db_error_preserve_files(
    authenticated, monkeypatch
):
    """P1-02 & P2-06: concurrent put / active publishing_scope / post-commit DB failure defer unlink safely."""
    from sqlalchemy.exc import OperationalError
    from app.domains.pipelines import cleanup as pipe_cleanup

    app, client, headers = authenticated
    wid = headers["X-Workspace-Id"]
    ctx = AccessContext(Principal(new_id(), wid), wid, "admin", new_id())

    # 1. Active publishing_scope protects uncommitted upload from delete_if_unreferenced
    blob = b"sibling-in-flight-upload"
    sha = hashlib.sha256(blob).hexdigest()
    with app.state.artifacts.publishing_scope(ctx):
        app.state.artifacts.put(ctx, io.BytesIO(blob), sha)
        outcome = app.state.artifacts.delete_if_unreferenced(ctx, sha, lambda: False)
        assert outcome == "DEFERRED"
        assert (app.state.settings.artifacts_dir / wid / sha).exists()

    # 2. Post-snapshot concurrent put(X) causes expected_token mismatch -> DEFERRED
    token_before = app.state.artifacts.content_token(ctx, sha)
    assert token_before is not None
    app.state.artifacts.put(ctx, io.BytesIO(blob), sha)
    outcome2 = app.state.artifacts.delete_if_unreferenced(
        ctx, sha, lambda: False, expected_token=token_before
    )
    assert outcome2 == "DEFERRED"
    assert (app.state.settings.artifacts_dir / wid / sha).exists()

    # 3. Post-commit OperationalError during reference check returns 200 with deferred=1 and preserves file
    proj = client.post(
        "/api/v1/projects",
        headers=headers,
        json={"slug": "db-err-post-commit", "name": "DB Err Post Commit"},
    ).json()
    pid = proj["id"]
    with Session(app.state.engine) as db:
        db.add(
            Artifact(
                id=new_id(),
                workspace_id=wid,
                project_id=pid,
                name="keep.log",
                media_type="text/plain",
                storage_key=sha,
                content_sha256=sha,
                size_bytes=len(blob),
            )
        )
        db.commit()

    prev = client.get(f"/api/v1/projects/{pid}/deletion-preview", headers=headers).json()

    def _db_boom(*args, **kwargs):
        raise OperationalError("SELECT 1", {}, Exception("connection dropped"))

    monkeypatch.setattr(pipe_cleanup, "is_artifact_storage_key_referenced", _db_boom)
    res = client.request(
        "DELETE",
        f"/api/v1/projects/{pid}",
        headers=headers,
        json={
            "version_no": prev["version_no"],
            "confirmed": True,
            "confirm_project_name": "DB Err Post Commit",
            "impact_digest": prev["impact_digest"],
        },
    )
    assert res.status_code == 200, res.text
    assert res.json()["deleted"] is True
    assert res.json()["artifact_cleanup"]["deferred"] == 1
    assert (app.state.settings.artifacts_dir / wid / sha).exists()


def test_substituted_binding_changes_impact_digest_and_malformed_policy_is_history(authenticated):
    """P1-03, P2-01, P2-05, P3-02: resource ID digest, incoming FKs, malformed policy, accurate policy count."""
    app, client, headers = authenticated
    wid = headers["X-Workspace-Id"]
    host_id, root_id, _ = _pair_host_and_root(client, headers, fp="f" * 64)

    b1 = client.post(
        f"{LW}/bindings",
        headers=headers,
        json={
            "host_id": host_id,
            "authorized_root_id": root_id,
            "relative_path": "dir_a",
            "slug": "sub-target",
            "name": "Sub Target",
        },
    ).json()
    pid = b1["project_id"]

    prev_a = client.get(f"/api/v1/projects/{pid}/deletion-preview", headers=headers).json()
    assert prev_a["has_business_history"] is False
    assert prev_a["counts"]["local_bindings"] == 1

    # Substitute binding A with binding B (same project version_no and same count=1!)
    assert client.delete(f"{LW}/bindings/{b1['id']}", headers=headers).status_code == 204
    b2 = client.post(
        f"{LW}/bindings",
        headers=headers,
        json={
            "host_id": host_id,
            "authorized_root_id": root_id,
            "project_id": pid,
            "relative_path": "dir_b",
        },
    )
    assert b2.status_code == 201, b2.text

    prev_b = client.get(f"/api/v1/projects/{pid}/deletion-preview", headers=headers).json()
    assert prev_b["version_no"] == prev_a["version_no"]
    assert prev_b["counts"]["local_bindings"] == 1
    assert prev_b["impact_digest"] != prev_a["impact_digest"]

    # Stale digest from A MUST be rejected with 409 DELETION_IMPACT_CHANGED!
    stale = client.request(
        "DELETE",
        f"/api/v1/projects/{pid}",
        headers=headers,
        json={
            "version_no": prev_a["version_no"],
            "confirmed": True,
            "impact_digest": prev_a["impact_digest"],
        },
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "DELETION_IMPACT_CHANGED"

    # P2-05 & P3-02: Malformed rev-1 policy (rules_json={}) is treated as business history;
    # 1 default rev-1 + 1 custom rev-2 reports custom_gate_policies == 1.
    with Session(app.state.engine) as db:
        pol1 = db.scalar(
            select(QualityGatePolicy).where(
                QualityGatePolicy.workspace_id == wid,
                QualityGatePolicy.project_id == pid,
                QualityGatePolicy.revision == 1,
            )
        )
        assert pol1 is not None
        pol1.rules_json = {}
        db.commit()

    prev_malformed = client.get(f"/api/v1/projects/{pid}/deletion-preview", headers=headers).json()
    assert prev_malformed["has_business_history"] is True
    assert prev_malformed["confirmation_mode"] == "PROJECT_NAME"
    assert prev_malformed["counts"]["custom_gate_policies"] == 1

    with Session(app.state.engine) as db:
        pol1 = db.scalar(
            select(QualityGatePolicy).where(
                QualityGatePolicy.workspace_id == wid,
                QualityGatePolicy.project_id == pid,
                QualityGatePolicy.revision == 1,
            )
        )
        assert pol1 is not None
        pol1.rules_json = []
        db.add(
            QualityGatePolicy(
                id=new_id(),
                workspace_id=wid,
                project_id=pid,
                revision=2,
                rules_json=[{"id": "r", "source": "TEST", "metric": "pass_rate", "comparison": "GE", "threshold": "1", "severity": "BLOCK"}],
                enabled=True,
            )
        )
        db.commit()

    prev_two = client.get(f"/api/v1/projects/{pid}/deletion-preview", headers=headers).json()
    assert prev_two["counts"]["quality_gate_policies"] == 2
    assert prev_two["counts"]["custom_gate_policies"] == 1

    # P2-01: Sibling Artifact referencing target's PipelineRun/StageExecution and
    # sibling EvalCallRecord referencing target's EvalCaseResult are caught in preflight!
    sib = client.post(
        "/api/v1/projects",
        headers=headers,
        json={"slug": "fk-sib", "name": "FK Sibling"},
    ).json()
    sid = sib["id"]
    with Session(app.state.engine) as db:
        bp = PipelineBlueprint(
            id=new_id(),
            workspace_id=wid,
            project_id=pid,
            revision=1,
            stage_config_json={"stages": []},
            template_version="1",
            rendered_jenkinsfile="pipeline {}",
            existing_jenkinsfile_mode="GENERATED",
        )
        pol_t = db.scalar(
            select(QualityGatePolicy).where(
                QualityGatePolicy.workspace_id == wid,
                QualityGatePolicy.project_id == pid,
                QualityGatePolicy.revision == 1,
            )
        )
        assert pol_t is not None
        db.add(bp)
        db.flush()
        run_t = PipelineRun(
            id=new_id(),
            workspace_id=wid,
            project_id=pid,
            blueprint_id=bp.id,
            policy_id=pol_t.id,
            client_run_token=new_id(),
            branch="main",
            parameters_json={},
            status="SUCCEEDED",
            trigger_type="MANUAL",
        )
        db.add(run_t)
        db.flush()
        stage_t = StageExecution(
            id=new_id(),
            workspace_id=wid,
            pipeline_run_id=run_t.id,
            stage_key="test",
            ordinal=0,
            status="SUCCEEDED",
        )
        db.add(stage_t)
        db.flush()
        db.add(
            Artifact(
                id=new_id(),
                workspace_id=wid,
                project_id=sid,
                pipeline_run_id=run_t.id,
                stage_execution_id=stage_t.id,
                name="cross.log",
                media_type="text/plain",
                storage_key="a" * 64,
                content_sha256="a" * 64,
                size_bytes=1,
            )
        )
        ds = EvalDataset(
            id=new_id(), workspace_id=wid, project_id=pid, name="ds", sensitivity_level="INTERNAL"
        )
        db.add(ds)
        db.flush()
        dv = EvalDatasetVersion(
            id=new_id(),
            workspace_id=wid,
            dataset_id=ds.id,
            version_tag="v1",
            content_sha256="b" * 64,
            case_count=1,
            critical_case_count=0,
        )
        db.add(dv)
        db.flush()
        case = EvalCase(
            id=new_id(),
            workspace_id=wid,
            dataset_version_id=dv.id,
            case_key="c1",
            category="qa",
            tags_json=[],
            is_critical=False,
            input_json={"q": "hi"},
        )
        db.add(case)
        db.flush()
        er_t = EvalRun(
            id=new_id(),
            workspace_id=wid,
            project_id=pid,
            pipeline_run_id=run_t.id,
            dataset_version_id=dv.id,
            evaluator_type="builtin",
            evaluator_version="1",
            eval_config_hash="d" * 64,
            trial_index=1,
            total_trials=1,
            status="COMPLETED",
        )
        db.add(er_t)
        db.flush()
        cr_t = EvalCaseResult(
            id=new_id(),
            workspace_id=wid,
            eval_run_id=er_t.id,
            case_id=case.id,
            input_hash="c" * 64,
            status="PASS",
            metric_scores_json={},
            review_status="UNREVIEWED",
        )
        db.add(cr_t)
        db.flush()
        bp_s = PipelineBlueprint(
            id=new_id(),
            workspace_id=wid,
            project_id=sid,
            revision=1,
            stage_config_json={"stages": []},
            template_version="1",
            rendered_jenkinsfile="pipeline {}",
            existing_jenkinsfile_mode="GENERATED",
        )
        pol_s = db.scalar(
            select(QualityGatePolicy).where(
                QualityGatePolicy.workspace_id == wid,
                QualityGatePolicy.project_id == sid,
                QualityGatePolicy.revision == 1,
            )
        )
        assert pol_s is not None
        db.add(bp_s)
        db.flush()
        run_s = PipelineRun(
            id=new_id(),
            workspace_id=wid,
            project_id=sid,
            blueprint_id=bp_s.id,
            policy_id=pol_s.id,
            client_run_token=new_id(),
            branch="main",
            parameters_json={},
            status="SUCCEEDED",
            trigger_type="MANUAL",
        )
        db.add(run_s)
        db.flush()
        ds_s = EvalDataset(
            id=new_id(), workspace_id=wid, project_id=sid, name="ds-s", sensitivity_level="INTERNAL"
        )
        db.add(ds_s)
        db.flush()
        dv_s = EvalDatasetVersion(
            id=new_id(),
            workspace_id=wid,
            dataset_id=ds_s.id,
            version_tag="v1",
            content_sha256="e" * 64,
            case_count=1,
            critical_case_count=0,
        )
        db.add(dv_s)
        db.flush()
        er_s = EvalRun(
            id=new_id(),
            workspace_id=wid,
            project_id=sid,
            pipeline_run_id=run_s.id,
            dataset_version_id=dv_s.id,
            evaluator_type="builtin",
            evaluator_version="1",
            eval_config_hash="f" * 64,
            trial_index=1,
            total_trials=1,
            status="COMPLETED",
        )
        db.add(er_s)
        db.flush()
        db.add(
            EvalCallRecord(
                id=new_id(),
                workspace_id=wid,
                eval_run_id=er_s.id,
                case_result_id=cr_t.id,
                call_role="TARGET",
            )
        )
        db.commit()

    prev_fk = client.get(f"/api/v1/projects/{pid}/deletion-preview", headers=headers).json()
    assert prev_fk["can_delete"] is False
    fk_codes = {b["code"] for b in prev_fk["blockers"]}
    assert "FOREIGN_ARTIFACT_REFERENCE" in fk_codes
    assert "FOREIGN_EVAL_CALL_RECORD_REFERENCE" in fk_codes


def test_legacy_backfill_rejects_mismatched_key_id_and_terminal_cmd_changes_digest(authenticated):
    """Verify legacy NULL backfill refuses incomparable key_ids and terminal host commands affect impact_digest."""
    from app.domains.local_workspace.ownership import backfill_null_binding_identities
    from app.models.local_workspace import DevelopmentHost

    app, client, headers = authenticated
    wid = headers["X-Workspace-Id"]
    ctx = AccessContext(Principal(new_id(), wid), wid, "admin", new_id())
    host_id, root_a, _ = _pair_host_and_root(client, headers, root_key="bf_root_a", fp="7" * 64)
    root_b = client.post(
        f"{LW}/hosts/{host_id}/roots",
        headers=headers,
        json={"opaque_root_key": "bf_root_b", "display_label": "Backfill Root B"},
    ).json()["id"]

    secret = b"z" * 32
    ident_k1_a = _make_ident(secret, "aaaa1111bbbb2222", wid, ["root_a", "app_a"])
    ident_k1_b = _make_ident(secret, "aaaa1111bbbb2222", wid, ["root_b", "app_b"])
    ident_k2_b = _make_ident(secret, "cccc3333dddd4444", wid, ["root_b", "app_b"])

    # Seed binding A with valid K1 identity, and legacy NULL binding B on root_b
    cmd_a = _create_succeeded_discover_command(
        app,
        wid,
        host_id,
        root_a,
        {"mode": "projects", "projects": [{"relative_path": "app_a", "directory_identity": ident_k1_a}]},
    )
    ba = client.post(
        f"{LW}/bindings",
        headers=headers,
        json={
            "host_id": host_id,
            "authorized_root_id": root_a,
            "relative_path": "app_a",
            "slug": "bf-a",
            "name": "BF A",
            "discovery_command_id": cmd_a,
        },
    ).json()
    proj_b = client.post(
        "/api/v1/projects", headers=headers, json={"slug": "bf-b", "name": "BF B"}
    ).json()
    bb_id = new_id()
    with Session(app.state.engine) as db:
        db.add(
            LocalProjectBinding(
                id=bb_id,
                workspace_id=wid,
                host_id=host_id,
                authorized_root_id=root_b,
                project_id=proj_b["id"],
                relative_path="app_b",
                directory_identity_json=None,
            )
        )
        db.commit()

    # 1. Backfill with mismatched key_id (K2 vs peer's K1) MUST be rejected (stays NULL)
    with Session(app.state.engine) as db:
        host_row = db.get(DevelopmentHost, host_id)
        assert host_row is not None
        backfill_null_binding_identities(
            db,
            ctx,
            host_row,
            root_b,
            {"mode": "projects", "projects": [{"relative_path": "app_b", "directory_identity": ident_k2_b}]},
        )
        db.commit()
    with Session(app.state.engine) as db:
        row_b = db.get(LocalProjectBinding, bb_id)
        assert row_b is not None
        assert row_b.directory_identity_json is None

    # 2. Backfill with matching key_id (K1) and disjoint directory succeeds cleanly
    with Session(app.state.engine) as db:
        host_row = db.get(DevelopmentHost, host_id)
        assert host_row is not None
        backfill_null_binding_identities(
            db,
            ctx,
            host_row,
            root_b,
            {"mode": "projects", "projects": [{"relative_path": "app_b", "directory_identity": ident_k1_b}]},
        )
        db.commit()
    with Session(app.state.engine) as db:
        row_b = db.get(LocalProjectBinding, bb_id)
        assert row_b is not None
        assert row_b.directory_identity_json == ident_k1_b

    # 3. Adding a terminal DevelopmentHostCommand after deletion-preview changes counts & impact_digest
    svc = client.post(
        f"{LW}/bindings/{ba['id']}/services",
        headers=headers,
        json={
            "name": "web",
            "service_kind": "FRONTEND",
            "relative_root": ".",
            "launch_profile_json": {"executable": "python", "args": ["app.py"], "port": 8211, "shell": False},
        },
    ).json()
    rt_id = new_id()
    with Session(app.state.engine) as db:
        db.add(
            DevelopmentRuntime(
                id=rt_id,
                workspace_id=wid,
                host_id=host_id,
                service_id=svc["id"],
                client_run_token=new_id(),
                status="STOPPED",
                health_status="UNKNOWN",
            )
        )
        db.commit()

    prev1 = client.get(f"/api/v1/projects/{ba['project_id']}/deletion-preview", headers=headers).json()
    assert prev1["counts"]["host_commands"] == 0

    with Session(app.state.engine) as db:
        db.add(
            DevelopmentHostCommand(
                id=new_id(),
                workspace_id=wid,
                host_id=host_id,
                command_type="STOP",
                target_type="DEVELOPMENT_RUNTIME",
                target_id=rt_id,
                client_run_token=new_id(),
                payload_json={},
                status="SUCCEEDED",
                expires_at=utcnow() + timedelta(minutes=5),
                finished_at=utcnow(),
            )
        )
        db.commit()

    prev2 = client.get(f"/api/v1/projects/{ba['project_id']}/deletion-preview", headers=headers).json()
    assert prev2["counts"]["host_commands"] == 1
    assert prev2["impact_digest"] != prev1["impact_digest"]

    stale = client.request(
        "DELETE",
        f"/api/v1/projects/{ba['project_id']}",
        headers=headers,
        json={"version_no": prev1["version_no"], "confirmed": True, "impact_digest": prev1["impact_digest"]},
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "DELETION_IMPACT_CHANGED"

    ok = client.request(
        "DELETE",
        f"/api/v1/projects/{ba['project_id']}",
        headers=headers,
        json={"version_no": prev2["version_no"], "confirmed": True, "impact_digest": prev2["impact_digest"]},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["deleted_counts"]["host_commands"] == 1
