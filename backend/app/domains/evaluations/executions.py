"""Platform-controlled evaluation execution lifecycle, input-only projection, and Ed25519 attestation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
import hashlib
import hmac
from io import BytesIO
import secrets
from typing import Iterable

from pydantic import SecretBytes
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.adapters.protocols import ArtifactRef, AttestationPayload, EvalReport, SealedSecret
from app.core.attestation import (
    AttestationError,
    VerifierKeyRing,
    project_input_only_case_dict,
    serialize_projected_inputs_jsonl,
    sha256_str,
)
from app.core.context import AccessContext, Principal
from app.core.eval_policy import (
    VALID_EXECUTION_MODES,
    canonical_engine_plan_hash,
    eval_stage,
    normalize_stage_engines,
    validate_attested_stage_policy,
)
from app.core.db import one, scoped
from app.core.errors import ServiceError, forbidden, missing
from app.domains.audit import append
from app.domains.projects import require_operator
from app.models import (
    Artifact,
    EvalCase,
    EvalExecution,
    PipelineBlueprint,
    PipelineRun,
    User,
)
from app.models.base import new_id, utcnow
from .datasets import case_rows, conflict, digest, invalid
from .dispatch import bound_version


def _load_pipeline_run(db, ctx: AccessContext, identifier: str) -> PipelineRun:
    return one(db, scoped(ctx, PipelineRun).where(PipelineRun.id == identifier))

ACTIVE_PIPELINE_STATES = frozenset({"CREATED", "TRIGGERING", "QUEUED", "RUNNING"})
DISPATCHED_PIPELINE_STATES = frozenset({"QUEUED", "RUNNING"})


@dataclass(frozen=True)
class PreparedExecutionInputs:
    project_id: str
    pipeline_run_id: str
    dataset_version_id: str
    dataset_full_sha256: str
    authoritative_config_sha256: str
    projected_bytes: bytes
    input_sha256: str


@dataclass(frozen=True)
class IssuedExecution:
    execution: EvalExecution
    challenge: str
    input_fetch_token: str


@dataclass(frozen=True)
class ProjectedInputsSource:
    workspace_id: str
    execution_id: str
    expected_sha256: str
    artifact_ref: ArtifactRef | None = None
    inline_bytes: bytes | None = None


def project_input_only_case(case: EvalCase) -> dict:
    """Project ONLY input fields for untrusted SUT execution (strictly strips expected answers/tools/contexts)."""
    return project_input_only_case_dict(
        {
            "case_key": case.case_key,
            "category": case.category,
            "tags_json": case.tags_json,
            "is_critical": case.is_critical,
            "input_json": case.input_json,
        }
    )


def build_projected_inputs_jsonl(cases: Iterable[EvalCase]) -> tuple[bytes, str]:
    """Serialize input-only projected cases deterministically to NDJSON and return (bytes, sha256)."""
    return serialize_projected_inputs_jsonl(
        {
            "case_key": case.case_key,
            "category": case.category,
            "tags_json": case.tags_json,
            "is_critical": case.is_critical,
            "input_json": case.input_json,
        }
        for case in cases
    )


def compute_authoritative_config_sha256(
    *,
    workspace_id: str,
    project_id: str,
    pipeline_run_id: str,
    commit_sha: str | None,
    dataset_version_id: str,
    dataset_full_sha256: str,
    execution_mode: str,
    trial_index: int,
    total_trials: int,
    evaluator_type: str | None = None,
    eval_config_hash: str | None = None,
    model_config_sha256: str | None = None,
    sut_artifact_sha256: str | None = None,
    engines_plan_sha256: str | None = None,
    source_snapshot_id: str | None = None,
) -> str:
    payload: dict[str, object] = {
        "version": 2,
        "workspace_id": workspace_id,
        "project_id": project_id,
        "pipeline_run_id": pipeline_run_id,
        "commit_sha": commit_sha,
        "dataset_version_id": dataset_version_id,
        "dataset_full_sha256": dataset_full_sha256,
        "execution_mode": execution_mode,
        "trial_index": trial_index,
        "total_trials": total_trials,
        "evaluator_type": evaluator_type,
        "eval_config_hash": eval_config_hash,
        "model_config_sha256": model_config_sha256,
    }
    if sut_artifact_sha256 is not None:
        payload["sut_artifact_sha256"] = sut_artifact_sha256
    if engines_plan_sha256 is not None:
        payload["engines_plan_sha256"] = engines_plan_sha256
    if source_snapshot_id is not None:
        payload["source_snapshot_id"] = source_snapshot_id
    return digest(payload)


def authoritative_stage_config(
    db, ctx, pipeline, version, *, requested_mode: str | None = None
) -> tuple[dict, str]:
    """Load the pinned blueprint's enabled eval stage and derive its authoritative config digest."""
    if not version.case_count or version.case_count <= 0:
        raise invalid("Cannot issue evaluation execution for an empty dataset")
    blueprint = one(
        db,
        scoped(ctx, PipelineBlueprint).where(
            PipelineBlueprint.id == pipeline.blueprint_id,
            PipelineBlueprint.project_id == pipeline.project_id,
        ),
    )
    stage = eval_stage(blueprint.stage_config_json)
    if stage is None:
        raise conflict("Pipeline blueprint does not have an enabled eval stage")
    if stage.get("dataset_version_id") != version.id:
        raise conflict("Dataset version is not bound to the pipeline blueprint eval stage")
    try:
        stage_mode = validate_attested_stage_policy(
            stage,
            existing_jenkinsfile=blueprint.existing_jenkinsfile_mode == "EXISTING",
            enabled=True,
        )
    except ValueError as exc:
        raise conflict(str(exc)) from None
    if requested_mode == "PLATFORM_ATTESTED" and stage_mode != "PLATFORM_ATTESTED":
        raise conflict("Blueprint eval stage is not configured for PLATFORM_ATTESTED mode")
    engines_plan_sha: str | None = None
    if stage.get("engines") is not None:
        engines_plan_sha = canonical_engine_plan_hash(normalize_stage_engines(stage))
    auth_cfg_sha = compute_authoritative_config_sha256(
        workspace_id=ctx.workspace_id,
        project_id=pipeline.project_id,
        pipeline_run_id=pipeline.id,
        commit_sha=pipeline.commit_sha,
        dataset_version_id=version.id,
        dataset_full_sha256=version.content_sha256,
        execution_mode=stage_mode,
        trial_index=stage.get("trial_index", 1),
        total_trials=stage["total_trials"],
        evaluator_type=stage.get("evaluator_type"),
        eval_config_hash=stage.get("eval_config_hash"),
        model_config_sha256=digest(stage.get("model_config_json") or {}),
        sut_artifact_sha256=stage.get("sut_artifact_sha256"),
        engines_plan_sha256=engines_plan_sha,
        source_snapshot_id=getattr(pipeline, "source_snapshot_id", None),
    )
    return stage, auth_cfg_sha


def build_manifest_body(attestation: AttestationPayload) -> dict:
    """Construct the exact canonical manifest body covered by the Ed25519 signature."""
    return {
        "schema_version": 2,
        "execution_id": attestation.execution_id,
        "challenge": attestation.challenge,
        "dataset_input_sha256": attestation.dataset_input_sha256,
        "dataset_full_sha256": attestation.dataset_full_sha256,
        "authoritative_config_sha256": attestation.authoritative_config_sha256,
        "observations_sha256": attestation.observations_sha256,
        "report_payload_sha256": attestation.report_payload_sha256,
        "signed_at": attestation.signed_at,
    }


def prepare_execution_inputs(
    db,
    ctx,
    pipeline_run_id: str,
    dataset_version_id: str,
    *,
    execution_mode: str = "PLATFORM_ATTESTED",
    allow_pre_dispatch: bool = False,
) -> PreparedExecutionInputs:
    """Read and validate pipeline/dataset inputs without performing external I/O or mutating DB state."""
    require_operator(ctx)
    if execution_mode not in VALID_EXECUTION_MODES:
        raise invalid("Unsupported execution mode")
    pipeline = _load_pipeline_run(db, ctx, pipeline_run_id)
    allowed_states = ACTIVE_PIPELINE_STATES if allow_pre_dispatch else DISPATCHED_PIPELINE_STATES
    if pipeline.status not in allowed_states:
        raise conflict("Pipeline run is not in an eligible state for evaluation execution")
    version, _ = bound_version(db, ctx, pipeline.project_id, dataset_version_id)
    _, authoritative_config_sha256 = authoritative_stage_config(
        db, ctx, pipeline, version, requested_mode=execution_mode
    )
    cases = list(case_rows(db, ctx, version.id))
    projected_bytes, input_sha256 = build_projected_inputs_jsonl(cases)
    return PreparedExecutionInputs(
        project_id=pipeline.project_id,
        pipeline_run_id=pipeline.id,
        dataset_version_id=version.id,
        dataset_full_sha256=version.content_sha256,
        authoritative_config_sha256=authoritative_config_sha256,
        projected_bytes=projected_bytes,
        input_sha256=input_sha256,
    )


def store_execution_inputs(ctx, prepared: PreparedExecutionInputs, artifact_store) -> ArtifactRef | None:
    """Store projected input bytes in ArtifactStore OUTSIDE any DB transaction."""
    if artifact_store is None:
        return None
    return artifact_store.put(ctx, BytesIO(prepared.projected_bytes), prepared.input_sha256)


def persist_issued_execution(
    db,
    ctx,
    prepared: PreparedExecutionInputs,
    *,
    execution_mode: str = "PLATFORM_ATTESTED",
    verifier_key_id: str | None,
    ttl_seconds: int = 3600,
    stored_artifact: ArtifactRef | None = None,
    secret_provider=None,
    allow_pre_dispatch: bool = False,
) -> IssuedExecution:
    """Atomically persist a single active EvalExecution inside the caller's transaction."""
    require_operator(ctx)
    if execution_mode == "PLATFORM_ATTESTED" and not verifier_key_id:
        raise invalid("Verifier key_id is required for PLATFORM_ATTESTED executions")
    if not 60 <= ttl_seconds <= 86400:
        raise invalid("Execution TTL must be between 60 and 86400 seconds")

    current_pipe = _load_pipeline_run(db, ctx, prepared.pipeline_run_id)
    allowed_states = ACTIVE_PIPELINE_STATES if allow_pre_dispatch else DISPATCHED_PIPELINE_STATES
    if current_pipe.status not in allowed_states:
        raise conflict("Pipeline run is no longer in an eligible state for evaluation execution")

    existing_active = db.scalar(
        scoped(ctx, EvalExecution).where(
            EvalExecution.pipeline_run_id == prepared.pipeline_run_id,
            EvalExecution.dataset_version_id == prepared.dataset_version_id,
            EvalExecution.status.in_(("ISSUED", "CONSUMED")),
        )
    )
    if existing_active is not None:
        raise conflict("An active or consumed evaluation execution already exists for this run")

    execution_id = new_id()
    challenge = secrets.token_hex(32)
    input_fetch_token = secrets.token_hex(32)
    expires_at = utcnow() + timedelta(seconds=ttl_seconds)

    sealed_ct: str | None = None
    sealed_kv: str | None = None
    if secret_provider is not None:
        sealed = secret_provider.seal(ctx, execution_id, SecretBytes(challenge.encode("utf-8")))
        sealed_ct = sealed.ciphertext
        sealed_kv = sealed.key_version

    dataset_artifact_id: str | None = None
    if stored_artifact is not None:
        art = Artifact(
            workspace_id=ctx.workspace_id,
            project_id=prepared.project_id,
            pipeline_run_id=prepared.pipeline_run_id,
            name=f"eval-inputs-{execution_id}.jsonl",
            media_type="application/x-ndjson",
            storage_key=stored_artifact.storage_key,
            content_sha256=stored_artifact.sha256,
            size_bytes=stored_artifact.size_bytes,
        )
        db.add(art)
        db.flush()
        dataset_artifact_id = art.id

    row = EvalExecution(
        id=execution_id,
        workspace_id=ctx.workspace_id,
        project_id=prepared.project_id,
        pipeline_run_id=prepared.pipeline_run_id,
        dataset_version_id=prepared.dataset_version_id,
        execution_mode=execution_mode,
        status="ISSUED",
        challenge_sha256=sha256_str(challenge),
        sealed_challenge=sealed_ct,
        sealed_challenge_key_version=sealed_kv,
        input_fetch_token_sha256=sha256_str(input_fetch_token),
        dataset_input_sha256=prepared.input_sha256,
        dataset_full_sha256=prepared.dataset_full_sha256,
        dataset_artifact_id=dataset_artifact_id,
        authoritative_config_sha256=prepared.authoritative_config_sha256,
        verifier_key_id=verifier_key_id,
        expires_at=expires_at,
    )
    db.add(row)
    try:
        db.flush()
    except IntegrityError:
        raise conflict("An active or consumed evaluation execution already exists for this run") from None
    append(
        db,
        ctx,
        "eval_execution.issue",
        "eval_execution",
        row.id,
        details={
            "pipeline_run_id": prepared.pipeline_run_id,
            "dataset_version_id": prepared.dataset_version_id,
            "execution_mode": execution_mode,
            "dataset_input_sha256": prepared.input_sha256,
            "verifier_key_id": verifier_key_id,
        },
    )
    return IssuedExecution(
        execution=row,
        challenge=challenge,
        input_fetch_token=input_fetch_token,
    )


def _wipe_sealed_challenge(row: EvalExecution) -> None:
    row.sealed_challenge = None
    row.sealed_challenge_key_version = None


def _transition_execution(
    db,
    row: EvalExecution,
    target_status: str,
    *,
    operation: str,
    ctx: AccessContext | None = None,
    details: dict | None = None,
    flush: bool = True,
) -> None:
    """Centralized terminal transition: update status, always wipe sealed challenge, and append audit."""
    row.status = target_status
    _wipe_sealed_challenge(row)
    if ctx is not None:
        append(db, ctx, operation, "eval_execution", row.id, details=details)
    else:
        actor_id = _system_actor_id(db, row.workspace_id)
        if actor_id:
            sys_ctx = AccessContext(
                Principal(actor_id, row.workspace_id, machine=True),
                row.workspace_id,
                "admin",
                new_id(),
            )
            append(db, sys_ctx, operation, "eval_execution", row.id, details=details)
    if flush:
        db.flush()


def claim_execution_challenge(db, ctx, execution_id: str, *, secret_provider) -> str:
    """One-time protected verifier handoff: unseal and immediately wipe sealed_challenge."""
    require_operator(ctx)
    if secret_provider is None:
        raise invalid("Secret provider unavailable")
    row = load_execution(db, ctx, execution_id)
    try:
        assert_execution_active(db, ctx, row)
    except AttestationError as exc:
        code = str(exc)
        if code == "EXECUTION_EXPIRED":
            db.commit()
            raise ServiceError(410, "EXECUTION_EXPIRED", "Execution has expired") from None
        raise conflict(code) from None
    if not row.sealed_challenge or not row.sealed_challenge_key_version:
        raise conflict("Execution challenge has already been claimed or is unavailable")
    raw = secret_provider.open(
        ctx,
        row.id,
        SealedSecret(row.sealed_challenge, row.sealed_challenge_key_version),
    ).get_secret_value().decode("utf-8")
    _wipe_sealed_challenge(row)
    db.flush()
    append(db, ctx, "eval_execution.claim_challenge", "eval_execution", row.id)
    return raw


def load_execution(db, ctx, execution_id: str) -> EvalExecution:
    return one(
        db,
        scoped(ctx, EvalExecution).where(EvalExecution.id == execution_id),
    )


def _system_actor_id(db, workspace_id: str) -> str | None:
    return db.scalar(
        select(User.id).where(
            User.workspace_id == workspace_id,
            User.identity_provider == "machine",
            User.subject == "system-reconciler",
        )
    )


def assert_execution_active(db, ctx, row: EvalExecution) -> None:
    """Validate execution lifecycle state and persist audited expiry if past expires_at."""
    if row.status == "CONSUMED":
        raise AttestationError("EXECUTION_ALREADY_CONSUMED")
    if row.status == "REVOKED":
        raise AttestationError("EXECUTION_REVOKED")
    if row.status == "EXPIRED" or row.expires_at <= utcnow():
        if row.status == "ISSUED":
            _transition_execution(
                db,
                row,
                "EXPIRED",
                operation="eval_execution.expire",
                ctx=ctx,
                details={"reason": "verify_after_expiry"},
            )
        raise AttestationError("EXECUTION_EXPIRED")
    if row.status != "ISSUED":
        raise AttestationError("EXECUTION_NOT_ISSUED")


def resolve_projected_inputs_source(
    db,
    workspace_id: str,
    execution_id: str,
    fetch_token: str,
    *,
    has_artifact_store: bool = True,
) -> ProjectedInputsSource:
    """Authorize token-scoped fetch in DB and return an artifact ref or inline projected bytes without external I/O."""
    if not workspace_id or not workspace_id.strip() or not fetch_token or not fetch_token.strip():
        raise forbidden()
    row = db.scalar(
        select(EvalExecution).where(
            EvalExecution.workspace_id == workspace_id.strip(),
            EvalExecution.id == execution_id,
        )
    )
    if row is None:
        raise missing()
    if not hmac.compare_digest(sha256_str(fetch_token.strip()), row.input_fetch_token_sha256):
        raise forbidden()
    if row.status != "ISSUED":
        raise ServiceError(409, "EXECUTION_NOT_ACTIVE", "Execution is no longer active")

    # Revoke fetch authorization if parent pipeline run has already terminated.
    pipe_status = db.scalar(
        select(PipelineRun.status).where(
            PipelineRun.workspace_id == row.workspace_id,
            PipelineRun.id == row.pipeline_run_id,
        )
    )
    if pipe_status not in ACTIVE_PIPELINE_STATES:
        _transition_execution(
            db,
            row,
            "REVOKED",
            operation="eval_execution.revoke",
            details={"reason": "parent_pipeline_terminal"},
        )
        db.commit()
        raise ServiceError(409, "EXECUTION_NOT_ACTIVE", "Parent pipeline run is no longer active")

    if row.expires_at <= utcnow():
        _transition_execution(
            db,
            row,
            "EXPIRED",
            operation="eval_execution.expire",
            details={"reason": "fetch_after_expiry"},
        )
        db.commit()
        raise ServiceError(410, "EXECUTION_EXPIRED", "Execution token has expired")

    expected_sha = row.dataset_input_sha256
    ws_id = row.workspace_id
    exec_id = row.id
    dataset_ver_id = row.dataset_version_id
    if row.dataset_artifact_id and has_artifact_store:
        art = db.scalar(
            select(Artifact).where(
                Artifact.workspace_id == ws_id,
                Artifact.id == row.dataset_artifact_id,
            )
        )
        if art is not None:
            return ProjectedInputsSource(
                workspace_id=ws_id,
                execution_id=exec_id,
                expected_sha256=expected_sha,
                artifact_ref=ArtifactRef(
                    workspace_id=ws_id,
                    sha256=art.content_sha256,
                    size_bytes=art.size_bytes,
                    storage_key=art.storage_key,
                ),
            )

    cases = list(
        db.scalars(
            select(EvalCase)
            .where(
                EvalCase.workspace_id == ws_id,
                EvalCase.dataset_version_id == dataset_ver_id,
            )
            .order_by(EvalCase.case_key)
        )
    )
    raw, sha = build_projected_inputs_jsonl(cases)
    if sha != expected_sha:
        raise ServiceError(
            500, "ARTIFACT_INTEGRITY_ERROR", "Projected dataset input digest mismatch"
        )
    return ProjectedInputsSource(
        workspace_id=ws_id,
        execution_id=exec_id,
        expected_sha256=sha,
        inline_bytes=raw,
    )


def read_projected_inputs_artifact(
    source: ProjectedInputsSource, *, artifact_store=None
) -> tuple[bytes, str]:
    """Read and hash-verify projected dataset inputs OUTSIDE any database transaction."""
    if source.artifact_ref is not None and artifact_store is not None:
        read_ctx = AccessContext(
            Principal(f"execution:{source.execution_id}", source.workspace_id, machine=True),
            source.workspace_id,
            "viewer",
            new_id(),
        )
        with artifact_store.read(read_ctx, source.artifact_ref) as stream:
            raw = stream.read()
        if hashlib.sha256(raw).hexdigest() != source.expected_sha256:
            raise ServiceError(
                500, "ARTIFACT_INTEGRITY_ERROR", "Stored dataset input artifact hash mismatch"
            )
        return raw, source.expected_sha256
    if source.inline_bytes is None:
        raise ServiceError(500, "ARTIFACT_INTEGRITY_ERROR", "Projected dataset inputs unavailable")
    return source.inline_bytes, source.expected_sha256


def verify_and_consume_execution(
    db,
    ctx,
    report: EvalReport,
    *,
    verifier_keys: VerifierKeyRing | None,
    expected_pipeline_run_id: str,
    expected_dataset_version_id: str,
    expected_authoritative_config_sha256: str | None = None,
) -> tuple[EvalExecution, str]:
    """Cryptographically verify a Wire v2 Ed25519 attestation and atomically consume the single-use challenge."""
    if report.schema_version != 2 or report.attestation is None:
        raise AttestationError("ATTESTATION_MISSING")
    if verifier_keys is None:
        raise AttestationError("VERIFIER_KEYRING_UNCONFIGURED")

    att = report.attestation
    row = db.scalar(
        scoped(ctx, EvalExecution)
        .where(EvalExecution.id == att.execution_id)
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise AttestationError("EXECUTION_NOT_FOUND")
    assert_execution_active(db, ctx, row)
    if row.execution_mode != "PLATFORM_ATTESTED":
        raise AttestationError("EXECUTION_MODE_NOT_ATTESTED")
    if (
        row.pipeline_run_id != expected_pipeline_run_id
        or row.dataset_version_id != expected_dataset_version_id
    ):
        raise AttestationError("EXECUTION_BINDING_MISMATCH")
    if not hmac.compare_digest(sha256_str(att.challenge), row.challenge_sha256):
        raise AttestationError("CHALLENGE_MISMATCH")
    if att.dataset_input_sha256 != row.dataset_input_sha256:
        raise AttestationError("DATASET_INPUT_HASH_MISMATCH")
    if att.dataset_full_sha256 != row.dataset_full_sha256:
        raise AttestationError("DATASET_FULL_HASH_MISMATCH")
    if att.authoritative_config_sha256 != row.authoritative_config_sha256:
        raise AttestationError("AUTHORITATIVE_CONFIG_HASH_MISMATCH")
    if (
        expected_authoritative_config_sha256 is not None
        and row.authoritative_config_sha256 != expected_authoritative_config_sha256
    ):
        raise AttestationError("AUTHORITATIVE_CONFIG_DRIFT")

    manifest_body = build_manifest_body(att)
    manifest_sha256 = verifier_keys.verify_manifest(
        manifest_body,
        algorithm=att.algorithm,
        key_id=att.key_id,
        signature_b64=att.signature,
        expected_key_id=row.verifier_key_id,
    )

    row.consumed_at = utcnow()
    row.manifest_sha256 = manifest_sha256
    _transition_execution(
        db,
        row,
        "CONSUMED",
        operation="eval_execution.consume",
        ctx=ctx,
        details={
            "pipeline_run_id": row.pipeline_run_id,
            "manifest_sha256": manifest_sha256,
            "verifier_key_id": att.key_id,
        },
    )
    return row, manifest_sha256


def revoke_execution(db, ctx, execution_id: str) -> EvalExecution:
    require_operator(ctx)
    row = load_execution(db, ctx, execution_id)
    if row.status != "ISSUED":
        raise conflict("Only ISSUED executions can be revoked")
    _transition_execution(
        db,
        row,
        "REVOKED",
        operation="eval_execution.revoke",
        ctx=ctx,
    )
    return row


def revoke_active_executions_for_run(db, ctx, pipeline_run_id: str) -> int:
    """Invalidate any remaining ISSUED execution tokens when a pipeline run terminates."""
    rows = list(
        db.scalars(
            scoped(ctx, EvalExecution).where(
                EvalExecution.pipeline_run_id == pipeline_run_id,
                EvalExecution.status == "ISSUED",
            )
        )
    )
    for row in rows:
        _transition_execution(
            db,
            row,
            "REVOKED",
            operation="eval_execution.revoke",
            ctx=ctx,
            details={"reason": "pipeline_run_finished"},
            flush=False,
        )
    if rows:
        db.flush()
    return len(rows)
