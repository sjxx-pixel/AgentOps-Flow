"""Local Eval SDK dataset version resolution and Wire v1 SELF_REPORTED ingestion."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from sqlalchemy.exc import IntegrityError

from app.adapters.eval import EgressDenied, EvalIngestionError
from app.adapters.protocols import EvalBinding
from app.core.db import scoped
from app.core.errors import ServiceError, conflict, invalid
from app.core.eval_policy import UnknownModelProfile
from app.domains.audit import append
from app.domains.projects import load_project, require_operator
from app.models import EvalCase, EvalDataset, EvalDatasetVersion, EvalRun

from .datasets import (
    LIMIT,
    _check_raw_import_not_bypassing_unapproved_candidate,
    _load_approved_io_contract,
    _validate_case_assertions,
    _validate_case_verification_contracts,
    canonical,
    canonical_case_for_digest,
    case_rows,
)
from .dispatch import bound_version, profiles_for
from .run_ingestion import (
    _IngestionState,
    _parse_and_validate_ingestion,
    _persist_ingested_run,
    _redact_run_payload,
    _resolve_existing_import_run,
)


def _dataset_has_governed_approvals(db, ctx, dataset_id: str) -> bool:
    rows = db.scalars(
        scoped(ctx, EvalDatasetVersion).where(EvalDatasetVersion.dataset_id == dataset_id)
    ).all()
    for ver in rows:
        manifest = ver.approval_manifest_json
        if isinstance(manifest, dict) and manifest.get("mode") in (
            "HUMAN_ATTESTED_IMPORT",
            "CANDIDATE_APPROVAL",
            "HUMAN_PROMOTION",
        ):
            return True
    return False


def _ensure_local_sdk_dataset(db, ctx, project_id: str, name: str) -> EvalDataset:
    existing = db.scalar(
        scoped(ctx, EvalDataset).where(
            EvalDataset.project_id == project_id,
            EvalDataset.name == name,
        )
    )
    if existing is not None:
        return existing
    try:
        with db.begin_nested():
            created = EvalDataset(
                workspace_id=ctx.workspace_id,
                project_id=project_id,
                name=name,
                sensitivity_level="INTERNAL",
                allow_external_llm=False,
            )
            db.add(created)
            db.flush()
            append(
                db,
                ctx,
                "eval_dataset.local_sdk_create",
                "eval_dataset",
                created.id,
                details={"name": name},
            )
            return created
    except IntegrityError:
        found = db.scalar(
            scoped(ctx, EvalDataset).where(
                EvalDataset.project_id == project_id,
                EvalDataset.name == name,
            )
        )
        if found is None:
            raise
        return found


def resolve_or_create_local_sdk_dataset_version(
    db,
    ctx,
    project_id: str,
    *,
    dataset_version_id: str | None,
    dataset_spec: Any | None,
) -> tuple[EvalDatasetVersion, EvalDataset]:
    """Resolve an existing DatasetVersion or idempotently create/reuse an inline SDK DatasetVersion."""
    require_operator(ctx)
    load_project(db, ctx, project_id)
    if dataset_version_id is not None:
        return bound_version(db, ctx, project_id, dataset_version_id)
    if dataset_spec is None:
        raise invalid("Supply dataset_version_id or inline dataset")

    raw_cases = [
        c.model_dump() if hasattr(c, "model_dump") else dict(c)
        for c in dataset_spec.cases
    ]
    cases = [dict(c) for c in sorted(raw_cases, key=lambda item: item["case_key"])]
    if not cases or len(cases) > 10000 or len({c["case_key"] for c in cases}) != len(cases):
        raise invalid("Inline dataset must contain 1..10000 unique case_key entries")

    _validate_case_assertions(cases)
    live_contract = _load_approved_io_contract(db, ctx, project_id)
    _validate_case_verification_contracts(
        cases, raw_import=True, io_contract=live_contract
    )
    target_ds = _ensure_local_sdk_dataset(db, ctx, project_id, dataset_spec.name)
    _check_raw_import_not_bypassing_unapproved_candidate(db, ctx, target_ds, cases)

    try:
        encoded = canonical([canonical_case_for_digest(c) for c in cases])
    except (ValueError, RecursionError):
        raise invalid("Dataset must contain finite, UTF-8 encodable JSON") from None
    if len(encoded) > LIMIT:
        raise ServiceError(413, "TOO_LARGE", "Dataset exceeds 32 MiB")
    sha = hashlib.sha256(encoded).hexdigest()

    explicit_tag = getattr(dataset_spec, "version_tag", None)
    if explicit_tag:
        by_tag = db.scalar(
            scoped(ctx, EvalDatasetVersion).where(
                EvalDatasetVersion.dataset_id == target_ds.id,
                EvalDatasetVersion.version_tag == explicit_tag,
            )
        )
        if by_tag is not None:
            if by_tag.content_sha256 != sha:
                raise conflict("Version tag already identifies different content")
            return by_tag, target_ds
    else:
        by_hash = db.scalar(
            scoped(ctx, EvalDatasetVersion)
            .where(
                EvalDatasetVersion.dataset_id == target_ds.id,
                EvalDatasetVersion.content_sha256 == sha,
            )
            .order_by(EvalDatasetVersion.created_at.desc(), EvalDatasetVersion.id.desc())
            .limit(1)
        )
        if by_hash is not None:
            return by_hash, target_ds

    if ctx.principal.machine and _dataset_has_governed_approvals(db, ctx, target_ds.id):
        raise ServiceError(
            403,
            "HUMAN_APPROVAL_REQUIRED",
            "Machine tokens cannot append new inline versions to a human-governed dataset; bind to an existing dataset_version_id or use a separate local SDK dataset name",
        )

    tag = explicit_tag or f"sdk-{sha[:12]}"
    try:
        with db.begin_nested():
            ver = EvalDatasetVersion(
                workspace_id=ctx.workspace_id,
                dataset_id=target_ds.id,
                version_tag=tag,
                content_sha256=sha,
                case_count=len(cases),
                critical_case_count=sum(bool(c["is_critical"]) for c in cases),
                approval_manifest_json={
                    "mode": "LOCAL_SDK_INLINE",
                    "inherited_allow_external_llm": False,
                    "dataset_content_sha256": sha,
                },
            )
            db.add(ver)
            db.flush()
            db.add_all(
                EvalCase(workspace_id=ctx.workspace_id, dataset_version_id=ver.id, **c)
                for c in cases
            )
            append(
                db,
                ctx,
                "eval_dataset_version.local_sdk_create",
                "eval_dataset_version",
                ver.id,
                details={"dataset_id": target_ds.id, "version_tag": tag},
            )
            return ver, target_ds
    except IntegrityError:
        found_ver = db.scalar(
            scoped(ctx, EvalDatasetVersion).where(
                EvalDatasetVersion.dataset_id == target_ds.id,
                EvalDatasetVersion.version_tag == tag,
            )
        )
        if found_ver is None:
            raise
        if found_ver.content_sha256 != sha:
            raise conflict("Version tag already identifies different content") from None
        return found_ver, target_ds


def import_local_sdk_report(
    db,
    ctx,
    report_doc: dict[str, Any],
    *,
    pipeline,
    version: EvalDatasetVersion,
    owner: EvalDataset,
    redactor,
    observability=None,
) -> EvalRun:
    """Validate and persist a Wire v1 local SDK run with strict LOCAL_SDK / SELF_REPORTED provenance."""
    require_operator(ctx)
    if not isinstance(report_doc, dict) or report_doc.get("schema_version") != 1:
        raise invalid("Local SDK submission requires a Wire Protocol v1 report")
    raw_run = report_doc.get("run")
    raw_cases = report_doc.get("cases")
    if not isinstance(raw_run, dict) or not isinstance(raw_cases, list):
        raise invalid("Invalid Wire Protocol v1 report structure")

    bound_run = dict(raw_run)
    bound_run["pipeline_run_id"] = pipeline.id
    bound_run["dataset_version_id"] = version.id
    if pipeline.commit_sha is not None:
        bound_run["commit_sha"] = pipeline.commit_sha

    total_trials = bound_run.get("total_trials", 1)
    trial_index = bound_run.get("trial_index", 1)
    if type(total_trials) is not int or not 1 <= total_trials <= 5:
        raise invalid("total_trials must be an integer in 1..5")
    if type(trial_index) is not int or trial_index != 1:
        raise invalid("trial_index must be 1 for composite Wire v1 reports")

    raw_bytes = json.dumps(
        {"schema_version": 1, "run": bound_run, "cases": raw_cases},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    binding = EvalBinding(pipeline.id, version.id, 1)

    state = _IngestionState(
        pipeline=pipeline,
        version=version,
        owner=owner,
        members={row.case_key: row for row in case_rows(db, ctx, version.id)},
        profiles=profiles_for(db, ctx),
        stage={},
        knowledge_stage={},
        pinned=None,
        stored_obs_artifacts={},
        can_rollback_for_io=False,
    )
    try:
        _parse_and_validate_ingestion(
            db,
            ctx,
            state,
            raw_bytes,
            binding,
            scheduled=False,
            direct_attested=False,
            total_trials=total_trials,
            expected_trial_index=1,
        )
    except EgressDenied:
        raise invalid("EGRESS_DENIED") from None
    except UnknownModelProfile:
        raise invalid("Unknown model profile") from None
    except EvalIngestionError as exc:
        raise invalid(str(exc)) from None
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise invalid(f"Invalid local SDK evaluation report: {exc}") from None

    assert state.data is not None
    completed = state.data.get("status") == "COMPLETED"
    state.data.update(
        origin="LOCAL_SDK",
        trust_level="SELF_REPORTED" if completed else "UNVERIFIED",
        integrity_status="VERIFIED" if completed else "FAILED",
        integrity_reasons_json=None if completed else ["REPORT_STATUS_NOT_COMPLETED"],
        wire_version=1,
        execution_id=None,
        authoritative_config_sha256=None,
        evidence_manifest_sha256=None,
        verified_at=None,
    )
    _redact_run_payload(state.data, redactor)
    existing = _resolve_existing_import_run(
        db, ctx, state, scheduled=False, default_origin="LOCAL_SDK"
    )
    if existing is not None:
        return existing
    row = _persist_ingested_run(
        db,
        ctx,
        state,
        redactor,
        allow_cache_attachment=False,
        observability=observability,
    )
    append(
        db,
        ctx,
        "eval_run.local_sdk_submit",
        "eval_run",
        row.id,
        details={
            "pipeline_run_id": pipeline.id,
            "dataset_version_id": version.id,
            "origin": row.origin,
            "trust_level": row.trust_level,
        },
    )
    return row
