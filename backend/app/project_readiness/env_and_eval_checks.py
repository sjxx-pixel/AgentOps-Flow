"""CD environment/secret verification, AI eval/repair checks, and next-step synthesis."""

from __future__ import annotations

from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.context import AccessContext
from app.core.db import scoped
from app.domains.deployments.environments import environment_view
from app.models import (
    Credential,
    DeploymentEnvironment,
    EvalDataset,
    EvalDatasetVersion,
    PipelineBlueprint,
    Project,
    ProjectContextNote,
)
from .ci_cd_checks import _check_compose_env_files
from .models_and_scan import (
    MissingSensitiveItem,
    ReadinessActionGroups,
    ReadinessCheckItem,
    ReadinessTarget,
    _RepoSnapshot,
    _extract_required_env_keys,
)
from .templates import (
    _inspect_eval_stage_engines,
    _inspect_model_profiles,
)

def _check_cd_environment_and_secrets(
    *,
    db: Session,
    ctx: AccessContext,
    state: Any,
    project: Project,
    target: ReadinessTarget,
    repo: _RepoSnapshot,
    selected_env: DeploymentEnvironment | None,
    checks: list[ReadinessCheckItem],
    sensitive: list[MissingSensitiveItem],
) -> None:
    is_local_only = repo.status == "LOCAL_ONLY"
    deploy_path = f"/projects/{project.id}/deployments"
    deploy_console_path = None if is_local_only else deploy_path
    desired_type = "REMOTE_SSH_COMPOSE" if target == "cd_remote_ssh" else "LOCAL_COMPOSE"
    required_keys, optional_keys = _extract_required_env_keys(
        repo.compose_text, repo.dotenv_example_text
    )

    if selected_env is None or selected_env.target_type != desired_type:
        if target == "cd_remote_ssh":
            inst = (
                "Capture a Local Source Snapshot (or attach a Git repository) first, add an 'ssh' private key "
                "credential in Settings (/settings), then create a REMOTE_SSH_COMPOSE environment in Deployments "
                "with ssh_host, ssh_user, remote_deploy_dir, and ssh_known_hosts."
                if is_local_only
                else f"First add an 'ssh' private key credential in Settings (/settings), then create a "
                f"REMOTE_SSH_COMPOSE environment in Deployments ({deploy_path}) with ssh_host, ssh_user, "
                f"remote_deploy_dir, and ssh_known_hosts."
            )
            checks.append(
                ReadinessCheckItem(
                    id="deployment_environment",
                    category="cd",
                    title="Remote SSH Deployment Environment",
                    status="BLOCKED",
                    action_owner="USER_INPUT_IN_CHAT",
                    summary="No REMOTE_SSH_COMPOSE environment configured. Confirm target server IP/host, SSH user, and remote_deploy_dir, then bind SSH credentials in the console.",
                    details={"required_target_type": desired_type},
                    console_path=deploy_console_path,
                    console_action=inst,
                )
            )
            sensitive.append(
                MissingSensitiveItem(
                    id="ssh_target_config",
                    kind="ssh",
                    title="Remote Server SSH Private Key & known_hosts",
                    console_path="/settings",
                    instruction=inst,
                )
            )
        else:
            inst = (
                "Capture a Local Source Snapshot (or attach a Git repository) first, then open Deployments and "
                "create a LOCAL_COMPOSE environment (REPO_COMPOSE mode) specifying entry_service and container_port."
                if is_local_only
                else f"Open Deployments ({deploy_path}) and create a LOCAL_COMPOSE environment (REPO_COMPOSE mode) specifying entry_service and container_port."
            )
            checks.append(
                ReadinessCheckItem(
                    id="deployment_environment",
                    category="cd",
                    title="Local Compose Deployment Environment",
                    status="BLOCKED",
                    action_owner="USER_ACTION_IN_UI",
                    summary="No LOCAL_COMPOSE deployment environment exists yet for this project.",
                    details={"required_target_type": desired_type},
                    console_path=deploy_console_path,
                    console_action=inst,
                )
            )
        _check_compose_env_files(
            repo=repo,
            selected_env=None,
            configured_keys=set(),
            deploy_console_path=deploy_console_path,
            deploy_path=deploy_path,
            checks=checks,
        )
        if required_keys:
            env_inst = (
                f"After creating the environment at {deploy_path}, fill Encrypted Environment Variables "
                f"(env_bundle) for keys: {', '.join(required_keys)}."
            )
            checks.append(
                ReadinessCheckItem(
                    id="env_bundle_keys",
                    category="security",
                    title="Runtime Environment Secrets (env_bundle)",
                    status="BLOCKED",
                    action_owner="USER_ACTION_IN_UI",
                    sensitive=True,
                    summary=f"Repository requires {len(required_keys)} runtime variable(s) not yet configured in any deployment environment: {', '.join(required_keys)}.",
                    details={
                        "missing_env_keys": required_keys,
                        "optional_defaulted_keys": optional_keys,
                        "configured_env_keys": [],
                    },
                    console_path=deploy_console_path,
                    console_action=env_inst,
                )
            )
            sensitive.append(
                MissingSensitiveItem(
                    id="env_bundle_keys",
                    kind="env_bundle",
                    title="Runtime Environment Secrets",
                    missing_keys=required_keys,
                    console_path=deploy_path,
                    instruction=env_inst,
                )
            )
        return

    # Matching environment exists — inspect env_bundle key names ONLY (never secret values)
    env_view = environment_view(db, ctx, selected_env, state.secrets)
    configured_keys = set(env_view.env_keys)
    _check_compose_env_files(
        repo=repo,
        selected_env=selected_env,
        configured_keys=configured_keys,
        deploy_console_path=deploy_console_path,
        deploy_path=deploy_path,
        checks=checks,
    )
    missing_keys = [k for k in required_keys if k not in configured_keys]
    checks.append(
        ReadinessCheckItem(
            id="deployment_environment",
            category="cd",
            title="Deployment Environment",
            status="PASS",
            summary=f"Environment '{selected_env.name}' ({selected_env.deploy_mode} / {selected_env.target_type}) is configured.",
            details={
                "environment_id": selected_env.id,
                "name": selected_env.name,
                "entry_service": selected_env.entry_service,
                "container_port": selected_env.container_port,
            },
        )
    )

    if missing_keys:
        env_inst = (
            f"Open Deployments ({deploy_path}) -> edit environment '{selected_env.name}' -> "
            f"Encrypted Environment Variables (env_bundle) and provide values for: {', '.join(missing_keys)}."
        )
        checks.append(
            ReadinessCheckItem(
                id="env_bundle_keys",
                category="security",
                title="Runtime Environment Secrets (env_bundle)",
                status="BLOCKED",
                action_owner="USER_ACTION_IN_UI",
                sensitive=True,
                summary=f"Environment '{selected_env.name}' is missing {len(missing_keys)} required variable key(s): {', '.join(missing_keys)}.",
                details={
                    "missing_env_keys": missing_keys,
                    "optional_defaulted_keys": optional_keys,
                    "configured_env_keys": sorted(configured_keys),
                },
                console_path=deploy_console_path,
                console_action=env_inst,
            )
        )
        sensitive.append(
            MissingSensitiveItem(
                id="env_bundle_keys",
                kind="env_bundle",
                title=f"Missing env_bundle Keys in '{selected_env.name}'",
                missing_keys=missing_keys,
                console_path=deploy_path,
                instruction=env_inst,
            )
        )
    else:
        checks.append(
            ReadinessCheckItem(
                id="env_bundle_keys",
                category="security",
                title="Runtime Environment Secrets (env_bundle)",
                status="PASS",
                summary=(
                    f"All {len(required_keys)} required variable key(s) are present in '{selected_env.name}'."
                    if required_keys
                    else "No missing required runtime environment variables detected."
                ),
                details={
                    "missing_env_keys": [],
                    "optional_defaulted_keys": optional_keys,
                    "configured_env_keys": sorted(configured_keys),
                },
            )
        )

    if target == "cd_remote_ssh":
        ssh_cred_ok = bool(
            selected_env.ssh_credential_id
            and db.scalar(
                select(Credential.id).where(
                    Credential.workspace_id == ctx.workspace_id,
                    Credential.id == selected_env.ssh_credential_id,
                    Credential.kind == "ssh",
                )
            )
        )
        ssh_ok = bool(
            selected_env.ssh_host
            and selected_env.ssh_user
            and selected_env.ssh_known_hosts
            and selected_env.remote_deploy_dir
            and ssh_cred_ok
        )
        if ssh_ok:
            checks.append(
                ReadinessCheckItem(
                    id="ssh_target_config",
                    category="security",
                    title="Remote SSH Credentials & Target",
                    status="PASS",
                    summary=f"SSH target '{selected_env.ssh_user}@{selected_env.ssh_host}' has credential and known_hosts configured.",
                )
            )
        else:
            inst = (
                f"Ensure an 'ssh' credential exists in Settings (/settings) and bind ssh_credential_id, "
                f"ssh_known_hosts, ssh_host, ssh_user, and remote_deploy_dir on '{selected_env.name}' ({deploy_path})."
            )
            checks.append(
                ReadinessCheckItem(
                    id="ssh_target_config",
                    category="security",
                    title="Remote SSH Credentials & Target",
                    status="BLOCKED",
                    action_owner="USER_ACTION_IN_UI",
                    sensitive=True,
                    summary=f"Environment '{selected_env.name}' is missing required SSH credential, known_hosts, or target directory.",
                    console_path="/settings",
                    console_action=inst,
                )
            )
            sensitive.append(
                MissingSensitiveItem(
                    id="ssh_target_config",
                    kind="ssh",
                    title=f"SSH Key & known_hosts for '{selected_env.name}'",
                    console_path="/settings",
                    instruction=inst,
                )
            )


def _check_eval_and_repair(
    *,
    db: Session,
    ctx: AccessContext,
    project: Project,
    repo: _RepoSnapshot,
    blueprints: list[PipelineBlueprint],
    model_settings: dict[str, Any],
    enable_eval: bool,
    enable_repair: bool,
    checks: list[ReadinessCheckItem],
    sensitive: list[MissingSensitiveItem],
) -> None:
    is_local_only = repo.status == "LOCAL_ONLY"
    if enable_eval:
        has_io = (
            db.scalar(
                scoped(ctx, ProjectContextNote)
                .where(
                    ProjectContextNote.project_id == project.id,
                    ProjectContextNote.kind == "IO_CONTRACT",
                    ProjectContextNote.review_status == "APPROVED",
                )
                .limit(1)
            )
            is not None
        )
        checks.append(
            ReadinessCheckItem(
                id="eval_io_contract",
                category="eval",
                title="Approved SUT IO_CONTRACT",
                status="PASS" if has_io else "WARNING",
                action_owner="NONE" if has_io else "USER_ACTION_IN_UI",
                summary=(
                    "Approved IO_CONTRACT note is ready for Test Agent / evaluation."
                    if has_io
                    else "No approved IO_CONTRACT note yet. Add and approve one in Project Context to enable structured Test Agent probing."
                ),
                console_path=f"/projects/{project.id}",
                console_action=f"Open Project Overview ({f'/projects/{project.id}'}) -> Project Context -> add & approve an IO_CONTRACT note.",
            )
        )

        datasets = list(
            db.scalars(
                scoped(ctx, EvalDataset).where(EvalDataset.project_id == project.id)
            ).all()
        )
        dataset_ids = [d.id for d in datasets]
        has_version = bool(
            dataset_ids
            and db.scalar(
                scoped(ctx, EvalDatasetVersion)
                .where(EvalDatasetVersion.dataset_id.in_(dataset_ids))
                .limit(1)
            )
            is not None
        )
        checks.append(
            ReadinessCheckItem(
                id="eval_dataset",
                category="eval",
                title="Published Evaluation Dataset Version",
                status="PASS" if has_version else "BLOCKED",
                action_owner="NONE" if has_version else "USER_ACTION_IN_UI",
                summary=(
                    "At least one published immutable Dataset Version is ready."
                    if has_version
                    else "No published Dataset Version found. Import a dataset or approve agent-proposed DRAFT candidates in Datasets (/datasets)."
                ),
                console_path="/datasets",
                console_action="Open Datasets (/datasets) -> create a dataset and publish an approved Dataset Version.",
            )
        )

        eval_stage_params: dict[str, Any] | None = None
        if blueprints:
            stages = (blueprints[0].stage_config_json or {}).get("stages") or []
            for s in stages:
                if isinstance(s, dict) and s.get("key") == "eval" and s.get("enabled"):
                    params = s.get("parameters")
                    eval_stage_params = params if isinstance(params, dict) else {}
                    break
        eval_stage_enabled = eval_stage_params is not None
        engine_providers, engine_versions, uses_script, engines_require_llm, required_profile_ids = (
            _inspect_eval_stage_engines(eval_stage_params)
        )
        engine_summary = (
            f"Latest Pipeline Blueprint has the 'eval' stage enabled (engines: {', '.join(engine_providers)})."
            if eval_stage_enabled and engine_providers
            else (
                "Latest Pipeline Blueprint has the 'eval' stage enabled."
                if eval_stage_enabled
                else "Enable and configure the 'eval' stage in Pipeline Blueprint before running AI evaluation gates."
            )
        )
        checks.append(
            ReadinessCheckItem(
                id="eval_blueprint_stage",
                category="eval",
                title="Pipeline Eval Stage Binding",
                status="PASS" if eval_stage_enabled else "BLOCKED",
                action_owner="NONE" if eval_stage_enabled else "USER_ACTION_IN_UI",
                summary=engine_summary,
                console_path=None if is_local_only else f"/projects/{project.id}/pipeline",
                console_action=(
                    "Capture a Local Source Snapshot (or attach a Git repository) first, "
                    "then enable the 'eval' stage in Pipeline Blueprint."
                    if is_local_only
                    else f"Open Pipeline ({f'/projects/{project.id}/pipeline'}) -> enable the 'eval' stage and bind a Dataset Version."
                ),
                details=(
                    {"engines": engine_providers, "engine_versions": engine_versions}
                    if eval_stage_enabled and engine_providers
                    else {}
                ),
            )
        )

        any_external_dataset = any(bool(d.allow_external_llm) for d in datasets)
        if eval_stage_enabled and not uses_script and engine_providers:
            needs_llm = engines_require_llm
        else:
            needs_llm = any_external_dataset
        if needs_llm:
            has_prof, has_cred, has_local = _inspect_model_profiles(
                db,
                ctx.workspace_id,
                model_settings,
                required_profile_ids=required_profile_ids or None,
            )
            egress_blocked = (
                eval_stage_enabled
                and engines_require_llm
                and bool(datasets)
                and not any_external_dataset
                and not has_local
            )
            if has_prof and has_cred and not egress_blocked:
                checks.append(
                    ReadinessCheckItem(
                        id="eval_llm_credential",
                        category="security",
                        title="Evaluation LLM Profile & API Key",
                        status="PASS",
                        summary="Workspace LLM model profile and credential are configured.",
                    )
                )
            elif egress_blocked:
                inst = (
                    "Configure a local model profile (is_local=true) in Settings -> Models (/settings) "
                    "or enable allow_external_llm on the target dataset for LLM-backed eval engines."
                )
                checks.append(
                    ReadinessCheckItem(
                        id="eval_llm_credential",
                        category="security",
                        title="Evaluation LLM Profile & API Key",
                        status="BLOCKED",
                        action_owner="USER_ACTION_IN_UI",
                        sensitive=True,
                        summary=(
                            "Configured eval engines require an LLM, but datasets forbid external LLM egress "
                            "and no local model profile is configured."
                        ),
                        console_path="/settings",
                        console_action=inst,
                    )
                )
                sensitive.append(
                    MissingSensitiveItem(
                        id="eval_llm_credential",
                        kind="llm",
                        title="Local LLM Profile or External Egress Approval",
                        console_path="/settings",
                        instruction=inst,
                    )
                )
            else:
                inst = "Go to Settings -> Credentials (/settings) to add an 'llm' (or 'model') API key, then bind it in Settings -> Models."
                checks.append(
                    ReadinessCheckItem(
                        id="eval_llm_credential",
                        category="security",
                        title="Evaluation LLM Profile & API Key",
                        status="BLOCKED",
                        action_owner="USER_ACTION_IN_UI",
                        sensitive=True,
                        summary="Evaluation requires an active LLM model profile and valid 'llm'/'model' credential.",
                        console_path="/settings",
                        console_action=inst,
                    )
                )
                sensitive.append(
                    MissingSensitiveItem(
                        id="eval_llm_credential",
                        kind="llm",
                        title="LLM Model API Key",
                        console_path="/settings",
                        instruction=inst,
                    )
                )

    if enable_repair:
        checks.append(
            ReadinessCheckItem(
                id="repair_guardrails",
                category="repair",
                title="Bounded Repair Agent Guardrails",
                status="PASS",
                summary=(
                    "Repair mode enabled with mandatory ADR-0014/ADR-0016 boundaries: max 1 bounded repair "
                    "pass per failure, human diff/proposal review required, and strict ban on mutating frozen "
                    "datasets, Playbooks, rubrics, QualityGatePolicy, waivers, or release approvals."
                ),
                details={
                    "max_autonomous_passes_per_failure": 1,
                    "human_review_required": True,
                    "forbidden_mutations": [
                        "eval_datasets",
                        "playbooks",
                        "rubrics",
                        "quality_gate_policy",
                        "gate_waivers",
                        "release_approvals",
                    ],
                },
            )
        )


def _build_next_steps(
    *,
    action_groups: ReadinessActionGroups,
    target: ReadinessTarget,
    project_id: str,
    source_kind: Literal["LOCAL_ONLY", "GIT_BOUND"] = "GIT_BOUND",
) -> list[str]:
    steps: list[str] = []
    if action_groups.user_input_in_chat:
        steps.append(
            "Confirm missing non-sensitive parameters in chat: "
            + ", ".join(c.title for c in action_groups.user_input_in_chat)
            + "."
        )
    if action_groups.agent_auto_fix:
        prefix = (
            "Apply local project fixes and capture a fresh Source Snapshot: "
            if source_kind == "LOCAL_ONLY"
            else "Apply local repository fixes and review git diff: "
        )
        steps.append(
            prefix
            + ", ".join(c.title for c in action_groups.agent_auto_fix)
            + "."
        )
    if action_groups.user_action_in_ui:
        steps.append(
            "Complete console/sensitive setup items (never paste secrets in chat): "
            + ", ".join(c.title for c in action_groups.user_action_in_ui)
            + "."
        )
    if not steps:
        steps.append(
            "All checks passed. Trigger a pipeline run via trigger_pipeline_run and inspect get_run_summary."
        )
    elif target != "ci_only":
        steps.append(
            f"After re-checking readiness and passing CI, perform human-confirmed first release at /projects/{project_id}/deployments."
        )
    return steps

