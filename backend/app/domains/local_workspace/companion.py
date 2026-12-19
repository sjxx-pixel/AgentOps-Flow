"""Host-scoped command claims, process evidence and terminal lease release."""

from sqlalchemy import delete
from sqlalchemy.orm import Session

from app.core.db import one, scoped
from app.core.errors import ServiceError, missing
from app.domains.audit import append
from app.models import (
    AuthorizedRoot,
    DevelopmentHostCommand,
    DevelopmentRuntime,
    DevelopmentService,
    PortLease,
)
from app.models.base import utcnow
from app.schemas import local_workspace as s

from . import LocalWorkspace
from .companion_auth import Device
from .ownership import (
    backfill_null_binding_identities,
    sanitize_discovery_result_identities,
)
from .state_machine import TERMINAL, set_health, transition


class Companion:
    def __init__(self, db: Session, device: Device):
        self.db = db
        self.ctx = device.ctx
        self.host = device.host

    def _runtime(self, identifier: str, token: str) -> DevelopmentRuntime:
        return one(
            self.db,
            scoped(self.ctx, DevelopmentRuntime)
            .where(
                DevelopmentRuntime.host_id == self.host.id,
                DevelopmentRuntime.id == identifier,
                DevelopmentRuntime.client_run_token == token,
            )
            .with_for_update(),
        )

    def active(self) -> list[s.CompanionActiveRuntimeView]:
        query = (
            scoped(self.ctx, DevelopmentRuntime)
            .add_columns(PortLease, DevelopmentService)
            .select_from(DevelopmentRuntime)
            .join(
                PortLease,
                (PortLease.workspace_id == self.ctx.workspace_id)
                & (PortLease.runtime_id == DevelopmentRuntime.id),
            )
            .join(
                DevelopmentService,
                (DevelopmentService.workspace_id == self.ctx.workspace_id)
                & (DevelopmentService.id == DevelopmentRuntime.service_id),
            )
            .where(
                DevelopmentRuntime.host_id == self.host.id,
                DevelopmentRuntime.status.not_in(TERMINAL),
            )
        )
        result = []
        for row, lease, service in self.db.execute(query):
            result.append(
                s.CompanionActiveRuntimeView(
                    runtime_id=row.id,
                    service_id=row.service_id,
                    client_run_token=row.client_run_token,
                    status=row.status,
                    os_pid=row.os_pid,
                    process_started_at=row.process_started_at,
                    os_group_id=row.os_group_id,
                    port=lease.port,
                    configured_port=(
                        service.launch_profile_json.get("port")
                        if isinstance(service.launch_profile_json, dict)
                        and isinstance(service.launch_profile_json.get("port"), int)
                        else lease.port
                    ),
                    observed_port=row.observed_port,
                    bind_address=lease.bind_address,
                    health_probe_json=service.health_probe_json,
                )
            )
        return result

    def _apply(self, data: s.CompanionRuntimeObservationInput) -> None:
        runtime = self._runtime(str(data.runtime_id), str(data.client_run_token))
        identity = (data.os_pid, data.process_started_at, data.os_group_id)
        if runtime.os_pid and identity != (
            runtime.os_pid,
            runtime.process_started_at,
            runtime.os_group_id,
        ):
            raise ServiceError(409, "OWNERSHIP_MISMATCH", "Process identity changed")
        if runtime.status in TERMINAL:
            return
        if data.os_pid:
            runtime.os_pid, runtime.process_started_at, runtime.os_group_id = identity
        before = runtime.status
        target = data.status
        if before == "STOPPING" and target == "RUNNING":
            target = "STOPPING"
        if before == "STOPPING" and target == "EXITED":
            target = "STOPPED"
        if before == "RUNNING" and target == "STOPPED":
            transition(runtime, "STOPPING")
        if before == "STARTING" and target in {"EXITED", "STOPPED"}:
            transition(runtime, "UNKNOWN")
        if before == "UNKNOWN" and target == "FAILED":
            target = "EXITED"
        transition(runtime, target)
        set_health(runtime, data.health_status if target == "RUNNING" else "UNKNOWN")
        runtime.failure_reason = data.failure_reason
        if data.observed_port is not None:
            runtime.observed_port = data.observed_port
        elif target == "RUNNING" and data.failure_reason == "PORT_NOT_LISTENING":
            runtime.observed_port = None
        if before != target:
            append(
                self.db,
                self.ctx,
                "runtime.observe",
                "development_runtime",
                runtime.id,
                {"status": target},
            )
        if target in TERMINAL:
            self.db.execute(
                delete(PortLease).where(
                    PortLease.workspace_id == self.ctx.workspace_id,
                    PortLease.runtime_id == runtime.id,
                )
            )

    def observe(
        self, identifier: str, data: s.CompanionRuntimeObservationInput
    ) -> None:
        if str(data.runtime_id) != identifier:
            raise missing()
        self._apply(data)
        self.db.commit()

    def _eligible(self, command: DevelopmentHostCommand) -> bool:
        if command.command_type == "DISCOVER":
            return (
                self.db.scalar(
                    scoped(self.ctx, AuthorizedRoot)
                    .where(
                        AuthorizedRoot.id == command.target_id,
                        AuthorizedRoot.host_id == self.host.id,
                        AuthorizedRoot.revoked_at.is_(None),
                    )
                    .with_for_update()
                )
                is not None
            )
        row = self._runtime(command.target_id, command.client_run_token)
        if command.command_type != "START":
            return row.status not in TERMINAL
        if row.status != "STARTING":
            return False
        stop = self.db.scalar(
            scoped(self.ctx, DevelopmentHostCommand).where(
                DevelopmentHostCommand.target_id == row.id,
                DevelopmentHostCommand.command_type == "STOP",
            )
        )
        try:
            _, spec = LocalWorkspace(self.db)._confirmed_service(
                self.ctx, row.service_id
            )
            lease = self.db.scalar(
                scoped(self.ctx, PortLease).where(PortLease.runtime_id == row.id)
            )
            eligible = (
                not stop
                and spec.service_version == command.payload_json["service_version"]
                and lease is not None
                and lease.port == command.payload_json.get("port")
            )
        except ServiceError:
            eligible = False
        if not eligible:
            # Still PENDING under lock, so the process was provably never dispatched.
            self._apply(
                s.CompanionRuntimeObservationInput.model_validate(
                    dict(
                        runtime_id=row.id,
                        client_run_token=row.client_run_token,
                        status="STOPPED" if stop else "FAILED",
                        health_status="UNKNOWN",
                        failure_reason="START_CANCELLED",
                    )
                )
            )
        return eligible

    def poll(self, data: s.CompanionPollRequest) -> s.CompanionPollResponse:
        now = utcnow()
        self.host.last_seen_at = now
        self.host.status = "ONLINE"
        for item in data.observations:
            self._apply(item)
        query = (
            scoped(self.ctx, DevelopmentHostCommand)
            .where(
                DevelopmentHostCommand.host_id == self.host.id,
                DevelopmentHostCommand.status == "PENDING",
                DevelopmentHostCommand.expires_at > now,
            )
            .order_by(DevelopmentHostCommand.created_at, DevelopmentHostCommand.id)
            .limit(8)
            .with_for_update(skip_locked=True)
        )
        claimed = []
        for command in self.db.scalars(query):
            if not self._eligible(command):
                command.status = "FAILED"
                command.finished_at = now
                command.error_code = "AUTHORIZATION_CHANGED"
                append(
                    self.db,
                    self.ctx,
                    "command.cancelled",
                    "development_host_command",
                    command.id,
                )
                continue
            command.status = "CLAIMED"
            command.claimed_at = now
            claimed.append(command)
        self.db.flush()
        response = s.CompanionPollResponse(
            server_time=now,
            host_status=self.host.status,
            commands=[s.HostCommandView.model_validate(c) for c in claimed],
        )
        self.db.commit()
        return response

    def result(
        self, identifier: str, data: s.CompanionCommandResultRequest
    ) -> s.HostCommandView:
        command = one(
            self.db,
            scoped(self.ctx, DevelopmentHostCommand)
            .where(
                DevelopmentHostCommand.id == identifier,
                DevelopmentHostCommand.host_id == self.host.id,
            )
            .with_for_update(),
        )
        if command.status in {"SUCCEEDED", "FAILED"}:
            return s.HostCommandView.model_validate(command)
        if command.status != "CLAIMED" or command.expires_at <= utcnow():
            raise ServiceError(409, "COMMAND_INACTIVE", "Command is no longer claimed")
        observation = data.observation
        if observation:
            if (
                str(observation.runtime_id) != command.target_id
                or str(observation.client_run_token) != command.client_run_token
            ):
                raise missing()
            self._apply(observation)
        elif command.command_type == "START":
            if data.status == "SUCCEEDED":
                raise ServiceError(
                    422, "OBSERVATION_REQUIRED", "Start needs process evidence"
                )
            self._apply(
                s.CompanionRuntimeObservationInput.model_validate(
                    dict(
                        runtime_id=command.target_id,
                        client_run_token=command.client_run_token,
                        status="FAILED",
                        health_status="UNKNOWN",
                        failure_reason=data.error_code,
                    )
                )
            )
        command.status = data.status
        command.finished_at = utcnow()
        stored_result = (
            sanitize_discovery_result_identities(data.result_json)
            if command.command_type == "DISCOVER" and isinstance(data.result_json, dict)
            else data.result_json
        )
        command.result_json = stored_result
        command.error_code = data.error_code
        if (
            command.command_type == "DISCOVER"
            and command.target_type == "AUTHORIZED_ROOT"
            and data.status == "SUCCEEDED"
            and isinstance(stored_result, dict)
        ):
            backfill_null_binding_identities(
                self.db, self.ctx, self.host, command.target_id, stored_result
            )
        append(
            self.db,
            self.ctx,
            "command.result",
            "development_host_command",
            identifier,
            {"status": data.status},
        )
        self.db.flush()
        response = s.HostCommandView.model_validate(command)
        self.db.commit()
        return response
