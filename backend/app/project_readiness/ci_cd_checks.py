"""CI basics, Compose DooD/env_file/.dockerignore packaging, and CD state persistence checks."""

from __future__ import annotations

from collections.abc import Mapping
import os
from pathlib import PurePosixPath
import re
from typing import Any, Literal


from app.adapters.deploy.compose_guard import (
    find_compose_env_files,
    find_relative_bind_mounts,
    validate_repo_compose,
)
from app.core.redaction import Redactor
from app.domains.deployments.state_profile import (
    StateProfileReport,
    analyze_state_profile,
)
from app.models import (
    DeploymentEnvironment,
    PipelineBlueprint,
    Project,
)
from .models_and_scan import (
    ActionOwner,
    MissingSensitiveItem,
    ReadinessCheckItem,
    ReadinessTarget,
    _COMPOSE_VAR_RE,
    _RepoSnapshot,
    _detect_compose_entry,
    _detect_health_routes,
    _gitignore_covers_dotenv,
)

def _check_ci_basics(
    *,
    project: Project,
    repo: _RepoSnapshot,
    effective_stack: Mapping[str, Any],
    blueprints: list[PipelineBlueprint],
    jenkins_url: str | None,
    enable_repair: bool,
    checks: list[ReadinessCheckItem],
    sensitive: list[MissingSensitiveItem],
) -> None:
    proj_path = f"/projects/{project.id}"
    scanned = repo.status in ("SCANNED", "SNAPSHOT_SCANNED")
    if repo.status == "LOCAL_ONLY":
        checks.append(
            ReadinessCheckItem(
                id="git_binding",
                category="ci",
                title="Source Input (Snapshot or Git Repository)",
                status="BLOCKED",
                action_owner="USER_INPUT_IN_CHAT",
                summary="Project is LOCAL_ONLY with no Source Snapshot yet. Capture/upload a Source Snapshot for Git-less CI/CD, or attach a Git repository.",
                console_path=proj_path,
                console_action=f"Open {proj_path} -> Capture Local Snapshot / Upload Archive (.tar.gz/.zip), or Attach Git Repository.",
            )
        )
    elif repo.status == "SNAPSHOT_SCANNED":
        checks.append(
            ReadinessCheckItem(
                id="git_binding",
                category="ci",
                title="Source Input (Immutable Snapshot)",
                status="PASS",
                summary=f"Using immutable Source Snapshot {(repo.commit_sha or '')[:12]} ({len(repo.files)} bounded manifest/source files).",
                details={"source_snapshot_id": repo.source_snapshot_id},
            )
        )
    else:
        checks.append(
            ReadinessCheckItem(
                id="git_binding",
                category="ci",
                title="Git Repository Binding",
                status="PASS",
                summary=f"Git repository attached ({project.provider}, default branch '{project.default_branch}').",
            )
        )

    if repo.status == "HOST_NOT_ALLOWED":
        inst = (
            "Go to Settings -> Git & Network (/settings?section=git) to add this internal Git host/CIDR "
            "to allowed_hosts, configure ssh_known_hosts, or upload an internal Root CA PEM bundle."
        )
        checks.append(
            ReadinessCheckItem(
                id="git_access",
                category="security",
                title="Git Network Policy & Host Verification",
                status="BLOCKED",
                action_owner="USER_ACTION_IN_UI",
                sensitive=True,
                summary="Git host is blocked by Workspace Git Network Policy or missing SSH known_hosts.",
                details={"error": repo.error_summary},
                console_path="/settings?section=git",
                console_action=inst,
            )
        )
        sensitive.append(
            MissingSensitiveItem(
                id="git_network_policy",
                kind="git_network",
                title="Git Host Allowlist / SSH known_hosts",
                console_path="/settings?section=git",
                instruction=inst,
            )
        )
    elif repo.status == "AUTH_REQUIRED":
        is_ssh_url = bool((project.repository_url or "").startswith("ssh://"))
        if is_ssh_url:
            kind = "git_ssh"
        elif project.provider in ("github", "gitee", "gitlab", "gitea"):
            kind = project.provider
        else:
            kind = "git"
        inst = (
            f"Go to Settings -> Credentials (/settings?section=credentials), add a '{kind}' credential, "
            f"then bind it in Project Overview ({proj_path})."
        )
        checks.append(
            ReadinessCheckItem(
                id="git_access",
                category="security",
                title="Git Repository Access & Credential",
                status="BLOCKED",
                action_owner="USER_ACTION_IN_UI",
                sensitive=True,
                summary="Repository authentication failed or private Git credential is missing.",
                details={"required_credential_kind": kind, "error": repo.error_summary},
                console_path="/settings?section=credentials",
                console_action=inst,
            )
        )
        sensitive.append(
            MissingSensitiveItem(
                id="git_access",
                kind=kind,
                title="Private Git Repository Credential",
                console_path="/settings?section=credentials",
                instruction=inst,
            )
        )
    elif repo.status == "UNREACHABLE":
        checks.append(
            ReadinessCheckItem(
                id="git_access",
                category="ci",
                title="Source Reachability",
                status="BLOCKED",
                action_owner="USER_INPUT_IN_CHAT",
                summary=f"Could not read source revision: {repo.error_summary or 'Source provider unavailable'}.",
                console_path=proj_path,
            )
        )
    elif scanned:
        checks.append(
            ReadinessCheckItem(
                id="git_access",
                category="ci",
                title=(
                    "Source Snapshot Availability"
                    if repo.status == "SNAPSHOT_SCANNED"
                    else "Git Repository Reachability"
                ),
                status="PASS",
                summary=(
                    f"Scanned immutable snapshot {(repo.commit_sha or '')[:12]} ({len(repo.files)} bounded manifest/source files)."
                    if repo.status == "SNAPSHOT_SCANNED"
                    else f"Scanned commit {(repo.commit_sha or '')[:10]} ({len(repo.files)} bounded manifest/source files)."
                ),
            )
        )

    # Dependency manifest check
    has_dep = bool(effective_stack.get("package_managers")) or any(
        p.endswith(
            (
                "pyproject.toml",
                "package.json",
                "Pipfile",
                "setup.py",
                "setup.cfg",
                "pdm.lock",
                "bun.lock",
                "bun.lockb",
                "environment.yml",
                "environment.yaml",
                "conda.yml",
                "conda.yaml",
            )
        )
        or "requirements" in p
        for p in repo.files
    )
    if scanned or has_dep:
        checks.append(
            ReadinessCheckItem(
                id="dependency_manifest",
                category="ci",
                title="Dependency Manifest",
                status="PASS" if has_dep else "BLOCKED",
                action_owner="NONE" if has_dep else "AGENT_AUTO_FIX",
                summary=(
                    "Dependency manifest detected for reproducible CI setup."
                    if has_dep
                    else "No pyproject.toml, requirements.txt, or package.json detected."
                ),
            )
        )

    # Test entrypoint check
    has_tests = bool(effective_stack.get("test_runners")) or any(
        "/tests/" in f"/{p}" or p.startswith("tests/") or ".test." in p or "test_" in p
        for p in repo.files
    )
    if scanned or has_tests:
        checks.append(
            ReadinessCheckItem(
                id="test_entrypoint",
                category="ci",
                title="Automated Test Entrypoint",
                status="PASS" if has_tests else ("BLOCKED" if enable_repair else "WARNING"),
                action_owner="NONE" if has_tests else "AGENT_AUTO_FIX",
                summary=(
                    "Automated test runner or test suite detected."
                    if has_tests
                    else "No automated tests detected. Add at least one minimal smoke test (e.g. GET /health -> 200)."
                ),
            )
        )

    # Blueprint check
    is_local_only = repo.status == "LOCAL_ONLY"
    if blueprints:
        checks.append(
            ReadinessCheckItem(
                id="pipeline_blueprint",
                category="ci",
                title="Pipeline Blueprint",
                status="PASS",
                summary=f"Latest Pipeline Blueprint revision #{blueprints[0].revision} is configured.",
            )
        )
    else:
        bp_path = f"/projects/{project.id}/pipeline"
        checks.append(
            ReadinessCheckItem(
                id="pipeline_blueprint",
                category="ci",
                title="Pipeline Blueprint",
                status="BLOCKED",
                action_owner="USER_ACTION_IN_UI",
                summary="No Pipeline Blueprint exists yet for this project.",
                console_path=None if is_local_only else bp_path,
                console_action=(
                    "Capture a Local Source Snapshot (or upload a source archive / attach a Git repository) first, "
                    "then open Pipeline to preview and save a Pipeline Blueprint."
                    if is_local_only
                    else f"Open Pipeline ({bp_path}) -> preview and save a generated Pipeline Blueprint."
                ),
            )
        )

    # Jenkins control-plane check
    if jenkins_url:
        checks.append(
            ReadinessCheckItem(
                id="jenkins_control_plane",
                category="ci",
                title="Jenkins Execution Plane",
                status="PASS",
                summary="Workspace Jenkins controller settings are configured.",
            )
        )
    else:
        inst = "Go to Settings -> Jenkins (/settings) and configure Jenkins URL, username, and API token."
        checks.append(
            ReadinessCheckItem(
                id="jenkins_control_plane",
                category="security",
                title="Jenkins Execution Plane Settings",
                status="WARNING",
                action_owner="USER_ACTION_IN_UI",
                sensitive=True,
                summary="Workspace Jenkins URL/credentials are not configured yet.",
                console_path="/settings",
                console_action=inst,
            )
        )
        sensitive.append(
            MissingSensitiveItem(
                id="jenkins_control_plane",
                kind="jenkins",
                title="Jenkins Controller URL & API Token",
                console_path="/settings",
                instruction=inst,
            )
        )


def _check_compose_dood_bind_mounts(
    *,
    target: ReadinessTarget,
    repo: _RepoSnapshot,
    checks: list[ReadinessCheckItem],
) -> None:
    if target != "cd_local_compose" or not repo.compose_text:
        return
    rel_binds = find_relative_bind_mounts(repo.compose_text)
    if not rel_binds:
        return
    staging_dir = os.environ.get("AOF_RELEASE_STAGING_DIR", "").strip()
    sample = ", ".join(f"{b['service']}:{b['source']}" for b in rel_binds[:5])
    if staging_dir:
        checks.append(
            ReadinessCheckItem(
                id="compose_dood_bind_mounts",
                category="cd",
                title="Local Compose Relative Bind Mounts (DooD)",
                status="PASS",
                summary=(
                    f"Detected {len(rel_binds)} relative bind mount(s) ({sample}) and shared host staging "
                    "AOF_RELEASE_STAGING_DIR is configured."
                ),
                details={
                    "relative_bind_mounts": rel_binds,
                    "shared_staging_configured": True,
                },
            )
        )
        return
    checks.append(
        ReadinessCheckItem(
            id="compose_dood_bind_mounts",
            category="cd",
            title="Local Compose Relative Bind Mounts (DooD)",
            status="BLOCKED",
            action_owner="AGENT_AUTO_FIX",
            summary=(
                f"Compose defines {len(rel_binds)} relative bind mount(s) ({sample}) which fail in "
                "Docker-out-of-Docker LOCAL_COMPOSE without shared host staging. Configure "
                "AOF_RELEASE_STAGING_DIR mounted at an identical path on host and trusted-cd-1, "
                "bake config files via Dockerfile COPY / named volumes, or deploy via REMOTE_SSH_COMPOSE."
            ),
            details={
                "relative_bind_mounts": rel_binds,
                "shared_staging_configured": False,
            },
        )
    )


def _resolve_compose_relative_path(compose_path: str | None, rel: str) -> str:
    cleaned = rel.strip().replace("\\", "/")
    if cleaned.startswith("./"):
        cleaned = cleaned[2:]
    parent = PurePosixPath(compose_path or "docker-compose.yml").parent
    joined = parent / cleaned if str(parent) not in {"", "."} else PurePosixPath(cleaned)
    parts: list[str] = []
    for part in joined.parts:
        if part in {"", "."}:
            continue
        if part == ".." and parts:
            parts.pop()
        elif part != "..":
            parts.append(part)
    return "/".join(parts)


def _check_compose_env_files(
    *,
    repo: _RepoSnapshot,
    selected_env: DeploymentEnvironment | None,
    configured_keys: set[str],
    deploy_console_path: str | None,
    deploy_path: str,
    checks: list[ReadinessCheckItem],
) -> None:
    if not repo.compose_text:
        return
    entries = find_compose_env_files(repo.compose_text)
    if not entries:
        return
    missing_entries: list[dict[str, Any]] = []
    missing_vars: list[str] = []
    for item in entries:
        if not item.get("required", True):
            continue
        var_name = item.get("var_name")
        full_var_path = bool(_COMPOSE_VAR_RE.fullmatch(str(item.get("raw_path") or "").strip()))
        if full_var_path and isinstance(var_name, str) and var_name in configured_keys:
            continue
        default_path = item.get("default_path")
        resolved = (
            _resolve_compose_relative_path(repo.compose_path, default_path)
            if isinstance(default_path, str) and default_path
            else None
        )
        if resolved == ".aof.env" or (resolved is not None and resolved.endswith("/.aof.env")):
            continue
        if resolved is not None and resolved in repo.files:
            continue
        missing_entries.append(
            {
                "service": item["service"],
                "raw_path": item["raw_path"],
                "default_path": default_path,
                "var_name": var_name,
                "full_var_path": full_var_path,
            }
        )
        if full_var_path and isinstance(var_name, str) and var_name not in missing_vars:
            missing_vars.append(var_name)
    if not missing_entries:
        checks.append(
            ReadinessCheckItem(
                id="compose_env_files",
                category="cd",
                title="Compose env_file References",
                status="PASS",
                summary="All required services.*.env_file references are satisfied for deployment.",
                details={"env_file_count": len(entries)},
            )
        )
        return
    all_var_driven = all(bool(m.get("full_var_path")) and bool(m.get("var_name")) for m in missing_entries)
    sample = ", ".join(f"{m['service']}:{m['raw_path']}" for m in missing_entries[:5])
    if all_var_driven and missing_vars:
        var_hints = ", ".join(f"{v}=.aof.env" for v in missing_vars)
        env_label = f"environment '{selected_env.name}'" if selected_env else "your deployment environment"
        console_action = (
            f"Open Deployments ({deploy_path}) -> edit {env_label} -> add {var_hints} in env_bundle "
            f"(AgentOpsFlow writes .aof.env at deploy time), or set required: false in {repo.compose_path or 'docker-compose.yml'}."
        )
        summary = (
            f"Compose requires env_file ({sample}), whose default path is excluded from Git/Source Snapshots. "
            f"Set {var_hints} in env_bundle or set required: false so docker compose does not fail at deploy time."
        )
        owner: ActionOwner = "USER_ACTION_IN_UI"
        cpath = deploy_console_path
    else:
        console_action = None
        summary = (
            f"Compose requires env_file ({sample}) that is absent from repository/snapshot "
            "(Source Snapshots exclude .env* secret files). Parameterize via path: ${ENV_FILE:-.aof.env} "
            "(or set required: false) and provide secrets via encrypted env_bundle."
        )
        owner = "AGENT_AUTO_FIX"
        cpath = None
    checks.append(
        ReadinessCheckItem(
            id="compose_env_files",
            category="cd",
            title="Compose env_file References",
            status="BLOCKED",
            action_owner=owner,
            summary=summary,
            details={
                "compose_path": repo.compose_path,
                "missing_env_files": missing_entries,
                "missing_env_file_vars": missing_vars,
            },
            console_path=cpath,
            console_action=console_action,
        )
    )


def _find_dockerignore_markdown_hazards(
    dockerignore_text: str | None, files: Mapping[str, str]
) -> list[str]:
    if not dockerignore_text:
        return []
    rules = [
        ln.strip()
        for ln in dockerignore_text.splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    ignores_all_md = any(r in {"*.md", "**/*.md"} for r in rules)
    ignores_readme = ignores_all_md or any(r.lstrip("/").lower() == "readme.md" for r in rules)
    negations = [r[1:].lstrip("/").lower() for r in rules if r.startswith("!")]
    hazards: list[str] = []
    pyproject = files.get("pyproject.toml") or ""
    if (
        ignores_readme
        and re.search(r'(?mi)^\s*readme\s*=\s*["\']readme\.md["\']', pyproject)
        and not any(n in {"readme.md", "*.md", "**/*.md"} for n in negations)
    ):
        hazards.append("pyproject.toml declares readme='README.md' while .dockerignore excludes README.md")
    if ignores_all_md and not any(
        n in {"*.md", "**/*.md"} or n.startswith(("app/", "src/", "prompts/"))
        for n in negations
    ):
        has_runtime_md = any(
            p.startswith(("app/", "src/", "prompts/"))
            and (
                p.lower().endswith(".md")
                or (
                    p.endswith((".py", ".ts", ".js"))
                    and bool(re.search(r'["\'][\w./-]+\.md["\']', content))
                )
            )
            for p, content in files.items()
        )
        if has_runtime_md:
            hazards.append(
                "blanket '*.md' exclusion strips runtime prompt/template .md files under app/, src/, or prompts/"
            )
    return hazards


def _compose_is_prebuilt_images_only(compose_text: str | None) -> bool:
    if not compose_text:
        return False
    try:
        import yaml as _yaml

        doc = _yaml.safe_load(compose_text)
    except Exception:
        return False
    if not isinstance(doc, dict):
        return False
    svcs = doc.get("services")
    if not isinstance(svcs, dict) or not svcs:
        return False
    return all(
        isinstance(cfg, dict) and cfg.get("build") is None and bool(str(cfg.get("image") or "").strip())
        for cfg in svcs.values()
    )


def _check_cd_packaging(
    *,
    project: Project,
    target: ReadinessTarget,
    repo: _RepoSnapshot,
    effective_stack: Mapping[str, Any],
    selected_env: DeploymentEnvironment | None,
    redactor: Redactor,
    checks: list[ReadinessCheckItem],
    sensitive: list[MissingSensitiveItem],
) -> tuple[bool, bool, bool]:
    """Check Dockerfile, .dockerignore, Compose + compose_guard, health probe, and .env hygiene.

    Returns (missing_dockerfile, missing_dockerignore, missing_compose).
    """
    has_dockerfile = any(
        p.rsplit("/", 1)[-1].lower().startswith("dockerfile")
        or p.rsplit("/", 1)[-1].lower().endswith(".dockerfile")
        for p in repo.files
    ) or any("Dockerfile" in m for m in effective_stack.get("container_manifests", []))
    image_only_compose = not has_dockerfile and _compose_is_prebuilt_images_only(repo.compose_text)
    df_ok = has_dockerfile or image_only_compose
    missing_df = not df_ok
    checks.append(
        ReadinessCheckItem(
            id="dockerfile",
            category="cd",
            title="Dockerfile Packaging",
            status="PASS" if df_ok else "BLOCKED",
            action_owner="NONE" if df_ok else "AGENT_AUTO_FIX",
            summary=(
                "Dockerfile detected in repository."
                if has_dockerfile
                else (
                    "Compose uses prebuilt container image(s); no local Dockerfile build required."
                    if image_only_compose
                    else "No Dockerfile detected. Add a minimal non-root Dockerfile with EXPOSE <port>."
                )
            ),
        )
    )

    scanned = repo.status in ("SCANNED", "SNAPSHOT_SCANNED")
    missing_di = scanned and not repo.has_dockerignore
    if scanned:
        di_hazards = (
            _find_dockerignore_markdown_hazards(repo.dockerignore_text, repo.files)
            if repo.has_dockerignore
            else []
        )
        if not repo.has_dockerignore:
            di_status: Literal["PASS", "WARNING", "BLOCKED"] = "WARNING"
            di_owner: ActionOwner = "AGENT_AUTO_FIX"
            di_summary = "Add .dockerignore to exclude .git, .venv, node_modules, and local .env files."
        elif di_hazards:
            di_status = "WARNING"
            di_owner = "AGENT_AUTO_FIX"
            di_summary = (
                f".dockerignore may break container builds ({'; '.join(di_hazards)}). "
                "Exclude 'docs/' instead of blanket '*.md', or add '!README.md' and '!app/**/*.md'."
            )
        else:
            di_status = "PASS"
            di_owner = "NONE"
            di_summary = ".dockerignore present."
        checks.append(
            ReadinessCheckItem(
                id="dockerignore",
                category="cd",
                title=".dockerignore Hygiene",
                status=di_status,
                action_owner=di_owner,
                summary=di_summary,
                details={"hazards": di_hazards} if di_hazards else {},
            )
        )

    missing_compose = repo.compose_text is None
    if missing_compose:
        checks.append(
            ReadinessCheckItem(
                id="compose_manifest",
                category="cd",
                title="Docker Compose Manifest",
                status="BLOCKED",
                action_owner="AGENT_AUTO_FIX",
                summary="No docker-compose.yml detected for REPO_COMPOSE deployment.",
            )
        )
    else:
        entry = _detect_compose_entry(
            repo.compose_text,
            selected_env.entry_service if selected_env else effective_stack.get("entry_service"),
        )
        prefixes = (
            list(selected_env.allowed_bind_prefixes_json or [])
            if selected_env
            else []
        )
        if not entry:
            checks.append(
                ReadinessCheckItem(
                    id="compose_guard",
                    category="security",
                    title="Compose Security Guard Dry-Run",
                    status="BLOCKED",
                    action_owner="AGENT_AUTO_FIX",
                    summary="docker-compose.yml defines no usable entry service.",
                    details={"compose_path": repo.compose_path},
                )
            )
        else:
            require_digest_locked = bool(
                selected_env is not None and selected_env.protection_level == "PROTECTED"
            )
            try:
                validate_repo_compose(
                    repo.compose_text or "",
                    entry,
                    prefixes,
                    require_digest_locked=require_digest_locked,
                    compose_relpath=repo.compose_path,
                )
                checks.append(
                    ReadinessCheckItem(
                        id="compose_guard",
                        category="security",
                        title="Compose Security Guard Dry-Run",
                        status="PASS",
                        summary=f"'{repo.compose_path}' passed compose_guard static validation (entry_service='{entry}').",
                        details={
                            "compose_path": repo.compose_path,
                            "entry_service": entry,
                            "require_digest_locked": require_digest_locked,
                            "protection_level": selected_env.protection_level if selected_env else None,
                        },
                    )
                )
            except ValueError as exc:
                err_msg = redactor.redact(str(exc))
                is_bind_prefix_err = "allowed_bind_prefixes" in err_msg
                deploy_console_path = (
                    None if repo.status == "LOCAL_ONLY" else f"/projects/{project.id}/deployments"
                )
                checks.append(
                    ReadinessCheckItem(
                        id="compose_guard",
                        category="security",
                        title="Compose Security Guard Dry-Run",
                        status="BLOCKED",
                        action_owner="USER_ACTION_IN_UI" if is_bind_prefix_err else "AGENT_AUTO_FIX",
                        summary=f"Compose security validation failed: {err_msg}",
                        details={
                            "compose_path": repo.compose_path,
                            "entry_service": entry,
                            "compose_error": err_msg,
                            "require_digest_locked": require_digest_locked,
                            "protection_level": selected_env.protection_level if selected_env else None,
                        },
                        console_path=deploy_console_path if is_bind_prefix_err else None,
                        console_action=(
                            f"Open Deployments (/projects/{project.id}/deployments) -> add the required host directory "
                            "to Allowed Host Bind Prefixes, or switch to a named Docker volume."
                            if is_bind_prefix_err
                            else None
                        ),
                    )
                )
        _check_compose_dood_bind_mounts(target=target, repo=repo, checks=checks)

    # Health probe readiness
    health_routes = _detect_health_routes(repo.files, repo.compose_text)
    if selected_env and selected_env.probe_mode == "TCP":
        checks.append(
            ReadinessCheckItem(
                id="health_probe",
                category="cd",
                title="Health Probe Readiness",
                status="PASS",
                summary=f"Environment '{selected_env.name}' is configured to use TCP port probe on port {selected_env.container_port}.",
                details={"probe_mode": "TCP", "port": selected_env.container_port},
            )
        )
    elif health_routes:
        checks.append(
            ReadinessCheckItem(
                id="health_probe",
                category="cd",
                title="Health Probe Readiness",
                status="PASS",
                summary=f"Detected HTTP health endpoint(s): {', '.join(health_routes)}.",
                details={"detected_health_paths": health_routes},
            )
        )
    else:
        checks.append(
            ReadinessCheckItem(
                id="health_probe",
                category="cd",
                title="Health Probe Readiness",
                status="WARNING",
                action_owner="AGENT_AUTO_FIX",
                summary="No /health or /healthz route detected. Add a lightweight GET /health endpoint or switch the environment probe to TCP.",
                details={"recommended_probe_mode": "HTTP:/health or TCP"},
            )
        )

    # .env secret leak hygiene
    if repo.has_tracked_dotenv:
        inst = (
            f"Remove tracked '.env' from Git history/index, add '.env' to .gitignore, rotate exposed keys, "
            f"and store runtime values in Deployments ({f'/projects/{project.id}/deployments'}) encrypted env_bundle."
        )
        checks.append(
            ReadinessCheckItem(
                id="dotenv_hygiene",
                category="security",
                title=".env Secret Hygiene",
                status="BLOCKED",
                action_owner="AGENT_AUTO_FIX",
                sensitive=True,
                summary="A '.env' file is tracked in Git! Never commit real secrets to the repository.",
                console_path=f"/projects/{project.id}/deployments",
                console_action=inst,
            )
        )
        sensitive.append(
            MissingSensitiveItem(
                id="dotenv_hygiene",
                kind="env_bundle",
                title="Rotate & Migrate Tracked .env Secrets",
                console_path=f"/projects/{project.id}/deployments",
                instruction=inst,
            )
        )
    elif scanned:
        ignored = _gitignore_covers_dotenv(repo.gitignore_text)
        checks.append(
            ReadinessCheckItem(
                id="dotenv_hygiene",
                category="security",
                title=".env Secret Hygiene",
                status="PASS" if ignored else "WARNING",
                action_owner="NONE" if ignored else "AGENT_AUTO_FIX",
                summary=(
                    ".gitignore excludes .env files and no .env is tracked."
                    if ignored
                    else "Add '.env' to .gitignore so local secrets are never accidentally committed."
                ),
            )
        )

    return missing_df, missing_di, missing_compose


def _check_cd_state_persistence(
    *,
    project: Project,
    repo: _RepoSnapshot,
    selected_env: DeploymentEnvironment | None,
    checks: list[ReadinessCheckItem],
) -> StateProfileReport | None:
    if repo.status not in ("SCANNED", "SNAPSHOT_SCANNED"):
        return None
    policy = (
        selected_env.persistence_policy_json
        if selected_env is not None and hasattr(selected_env, "persistence_policy_json")
        else None
    )
    report = analyze_state_profile(
        repo.files,
        repo.compose_text,
        gitignore_text=repo.gitignore_text,
        dotenv_example_text=repo.dotenv_example_text,
        persistence_policy=policy if isinstance(policy, Mapping) else None,
    )
    deploy_path = f"/projects/{project.id}/deployments"
    has_risk = bool(
        report.embedded_state_unmounted
        or report.volumes.stateful_services_without_volumes
        or report.cross_engine_upgrade_detected
    )
    summary_parts = [f"Topology: {report.topology}"]
    if report.embedded_engines:
        summary_parts.append(f"embedded={', '.join(report.embedded_engines)}")
    if report.external_engines:
        summary_parts.append(f"external={', '.join(report.external_engines)}")
    if report.migration_tools:
        summary_parts.append(f"migrations={', '.join(report.migration_tools)}")
    checks.append(
        ReadinessCheckItem(
            id="state_persistence_profile",
            category="cd",
            title="Data Persistence & State Profile",
            status="WARNING" if has_risk else "PASS",
            action_owner="USER_ACTION_IN_UI" if has_risk else "NONE",
            summary="; ".join(summary_parts) + ".",
            details=report.to_dict(),
            console_path=deploy_path if has_risk else None,
            console_action=(
                f"Review persistence mounts and pre-deploy migration policy in Deployments ({deploy_path})."
                if has_risk
                else None
            ),
        )
    )
    if report.embedded_state_unmounted:
        is_protected = bool(selected_env and selected_env.protection_level == "PROTECTED")
        checks.append(
            ReadinessCheckItem(
                id="embedded_state_volume_coverage",
                category="cd",
                title="Embedded State Persistent Volume Coverage",
                status="BLOCKED" if is_protected else "WARNING",
                action_owner="AGENT_AUTO_FIX",
                summary=(
                    f"Detected embedded file state ({', '.join(report.embedded_engines)}) without persistent "
                    "named or host-bound volumes on the application service in Compose. Container rebuilds "
                    "will erase local data unless mounted persistently."
                ),
                details={"embedded_engines": report.embedded_engines},
                console_path=deploy_path,
                console_action="Mount a named Docker volume (or allowed host bind directory) for embedded DB/vector files and declare it in Environment Persistence Policy.",
            )
        )
    if report.volumes.stateful_services_without_volumes:
        svcs = ", ".join(report.volumes.stateful_services_without_volumes)
        checks.append(
            ReadinessCheckItem(
                id="stateful_service_volume_coverage",
                category="cd",
                title="Stateful Compose Service Volume Coverage",
                status="WARNING",
                action_owner="AGENT_AUTO_FIX",
                summary=f"Stateful Compose service(s) ({svcs}) have no persistent volume mounts declared.",
                details={"services": report.volumes.stateful_services_without_volumes},
            )
        )
    if report.cross_engine_upgrade_detected:
        checks.append(
            ReadinessCheckItem(
                id="cross_engine_upgrade_advisory",
                category="cd",
                title="Cross-Engine Upgrade Advisory (No Auto Dialect Conversion)",
                status="WARNING",
                action_owner="USER_ACTION_IN_UI",
                summary=(
                    f"Detected mixed local/target engines ({report.cross_engine_pair}). Same-engine file copy "
                    "does not apply and AgentOpsFlow never auto-converts SQL dialects; apply schema migrations "
                    "via your migration tool and seed initial data via Layer 3 Data Bootstrap."
                ),
                details={
                    "cross_engine_pair": report.cross_engine_pair,
                    "migration_tools": report.migration_tools,
                },
                console_path=deploy_path,
                console_action=f"Configure pre-deploy schema migration or run a one-time Data Bootstrap in Deployments ({deploy_path}).",
            )
        )
    if report.heavy_asset_signals and not (
        selected_env and (selected_env.allowed_bind_prefixes_json or report.volumes.named_volumes)
    ):
        checks.append(
            ReadinessCheckItem(
                id="heavy_asset_mount_strategy",
                category="cd",
                title="Heavy Read-Only Asset Mount Strategy",
                status="WARNING",
                action_owner="USER_ACTION_IN_UI",
                summary=(
                    "Detected local model/weight asset signals. Keep heavy read-only files excluded from "
                    "Source Snapshots (.aofignore) and mount them via allowed_bind_prefixes or named volumes."
                ),
                details={"signals": report.heavy_asset_signals},
                console_path=deploy_path,
                console_action=f"Configure Allowed Host Bind Prefixes or persistent mounts in Deployments ({deploy_path}).",
            )
        )
    if report.migration_tools and selected_env is not None:
        mig_cfg = policy.get("pre_deploy_migration") if isinstance(policy, Mapping) else None
        mig_enabled = isinstance(mig_cfg, Mapping) and bool(mig_cfg.get("enabled"))
        checks.append(
            ReadinessCheckItem(
                id="pre_deploy_migration_policy",
                category="cd",
                title="Pre-Deploy Schema Migration Policy",
                status="PASS" if mig_enabled else "WARNING",
                action_owner="NONE" if mig_enabled else "USER_ACTION_IN_UI",
                summary=(
                    f"Pre-deploy migration hook is enabled for detected tooling ({', '.join(report.migration_tools)})."
                    if mig_enabled
                    else f"Detected schema migration tooling ({', '.join(report.migration_tools)}), but no pre-deploy migration command is configured on '{selected_env.name}'."
                ),
                details={
                    "migration_tools": report.migration_tools,
                    "recommended_commands": report.recommended_migration_commands,
                    "enabled": mig_enabled,
                },
                console_path=None if mig_enabled else deploy_path,
                console_action=(
                    None
                    if mig_enabled
                    else f"Configure a fail-closed pre-deploy migration argv command in Deployments ({deploy_path})."
                ),
            )
        )
    return report

