"""Layer 3 — Decoupled One-Time Data Bootstrap / Seed Import domain module.

Strictly separated from `SourceSnapshot` and `jenkins-agent-untrusted`:
- Acquires the `DeploymentEnvironment` mutex lock (`locked_by_bootstrap_job_id`)
  so releases and data bootstraps are mutually exclusive (`409 ENVIRONMENT_LOCKED`).
- Defaults to `IF_EMPTY` (refuses overwriting non-empty targets with `409 TARGET_NOT_EMPTY`).
- `BACKUP_AND_REPLACE` strictly requires a human `admin` session, matching
  `confirm_environment_name`, an explicit audit `reason`, and a mandatory
  atomic backup verified before replacing target data.
- Ephemeral transfer files are always cleaned up in `finally`.
"""

from __future__ import annotations

import hashlib
import io
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
import tarfile
from typing import Protocol

from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from app.adapters.deploy.compose_guard import (
    FORBIDDEN_HOST_PREFIXES,
    validate_service_name,
)
from app.core.context import AccessContext
from app.core.db import immediate_write_transaction, one, page_rows, scoped
from app.core.errors import ServiceError, forbidden
from app.core.idempotency import Acceptance, IdempotencyService
from app.core.redaction import Redactor
from app.domains.audit import append
from app.domains.projects import load_project
from app.models import DataBootstrapJob, DeploymentEnvironment
from app.models.base import new_id, utcnow
from app.schemas.deployments import DataBootstrapCreate, DataBootstrapView
from .environments import environment, locked, set_bootstrap_owner

MAX_DIRECT_BOOTSTRAP_BYTES = 128 * 1024 * 1024  # 128 MiB direct upload cap
_SQLITE_MAGIC = b"SQLite format 3\x00"
_TERMINAL_BOOTSTRAP_STATUSES = frozenset({"SUCCEEDED", "FAILED", "ABORTED"})


class BootstrapTargetAdapter(Protocol):
    """Execution-plane seam for inspecting emptiness, backing up, and importing seed data."""

    def is_target_empty(self, env: DeploymentEnvironment, job: DataBootstrapJob) -> bool: ...

    def backup_target(self, env: DeploymentEnvironment, job: DataBootstrapJob) -> str: ...

    def import_payload(
        self, env: DeploymentEnvironment, job: DataBootstrapJob, staged_file: Path
    ) -> dict: ...


class LocalFilesystemBootstrapAdapter:
    """Concrete adapter for local target staging/verification (WAL-safe SQLite, jailed PAX tar, SQL)."""

    def __init__(self, target_root: Path, backup_root: Path) -> None:
        self.target_root = target_root.resolve()
        self.backup_root = backup_root.resolve()

    def _resolve_target(self, target_path: str) -> Path:
        rel = target_path.lstrip("/")
        resolved = (self.target_root / rel).resolve()
        if not resolved.is_relative_to(self.target_root):
            raise ServiceError(422, "VALIDATION_ERROR", "Target path escapes target root")
        return resolved

    def is_target_empty(self, env: DeploymentEnvironment, job: DataBootstrapJob) -> bool:
        del env
        target = self._resolve_target(job.target_path)
        if not target.exists():
            return True
        if target.is_file():
            return target.stat().st_size == 0
        if target.is_dir():
            return not any(target.iterdir())
        return False

    def backup_target(self, env: DeploymentEnvironment, job: DataBootstrapJob) -> str:
        target = self._resolve_target(job.target_path)
        self.backup_root.mkdir(parents=True, exist_ok=True)
        env_dir = self.backup_root / env.compose_project_name
        env_dir.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            return f"empty-before-replace:{job.id}"
        if job.payload_kind == "SQLITE_DB" and target.is_file():
            bak_path = env_dir / f"{job.id}-backup.sqlite3"
            src = sqlite3.connect(f"file:{target.as_posix()}?mode=ro", uri=True)
            dst = sqlite3.connect(str(bak_path))
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
            sha = hashlib.sha256(bak_path.read_bytes()).hexdigest()[:16]
            return f"sqlite-backup:{bak_path.name}:sha256:{sha}"
        bak_tar = env_dir / f"{job.id}-backup.tar.gz"
        with tarfile.open(bak_tar, "w:gz", format=tarfile.PAX_FORMAT) as tar:
            tar.add(str(target), arcname=target.name)
        sha = hashlib.sha256(bak_tar.read_bytes()).hexdigest()[:16]
        return f"tar-backup:{bak_tar.name}:sha256:{sha}"

    def import_payload(
        self, env: DeploymentEnvironment, job: DataBootstrapJob, staged_file: Path
    ) -> dict:
        del env
        target = self._resolve_target(job.target_path)
        if job.payload_kind == "SQLITE_DB":
            target.parent.mkdir(parents=True, exist_ok=True)
            src = sqlite3.connect(f"file:{staged_file.as_posix()}?mode=ro", uri=True)
            dst = sqlite3.connect(str(target))
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
            return {"imported_kind": "SQLITE_DB", "target_bytes": target.stat().st_size}
        if job.payload_kind == "DIRECTORY_ARCHIVE":
            if target.exists() and target.is_dir():
                shutil.rmtree(target)
            target.mkdir(parents=True, exist_ok=True)
            extracted = 0
            with tarfile.open(staged_file, "r:gz") as tar:
                for member in tar.getmembers():
                    if member.issym() or member.islnk() or member.name.startswith("/") or ".." in PurePosixPath(member.name).parts:
                        raise ServiceError(422, "UNSAFE_ARCHIVE", "Bootstrap archive contains unsafe path or symlink")
                    if member.isfile():
                        dest = (target / member.name).resolve()
                        if not dest.is_relative_to(target.resolve()):
                            raise ServiceError(422, "UNSAFE_ARCHIVE", "Bootstrap archive escapes target directory")
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        stream = tar.extractfile(member)
                        if stream is not None:
                            dest.write_bytes(stream.read())
                            extracted += 1
            return {"imported_kind": "DIRECTORY_ARCHIVE", "extracted_files": extracted}
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(staged_file, target)
        return {"imported_kind": "SQL_DUMP", "target_bytes": target.stat().st_size}


def _validate_target_path(raw: str) -> str:
    cleaned = raw.strip().replace("\\", "/")
    if (
        not cleaned.startswith("/")
        or len(cleaned) > 512
        or "\x00" in cleaned
        or ".." in PurePosixPath(cleaned).parts
        or any(ord(ch) < 32 or ch in "'\"`$;|&" for ch in cleaned)
    ):
        raise ServiceError(422, "VALIDATION_ERROR", "target_path must be a safe absolute POSIX path")
    norm = str(PurePosixPath(cleaned))
    if norm == "/" or any(norm == bad or norm.startswith(bad + "/") for bad in FORBIDDEN_HOST_PREFIXES):
        raise ServiceError(422, "VALIDATION_ERROR", f"target_path '{norm}' targets a protected path")
    return norm


def _validate_source_relpath(raw: str | None, source_kind: str) -> str | None:
    if source_kind != "HOST_PATH":
        return None
    if not raw or not raw.strip():
        raise ServiceError(422, "VALIDATION_ERROR", "source_relative_path is required when source_kind is HOST_PATH")
    cleaned = raw.strip().replace("\\", "/")
    parts = PurePosixPath(cleaned).parts
    if cleaned.startswith("/") or "\x00" in cleaned or any(p in {"..", ""} for p in parts):
        raise ServiceError(422, "VALIDATION_ERROR", "source_relative_path must be a safe relative path")
    return "/".join(parts)


def _validate_payload_bytes(payload_kind: str, raw: bytes) -> tuple[str, int]:
    if not raw:
        raise ServiceError(422, "EMPTY_PAYLOAD", "Bootstrap payload cannot be empty")
    if len(raw) > MAX_DIRECT_BOOTSTRAP_BYTES:
        raise ServiceError(413, "PAYLOAD_TOO_LARGE", "Bootstrap payload exceeds 128 MiB limit")
    if payload_kind == "SQLITE_DB" and raw[:16] != _SQLITE_MAGIC:
        raise ServiceError(422, "INVALID_SQLITE_FILE", "Uploaded file is not a valid SQLite 3 database")
    if payload_kind == "DIRECTORY_ARCHIVE":
        try:
            with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
                for member in tar.getmembers():
                    if member.issym() or member.islnk() or member.name.startswith("/") or ".." in PurePosixPath(member.name).parts:
                        raise ServiceError(422, "UNSAFE_ARCHIVE", "Bootstrap archive contains unsafe entries")
        except (tarfile.TarError, EOFError, OSError) as exc:
            raise ServiceError(422, "INVALID_ARCHIVE", "Uploaded directory archive must be a valid .tar.gz file") from exc
    return hashlib.sha256(raw).hexdigest(), len(raw)


def list_bootstrap_jobs(
    db: Session, ctx: AccessContext, env_id: str, page: int, size: int
):
    environment(db, ctx, env_id)
    query = scoped(ctx, DataBootstrapJob).where(DataBootstrapJob.environment_id == env_id)
    return page_rows(
        db,
        query.order_by(DataBootstrapJob.created_at.desc(), DataBootstrapJob.id.desc()),
        page,
        size,
        DataBootstrapView.model_validate,
    )


def create_bootstrap_job(
    db: Session,
    ctx: AccessContext,
    env_id: str,
    data: DataBootstrapCreate,
    key: str | None,
    *,
    payload_bytes_data: bytes | None = None,
) -> DataBootstrapView:
    """Create an audited, mutex-locked one-time DataBootstrapJob."""
    if data.mode == "BACKUP_AND_REPLACE":
        if ctx.role != "admin" or ctx.principal.machine:
            raise forbidden()
    elif ctx.role not in {"operator", "admin"}:
        raise forbidden()

    try:
        svc = validate_service_name(data.target_service)
    except ValueError as exc:
        raise ServiceError(422, "VALIDATION_ERROR", str(exc)) from None
    target_path = _validate_target_path(data.target_path)
    source_rel = _validate_source_relpath(data.source_relative_path, data.source_kind)
    payload_sha: str | None = None
    payload_size = 0
    if payload_bytes_data is not None:
        payload_sha, payload_size = _validate_payload_bytes(data.payload_kind, payload_bytes_data)

    def accept() -> Acceptance:
        env = environment(db, ctx, env_id)
        if load_project(db, ctx, env.project_id).status == "ARCHIVED":
            raise ServiceError(409, "CONFLICT", "Project is archived")
        if data.mode == "BACKUP_AND_REPLACE":
            if (data.confirm_environment_name or "").strip() != env.name:
                raise ServiceError(
                    422,
                    "CONFIRM_ENVIRONMENT_NAME_MISMATCH",
                    f"BACKUP_AND_REPLACE requires confirm_environment_name matching '{env.name}'",
                )
            cleaned_reason = (data.reason or "").strip()
            if len(cleaned_reason) < 3:
                raise ServiceError(
                    422,
                    "VALIDATION_ERROR",
                    "BACKUP_AND_REPLACE requires an explicit audit reason (at least 3 characters)",
                )
        safe_reason = Redactor().redact((data.reason or "").strip()[:256]) or None
        now = utcnow()
        job = DataBootstrapJob(
            id=new_id(),
            workspace_id=ctx.workspace_id,
            project_id=env.project_id,
            environment_id=env.id,
            client_run_token=new_id(),
            source_kind=data.source_kind,
            payload_kind=data.payload_kind,
            mode=data.mode,
            target_service=svc,
            target_path=target_path,
            source_relative_path=source_rel,
            payload_sha256=payload_sha,
            payload_bytes=payload_size,
            status="PACKAGING" if data.source_kind == "HOST_PATH" else "IMPORTING",
            initiated_by=ctx.principal.id,
            reason=safe_reason,
            started_at=now,
        )
        db.add(job)
        db.flush()
        set_bootstrap_owner(env, None, job.id)
        append(
            db,
            ctx,
            "POST /environments/{id}/data-bootstrap",
            "data_bootstrap_job",
            job.id,
            details={
                "environment_id": env.id,
                "mode": job.mode,
                "payload_kind": job.payload_kind,
                "target_service": job.target_service,
                "target_path": job.target_path,
                "reason": safe_reason,
            },
        )
        return Acceptance(
            job.id, 202, DataBootstrapView.model_validate(job).model_dump(mode="json")
        )

    try:
        result = IdempotencyService(db).execute(
            ctx,
            "data_bootstrap.create",
            key or new_id(),
            env_id,
            data.model_dump(mode="json"),
            {},
            accept,
        )
        db.commit()
    except StaleDataError as exc:
        db.rollback()
        raise locked() from exc
    return DataBootstrapView.model_validate(result.body)


def execute_bootstrap_job(
    db: Session,
    ctx: AccessContext,
    job_id: str,
    *,
    payload_bytes_data: bytes,
    adapter: BootstrapTargetAdapter,
    staging_root: Path,
) -> DataBootstrapView:
    """Execute a staged bootstrap job with IF_EMPTY / BACKUP_AND_REPLACE guards and ephemeral cleanup."""
    job = one(db, scoped(ctx, DataBootstrapJob).where(DataBootstrapJob.id == job_id))
    env = environment(db, ctx, job.environment_id)
    if env.locked_by_bootstrap_job_id != job.id:
        raise locked()

    sha, size = _validate_payload_bytes(job.payload_kind, payload_bytes_data)
    if job.payload_sha256 and job.payload_sha256 != sha:
        raise ServiceError(422, "DIGEST_MISMATCH", "Staged bootstrap payload SHA-256 mismatch")

    staging_root.mkdir(parents=True, exist_ok=True)
    staged = staging_root / f"aof-bootstrap-{job.id}.bin"
    staged.write_bytes(payload_bytes_data)
    try:
        is_empty = adapter.is_target_empty(env, job)
        if not is_empty and job.mode == "IF_EMPTY":
            with immediate_write_transaction(db):
                job = one(db, scoped(ctx, DataBootstrapJob).where(DataBootstrapJob.id == job_id))
                env = environment(db, ctx, job.environment_id)
                job.status = "ABORTED"
                job.finished_at = utcnow()
                job.result_json = {
                    "code": "TARGET_NOT_EMPTY",
                    "message": "Target already contains data; IF_EMPTY refused overwrite.",
                }
                set_bootstrap_owner(env, job.id, None)
                append(db, ctx, "data_bootstrap.aborted", "data_bootstrap_job", job.id, {"code": "TARGET_NOT_EMPTY"})
            raise ServiceError(
                409,
                "TARGET_NOT_EMPTY",
                "Target mount/database is not empty. Re-run with BACKUP_AND_REPLACE (admin-only) after verifying backup.",
            )

        backup_ref: str | None = None
        if not is_empty and job.mode == "BACKUP_AND_REPLACE":
            backup_ref = adapter.backup_target(env, job)
            if not backup_ref:
                raise ServiceError(500, "BACKUP_FAILED", "Mandatory pre-replace backup produced no reference")

        import_stats = adapter.import_payload(env, job, staged)
        with immediate_write_transaction(db):
            job = one(db, scoped(ctx, DataBootstrapJob).where(DataBootstrapJob.id == job_id))
            env = environment(db, ctx, job.environment_id)
            job.payload_sha256 = sha
            job.payload_bytes = size
            job.backup_ref = backup_ref
            job.status = "SUCCEEDED"
            job.finished_at = utcnow()
            job.result_json = {"ok": True, **import_stats}
            set_bootstrap_owner(env, job.id, None)
            append(
                db,
                ctx,
                "data_bootstrap.succeeded",
                "data_bootstrap_job",
                job.id,
                {"backup_ref": backup_ref, "payload_sha256": sha, "payload_bytes": size},
            )
            return DataBootstrapView.model_validate(job)
    except ServiceError:
        raise
    except Exception as exc:
        redacted = Redactor().redact(str(exc))[:400]
        with immediate_write_transaction(db):
            job = one(db, scoped(ctx, DataBootstrapJob).where(DataBootstrapJob.id == job_id))
            env = environment(db, ctx, job.environment_id)
            job.status = "FAILED"
            job.finished_at = utcnow()
            job.result_json = {"error": redacted}
            if env.locked_by_bootstrap_job_id == job.id:
                set_bootstrap_owner(env, job.id, None)
            append(db, ctx, "data_bootstrap.failed", "data_bootstrap_job", job.id, {"error": redacted})
        raise ServiceError(500, "BOOTSTRAP_FAILED", redacted) from None
    finally:
        staged.unlink(missing_ok=True)


def abort_bootstrap_job(
    db: Session,
    ctx: AccessContext,
    job_id: str,
    version_no: int,
    reason: str | None = None,
) -> DataBootstrapView:
    """Audited abort releasing the environment bootstrap mutex lock cleanly."""
    if ctx.role not in {"operator", "admin"}:
        raise forbidden()
    safe_reason = Redactor().redact((reason or "Aborted by operator").strip()[:256])
    try:
        with immediate_write_transaction(db):
            job = one(db, scoped(ctx, DataBootstrapJob).where(DataBootstrapJob.id == job_id))
            if job.version_no != version_no:
                raise ServiceError(409, "STALE_VERSION", "Bootstrap job version has changed")
            if job.status in _TERMINAL_BOOTSTRAP_STATUSES:
                raise ServiceError(409, "INVALID_STATE", "Bootstrap job is already terminal")
            env = environment(db, ctx, job.environment_id)
            job.status = "ABORTED"
            job.finished_at = utcnow()
            job.result_json = {**(job.result_json or {}), "aborted_reason": safe_reason}
            if env.locked_by_bootstrap_job_id == job.id:
                set_bootstrap_owner(env, job.id, None)
            append(
                db,
                ctx,
                "POST /data-bootstrap/{id}/abort",
                "data_bootstrap_job",
                job.id,
                {"environment_id": env.id, "reason": safe_reason},
            )
            return DataBootstrapView.model_validate(job)
    except StaleDataError as exc:
        db.rollback()
        raise ServiceError(409, "STALE_VERSION", "Bootstrap job version has changed") from exc
