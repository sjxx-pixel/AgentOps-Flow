"""Readiness Pydantic views, repository/snapshot manifest scanners, and env-key extractors."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
import re
from typing import Any, Literal

from pydantic import BaseModel, Field
import yaml  # type: ignore[import-untyped]

from app.adapters.protocols import ArtifactRef, RepoRef, SourceFile
from app.core.context import AccessContext
from app.core.errors import ServiceError
from app.core.redaction import Redactor
from app.domains.projects import (
    read_snapshot_readiness_bundle,
)
from app.models import (
    DeploymentEnvironment,
    Project,
)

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
    if dotenv_example is None and compose_path and "/" in compose_path:
        c_dir = compose_path.rsplit("/", 1)[0]
        dotenv_example = files.get(f"{c_dir}/.env.example") or files.get(
            f"{c_dir}/.env.sample"
        )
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
    if dotenv_example is None and compose_path and "/" in compose_path:
        c_dir = compose_path.rsplit("/", 1)[0]
        dotenv_example = _safe_read_text(
            state.git, ctx, repo, sha, f"{c_dir}/.env.example"
        ) or _safe_read_text(state.git, ctx, repo, sha, f"{c_dir}/.env.sample")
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


def _is_explicit_placeholder_value(val: str) -> bool:
    if not val:
        return False
    if val in _PLACEHOLDER_VALUES or val.startswith("<") or "your_" in val or "your-" in val:
        return True
    return bool(re.fullmatch(r"sk-[x*_-]{3,}", val))


def _extract_required_env_keys(
    compose_text: str | None, dotenv_example_text: str | None
) -> tuple[list[str], list[str]]:
    """Return (required_keys, optional_defaulted_keys) declared in Compose or .env.example."""
    compose_strict_req: set[str] = set()
    compose_bare: set[str] = set()
    compose_optional: set[str] = set()
    if compose_text:
        for match in _COMPOSE_VAR_RE.finditer(compose_text):
            var_name, op = match.group(1), match.group(2)
            if var_name.upper() in _IGNORED_ENV_VARS:
                continue
            if op in (":-", "-"):
                compose_optional.add(var_name)
            elif op in (":?", "?"):
                compose_strict_req.add(var_name)
            else:
                compose_bare.add(var_name)
    compose_bare -= compose_strict_req | compose_optional

    dotenv_placeholder: set[str] = set()
    dotenv_empty: set[str] = set()
    dotenv_concrete: set[str] = set()
    if dotenv_example_text:
        for raw_line in dotenv_example_text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            m = _DOTENV_LINE_RE.match(line)
            if not m:
                continue
            var_name = m.group(1)
            if var_name.upper() in _IGNORED_ENV_VARS:
                continue
            val = m.group(2).strip().strip("'\"").lower()
            if not val:
                dotenv_empty.add(var_name)
            elif _is_explicit_placeholder_value(val):
                dotenv_placeholder.add(var_name)
            else:
                dotenv_concrete.add(var_name)

    required: set[str] = set(compose_strict_req)
    # Explicit placeholder values in .env.example require user replacement unless Compose already provides a fallback default.
    required |= dotenv_placeholder - compose_optional
    # Bare ${VAR} in Compose without a :- default is required unless .env.example explicitly documents VAR= (empty optional pass-through).
    required |= compose_bare - dotenv_empty
    optional = (compose_optional | dotenv_empty | dotenv_concrete) - required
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

