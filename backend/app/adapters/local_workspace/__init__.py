"""Non-blocking provider over command intents and the latest host evidence."""

from typing import Any, cast

from sqlalchemy import or_

from app.adapters.protocols import (
    DevelopmentRuntimeProvider,
    DiscoveredServiceCandidate,
    DiscoveryCandidate,
    DiscoveryRequest,
    DiscoveryResult,
    RuntimeHandle,
    RuntimeLaunchSpec,
    RuntimeLogChunk,
    RuntimeLookupResult,
    RuntimeObservation,
    RuntimeProcessIdentity,
)
from app.core.context import AccessContext
from app.core.db import one, scoped
from app.core.errors import ServiceError, missing
from app.domains.local_workspace import LocalWorkspace, normalize_relative_path
from app.domains.local_workspace.runtime_logs import read_runtime_logs
from app.domains.local_workspace.state_machine import TERMINAL
from app.domains.workspaces.governance import redactor_for
from app.models import AuthorizedRoot, DevelopmentHostCommand, DevelopmentRuntime
from app.models.base import new_id


def _pending() -> ServiceError:
    return ServiceError(409, "COMPANION_PENDING", "Awaiting companion evidence")


def _handle(row: DevelopmentRuntime) -> RuntimeHandle | None:
    if row.os_pid and row.process_started_at and row.os_group_id:
        return RuntimeHandle(
            row.host_id,
            row.client_run_token,
            RuntimeProcessIdentity(row.os_pid, row.process_started_at, row.os_group_id),
        )
    return None


def _observation(status: str, health: str, reason: str | None) -> RuntimeObservation:
    return RuntimeObservation(cast(Any, status), cast(Any, health), reason)


class CompanionCommandRuntimeProvider(DevelopmentRuntimeProvider):
    def __init__(self, state):
        self.state = state

    def discover(
        self, ctx: AccessContext, request: DiscoveryRequest
    ) -> DiscoveryResult:
        path = normalize_relative_path(request.relative_path)
        with self.state.sessions() as db:
            root = one(
                db,
                scoped(ctx, AuthorizedRoot).where(
                    AuthorizedRoot.host_id == request.host_id,
                    AuthorizedRoot.opaque_root_key == request.opaque_root_key,
                    AuthorizedRoot.revoked_at.is_(None),
                ),
            )
            command = db.scalar(
                scoped(ctx, DevelopmentHostCommand)
                .where(
                    DevelopmentHostCommand.host_id == request.host_id,
                    DevelopmentHostCommand.target_id == root.id,
                    DevelopmentHostCommand.command_type == "DISCOVER",
                    DevelopmentHostCommand.payload_json["relative_path"].as_string()
                    == path,
                    or_(
                        DevelopmentHostCommand.payload_json["mode"].as_string().is_(None),
                        DevelopmentHostCommand.payload_json["mode"]
                        .as_string()
                        .in_(("projects", "legacy")),
                    ),
                )
                .order_by(DevelopmentHostCommand.created_at.desc())
            )
            if not command or command.status in {"FAILED", "EXPIRED"}:
                LocalWorkspace(db).discover(ctx, root.id, 4, path)
                raise _pending()
            if command.status != "SUCCEEDED":
                raise _pending()
            result = command.result_json or {}
            candidates = []
            for candidate in result.get("candidates", []):
                services = tuple(
                    DiscoveredServiceCandidate(
                        service["name"],
                        service["service_kind"],
                        normalize_relative_path(service["relative_root"]),
                    )
                    for service in candidate["services"]
                )
                candidates.append(
                    DiscoveryCandidate(
                        normalize_relative_path(candidate["relative_path"]),
                        result["discovery_digest"],
                        services,
                        tuple(
                            normalize_relative_path(p)
                            for p in candidate.get("evidence_paths", [])
                        ),
                    )
                )
            return DiscoveryResult(tuple(candidates), result.get("truncated", False))

    def inspect(
        self, ctx: AccessContext, host_id: str, opaque_root_key: str, relative_path: str
    ) -> DiscoveryCandidate:
        path = normalize_relative_path(relative_path)
        for candidate in self.discover(
            ctx, DiscoveryRequest(host_id, opaque_root_key)
        ).candidates:
            if candidate.relative_path == path:
                return candidate
        raise missing()

    def start(
        self, ctx: AccessContext, spec: RuntimeLaunchSpec, client_run_token: str
    ) -> RuntimeHandle:
        with self.state.sessions() as db:
            LocalWorkspace(db).start_service(
                ctx,
                spec.service_id,
                spec.bind_address,
                "provider-" + client_run_token,
                spec=spec,
                client_run_token=client_run_token,
            )
        result = self.find(ctx, spec.host_id, client_run_token)
        if result.handle:
            return result.handle
        if result.status == "ABSENT":
            raise ServiceError(409, "RUNTIME_TERMINAL", "Runtime already finished")
        raise _pending()

    def find(
        self, ctx: AccessContext, host_id: str, client_run_token: str
    ) -> RuntimeLookupResult:
        with self.state.sessions() as db:
            row = db.scalar(
                scoped(ctx, DevelopmentRuntime).where(
                    DevelopmentRuntime.host_id == host_id,
                    DevelopmentRuntime.client_run_token == client_run_token,
                )
            )
            if not row or row.status in TERMINAL:
                return RuntimeLookupResult("ABSENT", None)
            handle = _handle(row)
            if row.status == "UNKNOWN" or not handle:
                return RuntimeLookupResult("UNKNOWN", None)
            return RuntimeLookupResult("FOUND", handle)

    def _owned(
        self, db, ctx: AccessContext, handle: RuntimeHandle
    ) -> DevelopmentRuntime:
        row = one(
            db,
            scoped(ctx, DevelopmentRuntime).where(
                DevelopmentRuntime.host_id == handle.host_id,
                DevelopmentRuntime.client_run_token == handle.client_run_token,
            ),
        )
        if _handle(row) != handle:
            raise missing()
        return row

    def observe(self, ctx: AccessContext, handle: RuntimeHandle) -> RuntimeObservation:
        with self.state.sessions() as db:
            row = self._owned(db, ctx, handle)
            return _observation(row.status, row.health_status, row.failure_reason)

    def stop(self, ctx: AccessContext, handle: RuntimeHandle) -> RuntimeObservation:
        with self.state.sessions() as db:
            row = self._owned(db, ctx, handle)
            result = LocalWorkspace(db).stop_runtime(ctx, row.id, new_id())
            return _observation(
                result.status, result.health_status, result.failure_reason
            )

    def logs(
        self, ctx: AccessContext, handle: RuntimeHandle, cursor: int
    ) -> RuntimeLogChunk:
        with self.state.sessions() as db:
            row = self._owned(db, ctx, handle)
            runtime_id, status = row.id, row.status
        redactor = redactor_for(self.state, ctx)
        view = read_runtime_logs(
            self.state.artifacts.root,
            ctx,
            runtime_id,
            status=status,
            redactor=redactor,
            cursor=max(0, int(cursor)),
            limit=500,
        )
        body = "".join(f"[{line.stream}] {line.text}\n" for line in view.lines).encode(
            "utf-8"
        )
        return RuntimeLogChunk(content=body, next_cursor=view.next_cursor)
