"""T1-T5 authority tier enforcement, snapshot integrity verification, and conflict detection (v1.6-A)."""

from __future__ import annotations

import hashlib
from typing import Any

from sqlalchemy.orm import Session

from app.core.context import AccessContext
from app.core.db import one, scoped
from app.core.errors import ServiceError
from app.core.security_guards import canonical_digest
from app.models.knowledge import KnowledgeSnapshot, KnowledgeSnapshotItem

AUTHORITATIVE_REFERENCE_TIERS = frozenset({"T1", "T2"})
RUNTIME_RETRIEVAL_TIERS = frozenset({"T3", "T4"})
OBSERVATION_ONLY_TIERS = frozenset({"T5"})


def compute_limitation_badges(
    *,
    authority_tier: str,
    version_strength: str,
    coverage_status: str,
    truncated: bool,
    allow_external_llm: bool,
) -> list[str]:
    badges: list[str] = []
    if authority_tier == "T4":
        badges.append("RUNTIME_GROUNDEDNESS_ONLY")
    elif authority_tier == "T5":
        badges.append("OBSERVATION_ONLY_NOT_ORACLE")
    elif authority_tier == "T3":
        badges.append("INGESTED_CORPUS_NON_AUTHORITATIVE")
    if coverage_status == "UNKNOWN":
        badges.append("COVERAGE_UNKNOWN")
    elif coverage_status == "SAMPLED" or truncated:
        badges.append("BOUNDED_SAMPLE")
    if version_strength in {"WEAK", "UNKNOWN"}:
        badges.append("WEAK_OR_UNKNOWN_SOURCE_VERSION")
    if not allow_external_llm:
        badges.append("EXTERNAL_LLM_DISALLOWED")
    return badges


def compute_snapshot_manifest_digest(
    items: list[dict[str, Any]],
    *,
    authority_tier: str,
    sensitivity_level: str,
    allow_external_llm: bool,
) -> str:
    """Canonical manifest digest over normalized snapshot items and immutable governance metadata (F-03)."""
    digest_basis = sorted(
        [
            {
                "external_id": it["external_id"],
                "locator": it["locator"],
                "content_sha256": it["content_sha256"],
                "metadata_sha256": canonical_digest(it["metadata_json"]),
            }
            for it in items
        ],
        key=lambda entry: (
            entry["external_id"],
            entry["locator"],
            entry["content_sha256"],
        ),
    )
    return canonical_digest(
        {
            "manifest_version": 2,
            "authority_tier": authority_tier,
            "sensitivity_level": sensitivity_level,
            "allow_external_llm": bool(allow_external_llm),
            "items": digest_basis,
        }
    )


def verify_snapshot_integrity(
    db: Session, ctx: AccessContext, snapshot_id: str
) -> KnowledgeSnapshot:
    """Live-verify persisted snapshot immutability (items, manifest, retrieval digest, badges).

    Raises 409 KNOWLEDGE_SNAPSHOT_INTEGRITY_FAILED if any persisted drift or tampering is detected.
    """
    snapshot = one(
        db,
        scoped(ctx, KnowledgeSnapshot)
        .where(KnowledgeSnapshot.id == snapshot_id)
        .execution_options(populate_existing=True),
    )
    items = list(
        db.scalars(
            scoped(ctx, KnowledgeSnapshotItem)
            .where(KnowledgeSnapshotItem.snapshot_id == snapshot.id)
            .order_by(KnowledgeSnapshotItem.item_index.asc())
            .execution_options(populate_existing=True)
        )
    )
    if len(items) != snapshot.captured_item_count:
        raise ServiceError(
            409,
            "KNOWLEDGE_SNAPSHOT_INTEGRITY_FAILED",
            "Persisted snapshot item count diverges from recorded manifest",
        )
    recomputed_items: list[dict[str, Any]] = []
    for item in items:
        actual_sha = hashlib.sha256(item.content_text.encode("utf-8")).hexdigest()
        if actual_sha != item.content_sha256:
            raise ServiceError(
                409,
                "KNOWLEDGE_SNAPSHOT_INTEGRITY_FAILED",
                f"Persisted item '{item.external_id}' content hash does not match recorded digest",
            )
        recomputed_items.append(
            {
                "external_id": item.external_id,
                "locator": item.locator,
                "content_sha256": actual_sha,
                "metadata_json": dict(item.metadata_json or {}),
            }
        )
    if (
        compute_snapshot_manifest_digest(
            recomputed_items,
            authority_tier=snapshot.authority_tier,
            sensitivity_level=snapshot.sensitivity_level,
            allow_external_llm=bool(snapshot.allow_external_llm),
        )
        != snapshot.content_sha256
    ):
        raise ServiceError(
            409,
            "KNOWLEDGE_SNAPSHOT_INTEGRITY_FAILED",
            "Persisted snapshot manifest digest does not match recorded content_sha256",
        )
    expected_ret_sha = canonical_digest(dict(snapshot.retrieval_config_json or {}))
    if expected_ret_sha != snapshot.retrieval_config_sha256:
        raise ServiceError(
            409,
            "KNOWLEDGE_SNAPSHOT_INTEGRITY_FAILED",
            "Persisted snapshot retrieval_config_json does not match retrieval_config_sha256",
        )
    expected_badges = compute_limitation_badges(
        authority_tier=snapshot.authority_tier,
        version_strength=snapshot.version_strength,
        coverage_status=snapshot.coverage_status,
        truncated=snapshot.truncated,
        allow_external_llm=snapshot.allow_external_llm,
    )
    if list(snapshot.limitation_badges_json or []) != expected_badges:
        raise ServiceError(
            409,
            "KNOWLEDGE_SNAPSHOT_INTEGRITY_FAILED",
            "Persisted snapshot authority/egress metadata diverged from recorded limitation badges",
        )
    return snapshot


def validate_eval_knowledge_binding(
    *,
    reference_snapshot: KnowledgeSnapshot | None,
    runtime_snapshot: KnowledgeSnapshot | None,
    project_id: str,
) -> None:
    """Enforce T1-T5 anti-circularity, distinct roles, and ownership scope on eval bindings."""
    if (
        reference_snapshot is not None
        and runtime_snapshot is not None
        and reference_snapshot.id == runtime_snapshot.id
    ):
        raise ServiceError(
            422,
            "INVALID_AUTHORITY_TIER",
            "The same snapshot cannot serve as both authoritative reference and runtime retrieval knowledge",
        )

    if reference_snapshot is not None:
        if reference_snapshot.project_id not in (None, project_id):
            raise ServiceError(
                422,
                "KNOWLEDGE_SCOPE_MISMATCH",
                "Reference knowledge snapshot belongs to another project",
            )
        if reference_snapshot.authority_tier in OBSERVATION_ONLY_TIERS:
            raise ServiceError(
                422,
                "INVALID_AUTHORITY_TIER",
                "T5 SUT observation snapshots cannot serve as authoritative reference expectations",
            )
        if reference_snapshot.authority_tier not in AUTHORITATIVE_REFERENCE_TIERS:
            raise ServiceError(
                422,
                "INVALID_AUTHORITY_TIER",
                f"Authority tier {reference_snapshot.authority_tier} cannot be bound as authoritative reference truth; use T1 or T2",
            )

    if runtime_snapshot is not None:
        if runtime_snapshot.project_id not in (None, project_id):
            raise ServiceError(
                422,
                "KNOWLEDGE_SCOPE_MISMATCH",
                "Runtime knowledge snapshot belongs to another project",
            )
        if runtime_snapshot.authority_tier not in RUNTIME_RETRIEVAL_TIERS:
            raise ServiceError(
                422,
                "INVALID_AUTHORITY_TIER",
                f"Authority tier {runtime_snapshot.authority_tier} cannot be bound as runtime retrieval knowledge; use T3 or T4",
            )


def _index_items_strict(
    items: list[KnowledgeSnapshotItem],
    *,
    tier: str,
    other_tier: str,
    findings: list[dict[str, Any]],
) -> tuple[dict[str, KnowledgeSnapshotItem], bool]:
    indexed: dict[str, KnowledgeSnapshotItem] = {}
    has_dup_conflict = False
    for item in items:
        existing = indexed.get(item.external_id)
        if existing is not None and existing.content_sha256 != item.content_sha256:
            has_dup_conflict = True
            findings.append(
                {
                    "code": "DUPLICATE_EXTERNAL_ID_CONFLICT",
                    "severity": "BLOCKING",
                    "external_id": item.external_id,
                    "authoritative_tier": tier,
                    "comparison_tier": other_tier,
                    "authoritative_sha256": existing.content_sha256,
                    "comparison_sha256": item.content_sha256,
                    "message": f"Snapshot contains duplicate external_id '{item.external_id}' with divergent content hashes",
                }
            )
            continue
        indexed[item.external_id] = item
    return indexed, has_dup_conflict


def detect_authority_conflicts(
    reference_snapshot: KnowledgeSnapshot,
    reference_items: list[KnowledgeSnapshotItem],
    comparison_snapshot: KnowledgeSnapshot,
    comparison_items: list[KnowledgeSnapshotItem],
) -> dict[str, Any]:
    """Order-independent authority conflict check enforcing ADR-0009 anti-circularity.

    - T1 and T2 divergence is ALWAYS UNRESOLVED_CONFLICT regardless of argument order.
    - T4 runtime retrievals never override T1/T2 authoritative expectations.
    - T5 SUT outputs are observation-only and never establish truth.
    - Duplicate external_ids with divergent content inside either snapshot fail closed.
    """
    ref_tier = reference_snapshot.authority_tier
    cmp_tier = comparison_snapshot.authority_tier
    if ref_tier not in AUTHORITATIVE_REFERENCE_TIERS:
        raise ServiceError(
            422,
            "INVALID_AUTHORITY_TIER",
            "Reference snapshot for authority conflict check must be tier T1 or T2",
        )

    findings: list[dict[str, Any]] = []
    badges = list(
        dict.fromkeys(
            [
                *reference_snapshot.limitation_badges_json,
                *comparison_snapshot.limitation_badges_json,
            ]
        )
    )
    ref_by_id, ref_dup = _index_items_strict(
        reference_items, tier=ref_tier, other_tier=cmp_tier, findings=findings
    )
    cmp_by_id, cmp_dup = _index_items_strict(
        comparison_items, tier=cmp_tier, other_tier=ref_tier, findings=findings
    )
    has_blocking = ref_dup or cmp_dup
    winner: str = "UNRESOLVED_CONFLICT" if has_blocking else "REFERENCE"

    if cmp_tier == "T5":
        has_blocking = True
        findings.append(
            {
                "code": "T5_OBSERVATION_CANNOT_BE_ORACLE",
                "severity": "BLOCKING",
                "external_id": None,
                "authoritative_tier": ref_tier,
                "comparison_tier": "T5",
                "authoritative_sha256": reference_snapshot.content_sha256,
                "comparison_sha256": comparison_snapshot.content_sha256,
                "message": "T5 SUT outputs are observation-only and can never override or certify authoritative expectations",
            }
        )

    for ext_id, item in cmp_by_id.items():
        ref = ref_by_id.get(ext_id)
        if ref is None:
            if cmp_tier in {"T3", "T4"}:
                if "RUNTIME_GROUNDEDNESS_ONLY" not in badges:
                    badges.append("RUNTIME_GROUNDEDNESS_ONLY")
                findings.append(
                    {
                        "code": "UNVERIFIED_RUNTIME_ONLY",
                        "severity": "WARNING",
                        "external_id": ext_id,
                        "authoritative_tier": ref_tier,
                        "comparison_tier": cmp_tier,
                        "authoritative_sha256": None,
                        "comparison_sha256": item.content_sha256,
                        "message": f"Item '{ext_id}' exists only in {cmp_tier}; treat as runtime groundedness only, not authoritative business truth",
                    }
                )
            continue

        if ref.content_sha256 != item.content_sha256:
            has_blocking = True
            pair = {ref_tier, cmp_tier}
            if pair == {"T1", "T2"}:
                winner = "UNRESOLVED_CONFLICT"
                findings.append(
                    {
                        "code": "AUTHORITY_CONFLICT_T2_VS_T1",
                        "severity": "BLOCKING",
                        "external_id": ext_id,
                        "authoritative_tier": ref_tier,
                        "comparison_tier": cmp_tier,
                        "authoritative_sha256": ref.content_sha256,
                        "comparison_sha256": item.content_sha256,
                        "message": f"T2 human FAQ/standard diverges from T1 authoritative spec on '{ext_id}'; T2 cannot override T1",
                    }
                )
            elif ref_tier == cmp_tier and ref_tier in {"T1", "T2"}:
                winner = "UNRESOLVED_CONFLICT"
                findings.append(
                    {
                        "code": f"AUTHORITY_CONFLICT_{ref_tier}_VS_{cmp_tier}",
                        "severity": "BLOCKING",
                        "external_id": ext_id,
                        "authoritative_tier": ref_tier,
                        "comparison_tier": cmp_tier,
                        "authoritative_sha256": ref.content_sha256,
                        "comparison_sha256": item.content_sha256,
                        "message": f"Unresolved conflict between two {ref_tier} authoritative sources on '{ext_id}'; manual resolution required",
                    }
                )
            else:
                findings.append(
                    {
                        "code": "AUTHORITY_CONFLICT_RUNTIME_DIVERGES",
                        "severity": "BLOCKING",
                        "external_id": ext_id,
                        "authoritative_tier": ref_tier,
                        "comparison_tier": cmp_tier,
                        "authoritative_sha256": ref.content_sha256,
                        "comparison_sha256": item.content_sha256,
                        "message": f"{cmp_tier} content diverges from authoritative {ref_tier} on '{ext_id}'; authoritative {ref_tier} prevails",
                    }
                )

    return {
        "reference_snapshot_id": reference_snapshot.id,
        "comparison_snapshot_id": comparison_snapshot.id,
        "reference_authority_tier": ref_tier,
        "comparison_authority_tier": cmp_tier,
        "authoritative_winner": winner,
        "has_blocking_conflict": has_blocking,
        "limitation_badges": badges,
        "findings": findings,
    }
