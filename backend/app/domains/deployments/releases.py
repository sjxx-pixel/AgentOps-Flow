from contextlib import nullcontext
import hashlib
from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from app.adapters.deploy.compose_guard import validate_repo_compose
from app.adapters.deploy.provenance import canonical_compose_options
from app.adapters.protocols import ArtifactRef, RepoRef
from app.core.context import AccessContext
from app.core.db import one, page_rows, record, scoped
from app.core.errors import ServiceError, forbidden, missing
from app.core.idempotency import Acceptance, IdempotencyService
from app.core.redaction import Redactor
from app.core.security_guards import canonical_digest
from app.domains.audit import append
from app.domains.evaluations.baseline import TRUST_RANK
from app.domains.evaluations.runs import (
    run_has_authoritative_verification_cases,
    serialize_eval_run,
)
from app.domains.projects import (
    load_project,
    load_snapshot,
    read_snapshot_file,
    require_git_binding,
    require_operator,
    resolve_snapshot_artifact_ref,
)
from app.domains.quality_gates.policy import check_delivery_gate_eligibility
from app.domains.workspaces.governance import credential_digest
from app.models import (
    Artifact,
    DeploymentEnvironment,
    EvalDatasetVersion,
    EvalRun,
    GateWaiver,
    IdempotencyRecord,
    PipelineBlueprint,
    PipelineRun,
    Project,
    QualityGateDecision,
    QualityGatePolicy,
    Release,
)
from app.models.base import new_id
from app.schemas.deployments import ReleaseView
from app.schemas.projects import SourceSnapshotView
from app.schemas.runs import DecisionView, RunView, WaiverView
from .environments import check_owner, environment, environment_view, locked, set_owner
from .persistence_policy import extract_migration_digest
from .state_machine import transition


def _load_pipeline_run(db, ctx, identifier) -> PipelineRun:
    return one(db, scoped(ctx, PipelineRun).where(PipelineRun.id == identifier))


def release(db, ctx, identifier):
    return one(db, scoped(ctx, Release).where(Release.id == identifier))


def decisions(db, ctx, run):
    decision = db.scalar(
        scoped(ctx, QualityGateDecision).where(
            QualityGateDecision.pipeline_run_id == run.id,
            QualityGateDecision.policy_id == run.policy_id,
        )
    )
    waiver = (
        db.scalar(scoped(ctx, GateWaiver).where(GateWaiver.decision_id == decision.id))
        if decision
        else None
    )
    return decision, waiver


def require_delivery_run(run):
    if run.trigger_type == "REMEDIATION":
        raise ServiceError(409, "VERIFICATION_ONLY", "Verification runs cannot authorize delivery")
    if run.trigger_type == "LOCAL_SDK":
        raise ServiceError(
            409,
            "UNTRUSTED_EXECUTION_AUTHORITY",
            "Local SDK inner-loop runs carry SELF_REPORTED provenance and cannot authorize delivery",
        )


def environment_config_digest(env, *, db=None, ctx=None) -> str:
    env_cred_sha = (
        credential_digest(db, ctx, env.env_credential_id)
        if db is not None and ctx is not None
        else None
    )
    ssh_cred_sha = (
        credential_digest(db, ctx, env.ssh_credential_id)
        if db is not None and ctx is not None
        else None
    )
    return canonical_digest(
        {
            "version": 2,
            "id": env.id,
            "deploy_mode": env.deploy_mode,
            "target_type": env.target_type,
            "compose_file": env.compose_file,
            "entry_service": env.entry_service,
            "container_port": env.container_port,
            "probe_mode": env.probe_mode,
            "health_path": env.health_path,
            "ready_path": env.ready_path,
            "env_credential_id": env.env_credential_id,
            "env_credential_sha256": env_cred_sha,
            "allowed_bind_prefixes_json": sorted(env.allowed_bind_prefixes_json or []),
            "ssh_host": env.ssh_host,
            "ssh_port": env.ssh_port,
            "ssh_user": env.ssh_user,
            "ssh_credential_id": env.ssh_credential_id,
            "ssh_credential_sha256": ssh_cred_sha,
            "ssh_known_hosts": env.ssh_known_hosts,
            "remote_deploy_dir": env.remote_deploy_dir,
            "require_manual_approval": env.require_manual_approval,
            "protection_level": env.protection_level,
            "minimum_evidence_trust": env.minimum_evidence_trust,
            "require_evaluation": env.require_evaluation,
            "allow_skipped_gate": env.allow_skipped_gate,
            "persistence_policy_json": getattr(env, "persistence_policy_json", None),
            "compose_options_json": canonical_compose_options(
                getattr(env, "compose_options_json", None)
            ),
            "compose_project_name": env.compose_project_name,
        }
    )


def authorization_snapshot_digest(
    run,
    env,
    project,
    decision,
    waiver,
    tag: str,
    digest: str,
    *,
    is_rollback: bool,
    rollback_target_release_id: str | None,
    db=None,
    ctx=None,
    commit_sha: str | None = None,
    automation_policy_sha256: str | None = None,
    compose_content_sha256: str | None = None,
) -> str:
    snap_id = getattr(run, "source_snapshot_id", None)
    if snap_id is not None:
        url = None
        proj_cred_id = None
        proj_cred_sha = None
    else:
        _, url, _ = require_git_binding(project)
        proj_cred_id = project.credential_id
        proj_cred_sha = (
            credential_digest(db, ctx, project.credential_id)
            if db is not None and ctx is not None
            else None
        )
    payload: dict[str, object] = {
        "version": 2,
        "pipeline_run_id": run.id,
        "commit_sha": commit_sha or run.commit_sha,
        "blueprint_id": run.blueprint_id,
        "policy_id": run.policy_id,
        "decision_id": decision.id if decision else None,
        "decision_verdict": decision.verdict if decision else None,
        "decision_eval_run_id": decision.eval_run_id if decision else None,
        "waiver_id": waiver.id if waiver else None,
        "project_status": project.status,
        "repository_url": url,
        "project_credential_id": proj_cred_id,
        "project_credential_sha256": proj_cred_sha,
        "deploy_mode": env.deploy_mode,
        "environment_config_sha256": environment_config_digest(env, db=db, ctx=ctx),
        "compose_options_json": canonical_compose_options(
            getattr(env, "compose_options_json", None)
        ),
        "automation_policy_sha256": automation_policy_sha256,
        "compose_content_sha256": compose_content_sha256,
        "image_tag": tag,
        "image_digest": digest,
        "is_rollback": is_rollback,
        "rollback_target_release_id": rollback_target_release_id,
    }
    if snap_id is not None:
        payload["source_snapshot_id"] = snap_id
    return canonical_digest(payload)


def resolve_compose_digest(
    commit_sha: str,
    compose_file: str,
    entry_service: str | None,
    compose_bytes: bytes | None,
    *,
    source_snapshot_id: str | None = None,
) -> tuple[str, str | None]:
    if compose_bytes is not None:
        compose_sha = hashlib.sha256(compose_bytes).hexdigest()
        payload: dict[str, object] = {
            "version": 1,
            "mode": "REPO_COMPOSE",
            "commit_sha": commit_sha,
            "compose_file": compose_file,
            "entry_service": entry_service,
            "compose_sha256": compose_sha,
        }
        if source_snapshot_id is not None:
            payload["source_snapshot_id"] = source_snapshot_id
        return canonical_digest(payload), compose_sha
    if source_snapshot_id is not None:
        return (
            hashlib.sha256(
                f"repo-compose:snapshot:{source_snapshot_id}:{commit_sha}:{compose_file}:{entry_service}".encode()
            ).hexdigest(),
            None,
        )
    return (
        hashlib.sha256(
            f"repo-compose:{commit_sha}:{compose_file}:{entry_service}".encode()
        ).hexdigest(),
        None,
    )


def automation_policy_digest(
    project_id: str,
    branch: str,
    blueprint_id: str,
    auto_deploy_environment_id: str | None,
    *,
    project_status: str = "ACTIVE",
    webhook_credential_id: str | None = None,
    webhook_credential_sha256: str | None = None,
    environment_config_sha256: str | None = None,
) -> str | None:
    if not auto_deploy_environment_id or not webhook_credential_id or project_status == "ARCHIVED":
        return None
    return canonical_digest(
        {
            "version": 2,
            "project_id": project_id,
            "project_status": project_status,
            "branch": branch,
            "blueprint_id": blueprint_id,
            "auto_deploy_environment_id": auto_deploy_environment_id,
            "webhook_credential_id": webhook_credential_id,
            "webhook_credential_sha256": webhook_credential_sha256,
            "environment_config_sha256": environment_config_sha256,
        }
    )


def resolve_effective_automation_policy(
    db: Session,
    ctx: AccessContext,
    project: Project,
    *,
    env: DeploymentEnvironment | None = None,
) -> tuple[str | None, PipelineBlueprint | None, DeploymentEnvironment | None]:
    """Resolve current effective automation policy digest, blueprint, and target environment."""
    if (
        project.status == "ARCHIVED"
        or not project.webhook_credential_id
        or not project.auto_deploy_environment_id
        or not project.webhook_blueprint_id
    ):
        return None, None, None
    if env is not None and env.id != project.auto_deploy_environment_id:
        return None, None, None
    target_env = env
    if target_env is None:
        target_env = db.scalar(
            select(DeploymentEnvironment).where(
                DeploymentEnvironment.workspace_id == ctx.workspace_id,
                DeploymentEnvironment.id == project.auto_deploy_environment_id,
                DeploymentEnvironment.project_id == project.id,
            )
        )
    if target_env is None:
        return None, None, None
    blueprint = db.scalar(
        select(PipelineBlueprint).where(
            PipelineBlueprint.workspace_id == ctx.workspace_id,
            PipelineBlueprint.project_id == project.id,
            PipelineBlueprint.id == project.webhook_blueprint_id,
        )
    )
    if blueprint is None or blueprint.existing_jenkinsfile_mode != "GENERATED":
        return None, blueprint, target_env
    _, _, default_branch = require_git_binding(project)
    effective_branch = project.webhook_branch_filter or default_branch
    cred_sha = credential_digest(db, ctx, project.webhook_credential_id)
    if cred_sha in (None, "MISSING"):
        return None, blueprint, target_env
    env_sha = environment_config_digest(target_env, db=db, ctx=ctx)
    digest_value = automation_policy_digest(
        project.id,
        effective_branch,
        blueprint.id,
        target_env.id,
        project_status=project.status,
        webhook_credential_id=project.webhook_credential_id,
        webhook_credential_sha256=cred_sha,
        environment_config_sha256=env_sha,
    )
    return digest_value, blueprint, target_env


def validate_run_delivery_authority(
    db: Session,
    ctx: AccessContext,
    run: PipelineRun,
    env: DeploymentEnvironment | None = None,
) -> PipelineBlueprint:
    """Reject verification-only, local SDK, and EXISTING repository Jenkinsfiles from protected delivery."""
    if run.trigger_type == "REMEDIATION":
        raise ServiceError(
            409, "VERIFICATION_ONLY", "Verification runs cannot authorize delivery"
        )
    if run.trigger_type == "LOCAL_SDK":
        raise ServiceError(
            409,
            "UNTRUSTED_EXECUTION_AUTHORITY",
            "Local SDK inner-loop runs carry SELF_REPORTED provenance and cannot authorize delivery",
        )
    blueprint = db.scalar(
        select(PipelineBlueprint).where(
            PipelineBlueprint.workspace_id == ctx.workspace_id,
            PipelineBlueprint.project_id == run.project_id,
            PipelineBlueprint.id == run.blueprint_id,
        )
    )
    if blueprint is None or blueprint.existing_jenkinsfile_mode == "EXISTING":
        raise ServiceError(
            409,
            "UNTRUSTED_EXECUTION_AUTHORITY",
            "Repository Jenkinsfile runs cannot authorize protected delivery",
        )
    return blueprint


def _check_baseline_env_trust(db, ctx, run, env, compiled, decision) -> None:
    if not compiled.has_active_baseline_delta(decision):
        return
    if env is None or env.minimum_evidence_trust == "UNVERIFIED":
        return
    baseline_id = decision.baseline_eval_run_id if decision else None
    baseline_row = db.scalar(
        scoped(ctx, EvalRun).where(
            EvalRun.id == baseline_id,
            EvalRun.project_id == run.project_id,
        )
    )
    min_rank = TRUST_RANK.get(env.minimum_evidence_trust, 0)
    if baseline_row is None or TRUST_RANK.get(baseline_row.trust_level, 0) < min_rank:
        raise ServiceError(
            409,
            "GATE_BLOCKED",
            "Pinned Baseline Eval Run does not meet environment trust policy",
        )
    if baseline_row.origin == "CACHE":
        src = db.scalar(
            scoped(ctx, EvalRun).where(
                EvalRun.id == baseline_row.cache_source_eval_run_id,
                EvalRun.project_id == run.project_id,
            )
        )
        if src is None or TRUST_RANK.get(src.trust_level, 0) < min_rank:
            raise ServiceError(
                409,
                "GATE_BLOCKED",
                "Pinned Baseline cache source does not meet environment trust policy",
            )


def _check_eval_trust_and_artifact_binding(
    env, decision, eval_for_artifact, expected_artifact_digest: str | None
) -> None:
    if eval_for_artifact is not None and getattr(eval_for_artifact, "origin", None) == "LOCAL_SDK":
        raise ServiceError(
            409,
            "GATE_BLOCKED",
            "Local SDK self-reported evaluation evidence cannot authorize delivery",
        )
    if expected_artifact_digest and eval_for_artifact is not None:
        sut_digest = getattr(eval_for_artifact, "sut_artifact_sha256", None)
        if sut_digest and sut_digest != expected_artifact_digest:
            raise ServiceError(
                409,
                "ARTIFACT_DRIFT",
                "Executable release artifact digest does not match evaluated sut_artifact_sha256",
            )
        if (
            env is not None
            and env.protection_level == "PROTECTED"
            and env.minimum_evidence_trust == "ATTESTED"
            and not sut_digest
        ):
            raise ServiceError(
                409,
                "ARTIFACT_DRIFT",
                "Protected attested delivery requires an evaluated sut_artifact_sha256 binding",
            )
    if env is None or not (
        env.require_evaluation or env.minimum_evidence_trust != "UNVERIFIED"
    ):
        return
    if not decision or not decision.eval_run_id:
        raise ServiceError(
            409, "GATE_BLOCKED", "Environment requires verified evaluation evidence"
        )
    if (
        eval_for_artifact is None
        or eval_for_artifact.status != "COMPLETED"
        or eval_for_artifact.integrity_status != "VERIFIED"
        or (env.require_evaluation and eval_for_artifact.origin == "MANUAL_IMPORT")
        or TRUST_RANK.get(eval_for_artifact.trust_level, 0)
        < TRUST_RANK.get(env.minimum_evidence_trust, 0)
    ):
        raise ServiceError(
            409,
            "GATE_BLOCKED",
            "Evaluation evidence does not meet environment trust policy",
        )


def _check_authoritative_evidence_trust(
    db, ctx, run, env, compiled, decision, eval_for_artifact
) -> None:
    """Block self-reported/unverified authoritative scores (target or baseline) from authorizing protected delivery."""
    if env is None or env.protection_level != "PROTECTED" or eval_for_artifact is None:
        return
    auth_metrics = ("AuthoritativeCorrectness", "AuthoritativeSemanticCorrectness")
    policy_uses_authoritative = compiled.enabled and any(
        isinstance(rule, dict)
        and rule.get("source") in ("EVAL", "BASELINE_DELTA")
        and rule.get("metric") in auth_metrics
        for rule in compiled.rules
    )
    policy_uses_authoritative_baseline = compiled.enabled and any(
        isinstance(rule, dict)
        and rule.get("source") == "BASELINE_DELTA"
        and rule.get("metric") in auth_metrics
        for rule in compiled.rules
    )
    requires_authoritative_trust = (
        policy_uses_authoritative
        or run_has_authoritative_verification_cases(db, ctx, eval_for_artifact.id)
    )
    if (
        requires_authoritative_trust
        and TRUST_RANK.get(eval_for_artifact.trust_level, 0) < TRUST_RANK["OBSERVED"]
    ):
        raise ServiceError(
            409,
            "GATE_BLOCKED",
            "Authoritative verification for protected delivery requires OBSERVED or ATTESTED evaluation evidence",
        )
    if policy_uses_authoritative_baseline and compiled.has_active_baseline_delta(decision):
        baseline_id = decision.baseline_eval_run_id if decision else None
        baseline_row = db.scalar(
            scoped(ctx, EvalRun).where(
                EvalRun.id == baseline_id,
                EvalRun.project_id == run.project_id,
            )
        )
        if baseline_row is None or TRUST_RANK.get(baseline_row.trust_level, 0) < TRUST_RANK["OBSERVED"]:
            raise ServiceError(
                409,
                "GATE_BLOCKED",
                "Authoritative baseline verification for protected delivery requires OBSERVED or ATTESTED baseline evidence",
            )
        if baseline_row.origin == "CACHE":
            src = db.scalar(
                scoped(ctx, EvalRun).where(
                    EvalRun.id == baseline_row.cache_source_eval_run_id,
                    EvalRun.project_id == run.project_id,
                )
            )
            if src is None or TRUST_RANK.get(src.trust_level, 0) < TRUST_RANK["OBSERVED"]:
                raise ServiceError(
                    409,
                    "GATE_BLOCKED",
                    "Authoritative baseline cache source for protected delivery requires OBSERVED or ATTESTED evidence",
                )


def recheck_delivery_gate(
    db, ctx, run, env=None, *, expected_artifact_digest: str | None = None
):
    validate_run_delivery_authority(db, ctx, run, env)
    decision, waiver = decisions(db, ctx, run)
    policy = db.scalar(
        scoped(ctx, QualityGatePolicy).where(
            QualityGatePolicy.id == run.policy_id,
            QualityGatePolicy.project_id == run.project_id,
        )
    )
    eval_for_artifact = None
    if decision and decision.eval_run_id:
        eval_for_artifact = db.scalar(
            scoped(ctx, EvalRun).where(
                EvalRun.id == decision.eval_run_id,
                EvalRun.pipeline_run_id == run.id,
                EvalRun.project_id == run.project_id,
            )
        )
    compiled = check_delivery_gate_eligibility(
        db,
        ctx,
        run=run,
        policy=policy,
        decision=decision,
        waiver=waiver,
        eval_run=eval_for_artifact,
        has_env=env is not None,
        is_protected_env=bool(env is not None and env.protection_level == "PROTECTED"),
        allow_skipped_gate=bool(env.allow_skipped_gate) if env is not None else True,
        require_evaluation=bool(env.require_evaluation) if env is not None else False,
    )
    _check_baseline_env_trust(db, ctx, run, env, compiled, decision)
    _check_eval_trust_and_artifact_binding(
        env, decision, eval_for_artifact, expected_artifact_digest
    )
    _check_authoritative_evidence_trust(
        db, ctx, run, env, compiled, decision, eval_for_artifact
    )
    return decision, waiver


def image_manifest(db, ctx, run, tag, digest):
    return db.scalar(
        scoped(ctx, Artifact).where(
            Artifact.pipeline_run_id == run.id,
            Artifact.project_id == run.project_id,
            Artifact.name == tag,
            Artifact.content_sha256 == digest,
            Artifact.storage_key == digest,
            Artifact.media_type.in_(
                (
                    "application/vnd.oci.image.manifest.v1+json",
                    "application/vnd.docker.distribution.manifest.v2+json",
                )
            ),
        )
    )


def artifact_ref_for(artifact: Artifact) -> ArtifactRef:
    return ArtifactRef(
        artifact.workspace_id,
        artifact.content_sha256,
        artifact.size_bytes,
        artifact.storage_key,
    )


def unverified():
    return ServiceError(
        409, "IMAGE_UNVERIFIED", "Pinned image has no matching build manifest"
    )


def active_project(db, ctx, project_id):
    if load_project(db, ctx, project_id).status == "ARCHIVED":
        raise ServiceError(409, "CONFLICT", "Project is archived")


def command(
    db,
    ctx,
    operation,
    identifier,
    data,
    key,
    execute,
    *,
    status_code: int = 202,
    audit_details=None,
):
    def accept():
        row = execute()
        db.flush()
        details = audit_details(row) if callable(audit_details) else audit_details
        append(db, ctx, operation, "release", row.id, details)
        return Acceptance(
            row.id, status_code, ReleaseView.model_validate(row).model_dump(mode="json")
        )

    try:
        result = IdempotencyService(db).execute(
            ctx, operation, key, identifier, data.model_dump(mode="json"), {}, accept
        )
        db.commit()
    except StaleDataError as exc:
        db.rollback()
        raise locked() from exc
    return result.body


def new_release(
    db,
    ctx,
    env,
    run,
    tag,
    digest,
    subject=None,
    target=None,
    *,
    env_config_sha: str | None = None,
    auth_snapshot_sha: str | None = None,
    automation_policy_sha: str | None = None,
    compose_content_sha: str | None = None,
):
    row = Release(
        workspace_id=ctx.workspace_id,
        project_id=env.project_id,
        environment_id=env.id,
        pipeline_run_id=run.id,
        commit_sha=run.commit_sha,
        image_tag=tag,
        image_digest=digest,
        client_run_token=new_id(),
        status="PENDING_APPROVAL",
        is_rollback=subject is not None,
        rollback_of_release_id=subject.id if subject else None,
        rollback_target_release_id=target.id if target else None,
        deploy_mode=env.deploy_mode,
        environment_config_sha256=env_config_sha,
        authorization_snapshot_sha256=auth_snapshot_sha,
        automation_policy_sha256=automation_policy_sha,
        compose_content_sha256=compose_content_sha,
        migration_command_sha256=(
            None
            if subject is not None
            else extract_migration_digest(getattr(env, "persistence_policy_json", None))
        ),
    )
    db.add(row)
    db.flush()
    return row


def start(env, row, subject=None, owner=None):
    transition(row, "ACQUIRING_LOCK")
    set_owner(env, owner, row.id)
    transition(row, "DEPLOYING")
    if subject:
        transition(subject, "ROLLING_BACK")


def _validate_and_cache_compose(
    compose_bytes_cache: dict[tuple[str, str, str, str], bytes | None],
    cache_key: tuple[str, str, str, str],
    raw: bytes | None,
    compose_file: str,
    entry_service: str | None,
    allowed_prefixes: list[str],
    protection_level: str,
    image_overrides: dict[str, str] | None = None,
) -> bytes | None:
    if raw is None:
        if protection_level == "PROTECTED":
            raise ServiceError(
                422,
                "VALIDATION_ERROR",
                f"Committed Compose file '{compose_file}' not found at pinned revision",
            )
        compose_bytes_cache[cache_key] = None
        return None
    try:
        validate_repo_compose(
            raw.decode("utf-8"),
            entry_service or "",
            allowed_prefixes,
            require_digest_locked=(protection_level == "PROTECTED"),
            image_overrides=image_overrides,
            compose_relpath=compose_file,
        )
    except (UnicodeDecodeError, ValueError) as exc:
        raise ServiceError(422, "VALIDATION_ERROR", str(exc)) from None
    compose_bytes_cache[cache_key] = raw
    return raw


def _inspect_compose_outside_tx(
    ctx,
    manifests,
    git,
    compose_bytes_cache: dict[tuple[str, str, str, str], bytes | None],
    repo: RepoRef | None,
    snap_id: str | None,
    snap_art_ref: ArtifactRef | None,
    commit_sha: str,
    compose_file: str,
    entry_service: str | None,
    allowed_prefixes: list[str],
    protection_level: str,
    image_overrides: dict[str, str] | None = None,
) -> bytes | None:
    if snap_id is not None:
        cache_key = ("SNAPSHOT", snap_id, commit_sha, compose_file)
        if cache_key in compose_bytes_cache:
            return compose_bytes_cache[cache_key]
        artifact_store = getattr(manifests, "artifacts", None)
        raw = (
            read_snapshot_file(artifact_store, ctx, snap_art_ref, compose_file)
            if artifact_store is not None and snap_art_ref is not None
            else None
        )
        return _validate_and_cache_compose(
            compose_bytes_cache,
            cache_key,
            raw,
            compose_file,
            entry_service,
            allowed_prefixes,
            protection_level,
            image_overrides=image_overrides,
        )
    assert repo is not None
    cache_key = ("GIT", repo.url, commit_sha, compose_file)
    if cache_key in compose_bytes_cache:
        return compose_bytes_cache[cache_key]
    raw = None
    if git is not None:
        try:
            raw = git.read_file(ctx, repo, commit_sha, compose_file)
        except ServiceError as exc:
            if exc.status != 404:
                raise
            raw = None
    return _validate_and_cache_compose(
        compose_bytes_cache,
        cache_key,
        raw,
        compose_file,
        entry_service,
        allowed_prefixes,
        protection_level,
        image_overrides=image_overrides,
    )


def _resolve_compose_release_target(
    env, run, data, cache_key: tuple[str, str, str, str], compose_bytes_cache
) -> tuple[str, str, str | None]:
    resolved_tag = data.image_tag or f"repo-compose:{run.commit_sha[:12]}"
    compose_bytes = compose_bytes_cache.get(cache_key)
    if env.protection_level == "PROTECTED" and compose_bytes is None:
        raise ServiceError(
            422,
            "VALIDATION_ERROR",
            "Protected REPO_COMPOSE release requires verified committed Compose content",
        )
    if compose_bytes is not None:
        live_overrides = (
            dict(((getattr(env, "compose_options_json", None) or {}).get("image_overrides") or {}))
            or None
        )
        try:
            validate_repo_compose(
                compose_bytes.decode("utf-8"),
                env.entry_service or "",
                list(env.allowed_bind_prefixes_json or []),
                require_digest_locked=(env.protection_level == "PROTECTED"),
                image_overrides=live_overrides,
                compose_relpath=env.compose_file,
            )
        except (UnicodeDecodeError, ValueError) as exc:
            raise ServiceError(422, "VALIDATION_ERROR", str(exc)) from None
    resolved_digest, compose_sha = resolve_compose_digest(
        run.commit_sha,
        env.compose_file,
        env.entry_service,
        compose_bytes,
        source_snapshot_id=run.source_snapshot_id,
    )
    if data.image_digest and data.image_digest != resolved_digest:
        raise ServiceError(
            422,
            "VALIDATION_ERROR",
            "Caller-supplied image_digest does not match committed Compose release digest",
        )
    return resolved_tag, resolved_digest, compose_sha


def _resolve_managed_image_release_target(
    db, ctx, project_id, run, data, verified_stored_keys, stored, binding_box: list
) -> tuple[str, str]:
    if not data.image_tag or not data.image_digest:
        raise ServiceError(
            422,
            "VALIDATION_ERROR",
            "image_tag and image_digest are required in MANAGED_IMAGE mode",
        )
    resolved_tag, resolved_digest = data.image_tag, data.image_digest
    existing = image_manifest(db, ctx, run, resolved_tag, resolved_digest)
    is_verified_existing = (
        existing is not None
        and (existing.storage_key, run.commit_sha, resolved_tag, resolved_digest)
        in verified_stored_keys
    )
    if not is_verified_existing:
        build = (
            run.client_run_token,
            run.external_build_number,
            run.commit_sha,
            run.controller_identity_sha256,
        )
        if not stored or binding_box[0] != build or stored.sha256 != resolved_digest:
            binding_box[0] = build
            raise unverified()
        if existing is None:
            db.add(
                Artifact(
                    workspace_id=ctx.workspace_id,
                    project_id=project_id,
                    pipeline_run_id=run.id,
                    name=resolved_tag,
                    content_sha256=stored.sha256,
                    media_type="application/vnd.oci.image.manifest.v1+json",
                    storage_key=stored.storage_key,
                    size_bytes=stored.size_bytes,
                )
            )
    return resolved_tag, resolved_digest


def _preread_release_external_inputs(
    db, ctx, project_id, data, manifests, git, compose_bytes_cache, verified_stored_keys
) -> None:
    pre_project = load_project(db, ctx, project_id)
    pre_env_row = environment(db, ctx, str(data.environment_id))
    pre_run = _load_pipeline_run(db, ctx, str(data.pipeline_run_id))
    if pre_env_row.project_id != project_id or pre_run.project_id != project_id:
        raise missing()
    pre_mode = pre_env_row.deploy_mode
    pre_snap_id = pre_run.source_snapshot_id
    pre_repo: RepoRef | None = None
    pre_snap_art_ref: ArtifactRef | None = None
    if pre_snap_id is not None:
        _, pre_snap_art_ref = resolve_snapshot_artifact_ref(db, ctx, project_id, pre_snap_id)
    else:
        pre_provider, pre_url, _ = require_git_binding(pre_project)
        pre_repo = RepoRef(pre_url, pre_project.credential_id, provider=pre_provider)
    pre_commit = pre_run.commit_sha
    pre_compose_file = pre_env_row.compose_file
    pre_entry = pre_env_row.entry_service
    pre_prefixes = list(pre_env_row.allowed_bind_prefixes_json or [])
    pre_protection = pre_env_row.protection_level
    pre_image_overrides = (
        dict(((getattr(pre_env_row, "compose_options_json", None) or {}).get("image_overrides") or {}))
        or None
    )
    pre_artifact_ref = None
    if pre_mode != "REPO_COMPOSE" and data.image_tag and data.image_digest:
        existing_art = image_manifest(db, ctx, pre_run, data.image_tag, data.image_digest)
        if existing_art is not None:
            pre_artifact_ref = artifact_ref_for(existing_art)
    db.commit()

    if pre_mode == "REPO_COMPOSE" and pre_commit:
        _inspect_compose_outside_tx(
            ctx,
            manifests,
            git,
            compose_bytes_cache,
            pre_repo,
            pre_snap_id,
            pre_snap_art_ref,
            pre_commit,
            pre_compose_file,
            pre_entry,
            pre_prefixes,
            pre_protection,
            image_overrides=pre_image_overrides,
        )
    elif pre_artifact_ref is not None and pre_commit and manifests is not None:
        if manifests.verify_stored(
            ctx, pre_artifact_ref, pre_commit, data.image_tag, data.image_digest
        ):
            verified_stored_keys.add(
                (pre_artifact_ref.storage_key, pre_commit, data.image_tag, data.image_digest)
            )


def create(
    db,
    ctx,
    project_id,
    data,
    key,
    manifests,
    *,
    git=None,
    automation_policy_sha256: str | None = None,
):
    require_operator(ctx)
    # Resolve existing idempotent replay BEFORE external Git/ArtifactStore I/O (N05).
    if key and db.scalar(
        scoped(ctx, IdempotencyRecord).where(
            IdempotencyRecord.operation == "release.create",
            IdempotencyRecord.idempotency_key == key,
        )
    ):
        def _unexpected():
            raise RuntimeError("Committed release idempotency record disappeared")

        return IdempotencyService(db).execute(
            ctx,
            "release.create",
            key,
            project_id,
            data.model_dump(mode="json"),
            {},
            _unexpected,
        ).body
    binding_box: list = [None]
    stored = None
    verified_stored_keys: set[tuple[str, str, str, str]] = set()
    compose_bytes_cache: dict[tuple[str, str, str, str], bytes | None] = {}

    _preread_release_external_inputs(
        db, ctx, project_id, data, manifests, git, compose_bytes_cache, verified_stored_keys
    )

    def execute():
        project = load_project(db, ctx, project_id)
        if project.status == "ARCHIVED":
            raise ServiceError(409, "CONFLICT", "Project is archived")
        env = environment(db, ctx, str(data.environment_id))
        run = _load_pipeline_run(db, ctx, str(data.pipeline_run_id))
        if env.project_id != project_id or run.project_id != project_id:
            raise missing()
        if run.source_snapshot_id is not None:
            snap, _ = resolve_snapshot_artifact_ref(db, ctx, project_id, run.source_snapshot_id)
            if run.commit_sha != snap.content_sha256:
                raise ServiceError(
                    409, "AUTHORIZATION_DRIFT", "Snapshot digest does not match run commit_sha"
                )
            cache_key = ("SNAPSHOT", run.source_snapshot_id, run.commit_sha, env.compose_file)
        else:
            _, url, _ = require_git_binding(project)
            cache_key = ("GIT", url, run.commit_sha, env.compose_file)
        require_delivery_run(run)
        check_owner(env, None)
        decision, waiver = recheck_delivery_gate(db, ctx, run, env)
        if env.deploy_mode == "REPO_COMPOSE":
            resolved_tag, resolved_digest, compose_sha = _resolve_compose_release_target(
                env, run, data, cache_key, compose_bytes_cache
            )
        else:
            compose_sha = None
            resolved_tag, resolved_digest = _resolve_managed_image_release_target(
                db, ctx, project_id, run, data, verified_stored_keys, stored, binding_box
            )
        env_sha = environment_config_digest(env, db=db, ctx=ctx)
        recheck_delivery_gate(
            db, ctx, run, env, expected_artifact_digest=resolved_digest
        )
        auth_sha = authorization_snapshot_digest(
            run,
            env,
            project,
            decision,
            waiver,
            resolved_tag,
            resolved_digest,
            is_rollback=False,
            rollback_target_release_id=None,
            db=db,
            ctx=ctx,
            commit_sha=run.commit_sha,
            automation_policy_sha256=automation_policy_sha256,
            compose_content_sha256=compose_sha,
        )
        row = new_release(
            db,
            ctx,
            env,
            run,
            resolved_tag,
            resolved_digest,
            env_config_sha=env_sha,
            auth_snapshot_sha=auth_sha,
            automation_policy_sha=automation_policy_sha256,
            compose_content_sha=compose_sha,
        )
        if env.require_manual_approval:
            env.version_no += (
                1  # Serialize approval requests with concurrent lock acquisition.
            )
        else:
            start(env, row)
        return row

    try:
        return command(db, ctx, "release.create", project_id, data, key, execute)
    except ServiceError as exc:
        if exc.code != "IMAGE_UNVERIFIED" or not binding_box[0] or not binding_box[0][1]:
            raise
    db.rollback()
    token, build_num, commit_sha, ctrl = binding_box[0]
    artifact_store = getattr(manifests, "artifacts", None)
    pub_scope = getattr(artifact_store, "publishing_scope", None)
    with pub_scope(ctx) if callable(pub_scope) else nullcontext():
        stored = manifests.fetch(
            ctx,
            token,
            build_num,
            commit_sha,
            data.image_tag,
            data.image_digest,
            expected_controller=ctrl,
        )
        if not stored:
            raise unverified()
        # Recheck authorization, image binding and ownership after external I/O.
        return command(db, ctx, "release.create", project_id, data, key, execute)


def current_subject(db, ctx, env, subject):
    latest = db.scalar(
        scoped(ctx, Release)
        .where(Release.environment_id == env.id, Release.submitted_at.is_not(None))
        .order_by(Release.submitted_at.desc(), Release.id.desc())
        .limit(1)
    )
    if latest != subject or subject.status not in {"HEALTHY", "DEGRADED"}:
        raise ServiceError(
            409, "INVALID_STATE", "Release is no longer the deployed subject"
        )


def _verify_approval_authorization_snapshots(
    db, ctx, row, env, run, project, decision, waiver
) -> None:
    if not row.environment_config_sha256 or not row.authorization_snapshot_sha256:
        raise ServiceError(
            409,
            "AUTHORIZATION_DRIFT",
            "Release is missing immutable authorization snapshots; recreate release",
        )
    if environment_config_digest(env, db=db, ctx=ctx) != row.environment_config_sha256:
        raise ServiceError(
            409, "AUTHORIZATION_DRIFT", "Environment configuration changed since release creation"
        )
    if row.automation_policy_sha256:
        current_auto, _, _ = resolve_effective_automation_policy(db, ctx, project, env=env)
        if current_auto != row.automation_policy_sha256:
            raise ServiceError(
                409, "AUTHORIZATION_DRIFT", "Project automation policy changed since release creation"
            )
    expected_auth = authorization_snapshot_digest(
        run,
        env,
        project,
        decision,
        waiver,
        row.image_tag,
        row.image_digest,
        is_rollback=row.is_rollback,
        rollback_target_release_id=row.rollback_target_release_id,
        db=db,
        ctx=ctx,
        commit_sha=row.commit_sha,
        automation_policy_sha256=row.automation_policy_sha256,
        compose_content_sha256=row.compose_content_sha256,
    )
    if expected_auth != row.authorization_snapshot_sha256:
        raise ServiceError(
            409, "AUTHORIZATION_DRIFT", "Release authorization snapshot changed since creation"
        )


def _verify_approval_invariants(db, ctx, row, env, run, data, manifests, verified_key):
    require_delivery_run(run)
    check_owner(env, None)
    if row.version_no != data.version_no:
        raise ServiceError(409, "STALE_VERSION", "Release changed")
    if row.status != "PENDING_APPROVAL":
        raise ServiceError(409, "INVALID_STATE", "Release is not awaiting approval")
    project = load_project(db, ctx, row.project_id)
    if project.status == "ARCHIVED":
        raise ServiceError(409, "CONFLICT", "Project is archived")
    decision, waiver = recheck_delivery_gate(
        db, ctx, run, env, expected_artifact_digest=row.image_digest
    )
    if row.deploy_mode != env.deploy_mode:
        raise ServiceError(
            409, "AUTHORIZATION_DRIFT", "Environment deployment mode changed since release creation"
        )
    if env.deploy_mode != "REPO_COMPOSE":
        art = image_manifest(db, ctx, run, row.image_tag, row.image_digest)
        if art is None or (
            manifests is not None
            and verified_key
            != (art.storage_key, row.commit_sha, row.image_tag, row.image_digest)
        ):
            raise unverified()
    if run.commit_sha != row.commit_sha:
        raise ServiceError(409, "GATE_BLOCKED", "Pinned run commit changed")
    if run.source_snapshot_id is not None:
        resolve_snapshot_artifact_ref(db, ctx, row.project_id, run.source_snapshot_id)
    _verify_approval_authorization_snapshots(
        db, ctx, row, env, run, project, decision, waiver
    )


def approve(db, ctx, identifier, data, key, manifests=None):
    if ctx.role != "admin" or ctx.principal.machine:
        raise forbidden()

    # Verify stored OCI manifest bytes outside the mutating transaction (F01).
    pre_row = release(db, ctx, identifier)
    pre_env = environment(db, ctx, pre_row.environment_id)
    pre_run = _load_pipeline_run(db, ctx, pre_row.pipeline_run_id)
    pre_ref = None
    pre_tag, pre_digest, pre_commit = pre_row.image_tag, pre_row.image_digest, pre_row.commit_sha
    pre_mode = pre_env.deploy_mode
    if pre_mode != "REPO_COMPOSE":
        art = image_manifest(db, ctx, pre_run, pre_tag, pre_digest)
        if art is not None:
            pre_ref = artifact_ref_for(art)
    db.commit()

    verified_key: tuple[str, str, str, str] | None = None
    if pre_mode != "REPO_COMPOSE" and pre_ref is not None and manifests is not None:
        if manifests.verify_stored(ctx, pre_ref, pre_commit, pre_tag, pre_digest):
            verified_key = (pre_ref.storage_key, pre_commit, pre_tag, pre_digest)

    def execute():
        row = release(db, ctx, identifier)
        run = _load_pipeline_run(db, ctx, row.pipeline_run_id)
        env = environment(db, ctx, row.environment_id)
        _verify_approval_invariants(db, ctx, row, env, run, data, manifests, verified_key)
        subject = (
            release(db, ctx, row.rollback_of_release_id) if row.is_rollback else None
        )
        if subject:
            current_subject(db, ctx, env, subject)
        row.approved_by = ctx.principal.id
        start(env, row, subject)
        return row

    return command(db, ctx, "release.approve", identifier, data, key, execute)


def cancel(db, ctx, identifier: str, data, key: str | None = None):
    """Admin-only audited cancellation for PENDING_APPROVAL releases."""
    if ctx.role != "admin" or ctx.principal.machine:
        raise forbidden()
    cleaned_reason = (data.reason or "").strip()
    safe_reason = Redactor().redact(cleaned_reason[:256]) if cleaned_reason else ""

    def execute():
        row = release(db, ctx, identifier)
        if row.version_no != data.version_no:
            raise ServiceError(409, "STALE_VERSION", "Release changed")
        if row.status != "PENDING_APPROVAL":
            raise ServiceError(
                409,
                "INVALID_STATE",
                "Only PENDING_APPROVAL releases can be cancelled",
            )
        env = environment(db, ctx, row.environment_id)
        transition(row, "FAILED")
        recovery_msg = (
            f"CANCELLED: {safe_reason}" if safe_reason else "CANCELLED_BEFORE_APPROVAL"
        )
        row.health_check_json = {
            **(row.health_check_json or {}),
            "recovery": recovery_msg,
        }
        if env.locked_by_release_id == row.id:
            set_owner(env, row.id, None)
        return row

    return command(
        db,
        ctx,
        "release.cancel",
        identifier,
        data,
        key,
        execute,
        status_code=200,
        audit_details=lambda row: {
            "project_id": row.project_id,
            "environment_id": row.environment_id,
            "reason": safe_reason or "cancelled_before_approval",
            "previous_status": "PENDING_APPROVAL",
            "terminal_status": "FAILED",
        },
    )


def _select_rollback_target(db, ctx, env, subject):
    query = scoped(ctx, Release).where(
        Release.environment_id == env.id,
        Release.status == "HEALTHY",
        Release.id != subject.id,
    )
    if env.current_healthy_release_id != subject.id:
        query = query.where(Release.id == env.current_healthy_release_id)
    else:
        query = query.where(Release.finished_at <= subject.finished_at)
    return db.scalar(
        query.order_by(Release.finished_at.desc(), Release.id.desc()).limit(1)
    )


def prepare_rollback(
    db,
    ctx,
    env,
    subject,
    *,
    automatic,
    verified_manifest_key: tuple[str, str, str, str] | None = None,
    require_manifest_verified: bool = False,
):
    owner = subject.id if automatic else None
    check_owner(env, owner)
    current_subject(db, ctx, env, subject)
    target = _select_rollback_target(db, ctx, env, subject)
    if not target:
        raise ServiceError(
            409, "NO_HEALTHY_TARGET", "Environment has no verified healthy predecessor"
        )
    if not target.deploy_mode or target.deploy_mode != env.deploy_mode:
        raise ServiceError(
            409,
            "INCOMPATIBLE_ROLLBACK",
            "Rollback predecessor deployment mode does not match environment mode",
        )
    run = _load_pipeline_run(db, ctx, target.pipeline_run_id)
    decision, waiver = recheck_delivery_gate(
        db, ctx, run, env, expected_artifact_digest=target.image_digest
    )
    if target.commit_sha != run.commit_sha:
        raise ServiceError(409, "GATE_BLOCKED", "Recovery commit changed")
    if run.source_snapshot_id is not None:
        resolve_snapshot_artifact_ref(db, ctx, env.project_id, run.source_snapshot_id)
    if env.deploy_mode != "REPO_COMPOSE":
        art = image_manifest(db, ctx, run, target.image_tag, target.image_digest)
        if art is None or (
            require_manifest_verified
            and verified_manifest_key
            != (art.storage_key, target.commit_sha, target.image_tag, target.image_digest)
        ):
            raise unverified()
    project = load_project(db, ctx, env.project_id)
    env_sha = environment_config_digest(env, db=db, ctx=ctx)
    auth_sha = authorization_snapshot_digest(
        run,
        env,
        project,
        decision,
        waiver,
        target.image_tag,
        target.image_digest,
        is_rollback=True,
        rollback_target_release_id=target.id,
        db=db,
        ctx=ctx,
        commit_sha=target.commit_sha,
        compose_content_sha256=target.compose_content_sha256,
    )
    row = new_release(
        db,
        ctx,
        env,
        run,
        target.image_tag,
        target.image_digest,
        subject,
        target,
        env_config_sha=env_sha,
        auth_snapshot_sha=auth_sha,
        compose_content_sha=target.compose_content_sha256,
    )
    if automatic or not env.require_manual_approval:
        start(env, row, subject, owner)
    else:
        env.version_no += 1
    return row


def rollback(db, ctx, identifier, data, key, manifests=None):
    require_operator(ctx)

    # Pre-verify predecessor OCI manifest bytes outside the mutating transaction (F01/F02).
    pre_subject = release(db, ctx, identifier)
    pre_env = environment(db, ctx, pre_subject.environment_id)
    pre_target = _select_rollback_target(db, ctx, pre_env, pre_subject)
    pre_ref = None
    pre_meta = None
    if pre_target is not None and pre_env.deploy_mode != "REPO_COMPOSE":
        pre_run = _load_pipeline_run(db, ctx, pre_target.pipeline_run_id)
        art = image_manifest(db, ctx, pre_run, pre_target.image_tag, pre_target.image_digest)
        if art is not None:
            pre_ref = artifact_ref_for(art)
            pre_meta = (pre_target.commit_sha, pre_target.image_tag, pre_target.image_digest)
    db.commit()

    verified_key: tuple[str, str, str, str] | None = None
    if pre_ref is not None and pre_meta is not None and manifests is not None:
        if manifests.verify_stored(ctx, pre_ref, *pre_meta):
            verified_key = (pre_ref.storage_key, *pre_meta)

    def execute():
        subject = release(db, ctx, identifier)
        env = environment(db, ctx, subject.environment_id)
        check_owner(env, None)
        active_project(db, ctx, subject.project_id)
        target = _select_rollback_target(db, ctx, env, subject)
        schema_warning: str | None = None
        if (
            target is not None
            and subject.migration_command_sha256
            and subject.migration_command_sha256 != target.migration_command_sha256
        ):
            confirmed = bool(getattr(data, "confirm_schema_compatibility", False))
            if not confirmed:
                raise ServiceError(
                    409,
                    "SCHEMA_MIGRATION_COMPATIBILITY_CONFIRM_REQUIRED",
                    "Rollback target has a different schema migration history than the current release. "
                    "Persistent volumes are preserved and downgrade migrations are never auto-executed; "
                    "re-submit with confirm_schema_compatibility=true after confirming forward schema compatibility.",
                )
            schema_warning = (
                "Rolled back across differing schema migration digests with explicit compatibility confirmation; "
                "persistent data volumes were preserved without running downgrade scripts."
            )
        row = prepare_rollback(
            db,
            ctx,
            env,
            subject,
            automatic=False,
            verified_manifest_key=verified_key,
            require_manifest_verified=manifests is not None,
        )
        if schema_warning:
            row.health_check_json = {
                **(row.health_check_json or {}),
                "schema_compatibility_warning": schema_warning,
            }
        return row

    return command(db, ctx, "release.rollback", identifier, data, key, execute)


def recover_unresolved_release(
    db, ctx, identifier: str, data, key: str | None = None
):
    """Admin-only audited recovery for legacy claimed releases lacking controller_identity_sha256 (F19/F20)."""
    if ctx.role != "admin" or ctx.principal.machine:
        raise forbidden()
    if not data.confirm_quiescent or not data.reason.strip():
        raise ServiceError(
            422,
            "VALIDATION_ERROR",
            "Admin recovery requires confirm_quiescent=True and an explicit audit reason",
        )

    def execute():
        row = release(db, ctx, identifier)
        if row.version_no != data.version_no:
            raise ServiceError(409, "STALE_VERSION", "Release changed")
        if row.status not in {"DEPLOYING", "VERIFYING_HEALTH"} or row.controller_identity_sha256:
            raise ServiceError(
                409,
                "INVALID_STATE",
                "Release is not an unresolved legacy controller-unbound deployment",
            )
        env = environment(db, ctx, row.environment_id)
        check_owner(env, row.id)
        if row.status == "VERIFYING_HEALTH":
            transition(row, "DEGRADED")
        transition(row, "FAILED")
        row.health_check_json = {
            **(row.health_check_json or {}),
            "recovery": "ADMIN_RECOVERED_LEGACY_CONTROLLER",
        }
        if row.is_rollback and row.rollback_of_release_id:
            subject = release(db, ctx, row.rollback_of_release_id)
            if subject.status == "ROLLING_BACK":
                transition(subject, "FAILED")
        set_owner(env, row.id, None)
        append(
            db,
            ctx,
            "release.admin_recovered",
            "release",
            row.id,
            {
                "environment_id": env.id,
                "reason": data.reason.strip()[:256],
                "confirm_quiescent": True,
            },
        )
        return row

    return command(db, ctx, "release.recover", identifier, data, key, execute)


def list_releases(db, ctx, project_id, environment_id, status, page, size):
    load_project(db, ctx, project_id)
    query = scoped(ctx, Release).where(Release.project_id == project_id)
    if environment_id:
        query = query.where(Release.environment_id == str(environment_id))
    if status:
        query = query.where(Release.status == status)
    return page_rows(
        db,
        query.order_by(Release.created_at.desc(), Release.id.desc()),
        page,
        size,
        ReleaseView.model_validate,
    )


def run_lineage(db, ctx, identifier):
    run = _load_pipeline_run(db, ctx, identifier)
    decision, waiver = decisions(db, ctx, run)
    evaluation = (
        db.scalar(
            scoped(ctx, EvalRun).where(
                EvalRun.pipeline_run_id == run.id, EvalRun.id == decision.eval_run_id
            )
        )
        if decision and decision.eval_run_id
        else None
    )
    version = (
        one(
            db,
            scoped(ctx, EvalDatasetVersion).where(
                EvalDatasetVersion.id == evaluation.dataset_version_id
            ),
        )
        if evaluation
        else None
    )
    source_snapshot = (
        SourceSnapshotView.model_validate(
            load_snapshot(db, ctx, run.project_id, run.source_snapshot_id)
        )
        if run.source_snapshot_id
        else None
    )
    return dict(
        pipeline_run=RunView.model_validate(run),
        source_snapshot=source_snapshot,
        gate_decision=DecisionView.model_validate(decision) if decision else None,
        gate_waiver=WaiverView.model_validate(waiver) if waiver else None,
        eval_run=serialize_eval_run(evaluation, run.eval_plan_json) if evaluation else None,
        dataset_version=record(version) if version else None,
    )


def lineage(db, ctx, identifier, secrets=None):
    row = release(db, ctx, identifier)
    return dict(
        release=ReleaseView.model_validate(row),
        environment=environment_view(
            db, ctx, environment(db, ctx, row.environment_id), secrets
        ),
        **run_lineage(db, ctx, row.pipeline_run_id),
    )


def forward_lineage(db, ctx, identifier):
    history = db.scalars(
        scoped(ctx, Release)
        .where(Release.pipeline_run_id == identifier)
        .order_by(Release.created_at, Release.id)
    )
    return dict(
        **run_lineage(db, ctx, identifier),
        releases=[ReleaseView.model_validate(r) for r in history],
    )
