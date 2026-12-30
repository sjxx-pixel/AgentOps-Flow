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

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
import json
import os
from pathlib import PurePosixPath
import re
import tomllib
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session
import yaml  # type: ignore[import-untyped]

from app.adapters.deploy.compose_guard import (
    SERVICE_NAME_RE,
    find_compose_env_files,
    find_relative_bind_mounts,
    validate_compose_relpath,
    validate_repo_compose,
)
from app.adapters.protocols import ArtifactRef, RepoRef, SourceFile
from app.compose_dependencies import (
    ComposeManifestServicesView,
    DetectedDependencyOption,
    StarterComposePreviewRequest,
    StarterComposePreviewView,
    StarterDependencySelection,
    detect_project_dependencies,
    parse_compose_manifest_services,
    render_starter_compose_bundle,
)
from app.core.context import AccessContext
from app.core.db import scoped
from app.core.errors import ServiceError, invalid
from app.core.eval_policy import normalize_stage_engines, promptfoo_requires_llm
from app.core.redaction import Redactor
from app.domains.deployments.environments import environment_view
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
from app.domains.workspaces.governance import MODEL_CREDENTIAL_KINDS, redactor_for
from app.models import (
    Credential,
    DeploymentEnvironment,
    DevelopmentService,
    EvalDataset,
    EvalDatasetVersion,
    LocalProjectBinding,
    PipelineBlueprint,
    Project,
    ProjectContextNote,
    Workspace,
)
from app.models.base import utcnow

ReadinessTarget = Literal["ci_only", "cd_local_compose", "cd_remote_ssh"]
ReadinessStatus = Literal["PASS", "WARNING", "BLOCKED"]
RepoScanStatus = Literal[
    "SCANNED",
    "SNAPSHOT_SCANNED",
    "LOCAL_ONLY",
    "UNREACHABLE",
    "AUTH_REQUIRED",
    "HOST_NOT_ALLOWED",
]
ActionOwner = Literal[
    "NONE", "AGENT_AUTO_FIX", "USER_INPUT_IN_CHAT", "USER_ACTION_IN_UI"
]
CheckCategory = Literal["ci", "cd", "security", "eval", "repair"]

_HEALTH_ROUTE_RE = re.compile(
    r"""['"](?:/api(?:/v\d+)?)?/(?:health|healthz|ready|readyz|live|livez)(?:['"/\s?]|$)""",
    re.IGNORECASE,
)
_COMPOSE_HEALTH_URL_RE = re.compile(
    r"""https?://[^\s'"]+((?:/api(?:/v\d+)?)?/(?:health|healthz|ready|readyz|live|livez))(?:\b|/|\?|$)""",
    re.IGNORECASE,
)
_SAFE_MODULE_TARGET_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_.]*(?::[A-Za-z_][A-Za-z0-9_]*)?$"
)
_SAFE_REL_SCRIPT_RE = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\.py$")
_PY_REQ_EXTRA_RE = re.compile(r"^requirements[-_][A-Za-z0-9._-]+\.txt$")
_DEV_REQ_HINT_RE = re.compile(
    r"(?:^|[-_])(dev|test|tests|lint|ci|docs)(?:[-_.]|$)", re.IGNORECASE
)
_RUNTIME_EXTRAS = ("web", "server", "api", "app", "prod", "runtime")
_LOCAL_SERVICE_KIND_ORDER = {
    "BACKEND": 0,
    "FULLSTACK": 1,
    "AGENT": 2,
    "FRONTEND": 3,
    "WORKER": 4,
    "OTHER": 5,
}
_COMPOSE_VAR_RE = re.compile(
    r"(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:?[?-])([^}]*))?\}"
)
_DOTENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")
_IGNORED_ENV_VARS = frozenset(
    {
        "PATH",
        "HOME",
        "PWD",
        "USER",
        "PORT",
        "HOST",
        "TZ",
        "LANG",
        "LC_ALL",
        "NODE_ENV",
        "PYTHONUNBUFFERED",
        "PYTHONDONTWRITEBYTECODE",
        "COMPOSE_PROJECT_NAME",
    }
)
_SENSITIVE_KEY_HINTS = (
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "TOKEN",
    "API_KEY",
    "APIKEY",
    "PRIVATE_KEY",
    "CREDENTIAL",
    "PASS",
)
_PLACEHOLDER_VALUES = frozenset(
    {
        "",
        "changeme",
        "replace_me",
        "your_key_here",
        "your-api-key",
        "todo",
        "xxx",
        "secret",
        "<secret>",
        "<required>",
    }
)


class ReadinessCheckItem(BaseModel):
    id: str
    category: CheckCategory
    title: str
    status: ReadinessStatus
    action_owner: ActionOwner = "NONE"
    sensitive: bool = False
    summary: str
    details: dict[str, Any] = Field(default_factory=dict)
    console_path: str | None = None
    console_action: str | None = None


class MissingSensitiveItem(BaseModel):
    id: str
    kind: str
    title: str
    missing_keys: list[str] = Field(default_factory=list)
    console_path: str
    instruction: str


class StarterTemplate(BaseModel):
    path: str
    reason: str
    content: str


class ReadinessSummary(BaseModel):
    total: int
    passed: int
    warnings: int
    blocked: int
    agent_auto_fix_count: int
    user_input_count: int
    user_ui_action_count: int


class ReadinessActionGroups(BaseModel):
    agent_auto_fix: list[ReadinessCheckItem] = Field(default_factory=list)
    user_input_in_chat: list[ReadinessCheckItem] = Field(default_factory=list)
    user_action_in_ui: list[ReadinessCheckItem] = Field(default_factory=list)


class ProjectReadinessView(BaseModel):
    schema_version: int = 1
    checked_at: datetime
    project_id: str
    project_slug: str
    project_name: str
    source_kind: Literal["LOCAL_ONLY", "GIT_BOUND"]
    target: ReadinessTarget
    enable_eval: bool
    enable_repair: bool
    overall_status: Literal["READY", "NEEDS_ATTENTION", "BLOCKED"]
    commit_sha: str | None = None
    source_snapshot_id: str | None = None
    repo_scan_status: RepoScanStatus
    selected_environment_id: str | None = None
    selected_environment_name: str | None = None
    summary: ReadinessSummary
    checks: list[ReadinessCheckItem]
    action_groups: ReadinessActionGroups
    missing_sensitive_items: list[MissingSensitiveItem] = Field(default_factory=list)
    recommended_templates: list[StarterTemplate] = Field(default_factory=list)
    next_steps: list[str] = Field(default_factory=list)
    state_profile: dict[str, Any] | None = None


@dataclass
class _RepoSnapshot:
    status: RepoScanStatus
    commit_sha: str | None = None
    source_snapshot_id: str | None = None
    error_summary: str | None = None
    files: dict[str, str] = field(default_factory=dict)
    has_tracked_dotenv: bool = False
    has_dockerignore: bool = False
    dockerignore_text: str | None = None
    gitignore_text: str | None = None
    dotenv_example_text: str | None = None
    compose_path: str | None = None
    compose_text: str | None = None


def _decode_bounded(raw: bytes | None) -> str | None:
    if raw is None:
        return None
    return raw.decode("utf-8", errors="replace")


def _safe_read_text(
    git: Any, ctx: AccessContext, repo: RepoRef, sha: str, relpath: str
) -> str | None:
    try:
        return _decode_bounded(git.read_file(ctx, repo, sha, relpath))
    except ServiceError:
        return None


def _find_compose_in_files(
    files: Mapping[str, str], preferred: str
) -> tuple[str | None, str | None]:
    if preferred in files:
        return preferred, files[preferred]
    for candidate in (
        "docker-compose.yml",
        "docker-compose.yaml",
        "compose.yml",
        "compose.yaml",
    ):
        if candidate in files:
            return candidate, files[candidate]
    for path, content in sorted(files.items()):
        lower = path.lower()
        if lower.endswith((".yml", ".yaml")) and "compose" in lower.rsplit("/", 1)[-1]:
            return path, content
    return None, None


def _scan_snapshot_archive(
    state: Any,
    ctx: AccessContext,
    *,
    snapshot_id: str,
    content_sha256: str,
    artifact_ref: ArtifactRef,
    preferred_compose: str,
    redactor: Redactor,
) -> _RepoSnapshot:
    extra_paths = {
        ".gitignore",
        ".dockerignore",
        ".env.example",
        ".env.sample",
        ".env",
        "docker-compose.yml",
        "docker-compose.yaml",
        "compose.yml",
        "compose.yaml",
    }
    if preferred_compose:
        extra_paths.add(preferred_compose)
    try:
        scan, extras = read_snapshot_readiness_bundle(
            getattr(state, "artifacts", None), ctx, artifact_ref, extra_paths
        )
    except ServiceError as exc:
        return _RepoSnapshot(
            status="UNREACHABLE",
            source_snapshot_id=snapshot_id,
            error_summary=redactor.redact(str(exc)),
        )
    files: dict[str, str] = {}
    for sf in scan.files:
        if isinstance(sf, SourceFile):
            files[sf.path] = sf.content.decode("utf-8", errors="replace")
    compose_path, compose_text = _find_compose_in_files(files, preferred_compose)
    if compose_text is None and preferred_compose and preferred_compose in extras:
        compose_path = preferred_compose
        compose_text = _decode_bounded(extras[preferred_compose])
    dotenv_example = _decode_bounded(extras.get(".env.example"))
    if dotenv_example is None:
        dotenv_example = _decode_bounded(extras.get(".env.sample"))
    return _RepoSnapshot(
        status="SNAPSHOT_SCANNED",
        commit_sha=content_sha256,
        source_snapshot_id=snapshot_id,
        files=files,
        has_tracked_dotenv=".env" in extras,
        has_dockerignore=".dockerignore" in extras,
        dockerignore_text=_decode_bounded(extras.get(".dockerignore")),
        gitignore_text=_decode_bounded(extras.get(".gitignore")),
        dotenv_example_text=dotenv_example,
        compose_path=compose_path,
        compose_text=compose_text,
    )


def _scan_repository(
    state: Any,
    ctx: AccessContext,
    project: Project,
    *,
    branch: str | None,
    preferred_compose: str,
    redactor: Redactor,
) -> _RepoSnapshot:
    if not project.provider or not project.repository_url:
        return _RepoSnapshot(status="LOCAL_ONLY")
    target_branch = (branch or project.default_branch or "main").strip()
    repo = RepoRef(
        project.repository_url, project.credential_id, provider=project.provider
    )
    try:
        sha = state.git.branch_head(ctx, repo, target_branch)
        scan = state.git.scan_manifests(ctx, repo, sha)
    except ServiceError as exc:
        msg = redactor.redact(str(exc))
        lower_msg = msg.lower()
        if (
            exc.code == "HOST_NOT_ALLOWED"
            or "known_hosts" in lower_msg
            or "allowlist" in lower_msg
        ):
            return _RepoSnapshot(status="HOST_NOT_ALLOWED", error_summary=msg)
        if exc.status in (401, 403, 422) or "credential" in lower_msg or "rejected" in lower_msg:
            return _RepoSnapshot(status="AUTH_REQUIRED", error_summary=msg)
        return _RepoSnapshot(status="UNREACHABLE", error_summary=msg)

    files: dict[str, str] = {}
    for sf in scan.files:
        if isinstance(sf, SourceFile):
            files[sf.path] = sf.content.decode("utf-8", errors="replace")

    compose_path, compose_text = _find_compose_in_files(files, preferred_compose)
    if compose_text is None and preferred_compose:
        fetched = _safe_read_text(state.git, ctx, repo, sha, preferred_compose)
        if fetched is not None:
            compose_path, compose_text = preferred_compose, fetched

    gitignore = _safe_read_text(state.git, ctx, repo, sha, ".gitignore")
    dockerignore = _safe_read_text(state.git, ctx, repo, sha, ".dockerignore")
    dotenv_example = _safe_read_text(state.git, ctx, repo, sha, ".env.example")
    if dotenv_example is None:
        dotenv_example = _safe_read_text(state.git, ctx, repo, sha, ".env.sample")
    # Existence check only for `.env` — content is immediately discarded, never inspected or returned.
    tracked_dotenv = _safe_read_text(state.git, ctx, repo, sha, ".env") is not None

    return _RepoSnapshot(
        status="SCANNED",
        commit_sha=sha,
        files=files,
        has_tracked_dotenv=tracked_dotenv,
        has_dockerignore=dockerignore is not None,
        dockerignore_text=dockerignore,
        gitignore_text=gitignore,
        dotenv_example_text=dotenv_example,
        compose_path=compose_path,
        compose_text=compose_text,
    )


def _extract_required_env_keys(
    compose_text: str | None, dotenv_example_text: str | None
) -> tuple[list[str], list[str]]:
    """Return (required_keys, optional_defaulted_keys) declared in Compose or .env.example."""
    required: set[str] = set()
    optional: set[str] = set()
    if compose_text:
        for match in _COMPOSE_VAR_RE.finditer(compose_text):
            var_name, op, default_val = match.group(1), match.group(2), match.group(3)
            if var_name.upper() in _IGNORED_ENV_VARS:
                continue
            if op in (":-", "-") and default_val is not None and default_val.strip():
                optional.add(var_name)
            else:
                required.add(var_name)
    if dotenv_example_text:
        for raw_line in dotenv_example_text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            m = _DOTENV_LINE_RE.match(line)
            if not m:
                continue
            var_name = m.group(1)
            val = m.group(2).strip().strip("'\"").lower()
            upper_name = var_name.upper()
            if upper_name in _IGNORED_ENV_VARS:
                continue
            looks_sensitive_key = any(h in upper_name for h in _SENSITIVE_KEY_HINTS)
            if (
                val in _PLACEHOLDER_VALUES
                or val.startswith("<")
                or "your_" in val
                or looks_sensitive_key
            ):
                required.add(var_name)
            else:
                optional.add(var_name)
    optional -= required
    return sorted(required), sorted(optional)


def _detect_compose_entry(compose_text: str | None, fallback_entry: str | None) -> str | None:
    if fallback_entry:
        return fallback_entry
    if not compose_text:
        return None
    try:
        doc = yaml.safe_load(compose_text)
    except (yaml.YAMLError, RecursionError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    services = doc.get("services")
    if not isinstance(services, dict) or not services:
        return None
    for name in services:
        if isinstance(name, str) and name.strip():
            return name.strip()
    return None


def _detect_health_routes(
    files: Mapping[str, str], compose_text: str | None = None
) -> list[str]:
    found: set[str] = set()
    for path, content in files.items():
        if not path.endswith((".py", ".ts", ".tsx", ".js", ".jsx")):
            continue
        for match in _HEALTH_ROUTE_RE.finditer(content):
            token = match.group(0).strip(" '\"/?")
            if token:
                found.add("/" + token.lstrip("/"))
    if compose_text:
        for match in _COMPOSE_HEALTH_URL_RE.finditer(compose_text):
            token = match.group(1).strip()
            if token:
                found.add("/" + token.lstrip("/"))
    return sorted(found)[:10]


def _gitignore_covers_dotenv(gitignore_text: str | None) -> bool:
    if not gitignore_text:
        return False
    for raw in gitignore_text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line in (".env", ".env*", "/.env", "*.env", ".env.*"):
            return True
    return False


def _select_environment(
    envs: list[DeploymentEnvironment],
    *,
    target: ReadinessTarget,
    environment_id: str | None,
) -> DeploymentEnvironment | None:
    if environment_id:
        for env in envs:
            if env.id == environment_id:
                return env
        raise ServiceError(404, "NOT_FOUND", "Deployment environment not found for this project")
    desired_type = "REMOTE_SSH_COMPOSE" if target == "cd_remote_ssh" else "LOCAL_COMPOSE"
    for env in envs:
        if env.target_type == desired_type:
            return env
    return envs[0] if envs else None


def _has_active_model_profile(
    db: Session,
    workspace_id: str,
    settings: dict[str, Any],
    *,
    required_profile_ids: set[str] | None = None,
) -> tuple[bool, bool]:
    """Return (has_profile, has_valid_llm_credential) accepting canonical MODEL_CREDENTIAL_KINDS."""
    has_prof, has_cred, _ = _inspect_model_profiles(
        db, workspace_id, settings, required_profile_ids=required_profile_ids
    )
    return has_prof, has_cred


def _select_model_profiles(
    settings: dict[str, Any], required_profile_ids: set[str] | None
) -> list[dict[str, Any]] | None:
    profiles = settings.get("profiles")
    if isinstance(profiles, list) and profiles:
        profile_map = {
            p["id"]: p
            for p in profiles
            if isinstance(p, dict)
            and p.get("endpoint")
            and p.get("model")
            and isinstance(p.get("id"), str)
            and p["id"]
        }
        if required_profile_ids:
            selected = [profile_map[pid] for pid in required_profile_ids if pid in profile_map]
            return selected if len(selected) == len(required_profile_ids) else None
        return list(profile_map.values())
    if not required_profile_ids and settings.get("endpoint") and settings.get("model"):
        return [settings]
    return []


def _inspect_model_profiles(
    db: Session,
    workspace_id: str,
    settings: dict[str, Any],
    *,
    required_profile_ids: set[str] | None = None,
) -> tuple[bool, bool, bool]:
    """Return (has_profile, has_valid_credential, has_local_profile)."""
    selected = _select_model_profiles(settings, required_profile_ids)
    if not selected:
        return False, False, False
    has_local = any(bool(p.get("is_local")) for p in selected)
    if required_profile_ids and any(
        not p.get("is_local") and not (isinstance(p.get("credential_id"), str) and p.get("credential_id"))
        for p in selected
    ):
        return True, False, has_local
    cred_ids = [
        cid
        for p in selected
        if not p.get("is_local")
        and isinstance((cid := p.get("credential_id")), str)
        and cid
    ]
    if not cred_ids:
        return True, has_local, has_local
    valid_ids = set(
        db.scalars(
            select(Credential.id).where(
                Credential.workspace_id == workspace_id,
                Credential.id.in_(cred_ids),
                Credential.kind.in_(MODEL_CREDENTIAL_KINDS),
            )
        ).all()
    )
    has_cred = (
        all(cid in valid_ids for cid in cred_ids)
        if required_profile_ids
        else (bool(valid_ids) or has_local)
    )
    return True, has_cred, has_local


def _inspect_eval_stage_engines(
    eval_stage_params: Mapping[str, Any] | None,
) -> tuple[list[str], dict[str, str | None], bool, bool, set[str]]:
    """Return (enabled_providers, versions, uses_script, requires_llm, required_profile_ids)."""
    if not isinstance(eval_stage_params, Mapping):
        return [], {}, False, False, set()
    try:
        normalized = normalize_stage_engines(eval_stage_params)
    except ValueError:
        normalized = []
    uses_script = not normalized and bool(eval_stage_params.get("script"))
    providers: list[str] = []
    versions: dict[str, str | None] = {}
    requires_llm = False
    profile_ids: set[str] = set()
    for eng in normalized:
        if not eng.get("enabled", True):
            continue
        provider = str(eng["provider"])
        providers.append(provider)
        versions[provider] = eng.get("version")
        raw_cfg = eng.get("config")
        cfg: Mapping[str, Any] = raw_cfg if isinstance(raw_cfg, Mapping) else {}
        for key in ("judge_profile_id", "target_profile_id", "profile_id"):
            val = cfg.get(key)
            if isinstance(val, str) and val.strip():
                profile_ids.add(val.strip())
        if provider == "deepeval":
            requires_llm = True
        elif provider == "promptfoo" and promptfoo_requires_llm(cfg):
            requires_llm = True
    legacy_models = eval_stage_params.get("model_config_json")
    if isinstance(legacy_models, Mapping) and legacy_models.get("mode") == "live":
        requires_llm = True
        for key in ("judge_profile_id", "target_profile_id", "profile_id"):
            val = legacy_models.get(key)
            if isinstance(val, str) and val.strip():
                profile_ids.add(val.strip())
    return providers, versions, uses_script, requires_llm, profile_ids


def _load_local_services(
    db: Session, ctx: AccessContext, project_id: str
) -> list[DevelopmentService]:
    binding_ids = list(
        db.scalars(
            scoped(ctx, LocalProjectBinding)
            .where(LocalProjectBinding.project_id == project_id)
            .with_only_columns(LocalProjectBinding.id)
        ).all()
    )
    if not binding_ids:
        return []
    services = list(
        db.scalars(
            scoped(ctx, DevelopmentService).where(
                DevelopmentService.binding_id.in_(binding_ids)
            )
        ).all()
    )
    services.sort(
        key=lambda svc: (
            0 if svc.confirmed_by else 1,
            _LOCAL_SERVICE_KIND_ORDER.get(svc.service_kind, 9),
            svc.name.lower(),
        )
    )
    return services


def _load_local_stack_evidence(
    db: Session, ctx: AccessContext, project_id: str
) -> list[dict[str, Any]]:
    rows = list(
        db.scalars(
            scoped(ctx, LocalProjectBinding)
            .where(LocalProjectBinding.project_id == project_id)
            .order_by(LocalProjectBinding.created_at.asc())
        ).all()
    )
    return [
        row.local_stack_evidence_json
        for row in rows
        if isinstance(row.local_stack_evidence_json, dict)
    ]


def _extract_local_service_port(svc: DevelopmentService | None) -> int | None:
    if svc is None or not isinstance(svc.launch_profile_json, dict):
        return None
    raw_port = svc.launch_profile_json.get("port")
    if isinstance(raw_port, int) and not isinstance(raw_port, bool) and 1 <= raw_port <= 65535:
        return raw_port
    return None


def _compose_safe_service_name(svc: DevelopmentService | None) -> str | None:
    if svc is None:
        return None
    slug = re.sub(r"[^a-z0-9_-]+", "-", svc.name.lower()).strip("-_")
    if slug and SERVICE_NAME_RE.fullmatch(slug):
        return slug
    return None


def _extract_python_cmd_from_service(
    svc: DevelopmentService | None, port: int
) -> list[str] | None:
    if svc is None or not isinstance(svc.launch_profile_json, dict):
        return None
    profile = svc.launch_profile_json
    exe = str(profile.get("executable") or "").strip().replace("\\", "/").rsplit("/", 1)[-1].lower()
    raw_args = profile.get("args")
    args = [str(a).strip() for a in raw_args if isinstance(a, str) and a.strip()] if isinstance(raw_args, list) else []
    if not exe:
        return None
    if exe.startswith("uvicorn") or ("-m" in args and "uvicorn" in args):
        start = args.index("uvicorn") + 1 if "uvicorn" in args else 0
        target = next((a for a in args[start:] if not a.startswith("-")), "")
        if _SAFE_MODULE_TARGET_RE.fullmatch(target):
            cmd = ["uvicorn", target]
            if "--factory" in args[start:]:
                cmd.append("--factory")
            return [*cmd, "--host", "0.0.0.0", "--port", str(port)]
    if exe.startswith("gunicorn") or ("-m" in args and "gunicorn" in args):
        start = args.index("gunicorn") + 1 if "gunicorn" in args else 0
        target = next((a for a in args[start:] if not a.startswith("-")), "")
        if _SAFE_MODULE_TARGET_RE.fullmatch(target):
            return ["gunicorn", target, "--bind", f"0.0.0.0:{port}"]
    if exe.startswith("python") and len(args) >= 2 and args[0] == "-m":
        mod = args[1]
        if _SAFE_MODULE_TARGET_RE.fullmatch(mod):
            return ["python", "-m", mod]
    if exe.startswith("python") and args and _SAFE_REL_SCRIPT_RE.fullmatch(args[0]) and ".." not in args[0].split("/"):
        return ["python", args[0]]
    return None


def _infer_python_cmd_from_files(files: Mapping[str, str], port: int) -> list[str]:
    candidates: list[tuple[int, str, str]] = []
    for path, content in sorted(files.items()):
        if not path.endswith(".py"):
            continue
        parts = path.split("/")
        if any(p.startswith("test") or p == "tests" for p in parts):
            continue
        if len(parts) > 3:
            continue
        if "FastAPI(" not in content and "Starlette(" not in content:
            continue
        mod = path[:-3].replace("/", ".")
        if not _SAFE_MODULE_TARGET_RE.fullmatch(mod):
            continue
        priority = 0 if parts[-1] in ("main.py", "app.py", "server.py") else 1
        candidates.append((priority, mod, content))
    if candidates:
        candidates.sort(key=lambda item: (item[0], item[1]))
        _, mod, content = candidates[0]
        has_top_app = bool(re.search(r"^\s*app\s*=\s*(?:FastAPI|Starlette|create_app)\s*\(", content, re.MULTILINE))
        has_factory = bool(re.search(r"^\s*def\s+create_app\s*\(", content, re.MULTILINE))
        if has_factory and not has_top_app:
            return ["uvicorn", f"{mod}:create_app", "--factory", "--host", "0.0.0.0", "--port", str(port)]
        return ["uvicorn", f"{mod}:app", "--host", "0.0.0.0", "--port", str(port)]
    return ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", str(port)]


def _pyproject_runtime_extras(pyproject_text: str) -> list[str]:
    try:
        parsed = tomllib.loads(pyproject_text)
    except tomllib.TOMLDecodeError:
        return []
    project_tbl = parsed.get("project")
    if not isinstance(project_tbl, dict):
        return []
    opt = project_tbl.get("optional-dependencies")
    if not isinstance(opt, dict):
        return []
    return [extra for extra in _RUNTIME_EXTRAS if extra in opt]


def _python_dockerfile_install_lines(files: Mapping[str, str]) -> list[str]:
    root_files = {p for p in files if "/" not in p}
    has_req_txt = "requirements.txt" in root_files
    extra_reqs = sorted(
        p
        for p in root_files
        if _PY_REQ_EXTRA_RE.fullmatch(p) and not _DEV_REQ_HINT_RE.search(p)
    )
    has_pyproject = "pyproject.toml" in root_files

    if has_req_txt:
        req_files = ["requirements.txt", *extra_reqs]
        req_flags = " ".join(f"-r {f}" for f in req_files)
        return [
            f"COPY {' '.join(req_files)} ./",
            f"RUN pip install --no-cache-dir {req_flags}",
            "COPY . .",
        ]
    if has_pyproject:
        extras = _pyproject_runtime_extras(files.get("pyproject.toml") or "")
        pkg_spec = f".[{','.join(extras)}]" if extras else "."
        install_parts = [pkg_spec, *(f"-r {f}" for f in extra_reqs)]
        return [
            "COPY . .",
            f"RUN pip install --no-cache-dir {' '.join(install_parts)}",
        ]
    if extra_reqs:
        req_flags = " ".join(f"-r {f}" for f in extra_reqs)
        return [
            f"COPY {' '.join(extra_reqs)} ./",
            f"RUN pip install --no-cache-dir {req_flags}",
            "COPY . .",
        ]
    return [
        "COPY requirements.txt ./",
        "RUN pip install --no-cache-dir -r requirements.txt",
        "COPY . .",
    ]


def _render_node_dockerfile(files: Mapping[str, str], port: int) -> str:
    pkg_dir = ""
    if "package.json" not in files:
        for candidate in ("web/package.json", "frontend/package.json", "client/package.json"):
            if candidate in files:
                pkg_dir = candidate.rsplit("/", 1)[0]
                break
    prefix = f"{pkg_dir}/" if pkg_dir else ""
    has_pnpm = f"{prefix}pnpm-lock.yaml" in files or "pnpm-lock.yaml" in files
    has_yarn = f"{prefix}yarn.lock" in files or "yarn.lock" in files
    pkg_text = files.get(f"{prefix}package.json") or ""
    start_cmd = '["npm", "start"]'
    try:
        pkg_data = json.loads(pkg_text) if pkg_text else {}
    except ValueError:
        pkg_data = {}
    scripts = pkg_data.get("scripts") if isinstance(pkg_data, dict) else None
    if has_pnpm:
        install = (
            f"COPY {prefix}package.json {prefix}pnpm-lock.yaml* ./\n"
            "RUN corepack enable && pnpm install --frozen-lockfile --prod\n"
        )
        start_cmd = '["pnpm", "start"]'
    elif has_yarn:
        install = (
            f"COPY {prefix}package.json {prefix}yarn.lock* ./\n"
            "RUN corepack enable && yarn install --frozen-lockfile --production\n"
        )
        start_cmd = '["yarn", "start"]'
    else:
        install = (
            f"COPY {prefix}package*.json ./\n"
            "RUN npm ci --omit=dev\n"
        )
    if isinstance(scripts, dict) and "start" not in scripts and "preview" in scripts:
        runner = "pnpm" if has_pnpm else ("yarn" if has_yarn else "npm")
        start_cmd = json.dumps([runner, "run", "preview", "--", "--host", "0.0.0.0", "--port", str(port)])
    copy_src = f"COPY {prefix} .\n" if pkg_dir else "COPY . .\n"
    return (
        "FROM node:22-alpine\n"
        "WORKDIR /app\n"
        f"{install}"
        f"{copy_src}"
        "USER node\n"
        f"EXPOSE {port}\n"
        f"CMD {start_cmd}\n"
    )


def _render_starter_templates(
    *,
    stack_languages: list[str],
    stack_frameworks: list[str],
    entry_service: str,
    port: int,
    missing_dockerfile: bool,
    missing_dockerignore: bool,
    missing_compose: bool,
    missing_dotenv_example: bool,
    repo_files: Mapping[str, str] | None = None,
    primary_local_service: DevelopmentService | None = None,
    detected_dependencies: Sequence[DetectedDependencyOption] = (),
) -> list[StarterTemplate]:
    templates: list[StarterTemplate] = []
    files = repo_files or {}
    has_python_manifest = (
        "pyproject.toml" in files
        or "requirements.txt" in files
        or any(_PY_REQ_EXTRA_RE.fullmatch(p) for p in files if "/" not in p)
    )
    is_python = (
        "Python" in stack_languages
        or "FastAPI" in stack_frameworks
        or has_python_manifest
    )
    is_node = (
        "TypeScript" in stack_languages
        or "JavaScript" in stack_languages
        or "Node.js" in stack_frameworks
        or "Vue" in stack_frameworks
        or "React" in stack_frameworks
        or "package.json" in files
    )

    if missing_dockerfile:
        if is_python:
            install_lines = _python_dockerfile_install_lines(files)
            cmd = _extract_python_cmd_from_service(primary_local_service, port) or _infer_python_cmd_from_files(files, port)
            df = "\n".join(
                [
                    "FROM python:3.12-slim",
                    "WORKDIR /app",
                    "ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1",
                    *install_lines,
                    "RUN useradd --create-home appuser && chown -R appuser:appuser /app",
                    "USER appuser",
                    f"EXPOSE {port}",
                    f"CMD {json.dumps(cmd)}",
                    "",
                ]
            )
        elif is_node:
            df = _render_node_dockerfile(files, port)
        else:
            df = (
                "FROM alpine:3.20\n"
                "WORKDIR /app\n"
                "COPY . .\n"
                f"EXPOSE {port}\n"
                'CMD ["./start.sh"]\n'
            )
        templates.append(
            StarterTemplate(
                path="Dockerfile",
                reason="Container build definition required for first-time deployment.",
                content=df,
            )
        )

    if missing_dockerignore:
        templates.append(
            StarterTemplate(
                path=".dockerignore",
                reason="Exclude local virtualenvs, secrets, and git history from container builds.",
                content=(
                    ".git\n.venv\n__pycache__\n*.pyc\nnode_modules\n"
                    ".env\n.env.*\n!.env.example\ndist\nbuild\n"
                ),
            )
        )

    if missing_compose or missing_dotenv_example:
        auto_selections = [
            StarterDependencySelection(
                kind=dep.kind,
                mode="COMPOSE",
                service_name=(
                    f"{dep.default_service_name}-svc"
                    if dep.default_service_name == entry_service
                    else dep.default_service_name
                ),
                image=dep.default_image,
            )
            for dep in detected_dependencies
            if dep.detected
        ]
        starter_bundle = render_starter_compose_bundle(
            entry_service=entry_service,
            port=port,
            protection_level="STANDARD",
            dependencies=auto_selections,
        )
        if missing_compose:
            templates.append(
                StarterTemplate(
                    path="docker-compose.yml",
                    reason="compose_guard-compliant REPO_COMPOSE deployment manifest with persistent named volume.",
                    content=starter_bundle.compose_yaml,
                )
            )
        if missing_dotenv_example:
            templates.append(
                StarterTemplate(
                    path=".env.example",
                    reason="Document non-secret environment variable keys; keep real values only in AgentOpsFlow encrypted env_bundle.",
                    content=starter_bundle.dotenv_example,
                )
            )

    return templates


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
        p.endswith(("pyproject.toml", "package.json", "Pipfile")) or "requirements" in p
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
        p.rsplit("/", 1)[-1].startswith("Dockerfile") for p in repo.files
    ) or any("Dockerfile" in m for m in effective_stack.get("container_manifests", []))
    missing_df = not has_dockerfile
    checks.append(
        ReadinessCheckItem(
            id="dockerfile",
            category="cd",
            title="Dockerfile Packaging",
            status="PASS" if has_dockerfile else "BLOCKED",
            action_owner="NONE" if has_dockerfile else "AGENT_AUTO_FIX",
            summary=(
                "Dockerfile detected in repository."
                if has_dockerfile
                else "No Dockerfile detected. Add a minimal non-root Dockerfile with EXPOSE <port>."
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
