"""Validate confirmed services and reserve their ports without executing host code."""

from dataclasses import asdict, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.adapters.protocols import RuntimeLaunchSpec
from app.core.config import Settings as Settings
from app.core.context import AccessContext
from app.core.db import exec_rowcount, immediate_write_transaction, one, scoped
from app.core.errors import ServiceError, missing
from app.core.idempotency import Acceptance, IdempotencyService
from app.domains.audit import append
from app.domains.projects import load_project, require_operator
from app.models import (
    AuthorizedRoot,
    DevelopmentHost,
    DevelopmentHostCommand,
    DevelopmentRuntime,
    DevelopmentService,
    LocalProjectBinding,
    PortLease,
    Project,
)
from app.models.base import new_id, utcnow
from app.schemas import local_workspace as schemas

from .ownership import (
    assert_no_directory_conflicts as assert_no_directory_conflicts,
    evaluate_directory_statuses,
    extract_trusted_directory_identity,
    normalize_relative_path as normalize_relative_path,
)
from .reconciler import disconnected
from .runtime_logs import delete_runtime_logs, read_runtime_logs
from .state_machine import TERMINAL
from .state_machine import set_health as set_health
from .state_machine import transition as transition
from .compose_deps_ops import _LocalWorkspaceComposeMixin
from .launch_profile import (
    BLOCKED_ENV_KEYS as BLOCKED_ENV_KEYS,
    CONDA_ENV_RE as CONDA_ENV_RE,
    ENV_VAR_KEY_RE as ENV_VAR_KEY_RE,
    SCRIPT_NAME_RE as SCRIPT_NAME_RE,
    SHA256_RE as SHA256_RE,
    SHELL_META_RE as SHELL_META_RE,
    _WIN_ABS_VENV_RE as _WIN_ABS_VENV_RE,
    _bind_addrs_conflict as _bind_addrs_conflict,
    _endpoint_url as _endpoint_url,
    _explicit_script_port as _explicit_script_port,
    _explicit_vite_port as _explicit_vite_port,
    _extract_flag_port as _extract_flag_port,
    _invalid_profile as _invalid_profile,
    _overall_workspace_status as _overall_workspace_status,
    _validate_bind_address as _validate_bind_address,
    _validate_env_vars as _validate_env_vars,
    _validate_external_venv_path as _validate_external_venv_path,
    _validate_extra_args as _validate_extra_args,
    _validate_package_script_profile as _validate_package_script_profile,
    _validate_python_env as _validate_python_env,
    classify_port_override as classify_port_override,
    validate_launch_profile as validate_launch_profile,
    validate_launch_profile_full as validate_launch_profile_full,
)
from .lifecycle_ops import _LocalWorkspaceLifecycleMixin


class LocalWorkspace(_LocalWorkspaceComposeMixin, _LocalWorkspaceLifecycleMixin):
    def __init__(self, db: Session, artifacts_root: Path | None = None):
        self.db = db
        self.artifacts_root = artifacts_root

    def _lock_service_hierarchy(
        self,
        ctx: AccessContext,
        service_id: str,
        *,
        project_shared: bool = True,
        binding_shared: bool = True,
        service_shared: bool = False,
    ) -> tuple[Project, LocalProjectBinding, DevelopmentService]:
        """Acquire locks in canonical order: Project -> LocalProjectBinding -> DevelopmentService."""
        svc_peek = self.get(ctx, DevelopmentService, service_id)
        bind_peek = self.get(ctx, LocalProjectBinding, svc_peek.binding_id)
        project = load_project(
            self.db, ctx, bind_peek.project_id, lock=True, shared=project_shared
        )
        binding: LocalProjectBinding = one(
            self.db,
            scoped(ctx, LocalProjectBinding)
            .where(LocalProjectBinding.id == bind_peek.id)
            .with_for_update(read=binding_shared)
            .execution_options(populate_existing=True),
        )
        service: DevelopmentService = one(
            self.db,
            scoped(ctx, DevelopmentService)
            .where(DevelopmentService.id == service_id)
            .with_for_update(read=service_shared)
            .execution_options(populate_existing=True),
        )
        if binding.project_id != project.id or service.binding_id != binding.id:
            raise ServiceError(409, "SERVICE_CHANGED", "Service binding changed concurrently")
        return project, binding, service

    def lock_project_resources(self, ctx: AccessContext, project_id: str) -> None:
        """Lock project's local bindings and services in canonical ID order (after Project lock)."""
        binding_ids = list(
            self.db.scalars(
                scoped(ctx, LocalProjectBinding)
                .with_only_columns(LocalProjectBinding.id)
                .where(LocalProjectBinding.project_id == project_id)
                .order_by(LocalProjectBinding.id)
                .with_for_update()
            )
        )
        if binding_ids:
            list(
                self.db.scalars(
                    scoped(ctx, DevelopmentService)
                    .with_only_columns(DevelopmentService.id)
                    .where(DevelopmentService.binding_id.in_(binding_ids))
                    .order_by(DevelopmentService.id)
                    .with_for_update()
                )
            )

    def _confirmed_service(
        self, ctx: AccessContext, service_id: str
    ) -> tuple[DevelopmentHost, RuntimeLaunchSpec]:
        project, binding, service = self._lock_service_hierarchy(
            ctx,
            service_id,
            project_shared=True,
            binding_shared=True,
            service_shared=True,
        )
        if project.status == "ARCHIVED":
            raise ServiceError(
                409, "PROJECT_ARCHIVED", "Archived project cannot start services"
            )
        host: DevelopmentHost = one(
            self.db,
            scoped(ctx, DevelopmentHost)
            .where(DevelopmentHost.id == binding.host_id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True),
        )
        root = self.db.scalar(
            select(AuthorizedRoot)
            .where(
                AuthorizedRoot.workspace_id == ctx.workspace_id,
                AuthorizedRoot.host_id == host.id,
                AuthorizedRoot.id == binding.authorized_root_id,
            )
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        if root is None:
            raise missing()
        if root.revoked_at is not None:
            raise ServiceError(409, "ROOT_REVOKED", "Authorized Root was revoked")
        if host.status != "ONLINE" or not host.host_fingerprint:
            raise ServiceError(
                409, "HOST_UNAVAILABLE", "An identified online host is required"
            )
        if service.confirmed_by is None or service.confirmed_at is None:
            raise ServiceError(
                409, "SERVICE_UNCONFIRMED", "Confirm the service before launch"
            )
        executable, args, port, meta = validate_launch_profile_full(
            service.launch_profile_json
        )
        return host, RuntimeLaunchSpec(
            host_id=host.id,
            opaque_root_key=root.opaque_root_key,
            relative_path=normalize_relative_path(binding.relative_path),
            service_id=service.id,
            service_version=service.version_no,
            relative_root=normalize_relative_path(service.relative_root),
            executable=executable,
            args=args,
            port=port,
            bind_address=meta["bind_address"],
            kind=meta["kind"] or "direct",
            python_env_kind=meta["python_env_kind"],
            python_env_target=meta["python_env_target"],
            script_name=meta["script_name"],
            script_sha256=meta["script_sha256"],
            reload=bool(meta["reload"]),
            extra_args=meta["extra_args"],
            env_vars=meta["env_vars"],
        )

    def reserve_port(
        self,
        ctx: AccessContext,
        runtime_id: str,
        leased_until: datetime,
        *,
        bind_address: str | None = None,
        override_port: int | None = None,
    ) -> RuntimeLaunchSpec:
        """Reserve in the caller's intent transaction. Never reclaim on timeout alone."""
        require_operator(ctx)
        runtime: DevelopmentRuntime = one(
            self.db,
            scoped(ctx, DevelopmentRuntime)
            .where(DevelopmentRuntime.id == runtime_id)
            .with_for_update()
            .execution_options(populate_existing=True),
        )
        host, spec = self._confirmed_service(ctx, runtime.service_id)
        if runtime.host_id != host.id or runtime.status != "STARTING":
            raise ServiceError(
                409,
                "INVALID_RUNTIME",
                "Expected a starting runtime on the service host",
            )
        if leased_until.utcoffset() is None or leased_until <= utcnow():
            raise ServiceError(
                422, "INVALID_LEASE", "Expected a future port lease expiry"
            )
        effective_bind = _validate_bind_address(
            bind_address if bind_address is not None else spec.bind_address
        )
        if override_port is not None:
            if type(override_port) is not int or not 1 <= override_port <= 65535:
                raise ServiceError(422, "INVALID_PORT", "Expected a valid TCP port")
            if override_port != spec.port:
                service = self.get(ctx, DevelopmentService, runtime.service_id)
                capability = classify_port_override(
                    service.launch_profile_json, service.service_kind
                )
                if not capability.supported:
                    raise ServiceError(
                        422,
                        "PORT_OVERRIDE_UNSUPPORTED",
                        "Launch profile fixes its port and does not support temporary port override",
                    )
                spec = replace(spec, port=override_port)
        spec = replace(spec, bind_address=effective_bind)
        if override_port is not None and runtime.target_port != spec.port:
            runtime.target_port = spec.port
        # Check overlapping leases (e.g. 0.0.0.0 vs 127.0.0.1 or Tailscale IP on the same port).
        existing_leases = list(
            self.db.scalars(
                scoped(ctx, PortLease).where(
                    PortLease.port == spec.port,
                    PortLease.protocol == "tcp",
                    (PortLease.host_id == host.id)
                    | (PortLease.host_fingerprint == host.host_fingerprint),
                )
            )
        )
        for existing in existing_leases:
            if _bind_addrs_conflict(spec.bind_address, existing.bind_address):
                raise ServiceError(
                    409, "PORT_LEASE_CONFLICT", "Host port is already reserved"
                )
        self.db.add(
            PortLease(
                workspace_id=ctx.workspace_id,
                host_id=host.id,
                host_fingerprint=host.host_fingerprint,
                bind_address=spec.bind_address,
                port=spec.port,
                protocol="tcp",
                runtime_id=runtime.id,
                leased_until=leased_until,
            )
        )
        self.db.flush()
        return spec

    def get(
        self, ctx: AccessContext, model: Any, identifier: str, *, lock: bool = False
    ) -> Any:
        query = scoped(ctx, model).where(model.id == identifier)
        return one(self.db, query.with_for_update() if lock else query)

    def _save(self, ctx: AccessContext, row: Any, action: str, view: Any) -> Any:
        self.db.add(row)
        self.db.flush()
        append(self.db, ctx, action, row.__tablename__, row.id)
        result = view.model_validate(row)
        self.db.commit()
        return result

    def _versioned(
        self, ctx: AccessContext, model: Any, identifier: str, version: int
    ) -> Any:
        require_operator(ctx)
        row = self.get(ctx, model, identifier, lock=True)
        if version != row.version_no:
            raise ServiceError(409, "STALE_VERSION", "Resource changed concurrently")
        return row

    def hosts(self, ctx: AccessContext) -> list[schemas.HostView]:
        return [
            schemas.HostView.model_validate(row)
            for row in self.db.scalars(scoped(ctx, DevelopmentHost))
        ]

    def roots(
        self, ctx: AccessContext, host_id: str
    ) -> list[schemas.AuthorizedRootView]:
        query = scoped(ctx, AuthorizedRoot).where(AuthorizedRoot.host_id == host_id)
        return [
            schemas.AuthorizedRootView.model_validate(row)
            for row in self.db.scalars(query)
        ]

    def list_bindings(
        self,
        ctx: AccessContext,
        *,
        project_id: str | None = None,
        host_id: str | None = None,
    ) -> list[schemas.LocalProjectBindingView]:
        query = scoped(ctx, LocalProjectBinding)
        if project_id is not None:
            load_project(self.db, ctx, project_id)
            query = query.where(LocalProjectBinding.project_id == project_id)
        if host_id is not None:
            self.get(ctx, DevelopmentHost, host_id)
            query = query.where(LocalProjectBinding.host_id == host_id)
        rows = list(
            self.db.scalars(
                query.order_by(
                    LocalProjectBinding.created_at.desc(), LocalProjectBinding.id.desc()
                )
            )
        )
        proj_ids = list({r.project_id for r in rows})
        proj_map: dict[str, Project] = (
            {
                p.id: p
                for p in self.db.scalars(
                    scoped(ctx, Project).where(Project.id.in_(proj_ids))
                )
            }
            if proj_ids
            else {}
        )
        views: list[schemas.LocalProjectBindingView] = []
        for row in rows:
            view = schemas.LocalProjectBindingView.model_validate(row)
            proj = proj_map.get(row.project_id)
            if proj is not None:
                view.project_name = proj.name
                view.project_status = proj.status
            views.append(view)
        return views

    def check_directory_conflicts(
        self,
        ctx: AccessContext,
        root_id: str,
        data: schemas.DirectoryConflictCheckRequest,
    ) -> schemas.DirectoryConflictCheckResponse:
        root = self.get(ctx, AuthorizedRoot, root_id)
        host = self.get(ctx, DevelopmentHost, root.host_id)
        cmd_id = str(data.discovery_command_id) if data.discovery_command_id else None
        candidates: list[tuple[str, dict[str, Any] | None]] = []
        for raw_rel in data.relative_paths:
            norm = normalize_relative_path(raw_rel)
            ident = extract_trusted_directory_identity(
                self.db,
                ctx,
                cmd_id,
                host=host,
                root=root,
                relative_path=norm,
            )
            candidates.append((norm, ident))
        statuses = evaluate_directory_statuses(self.db, ctx, host, root, candidates)
        return schemas.DirectoryConflictCheckResponse(statuses=statuses)

    def _enrich_runtime_view(
        self,
        row: DevelopmentRuntime,
        lease: schemas.LeaseView | None,
        configured_port: int | None,
    ) -> schemas.DevelopmentRuntimeView:
        view = schemas.DevelopmentRuntimeView.model_validate(row)
        view.port_lease = lease
        view.configured_port = configured_port
        view.target_port = row.target_port or (lease.port if lease else configured_port)
        view.observed_port = row.observed_port
        view.is_temporary_port = bool(
            view.target_port is not None
            and configured_port is not None
            and view.target_port != configured_port
        )
        return view

    def _latest_runtimes(
        self,
        ctx: AccessContext,
        service_ids: list[str],
        configured_ports: dict[str, int | None] | None = None,
    ) -> dict[str, schemas.DevelopmentRuntimeView]:
        if not service_ids:
            return {}
        rows = list(
            self.db.scalars(
                scoped(ctx, DevelopmentRuntime)
                .where(DevelopmentRuntime.service_id.in_(service_ids))
                .order_by(
                    DevelopmentRuntime.created_at.desc(),
                    DevelopmentRuntime.id.desc(),
                )
            )
        )
        latest: dict[str, DevelopmentRuntime] = {}
        for row in rows:
            if row.service_id not in latest:
                latest[row.service_id] = row
        runtime_ids = [row.id for row in latest.values()]
        leases = {
            lease.runtime_id: schemas.LeaseView.model_validate(lease)
            for lease in self.db.scalars(
                scoped(ctx, PortLease).where(PortLease.runtime_id.in_(runtime_ids))
            )
        }
        port_map = configured_ports or {}
        return {
            service_id: self._enrich_runtime_view(
                row, leases.get(row.id), port_map.get(service_id)
            )
            for service_id, row in latest.items()
        }

    def _summarize_workspace(
        self,
        project_id: str,
        bindings: list[schemas.LocalBindingRuntimeView],
    ) -> schemas.ProjectLocalSummaryView:
        services = [item for binding in bindings for item in binding.services]
        counts = {"RUNNING": 0, "STARTING": 0, "STOPPING": 0, "UNKNOWN": 0, "FAILED": 0}
        healthy = unhealthy = unknown_health = 0
        endpoints: list[str] = []
        for item in services:
            rt = item.latest_runtime
            if not rt:
                continue
            if rt.status in counts:
                counts[rt.status] += 1
            elif rt.status in TERMINAL and rt.failure_reason:
                counts["FAILED"] += 1
            if rt.status == "RUNNING":
                if rt.health_status == "HEALTHY":
                    healthy += 1
                elif rt.health_status == "UNHEALTHY":
                    unhealthy += 1
                else:
                    unknown_health += 1
                if (
                    rt.port_lease
                    and rt.failure_reason
                    not in {
                        "PORT_NOT_LISTENING",
                        "PORT_OVERRIDE_FAILED",
                        "LISTENING_PORT_MISMATCH",
                    }
                    and (
                        rt.observed_port is None
                        or rt.observed_port == rt.port_lease.port
                    )
                ):
                    endpoints.append(_endpoint_url(rt.port_lease))
        confirmed = sum(1 for item in services if item.service.confirmed_at is not None)
        first = bindings[0] if bindings else None
        return schemas.ProjectLocalSummaryView(
            project_id=project_id,
            host_name=first.host_name if first else None,
            host_status=first.host_status if first else None,
            total_services=len(services),
            confirmed_services=confirmed,
            running_services=counts["RUNNING"],
            healthy_services=healthy,
            unhealthy_services=unhealthy,
            unknown_services=unknown_health + counts["UNKNOWN"],
            overall_status=_overall_workspace_status(
                len(services), confirmed, counts, unhealthy
            ),
            active_endpoints=endpoints,
        )

    def _build_binding_views(
        self, ctx: AccessContext, binding_rows: list[LocalProjectBinding]
    ) -> dict[str, list[schemas.LocalBindingRuntimeView]]:
        if not binding_rows:
            return {}
        host_ids = list({row.host_id for row in binding_rows})
        root_ids = list({row.authorized_root_id for row in binding_rows})
        binding_ids = [row.id for row in binding_rows]
        hosts = {
            row.id: row
            for row in self.db.scalars(
                scoped(ctx, DevelopmentHost).where(DevelopmentHost.id.in_(host_ids))
            )
        }
        roots = {
            row.id: row
            for row in self.db.scalars(
                scoped(ctx, AuthorizedRoot).where(AuthorizedRoot.id.in_(root_ids))
            )
        }
        service_rows = list(
            self.db.scalars(
                scoped(ctx, DevelopmentService)
                .where(DevelopmentService.binding_id.in_(binding_ids))
                .order_by(DevelopmentService.service_kind, DevelopmentService.name, DevelopmentService.id)
            )
        )
        configured_ports = {
            row.id: (
                row.launch_profile_json.get("port")
                if isinstance(row.launch_profile_json, dict)
                and isinstance(row.launch_profile_json.get("port"), int)
                else None
            )
            for row in service_rows
        }
        latest = self._latest_runtimes(
            ctx, [row.id for row in service_rows], configured_ports
        )
        by_binding: dict[str, list[schemas.LocalServiceStatusView]] = {}
        for svc in service_rows:
            by_binding.setdefault(svc.binding_id, []).append(
                schemas.LocalServiceStatusView(
                    service=schemas.DevelopmentServiceView.model_validate(svc),
                    latest_runtime=latest.get(svc.id),
                    port_override=classify_port_override(
                        svc.launch_profile_json, svc.service_kind
                    ),
                )
            )
        by_project: dict[str, list[schemas.LocalBindingRuntimeView]] = {}
        for binding in binding_rows:
            host = hosts.get(binding.host_id)
            root = roots.get(binding.authorized_root_id)
            if not host or not root:
                continue
            by_project.setdefault(binding.project_id, []).append(
                schemas.LocalBindingRuntimeView(
                    binding=schemas.LocalProjectBindingView.model_validate(binding),
                    host_name=host.name,
                    host_status=host.status,
                    host_os_family=host.os_family,
                    root_display_label=root.display_label,
                    root_revoked_at=root.revoked_at,
                    services=by_binding.get(binding.id, []),
                )
            )
        return by_project

    def project_workspace(
        self, ctx: AccessContext, project_id: str
    ) -> schemas.ProjectLocalWorkspaceView:
        load_project(self.db, ctx, project_id)
        rows = list(
            self.db.scalars(
                scoped(ctx, LocalProjectBinding)
                .where(LocalProjectBinding.project_id == project_id)
                .order_by(LocalProjectBinding.created_at, LocalProjectBinding.id)
            )
        )
        bindings = self._build_binding_views(ctx, rows).get(project_id, [])
        return schemas.ProjectLocalWorkspaceView(
            project_id=project_id,
            summary=self._summarize_workspace(project_id, bindings),
            bindings=bindings,
        )

    def revoke_host(
        self, ctx: AccessContext, host_id: str, version: int
    ) -> schemas.HostView:
        host = self._versioned(ctx, DevelopmentHost, host_id, version)
        host.status = "REVOKED"
        host.credential_hash = host.pairing_token_hash = host.pairing_expires_at = None
        disconnected(self.db, ctx, host)
        return self._save(ctx, host, "host.revoke", schemas.HostView)

    def _host(self, ctx: AccessContext, host_id: str) -> DevelopmentHost:
        host = self.get(ctx, DevelopmentHost, host_id, lock=True)
        if host.status in {"REVOKED", "PENDING_PAIRING"}:
            raise ServiceError(409, "HOST_UNAVAILABLE", "Paired host required")
        return host

    def register(
        self, ctx: AccessContext, host_id: str, data: schemas.AuthorizedRootCreate
    ) -> schemas.AuthorizedRootView:
        require_operator(ctx)
        self._host(ctx, host_id)
        root = AuthorizedRoot(
            workspace_id=ctx.workspace_id, host_id=host_id, **data.model_dump()
        )
        return self._save(ctx, root, "root.register", schemas.AuthorizedRootView)

    def revoke_root(
        self, ctx: AccessContext, root_id: str, version: int
    ) -> schemas.AuthorizedRootView:
        root = self._versioned(ctx, AuthorizedRoot, root_id, version)
        root.revoked_at = utcnow()
        return self._save(ctx, root, "root.revoke", schemas.AuthorizedRootView)

    def update_curation(
        self,
        ctx: AccessContext,
        root_id: str,
        data: schemas.AuthorizedRootCurationUpdate,
    ) -> schemas.AuthorizedRootView:
        root = self._versioned(ctx, AuthorizedRoot, root_id, data.version_no)
        if root.revoked_at:
            raise ServiceError(409, "ROOT_REVOKED", "Authorized Root was revoked")
        excluded: list[str] = []
        for raw in data.excluded_paths:
            norm = normalize_relative_path(raw)
            if norm == ".":
                raise ServiceError(
                    422, "INVALID_RELATIVE_PATH", "Cannot exclude the root directory itself"
                )
            if norm not in excluded:
                excluded.append(norm)
        pinned: list[str] = []
        for raw in data.pinned_roots:
            norm = normalize_relative_path(raw)
            if norm not in pinned:
                pinned.append(norm)
        if len(data.merged_groups) > 64:
            raise ServiceError(422, "VALIDATION_ERROR", "Too many merged groups")
        merged: dict[str, list[str]] = {}
        for target_raw, members_raw in data.merged_groups.items():
            if len(members_raw) > 32:
                raise ServiceError(
                    422, "VALIDATION_ERROR", "Too many members in merged group"
                )
            target = normalize_relative_path(target_raw)
            members: list[str] = []
            for m in members_raw:
                norm_m = normalize_relative_path(m)
                if norm_m not in members:
                    members.append(norm_m)
            merged[target] = members
        root.discovery_curation_json = {
            "excluded_paths": excluded,
            "pinned_roots": pinned,
            "merged_groups": merged,
        }
        return self._save(
            ctx, root, "root.curation.update", schemas.AuthorizedRootView
        )

    def _root(self, ctx: AccessContext, root_id: str) -> AuthorizedRoot:
        root = self.get(ctx, AuthorizedRoot, root_id)
        self._host(ctx, root.host_id)
        root = one(
            self.db,
            scoped(ctx, AuthorizedRoot)
            .where(AuthorizedRoot.id == root_id)
            .with_for_update()
            .execution_options(populate_existing=True),
        )
        if root.revoked_at:
            raise ServiceError(409, "ROOT_REVOKED", "Authorized Root was revoked")
        return root

    def _command(
        self,
        ctx: AccessContext,
        kind: str,
        target: AuthorizedRoot | DevelopmentRuntime,
        payload: dict,
    ) -> DevelopmentHostCommand:
        row = DevelopmentHostCommand(
            workspace_id=ctx.workspace_id,
            host_id=target.host_id,
            command_type=kind,
            target_type="AUTHORIZED_ROOT"
            if isinstance(target, AuthorizedRoot)
            else "DEVELOPMENT_RUNTIME",
            target_id=target.id,
            client_run_token=new_id()
            if isinstance(target, AuthorizedRoot)
            else target.client_run_token,
            payload_json=payload,
            status="PENDING",
            expires_at=utcnow() + timedelta(seconds=60),
        )
        self.db.add(row)
        return row

    def discover(
        self,
        ctx: AccessContext,
        root_id: str,
        depth: int,
        relative_path: str = ".",
        *,
        mode: str = "projects",
    ) -> schemas.HostCommandView:
        require_operator(ctx)
        max_allowed = 4 if mode == "legacy" else 6
        if not 1 <= depth <= max_allowed:
            raise ServiceError(422, "INVALID_DEPTH", "Discovery depth out of bounds")
        root = self._root(ctx, root_id)
        curation = (
            root.discovery_curation_json
            if isinstance(root.discovery_curation_json, dict)
            else {}
        )
        command = self._command(
            ctx,
            "DISCOVER",
            root,
            {
                "opaque_root_key": root.opaque_root_key,
                "max_depth": depth,
                "relative_path": normalize_relative_path(relative_path),
                "mode": mode,
                "excluded_paths": list(curation.get("excluded_paths") or []),
                "pinned_roots": list(curation.get("pinned_roots") or []),
            },
        )
        return self._save(ctx, command, "root.discover", schemas.HostCommandView)

    def runtime_view(
        self, ctx: AccessContext, runtime_id: str
    ) -> schemas.DevelopmentRuntimeView:
        row = self.get(ctx, DevelopmentRuntime, runtime_id)
        service = self.db.scalar(
            scoped(ctx, DevelopmentService).where(
                DevelopmentService.id == row.service_id
            )
        )
        configured_port = (
            service.launch_profile_json.get("port")
            if service
            and isinstance(service.launch_profile_json, dict)
            and isinstance(service.launch_profile_json.get("port"), int)
            else None
        )
        lease = self.db.scalar(
            scoped(ctx, PortLease).where(PortLease.runtime_id == runtime_id)
        )
        lease_view = schemas.LeaseView.model_validate(lease) if lease else None
        return self._enrich_runtime_view(row, lease_view, configured_port)

    def cleanup_runtime_logs(
        self, ctx: AccessContext, runtime_ids: list[str]
    ) -> None:
        """Delete persisted bounded runtime log files post-commit."""
        delete_runtime_logs(self.artifacts_root, ctx.workspace_id, runtime_ids)

    def runtime_logs(
        self,
        ctx: AccessContext,
        runtime_id: str,
        artifacts_root: Path,
        *,
        redactor: Any = None,
        cursor: int | None = None,
        tail: int | None = None,
        limit: int = 200,
    ) -> schemas.RuntimeLogsView:
        row = self.get(ctx, DevelopmentRuntime, runtime_id)
        return read_runtime_logs(
            artifacts_root,
            ctx,
            row.id,
            status=row.status,
            redactor=redactor,
            cursor=cursor,
            tail=tail,
            limit=limit,
        )

    def start_service(
        self,
        ctx: AccessContext,
        service_id: str,
        bind_address: str | None,
        idempotency_key: str,
        *,
        spec: RuntimeLaunchSpec | None = None,
        client_run_token: str | None = None,
        override_port: int | None = None,
    ) -> schemas.DevelopmentRuntimeView:
        return self._action(
            ctx,
            "start",
            service_id,
            bind_address,
            idempotency_key,
            spec,
            client_run_token,
            override_port,
        )

    def restart_service(
        self,
        ctx: AccessContext,
        service_id: str,
        bind_address: str | None,
        idempotency_key: str,
        *,
        override_port: int | None = None,
    ) -> schemas.DevelopmentRuntimeView:
        return self._action(
            ctx,
            "restart",
            service_id,
            bind_address,
            idempotency_key,
            override_port=override_port,
        )

    def stop_runtime(
        self, ctx: AccessContext, runtime_id: str, idempotency_key: str
    ) -> schemas.DevelopmentRuntimeView:
        return self._action(ctx, "stop", runtime_id, None, idempotency_key)

    def force_release_runtime(
        self,
        ctx: AccessContext,
        runtime_id: str,
        data: schemas.ForceReleaseRuntimeInput,
    ) -> schemas.DevelopmentRuntimeView:
        """Audited operator/admin escape hatch: mark an UNKNOWN runtime EXITED and release its leases."""
        require_operator(ctx)
        with immediate_write_transaction(self.db):
            runtime = self.get(ctx, DevelopmentRuntime, runtime_id, lock=True)
            if runtime.version_no != data.version_no:
                raise ServiceError(
                    409, "STALE_VERSION", "Development runtime version has changed"
                )
            if runtime.status != "UNKNOWN":
                raise ServiceError(
                    409,
                    "RUNTIME_NOT_UNKNOWN",
                    "Only UNKNOWN runtimes can be force-released",
                )
            host = self.db.scalar(
                scoped(ctx, DevelopmentHost).where(
                    DevelopmentHost.id == runtime.host_id
                )
            )
            previous_status = runtime.status
            transition(runtime, "EXITED")
            set_health(runtime, "UNKNOWN")
            runtime.failure_reason = "FORCE_RELEASED_BY_OPERATOR"
            released_leases = exec_rowcount(
                self.db,
                delete(PortLease).where(
                    PortLease.workspace_id == ctx.workspace_id,
                    PortLease.runtime_id == runtime.id,
                ),
            )
            now = utcnow()
            pending_cmds = list(
                self.db.scalars(
                    scoped(ctx, DevelopmentHostCommand)
                    .where(
                        DevelopmentHostCommand.target_type == "DEVELOPMENT_RUNTIME",
                        DevelopmentHostCommand.target_id == runtime.id,
                        DevelopmentHostCommand.status.in_(("PENDING", "CLAIMED")),
                    )
                    .with_for_update()
                )
            )
            for cmd in pending_cmds:
                cmd.status = "EXPIRED"
                cmd.finished_at = now
                cmd.error_code = "FORCE_RELEASED_BY_OPERATOR"
            append(
                self.db,
                ctx,
                "runtime.force_release",
                "development_runtime",
                runtime.id,
                details={
                    "service_id": runtime.service_id,
                    "host_id": runtime.host_id,
                    "host_status": host.status if host is not None else None,
                    "from_status": previous_status,
                    "to_status": runtime.status,
                    "released_leases": released_leases,
                    "expired_commands": len(pending_cmds),
                    "reason": data.reason,
                },
            )
            self.db.flush()
            view = self.runtime_view(ctx, runtime.id)
            self.db.commit()
            return view

    def _action(
        self,
        ctx: AccessContext,
        action: str,
        identifier: str,
        address: str | None,
        key: str,
        spec: RuntimeLaunchSpec | None = None,
        token: str | None = None,
        override_port: int | None = None,
    ) -> schemas.DevelopmentRuntimeView:
        require_operator(ctx)
        resource = "runtimes" if action == "stop" else "services"
        operation = f"POST /local-workspace/{resource}/{{id}}/{action}"

        def accept() -> Acceptance:
            if action == "stop":
                runtime = self._stop(ctx, identifier)
            else:
                runtime = self._start(
                    ctx, identifier, address, spec, token, override_port
                )
            append(self.db, ctx, operation, "development_runtime", runtime.id)
            self.db.flush()
            view = self.runtime_view(ctx, runtime.id)
            return Acceptance(runtime.id, 202, view.model_dump(mode="json"))

        request_body: dict[str, Any] = {
            "bind_address": address,
            "spec": asdict(spec) if spec else None,
            "token": token,
        }
        if override_port is not None:
            request_body["override_port"] = override_port
        with immediate_write_transaction(self.db):
            result = IdempotencyService(self.db).execute(
                ctx,
                operation,
                key,
                operation.replace("{id}", identifier),
                request_body,
                {},
                accept,
            )
            self.db.commit()
        return schemas.DevelopmentRuntimeView.model_validate(result.body)

    def _start(
        self,
        ctx: AccessContext,
        identifier: str,
        address: str | None,
        expected: RuntimeLaunchSpec | None,
        token: str | None,
        override_port: int | None = None,
    ) -> DevelopmentRuntime:
        project, binding, service = self._lock_service_hierarchy(
            ctx,
            identifier,
            project_shared=True,
            binding_shared=True,
            service_shared=False,
        )
        if project.status == "ARCHIVED":
            raise ServiceError(
                409, "PROJECT_ARCHIVED", "Archived project cannot start services"
            )
        self._inactive(ctx, identifier)
        configured_port = (
            service.launch_profile_json.get("port")
            if isinstance(service.launch_profile_json, dict)
            else None
        )
        target_port = override_port if override_port is not None else configured_port
        runtime = DevelopmentRuntime(
            workspace_id=ctx.workspace_id,
            host_id=binding.host_id,
            service_id=identifier,
            client_run_token=token or new_id(),
            status="STARTING",
            health_status="UNKNOWN",
            target_port=target_port if isinstance(target_port, int) else None,
        )
        self.db.add(runtime)
        self.db.flush()
        try:
            spec = self.reserve_port(
                ctx,
                runtime.id,
                utcnow() + timedelta(seconds=90),
                bind_address=address,
                override_port=override_port,
            )
        except IntegrityError as exc:
            raise ServiceError(
                409, "PORT_LEASE_CONFLICT", "Host port is already reserved"
            ) from exc
        if expected and expected != spec:
            raise ServiceError(409, "SERVICE_CHANGED", "Confirmed profile changed")
        spec_dict = asdict(spec)
        spec_dict["extra_args"] = list(spec.extra_args)
        spec_dict["env_vars"] = dict(spec.env_vars)
        start_payload: dict[str, Any] = {
            **spec_dict,
            "configured_port": configured_port or spec.port,
            "health_probe_json": service.health_probe_json,
        }
        if (
            isinstance(binding.directory_identity_json, dict)
            and isinstance(binding.directory_identity_json.get("self"), str)
        ):
            start_payload["expected_directory_self"] = binding.directory_identity_json["self"]
        self._command(ctx, "START", runtime, start_payload)
        return runtime

    def _stop(self, ctx: AccessContext, identifier: str) -> DevelopmentRuntime:
        runtime = self.get(ctx, DevelopmentRuntime, identifier, lock=True)
        if runtime.status in TERMINAL:
            raise ServiceError(409, "RUNTIME_TERMINAL", "Runtime is already terminal")
        if runtime.status == "RUNNING":
            transition(runtime, "STOPPING")
        existing = self.db.scalar(
            scoped(ctx, DevelopmentHostCommand)
            .where(
                DevelopmentHostCommand.target_id == identifier,
                DevelopmentHostCommand.command_type == "STOP",
            )
            .with_for_update()
        )
        if existing is None or existing.status in {"EXPIRED", "FAILED", "SUCCEEDED"}:
            # A fresh command id fences late replies to a previous stop attempt.
            payload = {
                "os_pid": runtime.os_pid,
                "process_started_at": runtime.process_started_at.isoformat()
                if runtime.process_started_at
                else None,
                "os_group_id": runtime.os_group_id,
            }
            if existing:
                self.db.delete(existing)
                self.db.flush()
            self._command(ctx, "STOP", runtime, payload)
        return runtime
