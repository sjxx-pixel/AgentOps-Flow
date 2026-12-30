"""Deterministic CI/CD Onboarding Readiness engine at the application composition boundary.

Evaluates a Project's readiness for CI, Local Compose CD, or Remote SSH Compose CD,
plus opt-in cascade switches for AI Evaluation (`enable_eval`) and Repair (`enable_repair`).

Security & architecture invariants:
- Strictly read-only, static, and bounded (reuses `ProjectGitProvider.scan_manifests` /
  bounded `read_file` and `compose_guard.validate_repo_compose`; never executes repository code).
- Commits/rolls back DB state before any external Git I/O.
- NEVER decrypts or returns secret values; for `env_bundle`, compares variable KEY NAMES ONLY
  against `.env.example` / `docker-compose.yml` references to report `missing_env_keys`.
- Every missing credential/secret/approval is surfaced under `USER_ACTION_IN_UI` and
  `missing_sensitive_items` with exact console route and actionable setup instructions.
"""

from __future__ import annotations

from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.deploy.compose_guard import validate_compose_relpath
from app.adapters.protocols import ArtifactRef, RepoRef, SourceFile
from app.compose_dependencies import (
    ComposeManifestServicesView,
    StarterComposePreviewRequest,
    StarterComposePreviewView,
    detect_project_dependencies,
    parse_compose_manifest_services,
    render_starter_compose_bundle,
)
from app.core.context import AccessContext
from app.core.db import scoped
from app.core.errors import ServiceError, invalid
from app.core.redaction import Redactor
from app.domains.deployments.state_profile import (
    StateProfileReport,
    analyze_state_profile,
)
from app.domains.projects import (
    Projects,
    latest_snapshot,
    load_project,
    read_snapshot_readiness_bundle,
    resolve_snapshot_artifact_ref,
    stack_profile,
)
from app.domains.workspaces.governance import redactor_for
from app.models import (
    DeploymentEnvironment,
    PipelineBlueprint,
    Project,
    Workspace,
)
from app.models.base import utcnow
from .ci_cd_checks import (
    _check_cd_packaging as _check_cd_packaging,
    _check_cd_state_persistence as _check_cd_state_persistence,
    _check_ci_basics as _check_ci_basics,
    _check_compose_dood_bind_mounts as _check_compose_dood_bind_mounts,
    _check_compose_env_files as _check_compose_env_files,
    _find_dockerignore_markdown_hazards as _find_dockerignore_markdown_hazards,
    _resolve_compose_relative_path as _resolve_compose_relative_path,
)
from .env_and_eval_checks import (
    _build_next_steps as _build_next_steps,
    _check_cd_environment_and_secrets as _check_cd_environment_and_secrets,
    _check_eval_and_repair as _check_eval_and_repair,
)
from .models_and_scan import (
    ActionOwner as ActionOwner,
    CheckCategory as CheckCategory,
    MissingSensitiveItem as MissingSensitiveItem,
    ProjectReadinessView as ProjectReadinessView,
    ReadinessActionGroups as ReadinessActionGroups,
    ReadinessCheckItem as ReadinessCheckItem,
    ReadinessStatus as ReadinessStatus,
    ReadinessSummary as ReadinessSummary,
    ReadinessTarget as ReadinessTarget,
    RepoScanStatus as RepoScanStatus,
    StarterTemplate as StarterTemplate,
    _COMPOSE_HEALTH_URL_RE as _COMPOSE_HEALTH_URL_RE,
    _COMPOSE_VAR_RE as _COMPOSE_VAR_RE,
    _DEV_REQ_HINT_RE as _DEV_REQ_HINT_RE,
    _DOTENV_LINE_RE as _DOTENV_LINE_RE,
    _HEALTH_ROUTE_RE as _HEALTH_ROUTE_RE,
    _IGNORED_ENV_VARS as _IGNORED_ENV_VARS,
    _LOCAL_SERVICE_KIND_ORDER as _LOCAL_SERVICE_KIND_ORDER,
    _PLACEHOLDER_VALUES as _PLACEHOLDER_VALUES,
    _PY_REQ_EXTRA_RE as _PY_REQ_EXTRA_RE,
    _RUNTIME_EXTRAS as _RUNTIME_EXTRAS,
    _RepoSnapshot as _RepoSnapshot,
    _SAFE_MODULE_TARGET_RE as _SAFE_MODULE_TARGET_RE,
    _SAFE_REL_SCRIPT_RE as _SAFE_REL_SCRIPT_RE,
    _SENSITIVE_KEY_HINTS as _SENSITIVE_KEY_HINTS,
    _decode_bounded as _decode_bounded,
    _detect_compose_entry as _detect_compose_entry,
    _detect_health_routes as _detect_health_routes,
    _extract_required_env_keys as _extract_required_env_keys,
    _find_compose_in_files as _find_compose_in_files,
    _gitignore_covers_dotenv as _gitignore_covers_dotenv,
    _safe_read_text as _safe_read_text,
    _scan_repository as _scan_repository,
    _scan_snapshot_archive as _scan_snapshot_archive,
    _select_environment as _select_environment,
)
from .templates import (
    _compose_safe_service_name as _compose_safe_service_name,
    _extract_local_service_port as _extract_local_service_port,
    _extract_python_cmd_from_service as _extract_python_cmd_from_service,
    _has_active_model_profile as _has_active_model_profile,
    _infer_python_cmd_from_files as _infer_python_cmd_from_files,
    _inspect_eval_stage_engines as _inspect_eval_stage_engines,
    _inspect_model_profiles as _inspect_model_profiles,
    _load_local_services as _load_local_services,
    _load_local_stack_evidence as _load_local_stack_evidence,
    _pyproject_runtime_extras as _pyproject_runtime_extras,
    _python_dockerfile_install_lines as _python_dockerfile_install_lines,
    _render_node_dockerfile as _render_node_dockerfile,
    _render_starter_templates as _render_starter_templates,
    _select_model_profiles as _select_model_profiles,
)

def evaluate_project_readiness(
    db: Session,
    state: Any,
    ctx: AccessContext,
    project_id: str,
    projects: Projects,
    *,
    target: ReadinessTarget = "cd_local_compose",
    enable_eval: bool = False,
    enable_repair: bool = False,
    environment_id: str | None = None,
    branch: str | None = None,
    source_snapshot_id: str | None = None,
    include_templates: bool = True,
) -> ProjectReadinessView:
    """Compute a deterministic, redacted CI/CD onboarding readiness report."""
    del projects  # Reserved for caller parity with read_project_context
    project = load_project(db, ctx, project_id)
    redactor = redactor_for(state, ctx)
    stack = stack_profile(project)
    effective_stack = stack.effective.model_dump()

    envs = list(
        db.scalars(
            scoped(ctx, DeploymentEnvironment)
            .where(DeploymentEnvironment.project_id == project.id)
            .order_by(DeploymentEnvironment.name)
        ).all()
    )
    selected_env = _select_environment(
        envs, target=target, environment_id=environment_id
    )
    preferred_compose = (
        selected_env.compose_file
        if selected_env and selected_env.compose_file
        else "docker-compose.yml"
    )
    selected_env_id = selected_env.id if selected_env is not None else None

    snap_target: tuple[str, str, ArtifactRef] | None = None
    if project.provider is None:
        if source_snapshot_id is not None:
            snap, art_ref = resolve_snapshot_artifact_ref(
                db, ctx, project.id, source_snapshot_id
            )
            snap_target = (snap.id, snap.content_sha256, art_ref)
        else:
            latest = latest_snapshot(db, ctx, project.id)
            if latest is not None and latest.artifact_id and latest.archive_purged_at is None:
                try:
                    snap, art_ref = resolve_snapshot_artifact_ref(
                        db, ctx, project.id, latest.id
                    )
                    snap_target = (snap.id, snap.content_sha256, art_ref)
                except ServiceError:
                    snap_target = None

    # Release DB transaction BEFORE any external Git or ArtifactStore I/O (AGENTS.md §5).
    db.rollback()
    if project.provider is None and snap_target is not None:
        repo = _scan_snapshot_archive(
            state,
            ctx,
            snapshot_id=snap_target[0],
            content_sha256=snap_target[1],
            artifact_ref=snap_target[2],
            preferred_compose=preferred_compose,
            redactor=redactor,
        )
    else:
        repo = _scan_repository(
            state,
            ctx,
            project,
            branch=branch,
            preferred_compose=preferred_compose,
            redactor=redactor,
        )

    # Re-load DB state cleanly inside a fresh short read scope after Git I/O.
    project = load_project(db, ctx, project_id)
    selected_env = (
        db.scalar(
            scoped(ctx, DeploymentEnvironment).where(
                DeploymentEnvironment.id == selected_env_id
            )
        )
        if selected_env_id is not None
        else None
    )
    blueprints = list(
        db.scalars(
            scoped(ctx, PipelineBlueprint)
            .where(PipelineBlueprint.project_id == project.id)
            .order_by(PipelineBlueprint.revision.desc())
        ).all()
    )
    local_services = _load_local_services(db, ctx, project.id)
    local_evidence = _load_local_stack_evidence(db, ctx, project.id)
    primary_local_service = local_services[0] if local_services else None
    ws_row = db.execute(
        select(Workspace.jenkins_settings_json, Workspace.model_settings_json).where(
            Workspace.id == ctx.workspace_id
        )
    ).one()
    jenkins_settings = ws_row[0] if isinstance(ws_row[0], dict) else {}
    model_settings = ws_row[1] if isinstance(ws_row[1], dict) else {}
    jenkins_url = str(jenkins_settings.get("url") or "").strip() or None

    checks: list[ReadinessCheckItem] = []
    sensitive_items: list[MissingSensitiveItem] = []

    _check_ci_basics(
        project=project,
        repo=repo,
        effective_stack=effective_stack,
        blueprints=blueprints,
        jenkins_url=jenkins_url,
        enable_repair=enable_repair,
        checks=checks,
        sensitive=sensitive_items,
    )

    missing_df = False
    missing_di = False
    missing_compose = False
    state_profile_report: StateProfileReport | None = None
    if target != "ci_only":
        missing_df, missing_di, missing_compose = _check_cd_packaging(
            project=project,
            target=target,
            repo=repo,
            effective_stack=effective_stack,
            selected_env=selected_env,
            redactor=redactor,
            checks=checks,
            sensitive=sensitive_items,
        )
        state_profile_report = _check_cd_state_persistence(
            project=project,
            repo=repo,
            selected_env=selected_env,
            checks=checks,
        )
        _check_cd_environment_and_secrets(
            db=db,
            ctx=ctx,
            state=state,
            project=project,
            target=target,
            repo=repo,
            selected_env=selected_env,
            checks=checks,
            sensitive=sensitive_items,
        )

    _check_eval_and_repair(
        db=db,
        ctx=ctx,
        project=project,
        repo=repo,
        blueprints=blueprints,
        model_settings=model_settings,
        enable_eval=enable_eval,
        enable_repair=enable_repair,
        checks=checks,
        sensitive=sensitive_items,
    )

    templates: list[StarterTemplate] = []
    if include_templates and target != "ci_only":
        local_port = _extract_local_service_port(primary_local_service)
        has_port_override = (
            isinstance(stack.overrides, dict)
            and stack.overrides.get("container_port") is not None
        )
        if selected_env is not None:
            resolved_port = selected_env.container_port
        elif has_port_override:
            resolved_port = int(effective_stack.get("container_port") or 8080)
        elif local_port is not None:
            resolved_port = local_port
        else:
            resolved_port = int(effective_stack.get("container_port") or 8080)
        resolved_entry = (
            (selected_env.entry_service if selected_env else None)
            or effective_stack.get("entry_service")
            or _compose_safe_service_name(primary_local_service)
            or "app"
        )
        detected_deps = detect_project_dependencies(
            files=repo.files,
            compose_text=repo.compose_text,
            compose_path=repo.compose_path,
            dotenv_example_text=repo.dotenv_example_text,
            state_profile=state_profile_report,
            local_stack_evidence=local_evidence,
        )
        templates = _render_starter_templates(
            stack_languages=list(effective_stack.get("languages") or []),
            stack_frameworks=list(effective_stack.get("frameworks") or []),
            entry_service=resolved_entry,
            port=resolved_port,
            missing_dockerfile=missing_df,
            missing_dockerignore=missing_di,
            missing_compose=missing_compose,
            missing_dotenv_example=(
                repo.status in ("SCANNED", "SNAPSHOT_SCANNED")
                and repo.dotenv_example_text is None
            ),
            repo_files=repo.files,
            primary_local_service=primary_local_service,
            detected_dependencies=detected_deps,
        )

    agent_fix = [c for c in checks if c.action_owner == "AGENT_AUTO_FIX" and c.status != "PASS"]
    user_chat = [c for c in checks if c.action_owner == "USER_INPUT_IN_CHAT" and c.status != "PASS"]
    user_ui = [c for c in checks if c.action_owner == "USER_ACTION_IN_UI" and c.status != "PASS"]
    action_groups = ReadinessActionGroups(
        agent_auto_fix=agent_fix,
        user_input_in_chat=user_chat,
        user_action_in_ui=user_ui,
    )

    passed = sum(1 for c in checks if c.status == "PASS")
    warnings = sum(1 for c in checks if c.status == "WARNING")
    blocked = sum(1 for c in checks if c.status == "BLOCKED")
    overall: Literal["READY", "NEEDS_ATTENTION", "BLOCKED"] = (
        "BLOCKED" if blocked > 0 else ("NEEDS_ATTENTION" if warnings > 0 else "READY")
    )

    source_kind: Literal["LOCAL_ONLY", "GIT_BOUND"] = (
        "GIT_BOUND" if project.provider else "LOCAL_ONLY"
    )
    return ProjectReadinessView(
        checked_at=utcnow(),
        project_id=project.id,
        project_slug=project.slug,
        project_name=project.name,
        source_kind=source_kind,
        target=target,
        enable_eval=enable_eval,
        enable_repair=enable_repair,
        overall_status=overall,
        commit_sha=repo.commit_sha,
        source_snapshot_id=repo.source_snapshot_id,
        repo_scan_status=repo.status,
        selected_environment_id=selected_env.id if selected_env else None,
        selected_environment_name=selected_env.name if selected_env else None,
        summary=ReadinessSummary(
            total=len(checks),
            passed=passed,
            warnings=warnings,
            blocked=blocked,
            agent_auto_fix_count=len(agent_fix),
            user_input_count=len(user_chat),
            user_ui_action_count=len(user_ui),
        ),
        checks=checks,
        action_groups=action_groups,
        missing_sensitive_items=sensitive_items,
        recommended_templates=templates,
        next_steps=_build_next_steps(
            action_groups=action_groups,
            target=target,
            project_id=project.id,
            source_kind=source_kind,
        ),
        state_profile=state_profile_report.to_dict() if state_profile_report else None,
    )


def _resolve_snapshot_target(
    db: Session,
    ctx: AccessContext,
    project: Project,
    source_snapshot_id: str | None,
) -> tuple[str, str, ArtifactRef] | None:
    if source_snapshot_id is not None:
        snap, art_ref = resolve_snapshot_artifact_ref(
            db, ctx, project.id, source_snapshot_id
        )
        return (snap.id, snap.content_sha256, art_ref)
    if project.provider is not None:
        return None
    latest = latest_snapshot(db, ctx, project.id)
    if latest is not None and latest.artifact_id and latest.archive_purged_at is None:
        try:
            snap, art_ref = resolve_snapshot_artifact_ref(
                db, ctx, project.id, latest.id
            )
            return (snap.id, snap.content_sha256, art_ref)
        except ServiceError:
            return None
    return None


def _read_exact_compose_from_snapshot(
    state: Any,
    ctx: AccessContext,
    snapshot_id: str,
    content_sha256: str,
    artifact_ref: ArtifactRef,
    requested_compose: str,
    redactor: Redactor,
) -> tuple[_RepoSnapshot, str, str | None]:
    candidates = (
        (requested_compose, "docker-compose.yaml", "compose.yml", "compose.yaml")
        if requested_compose == "docker-compose.yml"
        else (requested_compose,)
    )
    extra_paths = {".gitignore", ".env.example", ".env.sample", *candidates}
    try:
        scan, extras = read_snapshot_readiness_bundle(
            getattr(state, "artifacts", None), ctx, artifact_ref, extra_paths
        )
    except ServiceError as exc:
        return (
            _RepoSnapshot(
                status="UNREACHABLE",
                source_snapshot_id=snapshot_id,
                error_summary=redactor.redact(str(exc)),
            ),
            requested_compose,
            None,
        )
    files: dict[str, str] = {}
    for sf in scan.files:
        if isinstance(sf, SourceFile):
            files[sf.path] = sf.content.decode("utf-8", errors="replace")
    dotenv_example = _decode_bounded(extras.get(".env.example")) or _decode_bounded(
        extras.get(".env.sample")
    )
    resolved_path = requested_compose
    compose_text: str | None = None
    for cand in candidates:
        if cand in files:
            resolved_path, compose_text = cand, files[cand]
            break
        if cand in extras:
            resolved_path, compose_text = cand, _decode_bounded(extras[cand])
            break
    snap_repo = _RepoSnapshot(
        status="SNAPSHOT_SCANNED",
        commit_sha=content_sha256,
        source_snapshot_id=snapshot_id,
        files=files,
        gitignore_text=_decode_bounded(extras.get(".gitignore")),
        dotenv_example_text=dotenv_example,
        compose_path=resolved_path if compose_text is not None else None,
        compose_text=compose_text,
    )
    return snap_repo, resolved_path, compose_text


def _read_exact_compose_from_git(
    state: Any,
    ctx: AccessContext,
    project: Project,
    branch: str | None,
    requested_compose: str,
    redactor: Redactor,
) -> tuple[_RepoSnapshot, str, str | None]:
    if not project.provider or not project.repository_url:
        return _RepoSnapshot(status="LOCAL_ONLY"), requested_compose, None
    target_branch = (branch or project.default_branch or "main").strip()
    repo_ref = RepoRef(
        project.repository_url, project.credential_id, provider=project.provider
    )
    try:
        sha = state.git.branch_head(ctx, repo_ref, target_branch)
        scan = state.git.scan_manifests(ctx, repo_ref, sha)
    except ServiceError as exc:
        return (
            _RepoSnapshot(status="UNREACHABLE", error_summary=redactor.redact(str(exc))),
            requested_compose,
            None,
        )
    files: dict[str, str] = {}
    for sf in scan.files:
        if isinstance(sf, SourceFile):
            files[sf.path] = sf.content.decode("utf-8", errors="replace")
    candidates = (
        (requested_compose, "docker-compose.yaml", "compose.yml", "compose.yaml")
        if requested_compose == "docker-compose.yml"
        else (requested_compose,)
    )
    resolved_path = requested_compose
    compose_text: str | None = None
    for cand in candidates:
        if cand in files:
            resolved_path, compose_text = cand, files[cand]
            break
        fetched = _safe_read_text(state.git, ctx, repo_ref, sha, cand)
        if fetched is not None:
            resolved_path, compose_text = cand, fetched
            break
    gitignore = _safe_read_text(state.git, ctx, repo_ref, sha, ".gitignore")
    dotenv_example = _safe_read_text(
        state.git, ctx, repo_ref, sha, ".env.example"
    ) or _safe_read_text(state.git, ctx, repo_ref, sha, ".env.sample")
    snap_repo = _RepoSnapshot(
        status="SCANNED",
        commit_sha=sha,
        files=files,
        gitignore_text=gitignore,
        dotenv_example_text=dotenv_example,
        compose_path=resolved_path if compose_text is not None else None,
        compose_text=compose_text,
    )
    return snap_repo, resolved_path, compose_text


def inspect_project_compose_manifest(
    db: Session,
    state: Any,
    ctx: AccessContext,
    project_id: str,
    *,
    compose_file: str = "docker-compose.yml",
    branch: str | None = None,
    source_snapshot_id: str | None = None,
) -> ComposeManifestServicesView:
    """Inspect a project's Compose services/profiles and auto-detect catalog dependencies."""
    try:
        normalized_compose = validate_compose_relpath(compose_file)
    except ValueError as exc:
        raise invalid(str(exc)) from exc

    project = load_project(db, ctx, project_id)
    redactor = redactor_for(state, ctx)
    snap_target = _resolve_snapshot_target(db, ctx, project, source_snapshot_id)

    # Release DB transaction BEFORE any external Git or ArtifactStore I/O (AGENTS.md §5).
    db.rollback()
    if snap_target is not None:
        repo, resolved_compose, compose_text = _read_exact_compose_from_snapshot(
            state,
            ctx,
            snap_target[0],
            snap_target[1],
            snap_target[2],
            normalized_compose,
            redactor,
        )
    else:
        repo, resolved_compose, compose_text = _read_exact_compose_from_git(
            state,
            ctx,
            project,
            branch,
            normalized_compose,
            redactor,
        )

    load_project(db, ctx, project_id)
    local_evidence = _load_local_stack_evidence(db, ctx, project_id)
    services, available_profiles = parse_compose_manifest_services(compose_text)
    state_report = (
        analyze_state_profile(
            repo.files,
            compose_text,
            gitignore_text=repo.gitignore_text,
            dotenv_example_text=repo.dotenv_example_text,
        )
        if (repo.files or compose_text or repo.dotenv_example_text)
        else None
    )
    detected_dependencies = detect_project_dependencies(
        files=repo.files,
        compose_text=compose_text,
        compose_path=resolved_compose if compose_text is not None else None,
        dotenv_example_text=repo.dotenv_example_text,
        state_profile=state_report,
        local_stack_evidence=local_evidence,
    )
    return ComposeManifestServicesView(
        compose_file=resolved_compose if compose_text is not None else normalized_compose,
        exists=compose_text is not None,
        services=services,
        available_profiles=available_profiles,
        detected_dependencies=detected_dependencies,
    )


def preview_project_starter_compose(
    db: Session,
    ctx: AccessContext,
    project_id: str,
    data: StarterComposePreviewRequest,
) -> StarterComposePreviewView:
    """Render a read-only starter docker-compose.yml + .env.example preview for a project."""
    project = load_project(db, ctx, project_id)
    stack = stack_profile(project)
    effective_stack = stack.effective.model_dump()
    local_services = _load_local_services(db, ctx, project.id)
    primary_local = local_services[0] if local_services else None

    raw_entry = (data.entry_service or "").strip()
    resolved_entry = (
        raw_entry
        or effective_stack.get("entry_service")
        or _compose_safe_service_name(primary_local)
        or "app"
    )
    if data.port is not None:
        resolved_port = data.port
    else:
        local_port = _extract_local_service_port(primary_local)
        has_port_override = (
            isinstance(stack.overrides, dict)
            and stack.overrides.get("container_port") is not None
        )
        if has_port_override:
            resolved_port = int(effective_stack.get("container_port") or 8000)
        elif local_port is not None:
            resolved_port = local_port
        else:
            resolved_port = int(effective_stack.get("detected_port") or 8000)

    return render_starter_compose_bundle(
        entry_service=resolved_entry,
        port=resolved_port,
        protection_level=data.protection_level,
        dependencies=data.dependencies,
    )
