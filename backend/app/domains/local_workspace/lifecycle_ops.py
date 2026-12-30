"""Binding/service lifecycle CRUD, local snapshot capture, knowledge reads, and project purge."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import delete
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.context import AccessContext
from app.core.db import exec_rowcount, immediate_write_transaction, one, scoped
from app.core.errors import ServiceError, forbidden, missing
from app.core.idempotency import Acceptance, IdempotencyService
from app.domains.audit import append
from app.domains.projects import Projects, load_project, require_operator
from app.models import (
    AuthorizedRoot,
    DevelopmentHost,
    DevelopmentHostCommand,
    DevelopmentRuntime,
    DevelopmentService,
    LocalProjectBinding,
    PortLease,
)
from app.models.base import new_id, utcnow
from app.schemas import local_workspace as schemas
from app.schemas.projects import CaptureLocalSnapshotResponse, ProjectCreate

from .ownership import (
    assert_no_directory_conflicts,
    extract_trusted_directory_identity,
    normalize_relative_path as normalize_relative_path,
)
from .reconciler import scrub_knowledge_command_payload
from .runtime_logs import delete_runtime_logs
from .state_machine import TERMINAL
from .state_machine import set_health as set_health
from .state_machine import transition as transition
from .launch_profile import (
    validate_launch_profile,
)


class _LocalWorkspaceLifecycleMixin:
    db: Session
    settings: Settings

    def queue_knowledge_read(
        self,
        ctx: AccessContext,
        *,
        host_id: str,
        root_id: str,
        relative_path: str,
        allowed_extensions: list[str],
        max_depth: int,
        query: str | None = None,
        item_ids: list[str] | None = None,
        offset: int = 0,
        max_items: int = 50,
        max_bytes: int = 512 * 1024,
        max_item_bytes: int = 32 * 1024,
        test_only: bool = False,
        project_id: str | None = None,
    ) -> schemas.HostCommandView:
        """Enqueue a bounded read-only knowledge file read on a paired ONLINE host's AuthorizedRoot."""
        require_operator(ctx)
        norm_rel = normalize_relative_path(relative_path)
        with immediate_write_transaction(self.db):
            host = self.get(ctx, DevelopmentHost, host_id)
            if host.status != "ONLINE":
                raise ServiceError(409, "HOST_OFFLINE", "Development host is not ONLINE")
            root = self._root(ctx, root_id)
            if root.host_id != host_id:
                raise ServiceError(
                    422,
                    "AUTHORIZED_ROOT_HOST_MISMATCH",
                    "Authorized root does not belong to the specified host",
                )
            payload: dict[str, Any] = {
                "opaque_root_key": root.opaque_root_key,
                "mode": "knowledge_read",
                "relative_path": norm_rel,
                "allowed_extensions": list(allowed_extensions),
                "max_depth": max(0, min(int(max_depth), 4)),
                "query": query,
                "item_ids": item_ids,
                "offset": int(offset),
                "max_items": int(max_items),
                "max_bytes": int(max_bytes),
                "max_item_bytes": int(max_item_bytes),
                "test_only": bool(test_only),
            }
            if project_id:
                payload["project_id"] = str(project_id)
            command = self._command(ctx, "DISCOVER", root, payload)
            return self._save(ctx, command, "root.knowledge_read", schemas.HostCommandView)

    def scrub_knowledge_read_command(
        self,
        ctx: AccessContext,
        *,
        command_id: str,
        reason: str,
    ) -> None:
        """Scrub unconsumed, timed-out, or failed knowledge_read command payloads (F-13)."""
        with immediate_write_transaction(self.db):
            cmd = self.db.scalar(
                scoped(ctx, DevelopmentHostCommand)
                .where(DevelopmentHostCommand.id == command_id)
                .with_for_update()
            )
            if cmd is None or (cmd.payload_json or {}).get("mode") != "knowledge_read":
                self.db.rollback()
                return
            if cmd.status in {"PENDING", "CLAIMED"}:
                cmd.status = "EXPIRED"
                cmd.finished_at = utcnow()
            scrub_knowledge_command_payload(cmd)
            cmd.result_json = {"mode": "knowledge_read", "scrubbed": True, "reason": reason}
            self.db.commit()

    def consume_knowledge_read_result(
        self,
        ctx: AccessContext,
        *,
        command_id: str,
        host_id: str,
        root_id: str,
    ) -> dict[str, Any]:
        """Re-verify host/root authorization, validate mode=knowledge_read, and scrub retained result_json (F-13)."""
        require_operator(ctx)
        with immediate_write_transaction(self.db):
            cmd = one(
                self.db,
                scoped(ctx, DevelopmentHostCommand)
                .where(
                    DevelopmentHostCommand.id == command_id,
                    DevelopmentHostCommand.host_id == host_id,
                    DevelopmentHostCommand.target_type == "AUTHORIZED_ROOT",
                    DevelopmentHostCommand.target_id == root_id,
                )
                .with_for_update(),
            )
            try:
                host = self.get(ctx, DevelopmentHost, host_id)
                if host.status != "ONLINE":
                    raise ServiceError(409, "HOST_OFFLINE", "Development host is not ONLINE")
                root = self._root(ctx, root_id)
                if root.host_id != host_id:
                    raise ServiceError(
                        422,
                        "AUTHORIZED_ROOT_HOST_MISMATCH",
                        "Authorized root does not belong to the specified host",
                    )
                if cmd.status != "SUCCEEDED" or not isinstance(cmd.result_json, dict):
                    raise ServiceError(
                        502,
                        cmd.error_code or "HOST_COMPANION_READ_FAILED",
                        f"Host Companion knowledge read did not succeed (status={cmd.status})",
                    )
                payload = dict(cmd.result_json)
                if payload.get("mode") != "knowledge_read" or payload.get("ok") is not True:
                    raise ServiceError(
                        502,
                        "INVALID_KNOWLEDGE_PAYLOAD",
                        "Host Companion returned an unexpected command result mode",
                    )
            except ServiceError as exc:
                scrub_knowledge_command_payload(cmd)
                cmd.result_json = {
                    "mode": "knowledge_read",
                    "scrubbed": True,
                    "reason": exc.code,
                }
                self.db.commit()
                raise
            # Scrub sensitive request parameters and file content immediately on consumption (F-13).
            scrub_knowledge_command_payload(cmd)
            cmd.result_json = {"mode": "knowledge_read", "consumed": True}
            self.db.commit()
            return payload

    def _create_binding_and_services(
        self,
        ctx: AccessContext,
        root: AuthorizedRoot,
        item: schemas.BatchProjectRegisterItem,
        projects: Projects,
        *,
        directory_identity: dict[str, Any] | None = None,
    ) -> schemas.BatchProjectRegisterResult:
        path = normalize_relative_path(item.relative_path)
        if item.project_id:
            target_proj = load_project(self.db, ctx, str(item.project_id))
            if target_proj.status == "ARCHIVED":
                raise ServiceError(
                    409, "PROJECT_ARCHIVED", "Archived project cannot bind a local directory"
                )
            project_id = target_proj.id
        else:
            project_id = projects.create(
                ctx,
                ProjectCreate.model_validate({"slug": item.slug, "name": item.name}),
            ).id
        binding = LocalProjectBinding(
            workspace_id=ctx.workspace_id,
            host_id=root.host_id,
            authorized_root_id=root.id,
            project_id=project_id,
            relative_path=path,
            discovery_digest=item.discovery_digest,
            local_stack_evidence_json=item.local_stack_evidence_json,
            directory_identity_json=directory_identity,
        )
        self.db.add(binding)
        self.db.flush()
        append(self.db, ctx, "binding.create", binding.__tablename__, binding.id)
        created_services: list[schemas.DevelopmentServiceView] = []
        for svc_input in item.services:
            validate_launch_profile(svc_input.launch_profile_json)
            values = svc_input.model_dump()
            values["relative_root"] = normalize_relative_path(svc_input.relative_root)
            svc_row = DevelopmentService(
                workspace_id=ctx.workspace_id, binding_id=binding.id, **values
            )
            self.db.add(svc_row)
            self.db.flush()
            append(self.db, ctx, "service.create", svc_row.__tablename__, svc_row.id)
            created_services.append(
                schemas.DevelopmentServiceView.model_validate(svc_row)
            )
        return schemas.BatchProjectRegisterResult(
            project_id=project_id,
            binding=schemas.LocalProjectBindingView.model_validate(binding),
            services=created_services,
        )

    def bind_batch(
        self,
        ctx: AccessContext,
        data: schemas.BatchProjectRegisterRequest,
        projects: Projects,
    ) -> schemas.BatchProjectRegisterResponse:
        require_operator(ctx)
        root = self._root(ctx, str(data.authorized_root_id))
        if root.host_id != str(data.host_id):
            raise missing()
        host = self.get(ctx, DevelopmentHost, root.host_id)
        batch_cmd_id = str(data.discovery_command_id) if data.discovery_command_id else None
        prepared: list[tuple[schemas.BatchProjectRegisterItem, str, dict[str, Any] | None]] = []
        for item in data.items:
            norm = normalize_relative_path(item.relative_path)
            if item.project_id:
                existing_proj = load_project(self.db, ctx, str(item.project_id))
                if existing_proj.status == "ARCHIVED":
                    raise ServiceError(
                        409,
                        "PROJECT_ARCHIVED",
                        "Archived project cannot bind a local directory",
                    )
            for svc_input in item.services:
                validate_launch_profile(svc_input.launch_profile_json)
                normalize_relative_path(svc_input.relative_root)
            cmd_id = str(item.discovery_command_id) if item.discovery_command_id else batch_cmd_id
            ident = extract_trusted_directory_identity(
                self.db, ctx, cmd_id, host=host, root=root, relative_path=norm
            )
            prepared.append((item, norm, ident))
        assert_no_directory_conflicts(
            self.db, ctx, host, root, [(norm, ident) for _, norm, ident in prepared]
        )
        for item, _, _ in prepared:
            if item.project_id:
                locked_proj = load_project(self.db, ctx, str(item.project_id), lock=True, shared=True)
                if locked_proj.status == "ARCHIVED":
                    raise ServiceError(
                        409,
                        "PROJECT_ARCHIVED",
                        "Archived project cannot bind a local directory",
                    )
        registered = [
            self._create_binding_and_services(
                ctx, root, item, projects, directory_identity=ident
            )
            for item, _, ident in prepared
        ]
        self.db.commit()
        return schemas.BatchProjectRegisterResponse(registered=registered)

    def bind(
        self,
        ctx: AccessContext,
        data: schemas.LocalProjectBindingCreate,
        projects: Projects,
    ) -> schemas.LocalProjectBindingView:
        require_operator(ctx)
        path = normalize_relative_path(data.relative_path)
        root = self._root(ctx, str(data.authorized_root_id))
        if root.host_id != str(data.host_id):
            raise missing()
        host = self.get(ctx, DevelopmentHost, root.host_id)
        if data.project_id:
            existing_proj = load_project(self.db, ctx, str(data.project_id))
            if existing_proj.status == "ARCHIVED":
                raise ServiceError(
                    409, "PROJECT_ARCHIVED", "Archived project cannot bind a local directory"
                )
        cmd_id = str(data.discovery_command_id) if data.discovery_command_id else None
        ident = extract_trusted_directory_identity(
            self.db, ctx, cmd_id, host=host, root=root, relative_path=path
        )
        assert_no_directory_conflicts(self.db, ctx, host, root, [(path, ident)])
        if data.project_id:
            locked_proj = load_project(self.db, ctx, str(data.project_id), lock=True, shared=True)
            if locked_proj.status == "ARCHIVED":
                raise ServiceError(
                    409, "PROJECT_ARCHIVED", "Archived project cannot bind a local directory"
                )
            project_id = locked_proj.id
        else:
            project_id = projects.create(
                ctx,
                ProjectCreate.model_validate({"slug": data.slug, "name": data.name}),
            ).id
        row = LocalProjectBinding(
            workspace_id=ctx.workspace_id,
            host_id=root.host_id,
            authorized_root_id=root.id,
            project_id=project_id,
            relative_path=path,
            discovery_digest=data.discovery_digest,
            local_stack_evidence_json=data.local_stack_evidence_json,
            directory_identity_json=ident,
        )
        return self._save(ctx, row, "binding.create", schemas.LocalProjectBindingView)

    def create_service(
        self,
        ctx: AccessContext,
        binding_id: str,
        data: schemas.DevelopmentServiceCreate,
    ) -> schemas.DevelopmentServiceView:
        require_operator(ctx)
        validate_launch_profile(data.launch_profile_json)
        values = data.model_dump()
        values["relative_root"] = normalize_relative_path(data.relative_root)
        with immediate_write_transaction(self.db):
            bind_peek = self.get(ctx, LocalProjectBinding, binding_id)
            project = load_project(self.db, ctx, bind_peek.project_id, lock=True, shared=True)
            if project.status == "ARCHIVED":
                raise ServiceError(
                    409, "PROJECT_ARCHIVED", "Archived project cannot create services"
                )
            binding = self.get(ctx, LocalProjectBinding, binding_id, lock=True)
            self._root(ctx, binding.authorized_root_id)
            row = DevelopmentService(
                workspace_id=ctx.workspace_id, binding_id=binding_id, **values
            )
            return self._save(ctx, row, "service.create", schemas.DevelopmentServiceView)

    def _inactive(self, ctx: AccessContext, service_id: str) -> None:
        self._assert_services_inactive(ctx, [service_id])

    def _assert_services_inactive(
        self, ctx: AccessContext, service_ids: list[str]
    ) -> list[str]:
        if not service_ids:
            return []
        if self.db.scalar(
            scoped(ctx, DevelopmentRuntime).where(
                DevelopmentRuntime.service_id.in_(service_ids),
                DevelopmentRuntime.status.not_in(TERMINAL),
            )
        ):
            raise ServiceError(409, "RUNTIME_ACTIVE", "Service has an active runtime")
        runtime_ids = list(
            self.db.scalars(
                scoped(ctx, DevelopmentRuntime)
                .with_only_columns(DevelopmentRuntime.id)
                .where(DevelopmentRuntime.service_id.in_(service_ids))
            )
        )
        if runtime_ids:
            if self.db.scalar(
                scoped(ctx, PortLease).where(PortLease.runtime_id.in_(runtime_ids))
            ):
                raise ServiceError(
                    409, "PORT_LEASE_ACTIVE", "Service still holds an active port lease"
                )
            if self.db.scalar(
                scoped(ctx, DevelopmentHostCommand).where(
                    DevelopmentHostCommand.target_type == "DEVELOPMENT_RUNTIME",
                    DevelopmentHostCommand.target_id.in_(runtime_ids),
                    DevelopmentHostCommand.status.in_(("PENDING", "CLAIMED")),
                )
            ):
                raise ServiceError(
                    409,
                    "HOST_COMMAND_ACTIVE",
                    "Service has pending or claimed host commands",
                )
        return runtime_ids

    def _delete_terminal_runtime_commands(
        self, ctx: AccessContext, runtime_ids: list[str]
    ) -> int:
        if not runtime_ids:
            return 0
        return exec_rowcount(
            self.db,
            delete(DevelopmentHostCommand).where(
                DevelopmentHostCommand.workspace_id == ctx.workspace_id,
                DevelopmentHostCommand.target_type == "DEVELOPMENT_RUNTIME",
                DevelopmentHostCommand.target_id.in_(runtime_ids),
                DevelopmentHostCommand.status.not_in(("PENDING", "CLAIMED")),
            ),
        )

    def confirm(
        self,
        ctx: AccessContext,
        service_id: str,
        data: schemas.DevelopmentServiceConfirm,
    ) -> schemas.DevelopmentServiceView:
        if ctx.principal.machine:
            raise forbidden()
        row = self._versioned(ctx, DevelopmentService, service_id, data.version_no)
        self._inactive(ctx, service_id)
        if data.launch_profile_json is not None:
            row.launch_profile_json = data.launch_profile_json
        validate_launch_profile(row.launch_profile_json)
        if "health_probe_json" in data.model_fields_set:
            row.health_probe_json = (
                data.health_probe_json.model_dump() if data.health_probe_json else None
            )
        row.confirmed_at = utcnow()
        row.confirmed_by = ctx.principal.id
        return self._save(ctx, row, "service.confirm", schemas.DevelopmentServiceView)

    def update_service(
        self,
        ctx: AccessContext,
        service_id: str,
        data: schemas.DevelopmentServiceUpdate,
    ) -> schemas.DevelopmentServiceView:
        row = self._versioned(ctx, DevelopmentService, service_id, data.version_no)
        self._inactive(ctx, service_id)
        needs_reconfirm = False
        if data.name is not None:
            row.name = data.name
        if data.service_kind is not None:
            row.service_kind = data.service_kind
        if data.relative_root is not None:
            norm = normalize_relative_path(data.relative_root)
            if norm != row.relative_root:
                row.relative_root = norm
                needs_reconfirm = True
        if data.launch_profile_json is not None:
            validate_launch_profile(data.launch_profile_json)
            if data.launch_profile_json != row.launch_profile_json:
                row.launch_profile_json = data.launch_profile_json
                needs_reconfirm = True
        if "health_probe_json" in data.model_fields_set:
            row.health_probe_json = (
                data.health_probe_json.model_dump() if data.health_probe_json else None
            )
        if needs_reconfirm:
            row.confirmed_at = None
            row.confirmed_by = None
        return self._save(ctx, row, "service.update", schemas.DevelopmentServiceView)

    def delete_service(self, ctx: AccessContext, service_id: str) -> None:
        require_operator(ctx)
        with immediate_write_transaction(self.db):
            _, _, row = self._lock_service_hierarchy(
                ctx,
                service_id,
                project_shared=True,
                binding_shared=True,
                service_shared=False,
            )
            runtime_ids = self._assert_services_inactive(ctx, [service_id])
            self._delete_terminal_runtime_commands(ctx, runtime_ids)
            self.db.execute(
                delete(DevelopmentRuntime).where(
                    DevelopmentRuntime.workspace_id == ctx.workspace_id,
                    DevelopmentRuntime.service_id == service_id,
                )
            )
            self.db.delete(row)
            self.db.flush()
            append(self.db, ctx, "service.delete", row.__tablename__, row.id)
            self.db.commit()
        delete_runtime_logs(self.artifacts_root, ctx.workspace_id, runtime_ids)

    def delete_binding(self, ctx: AccessContext, binding_id: str) -> None:
        require_operator(ctx)
        with immediate_write_transaction(self.db):
            bind_peek = self.get(ctx, LocalProjectBinding, binding_id)
            load_project(self.db, ctx, bind_peek.project_id, lock=True, shared=True)
            binding = self.get(ctx, LocalProjectBinding, binding_id, lock=True)
            services = list(
                self.db.scalars(
                    scoped(ctx, DevelopmentService)
                    .where(DevelopmentService.binding_id == binding_id)
                    .order_by(DevelopmentService.id)
                    .with_for_update()
                )
            )
            service_ids = [svc.id for svc in services]
            runtime_ids = self._assert_services_inactive(ctx, service_ids)
            self._delete_terminal_runtime_commands(ctx, runtime_ids)
            if service_ids:
                self.db.execute(
                    delete(DevelopmentRuntime).where(
                        DevelopmentRuntime.workspace_id == ctx.workspace_id,
                        DevelopmentRuntime.service_id.in_(service_ids),
                    )
                )
                for svc in services:
                    self.db.delete(svc)
            self.db.delete(binding)
            self.db.flush()
            append(self.db, ctx, "binding.delete", binding.__tablename__, binding.id)
            self.db.commit()
        delete_runtime_logs(self.artifacts_root, ctx.workspace_id, runtime_ids)

    def _resolve_snapshot_binding(
        self,
        ctx: AccessContext,
        project_id: str,
        binding_id: str | None,
    ) -> tuple[LocalProjectBinding, DevelopmentHost, AuthorizedRoot]:
        if binding_id is not None:
            binding: LocalProjectBinding = one(
                self.db,
                scoped(ctx, LocalProjectBinding).where(
                    LocalProjectBinding.id == binding_id,
                    LocalProjectBinding.project_id == project_id,
                ),
            )
            candidates = [binding]
        else:
            candidates = list(
                self.db.scalars(
                    scoped(ctx, LocalProjectBinding)
                    .where(LocalProjectBinding.project_id == project_id)
                    .order_by(
                        LocalProjectBinding.created_at.desc(),
                        LocalProjectBinding.id.desc(),
                    )
                )
            )
            if not candidates:
                raise ServiceError(
                    409,
                    "LOCAL_BINDING_REQUIRED",
                    "Project has no bound local directory for snapshot capture",
                )
        selected: tuple[LocalProjectBinding, DevelopmentHost, AuthorizedRoot] | None = None
        fallback: tuple[LocalProjectBinding, DevelopmentHost, AuthorizedRoot] | None = None
        for cand in candidates:
            host = self.get(ctx, DevelopmentHost, cand.host_id)
            root = self.get(ctx, AuthorizedRoot, cand.authorized_root_id)
            if fallback is None:
                fallback = (cand, host, root)
            if host.status == "ONLINE" and root.revoked_at is None:
                selected = (cand, host, root)
                break
        binding, host, root = selected or fallback  # type: ignore[misc]
        if host.status != "ONLINE":
            raise ServiceError(409, "HOST_OFFLINE", "Development host is not ONLINE")
        if root.revoked_at is not None:
            raise ServiceError(409, "ROOT_REVOKED", "Authorized Root was revoked")
        if root.host_id != host.id:
            raise ServiceError(
                422,
                "AUTHORIZED_ROOT_HOST_MISMATCH",
                "Authorized root does not belong to the binding host",
            )
        return binding, host, root

    def _enqueue_snapshot_command(
        self,
        ctx: AccessContext,
        project_id: str,
        *,
        label: str | None,
        binding_id: str | None,
    ) -> CaptureLocalSnapshotResponse:
        project = load_project(self.db, ctx, project_id, lock=True, shared=True)
        if project.status == "ARCHIVED":
            raise ServiceError(
                409, "PROJECT_ARCHIVED", "Archived project cannot capture snapshots"
            )
        if project.provider is not None:
            raise ServiceError(
                409,
                "ALREADY_GIT_BOUND",
                "Git-bound projects run from Git commits; source snapshots are for LOCAL_ONLY projects",
            )
        binding, host, root = self._resolve_snapshot_binding(ctx, project_id, binding_id)
        limits = Settings().snapshot_limits()
        clean_label = label.strip()[:160] if isinstance(label, str) and label.strip() else None
        payload: dict[str, Any] = {
            "opaque_root_key": root.opaque_root_key,
            "relative_path": normalize_relative_path(binding.relative_path),
            "project_id": project.id,
            "binding_id": binding.id,
            "host_name": host.name,
            "label": clean_label,
            "max_compressed_bytes": limits.max_compressed_bytes,
            "max_uncompressed_bytes": limits.max_uncompressed_bytes,
            "max_files": limits.max_files,
            "max_file_bytes": limits.max_file_bytes,
            "chunk_size_bytes": limits.chunk_size_bytes,
        }
        if (
            isinstance(binding.directory_identity_json, dict)
            and isinstance(binding.directory_identity_json.get("self"), str)
        ):
            payload["expected_directory_self"] = binding.directory_identity_json["self"]
        command = DevelopmentHostCommand(
            workspace_id=ctx.workspace_id,
            host_id=host.id,
            command_type="SNAPSHOT",
            target_type="AUTHORIZED_ROOT",
            target_id=root.id,
            client_run_token=new_id(),
            payload_json=payload,
            status="PENDING",
            expires_at=utcnow() + timedelta(seconds=180),
        )
        self.db.add(command)
        self.db.flush()
        append(
            self.db,
            ctx,
            "snapshot.capture_local",
            command.__tablename__,
            command.id,
            {"project_id": project.id, "binding_id": binding.id},
        )
        return CaptureLocalSnapshotResponse(
            command_id=command.id,
            project_id=project.id,
            binding_id=binding.id,
            host_id=host.id,
            client_run_token=command.client_run_token,
            status=command.status,
            expires_at=command.expires_at,
        )

    def capture_local_snapshot(
        self,
        ctx: AccessContext,
        project_id: str,
        *,
        label: str | None = None,
        binding_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> CaptureLocalSnapshotResponse:
        """Queue an aof-hostd SNAPSHOT command to capture and chunk-upload a bound local folder."""
        require_operator(ctx)
        if not idempotency_key:
            with immediate_write_transaction(self.db):
                response = self._enqueue_snapshot_command(
                    ctx, project_id, label=label, binding_id=binding_id
                )
                self.db.commit()
            return response

        operation = "POST /projects/{id}/snapshots/capture-local"

        def accept() -> Acceptance:
            res = self._enqueue_snapshot_command(
                ctx, project_id, label=label, binding_id=binding_id
            )
            return Acceptance(res.command_id, 202, res.model_dump(mode="json"))

        with immediate_write_transaction(self.db):
            result = IdempotencyService(self.db).execute(
                ctx,
                operation,
                idempotency_key,
                operation.replace("{id}", project_id),
                {"binding_id": binding_id, "label": label},
                {},
                accept,
            )
            self.db.commit()
        return CaptureLocalSnapshotResponse.model_validate(result.body)

    def _project_knowledge_command_ids(
        self, ctx: AccessContext, project_id: str
    ) -> tuple[list[str], list[str]]:
        """Find active and terminal knowledge_read or SNAPSHOT commands scoped to a project."""
        rows = list(
            self.db.scalars(
                scoped(ctx, DevelopmentHostCommand).where(
                    DevelopmentHostCommand.command_type.in_(("DISCOVER", "SNAPSHOT", "COMPOSE_DEPS")),
                    DevelopmentHostCommand.target_type == "AUTHORIZED_ROOT",
                )
            )
        )
        active: list[str] = []
        terminal: list[str] = []
        for cmd in rows:
            payload = cmd.payload_json if isinstance(cmd.payload_json, dict) else {}
            if payload.get("project_id") != project_id:
                continue
            if cmd.command_type == "DISCOVER" and payload.get("mode") not in {
                "knowledge_read",
                "compose_deps_inspect",
            }:
                continue
            if cmd.status in {"PENDING", "CLAIMED"}:
                active.append(cmd.id)
            else:
                terminal.append(cmd.id)
        return active, terminal

    def project_deletion_info(
        self, ctx: AccessContext, project_id: str
    ) -> dict[str, Any]:
        """Inspect local workspace resources and active blockers for a project."""
        binding_ids = list(
            self.db.scalars(
                scoped(ctx, LocalProjectBinding)
                .with_only_columns(LocalProjectBinding.id)
                .where(LocalProjectBinding.project_id == project_id)
            )
        )
        service_ids = (
            list(
                self.db.scalars(
                    scoped(ctx, DevelopmentService)
                    .with_only_columns(DevelopmentService.id)
                    .where(DevelopmentService.binding_id.in_(binding_ids))
                )
            )
            if binding_ids
            else []
        )
        runtimes = (
            list(
                self.db.scalars(
                    scoped(ctx, DevelopmentRuntime).where(
                        DevelopmentRuntime.service_id.in_(service_ids)
                    )
                )
            )
            if service_ids
            else []
        )
        runtime_ids = [rt.id for rt in runtimes]
        active_runtimes = [rt for rt in runtimes if rt.status not in TERMINAL]
        active_leases = (
            list(
                self.db.scalars(
                    scoped(ctx, PortLease)
                    .with_only_columns(PortLease.id)
                    .where(PortLease.runtime_id.in_(runtime_ids))
                )
            )
            if runtime_ids
            else []
        )
        active_commands = (
            list(
                self.db.scalars(
                    scoped(ctx, DevelopmentHostCommand)
                    .with_only_columns(DevelopmentHostCommand.id)
                    .where(
                        DevelopmentHostCommand.target_type == "DEVELOPMENT_RUNTIME",
                        DevelopmentHostCommand.target_id.in_(runtime_ids),
                        DevelopmentHostCommand.status.in_(("PENDING", "CLAIMED")),
                    )
                )
            )
            if runtime_ids
            else []
        )
        terminal_command_ids = (
            list(
                self.db.scalars(
                    scoped(ctx, DevelopmentHostCommand)
                    .with_only_columns(DevelopmentHostCommand.id)
                    .where(
                        DevelopmentHostCommand.target_type == "DEVELOPMENT_RUNTIME",
                        DevelopmentHostCommand.target_id.in_(runtime_ids),
                        DevelopmentHostCommand.status.not_in(("PENDING", "CLAIMED")),
                    )
                )
            )
            if runtime_ids
            else []
        )
        active_kb_cmds, terminal_kb_cmds = self._project_knowledge_command_ids(ctx, project_id)
        active_commands.extend(active_kb_cmds)
        terminal_command_ids.extend(terminal_kb_cmds)
        blockers: list[dict[str, Any]] = []
        if active_runtimes:
            blockers.append(
                {
                    "code": "ACTIVE_LOCAL_RUNTIME",
                    "count": len(active_runtimes),
                    "message": "Stop or reconcile active/unknown local development runtimes first",
                }
            )
        if active_leases:
            blockers.append(
                {
                    "code": "ACTIVE_PORT_LEASE",
                    "count": len(active_leases),
                    "message": "Wait for active local port leases to release before proceeding",
                }
            )
        if active_commands:
            blockers.append(
                {
                    "code": "ACTIVE_HOST_COMMAND",
                    "count": len(active_commands),
                    "message": "Wait for pending or claimed host companion commands to finish",
                }
            )
        return {
            "binding_ids": binding_ids,
            "service_ids": service_ids,
            "runtime_ids": runtime_ids,
            "terminal_command_ids": terminal_command_ids,
            "counts": {
                "local_bindings": len(binding_ids),
                "development_services": len(service_ids),
                "development_runtimes": len(runtime_ids),
                "host_commands": len(terminal_command_ids),
            },
            "blockers": blockers,
        }

    def foreign_artifact_references(
        self, ctx: AccessContext, project_id: str, artifact_ids: list[str]
    ) -> list[dict[str, Any]]:
        if not artifact_ids:
            return []
        ext_count = len(
            list(
                self.db.scalars(
                    scoped(ctx, DevelopmentRuntime)
                    .join(
                        DevelopmentService,
                        (DevelopmentService.workspace_id == DevelopmentRuntime.workspace_id)
                        & (DevelopmentService.id == DevelopmentRuntime.service_id),
                    )
                    .join(
                        LocalProjectBinding,
                        (LocalProjectBinding.workspace_id == DevelopmentService.workspace_id)
                        & (LocalProjectBinding.id == DevelopmentService.binding_id),
                    )
                    .with_only_columns(DevelopmentRuntime.id)
                    .where(
                        LocalProjectBinding.project_id != project_id,
                        DevelopmentRuntime.log_artifact_id.in_(artifact_ids),
                    )
                )
            )
        )
        if ext_count:
            return [
                {
                    "code": "FOREIGN_RUNTIME_ARTIFACT_REFERENCE",
                    "count": ext_count,
                    "message": "Another project's local runtime references this project's artifact",
                }
            ]
        return []

    def purge_project(self, ctx: AccessContext, project_id: str) -> dict[str, int]:
        """Delete all local workspace rows for a project within caller's transaction."""
        binding_ids = list(
            self.db.scalars(
                scoped(ctx, LocalProjectBinding)
                .with_only_columns(LocalProjectBinding.id)
                .where(LocalProjectBinding.project_id == project_id)
                .with_for_update()
            )
        )
        service_ids = (
            list(
                self.db.scalars(
                    scoped(ctx, DevelopmentService)
                    .with_only_columns(DevelopmentService.id)
                    .where(DevelopmentService.binding_id.in_(binding_ids))
                    .with_for_update()
                )
            )
            if binding_ids
            else []
        )
        runtime_ids = self._assert_services_inactive(ctx, service_ids)
        active_kb_cmds, terminal_kb_cmds = self._project_knowledge_command_ids(ctx, project_id)
        if active_kb_cmds:
            raise ServiceError(
                409,
                "ACTIVE_HOST_COMMAND",
                "Wait for active knowledge read host companion commands to finish",
            )
        cmds_deleted = self._delete_terminal_runtime_commands(ctx, runtime_ids)
        if terminal_kb_cmds:
            cmds_deleted += exec_rowcount(
                self.db,
                delete(DevelopmentHostCommand).where(
                    DevelopmentHostCommand.workspace_id == ctx.workspace_id,
                    DevelopmentHostCommand.id.in_(terminal_kb_cmds),
                ),
            )
        runtimes_deleted = 0
        if service_ids:
            runtimes_deleted = exec_rowcount(
                self.db,
                delete(DevelopmentRuntime).where(
                    DevelopmentRuntime.workspace_id == ctx.workspace_id,
                    DevelopmentRuntime.service_id.in_(service_ids),
                ),
            )
        services_deleted = 0
        if binding_ids:
            services_deleted = exec_rowcount(
                self.db,
                delete(DevelopmentService).where(
                    DevelopmentService.workspace_id == ctx.workspace_id,
                    DevelopmentService.binding_id.in_(binding_ids),
                ),
            )
        bindings_deleted = 0
        if binding_ids:
            bindings_deleted = exec_rowcount(
                self.db,
                delete(LocalProjectBinding).where(
                    LocalProjectBinding.workspace_id == ctx.workspace_id,
                    LocalProjectBinding.id.in_(binding_ids),
                ),
            )
        self.db.flush()
        return {
            "local_bindings": bindings_deleted,
            "development_services": services_deleted,
            "development_runtimes": runtimes_deleted,
            "host_commands": cmds_deleted,
        }

