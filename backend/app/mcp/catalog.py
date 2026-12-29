"""ADR-0014 Scoped Operation Catalog for AgentOpsFlow MCP Server.

Every operation explicitly declares all 9 ADR-0014 governance properties:
required role, resource scope, strict input schema, role-filtered output projection,
side-effect class, idempotency requirement, human approval requirement, egress class,
and audit operation.

Hard anti-privilege-escalation invariants enforced by construction:
- No credential/secret read or write tools.
- No sealed/hidden dataset expected-answer exports or calibration gold-label reads.
- No QualityGatePolicy mutation, dataset publication, candidate/proposal self-approval,
  GateHumanReview adjudication, GateWaiver creation, or Release create/approve/dispatch/rollback.
- No unconfirmed local service definitions or arbitrary shell execution.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

from fastapi.encoders import jsonable_encoder
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.protocols import PageRequest
from app.core.context import AccessContext, Role
from app.core.db import immediate_write_transaction
from app.core.errors import ServiceError, forbidden, invalid, missing
from app.core.redaction import Redactor
from app.domains.audit import append
from app.domains.deployments import releases as deploy_releases
from app.domains.deployments.environments import list_environments
from app.domains.diagnostics import Diagnostics
from app.domains.evaluations import candidates as eval_candidates
from app.domains.evaluations import datasets as eval_datasets
from app.domains.evaluations import runs as eval_runs
from app.domains.local_workspace import LocalWorkspace
from app.domains.pipelines.journal import Journal
from app.domains.pipelines.runs import Runs
from app.domains.projects import Projects, load_project
from app.domains.projects.snapshots import list_snapshots
from app.domains.quality_gates.service import ensure_default_policy
from app.domains.workspaces.governance import redactor_for
from app.models import (
    DevelopmentHostCommand,
    DevelopmentRuntime,
    DevelopmentService,
    EvalCase,
    EvalCaseResult,
    EvalRun,
    LocalProjectBinding,
    PipelineBlueprint,
    PipelineRun,
)
from app.project_context import ConsumerRole, read_project_context
from app.project_deletion import assert_project_archivable
from app.project_readiness import ReadinessTarget, evaluate_project_readiness
from app.schemas.diagnostics import NewDiagnostic
from app.schemas.runs import TriggerRun

SideEffectClass = Literal["READ_ONLY", "CONTROLLED_MUTATION"]
EgressClass = Literal["NONE", "WORKSPACE_POLICY_GATED"]
ROLE_RANK: dict[Role, int] = {"viewer": 0, "operator": 1, "admin": 2}


@dataclass(frozen=True)
class ToolRuntime:
    db: Session
    state: Any
    ctx: AccessContext
    redactor: Redactor


@dataclass(frozen=True)
class ScopedOperation:
    name: str
    description: str
    required_role: Role
    resource_scope: str
    input_schema: dict[str, Any]
    output_projection: str
    side_effect_class: SideEffectClass
    requires_idempotency: bool
    requires_human_approval: bool
    egress_class: EgressClass
    audit_operation: str
    handler: Callable[[ToolRuntime, Mapping[str, Any]], dict[str, Any]]

    def mcp_annotations(self) -> dict[str, bool]:
        is_read = self.side_effect_class == "READ_ONLY"
        return {
            "readOnlyHint": is_read,
            "destructiveHint": False,
            "idempotentHint": is_read or self.requires_idempotency,
            "openWorldHint": self.egress_class != "NONE",
        }


def _uuid_str(args: Mapping[str, Any], key: str, *, required: bool = True) -> str | None:
    raw = args.get(key)
    if raw is None or raw == "":
        if required:
            raise invalid(f"Missing required UUID parameter '{key}'")
        return None
    if not isinstance(raw, str):
        raise invalid(f"Parameter '{key}' must be a UUID string")
    try:
        parsed = UUID(raw)
    except ValueError:
        raise invalid(f"Parameter '{key}' must be a valid UUID") from None
    return str(parsed)


def _int_arg(
    args: Mapping[str, Any], key: str, default: int, *, low: int, high: int
) -> int:
    raw = args.get(key, default)
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int) or not low <= raw <= high:
        raise invalid(f"Parameter '{key}' must be an integer between {low} and {high}")
    return raw


def _opt_str(args: Mapping[str, Any], key: str, *, max_len: int = 200) -> str | None:
    raw = args.get(key)
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise invalid(f"Parameter '{key}' must be a string")
    val = raw.strip()
    if not val:
        return None
    if len(val) > max_len:
        raise invalid(f"Parameter '{key}' exceeds {max_len} characters")
    return val


def _projects_service(rt: ToolRuntime) -> Projects:
    from app.domains.evaluations.baseline import validate_baseline_eligibility

    return Projects(
        rt.db,
        rt.state.git,
        rt.state.project_detector,
        artifacts=getattr(rt.state, "artifacts", None),
        on_project_created=ensure_default_policy,
        validate_baseline=validate_baseline_eligibility,
        before_archive=assert_project_archivable,
    )


def _diagnostics_service(rt: ToolRuntime) -> Diagnostics:
    return Diagnostics(
        rt.db,
        rt.state.git,
        rt.state.artifacts.root,
        rt.state.secrets,
        partial(redactor_for, rt.state),
        rt.state.llm.configured,
    )


def _encode(value: Any) -> Any:
    return jsonable_encoder(value)


def _op_list_projects(rt: ToolRuntime, args: Mapping[str, Any]) -> dict[str, Any]:
    page = _int_arg(args, "page", 1, low=1, high=1000)
    page_size = _int_arg(args, "page_size", 25, low=1, high=100)
    proj_page = _projects_service(rt).list(rt.ctx, PageRequest(page, page_size))
    summaries = {
        s.project_id: _encode(s)
        for s in LocalWorkspace(rt.db).project_summaries(rt.ctx)
    }
    items = []
    for proj in proj_page.items:
        row = _encode(proj)
        row["local_workspace_summary"] = summaries.get(proj.id)
        items.append(row)
    return {
        "items": items,
        "total": proj_page.total,
        "page": proj_page.page,
        "page_size": proj_page.page_size,
    }


def _op_get_project_context(rt: ToolRuntime, args: Mapping[str, Any]) -> dict[str, Any]:
    project_id = _uuid_str(args, "project_id")
    assert project_id is not None
    raw_role = _opt_str(args, "role", max_len=40) or "local_dev_workspace"
    if raw_role not in ("local_dev_workspace", "test_design", "diagnostics"):
        raise invalid("Parameter 'role' must be one of: local_dev_workspace, test_design, diagnostics")
    if raw_role != "local_dev_workspace" and ROLE_RANK[rt.ctx.role] < ROLE_RANK["operator"]:
        raise forbidden()
    role: ConsumerRole = raw_role  # type: ignore[assignment]
    view = read_project_context(
        rt.db, rt.state, rt.ctx, project_id, _projects_service(rt), consumer_role=role
    )
    return _encode(view)


def _op_get_project_readiness(rt: ToolRuntime, args: Mapping[str, Any]) -> dict[str, Any]:
    project_id = _uuid_str(args, "project_id")
    assert project_id is not None
    raw_target = _opt_str(args, "target", max_len=40) or "cd_local_compose"
    if raw_target not in ("ci_only", "cd_local_compose", "cd_remote_ssh"):
        raise invalid("Parameter 'target' must be one of: ci_only, cd_local_compose, cd_remote_ssh")
    enable_eval = args.get("enable_eval", False)
    if not isinstance(enable_eval, bool):
        raise invalid("Parameter 'enable_eval' must be a boolean")
    enable_repair = args.get("enable_repair", False)
    if not isinstance(enable_repair, bool):
        raise invalid("Parameter 'enable_repair' must be a boolean")
    include_templates = args.get("include_templates", True)
    if not isinstance(include_templates, bool):
        raise invalid("Parameter 'include_templates' must be a boolean")
    environment_id = _uuid_str(args, "environment_id", required=False)
    branch = _opt_str(args, "branch", max_len=160)
    source_snapshot_id = _uuid_str(args, "source_snapshot_id", required=False)
    target: ReadinessTarget = raw_target  # type: ignore[assignment]
    view = evaluate_project_readiness(
        rt.db,
        rt.state,
        rt.ctx,
        project_id,
        _projects_service(rt),
        target=target,
        enable_eval=enable_eval,
        enable_repair=enable_repair,
        environment_id=environment_id,
        branch=branch,
        source_snapshot_id=source_snapshot_id,
        include_templates=include_templates,
    )
    return _encode(view)


def _op_capture_local_snapshot(rt: ToolRuntime, args: Mapping[str, Any]) -> dict[str, Any]:
    project_id = _uuid_str(args, "project_id")
    assert project_id is not None
    idem = _opt_str(args, "idempotency_key", max_len=128)
    if not idem:
        raise invalid("Parameter 'idempotency_key' is required to capture a local snapshot")
    binding_id = _uuid_str(args, "binding_id", required=False)
    label = _opt_str(args, "label", max_len=160)
    lw = LocalWorkspace(rt.db, artifacts_root=getattr(rt.state.artifacts, "root", None))
    view = lw.capture_local_snapshot(
        rt.ctx,
        project_id,
        label=label,
        binding_id=binding_id,
        idempotency_key=idem,
    )
    return _encode(view)


def _op_get_local_workspace(rt: ToolRuntime, args: Mapping[str, Any]) -> dict[str, Any]:
    project_id = _uuid_str(args, "project_id")
    assert project_id is not None
    view = LocalWorkspace(rt.db).project_workspace(rt.ctx, project_id)
    return _encode(view)


def _op_control_local_service(rt: ToolRuntime, args: Mapping[str, Any]) -> dict[str, Any]:
    action = _opt_str(args, "action", max_len=20)
    if action not in ("start", "restart", "stop"):
        raise invalid("Parameter 'action' must be one of: start, restart, stop")
    idem = _opt_str(args, "idempotency_key", max_len=128)
    if not idem:
        raise invalid("Parameter 'idempotency_key' is required for mutating local service actions")
    svc = LocalWorkspace(rt.db)
    if action == "stop":
        runtime_id = _uuid_str(args, "runtime_id")
        assert runtime_id is not None
        res = svc.stop_runtime(rt.ctx, runtime_id, idem)
        return _encode(res)
    service_id = _uuid_str(args, "service_id")
    assert service_id is not None
    bind_address = _opt_str(args, "bind_address", max_len=64) or "127.0.0.1"
    override_port_raw = args.get("override_port")
    override_port = (
        _int_arg(args, "override_port", 0, low=1024, high=65535)
        if override_port_raw is not None
        else None
    )
    if action == "start":
        res = svc.start_service(
            rt.ctx, service_id, bind_address, idem, override_port=override_port
        )
    else:
        res = svc.restart_service(
            rt.ctx, service_id, bind_address, idem, override_port=override_port
        )
    return _encode(res)


def _op_check_local_ports(rt: ToolRuntime, args: Mapping[str, Any]) -> dict[str, Any]:
    project_id = _uuid_str(args, "project_id")
    assert project_id is not None
    bind_address = _opt_str(args, "bind_address", max_len=64) or "127.0.0.1"
    raw_ports = args.get("extra_ports") or []
    if not isinstance(raw_ports, list) or len(raw_ports) > 32:
        raise invalid("Parameter 'extra_ports' must be a list of at most 32 ports")
    extra_ports: list[int] = []
    for item in raw_ports:
        if isinstance(item, bool) or not isinstance(item, int) or not 1 <= item <= 65535:
            raise invalid("Each port in 'extra_ports' must be an integer between 1 and 65535")
        extra_ports.append(item)
    cmds = LocalWorkspace(rt.db).check_project_ports(
        rt.ctx, project_id, bind_address, extra_ports=extra_ports
    )
    return {"commands": _encode(cmds)}


def _redact_json_value(value: Any, redactor: Redactor) -> Any:
    if isinstance(value, str):
        return redactor.redact(value)
    if isinstance(value, list):
        return [_redact_json_value(item, redactor) for item in value]
    if isinstance(value, dict):
        return {str(k): _redact_json_value(v, redactor) for k, v in value.items()}
    return value


def _command_matches_project(
    rt: ToolRuntime, cmd: DevelopmentHostCommand, project_id: str
) -> bool:
    payload = cmd.payload_json if isinstance(cmd.payload_json, dict) else {}
    if payload.get("project_id") == project_id:
        return True
    if cmd.target_type == "DEVELOPMENT_RUNTIME":
        bound_project_id = rt.db.scalar(
            select(LocalProjectBinding.project_id)
            .join(
                DevelopmentService,
                DevelopmentService.binding_id == LocalProjectBinding.id,
            )
            .join(
                DevelopmentRuntime,
                DevelopmentRuntime.service_id == DevelopmentService.id,
            )
            .where(
                DevelopmentRuntime.workspace_id == rt.ctx.workspace_id,
                DevelopmentRuntime.id == cmd.target_id,
                LocalProjectBinding.workspace_id == rt.ctx.workspace_id,
            )
        )
        return bound_project_id == project_id
    if cmd.target_type == "AUTHORIZED_ROOT":
        return (
            rt.db.scalar(
                select(LocalProjectBinding.id)
                .where(
                    LocalProjectBinding.workspace_id == rt.ctx.workspace_id,
                    LocalProjectBinding.authorized_root_id == cmd.target_id,
                    LocalProjectBinding.project_id == project_id,
                )
                .limit(1)
            )
            is not None
        )
    return False


def _op_get_host_command(rt: ToolRuntime, args: Mapping[str, Any]) -> dict[str, Any]:
    command_id = _uuid_str(args, "command_id")
    assert command_id is not None
    project_id = _uuid_str(args, "project_id", required=False)
    cmd = LocalWorkspace(rt.db).get(rt.ctx, DevelopmentHostCommand, command_id)
    if project_id is not None:
        load_project(rt.db, rt.ctx, project_id)
        if not _command_matches_project(rt, cmd, project_id):
            raise missing()
    return _encode(
        {
            "id": cmd.id,
            "host_id": cmd.host_id,
            "command_type": cmd.command_type,
            "target_type": cmd.target_type,
            "target_id": cmd.target_id,
            "status": cmd.status,
            "created_at": cmd.created_at,
            "expires_at": cmd.expires_at,
            "claimed_at": cmd.claimed_at,
            "finished_at": cmd.finished_at,
            "result_json": _redact_json_value(cmd.result_json, rt.redactor),
            "error_code": cmd.error_code,
        }
    )


def _op_list_source_snapshots(rt: ToolRuntime, args: Mapping[str, Any]) -> dict[str, Any]:
    project_id = _uuid_str(args, "project_id")
    assert project_id is not None
    page = _int_arg(args, "page", 1, low=1, high=1000)
    page_size = _int_arg(args, "page_size", 20, low=1, high=100)
    return _encode(list_snapshots(rt.db, rt.ctx, project_id, PageRequest(page, page_size)))


def _op_list_pipeline_runs(rt: ToolRuntime, args: Mapping[str, Any]) -> dict[str, Any]:
    project_id = _uuid_str(args, "project_id")
    assert project_id is not None
    status = _opt_str(args, "status", max_len=40)
    branch = _opt_str(args, "branch", max_len=160)
    page = _int_arg(args, "page", 1, low=1, high=1000)
    page_size = _int_arg(args, "page_size", 20, low=1, high=100)
    result = Runs(rt.db, rt.state.git).list(rt.ctx, project_id, status, branch, page, page_size)
    return _encode(result)


def _read_console_tail(rt: ToolRuntime, run_id: str, max_lines: int) -> list[str]:
    if max_lines <= 0:
        return []
    journal = Journal(rt.state.artifacts.root, rt.ctx, run_id)
    chunks: list[str] = []
    for event, data in journal.read():
        if event == "log_chunk" and isinstance(data, dict):
            text = data.get("text")
            if isinstance(text, str) and text:
                chunks.append(text)
    if not chunks:
        return []
    lines = "".join(chunks).splitlines()
    return [rt.redactor.redact(line) for line in lines[-max_lines:]]


def _op_get_run_summary(rt: ToolRuntime, args: Mapping[str, Any]) -> dict[str, Any]:
    run_id = _uuid_str(args, "run_id")
    assert run_id is not None
    tail_lines = _int_arg(args, "console_tail_lines", 60, low=0, high=120)
    runs_svc = Runs(rt.db, rt.state.git)
    detail = runs_svc.detail(rt.ctx, run_id)
    tests = runs_svc.tests(rt.ctx, run_id)
    try:
        gate_decision: Any = _encode(runs_svc.decision(rt.ctx, run_id))
    except ServiceError as exc:
        if exc.status != 404:
            raise
        gate_decision = None
    linked_evals = rt.db.execute(
        select(EvalRun, PipelineRun.eval_plan_json)
        .join(PipelineRun, PipelineRun.id == EvalRun.pipeline_run_id)
        .where(
            EvalRun.workspace_id == rt.ctx.workspace_id,
            PipelineRun.workspace_id == rt.ctx.workspace_id,
            EvalRun.pipeline_run_id == run_id,
        )
        .order_by(EvalRun.created_at.desc(), EvalRun.id)
    ).all()
    eval_views = [_encode(eval_runs.serialize_eval_run(er, plan)) for er, plan in linked_evals]
    return {
        "run": _encode(detail.run),
        "stages": _encode(detail.stages),
        "tests": _encode(tests),
        "gate_decision": gate_decision,
        "eval_runs": eval_views,
        "console_tail": _read_console_tail(rt, run_id, tail_lines),
    }


def _op_trigger_pipeline_run(rt: ToolRuntime, args: Mapping[str, Any]) -> dict[str, Any]:
    project_id = _uuid_str(args, "project_id")
    assert project_id is not None
    idem = _opt_str(args, "idempotency_key", max_len=128)
    if not idem:
        raise invalid("Parameter 'idempotency_key' is required to trigger a pipeline run")
    blueprint_id = _uuid_str(args, "blueprint_id", required=False)
    if blueprint_id is None:
        latest_bp = rt.db.scalar(
            select(PipelineBlueprint)
            .where(
                PipelineBlueprint.workspace_id == rt.ctx.workspace_id,
                PipelineBlueprint.project_id == project_id,
            )
            .order_by(PipelineBlueprint.revision.desc(), PipelineBlueprint.created_at.desc())
            .limit(1)
        )
        if latest_bp is None:
            raise ServiceError(404, "NOT_FOUND", "No pipeline blueprint found for this project")
        blueprint_id = latest_bp.id
    run_eval_raw = args.get("run_eval")
    if run_eval_raw is not None and not isinstance(run_eval_raw, bool):
        raise invalid("Parameter 'run_eval' must be a boolean")
    params_raw = args.get("parameters") or {}
    if not isinstance(params_raw, dict):
        raise invalid("Parameter 'parameters' must be a key-value object")
    source_snapshot_id = _uuid_str(args, "source_snapshot_id", required=False)
    payload = TriggerRun(
        blueprint_id=UUID(blueprint_id),
        branch=_opt_str(args, "branch", max_len=160),
        commit_sha=_opt_str(args, "commit_sha", max_len=64),
        source_snapshot_id=UUID(source_snapshot_id) if source_snapshot_id else None,
        parameters=params_raw,
        run_eval=run_eval_raw,
    )
    view = Runs(
        rt.db, rt.state.git, artifacts=getattr(rt.state, "artifacts", None)
    ).trigger(rt.ctx, project_id, payload, idem)
    return _encode(view)


def _op_diagnose_run(rt: ToolRuntime, args: Mapping[str, Any]) -> dict[str, Any]:
    run_id = _uuid_str(args, "run_id")
    assert run_id is not None
    mode = _opt_str(args, "mode", max_len=20) or "list"
    if mode not in ("list", "create"):
        raise invalid("Parameter 'mode' must be 'list' or 'create'")
    svc = _diagnostics_service(rt)
    if mode == "list":
        page = _int_arg(args, "page", 1, low=1, high=1000)
        page_size = _int_arg(args, "page_size", 10, low=1, high=50)
        return _encode(svc.list(rt.ctx, run_id, page, page_size))
    if ROLE_RANK[rt.ctx.role] < ROLE_RANK["operator"]:
        raise forbidden()
    eval_run_id = _uuid_str(args, "eval_run_id", required=False)
    use_model = args.get("use_model", False)
    if not isinstance(use_model, bool):
        raise invalid("Parameter 'use_model' must be a boolean")
    created = svc.create(
        rt.ctx,
        run_id,
        NewDiagnostic(
            eval_run_id=UUID(eval_run_id) if eval_run_id else None,
            use_model=use_model,
        ),
    )
    return _encode(created)


def _op_list_eval_runs(rt: ToolRuntime, args: Mapping[str, Any]) -> dict[str, Any]:
    project_id = _uuid_str(args, "project_id", required=False)
    pipeline_run_id = _uuid_str(args, "pipeline_run_id", required=False)
    status = _opt_str(args, "status", max_len=32)
    page = _int_arg(args, "page", 1, low=1, high=1000)
    page_size = _int_arg(args, "page_size", 20, low=1, high=100)
    query = (
        select(EvalRun, PipelineRun.eval_plan_json)
        .join(PipelineRun, PipelineRun.id == EvalRun.pipeline_run_id)
        .where(
            EvalRun.workspace_id == rt.ctx.workspace_id,
            PipelineRun.workspace_id == rt.ctx.workspace_id,
        )
    )
    if project_id:
        query = query.where(EvalRun.project_id == project_id)
    if pipeline_run_id:
        query = query.where(EvalRun.pipeline_run_id == pipeline_run_id)
    if status:
        query = query.where(EvalRun.status == status)
    paged = eval_datasets.page_rows(
        rt.db,
        query.order_by(EvalRun.created_at.desc(), EvalRun.id),
        page,
        page_size,
        convert=lambda pair: eval_runs.serialize_eval_run(*pair),
        joined=True,
    )
    return _encode(paged)


def _safe_external_trace_url(url: str | None) -> str | None:
    if not isinstance(url, str):
        return None
    cleaned = url.strip()
    if not cleaned or len(cleaned) > 512 or "\\" in cleaned:
        return None
    if any(ord(c) < 33 or ord(c) == 127 for c in cleaned):
        return None
    parsed = urlsplit(cleaned)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    return cleaned


def _sanitize_engine_results(raw: Mapping[str, Any]) -> dict[str, Any]:
    projected: dict[str, Any] = {}
    for provider, entry in raw.items():
        if not isinstance(provider, str) or not isinstance(entry, Mapping):
            continue
        raw_findings = entry.get("findings")
        findings: list[dict[str, Any]] | None = None
        if isinstance(raw_findings, list):
            findings = [
                {
                    str(k): v
                    for k, v in item.items()
                    if isinstance(k, str) and not k.startswith("expected_")
                }
                for item in raw_findings
                if isinstance(item, Mapping)
            ]
        projected[provider] = {
            "status": entry.get("status"),
            "metrics": entry.get("metrics") if isinstance(entry.get("metrics"), Mapping) else {},
            "findings": findings,
            "failure_reason": entry.get("failure_reason"),
        }
    return projected


def _sanitize_eval_case_failure(
    res: EvalCaseResult, case: EvalCase
) -> dict[str, Any]:
    """Project safe diagnostic telemetry only — NEVER expose sealed expected_output/tools/contexts."""
    ev = res.evidence_json if isinstance(res.evidence_json, dict) else {}
    raw_engines = ev.get("engine_results")
    if not isinstance(raw_engines, Mapping):
        raw_engines = ev.get("engines")
    engine_results = (
        _sanitize_engine_results(raw_engines) if isinstance(raw_engines, Mapping) else None
    )
    return {
        "case_result_id": res.id,
        "case_key": case.case_key,
        "category": case.category,
        "is_critical": case.is_critical,
        "evaluation_mode": case.evaluation_mode,
        "status": res.status,
        "derived_status": res.derived_status,
        "failure_reason": res.failure_reason,
        "metric_scores_json": res.metric_scores_json,
        "engine_results": engine_results,
        "external_trace_id": getattr(res, "external_trace_id", None),
        "external_trace_url": _safe_external_trace_url(
            getattr(res, "external_trace_url", None)
        ),
        "verification_stages": ev.get("aof_verification_stages"),
        "knowledge_evaluation": ev.get("aof_knowledge_evaluation"),
        "derived_reasons": ev.get("aof_derived_reasons"),
        "review_status": res.review_status,
    }


def _op_get_eval_failures(rt: ToolRuntime, args: Mapping[str, Any]) -> dict[str, Any]:
    eval_run_id = _uuid_str(args, "eval_run_id")
    assert eval_run_id is not None
    include_passed = args.get("include_passed", False)
    if not isinstance(include_passed, bool):
        raise invalid("Parameter 'include_passed' must be a boolean")
    limit = _int_arg(args, "limit", 50, low=1, high=200)
    run_row = eval_runs.load_eval(rt.db, rt.ctx, eval_run_id)
    pipe_row = eval_runs.load_run(rt.db, rt.ctx, run_row.pipeline_run_id)
    rows = rt.db.execute(
        select(EvalCaseResult, EvalCase)
        .join(EvalCase, EvalCase.id == EvalCaseResult.case_id)
        .where(
            EvalCaseResult.workspace_id == rt.ctx.workspace_id,
            EvalCase.workspace_id == rt.ctx.workspace_id,
            EvalCaseResult.eval_run_id == run_row.id,
        )
        .order_by(EvalCase.case_key)
    ).all()
    items = []
    for res, case in rows:
        eff = res.derived_status or res.status
        if not include_passed and eff == "PASS":
            continue
        items.append(_sanitize_eval_case_failure(res, case))
        if len(items) >= limit:
            break
    return {
        "eval_run": _encode(eval_runs.serialize_eval_run(run_row, pipe_row.eval_plan_json)),
        "total_cases": len(rows),
        "returned_cases": len(items),
        "cases": items,
    }


def _uuid_list(
    args: Mapping[str, Any], key: str, *, min_len: int = 0, max_len: int = 20
) -> list[str]:
    raw = args.get(key)
    if raw is None:
        if min_len > 0:
            raise invalid(f"Parameter '{key}' must contain at least {min_len} UUIDs")
        return []
    if not isinstance(raw, list) or not min_len <= len(raw) <= max_len:
        raise invalid(f"Parameter '{key}' must be a list of {min_len} to {max_len} UUIDs")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise invalid(f"Each item in '{key}' must be a UUID string")
        try:
            out.append(str(UUID(item)))
        except ValueError:
            raise invalid(f"Each item in '{key}' must be a valid UUID") from None
    return out


def _op_propose_eval_candidate(rt: ToolRuntime, args: Mapping[str, Any]) -> dict[str, Any]:
    dataset_id = _uuid_str(args, "dataset_id")
    assert dataset_id is not None
    mode = _opt_str(args, "mode", max_len=32) or "draft"
    if mode == "from_eval_failure":
        eval_run_id = _uuid_str(args, "eval_run_id")
        assert eval_run_id is not None
        case_ids = _uuid_list(args, "case_result_ids", min_len=1, max_len=20)
        staged = eval_candidates.stage_from_eval_failure(
            rt.db,
            rt.ctx,
            dataset_id,
            eval_run_id=eval_run_id,
            case_result_ids=case_ids,
        )
        return _encode(staged)
    if mode != "draft":
        raise invalid("Parameter 'mode' must be 'draft' or 'from_eval_failure'")
    drafts = args.get("drafts")
    if not isinstance(drafts, list) or not 1 <= len(drafts) <= 5:
        raise invalid("Parameter 'drafts' must be a list of 1 to 5 candidate draft objects")
    snap_ids = _uuid_list(args, "knowledge_snapshot_ids", min_len=0, max_len=16)
    staged = eval_candidates.stage_agent_candidates(
        rt.db, rt.ctx, dataset_id, drafts=drafts, knowledge_snapshot_ids=snap_ids
    )
    return _encode(staged)


def _op_list_knowledge_sources(rt: ToolRuntime, args: Mapping[str, Any]) -> dict[str, Any]:
    project_id = _uuid_str(args, "project_id", required=False)
    include_shared = args.get("include_shared", True)
    if not isinstance(include_shared, bool):
        raise invalid("Parameter 'include_shared' must be a boolean")
    sources = rt.state.knowledge.list_sources(
        rt.ctx, project_id=project_id, include_shared=include_shared
    )
    snapshots = rt.state.knowledge.list_snapshots(
        rt.ctx, project_id=project_id, include_shared=include_shared
    )
    return {
        "sources": _encode(sources),
        "snapshots": _encode(snapshots[:30]),
    }


def _op_get_deployment_status(rt: ToolRuntime, args: Mapping[str, Any]) -> dict[str, Any]:
    project_id = _uuid_str(args, "project_id")
    assert project_id is not None
    page_size = _int_arg(args, "release_limit", 10, low=1, high=50)
    envs = list_environments(rt.db, rt.ctx, project_id, 1, 50, rt.state.secrets)
    rels = deploy_releases.list_releases(rt.db, rt.ctx, project_id, None, None, 1, page_size)
    env_items = envs["items"] if isinstance(envs, Mapping) else envs.items
    rel_items = rels["items"] if isinstance(rels, Mapping) else rels.items
    return {
        "read_only": True,
        "environments": _encode(env_items),
        "recent_releases": _encode(rel_items),
    }


def _build_catalog() -> tuple[ScopedOperation, ...]:
    return (
        ScopedOperation(
            name="list_projects",
            description="List active Workspace projects with their local workspace binding and running service summary.",
            required_role="viewer",
            resource_scope="workspace:projects",
            input_schema={
                "type": "object",
                "properties": {
                    "page": {"type": "integer", "minimum": 1, "default": 1},
                    "page_size": {"type": "integer", "minimum": 1, "maximum": 100, "default": 25},
                },
                "additionalProperties": False,
            },
            output_projection="ProjectView + ProjectLocalSummaryView (no secrets)",
            side_effect_class="READ_ONLY",
            requires_idempotency=False,
            requires_human_approval=False,
            egress_class="NONE",
            audit_operation="mcp.list_projects",
            handler=_op_list_projects,
        ),
        ScopedOperation(
            name="get_project_context",
            description="Read sanitized, role-scoped ProjectContext (stack profile, approved notes, services, knowledge/eval metadata; zero secrets or host paths).",
            required_role="viewer",
            resource_scope="project:context",
            input_schema={
                "type": "object",
                "required": ["project_id"],
                "properties": {
                    "project_id": {"type": "string", "format": "uuid"},
                    "role": {
                        "type": "string",
                        "enum": ["local_dev_workspace", "test_design", "diagnostics"],
                        "default": "local_dev_workspace",
                    },
                },
                "additionalProperties": False,
            },
            output_projection="ProjectContextView (role-filtered, redacted)",
            side_effect_class="READ_ONLY",
            requires_idempotency=False,
            requires_human_approval=False,
            egress_class="NONE",
            audit_operation="mcp.get_project_context",
            handler=_op_get_project_context,
        ),
        ScopedOperation(
            name="get_project_readiness",
            description="Run a deterministic CI/CD onboarding readiness check (Git, tests, Dockerfile, compose_guard dry-run, health probe, missing env_bundle key names, SSH/LLM credentials, and opt-in Eval/Repair switches). Groups gaps into AGENT_AUTO_FIX, USER_INPUT_IN_CHAT, and USER_ACTION_IN_UI with exact console paths and zero secret disclosure.",
            required_role="viewer",
            resource_scope="project:readiness",
            input_schema={
                "type": "object",
                "required": ["project_id"],
                "properties": {
                    "project_id": {"type": "string", "format": "uuid"},
                    "target": {
                        "type": "string",
                        "enum": ["ci_only", "cd_local_compose", "cd_remote_ssh"],
                        "default": "cd_local_compose",
                    },
                    "enable_eval": {"type": "boolean", "default": False},
                    "enable_repair": {"type": "boolean", "default": False},
                    "environment_id": {"type": "string", "format": "uuid"},
                    "branch": {"type": "string"},
                    "source_snapshot_id": {"type": "string", "format": "uuid"},
                    "include_templates": {"type": "boolean", "default": True},
                },
                "additionalProperties": False,
            },
            output_projection="ProjectReadinessView (action-grouped checklist, missing sensitive key names only, starter templates)",
            side_effect_class="READ_ONLY",
            requires_idempotency=False,
            requires_human_approval=False,
            egress_class="NONE",
            audit_operation="mcp.get_project_readiness",
            handler=_op_get_project_readiness,
        ),
        ScopedOperation(
            name="get_local_workspace",
            description="Inspect a project's bound local directories, confirmed dev services, active runtimes, port leases, and loopback health probes.",
            required_role="viewer",
            resource_scope="project:local_workspace",
            input_schema={
                "type": "object",
                "required": ["project_id"],
                "properties": {"project_id": {"type": "string", "format": "uuid"}},
                "additionalProperties": False,
            },
            output_projection="ProjectLocalWorkspaceView",
            side_effect_class="READ_ONLY",
            requires_idempotency=False,
            requires_human_approval=False,
            egress_class="NONE",
            audit_operation="mcp.get_local_workspace",
            handler=_op_get_local_workspace,
        ),
        ScopedOperation(
            name="control_local_service",
            description="Start, restart, or stop a human-confirmed local dev service or active runtime via aof-hostd (never creates arbitrary commands).",
            required_role="operator",
            resource_scope="project:local_workspace:service",
            input_schema={
                "type": "object",
                "required": ["action", "idempotency_key"],
                "properties": {
                    "action": {"type": "string", "enum": ["start", "restart", "stop"]},
                    "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 128},
                    "service_id": {"type": "string", "format": "uuid"},
                    "runtime_id": {"type": "string", "format": "uuid"},
                    "bind_address": {"type": "string", "default": "127.0.0.1"},
                    "override_port": {"type": "integer", "minimum": 1024, "maximum": 65535},
                },
                "additionalProperties": False,
            },
            output_projection="DevelopmentRuntimeView",
            side_effect_class="CONTROLLED_MUTATION",
            requires_idempotency=True,
            requires_human_approval=False,
            egress_class="NONE",
            audit_operation="mcp.control_local_service",
            handler=_op_control_local_service,
        ),
        ScopedOperation(
            name="check_local_ports",
            description="Dispatch a bounded port-availability probe on the paired local host companion for a project's configured ports.",
            required_role="operator",
            resource_scope="project:local_workspace:ports",
            input_schema={
                "type": "object",
                "required": ["project_id"],
                "properties": {
                    "project_id": {"type": "string", "format": "uuid"},
                    "bind_address": {"type": "string", "default": "127.0.0.1"},
                    "extra_ports": {
                        "type": "array",
                        "items": {"type": "integer", "minimum": 1, "maximum": 65535},
                        "maxItems": 32,
                    },
                },
                "additionalProperties": False,
            },
            output_projection="HostCommandView[]",
            side_effect_class="CONTROLLED_MUTATION",
            requires_idempotency=False,
            requires_human_approval=False,
            egress_class="NONE",
            audit_operation="mcp.check_local_ports",
            handler=_op_check_local_ports,
        ),
        ScopedOperation(
            name="capture_local_snapshot",
            description="Capture an immutable Source Snapshot from a human-authorized local project folder via paired aof-hostd (auto-excluding .git/, .venv/, node_modules/, .env*, and key files) for Git-less CI/Eval/CD.",
            required_role="operator",
            resource_scope="project:source_snapshots",
            input_schema={
                "type": "object",
                "required": ["project_id", "idempotency_key"],
                "properties": {
                    "project_id": {"type": "string", "format": "uuid"},
                    "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 128},
                    "binding_id": {"type": "string", "format": "uuid"},
                    "label": {"type": "string", "maxLength": 160},
                },
                "additionalProperties": False,
            },
            output_projection="CaptureLocalSnapshotResponse (command_id, status; zero host filesystem paths)",
            side_effect_class="CONTROLLED_MUTATION",
            requires_idempotency=True,
            requires_human_approval=False,
            egress_class="NONE",
            audit_operation="mcp.capture_local_snapshot",
            handler=_op_capture_local_snapshot,
        ),
        ScopedOperation(
            name="get_host_command",
            description="Poll the status, redacted result payload, and error code of an asynchronous local host companion command (such as check_local_ports or capture_local_snapshot) by command_id.",
            required_role="viewer",
            resource_scope="local_workspace:command",
            input_schema={
                "type": "object",
                "required": ["command_id"],
                "properties": {
                    "command_id": {"type": "string", "format": "uuid"},
                    "project_id": {"type": "string", "format": "uuid"},
                },
                "additionalProperties": False,
            },
            output_projection="Sanitized HostCommand status/result/error_code (redacted, no raw command payload secrets)",
            side_effect_class="READ_ONLY",
            requires_idempotency=False,
            requires_human_approval=False,
            egress_class="NONE",
            audit_operation="mcp.get_host_command",
            handler=_op_get_host_command,
        ),
        ScopedOperation(
            name="list_source_snapshots",
            description="List immutable Source Snapshots captured or uploaded for a project (for Git-less Snapshot CI/Eval/CD).",
            required_role="viewer",
            resource_scope="project:source_snapshots",
            input_schema={
                "type": "object",
                "required": ["project_id"],
                "properties": {
                    "project_id": {"type": "string", "format": "uuid"},
                    "page": {"type": "integer", "minimum": 1, "default": 1},
                    "page_size": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                },
                "additionalProperties": False,
            },
            output_projection="Page[SourceSnapshotView]",
            side_effect_class="READ_ONLY",
            requires_idempotency=False,
            requires_human_approval=False,
            egress_class="NONE",
            audit_operation="mcp.list_source_snapshots",
            handler=_op_list_source_snapshots,
        ),
        ScopedOperation(
            name="list_pipeline_runs",
            description="List CI/Eval/CD pipeline runs for a project with optional status or branch filters.",
            required_role="viewer",
            resource_scope="project:pipeline_runs",
            input_schema={
                "type": "object",
                "required": ["project_id"],
                "properties": {
                    "project_id": {"type": "string", "format": "uuid"},
                    "status": {"type": "string"},
                    "branch": {"type": "string"},
                    "page": {"type": "integer", "minimum": 1, "default": 1},
                    "page_size": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                },
                "additionalProperties": False,
            },
            output_projection="Page[RunView]",
            side_effect_class="READ_ONLY",
            requires_idempotency=False,
            requires_human_approval=False,
            egress_class="NONE",
            audit_operation="mcp.list_pipeline_runs",
            handler=_op_list_pipeline_runs,
        ),
        ScopedOperation(
            name="get_run_summary",
            description="Get a complete run aggregate in one call: status, stages, unit tests, quality gate decision, linked eval runs, and redacted console tail.",
            required_role="viewer",
            resource_scope="pipeline_run",
            input_schema={
                "type": "object",
                "required": ["run_id"],
                "properties": {
                    "run_id": {"type": "string", "format": "uuid"},
                    "console_tail_lines": {"type": "integer", "minimum": 0, "maximum": 120, "default": 60},
                },
                "additionalProperties": False,
            },
            output_projection="RunSummary (redacted)",
            side_effect_class="READ_ONLY",
            requires_idempotency=False,
            requires_human_approval=False,
            egress_class="NONE",
            audit_operation="mcp.get_run_summary",
            handler=_op_get_run_summary,
        ),
        ScopedOperation(
            name="trigger_pipeline_run",
            description="Trigger a CI/Eval pipeline run on a project branch using the latest or specified PipelineBlueprint (idempotent, audited).",
            required_role="operator",
            resource_scope="project:pipeline_runs",
            input_schema={
                "type": "object",
                "required": ["project_id", "idempotency_key"],
                "properties": {
                    "project_id": {"type": "string", "format": "uuid"},
                    "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 128},
                    "blueprint_id": {"type": "string", "format": "uuid"},
                    "branch": {"type": "string"},
                    "commit_sha": {"type": "string"},
                    "source_snapshot_id": {"type": "string", "format": "uuid"},
                    "run_eval": {"type": "boolean"},
                    "parameters": {"type": "object", "additionalProperties": {"type": "string"}},
                },
                "additionalProperties": False,
            },
            output_projection="RunView",
            side_effect_class="CONTROLLED_MUTATION",
            requires_idempotency=True,
            requires_human_approval=False,
            egress_class="WORKSPACE_POLICY_GATED",
            audit_operation="mcp.trigger_pipeline_run",
            handler=_op_trigger_pipeline_run,
        ),
        ScopedOperation(
            name="diagnose_run",
            description="List existing failure diagnostic reports for a pipeline run or create a new report (offline rule-based by default; optional model analysis respects egress controls).",
            required_role="viewer",
            resource_scope="pipeline_run:diagnostics",
            input_schema={
                "type": "object",
                "required": ["run_id"],
                "properties": {
                    "run_id": {"type": "string", "format": "uuid"},
                    "mode": {"type": "string", "enum": ["list", "create"], "default": "list"},
                    "eval_run_id": {"type": "string", "format": "uuid"},
                    "use_model": {"type": "boolean", "default": False},
                    "page": {"type": "integer", "minimum": 1, "default": 1},
                    "page_size": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
                },
                "additionalProperties": False,
            },
            output_projection="Page[DiagnosticView] | DiagnosticView (redacted)",
            side_effect_class="CONTROLLED_MUTATION",
            requires_idempotency=False,
            requires_human_approval=False,
            egress_class="WORKSPACE_POLICY_GATED",
            audit_operation="mcp.diagnose_run",
            handler=_op_diagnose_run,
        ),
        ScopedOperation(
            name="list_eval_runs",
            description="List Agent evaluation runs, composed engines and versions, aggregate metrics, trust level, cache status, and cost/latency.",
            required_role="viewer",
            resource_scope="workspace:eval_runs",
            input_schema={
                "type": "object",
                "properties": {
                    "project_id": {"type": "string", "format": "uuid"},
                    "pipeline_run_id": {"type": "string", "format": "uuid"},
                    "status": {"type": "string"},
                    "page": {"type": "integer", "minimum": 1, "default": 1},
                    "page_size": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                },
                "additionalProperties": False,
            },
            output_projection="Page[EvalRunView]",
            side_effect_class="READ_ONLY",
            requires_idempotency=False,
            requires_human_approval=False,
            egress_class="NONE",
            audit_operation="mcp.list_eval_runs",
            handler=_op_list_eval_runs,
        ),
        ScopedOperation(
            name="get_eval_failures",
            description="Inspect failed/unknown/error evaluation case outcomes, per-engine results, safe external trace links, metrics, and verification stages (strictly sanitized: never exports sealed expected answers).",
            required_role="viewer",
            resource_scope="eval_run:cases",
            input_schema={
                "type": "object",
                "required": ["eval_run_id"],
                "properties": {
                    "eval_run_id": {"type": "string", "format": "uuid"},
                    "include_passed": {"type": "boolean", "default": False},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                },
                "additionalProperties": False,
            },
            output_projection="Sanitized EvalCaseResult summaries (zero sealed expected answers)",
            side_effect_class="READ_ONLY",
            requires_idempotency=False,
            requires_human_approval=False,
            egress_class="NONE",
            audit_operation="mcp.get_eval_failures",
            handler=_op_get_eval_failures,
        ),
        ScopedOperation(
            name="propose_eval_candidate",
            description="Stage human-reviewable DRAFT evaluation candidates (from failed eval cases or structured drafts) into the approval queue; agents can never approve or publish datasets.",
            required_role="operator",
            resource_scope="dataset:candidates",
            input_schema={
                "type": "object",
                "required": ["dataset_id"],
                "properties": {
                    "dataset_id": {"type": "string", "format": "uuid"},
                    "mode": {"type": "string", "enum": ["draft", "from_eval_failure"], "default": "draft"},
                    "eval_run_id": {"type": "string", "format": "uuid"},
                    "case_result_ids": {
                        "type": "array",
                        "items": {"type": "string", "format": "uuid"},
                        "minItems": 1,
                        "maxItems": 20,
                    },
                    "knowledge_snapshot_ids": {
                        "type": "array",
                        "items": {"type": "string", "format": "uuid"},
                        "maxItems": 16,
                    },
                    "drafts": {
                        "type": "array",
                        "items": {"type": "object"},
                        "minItems": 1,
                        "maxItems": 5,
                    },
                },
                "additionalProperties": False,
            },
            output_projection="StageCandidatesResponse (all DRAFT pending human approval)",
            side_effect_class="CONTROLLED_MUTATION",
            requires_idempotency=False,
            requires_human_approval=True,
            egress_class="NONE",
            audit_operation="mcp.propose_eval_candidate",
            handler=_op_propose_eval_candidate,
        ),
        ScopedOperation(
            name="list_knowledge_sources",
            description="List read-only knowledge sources and recent immutable KnowledgeSnapshot metadata (authority tiers T1-T5 and coverage badges).",
            required_role="viewer",
            resource_scope="workspace:knowledge",
            input_schema={
                "type": "object",
                "properties": {
                    "project_id": {"type": "string", "format": "uuid"},
                    "include_shared": {"type": "boolean", "default": True},
                },
                "additionalProperties": False,
            },
            output_projection="KnowledgeSourceView[] + KnowledgeSnapshotView[]",
            side_effect_class="READ_ONLY",
            requires_idempotency=False,
            requires_human_approval=False,
            egress_class="NONE",
            audit_operation="mcp.list_knowledge_sources",
            handler=_op_list_knowledge_sources,
        ),
        ScopedOperation(
            name="get_deployment_status",
            description="Read-only inspection of project deployment environments, active healthy releases, and recent release/rollback history (agents cannot create, approve, or rollback releases).",
            required_role="viewer",
            resource_scope="project:deployments",
            input_schema={
                "type": "object",
                "required": ["project_id"],
                "properties": {
                    "project_id": {"type": "string", "format": "uuid"},
                    "release_limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
                },
                "additionalProperties": False,
            },
            output_projection="Read-only EnvironmentView[] (secrets masked) + ReleaseView[]",
            side_effect_class="READ_ONLY",
            requires_idempotency=False,
            requires_human_approval=False,
            egress_class="NONE",
            audit_operation="mcp.get_deployment_status",
            handler=_op_get_deployment_status,
        ),
    )


SCOPED_OPERATIONS: tuple[ScopedOperation, ...] = _build_catalog()
SCOPED_OPERATIONS_BY_NAME: dict[str, ScopedOperation] = {
    op.name: op for op in SCOPED_OPERATIONS
}


def list_scoped_operations(role: Role | None = None) -> list[ScopedOperation]:
    if role is None:
        return list(SCOPED_OPERATIONS)
    rank = ROLE_RANK[role]
    return [op for op in SCOPED_OPERATIONS if ROLE_RANK[op.required_role] <= rank]


def _audit_resource_id(args: Mapping[str, Any], fallback_workspace_id: str) -> str:
    for key in (
        "project_id",
        "command_id",
        "service_id",
        "runtime_id",
        "run_id",
        "dataset_id",
        "eval_run_id",
    ):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()[:36]
    return fallback_workspace_id


def execute_scoped_operation(
    rt: ToolRuntime, name: str, arguments: Mapping[str, Any]
) -> dict[str, Any]:
    op = SCOPED_OPERATIONS_BY_NAME.get(name)
    if op is None:
        raise ServiceError(404, "NOT_FOUND", f"Unknown MCP tool '{name}'")
    if ROLE_RANK[rt.ctx.role] < ROLE_RANK[op.required_role]:
        raise forbidden()
    result = op.handler(rt, arguments)
    if op.side_effect_class != "READ_ONLY" and not (
        op.name == "diagnose_run" and arguments.get("mode", "list") == "list"
    ):
        with immediate_write_transaction(rt.db):
            append(
                rt.db,
                rt.ctx,
                op.audit_operation,
                op.resource_scope,
                _audit_resource_id(arguments, rt.ctx.workspace_id),
                details={"tool": op.name, "role": rt.ctx.role},
            )
            rt.db.commit()
    return result


def read_mcp_resource(rt: ToolRuntime, uri: str) -> dict[str, Any]:
    """Serve read-only `aof://` MCP resources through the same sanitized domain views."""
    if uri == "aof://projects":
        return _op_list_projects(rt, {"page": 1, "page_size": 50})
    if uri.startswith("aof://projects/"):
        rest = uri.removeprefix("aof://projects/")
        parts = rest.split("/")
        if len(parts) == 2 and parts[1] == "context":
            return _op_get_project_context(rt, {"project_id": parts[0], "role": "local_dev_workspace"})
        if len(parts) == 2 and parts[1] == "workspace":
            return _op_get_local_workspace(rt, {"project_id": parts[0]})
    raise ServiceError(404, "NOT_FOUND", f"Unknown MCP resource URI '{uri}'")
