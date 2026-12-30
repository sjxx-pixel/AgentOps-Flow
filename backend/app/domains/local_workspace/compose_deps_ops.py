"""Docker Compose dependency inspection, start/stop orchestration, and port checks."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.context import AccessContext
from app.core.db import immediate_write_transaction, scoped
from app.core.errors import ServiceError
from app.core.idempotency import Acceptance, IdempotencyService
from app.domains.audit import append
from app.domains.projects import load_project, require_operator
from app.models import (
    AuthorizedRoot,
    DevelopmentHost,
    DevelopmentHostCommand,
    DevelopmentService,
    LocalProjectBinding,
    PortLease,
)
from app.models.base import new_id, utcnow
from app.schemas import local_workspace as schemas

from .ownership import (
    normalize_relative_path as normalize_relative_path,
)
from .state_machine import set_health as set_health
from .state_machine import transition as transition
from .launch_profile import (
    _bind_addrs_conflict,
    _validate_bind_address,
)


class _LocalWorkspaceComposeMixin:
    db: Session
    settings: Settings

    def update_binding_evidence(
        self,
        ctx: AccessContext,
        binding_id: str,
        data: schemas.LocalBindingEvidenceUpdate,
    ) -> schemas.LocalProjectBindingView:
        row = self._versioned(ctx, LocalProjectBinding, binding_id, data.version_no)
        if data.discovery_digest is not None:
            row.discovery_digest = data.discovery_digest
        row.local_stack_evidence_json = data.local_stack_evidence_json
        return self._save(
            ctx, row, "binding.update_evidence", schemas.LocalProjectBindingView
        )

    def update_compose_deps_config(
        self,
        ctx: AccessContext,
        binding_id: str,
        data: schemas.LocalBindingComposeDepsConfigUpdate,
    ) -> schemas.LocalProjectBindingView:
        row = self._versioned(ctx, LocalProjectBinding, binding_id, data.version_no)
        project = load_project(self.db, ctx, row.project_id)
        if project.status == "ARCHIVED":
            raise ServiceError(409, "PROJECT_ARCHIVED", "Archived project is read-only")
        row.compose_deps_config_json = {
            "auto_start": data.auto_start,
            "compose_file": data.compose_file,
            "selected_services": data.selected_services,
        }
        return self._save(
            ctx, row, "binding.update_compose_deps_config", schemas.LocalProjectBindingView
        )

    def _binding_compose_context(
        self, ctx: AccessContext, binding_id: str
    ) -> tuple[LocalProjectBinding, AuthorizedRoot, list[int], list[dict[str, Any]], dict[str, Any]]:
        binding = self.get(ctx, LocalProjectBinding, binding_id)
        project = load_project(self.db, ctx, binding.project_id)
        if project.status == "ARCHIVED":
            raise ServiceError(409, "PROJECT_ARCHIVED", "Archived project is read-only")
        root = self._root(ctx, binding.authorized_root_id)
        host = self.get(ctx, DevelopmentHost, binding.host_id)
        if host.status != "ONLINE":
            raise ServiceError(409, "HOST_OFFLINE", "Development host is currently offline")
        svc_rows = list(
            self.db.scalars(
                scoped(ctx, DevelopmentService).where(
                    DevelopmentService.binding_id == binding.id
                )
            )
        )
        port_set: set[int] = set()
        for svc in svc_rows:
            if isinstance(svc.launch_profile_json, dict):
                raw_port = svc.launch_profile_json.get("port")
                if type(raw_port) is int and 1 <= raw_port <= 65535:
                    port_set.add(raw_port)
        local_ports = sorted(port_set)
        evidence = (
            binding.local_stack_evidence_json
            if isinstance(binding.local_stack_evidence_json, dict)
            else {}
        )
        raw_ext = evidence.get("external_dependencies")
        ext_hints = [x for x in raw_ext if isinstance(x, dict)] if isinstance(raw_ext, list) else []
        saved_cfg = (
            binding.compose_deps_config_json
            if isinstance(binding.compose_deps_config_json, dict)
            else {}
        )
        return binding, root, local_ports, ext_hints, saved_cfg

    def inspect_compose_deps(
        self,
        ctx: AccessContext,
        binding_id: str,
        data: schemas.ComposeDepsInspectInput | None = None,
    ) -> schemas.HostCommandView:
        require_operator(ctx)
        req = data or schemas.ComposeDepsInspectInput()
        binding, root, local_ports, ext_hints, saved_cfg = self._binding_compose_context(
            ctx, binding_id
        )
        compose_file = req.compose_file if req.compose_file is not None else saved_cfg.get("compose_file")
        selected = (
            req.selected_services
            if req.selected_services is not None
            else saved_cfg.get("selected_services")
        )
        cmd = self._command(
            ctx,
            "DISCOVER",
            root,
            {
                "opaque_root_key": root.opaque_root_key,
                "mode": "compose_deps_inspect",
                "relative_path": normalize_relative_path(binding.relative_path),
                "project_id": binding.project_id,
                "binding_id": binding.id,
                "compose_file": compose_file,
                "selected_services": selected,
                "local_service_ports": local_ports,
                "external_hints": ext_hints[:48],
            },
        )
        self.db.flush()
        append(self.db, ctx, "binding.compose_deps_inspect", cmd.__tablename__, cmd.id)
        view = schemas.HostCommandView.model_validate(cmd)
        self.db.commit()
        return view

    def _enqueue_compose_deps_action(
        self,
        ctx: AccessContext,
        binding_id: str,
        action: str,
        req: schemas.ComposeDepsActionInput,
    ) -> schemas.HostCommandView:
        binding, root, local_ports, ext_hints, saved_cfg = self._binding_compose_context(
            ctx, binding_id
        )
        compose_file = req.compose_file if req.compose_file is not None else saved_cfg.get("compose_file")
        services = req.services if req.services is not None else saved_cfg.get("selected_services")
        payload: dict[str, Any] = {
            "opaque_root_key": root.opaque_root_key,
            "relative_path": normalize_relative_path(binding.relative_path),
            "project_id": binding.project_id,
            "binding_id": binding.id,
            "action": action,
            "compose_file": compose_file,
            "services": services,
            "local_service_ports": local_ports,
            "external_hints": ext_hints[:48],
        }
        if (
            isinstance(binding.directory_identity_json, dict)
            and isinstance(binding.directory_identity_json.get("self"), str)
        ):
            payload["expected_directory_self"] = binding.directory_identity_json["self"]
        timeout_sec = 120 if action == "START" else 60
        cmd = DevelopmentHostCommand(
            workspace_id=ctx.workspace_id,
            host_id=root.host_id,
            command_type="COMPOSE_DEPS",
            target_type="AUTHORIZED_ROOT",
            target_id=root.id,
            client_run_token=new_id(),
            payload_json=payload,
            status="PENDING",
            expires_at=utcnow() + timedelta(seconds=timeout_sec),
        )
        self.db.add(cmd)
        self.db.flush()
        append(
            self.db,
            ctx,
            f"binding.compose_deps_{action.lower()}",
            cmd.__tablename__,
            cmd.id,
            {"project_id": binding.project_id, "binding_id": binding.id},
        )
        return schemas.HostCommandView.model_validate(cmd)

    def _run_compose_deps_mutation(
        self,
        ctx: AccessContext,
        binding_id: str,
        action: str,
        idempotency_key: str,
        data: schemas.ComposeDepsActionInput | None = None,
    ) -> schemas.HostCommandView:
        require_operator(ctx)
        req = data or schemas.ComposeDepsActionInput()
        if not idempotency_key:
            with immediate_write_transaction(self.db):
                view = self._enqueue_compose_deps_action(ctx, binding_id, action, req)
                self.db.commit()
            return view
        op = f"POST /bindings/{{id}}/compose-deps/{action.lower()}"

        def accept() -> Acceptance:
            res = self._enqueue_compose_deps_action(ctx, binding_id, action, req)
            return Acceptance(res.id, 202, res.model_dump(mode="json"))

        with immediate_write_transaction(self.db):
            result = IdempotencyService(self.db).execute(
                ctx,
                op,
                idempotency_key,
                op.replace("{id}", binding_id),
                {"compose_file": req.compose_file, "services": req.services},
                {},
                accept,
            )
            self.db.commit()
        return schemas.HostCommandView.model_validate(result.body)

    def start_compose_deps(
        self,
        ctx: AccessContext,
        binding_id: str,
        idempotency_key: str,
        data: schemas.ComposeDepsActionInput | None = None,
    ) -> schemas.HostCommandView:
        return self._run_compose_deps_mutation(ctx, binding_id, "START", idempotency_key, data)

    def stop_compose_deps(
        self,
        ctx: AccessContext,
        binding_id: str,
        idempotency_key: str,
        data: schemas.ComposeDepsActionInput | None = None,
    ) -> schemas.HostCommandView:
        return self._run_compose_deps_mutation(ctx, binding_id, "STOP", idempotency_key, data)

    def check_project_ports(
        self,
        ctx: AccessContext,
        project_id: str,
        bind_address: str = "127.0.0.1",
        *,
        extra_ports: list[int] | None = None,
    ) -> list[schemas.HostCommandView]:
        """Dispatch read-only host port availability checks for all services in a project."""
        require_operator(ctx)
        normalized_bind = _validate_bind_address(bind_address)
        extras = {
            p
            for p in (extra_ports or [])[:16]
            if type(p) is int and 1 <= p <= 65535
        }
        workspace_view = self.project_workspace(ctx, project_id)
        ports_by_root: dict[str, set[int]] = {}
        host_by_root: dict[str, str] = {}
        for item in workspace_view.bindings:
            if item.root_revoked_at is not None or item.host_status != "ONLINE":
                continue
            root_id = item.binding.authorized_root_id
            host_by_root[root_id] = item.binding.host_id
            for svc_status in item.services:
                port = svc_status.service.launch_profile_json.get("port")
                if isinstance(port, int) and 1 <= port <= 65535:
                    ports_by_root.setdefault(root_id, set()).add(port)
            if extras and root_id in ports_by_root:
                ports_by_root[root_id].update(extras)
        leased_by_host: dict[str, list[int]] = {}
        if host_by_root:
            host_ids = list(set(host_by_root.values()))
            for lease in self.db.scalars(
                scoped(ctx, PortLease).where(PortLease.host_id.in_(host_ids))
            ):
                if _bind_addrs_conflict(normalized_bind, lease.bind_address):
                    leased_by_host.setdefault(lease.host_id, []).append(lease.port)
        commands: list[DevelopmentHostCommand] = []
        for root_id, ports in ports_by_root.items():
            root = self._root(ctx, root_id)
            ordered_ports = sorted(ports)
            exclude_ports = sorted(set(leased_by_host.get(root.host_id, [])))[:256]
            for start in range(0, len(ordered_ports), 32):
                cmd = self._command(
                    ctx,
                    "DISCOVER",
                    root,
                    {
                        "opaque_root_key": root.opaque_root_key,
                        "mode": "check_ports",
                        "bind_address": normalized_bind,
                        "ports": ordered_ports[start : start + 32],
                        "exclude_ports": exclude_ports,
                    },
                )
                commands.append(cmd)
        self.db.flush()
        for cmd in commands:
            append(self.db, ctx, "root.check_ports", cmd.__tablename__, cmd.id)
        views = [schemas.HostCommandView.model_validate(c) for c in commands]
        self.db.commit()
        return views

    def project_summaries(
        self, ctx: AccessContext
    ) -> list[schemas.ProjectLocalSummaryView]:
        rows = list(
            self.db.scalars(
                scoped(ctx, LocalProjectBinding).order_by(
                    LocalProjectBinding.created_at, LocalProjectBinding.id
                )
            )
        )
        by_project = self._build_binding_views(ctx, rows)
        return [
            self._summarize_workspace(project_id, bindings)
            for project_id, bindings in by_project.items()
        ]
