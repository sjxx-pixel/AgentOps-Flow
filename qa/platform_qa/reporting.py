"""Ed25519 signed reproducible QA report builder and independent verifier (PQA-18, PQA-20).

Hardened against Pass 1 & Pass 2 audit findings (P0-N01, P1-16, P1-17, P1-N08):
- Phase 1 authenticates scope, payload hash, Ed25519 signature, and raw observation digest
  BEFORE reading adjudications.
- Phase 2 authenticates ALL execution dependencies BEFORE computing recalculation diffs:
  adjudications_sha256, policy equality, core_source_digests, expected_cases manifest
  hash, frozen case_count, call_record model/revision consistency, variant bucket
  membership, V6 trial cardinality & strict-v1 reconstruction, and derived unseen_project_count.
  ANY Phase 1 or Phase 2 failure terminates immediately with EMPTY `recalculation_diffs`
  (zero oracle leakage, P1-N08!).
- Phase 3 independently recomputes ALL variant metrics and compares against signed claims.
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from qa.platform_qa.ablation import _canonical_jsonl_sha256
from qa.platform_qa.models import (
    AblationVariant,
    AdjudicationRecord,
    BenchmarkCase,
    CalibrationPolicyThresholds,
    CaseObservation,
    JudgeVerdict,
    SplitKind,
    SplitManifest,
    canonical_json,
    sha256_canonical,
    utc_now_iso,
)
from qa.platform_qa.stats import (
    compute_evaluation_metrics,
    validate_observation_trial_integrity,
)

PLATFORM_QA_CERTIFICATE_SCOPE = "PLATFORM_INTERNAL_QA_ONLY"


def build_signed_qa_report(
    *,
    ablation_result: dict[str, Any],
    core_source_digests: dict[str, str],
    adjudications: dict[str, AdjudicationRecord],
    private_key_pem: bytes,
    policy: CalibrationPolicyThresholds | None = None,
    control_attestations: dict[str, bool] | None = None,
    extra_disclosures: dict[str, Any] | None = None,
    allow_unisolated_sealed_signing: bool = False,
) -> dict[str, Any]:
    """Create an Ed25519-signed Platform QA report that can NEVER authorize customer projects."""
    priv = serialization.load_pem_private_key(private_key_pem, password=None)
    if not isinstance(priv, Ed25519PrivateKey):
        raise ValueError("Signing key must be an Ed25519 private key")

    raw_obs = ablation_result["observations_by_variant"]
    if not raw_obs or not ablation_result.get("variants"):
        raise ValueError("Cannot sign a QA report with zero variants")
    frozen = ablation_result["frozen_context"]
    split_kind = str(frozen.get("split_kind", ""))
    clean_split_kind = str(frozen.get("clean_baseline_split_kind") or "")
    sealed_kinds = {
        SplitKind.HOLDOUT.value,
        SplitKind.UNSEEN_PROJECT.value,
        SplitKind.ADVERSARIAL.value,
    }
    # P0-03: Refuse signing unisolated reports when EITHER main OR clean_baseline split is sealed!
    if (
        (split_kind in sealed_kinds or clean_split_kind in sealed_kinds)
        and frozen.get("execution_isolation_mode") != "ISOLATED_SUBPROCESS"
        and not allow_unisolated_sealed_signing
    ):
        raise PermissionError(
            "REFUSING_TO_SIGN_UNISOLATED_SEALED_REPORT: sealed splits require ISOLATED_SUBPROCESS execution"
        )
    clean_obs = ablation_result.get("clean_baseline_observations_by_variant")
    first_obs_list = next(iter(raw_obs.values()))
    derived_project_count = len({item["project_id"] for item in first_obs_list})
    unseen_project_count = (
        derived_project_count if split_kind == SplitKind.UNSEEN_PROJECT.value else 0
    )

    adjs_canonical_sha = sha256_canonical(
        {k: adjudications[k].to_dict() for k in sorted(adjudications)}
    )
    payload: dict[str, Any] = {
        "report_schema_version": "pqa-report-v1",
        "generated_at": utc_now_iso(),
        "certificate_scope": PLATFORM_QA_CERTIFICATE_SCOPE,
        "grants_customer_project_release_authority": False,
        "core_source_digests": dict(sorted(core_source_digests.items())),
        "frozen_context": ablation_result["frozen_context"],
        "adjudications_sha256": adjs_canonical_sha,
        "policy": policy.to_dict() if policy is not None else None,
        "control_attestations": dict(sorted((control_attestations or {}).items())),
        "unseen_project_count": unseen_project_count,
        "variants": ablation_result["variants"],
        "raw_observations_sha256": sha256_canonical(raw_obs),
        "clean_baseline_observations_sha256": (
            sha256_canonical(clean_obs) if clean_obs is not None else None
        ),
        "disclosures": dict(extra_disclosures or {}),
    }

    canonical_bytes = canonical_json(payload).encode("utf-8")
    payload_sha256 = sha256_canonical(payload)
    signature = priv.sign(canonical_bytes)

    return {
        "payload": payload,
        "payload_sha256": payload_sha256,
        "signature_alg": "Ed25519",
        "signature_b64": base64.b64encode(signature).decode("ascii"),
    }


def _diff_dicts(
    claimed: Any, recomputed: Any, prefix: str = ""
) -> dict[str, dict[str, Any]]:
    diffs: dict[str, dict[str, Any]] = {}
    if isinstance(claimed, dict) and isinstance(recomputed, dict):
        for key in sorted(set(claimed) | set(recomputed)):
            path = f"{prefix}.{key}" if prefix else str(key)
            if key not in claimed:
                diffs[path] = {"claimed": "<MISSING>", "recomputed": recomputed[key]}
            elif key not in recomputed:
                diffs[path] = {"claimed": claimed[key], "recomputed": "<MISSING>"}
            else:
                diffs.update(_diff_dicts(claimed[key], recomputed[key], path))
    else:
        c_norm = canonical_json(claimed)
        r_norm = canonical_json(recomputed)
        if c_norm != r_norm:
            diffs[prefix or "$"] = {"claimed": claimed, "recomputed": recomputed}
    return diffs


def authenticate_signed_report_envelope(
    report: dict[str, Any],
    *,
    public_key_pem: bytes,
    raw_observations_by_variant: dict[str, list[CaseObservation]],
    clean_baseline_observations_by_variant: dict[str, list[CaseObservation]] | None = None,
) -> list[str]:
    """Phase 1: Authenticate scope, signature, and observation digests BEFORE loading adjudications."""
    auth_errors: list[str] = []
    payload = report.get("payload")
    if not isinstance(payload, dict):
        return ["MISSING_PAYLOAD"]

    if payload.get("certificate_scope") != PLATFORM_QA_CERTIFICATE_SCOPE:
        auth_errors.append("INVALID_CERTIFICATE_SCOPE")
    if payload.get("grants_customer_project_release_authority") is not False:
        auth_errors.append("FORBIDDEN_CUSTOMER_RELEASE_AUTHORITY_CLAIM")

    expected_sha = sha256_canonical(payload)
    if report.get("payload_sha256") != expected_sha:
        auth_errors.append("PAYLOAD_SHA256_MISMATCH")

    if report.get("signature_alg") != "Ed25519":
        auth_errors.append(f"UNSUPPORTED_SIGNATURE_ALG:{report.get('signature_alg')}")
    else:
        pub = serialization.load_pem_public_key(public_key_pem)
        if not isinstance(pub, Ed25519PublicKey):
            auth_errors.append("INVALID_PUBLIC_KEY_TYPE")
        else:
            try:
                sig = base64.b64decode(str(report.get("signature_b64", "")), validate=True)
                pub.verify(sig, canonical_json(payload).encode("utf-8"))
            except (ValueError, InvalidSignature):
                auth_errors.append("INVALID_ED25519_SIGNATURE")

    serialized_obs = {
        k: [o.to_dict() for o in obs_list]
        for k, obs_list in raw_observations_by_variant.items()
    }
    if payload.get("raw_observations_sha256") != sha256_canonical(serialized_obs):
        auth_errors.append("RAW_OBSERVATIONS_SHA256_MISMATCH")

    if clean_baseline_observations_by_variant is not None:
        serialized_clean = {
            k: [o.to_dict() for o in obs_list]
            for k, obs_list in clean_baseline_observations_by_variant.items()
        }
        if payload.get("clean_baseline_observations_sha256") != sha256_canonical(
            serialized_clean
        ):
            auth_errors.append("CLEAN_BASELINE_OBSERVATIONS_SHA256_MISMATCH")
    elif payload.get("clean_baseline_observations_sha256") is not None:
        auth_errors.append("MISSING_CLEAN_BASELINE_OBSERVATIONS")

    return auth_errors


def _validate_observation_bucket_integrity(
    bucket_label: str,
    obs_by_variant: dict[str, list[CaseObservation]],
    *,
    model_id: str,
    model_rev: str,
    v6_trials: Any,
    dep_errors: list[str],
) -> None:
    """Validate variant alignment, call-record cardinality/success, & V6 trial range (P0-N01, P1-12)."""
    for vkey, obs_list in obs_by_variant.items():
        if any(o.variant.value != vkey for o in obs_list):
            dep_errors.append(f"VARIANT_BUCKET_OBSERVATION_MISMATCH:{bucket_label}:{vkey}")
        for obs in obs_list:
            try:
                validate_observation_trial_integrity(obs)
            except ValueError as exc:
                dep_errors.append(f"TRIAL_INTEGRITY_FAILED:{bucket_label}:{vkey}:{exc}")
            if vkey == AblationVariant.V6_MULTI_TRIAL.value:
                if type(v6_trials) is not int or not (2 <= v6_trials <= 5):
                    dep_errors.append(f"INVALID_V6_TRIALS_RANGE:{v6_trials}")
                elif obs.total_trials != v6_trials or len(obs.trial_results) != v6_trials:
                    dep_errors.append(
                        f"V6_TRIAL_COUNT_MISMATCH:{bucket_label}:{obs.case_key}:{obs.total_trials}!={v6_trials}"
                    )
            if not obs.is_cache_hit:
                if len(obs.call_records) != obs.total_trials:
                    dep_errors.append(
                        f"CALL_RECORD_COUNT_MISMATCH:{bucket_label}:{obs.case_key}:{len(obs.call_records)}!={obs.total_trials}"
                    )
                else:
                    cr_indices = sorted(cr.trial_index for cr in obs.call_records)
                    if cr_indices != list(range(1, obs.total_trials + 1)):
                        dep_errors.append(
                            f"CALL_RECORD_TRIAL_INDEX_MISMATCH:{bucket_label}:{obs.case_key}"
                        )
            trial_by_idx = {t.trial_index: t for t in obs.trial_results}
            for cr in obs.call_records:
                if cr.case_key != obs.case_key:
                    dep_errors.append(
                        f"CALL_RECORD_CASE_KEY_MISMATCH:{bucket_label}:{obs.case_key}"
                    )
                if cr.model != model_id or cr.resolved_model_revision != model_rev:
                    dep_errors.append(
                        f"CALL_RECORD_MODEL_MISMATCH:{bucket_label}:{obs.case_key}:{cr.model}@{cr.resolved_model_revision}"
                    )
                # P0-N01: Failed call records can NEVER be paired with substantive PASS/FAIL verdicts!
                if not cr.succeeded:
                    t_rec = trial_by_idx.get(cr.trial_index)
                    if t_rec is not None:
                        if (
                            t_rec.raw_llm_verdict != JudgeVerdict.ERROR
                            or t_rec.final_hybrid_verdict != JudgeVerdict.ERROR
                        ):
                            dep_errors.append(
                                f"FAILED_CALL_WITH_NON_ERROR_VERDICT:{bucket_label}:{obs.case_key}:trial={cr.trial_index}"
                            )
                    elif (
                        obs.raw_llm_verdict != JudgeVerdict.ERROR
                        or obs.final_hybrid_verdict != JudgeVerdict.ERROR
                    ):
                        dep_errors.append(
                            f"FAILED_CALL_WITH_NON_ERROR_VERDICT:{bucket_label}:{obs.case_key}"
                        )


def _invalid_verification_result(errors: list[str]) -> dict[str, Any]:
    return {
        "valid": False,
        "errors": errors,
        "recalculation_diffs": {},
        "verified_variants": [],
        "grants_customer_project_release_authority": False,
    }


def _verify_manifest_and_variant_context(
    *,
    payload: dict[str, Any],
    frozen_ctx: dict[str, Any],
    expected_manifest: SplitManifest,
    expected_clean_manifest: SplitManifest | None,
    expected_cases: dict[str, BenchmarkCase],
    raw_observations_by_variant: dict[str, list[CaseObservation]],
    allow_unisolated_sealed: bool,
    dep_errors: list[str],
) -> tuple[dict[str, Any], Any]:
    claimed_variants = payload.get("variants")
    if not isinstance(claimed_variants, dict) or not claimed_variants:
        dep_errors.append("ZERO_VARIANTS_IN_REPORT")
        claimed_variants = {}

    declared_variants = frozen_ctx.get("declared_variants")
    if not isinstance(declared_variants, list) or set(declared_variants) != set(claimed_variants):
        dep_errors.append("DECLARED_VS_REPORTED_VARIANTS_MISMATCH")
    if set(raw_observations_by_variant) != set(claimed_variants):
        dep_errors.append("OBSERVATION_VS_REPORTED_VARIANTS_MISMATCH")

    if frozen_ctx.get("split_kind") != expected_manifest.split_kind.value:
        dep_errors.append(
            f"MANIFEST_SPLIT_KIND_MISMATCH:{frozen_ctx.get('split_kind')}!={expected_manifest.split_kind.value}"
        )
    if frozen_ctx.get("manifest_version") != expected_manifest.manifest_version:
        dep_errors.append(
            f"MANIFEST_VERSION_MISMATCH:{frozen_ctx.get('manifest_version')}!={expected_manifest.manifest_version}"
        )
    if frozen_ctx.get("manifest_sha256") != sha256_canonical(expected_manifest.to_dict()):
        dep_errors.append("MANIFEST_SHA256_MISMATCH")
    if frozen_ctx.get("manifest_cases_sha256") != expected_manifest.cases_sha256:
        dep_errors.append("MANIFEST_CASES_SHA256_MISMATCH")

    any_sealed = expected_manifest.split_kind.is_sealed or (
        expected_clean_manifest is not None
        and expected_clean_manifest.split_kind.is_sealed
    )
    if (
        any_sealed
        and frozen_ctx.get("execution_isolation_mode") != "ISOLATED_SUBPROCESS"
        and not allow_unisolated_sealed
    ):
        dep_errors.append("UNISOLATED_SEALED_EXECUTION")

    v6_trials = frozen_ctx.get("v6_trials")
    if AblationVariant.V6_MULTI_TRIAL.value in claimed_variants and (
        type(v6_trials) is not int or not (2 <= v6_trials <= 5)
    ):
        dep_errors.append(f"INVALID_V6_TRIALS_RANGE:{v6_trials}")
    for vkey, obs_list in raw_observations_by_variant.items():
        if expected_cases and not obs_list:
            dep_errors.append(f"EMPTY_OBSERVATION_BUCKET:{vkey}")
    return claimed_variants, v6_trials


def _verify_model_and_corpus_commitments(
    *,
    frozen_ctx: dict[str, Any],
    expected_manifest: SplitManifest,
    expected_cases: dict[str, BenchmarkCase],
    dep_errors: list[str],
) -> tuple[list[BenchmarkCase], str, str]:
    model_identity = frozen_ctx.get("model_identity") or {}
    model_id = str(model_identity.get("model") or "").strip()
    model_rev = str(model_identity.get("resolved_model_revision") or "").strip()
    if not model_id or not model_rev:
        dep_errors.append("MISSING_MODEL_IDENTITY")

    decoding_params = frozen_ctx.get("decoding_params")
    if not isinstance(decoding_params, dict) or frozen_ctx.get(
        "decoding_params_sha256"
    ) != sha256_canonical(decoding_params):
        dep_errors.append("DECODING_PARAMS_SHA256_MISMATCH")

    ordered_cases = sorted(expected_cases.values(), key=lambda c: c.case_key)
    actual_cases_sha = _canonical_jsonl_sha256([c.to_dict() for c in ordered_cases])
    if actual_cases_sha != expected_manifest.cases_sha256:
        dep_errors.append("EXPECTED_CASES_SHA256_MISMATCH")
    if frozen_ctx.get("case_count") != len(expected_cases):
        dep_errors.append(
            f"FROZEN_CASE_COUNT_MISMATCH:{frozen_ctx.get('case_count')}!={len(expected_cases)}"
        )
    return ordered_cases, model_id, model_rev


def _verify_clean_baseline_context(
    *,
    frozen_ctx: dict[str, Any],
    adjudications: dict[str, AdjudicationRecord],
    clean_baseline_cases: dict[str, BenchmarkCase] | None,
    clean_baseline_observations_by_variant: dict[str, list[CaseObservation]] | None,
    expected_clean_manifest: SplitManifest | None,
    dep_errors: list[str],
) -> None:
    expected_clean_sha = frozen_ctx.get("clean_baseline_cases_sha256")
    expected_clean_manifest_sha = frozen_ctx.get("clean_baseline_manifest_sha256")
    expected_clean_cnt = frozen_ctx.get("clean_baseline_case_count", 0)
    has_clean_context = any(
        val is not None
        for val in (
            clean_baseline_cases,
            clean_baseline_observations_by_variant,
            expected_clean_manifest,
            expected_clean_sha,
            expected_clean_manifest_sha,
        )
    ) or bool(expected_clean_cnt)
    if not has_clean_context:
        return
    if expected_clean_manifest is None or clean_baseline_cases is None:
        dep_errors.append("MISSING_CLEAN_BASELINE_MANIFEST_OR_CASES")
        return

    ordered_clean = sorted(clean_baseline_cases.values(), key=lambda c: c.case_key)
    actual_clean_sha = _canonical_jsonl_sha256([c.to_dict() for c in ordered_clean])
    if expected_clean_manifest_sha != sha256_canonical(expected_clean_manifest.to_dict()):
        dep_errors.append("CLEAN_BASELINE_MANIFEST_SHA256_MISMATCH")
    if frozen_ctx.get("clean_baseline_split_kind") != expected_clean_manifest.split_kind.value:
        dep_errors.append("CLEAN_BASELINE_SPLIT_KIND_MISMATCH")
    if actual_clean_sha != expected_clean_manifest.cases_sha256 or expected_clean_sha != actual_clean_sha:
        dep_errors.append("CLEAN_BASELINE_CASES_SHA256_MISMATCH")
    if expected_clean_cnt != len(clean_baseline_cases):
        dep_errors.append("CLEAN_BASELINE_CASE_COUNT_MISMATCH")
    if expected_clean_manifest.adjudications_sha256 is None:
        dep_errors.append("CLEAN_BASELINE_MANIFEST_MISSING_ADJUDICATIONS_SHA256")
        return

    clean_adj_list = [
        adjudications[c.case_key].to_dict()
        for c in ordered_clean
        if c.case_key in adjudications
    ]
    if (
        len(clean_adj_list) != len(ordered_clean)
        or _canonical_jsonl_sha256(clean_adj_list) != expected_clean_manifest.adjudications_sha256
    ):
        dep_errors.append("CLEAN_BASELINE_MANIFEST_ADJUDICATIONS_MISMATCH")


def _verify_adjudications_and_snapshots(
    *,
    payload: dict[str, Any],
    expected_manifest: SplitManifest,
    ordered_cases: list[BenchmarkCase],
    adjudications: dict[str, AdjudicationRecord],
    policy: CalibrationPolicyThresholds | None,
    control_attestations: dict[str, bool] | None,
    expected_core_digests: dict[str, str],
    dep_errors: list[str],
) -> None:
    if expected_manifest.adjudications_sha256 is None:
        dep_errors.append("EXPECTED_MANIFEST_MISSING_ADJUDICATIONS_SHA256")
    else:
        manifest_adj_list = [
            adjudications[c.case_key].to_dict()
            for c in ordered_cases
            if c.case_key in adjudications
        ]
        if (
            len(manifest_adj_list) != len(ordered_cases)
            or _canonical_jsonl_sha256(manifest_adj_list) != expected_manifest.adjudications_sha256
        ):
            dep_errors.append("EXPECTED_MANIFEST_ADJUDICATIONS_MISMATCH")

    adjs_sha = sha256_canonical(
        {k: adjudications[k].to_dict() for k in sorted(adjudications)}
    )
    if payload.get("adjudications_sha256") != adjs_sha:
        dep_errors.append("ADJUDICATIONS_SHA256_MISMATCH")

    expected_policy_dict = policy.to_dict() if policy is not None else None
    if canonical_json(payload.get("policy")) != canonical_json(expected_policy_dict):
        dep_errors.append("POLICY_SNAPSHOT_MISMATCH")

    expected_attest = dict(sorted((control_attestations or {}).items()))
    if canonical_json(payload.get("control_attestations") or {}) != canonical_json(expected_attest):
        dep_errors.append("CONTROL_ATTESTATIONS_MISMATCH")

    if not expected_core_digests or canonical_json(payload.get("core_source_digests")) != canonical_json(
        dict(sorted(expected_core_digests.items()))
    ):
        dep_errors.append("CORE_SOURCE_DIGESTS_MISMATCH")


def _verify_observation_buckets_and_unseen(
    *,
    payload: dict[str, Any],
    expected_manifest: SplitManifest,
    claimed_variants: dict[str, Any],
    raw_observations_by_variant: dict[str, list[CaseObservation]],
    clean_baseline_observations_by_variant: dict[str, list[CaseObservation]] | None,
    clean_baseline_cases: dict[str, BenchmarkCase] | None,
    model_id: str,
    model_rev: str,
    v6_trials: Any,
    dep_errors: list[str],
) -> None:
    _validate_observation_bucket_integrity(
        "main",
        raw_observations_by_variant,
        model_id=model_id,
        model_rev=model_rev,
        v6_trials=v6_trials,
        dep_errors=dep_errors,
    )
    if clean_baseline_observations_by_variant is not None:
        if set(clean_baseline_observations_by_variant) != set(claimed_variants):
            dep_errors.append("CLEAN_OBSERVATION_VS_REPORTED_VARIANTS_MISMATCH")
        for vkey, obs_list in clean_baseline_observations_by_variant.items():
            if clean_baseline_cases and not obs_list:
                dep_errors.append(f"EMPTY_CLEAN_OBSERVATION_BUCKET:{vkey}")
        _validate_observation_bucket_integrity(
            "clean_baseline",
            clean_baseline_observations_by_variant,
            model_id=model_id,
            model_rev=model_rev,
            v6_trials=v6_trials,
            dep_errors=dep_errors,
        )

    if raw_observations_by_variant:
        first_obs = next(iter(raw_observations_by_variant.values()))
        derived_projects = len({o.project_id for o in first_obs})
        expected_unseen = (
            derived_projects
            if expected_manifest.split_kind == SplitKind.UNSEEN_PROJECT
            else 0
        )
        if payload.get("unseen_project_count") != expected_unseen:
            dep_errors.append("UNSEEN_PROJECT_COUNT_MISMATCH")


def _recompute_and_diff_variants(
    *,
    claimed_variants: dict[str, Any],
    raw_observations_by_variant: dict[str, list[CaseObservation]],
    adjudications: dict[str, AdjudicationRecord],
    expected_cases: dict[str, BenchmarkCase],
    policy: CalibrationPolicyThresholds | None,
    clean_baseline_observations_by_variant: dict[str, list[CaseObservation]] | None,
    clean_baseline_cases: dict[str, BenchmarkCase] | None,
    control_attestations: dict[str, bool] | None,
    include_recalculation_diffs: bool,
) -> dict[str, Any]:
    errors: list[str] = []
    recomputed_variants: dict[str, Any] = {}
    for variant_key, obs_list in raw_observations_by_variant.items():
        clean_obs = (
            clean_baseline_observations_by_variant.get(variant_key)
            if clean_baseline_observations_by_variant is not None
            else None
        )
        try:
            recomputed_variants[variant_key] = compute_evaluation_metrics(
                obs_list,
                adjudications,
                expected_cases=expected_cases,
                policy=policy,
                clean_baseline_observations=clean_obs,
                clean_baseline_cases=clean_baseline_cases,
                control_attestations=control_attestations,
            )
        except ValueError as exc:
            errors.append(f"OBSERVATION_VALIDATION_FAILED:{variant_key}:{exc}")

    if errors:
        return _invalid_verification_result(errors)

    diffs = _diff_dicts(claimed_variants, recomputed_variants)
    if diffs:
        errors.append(f"RECALCULATION_DIFF_DETECTED:{len(diffs)}")

    return {
        "valid": not errors,
        "errors": errors,
        "recalculation_diffs": diffs if include_recalculation_diffs else {},
        "verified_variants": sorted(recomputed_variants),
        "grants_customer_project_release_authority": False,
    }


def verify_signed_qa_report(
    report: dict[str, Any],
    *,
    public_key_pem: bytes,
    raw_observations_by_variant: dict[str, list[CaseObservation]],
    adjudications: dict[str, AdjudicationRecord],
    expected_cases: dict[str, BenchmarkCase],
    expected_core_digests: dict[str, str],
    expected_manifest: SplitManifest,
    clean_baseline_observations_by_variant: dict[str, list[CaseObservation]] | None = None,
    clean_baseline_cases: dict[str, BenchmarkCase] | None = None,
    expected_clean_manifest: SplitManifest | None = None,
    policy: CalibrationPolicyThresholds | None = None,
    control_attestations: dict[str, bool] | None = None,
    allow_unisolated_sealed: bool = False,
    include_recalculation_diffs: bool = True,
) -> dict[str, Any]:
    """Independently verify signature, execution integrity (P0-03, P0-N01, P1-12, P1-16), & metrics."""
    # Phase 1: Envelope authentication BEFORE touching adjudications (P1-17).
    auth_errors = authenticate_signed_report_envelope(
        report,
        public_key_pem=public_key_pem,
        raw_observations_by_variant=raw_observations_by_variant,
        clean_baseline_observations_by_variant=clean_baseline_observations_by_variant,
    )
    if auth_errors:
        return _invalid_verification_result(auth_errors)

    # Phase 2: Dependency, manifest reconciliation, isolation, model, decoding, & call-record checks!
    payload = report["payload"]
    frozen_ctx = payload.get("frozen_context") or {}
    dep_errors: list[str] = []

    claimed_variants, v6_trials = _verify_manifest_and_variant_context(
        payload=payload,
        frozen_ctx=frozen_ctx,
        expected_manifest=expected_manifest,
        expected_clean_manifest=expected_clean_manifest,
        expected_cases=expected_cases,
        raw_observations_by_variant=raw_observations_by_variant,
        allow_unisolated_sealed=allow_unisolated_sealed,
        dep_errors=dep_errors,
    )
    ordered_cases, model_id, model_rev = _verify_model_and_corpus_commitments(
        frozen_ctx=frozen_ctx,
        expected_manifest=expected_manifest,
        expected_cases=expected_cases,
        dep_errors=dep_errors,
    )
    _verify_clean_baseline_context(
        frozen_ctx=frozen_ctx,
        adjudications=adjudications,
        clean_baseline_cases=clean_baseline_cases,
        clean_baseline_observations_by_variant=clean_baseline_observations_by_variant,
        expected_clean_manifest=expected_clean_manifest,
        dep_errors=dep_errors,
    )
    _verify_adjudications_and_snapshots(
        payload=payload,
        expected_manifest=expected_manifest,
        ordered_cases=ordered_cases,
        adjudications=adjudications,
        policy=policy,
        control_attestations=control_attestations,
        expected_core_digests=expected_core_digests,
        dep_errors=dep_errors,
    )
    _verify_observation_buckets_and_unseen(
        payload=payload,
        expected_manifest=expected_manifest,
        claimed_variants=claimed_variants,
        raw_observations_by_variant=raw_observations_by_variant,
        clean_baseline_observations_by_variant=clean_baseline_observations_by_variant,
        clean_baseline_cases=clean_baseline_cases,
        model_id=model_id,
        model_rev=model_rev,
        v6_trials=v6_trials,
        dep_errors=dep_errors,
    )

    if dep_errors:
        return _invalid_verification_result(dep_errors)

    # Phase 3: Independent recomputation of ALL metrics.
    return _recompute_and_diff_variants(
        claimed_variants=claimed_variants,
        raw_observations_by_variant=raw_observations_by_variant,
        adjudications=adjudications,
        expected_cases=expected_cases,
        policy=policy,
        clean_baseline_observations_by_variant=clean_baseline_observations_by_variant,
        clean_baseline_cases=clean_baseline_cases,
        control_attestations=control_attestations,
        include_recalculation_diffs=include_recalculation_diffs,
    )


def load_key_bytes(path: Path) -> bytes:
    return path.read_bytes()
