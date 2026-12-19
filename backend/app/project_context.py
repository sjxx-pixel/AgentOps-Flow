"""Minimal read-only ProjectContextReader (schema_version=1) at the application boundary.

Reuses public domain read operations across `projects`, `local_workspace`, and
Workspace egress metadata without introducing upward domain imports, Agent Memory
tables, MCP servers, or Knowledge connectors (ADR-0010, ADR-0013, ADR-0016).
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.context import AccessContext
from app.core.db import scoped
from app.core.eval_policy import is_local_endpoint
from app.core.redaction import Redactor
from app.domains.local_workspace import LocalWorkspace
from app.domains.projects import Projects
from app.domains.workspaces.governance import redactor_for
from app.models import EvalDataset, Workspace
from app.models.base import utcnow

ConsumerRole = Literal["local_dev_workspace"]

_ABS_PATH_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s\"']*|"
    r"\\\\[^\s\\\"']+\\[^\s\"']*|"
    r"(?<![A-Za-z0-9_.:])/(?:Users|home|root|etc|var|opt|srv|tmp|private|mnt|Volumes)/[^\s\"']*)",
    re.IGNORECASE,
)


def _scrub_text(value: str, redactor: Redactor) -> str:
    cleaned = _ABS_PATH_RE.sub("<path-omitted>", value)
    return redactor.redact(cleaned)


def _sanitize_repository_url(
    provider: str | None, repository_url: str | None, redactor: Redactor
) -> str | None:
    if not repository_url:
        return None
    if provider == "local":
        return "<local-git-repository>"
    parts = urlsplit(repository_url)
    if parts.scheme in {"http", "https"} and parts.hostname:
        netloc = parts.hostname
        if ":" in netloc:
            netloc = f"[{netloc}]"
        if parts.port:
            netloc = f"{netloc}:{parts.port}"
        safe_url = urlunsplit((parts.scheme, netloc, parts.path, "", ""))
        return _scrub_text(safe_url, redactor)
    return "<redacted-repository-url>"


def _extract_safe_str_list(source: Any, key: str, redactor: Redactor) -> list[str]:
    if not isinstance(source, dict):
        return []
    raw = source.get(key)
    if not isinstance(raw, list):
        return []
    return [_scrub_text(str(item), redactor) for item in raw[:32] if isinstance(item, str)]


def _extract_safe_external_deps(source: Any, redactor: Redactor) -> list[dict[str, str]]:
    if not isinstance(source, dict):
        return []
    raw = source.get("external_dependencies")
    if not isinstance(raw, list):
        return []
    result: list[dict[str, str]] = []
    for item in raw[:32]:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            result.append(
                {
                    "name": _scrub_text(item["name"], redactor),
                    "kind": _scrub_text(str(item.get("kind", "EXTERNAL")), redactor),
                    "source": _scrub_text(str(item.get("source", "")), redactor),
                }
            )
    return result


def _workspace_has_external_llm(db: Session, workspace_id: str) -> bool:
    settings = db.scalar(
        select(Workspace.model_settings_json).where(Workspace.id == workspace_id)
    )
    if not isinstance(settings, dict):
        return False
    profiles = settings.get("profiles")
    if isinstance(profiles, list):
        for profile in profiles:
            if not isinstance(profile, dict):
                continue
            endpoint = profile.get("endpoint")
            if (
                isinstance(endpoint, str)
                and endpoint.strip()
                and not profile.get("is_local")
                and not is_local_endpoint(endpoint)
            ):
                return True
        return False
    endpoint = settings.get("endpoint")
    return (
        isinstance(endpoint, str)
        and bool(endpoint.strip())
        and not is_local_endpoint(endpoint)
    )


class ProjectIdentityContext(BaseModel):
    project_id: str
    slug: str
    name: str
    status: str
    source_kind: Literal["LOCAL_ONLY", "GIT_BOUND"]
    provider: str | None = None
    repository_url: str | None = None
    default_branch: str | None = None
    has_git_credential: bool = False


class ProjectStackContext(BaseModel):
    commit_sha: str | None = None
    languages: list[str] = Field(default_factory=list)
    frameworks: list[str] = Field(default_factory=list)
    package_managers: list[str] = Field(default_factory=list)
    test_runners: list[str] = Field(default_factory=list)
    container_manifests: list[str] = Field(default_factory=list)
    compose_files: list[str] = Field(default_factory=list)
    compose_services: list[str] = Field(default_factory=list)
    container_port: int | None = None
    entry_service: str | None = None


class LocalServiceLaunchSummary(BaseModel):
    kind: str = "direct"
    executable: str
    args: list[str] = Field(default_factory=list)
    port: int
    shell: Literal[False] = False
    python_env: dict[str, str] | None = None
    script_name: str | None = None


class LocalServiceRuntimeSummary(BaseModel):
    runtime_id: str
    status: str
    health_status: str
    bind_address: str | None = None
    port: int | None = None
    failure_reason: str | None = None


class LocalServiceContext(BaseModel):
    service_id: str
    name: str
    service_kind: str
    relative_root: str
    confirmed: bool
    launch_profile: LocalServiceLaunchSummary
    health_probe: dict[str, Any] | None = None
    latest_runtime: LocalServiceRuntimeSummary | None = None


class LocalBindingContext(BaseModel):
    binding_id: str
    host_id: str
    host_name: str
    host_status: str
    host_os_family: str
    root_label: str
    root_revoked: bool
    relative_path: str
    discovery_digest: str | None = None
    detected_languages: list[str] = Field(default_factory=list)
    detected_frameworks: list[str] = Field(default_factory=list)
    detected_package_managers: list[str] = Field(default_factory=list)
    external_dependencies: list[dict[str, str]] = Field(default_factory=list)
    services: list[LocalServiceContext] = Field(default_factory=list)


class LocalWorkspaceSummaryContext(BaseModel):
    overall_status: str
    total_services: int
    confirmed_services: int
    running_services: int
    healthy_services: int
    unhealthy_services: int
    unknown_services: int
    active_endpoints: list[str] = Field(default_factory=list)


class ProjectContextProjection(BaseModel):
    identity: ProjectIdentityContext
    stack: ProjectStackContext
    local_workspace_summary: LocalWorkspaceSummaryContext
    local_bindings: list[LocalBindingContext] = Field(default_factory=list)
    capabilities: dict[str, str] = Field(
        default_factory=lambda: {"local_runtime_logs": "DISABLED"}
    )


class ProjectContextProvenance(BaseModel):
    digest_sha256: str
    project_version_no: int
    stack_commit_sha: str | None = None
    binding_digests: list[str] = Field(default_factory=list)
    generated_at: datetime


class ProjectContextEgress(BaseModel):
    external_llm_allowed: bool
    reason: str
    dataset_count: int
    restricted_dataset_count: int


class ProjectContextView(BaseModel):
    schema_version: Literal[1] = 1
    consumer_role: ConsumerRole = "local_dev_workspace"
    projection: ProjectContextProjection
    provenance: ProjectContextProvenance
    effective_egress: ProjectContextEgress


def _compute_egress(
    db: Session,
    ctx: AccessContext,
    *,
    project_id: str,
    project_status: str,
    stack_commit_sha: str | None,
    has_bindings: bool,
    missing_binding_digest: bool,
) -> ProjectContextEgress:
    dataset_flags = list(
        db.scalars(
            scoped(ctx, EvalDataset)
            .with_only_columns(EvalDataset.allow_external_llm)
            .where(EvalDataset.project_id == project_id)
        )
    )
    total = len(dataset_flags)
    restricted = sum(1 for allowed in dataset_flags if not allowed)
    if project_status != "ACTIVE":
        return ProjectContextEgress(
            external_llm_allowed=False,
            reason="PROJECT_ARCHIVED",
            dataset_count=total,
            restricted_dataset_count=restricted,
        )
    if restricted > 0:
        return ProjectContextEgress(
            external_llm_allowed=False,
            reason="DATASET_EGRESS_RESTRICTED",
            dataset_count=total,
            restricted_dataset_count=restricted,
        )
    if total == 0:
        return ProjectContextEgress(
            external_llm_allowed=False,
            reason="NO_EGRESS_AUTHORIZATION",
            dataset_count=0,
            restricted_dataset_count=0,
        )
    if missing_binding_digest or (not has_bindings and not stack_commit_sha):
        return ProjectContextEgress(
            external_llm_allowed=False,
            reason="MISSING_PROVENANCE_DIGEST",
            dataset_count=total,
            restricted_dataset_count=restricted,
        )
    if not _workspace_has_external_llm(db, ctx.workspace_id):
        return ProjectContextEgress(
            external_llm_allowed=False,
            reason="WORKSPACE_EXTERNAL_LLM_UNCONFIGURED",
            dataset_count=total,
            restricted_dataset_count=restricted,
        )
    return ProjectContextEgress(
        external_llm_allowed=True,
        reason="AUTHORIZED",
        dataset_count=total,
        restricted_dataset_count=restricted,
    )


def _build_local_binding_context(
    item, redactor: Redactor
) -> LocalBindingContext:
    services: list[LocalServiceContext] = []
    for svc_status in item.services:
        svc = svc_status.service
        lp = svc.launch_profile_json
        rt = svc_status.latest_runtime
        rt_summary = (
            LocalServiceRuntimeSummary(
                runtime_id=rt.id,
                status=rt.status,
                health_status=rt.health_status,
                bind_address=rt.port_lease.bind_address if rt.port_lease else None,
                port=rt.port_lease.port if rt.port_lease else None,
                failure_reason=rt.failure_reason,
            )
            if rt
            else None
        )
        py_env_raw = lp.get("python_env")
        py_env_safe: dict[str, str] | None = None
        if isinstance(py_env_raw, dict) and isinstance(py_env_raw.get("kind"), str):
            py_env_safe = {
                str(k): _scrub_text(str(v), redactor)
                for k, v in py_env_raw.items()
                if isinstance(k, str) and isinstance(v, str)
            }
        lp_kind = str(lp.get("kind") or "direct")
        lp_args = (
            ["run", _scrub_text(str(lp.get("script_name", "")), redactor)]
            if lp_kind == "package_script"
            else [_scrub_text(str(a), redactor) for a in lp.get("args", [])]
        )
        services.append(
            LocalServiceContext(
                service_id=svc.id,
                name=_scrub_text(svc.name, redactor),
                service_kind=svc.service_kind,
                relative_root=svc.relative_root,
                confirmed=svc.confirmed_at is not None,
                launch_profile=LocalServiceLaunchSummary(
                    kind=lp_kind,
                    executable=str(lp.get("executable", "")),
                    args=lp_args,
                    port=int(lp.get("port", 0)),
                    shell=False,
                    python_env=py_env_safe,
                    script_name=(
                        _scrub_text(str(lp["script_name"]), redactor)
                        if isinstance(lp.get("script_name"), str)
                        else None
                    ),
                ),
                health_probe=(
                    svc.health_probe_json.model_dump(mode="json")
                    if svc.health_probe_json
                    else None
                ),
                latest_runtime=rt_summary,
            )
        )
    evidence = item.binding.local_stack_evidence_json
    return LocalBindingContext(
        binding_id=item.binding.id,
        host_id=item.binding.host_id,
        host_name=_scrub_text(item.host_name, redactor),
        host_status=item.host_status,
        host_os_family=item.host_os_family,
        root_label=_scrub_text(item.root_display_label, redactor),
        root_revoked=item.root_revoked_at is not None,
        relative_path=item.binding.relative_path,
        discovery_digest=item.binding.discovery_digest,
        detected_languages=_extract_safe_str_list(evidence, "languages", redactor),
        detected_frameworks=_extract_safe_str_list(evidence, "frameworks", redactor),
        detected_package_managers=_extract_safe_str_list(
            evidence, "package_managers", redactor
        ),
        external_dependencies=_extract_safe_external_deps(evidence, redactor),
        services=services,
    )


def read_project_context(
    db: Session,
    state: Any,
    ctx: AccessContext,
    project_id: str,
    projects: Projects,
    *,
    consumer_role: ConsumerRole = "local_dev_workspace",
) -> ProjectContextView:
    """Return a workspace-scoped, secret-free, fail-closed Project Context (v1)."""
    project = projects.get(ctx, project_id)
    stack = projects.get_stack(ctx, project_id)
    workspace_view = LocalWorkspace(db).project_workspace(ctx, project_id)
    redactor = redactor_for(state, ctx)

    source_kind: Literal["LOCAL_ONLY", "GIT_BOUND"] = (
        "GIT_BOUND" if project.provider is not None else "LOCAL_ONLY"
    )
    identity = ProjectIdentityContext(
        project_id=project.id,
        slug=project.slug,
        name=_scrub_text(project.name, redactor),
        status=project.status,
        source_kind=source_kind,
        provider=project.provider,
        repository_url=_sanitize_repository_url(
            project.provider, project.repository_url, redactor
        ),
        default_branch=project.default_branch,
        has_git_credential=project.credential_id is not None,
    )
    eff = stack.effective
    stack_ctx = ProjectStackContext(
        commit_sha=stack.commit_sha,
        languages=[_scrub_text(v, redactor) for v in eff.languages],
        frameworks=[_scrub_text(v, redactor) for v in eff.frameworks],
        package_managers=[_scrub_text(v, redactor) for v in eff.package_managers],
        test_runners=[_scrub_text(v, redactor) for v in eff.test_runners],
        container_manifests=[_scrub_text(v, redactor) for v in eff.container_manifests],
        compose_files=[_scrub_text(v, redactor) for v in eff.compose_files],
        compose_services=[_scrub_text(v, redactor) for v in eff.compose_services],
        container_port=eff.container_port if project.stack_profile_json else None,
        entry_service=(
            _scrub_text(eff.entry_service, redactor) if eff.entry_service else None
        ),
    )
    local_bindings = [
        _build_local_binding_context(item, redactor) for item in workspace_view.bindings
    ]
    summary = workspace_view.summary
    projection = ProjectContextProjection(
        identity=identity,
        stack=stack_ctx,
        local_workspace_summary=LocalWorkspaceSummaryContext(
            overall_status=summary.overall_status,
            total_services=summary.total_services,
            confirmed_services=summary.confirmed_services,
            running_services=summary.running_services,
            healthy_services=summary.healthy_services,
            unhealthy_services=summary.unhealthy_services,
            unknown_services=summary.unknown_services,
            active_endpoints=list(summary.active_endpoints),
        ),
        local_bindings=local_bindings,
    )
    binding_digests = [
        b.discovery_digest for b in local_bindings if b.discovery_digest is not None
    ]
    egress = _compute_egress(
        db,
        ctx,
        project_id=project.id,
        project_status=project.status,
        stack_commit_sha=stack.commit_sha,
        has_bindings=bool(local_bindings),
        missing_binding_digest=any(b.discovery_digest is None for b in local_bindings),
    )
    canonical = json.dumps(
        {
            "schema_version": 1,
            "consumer_role": consumer_role,
            "projection": projection.model_dump(mode="json"),
            "effective_egress": egress.model_dump(mode="json"),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()
    return ProjectContextView(
        schema_version=1,
        consumer_role=consumer_role,
        projection=projection,
        provenance=ProjectContextProvenance(
            digest_sha256=digest,
            project_version_no=project.version_no,
            stack_commit_sha=stack.commit_sha,
            binding_digests=binding_digests,
            generated_at=utcnow(),
        ),
        effective_egress=egress,
    )
