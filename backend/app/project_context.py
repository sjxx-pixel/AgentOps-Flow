"""Role-scoped read-only ProjectContextReader at the application composition boundary.

Aggregates read-only facts across `projects`, `local_workspace`, `knowledge`,
`evaluations`, and Workspace egress metadata without adding upward domain imports
(ADR-0010, ADR-0013, ADR-0016).
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.context import AccessContext
from app.core.db import scoped
from app.core.redaction import Redactor
from app.domains.evaluations.egress import (
    TransitiveEgressDecision as ProjectContextEgress,
    evaluate_transitive_egress as evaluate_transitive_egress,
    sources_allow_external_llm,
)
from app.domains.local_workspace import LocalWorkspace
from app.domains.projects import Projects, latest_snapshot, list_notes
from app.domains.workspaces.governance import redactor_for
from app.models import (
    EvalCase,
    EvalCaseResult,
    EvalDataset,
    EvalDatasetVersion,
    EvalRun,
    KnowledgeSnapshot,
)
from app.models.base import utcnow

ConsumerRole = Literal["local_dev_workspace", "test_design", "judge", "diagnostics"]

_ABS_PATH_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s\"']*|"
    r"\\\\[^\s\\\"']+\\[^\s\"']*|"
    r"(?<![A-Za-z0-9_.:])/(?:Users|home|root|etc|var|opt|srv|tmp|private|mnt|Volumes)/[^\s\"']*)",
    re.IGNORECASE,
)


def _scrub_text(value: str, redactor: Redactor) -> str:
    cleaned = _ABS_PATH_RE.sub("<path-omitted>", value)
    return redactor.redact(cleaned)


def _scrub_json(value: Any, redactor: Redactor) -> Any:
    if isinstance(value, str):
        return _scrub_text(value, redactor)
    if isinstance(value, dict):
        return {
            _scrub_text(str(k), redactor): _scrub_json(v, redactor)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_scrub_json(item, redactor) for item in value]
    return value


_SCP_GIT_RE = re.compile(r"^([A-Za-z0-9._-]+)@([A-Za-z0-9.-]+):([^?\s#]+)$")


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
    if parts.scheme == "ssh" and parts.hostname:
        host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
        netloc = f"{parts.username}@{host}" if parts.username else host
        if parts.port:
            netloc = f"{netloc}:{parts.port}"
        safe_url = urlunsplit(("ssh", netloc, parts.path, "", ""))
        return _scrub_text(safe_url, redactor)
    scp_match = _SCP_GIT_RE.fullmatch(repository_url.strip())
    if scp_match:
        user, host, path = scp_match.groups()
        safe_url = f"ssh://{user}@{host}/{path.lstrip('/')}"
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


class LatestSourceSnapshotContext(BaseModel):
    snapshot_id: str
    content_sha256: str
    origin: str
    file_count: int
    size_bytes: int
    label: str | None = None
    has_jenkinsfile: bool = False
    created_at: datetime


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
    latest_source_snapshot: LatestSourceSnapshotContext | None = None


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


class ContextNoteProjection(BaseModel):
    note_id: str
    kind: str
    title: str
    body_json: dict[str, Any]
    sensitivity_level: str
    allow_external_llm: bool
    content_sha256: str
    reviewed_by: str | None = None


class KnowledgeSnapshotProjection(BaseModel):
    snapshot_id: str
    source_id: str
    authority_tier: str
    sensitivity_level: str
    allow_external_llm: bool
    version_strength: str
    coverage_status: str
    captured_item_count: int
    content_sha256: str
    limitation_badges: list[str] = Field(default_factory=list)


class FailureCategorySummary(BaseModel):
    category: str
    failed_count: int


class ProjectContextProjection(BaseModel):
    identity: ProjectIdentityContext
    stack: ProjectStackContext
    local_workspace_summary: LocalWorkspaceSummaryContext
    local_bindings: list[LocalBindingContext] = Field(default_factory=list)
    capabilities: dict[str, str] = Field(
        default_factory=lambda: {"local_runtime_logs": "BOUNDED_REDACTED"}
    )
    approved_notes: list[ContextNoteProjection] = Field(default_factory=list)
    knowledge_snapshots: list[KnowledgeSnapshotProjection] = Field(default_factory=list)
    failure_categories: list[FailureCategorySummary] = Field(default_factory=list)


class ProjectContextProvenance(BaseModel):
    digest_sha256: str
    project_version_no: int
    stack_commit_sha: str | None = None
    binding_digests: list[str] = Field(default_factory=list)
    note_digests: list[str] = Field(default_factory=list)
    knowledge_snapshot_digests: list[str] = Field(default_factory=list)
    generated_at: datetime


class ProjectContextView(BaseModel):
    schema_version: Literal[1] = 1
    consumer_role: ConsumerRole = "local_dev_workspace"
    projection: ProjectContextProjection
    provenance: ProjectContextProvenance
    effective_egress: ProjectContextEgress


def _build_local_binding_context(item, redactor: Redactor) -> LocalBindingContext:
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


_SUT_ORIGIN_MARKERS = frozenset(
    {
        "T5",
        "SUT_DERIVED",
        "SUT_README",
        "SUT_PROMPT",
        "SUT_OUTPUT",
        "SUT_CODE",
        "SUT_BEHAVIOR",
        "SUT_CONFIG",
    }
)


def _is_sut_origin_snapshot_row(snap: KnowledgeSnapshot) -> bool:
    if snap.authority_tier == "T5":
        return True
    prov = snap.provenance_json if isinstance(snap.provenance_json, dict) else {}
    origin = str(prov.get("origin_kind") or prov.get("source_origin") or "").upper()
    return origin in _SUT_ORIGIN_MARKERS


def _is_sut_origin_note(note: Any) -> bool:
    body = note.body_json if isinstance(note.body_json, dict) else {}
    if str(body.get("authority_tier") or "").upper() == "T5":
        return True
    if str(body.get("origin_kind") or body.get("source_origin") or "").upper() in _SUT_ORIGIN_MARKERS:
        return True
    for ref in note.source_refs_json or ():
        if not isinstance(ref, dict):
            continue
        if str(ref.get("authority_tier") or "").upper() == "T5":
            return True
        if str(ref.get("origin_kind") or ref.get("source_origin") or "").upper() in _SUT_ORIGIN_MARKERS:
            return True
    return False


def _role_notes(
    db: Session,
    ctx: AccessContext,
    project_id: str,
    consumer_role: ConsumerRole,
    redactor: Redactor,
) -> list[ContextNoteProjection]:
    if consumer_role == "local_dev_workspace":
        return []
    allowed_kinds: set[str] | None = None
    if consumer_role == "judge":
        allowed_kinds = {"SPEC", "RULE", "CONSTRAINT"}
    elif consumer_role == "diagnostics":
        allowed_kinds = {"LESSON", "RULE", "CONSTRAINT"}
    notes = list_notes(db, ctx, project_id, approved_only=True)
    result: list[ContextNoteProjection] = []
    for n in notes:
        if allowed_kinds is not None and n.kind not in allowed_kinds:
            continue
        if consumer_role == "test_design" and _is_sut_origin_note(n):
            continue
        result.append(
            ContextNoteProjection(
                note_id=n.id,
                kind=n.kind,
                title=_scrub_text(n.title, redactor),
                body_json=_scrub_json(n.body_json, redactor),
                sensitivity_level=n.sensitivity_level,
                allow_external_llm=n.allow_external_llm,
                content_sha256=n.content_sha256,
                reviewed_by=n.reviewed_by,
            )
        )
    return result


def _role_snapshots(
    db: Session,
    ctx: AccessContext,
    project_id: str,
    consumer_role: ConsumerRole,
) -> list[KnowledgeSnapshotProjection]:
    if consumer_role == "local_dev_workspace":
        return []
    rows = list(
        db.scalars(
            scoped(ctx, KnowledgeSnapshot)
            .where(
                (KnowledgeSnapshot.project_id == project_id)
                | (KnowledgeSnapshot.project_id.is_(None))
            )
            .order_by(KnowledgeSnapshot.created_at.desc(), KnowledgeSnapshot.id.desc())
            .limit(32)
        )
    )
    if consumer_role == "test_design":
        rows = [row for row in rows if not _is_sut_origin_snapshot_row(row)]
    return [
        KnowledgeSnapshotProjection(
            snapshot_id=row.id,
            source_id=row.source_id,
            authority_tier=row.authority_tier,
            sensitivity_level=row.sensitivity_level,
            allow_external_llm=row.allow_external_llm,
            version_strength=row.version_strength,
            coverage_status=row.coverage_status,
            captured_item_count=row.captured_item_count,
            content_sha256=row.content_sha256,
            limitation_badges=list(row.limitation_badges_json or []),
        )
        for row in rows
    ]


def _role_failure_categories(
    db: Session,
    ctx: AccessContext,
    project_id: str,
    consumer_role: ConsumerRole,
) -> list[FailureCategorySummary]:
    """Summarize historical failure categories while strictly excluding restricted-egress sources (F-03)."""
    if consumer_role not in {"test_design", "diagnostics"}:
        return []
    effective_status = func.coalesce(EvalCaseResult.derived_status, EvalCaseResult.status)
    rows = db.execute(
        select(
            EvalCase.category,
            EvalDataset.allow_external_llm,
            EvalDatasetVersion.approval_manifest_json,
            EvalRun.reference_knowledge_snapshot_id,
            EvalRun.runtime_knowledge_snapshot_id,
        )
        .select_from(EvalCaseResult)
        .join(
            EvalRun,
            (EvalRun.workspace_id == EvalCaseResult.workspace_id)
            & (EvalRun.id == EvalCaseResult.eval_run_id),
        )
        .join(
            EvalCase,
            (EvalCase.workspace_id == EvalCaseResult.workspace_id)
            & (EvalCase.id == EvalCaseResult.case_id),
        )
        .join(
            EvalDatasetVersion,
            (EvalDatasetVersion.workspace_id == EvalRun.workspace_id)
            & (EvalDatasetVersion.id == EvalRun.dataset_version_id),
        )
        .join(
            EvalDataset,
            (EvalDataset.workspace_id == EvalDatasetVersion.workspace_id)
            & (EvalDataset.id == EvalDatasetVersion.dataset_id),
        )
        .where(
            EvalCaseResult.workspace_id == ctx.workspace_id,
            EvalRun.project_id == project_id,
            effective_status.in_(("FAIL", "ERROR")),
        )
    ).all()
    if not rows:
        return []
    snap_ids = {
        sid
        for _, _, _, ref_id, rt_id in rows
        for sid in (ref_id, rt_id)
        if isinstance(sid, str) and sid
    }
    snap_allow: dict[str, bool] = {}
    if snap_ids:
        for sid, allowed in db.execute(
            select(KnowledgeSnapshot.id, KnowledgeSnapshot.allow_external_llm).where(
                KnowledgeSnapshot.workspace_id == ctx.workspace_id,
                KnowledgeSnapshot.id.in_(snap_ids),
            )
        ).all():
            snap_allow[str(sid)] = bool(allowed)
    counts: dict[str, int] = {}
    for cat, ds_allow, manifest, ref_id, rt_id in rows:
        snap_flags = [
            snap_allow.get(str(sid), False)
            for sid in (ref_id, rt_id)
            if sid
        ]
        if not sources_allow_external_llm(
            dataset_allow=bool(ds_allow),
            approval_manifest=manifest if isinstance(manifest, dict) else None,
            snapshot_allows=snap_flags,
        ):
            continue
        key = str(cat)
        counts[key] = counts.get(key, 0) + 1
    ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:20]
    return [
        FailureCategorySummary(category=cat, failed_count=cnt)
        for cat, cnt in ordered
    ]


def read_project_context(
    db: Session,
    state: Any,
    ctx: AccessContext,
    project_id: str,
    projects: Projects,
    *,
    consumer_role: ConsumerRole = "local_dev_workspace",
) -> ProjectContextView:
    """Return a workspace-scoped, secret-free, role-projected Project Context."""
    project = projects.get(ctx, project_id)
    stack = projects.get_stack(ctx, project_id)
    workspace_view = LocalWorkspace(db).project_workspace(ctx, project_id)
    redactor = redactor_for(state, ctx)

    latest_snap = latest_snapshot(db, ctx, project.id)
    latest_snap_ctx = (
        LatestSourceSnapshotContext(
            snapshot_id=latest_snap.id,
            content_sha256=latest_snap.content_sha256,
            origin=latest_snap.origin,
            file_count=latest_snap.file_count,
            size_bytes=latest_snap.size_bytes,
            label=(
                _scrub_text(latest_snap.label, redactor)
                if latest_snap.label
                else None
            ),
            has_jenkinsfile=bool(
                (latest_snap.metadata_json or {}).get("has_jenkinsfile")
            ),
            created_at=latest_snap.created_at,
        )
        if latest_snap is not None
        else None
    )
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
        latest_source_snapshot=latest_snap_ctx,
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
    approved_notes = _role_notes(db, ctx, project.id, consumer_role, redactor)
    snapshots = _role_snapshots(db, ctx, project.id, consumer_role)
    failure_categories = _role_failure_categories(db, ctx, project.id, consumer_role)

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
        approved_notes=approved_notes,
        knowledge_snapshots=snapshots,
        failure_categories=failure_categories,
    )
    binding_digests = [
        b.discovery_digest for b in local_bindings if b.discovery_digest is not None
    ]
    note_digests = [n.content_sha256 for n in approved_notes]
    snap_digests = [s.content_sha256 for s in snapshots]

    egress = evaluate_transitive_egress(
        db,
        ctx,
        project_id=project.id,
        project_status=project.status,
        stack_commit_sha=stack.commit_sha,
        has_bindings=bool(local_bindings),
        missing_binding_digest=any(b.discovery_digest is None for b in local_bindings),
        knowledge_snapshot_ids=[s.snapshot_id for s in snapshots] if consumer_role != "local_dev_workspace" else None,
        note_ids=[n.note_id for n in approved_notes] if consumer_role != "local_dev_workspace" else None,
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
            note_digests=note_digests,
            knowledge_snapshot_digests=snap_digests,
            generated_at=utcnow(),
        ),
        effective_egress=egress,
    )
