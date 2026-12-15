import base64
import os
import shutil
import stat
import tempfile
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select
from test_phase4_diagnostics import add_evaluation, configure
from test_projects_and_blueprints import git, initialize, record_tree

from app.adapters.git import RoutingGitProvider
from app.adapters.git.remediation import RemediationGitAdapter
from app.adapters.protocols import PatchProposalOutput, PreparedCandidate, RepoRef
from app.api.deps import access
from app.api.remediations_routes import router
from app.core.context import AccessContext, Principal
from app.core.errors import ServiceError
from app.core.redaction import Redactor
from app.domains.remediations import reconcile_remediations
from app.domains.remediations.patch_guard import validate_unified_diff
from app.domains.remediations.state_machine import transition
from app.models import (
    EvalDataset,
    EvalRun,
    GateWaiver,
    PipelineBlueprint,
    PipelineRun,
    Project,
    QualityGateDecision,
    QualityGatePolicy,
    Release,
    RemediationProposal,
    StageExecution,
    User,
)

pytest_plugins = ["test_pipeline_runs_and_jenkins"]

SOURCE = "app/main.py"
BEFORE = b"value = 1\n"
AFTER = b"value = 2\n"


@pytest.fixture
def tmp_path():
    # Inherit the Windows sandbox ACL. Python 3.13+ creates 0700 directories
    # with an ACL that can exclude the restricted test process itself.
    root = Path(tempfile.gettempdir()) / f"aof-remediation-test-{uuid4().hex}"
    root.mkdir(mode=0o777 if os.name == "nt" else 0o700)

    def writable(func, path, exc):
        os.chmod(path, stat.S_IWRITE)
        func(path)

    try:
        yield root
    finally:
        shutil.rmtree(root, onexc=writable)


def diff(path=SOURCE):
    return (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
        "@@ -1,1 +1,1 @@\n-value = 1\n+value = 2\n"
    )


def guard(text, *paths):
    return validate_unified_diff(text, allowed_source_paths=set(paths or [SOURCE]))


def test_guard():
    paths = [SOURCE, "src/ui.vue", "prompts/p.j2", "contexts/note.md"]
    raw = "".join(map(diff, paths))
    patch = guard(raw.replace("\n", "\r\n"), *paths)
    assert patch.normalized_diff == raw
    assert patch.changed_lines == 8 and patch.touched_files == tuple(paths)
    assert patch.patch_sha256 == sha256(raw.encode()).hexdigest()
    with pytest.raises(ServiceError) as exc:
        validate_unified_diff(
            diff(), allowed_source_paths={SOURCE}, redactor=Redactor(["value = 2"])
        )
    assert exc.value.code == "SECRET_DETECTED"
    with pytest.raises(ServiceError):
        guard(diff(), "src/other.py")


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/ci.yml",
        "app/.github/a.yml",
        "app/.git/config.py",
        "Jenkinsfile",
        "src/Jenkinsfile.py",
        "eval/x.py",
        "app/tests/foo.py",
        "app/test/a.py",
        "app/EVAL/a.py",
        "app/.env",
        "app/.env.production.json",
        "src/../foo.py",
        "app//foo.py",
        "src/./foo.py",
        "src/secret.pem",
        "src/a.key",
        "src/package.json",
        "src/package-lock.json",
        "app/pyproject.toml",
        "app/migrations/1.py",
        "app/infrastructure/x.yml",
        "src/requirements-dev.txt",
        "app/Dockerfile.py",
        "src/docker-compose.yml",
        "/app/main.py",
        "app/dir\\a.py",
        "C:/app/a.py",
        "//host/app/a.py",
        "app/\x00x.py",
        "app/test.exe",
    ],
)
def test_guard_path_denials(path):
    with pytest.raises(ServiceError):
        guard(diff(path), path)


@pytest.mark.parametrize(
    "raw",
    [
        "",
        diff() * 2,
        diff().replace("a/app/main.py\n", "/dev/null\n"),
        diff().replace("+++ b/app/main.py", "+++ /dev/null"),
        diff().replace("+++ b/app", "+++ b/src"),
        diff().replace("@@ -1,1", "@@ -1,2"),
        diff().replace("+1,1", "+2,1"),
        diff().replace("---", "GIT binary patch\n---"),
        diff() + "Binary files differ\n",
        diff().replace("---", "rename from app/b.py\n---"),
        diff().replace("---", "copy to app/a.py\n---"),
        diff().replace("---", "old mode 100644\nnew mode 100755\n---"),
        diff().replace("---", "index abcd..efab 120000\n---"),
        diff().replace("---", "index abcd..efab 160000\n---"),
        diff().replace("value = 2", "é" * 16384),
        diff().replace("value = 2", "ghp_privateCanary"),
        diff().replace("+1,1", "+1,400") + "+x\n" * 399,
    ],
    ids=lambda raw: sha256(raw.encode()).hexdigest()[:8],
)
def test_guard_malformed(raw):
    with pytest.raises(ServiceError):
        guard(raw)


def test_guard_file_count():
    paths = [f"src/{i}.py" for i in range(9)]
    with pytest.raises(ServiceError):
        guard("".join(map(diff, paths)), *paths)


def test_guard_boundaries_and_multiple_hunks():
    patch = diff().replace("+1,1", "+1,399") + "+x\n" * 398
    assert guard(patch).changed_lines == 400
    assert guard(diff() + "@@ -3 +3 @@\n-before\n+after\n").changed_lines == 4
    with pytest.raises(ServiceError):
        guard(diff().replace("+1,1", "+1,2") + "\\ No newline at end of file\n+extra\n")


def test_isolated_git(tmp_path, monkeypatch):
    repo = tmp_path / "source repo"
    initialize(repo)
    (repo / "app").mkdir()
    (repo / SOURCE).write_bytes(BEFORE)
    git(repo, "add", ".")
    (repo / "app/huge.py").write_bytes(b"x" * (256 * 1024 + 1))
    git(repo, "add", ".")
    base = record_tree(repo, "base")
    (repo / SOURCE).write_bytes(b"unstaged\n")
    snapshot = git(repo, "status", "--porcelain")
    ref = RepoRef(repo.as_uri(), None)
    ctx = AccessContext(Principal("test", "ws"), "ws", "admin", "test")
    adapter = RemediationGitAdapter(
        RoutingGitProvider((repo,), Mock(), Mock()), tmp_path / "bare"
    )
    kwargs = dict(
        base_commit_sha=base,
        branch_name="aof-remediation/abc",
        patch_unified_diff=diff(),
        preparation_token="token",
    )
    with pytest.raises(ServiceError):
        adapter.read_source_files(ctx, ref, base, ("app/huge.py",))
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "must-not-exist"))
    candidate = adapter.prepare_local_candidate(ctx, ref, **kwargs)
    assert adapter.prepare_local_candidate(ctx, ref, **kwargs) == candidate
    assert not (tmp_path / "must-not-exist").exists()
    monkeypatch.delenv("GIT_INDEX_FILE")
    isolated = Path(candidate.repo_path)
    assert isolated == tmp_path / "bare/ws/token"
    assert git(isolated, "rev-parse", "--is-bare-repository").strip() == b"true"
    assert git(isolated, "show", f"{candidate.branch_name}:{SOURCE}") == AFTER
    assert (
        git(isolated, "rev-parse", candidate.commit_sha + "^").decode().strip() == base
    )
    assert git(repo, "status", "--porcelain") == snapshot
    assert git(repo, "show-ref").decode().strip() == f"{base} refs/heads/main"
    assert (repo / SOURCE).read_bytes() == b"unstaged\n"
    assert git(repo, "show", "main:" + SOURCE) == BEFORE
    with pytest.raises(ServiceError):
        adapter.prepare_local_candidate(
            ctx, ref, **(kwargs | {"patch_unified_diff": diff().replace("2", "3")})
        )
    for changes in ({"branch_name": "main"}, {"preparation_token": "../escape"}):
        with pytest.raises(ServiceError):
            adapter.prepare_local_candidate(ctx, ref, **(kwargs | changes))


def test_remote_verifies_exact_tree(tmp_path, monkeypatch):
    base, head = "a" * 40, "b" * 40
    contents = {base: BEFORE, head: AFTER}
    extra = []

    def handle(request):
        assert request.method == "GET"
        path = request.url.path
        sha = path.split("/")[-1]
        if "/branches/" in path:
            body = {"commit": {"sha": head}}
        elif "/commits/" in path:
            body = {
                "sha": sha,
                "commit": {"tree": {"sha": sha}},
                "parents": [{"sha": base}] if sha == head else [],
            }
        elif "/trees/" in path:
            body = {
                "sha": sha,
                "tree": [
                    {"path": SOURCE, "mode": "100644", "type": "blob", "sha": sha},
                    *(extra if sha == head else []),
                ],
            }
        else:
            assert "/blobs/" in path
            body = {
                "encoding": "base64",
                "content": base64.b64encode(contents[sha]).decode(),
            }
        return httpx.Response(200, json=body)

    provider = RoutingGitProvider(
        (), Mock(), Mock(), transport=httpx.MockTransport(handle)
    )
    monkeypatch.setattr(provider, "_resolve_destination", lambda url: "127.0.0.1")
    adapter = RemediationGitAdapter(provider, tmp_path)
    ctx = AccessContext(Principal("test", "ws"), "ws", "admin", "test")

    def verify(commit):
        return adapter.verify_remote_candidate(
            ctx,
            RepoRef("https://github.com/org/repo", None),
            base_commit_sha=base,
            branch_name="fix",
            commit_sha=commit,
            patch_unified_diff=diff(),
        )

    assert verify(head).commit_sha == head
    with pytest.raises(ServiceError) as exc:
        verify(base)
    assert exc.value.code == "SOURCE_CHANGED"
    contents[head] = AFTER + b"extra\n"
    with pytest.raises(ServiceError) as exc:
        verify(head)
    assert exc.value.status == 409 and exc.value.code == "SOURCE_CHANGED"
    contents[head] = AFTER
    extra.append({"path": "tests/x.py", "type": "blob", "mode": "100644", "sha": base})
    with pytest.raises(ServiceError):
        verify(head)


@pytest.fixture
def flow(pipeline, tmp_path):
    app, client, headers, _, trigger, *_ = pipeline
    app.include_router(router)
    state = app.state
    repo = tmp_path / "repository"
    parent = git(repo, "rev-parse", "main").decode().strip()
    (repo / "app").mkdir()
    (repo / SOURCE).write_bytes(BEFORE)
    git(repo, "add", ".")
    record_tree(repo, "add source", parent)
    run = trigger()
    wid = headers["X-Workspace-Id"]
    with state.sessions() as db:
        actor = db.scalar(
            select(User.id).where(
                User.workspace_id == wid, User.subject == "system-reconciler"
            )
        )
    ctx = AccessContext(
        Principal(actor, wid, machine=True), wid, "operator", str(uuid4())
    )
    state.remediation_git = RemediationGitAdapter(state.git, tmp_path / "candidates")
    model = Mock()
    model.propose_patch.return_value = PatchProposalOutput(diff(), "Fix the value")
    state.llm.configured = Mock(return_value=model)

    def request(method, path, status=200, **kwargs):
        result = client.request(method, "/api/v1" + path, headers=headers, **kwargs)
        assert result.status_code == status, result.text
        return result.json()

    def post(path, data, status=202, key=None):
        result = client.post(
            "/api/v1" + path,
            headers=headers | {"Idempotency-Key": key or str(uuid4())},
            json=data,
        )
        if status:
            assert result.status_code == status, result.text
        return result.json() if status else result

    def reconcile():
        reconcile_remediations(state, ctx)

    evaluation, _ = add_evaluation(app, request, run, ctx, allowed=True)
    with state.sessions.begin() as db:
        bp = db.get(PipelineBlueprint, run["blueprint_id"])
        version = db.get(EvalRun, evaluation).dataset_version_id
        bp.stage_config_json = {
            **bp.stage_config_json,
            "stages": [
                *bp.stage_config_json["stages"],
                {
                    "key": "eval",
                    "enabled": True,
                    "parameters": {"dataset_version_id": version},
                },
            ],
        }
        db.get(QualityGatePolicy, run["policy_id"]).enabled = True
    configure(app, ctx, "http://127.0.0.1:11434/v1")
    report = request("POST", f"/runs/{run['id']}/diagnostics", 201, json={})
    create = f"/diagnostics/{report['id']}/remediations"
    return SimpleNamespace(
        app=app,
        state=state,
        client=client,
        headers=headers,
        ctx=ctx,
        actor=actor,
        wid=wid,
        run=run,
        request=request,
        post=post,
        create=create,
        reconcile=reconcile,
        model=model,
        evaluation=evaluation,
        version=version,
    )


def proposed(f):
    data = {"source_paths": [SOURCE]}
    draft = f.post(f.create, data, key="propose")
    assert draft["status"] == "DRAFT"
    assert f.post(f.create, data, key="propose") == draft
    path = "/remediations/" + draft["id"]
    f.reconcile()
    row = f.request("GET", path)
    assert row["status"] == "PROPOSED", row
    assert "patch_unified_diff" not in row
    assert f.post(f.create, data, key="propose") == draft
    f.model.propose_patch.assert_called_once()
    return path, row


def verifying(f, *, real=False):
    path, row = proposed(f)
    if not real:
        f.state.remediation_git.prepare_local_candidate = Mock(
            return_value=PreparedCandidate(
                row["proposal_branch"], "b" * 40, "/isolated", "c" * 40, (SOURCE,)
            )
        )
    f.post(path + "/verify", {"version_no": 1}, 409)
    started = f.post(path + "/verify", {"version_no": row["version_no"]})
    assert started["status"] == "VERIFYING"
    f.reconcile()
    linked = f.request("GET", path)
    assert linked["verification_run_id"], linked
    return path, linked


def finish(
    f, *, verdict="PASS", status="SUCCEEDED", summary=None, cached=False, waived=False
):
    with f.state.sessions.begin() as db:
        run = db.scalars(
            select(PipelineRun).where(PipelineRun.trigger_type == "REMEDIATION")
        ).one()
        run.status = status
        run.test_summary_json = (
            {"passed": 1, "failed": 0, "errors": 0} if summary is None else summary
        )
        evaluation = EvalRun(
            workspace_id=f.wid,
            project_id=run.project_id,
            pipeline_run_id=run.id,
            dataset_version_id=f.version,
            commit_sha=run.commit_sha,
            status="COMPLETED",
            trial_index=1,
            total_trials=1,
            evaluator_type="fixture",
            evaluator_version="1",
            eval_config_hash="f" * 64,
            cache_source_eval_run_id=f.evaluation if cached else None,
        )
        db.add(evaluation)
        db.flush()
        decision = QualityGateDecision(
            workspace_id=f.wid,
            pipeline_run_id=run.id,
            policy_id=run.policy_id,
            eval_run_id=evaluation.id,
            verdict=verdict,
            comparability="NO_BASELINE",
            rule_results_json=[],
        )
        db.add(decision)
        db.flush()
        if waived:
            db.add(
                GateWaiver(
                    workspace_id=f.wid,
                    decision_id=decision.id,
                    actor_id=f.actor,
                    reason="fixture",
                )
            )
    f.reconcile()


def approval(row):
    return {
        "version_no": row["version_no"],
        "patch_sha256": row["patch_sha256"],
        "decision_note": "Reviewed",
    }


def test_local_lifecycle(flow):
    f = flow
    path, row = verifying(f, real=True)
    response = f.client.get("/api/v1" + path + "/patch", headers=f.headers)
    assert response.status_code == 200 and response.content == diff().encode()
    assert response.headers["etag"] == '"' + sha256(response.content).hexdigest() + '"'
    assert response.headers["content-type"] == "text/x-diff; charset=utf-8"
    assert response.headers["cache-control"] == "no-store"
    assert (
        response.headers["content-disposition"]
        == f'attachment; filename="aof-remediation-{row["id"][:8]}.patch"'
    )
    assert f.request("GET", f"/runs/{f.run['id']}/remediations")["items"] == [row]
    with f.state.sessions() as db:
        run = db.get(PipelineRun, row["verification_run_id"])
        assert (
            run.commit_sha == row["candidate_commit_sha"]
            and run.branch == row["proposal_branch"]
        )
        assert run.eval_plan_json["remediation_proposal_id"] == row["id"]
        assert Path(run.eval_plan_json["remediation_repo_url"]).is_dir()
        assert run.eval_plan_json["allow_cache"] is False
        assert set(
            db.scalars(
                select(StageExecution.stage_key).where(
                    StageExecution.pipeline_run_id == run.id
                )
            )
        ) == {"checkout", "unit_tests", "eval"}
    finish(f)
    passed = f.request("GET", path)
    assert passed["status"] == "VERIFIED_PASS"
    body = approval(passed)
    f.post(path + "/approve", body | {"patch_sha256": "0" * 64}, 409)
    f.post(path + "/approve", body | {"review_only": True}, 409)
    approved = f.post(path + "/approve", body, 200, key="decision")
    assert (
        approved["status"] == "APPROVED"
        and approved["approved_at"]
        and approved["approved_by"]
    )
    assert f.post(path + "/approve", body, 200, key="decision") == approved
    assert (
        f.client.get("/api/v1" + path + "/patch", headers=f.headers).content
        == response.content
    )
    project = "/projects/" + row["project_id"]
    env = f.request(
        "POST",
        project + "/environments",
        201,
        json={
            "name": "review",
            "require_manual_approval": False,
            "deploy_mode": "REPO_COMPOSE",
            "entry_service": "api",
        },
    )
    denied = f.post(
        project + "/releases",
        {
            "environment_id": env["id"],
            "pipeline_run_id": row["verification_run_id"],
        },
        409,
    )
    assert denied["error"]["code"] == "VERIFICATION_ONLY"
    assert f.request("GET", project + "/releases")["total"] == 0
    with f.state.sessions() as db:
        assert db.scalar(select(Release)) is None


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"verdict": "FAIL", "status": "GATE_BLOCKED"}, "VERIFIED_BLOCKED"),
        ({"verdict": "WARNING"}, "VERIFIED_BLOCKED"),
        ({"verdict": "ERROR", "status": "GATE_BLOCKED"}, "FAILED"),
        ({"verdict": "SKIPPED"}, "VERIFIED_BLOCKED"),
        ({"cached": True}, "VERIFIED_BLOCKED"),
        ({"waived": True}, "VERIFIED_BLOCKED"),
        ({"summary": {}}, "VERIFIED_BLOCKED"),
        ({"summary": {"passed": 0, "failed": 0, "errors": 0}}, "VERIFIED_BLOCKED"),
        (
            {"status": "FAILED", "summary": {"passed": 1, "failed": 1, "errors": 0}},
            "VERIFIED_BLOCKED",
        ),
        ({"status": "SYNC_ERROR"}, "FAILED"),
        ({"status": "ABORTED"}, "FAILED"),
    ],
)
def test_fail_closed(flow, options, expected):
    path, _ = verifying(flow)
    finish(flow, **options)
    row = flow.request("GET", path)
    assert row["status"] == expected and row["failure_code"]
    flow.post(path + "/approve", approval(row), 409)
    flow.post(path + "/approve", approval(row) | {"review_only": True}, 409)
    if expected == "VERIFIED_BLOCKED":
        decision = flow.post(
            path + "/reject",
            {"version_no": row["version_no"], "decision_note": "Blocked"},
            200,
        )
        assert decision["status"] == "REJECTED"


def test_two_reviewers(flow):
    f = flow
    path, _ = verifying(f)
    finish(f)
    row = f.request("GET", path)
    barrier = Barrier(2)

    def decide(action):
        data = approval(row)
        if action == "reject":
            del data["patch_sha256"]
        barrier.wait(timeout=5)
        return f.post(path + "/" + action, data, None)

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(decide, ["approve", "reject"]))
    assert sorted(r.status_code for r in results) == [200, 409]
    loser = next(r for r in results if r.status_code == 409)
    assert loser.json()["error"]["code"] == "STALE_VERSION"
    assert f.request("GET", path)["status"] in {"APPROVED", "REJECTED"}


def test_admin_and_human_only(flow):
    f = flow
    path, row = proposed(f)
    ctx = AccessContext(
        Principal(row["requested_by"], f.wid), f.wid, "operator", str(uuid4())
    )
    f.app.dependency_overrides[access] = lambda: ctx
    try:
        f.post(path + "/approve", approval(row), 403)
        f.post(
            path + "/reject",
            {"version_no": row["version_no"], "decision_note": "No"},
            403,
        )
        f.app.dependency_overrides[access] = lambda: f.ctx
        f.post(f.create, {"source_paths": [SOURCE]}, 403)
        f.post(path + "/verify", {"version_no": row["version_no"]}, 403)
        f.request("GET", path + "/patch", 403)
    finally:
        del f.app.dependency_overrides[access]


def restrict(f):
    with f.state.sessions.begin() as db:
        db.scalars(select(EvalDataset)).one().allow_external_llm = False


def test_egress_before_model_and_after_acceptance(flow, monkeypatch):
    f = flow
    draft = f.post(f.create, {"source_paths": [SOURCE]})
    restrict(f)

    def forbidden(*args, **kwargs):
        pytest.fail("Model resolution must not run")

    for module in ("proposals", "reconciler"):
        monkeypatch.setattr(
            f"app.domains.remediations.{module}.resolve_profile_model_config", forbidden
        )
    result = f.post(f.create, {"source_paths": [SOURCE]}, 403)
    assert result["error"]["code"] == "EGRESS_DENIED"
    f.reconcile()
    assert (
        f.request("GET", "/remediations/" + draft["id"])["failure_code"]
        == "EGRESS_DENIED"
    )
    f.model.propose_patch.assert_not_called()


def test_live_verification_rechecks_egress(flow):
    f = flow
    path, row = proposed(f)
    restrict(f)
    with f.state.sessions.begin() as db:
        bp = db.get(PipelineBlueprint, f.run["blueprint_id"])
        stages = bp.stage_config_json["stages"]
        stage = stages[-1]
        bp.stage_config_json = {
            "stages": [
                *stages[:-1],
                stage
                | {
                    "parameters": stage["parameters"]
                    | {"model_config_json": {"mode": "live"}}
                },
            ]
        }
    result = f.post(path + "/verify", {"version_no": row["version_no"]}, 403)
    assert result["error"]["code"] == "EGRESS_DENIED"


@pytest.mark.parametrize("ambiguous", [False, True])
def test_generation_failure_never_retried_or_persisted(flow, ambiguous):
    f = flow
    if ambiguous:
        f.model.propose_patch.side_effect = TimeoutError()
    else:
        f.model.propose_patch.return_value = PatchProposalOutput(
            diff().replace("2", "ghp_canary"), "unsafe"
        )
    row = f.post(f.create, {"source_paths": [SOURCE]})
    f.reconcile()
    f.reconcile()
    f.model.propose_patch.assert_called_once()
    with f.state.sessions() as db:
        result = db.get(RemediationProposal, row["id"])
        assert result.status == "FAILED"
        assert result.failure_code == (
            "MODEL_OUTCOME_UNKNOWN" if ambiguous else "PATCH_REJECTED"
        )
        assert (
            result.patch_unified_diff is result.summary is result.patch_sha256 is None
        )


def test_requirements_and_remote_review(flow):
    f = flow
    f.request("POST", f.create, 400, json={"source_paths": [SOURCE]})
    f.post(f.create, {"source_paths": ["src/tests/bad.py"]}, 422)
    path, row = proposed(f)
    body = approval(row) | {"review_only": True}
    f.post(path + "/approve", body, 409)
    with f.state.sessions.begin() as db:
        db.get(QualityGatePolicy, f.run["policy_id"]).enabled = False
    f.post(path + "/verify", {"version_no": row["version_no"]}, 409)
    with f.state.sessions.begin() as db:
        project = db.get(Project, row["project_id"])
        project.provider = "github"
        project.repository_url = "https://github.com/org/repo"
    result = f.post(path + "/approve", body, 200)
    assert result["status"] == "APPROVED" and result["review_only"]
    assert result["verification_run_id"] is None


def test_cancel(flow):
    f = flow
    path, row = verifying(f)
    request = f.post(path + "/cancel", {"version_no": row["version_no"]})
    assert request["cancel_requested_at"]
    with f.state.sessions.begin() as db:
        run = db.get(PipelineRun, row["verification_run_id"])
        assert run.cancel_requested_at
        run.status = "ABORTED"
    f.reconcile()
    assert f.request("GET", path)["status"] == "CANCELLED"


def test_cancel_claim_and_no_second_paid_request(flow):
    f = flow
    draft = f.post(f.create, {"source_paths": [SOURCE]})
    path = "/remediations/" + draft["id"]

    def during_call(ctx, proposal, policy):
        claimed = f.request("GET", path)
        assert claimed["status"] == "DRAFT" and claimed["generation_started_at"]
        f.reconcile()
        f.post(path + "/cancel", {"version_no": claimed["version_no"]})
        return PatchProposalOutput(diff(), "Discard")

    f.model.propose_patch.side_effect = during_call
    f.reconcile()
    f.model.propose_patch.assert_called_once()
    cancelled = f.request("GET", path)
    assert cancelled["status"] == "CANCELLED" and cancelled["patch_sha256"] is None


def test_remote_intent_and_preparation_cancellation(flow):
    f = flow
    path, row = proposed(f)
    with f.state.sessions.begin() as db:
        project = db.get(Project, row["project_id"])
        project.provider = "github"
        project.repository_url = "https://github.com/org/repo"
    f.post(path + "/verify", {"version_no": row["version_no"]}, 422)
    start = f.post(
        path + "/verify",
        {
            "version_no": row["version_no"],
            "branch": row["proposal_branch"],
            "commit_sha": "d" * 40,
        },
    )
    assert start["proposal_branch"] == row["proposal_branch"]
    assert start["candidate_commit_sha"] == "d" * 40
    f.state.remediation_git.verify_remote_candidate = Mock()
    f.post(path + "/cancel", {"version_no": start["version_no"]})
    f.reconcile()
    f.state.remediation_git.verify_remote_candidate.assert_not_called()
    assert f.request("GET", path)["status"] == "CANCELLED"


def test_terminal_and_blocked_states():
    for current in ("APPROVED", "FAILED", "REJECTED", "CANCELLED", "VERIFIED_BLOCKED"):
        for review in (True, False):
            with pytest.raises(ServiceError) as exc:
                transition(
                    RemediationProposal(status=current), "APPROVED", review_only=review
                )
            assert exc.value.code == "CONFLICT"
