"""Host-scoped command claims, process evidence and terminal lease release."""

import hashlib
import os
from pathlib import Path
import re
import shutil
import time
from typing import Any

from sqlalchemy import delete
from sqlalchemy.orm import Session

from app.core.config import SnapshotLimits
from app.core.db import one, scoped
from app.core.errors import ServiceError, missing
from app.core.security_guards import jail_path
from app.domains.audit import append
from app.domains.projects.snapshots import create_snapshot_from_staged_file
from app.domains.workspaces.governance import redactor_for
from app.models import (
    AuthorizedRoot,
    DevelopmentHostCommand,
    DevelopmentRuntime,
    DevelopmentService,
    LocalProjectBinding,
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
from .reconciler import scrub_knowledge_command_payload
from .runtime_logs import append_runtime_logs
from .state_machine import TERMINAL, set_health, transition


_MAX_SNAPSHOT_CHUNKS = 256
_STAGING_TTL_SECONDS = 3600.0
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_COPY_BUF_BYTES = 65536


def _cleanup_stale_staging_dirs(uploads_root: Path) -> None:
    if not uploads_root.is_dir():
        return
    cutoff = time.time() - _STAGING_TTL_SECONDS
    try:
        for ws_dir in uploads_root.iterdir():
            if not ws_dir.is_dir() or ws_dir.is_symlink():
                continue
            for cmd_dir in ws_dir.iterdir():
                if not cmd_dir.is_dir() or cmd_dir.is_symlink():
                    continue
                try:
                    if cmd_dir.stat().st_mtime < cutoff:
                        shutil.rmtree(cmd_dir, ignore_errors=True)
                except OSError:
                    continue
    except OSError:
        return


def _staging_dir_for(artifacts_root: Path, workspace_id: str, command_id: str) -> Path:
    uploads_root = artifacts_root / ".uploads"
    uploads_root.mkdir(parents=True, exist_ok=True)
    _cleanup_stale_staging_dirs(uploads_root)
    return jail_path(uploads_root, f"{workspace_id}/{command_id}")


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

    def ingest_logs(
        self,
        identifier: str,
        data: s.CompanionRuntimeLogsInput,
        state: Any,
    ) -> s.CompanionRuntimeLogsAckView:
        runtime = one(
            self.db,
            scoped(self.ctx, DevelopmentRuntime).where(
                DevelopmentRuntime.host_id == self.host.id,
                DevelopmentRuntime.id == identifier,
                DevelopmentRuntime.client_run_token == str(data.client_run_token),
            ),
        )
        runtime_id = runtime.id
        self.db.rollback()
        redactor = redactor_for(state, self.ctx)
        return append_runtime_logs(
            state.artifacts.root, self.ctx, runtime_id, data, redactor
        )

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
        if command.command_type in {"SNAPSHOT", "COMPOSE_DEPS"}:
            root = self.db.scalar(
                scoped(self.ctx, AuthorizedRoot)
                .where(
                    AuthorizedRoot.id == command.target_id,
                    AuthorizedRoot.host_id == self.host.id,
                    AuthorizedRoot.revoked_at.is_(None),
                )
                .with_for_update()
            )
            if root is None or not isinstance(command.payload_json, dict):
                return False
            binding_id = command.payload_json.get("binding_id")
            project_id = command.payload_json.get("project_id")
            if not isinstance(binding_id, str) or not isinstance(project_id, str):
                return False
            return (
                self.db.scalar(
                    scoped(self.ctx, LocalProjectBinding).where(
                        LocalProjectBinding.id == binding_id,
                        LocalProjectBinding.project_id == project_id,
                        LocalProjectBinding.host_id == self.host.id,
                        LocalProjectBinding.authorized_root_id == root.id,
                    )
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
        is_knowledge_read = (
            command.command_type == "DISCOVER"
            and isinstance(command.payload_json, dict)
            and command.payload_json.get("mode") == "knowledge_read"
        )
        stored_result: dict[str, Any] | None
        if is_knowledge_read and data.status != "SUCCEEDED":
            # Never retain unconsumed failed knowledge_read payloads or sensitive request params (F-13).
            scrub_knowledge_command_payload(command)
            stored_result = {
                "mode": "knowledge_read",
                "scrubbed": True,
                "reason": data.error_code or data.status.lower(),
            }
        elif is_knowledge_read:
            stored_result = data.result_json
        else:
            stored_result = (
                sanitize_discovery_result_identities(data.result_json)
                if command.command_type == "DISCOVER" and isinstance(data.result_json, dict)
                else data.result_json
            )
        command.result_json = stored_result
        command.error_code = data.error_code
        if (
            command.command_type == "DISCOVER"
            and not is_knowledge_read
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

    def _verify_claimed_snapshot_command(self, command_id: str) -> dict[str, Any]:
        command = one(
            self.db,
            scoped(self.ctx, DevelopmentHostCommand).where(
                DevelopmentHostCommand.id == command_id,
                DevelopmentHostCommand.host_id == self.host.id,
                DevelopmentHostCommand.command_type == "SNAPSHOT",
            ),
        )
        if command.status != "CLAIMED" or command.expires_at <= utcnow():
            raise ServiceError(
                409, "COMMAND_INACTIVE", "Snapshot command is not actively claimed"
            )
        root = self.db.scalar(
            scoped(self.ctx, AuthorizedRoot).where(
                AuthorizedRoot.id == command.target_id,
                AuthorizedRoot.host_id == self.host.id,
                AuthorizedRoot.revoked_at.is_(None),
            )
        )
        if root is None:
            raise ServiceError(409, "ROOT_REVOKED", "Authorized Root was revoked")
        payload = command.payload_json if isinstance(command.payload_json, dict) else {}
        project_id = payload.get("project_id")
        binding_id = payload.get("binding_id")
        if not isinstance(project_id, str) or not isinstance(binding_id, str):
            raise ServiceError(422, "VALIDATION_ERROR", "Malformed snapshot command payload")
        binding = self.db.scalar(
            scoped(self.ctx, LocalProjectBinding).where(
                LocalProjectBinding.id == binding_id,
                LocalProjectBinding.project_id == project_id,
                LocalProjectBinding.host_id == self.host.id,
                LocalProjectBinding.authorized_root_id == root.id,
            )
        )
        if binding is None:
            raise ServiceError(
                409, "LOCAL_BINDING_REVOKED", "Local project binding was removed"
            )
        result = {
            "project_id": project_id,
            "binding_id": binding_id,
            "host_name": payload.get("host_name") or self.host.name,
            "label": payload.get("label"),
        }
        # Close read-only DB transaction BEFORE filesystem / ArtifactStore I/O.
        self.db.rollback()
        return result

    def upload_snapshot_chunk(
        self,
        command_id: str,
        chunk_index: int,
        raw_chunk: bytes,
        *,
        chunk_sha256: str | None,
        artifacts_root: Path,
        limits: SnapshotLimits,
    ) -> s.CompanionSnapshotChunkAckView:
        if chunk_index < 0 or chunk_index >= _MAX_SNAPSHOT_CHUNKS:
            raise ServiceError(422, "VALIDATION_ERROR", "Chunk index out of bounds")
        if not raw_chunk:
            raise ServiceError(422, "VALIDATION_ERROR", "Snapshot chunk must not be empty")
        if len(raw_chunk) > limits.chunk_size_bytes:
            raise ServiceError(
                413,
                "TOO_LARGE",
                f"Chunk exceeds maximum chunk size ({limits.chunk_size_bytes} bytes)",
            )
        if chunk_sha256:
            clean_sha = chunk_sha256.strip().lower()
            if not _HEX64_RE.fullmatch(clean_sha) or (
                hashlib.sha256(raw_chunk).hexdigest() != clean_sha
            ):
                raise ServiceError(422, "CHECKSUM_MISMATCH", "Snapshot chunk SHA-256 mismatch")

        self._verify_claimed_snapshot_command(command_id)
        staging_dir = _staging_dir_for(artifacts_root, self.ctx.workspace_id, command_id)
        staging_dir.mkdir(parents=True, exist_ok=True)
        part_name = f"chunk_{chunk_index:04d}.part"
        existing_other = sum(
            p.stat().st_size
            for p in staging_dir.glob("chunk_*.part")
            if p.name != part_name and p.is_file()
        )
        total_staged = existing_other + len(raw_chunk)
        if total_staged > limits.max_compressed_bytes:
            raise ServiceError(
                413,
                "TOO_LARGE",
                f"Staged snapshot exceeds {limits.max_compressed_bytes} byte limit",
            )
        target = staging_dir / part_name
        tmp = staging_dir / f".{part_name}.tmp"
        try:
            tmp.write_bytes(raw_chunk)
            os.replace(tmp, target)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        return s.CompanionSnapshotChunkAckView(
            command_id=command_id,
            chunk_index=chunk_index,
            received_bytes=len(raw_chunk),
            total_staged_bytes=total_staged,
        )

    def _assemble_chunks(
        self,
        staging_dir: Path,
        total_chunks: int,
        expected_sha256: str,
        limits: SnapshotLimits,
    ) -> Path:
        if total_chunks < 1 or total_chunks > _MAX_SNAPSHOT_CHUNKS:
            raise ServiceError(422, "VALIDATION_ERROR", "Invalid snapshot chunk count")
        expected_parts = [staging_dir / f"chunk_{idx:04d}.part" for idx in range(total_chunks)]
        for part in expected_parts:
            if not part.is_file():
                raise ServiceError(
                    422, "INCOMPLETE_UPLOAD", f"Missing snapshot chunk '{part.name}'"
                )
        assembled = staging_dir / "assembled.tar.gz"
        hasher = hashlib.sha256()
        total_bytes = 0
        with assembled.open("wb") as out:
            for part in expected_parts:
                with part.open("rb") as inp:
                    while True:
                        buf = inp.read(_COPY_BUF_BYTES)
                        if not buf:
                            break
                        total_bytes += len(buf)
                        if total_bytes > limits.max_compressed_bytes:
                            raise ServiceError(
                                413,
                                "TOO_LARGE",
                                "Assembled snapshot exceeds compressed size limit",
                            )
                        hasher.update(buf)
                        out.write(buf)
        if hasher.hexdigest() != expected_sha256.lower():
            raise ServiceError(
                422, "CHECKSUM_MISMATCH", "Assembled snapshot archive SHA-256 mismatch"
            )
        return assembled

    def complete_snapshot_upload(
        self,
        command_id: str,
        data: s.CompanionSnapshotCompleteRequest,
        *,
        artifact_store: Any,
        limits: SnapshotLimits,
    ) -> s.CompanionSnapshotCompleteResponse:
        meta = self._verify_claimed_snapshot_command(command_id)
        expected_sha = (data.archive_sha256 or data.content_sha256 or "").strip().lower()
        if not _HEX64_RE.fullmatch(expected_sha):
            raise ServiceError(422, "VALIDATION_ERROR", "Invalid snapshot SHA-256 digest")

        staging_dir = _staging_dir_for(
            artifact_store.root, self.ctx.workspace_id, command_id
        )
        try:
            assembled = self._assemble_chunks(
                staging_dir, data.total_chunks, expected_sha, limits
            )
            snap_view = create_snapshot_from_staged_file(
                self.db,
                self.ctx,
                artifact_store,
                meta["project_id"],
                assembled,
                origin="HOSTD_LOCAL",
                label=data.label or meta["label"],
                metadata={
                    "binding_id": meta["binding_id"],
                    "host_name": meta["host_name"],
                    "command_id": command_id,
                    "excluded_counts": dict(data.excluded_counts),
                    "warnings": list(data.warnings),
                },
                strict_secret_reject=True,
                limits=limits,
            )
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)

        raw_warnings = (snap_view.metadata_json or {}).get("warnings")
        snap_warnings: list[str] = (
            [str(w) for w in raw_warnings]
            if isinstance(raw_warnings, list)
            else list(data.warnings)
        )
        return s.CompanionSnapshotCompleteResponse(
            snapshot_id=snap_view.id,
            content_sha256=snap_view.content_sha256,
            size_bytes=snap_view.size_bytes,
            file_count=snap_view.file_count,
            deduplicated=False,
            warnings=snap_warnings,
        )
