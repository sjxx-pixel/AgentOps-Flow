import hashlib
import logging
from datetime import timedelta
from sqlalchemy import select

from sqlalchemy.orm.exc import StaleDataError

from app.adapters.ci import CIUnavailable, DispatchRejected, JenkinsAdapter
from app.adapters.deploy import ComposeReleaseSpec
from app.adapters.deploy.compose_guard import validate_repo_compose
from app.adapters.deploy.provenance import canonical_compose_options
from app.adapters.protocols import ExecutionRef, RepoRef
from app.core.db import scoped
from app.core.errors import ServiceError
from app.core.context import Principal
from app.core.redaction import Redactor
from app.core.security_guards import controller_identity
from app.domains.audit import append
from app.domains.evaluations.runs import clean
from app.domains.projects import (
    SNAPSHOT_BRANCH,
    issue_grant,
    read_snapshot_file,
    require_git_binding,
    resolve_snapshot_artifact_ref,
    revoke_grants_for_target,
)
from app.domains.workspaces.governance import redactor_for
from app.domains.workspaces.membership import resolve
from app.models import DeploymentEnvironment, PipelineRun, Project, Release, User, Workspace
from app.models.base import new_id, utcnow
from .environments import check_owner, environment, set_owner
from .releases import (
    artifact_ref_for,
    authorization_snapshot_digest,
    environment_config_digest,
    image_manifest,
    prepare_rollback,
    recheck_delivery_gate,
    release,
    resolve_compose_digest,
    resolve_effective_automation_policy,
)
from .state_machine import transition

logger = logging.getLogger(__name__)


def fail(db, ctx, env, row, reason, *, unsubmitted: bool = False):
    transition(row, "FAILED")
    if unsubmitted:
        row.submitted_at = None
    row.health_check_json = {**(row.health_check_json or {}), "recovery": reason}
    rollback_subject_id = None
    if row.is_rollback:
        subject = release(db, ctx, row.rollback_of_release_id)
        rollback_subject_id = subject.id
        if unsubmitted and subject.status == "ROLLING_BACK":
            # Rollback definitively failed before target mutation: preserve subject's operational state (F12).
            restored = (
                "HEALTHY"
                if env.current_healthy_release_id == subject.id
                else "DEGRADED"
            )
            transition(subject, restored)
        else:
            transition(subject, "FAILED")
            subject.health_check_json = {"recovery": reason, "rollback_release_id": row.id}
    set_owner(env, row.id, None)
    revoke_grants_for_target(
        db, ctx, target_kind="RELEASE", target_id=row.id, reason="release_failed"
    )
    append(
        db,
        ctx,
        "release.failed",
        "release",
        row.id,
        {
            "reason": reason,
            "environment_id": env.id,
            "unsubmitted": unsubmitted,
            "rollback_of_release_id": rollback_subject_id,
        },
    )


def settle(db, ctx, env, row, observation, *, redactor=None):
    if observation.status in {"QUEUED", "RUNNING"}:
        return
    if observation.status == "VERIFYING_HEALTH":
        if row.status == "DEPLOYING":
            transition(row, "VERIFYING_HEALTH")
        return
    if observation.status == "FAILED" and row.status == "DEPLOYING":
        fail(db, ctx, env, row, "Deployment failed before target mutation", unsubmitted=True)
        return
    if observation.status not in {"HEALTHY", "DEGRADED", "FAILED"}:
        raise CIUnavailable("Unknown deployment observation")
    smoke = clean(observation.smoke, redactor) if redactor is not None else observation.smoke
    health = clean(observation.health, redactor) if redactor is not None else observation.health
    row.health_check_json = {"smoke": smoke, "health": health}
    if row.status == "DEPLOYING":
        transition(row, "VERIFYING_HEALTH")
    if observation.status == "HEALTHY":
        transition(row, "HEALTHY")
        env.current_healthy_release_id = row.id
        if row.is_rollback:
            transition(release(db, ctx, row.rollback_of_release_id), "ROLLED_BACK")
        set_owner(env, row.id, None)
        revoke_grants_for_target(
            db, ctx, target_kind="RELEASE", target_id=row.id, reason="release_healthy"
        )
        return
    transition(row, "DEGRADED")
    revoke_grants_for_target(
        db, ctx, target_kind="RELEASE", target_id=row.id, reason="release_degraded"
    )
    if row.is_rollback:
        fail(db, ctx, env, row, "Rollback verification failed; inspect target")
        return
    try:
        prepare_rollback(db, ctx, env, row, automatic=True)
    except ServiceError as exc:
        fail(db, ctx, env, row, f"{exc.code}: inspect target before recovery")


def _validate_pre_dispatch_state(db, ctx, row, env, run, project):
    if project.status == "ARCHIVED":
        raise ServiceError(409, "CONFLICT", "Project is archived")
    if row.deploy_mode != env.deploy_mode:
        raise ServiceError(
            409, "AUTHORIZATION_DRIFT", "Environment deployment mode drifted before dispatch"
        )
    if row.commit_sha != run.commit_sha:
        raise ServiceError(
            409, "AUTHORIZATION_DRIFT", "Pinned commit SHA drifted before dispatch"
        )
    decision, waiver = recheck_delivery_gate(
        db, ctx, run, env, expected_artifact_digest=row.image_digest
    )
    if not row.environment_config_sha256 or not row.authorization_snapshot_sha256:
        raise ServiceError(
            409, "AUTHORIZATION_DRIFT", "Release lacks immutable authorization snapshots"
        )
    if environment_config_digest(env, db=db, ctx=ctx) != row.environment_config_sha256:
        raise ServiceError(
            409, "AUTHORIZATION_DRIFT", "Environment configuration drifted before dispatch"
        )
    if row.automation_policy_sha256:
        current_auto, _, _ = resolve_effective_automation_policy(db, ctx, project, env=env)
        if current_auto != row.automation_policy_sha256:
            raise ServiceError(
                409, "AUTHORIZATION_DRIFT", "Project automation policy drifted before dispatch"
            )
    current_auth = authorization_snapshot_digest(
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
    if current_auth != row.authorization_snapshot_sha256:
        raise ServiceError(
            409, "AUTHORIZATION_DRIFT", "Release authorization drifted before dispatch"
        )


def _verify_compose_outside_tx(state, ctx, pre_check) -> tuple[str | None, str | None, bool]:
    """Verify Compose content from Git or SourceSnapshot outside any DB tx.

    Returns (external_error, expected_compose_sha, transient_retry).
    """
    kind = pre_check[0]
    (
        _,
        source_obj,
        snap_id,
        commit_sha,
        compose_file,
        entry_service,
        prefixes,
        protection,
        pinned_digest,
        pinned_compose_sha,
        image_overrides,
    ) = pre_check
    compose_bytes = None
    if kind == "SNAPSHOT_COMPOSE":
        artifact_store = getattr(state, "artifacts", None)
        try:
            compose_bytes = (
                read_snapshot_file(artifact_store, ctx, source_obj, compose_file)
                if artifact_store is not None
                else None
            )
        except ServiceError as exc:
            if exc.status >= 500:
                return None, None, True
            return exc.code, None, False
    else:
        git = getattr(state, "git", None)
        if git is not None:
            try:
                compose_bytes = git.read_file(ctx, source_obj, commit_sha, compose_file)
            except ServiceError as exc:
                if exc.status >= 500:
                    return None, None, True
                return exc.code, None, False
    if compose_bytes is None:
        if pinned_compose_sha is not None or protection == "PROTECTED":
            return "AUTHORIZATION_DRIFT", None, False
        return None, None, False
    try:
        validate_repo_compose(
            compose_bytes.decode("utf-8"),
            entry_service,
            prefixes,
            require_digest_locked=(protection == "PROTECTED"),
            image_overrides=image_overrides or None,
        )
    except (UnicodeDecodeError, ValueError):
        return "AUTHORIZATION_DRIFT", None, False
    actual_compose_sha = hashlib.sha256(compose_bytes).hexdigest()
    expected_digest, expected_compose_sha = resolve_compose_digest(
        commit_sha,
        compose_file,
        entry_service,
        compose_bytes,
        source_snapshot_id=snap_id,
    )
    if (
        (pinned_compose_sha and actual_compose_sha != pinned_compose_sha)
        or expected_digest != pinned_digest
    ):
        return "AUTHORIZATION_DRIFT", None, False
    return None, expected_compose_sha, False


def _resolve_pre_deploy_migration(row, env) -> dict | None:
    if row.is_rollback:
        return None
    policy = getattr(env, "persistence_policy_json", None)
    if not isinstance(policy, dict):
        return None
    mig = policy.get("pre_deploy_migration")
    if isinstance(mig, dict) and mig.get("enabled"):
        return dict(mig)
    return None


def _build_release_spec(
    db, ctx, row, env, run, project, *, first: bool, expected_compose_sha: str | None
) -> ComposeReleaseSpec:
    pre_mig = _resolve_pre_deploy_migration(row, env)
    compose_opts = canonical_compose_options(getattr(env, "compose_options_json", None))
    if run.source_snapshot_id is not None:
        snap_token: str | None = None
        if first:
            snap_token = issue_grant(
                db,
                ctx,
                project_id=row.project_id,
                snapshot_id=run.source_snapshot_id,
                target_kind="RELEASE",
                target_id=row.id,
            ).token
        return ComposeReleaseSpec(
            row.id,
            env.id,
            row.rollback_target_release_id,
            row.image_digest,
            row.image_tag,
            env.compose_project_name,
            row.commit_sha,
            deploy_mode=env.deploy_mode,
            target_type=env.target_type,
            compose_file=env.compose_file,
            entry_service=env.entry_service,
            container_port=env.container_port,
            probe_mode=env.probe_mode,
            health_path=env.health_path,
            ready_path=env.ready_path,
            project_id=row.project_id,
            repository_url="",
            branch=SNAPSHOT_BRANCH,
            env_credential_id=env.env_credential_id,
            allowed_bind_prefixes=tuple(env.allowed_bind_prefixes_json or ()),
            ssh_host=env.ssh_host,
            ssh_port=env.ssh_port,
            ssh_user=env.ssh_user,
            ssh_credential_id=env.ssh_credential_id,
            ssh_known_hosts=env.ssh_known_hosts,
            remote_deploy_dir=env.remote_deploy_dir,
            expected_compose_sha256=expected_compose_sha,
            no_build=(env.protection_level == "PROTECTED"),
            source_mode="SNAPSHOT",
            source_snapshot_id=run.source_snapshot_id,
            snapshot_fetch_token=snap_token,
            provider=None,
            pre_deploy_migration=pre_mig,
            compose_options=compose_opts,
        )
    git_provider, url, default_branch = require_git_binding(project)
    return ComposeReleaseSpec(
        row.id,
        env.id,
        row.rollback_target_release_id,
        row.image_digest,
        row.image_tag,
        env.compose_project_name,
        row.commit_sha,
        deploy_mode=env.deploy_mode,
        target_type=env.target_type,
        compose_file=env.compose_file,
        entry_service=env.entry_service,
        container_port=env.container_port,
        probe_mode=env.probe_mode,
        health_path=env.health_path,
        ready_path=env.ready_path,
        project_id=row.project_id,
        repository_url=url,
        branch=run.branch or default_branch,
        env_credential_id=env.env_credential_id,
        allowed_bind_prefixes=tuple(env.allowed_bind_prefixes_json or ()),
        ssh_host=env.ssh_host,
        ssh_port=env.ssh_port,
        ssh_user=env.ssh_user,
        ssh_credential_id=env.ssh_credential_id,
        ssh_known_hosts=env.ssh_known_hosts,
        remote_deploy_dir=env.remote_deploy_dir,
        expected_compose_sha256=expected_compose_sha,
        no_build=(env.protection_level == "PROTECTED"),
        source_mode="GIT",
        provider=git_provider,
        pre_deploy_migration=pre_mig,
        compose_options=compose_opts,
    )


def reconcile_release(state, ctx, identifier):
    # Phase 1: Inspect state & verify pre-dispatch authorization; extract external I/O inputs.
    pre_check = None
    initial_version: int | None = None
    verified_art_ref = None
    expected_compose_sha: str | None = None
    with state.sessions.begin() as db:
        row = release(db, ctx, identifier)
        if row.status not in {"DEPLOYING", "VERIFYING_HEALTH"}:
            return
        env = environment(db, ctx, row.environment_id)
        check_owner(env, row.id)
        run = db.scalars(scoped(ctx, PipelineRun).where(
            PipelineRun.id == row.pipeline_run_id, PipelineRun.project_id == row.project_id
        )).one()
        if run.trigger_type == "REMEDIATION":
            # Only release the mutex if no external submission could have occurred.
            metadata = row.health_check_json or {}
            if row.status == "DEPLOYING" and not {"dispatch_claimed", "execution"}.intersection(metadata):
                fail(db, ctx, env, row, "VERIFICATION_ONLY", unsubmitted=True)
            elif metadata.get("recovery") != "VERIFICATION_ONLY":
                row.health_check_json = {**metadata, "recovery": "VERIFICATION_ONLY"}
                logger.error("Verification Release %s requires operator reconciliation", row.id)
            return
        project = db.scalar(
            select(Project).where(
                Project.workspace_id == ctx.workspace_id, Project.id == row.project_id
            )
        )
        if project is None:
            return
        metadata = row.health_check_json or {}
        first = "dispatch_claimed" not in metadata
        if first and row.status == "DEPLOYING" and "execution" not in metadata:
            initial_version = row.version_no
            try:
                _validate_pre_dispatch_state(db, ctx, row, env, run, project)
                if run.source_snapshot_id is not None:
                    _, snap_art_ref = resolve_snapshot_artifact_ref(
                        db, ctx, row.project_id, run.source_snapshot_id
                    )
                    git_repo = None
                else:
                    git_provider, url, _ = require_git_binding(project)
                    git_repo = RepoRef(url, project.credential_id, provider=git_provider)
                    snap_art_ref = None
            except ServiceError as exc:
                fail(db, ctx, env, row, exc.code, unsubmitted=True)
                return
            if env.deploy_mode != "REPO_COMPOSE":
                art = image_manifest(db, ctx, run, row.image_tag, row.image_digest)
                if art is None:
                    fail(db, ctx, env, row, "IMAGE_UNVERIFIED", unsubmitted=True)
                    return
                pre_check = (
                    "OCI",
                    artifact_ref_for(art),
                    row.commit_sha,
                    row.image_tag,
                    row.image_digest,
                )
            elif run.source_snapshot_id is not None:
                pre_check = (
                    "SNAPSHOT_COMPOSE",
                    snap_art_ref,
                    run.source_snapshot_id,
                    row.commit_sha,
                    env.compose_file,
                    env.entry_service,
                    list(env.allowed_bind_prefixes_json or []),
                    env.protection_level,
                    row.image_digest,
                    row.compose_content_sha256,
                    dict(
                        ((getattr(env, "compose_options_json", None) or {}).get("image_overrides") or {})
                    ),
                )
            else:
                pre_check = (
                    "COMPOSE",
                    git_repo,
                    None,
                    row.commit_sha,
                    env.compose_file,
                    env.entry_service,
                    list(env.allowed_bind_prefixes_json or []),
                    env.protection_level,
                    row.image_digest,
                    row.compose_content_sha256,
                    dict(
                        ((getattr(env, "compose_options_json", None) or {}).get("image_overrides") or {})
                    ),
                )

    # Phase 1b: Perform storage / Git content verification OUTSIDE any open DB transaction (F01, F13, N03).
    if pre_check is not None:
        external_error: str | None = None
        if pre_check[0] == "OCI":
            _, art_ref, commit_sha, tag, digest = pre_check
            manifests = getattr(state, "build_manifests", None)
            if manifests is None or not manifests.verify_stored(
                ctx, art_ref, commit_sha, tag, digest
            ):
                external_error = "IMAGE_UNVERIFIED"
            else:
                verified_art_ref = art_ref
        else:
            external_error, expected_compose_sha, transient_retry = (
                _verify_compose_outside_tx(state, ctx, pre_check)
            )
            if transient_retry:
                return
        if external_error is not None:
            with state.sessions.begin() as db:
                row = release(db, ctx, identifier)
                env = environment(db, ctx, row.environment_id)
                meta_now = row.health_check_json or {}
                # Discard stale verification results if another reconciler already claimed/submitted (N01).
                if (
                    row.status == "DEPLOYING"
                    and row.version_no == initial_version
                    and not {"dispatch_claimed", "execution"}.intersection(meta_now)
                    and env.locked_by_release_id == row.id
                ):
                    fail(db, ctx, env, row, external_error, unsubmitted=True)
            return

    # Phase 2: Re-check authorization & artifact row atomically, pin controller, and claim dispatch (F01, F10, F12, F20).
    provider = state.deployment_provider
    with state.sessions.begin() as db:
        row = release(db, ctx, identifier)
        if row.status not in {"DEPLOYING", "VERIFYING_HEALTH"}:
            return
        env = environment(db, ctx, row.environment_id)
        check_owner(env, row.id)
        run = db.scalars(scoped(ctx, PipelineRun).where(
            PipelineRun.id == row.pipeline_run_id, PipelineRun.project_id == row.project_id
        )).one()
        project = db.scalar(
            select(Project).where(
                Project.workspace_id == ctx.workspace_id, Project.id == row.project_id
            )
        )
        if project is None:
            return
        metadata = row.health_check_json or {}
        first = "dispatch_claimed" not in metadata
        if first and row.status == "DEPLOYING" and "execution" not in metadata:
            if initial_version is not None and row.version_no != initial_version:
                return
            try:
                _validate_pre_dispatch_state(db, ctx, row, env, run, project)
                if env.deploy_mode != "REPO_COMPOSE":
                    art_now = image_manifest(db, ctx, run, row.image_tag, row.image_digest)
                    if (
                        art_now is None
                        or verified_art_ref is None
                        or (
                            art_now.workspace_id,
                            art_now.content_sha256,
                            art_now.size_bytes,
                            art_now.storage_key,
                        )
                        != (
                            verified_art_ref.workspace_id,
                            verified_art_ref.sha256,
                            verified_art_ref.size_bytes,
                            verified_art_ref.storage_key,
                        )
                    ):
                        raise ServiceError(
                            409, "IMAGE_UNVERIFIED", "Pinned image manifest disappeared before dispatch"
                        )
            except ServiceError as exc:
                fail(db, ctx, env, row, exc.code, unsubmitted=True)
                return
            settings = (
                db.scalar(
                    select(Workspace.jenkins_settings_json).where(
                        Workspace.id == ctx.workspace_id
                    )
                )
                or {}
            )
            jenkins_url = settings.get("url")
            if isinstance(provider, JenkinsAdapter) and not jenkins_url:
                raise CIUnavailable("Jenkins controller unconfigured for deployment dispatch")
            if jenkins_url:
                row.controller_identity_sha256 = controller_identity(jenkins_url)
            row.submitted_at = utcnow()
            row.health_check_json = {"dispatch_claimed": True}
        if env.locked_until <= utcnow() + timedelta(seconds=40):
            set_owner(env, row.id, row.id)
        try:
            spec = _build_release_spec(
                db,
                ctx,
                row,
                env,
                run,
                project,
                first=first,
                expected_compose_sha=expected_compose_sha,
            )
        except ServiceError as exc:
            if first:
                fail(db, ctx, env, row, exc.code, unsubmitted=True)
                return
            raise
        token = row.client_run_token
        ctrl_id = row.controller_identity_sha256
        stored = metadata.get("execution")
    if not first and isinstance(provider, JenkinsAdapter) and not ctrl_id:
        with state.sessions.begin() as db:
            row = release(db, ctx, identifier)
            env = environment(db, ctx, row.environment_id)
            meta_now = row.health_check_json or {}
            if meta_now.get("recovery") != "UNRESOLVED_LEGACY_CONTROLLER":
                row.health_check_json = {
                    **meta_now,
                    "recovery": "UNRESOLVED_LEGACY_CONTROLLER",
                }
                append(
                    db,
                    ctx,
                    "release.legacy_controller_quarantined",
                    "release",
                    row.id,
                    {
                        "environment_id": env.id,
                        "had_execution": bool(stored),
                    },
                )
                logger.error(
                    "Legacy claimed Release %s lacks controller_identity_sha256; requires admin recovery",
                    row.id,
                )
        return
    if stored:
        ref = ExecutionRef(
            client_run_token=token,
            controller_identity_sha256=ctrl_id,
            **stored,
        )
        observation = provider.observe(ctx, ref)
        redactor = (
            redactor_for(state, ctx)
            if hasattr(state, "secrets") and hasattr(state, "artifacts")
            else None
        )
        with state.sessions.begin() as db:
            row = release(db, ctx, identifier)
            env = environment(db, ctx, row.environment_id)
            if env.locked_by_release_id == row.id:
                settle(db, ctx, env, row, observation, redactor=redactor)
        return
    if first:
        try:
            ref = provider.start(ctx, spec, token)
        except DispatchRejected as exc:
            redactor = (
                redactor_for(state, ctx)
                if hasattr(state, "secrets") and hasattr(state, "artifacts")
                else None
            )
            raw_reason = str(exc).strip()
            if raw_reason:
                safe_reason = (
                    redactor.redact(raw_reason)
                    if redactor is not None
                    else Redactor().redact(raw_reason)
                )[:256]
            else:
                safe_reason = "Submission rejected before deployment"
            with state.sessions.begin() as db:
                row = release(db, ctx, identifier)
                env = environment(db, ctx, row.environment_id)
                check_owner(env, row.id)
                fail(
                    db,
                    ctx,
                    env,
                    row,
                    safe_reason,
                    unsubmitted=True,
                )
            return
    else:
        found = provider.find(ctx, token)
        if found.status != "FOUND" or not found.ref:
            return  # Absence from a bounded history is insufficient proof of quiescence.
        ref = found.ref
    if ref.client_run_token != token:
        raise CIUnavailable("Execution token mismatch")
    with state.sessions.begin() as db:
        row = release(db, ctx, identifier)
        env = environment(db, ctx, row.environment_id)
        check_owner(env, row.id)
        if ref.controller_identity_sha256 and not row.controller_identity_sha256:
            row.controller_identity_sha256 = ref.controller_identity_sha256
        row.health_check_json = {
            "dispatch_claimed": True,
            "execution": {
                "controller_id": ref.controller_id,
                "queue_id": ref.queue_id,
                "build_number": ref.build_number,
            },
        }


def reconcile_releases(state, ctx):
    with state.sessions() as db:
        ids = db.scalars(
            scoped(ctx, Release)
            .where(Release.status.in_(("DEPLOYING", "VERIFYING_HEALTH")))
            .with_only_columns(Release.id)
        ).all()
    for identifier in ids:
        try:
            reconcile_release(state, ctx, identifier)
        except (CIUnavailable, StaleDataError):
            continue
        except Exception:
            logger.exception(
                "Deployment reconciliation interrupted for release %s", identifier
            )


def renew_leases(state):
    """Keep owner heartbeats independent of latency in either execution plane."""
    with state.sessions() as db:
        actors = db.execute(
            select(User.workspace_id, User.id).where(
                User.subject == "system-reconciler",
                User.identity_provider == "machine",
                User.enabled.is_(True),
            )
        ).all()
    for workspace_id, actor_id in actors:
        with state.sessions() as db:
            ctx = resolve(
                db,
                workspace_id,
                Principal(actor_id, workspace_id, machine=True),
                new_id(),
            )
            if ctx.role == "viewer":
                continue
            owners = db.execute(
                select(
                    DeploymentEnvironment.id, DeploymentEnvironment.locked_by_release_id
                ).where(
                    DeploymentEnvironment.workspace_id == ctx.workspace_id,
                    DeploymentEnvironment.locked_by_release_id.is_not(None),
                )
            ).all()
        for identifier, owner in owners:
            try:
                with state.sessions.begin() as db:
                    env = environment(db, ctx, identifier)
                    if env.locked_by_release_id == owner:
                        set_owner(env, owner, owner)
            except StaleDataError:
                continue
