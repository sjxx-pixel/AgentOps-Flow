"""Typed domain models and canonical hashing for Platform R&D QA."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from enum import StrEnum
import hashlib
import json
from pathlib import Path
from typing import Any


def utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _json_default(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return format(obj, "f")
    if isinstance(obj, StrEnum):
        return obj.value
    if isinstance(obj, Path):
        return obj.as_posix()
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def canonical_json(data: Any) -> str:
    """Deterministic UTF-8 JSON representation for hashing and signing."""
    return json.dumps(
        data,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
        default=_json_default,
    )


def sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def sha256_canonical(data: Any) -> str:
    return sha256_bytes(canonical_json(data).encode("utf-8"))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class SplitKind(StrEnum):
    DEVELOPMENT = "DEVELOPMENT"
    REGRESSION = "REGRESSION"
    HOLDOUT = "HOLDOUT"
    UNSEEN_PROJECT = "UNSEEN_PROJECT"
    ADVERSARIAL = "ADVERSARIAL"

    @property
    def is_sealed(self) -> bool:
        return self in {
            SplitKind.HOLDOUT,
            SplitKind.UNSEEN_PROJECT,
            SplitKind.ADVERSARIAL,
        }


class RiskStratum(StrEnum):
    LOW = "LOW"
    STANDARD = "STANDARD"
    CRITICAL_HIGH_RISK = "CRITICAL_HIGH_RISK"


class JudgeVerdict(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    UNKNOWN = "UNKNOWN"
    ERROR = "ERROR"


class HumanVerdict(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"


class QualificationStatus(StrEnum):
    QUALIFIED = "QUALIFIED"
    FAILED = "FAILED"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
    INVALIDATED = "INVALIDATED"


class RootCauseCategory(StrEnum):
    MODEL_CAPABILITY_LIMITATION = "MODEL_CAPABILITY_LIMITATION"
    EVALUATION_TASK_MISUNDERSTANDING = "EVALUATION_TASK_MISUNDERSTANDING"
    AMBIGUOUS_PROMPT_OR_RUBRIC = "AMBIGUOUS_PROMPT_OR_RUBRIC"
    MISSING_PROJECT_BUSINESS_KNOWLEDGE = "MISSING_PROJECT_BUSINESS_KNOWLEDGE"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
    CONTEXT_CONSTRUCTION_ERROR = "CONTEXT_CONSTRUCTION_ERROR"
    FACTUAL_REASONING_ERROR = "FACTUAL_REASONING_ERROR"
    OUTPUT_PARSING_ERROR = "OUTPUT_PARSING_ERROR"
    PROGRAMMATIC_VERIFICATION_ERROR = "PROGRAMMATIC_VERIFICATION_ERROR"
    RANDOM_VARIANCE_OR_SYSTEMATIC_BIAS = "RANDOM_VARIANCE_OR_SYSTEMATIC_BIAS"
    DATASET_LABEL_DEFECT = "DATASET_LABEL_DEFECT"
    EXECUTION_ISOLATION_DEFECT = "EXECUTION_ISOLATION_DEFECT"


PRIMARY_TEN_ROOT_CAUSES: frozenset[RootCauseCategory] = frozenset(
    {
        RootCauseCategory.MODEL_CAPABILITY_LIMITATION,
        RootCauseCategory.EVALUATION_TASK_MISUNDERSTANDING,
        RootCauseCategory.AMBIGUOUS_PROMPT_OR_RUBRIC,
        RootCauseCategory.MISSING_PROJECT_BUSINESS_KNOWLEDGE,
        RootCauseCategory.INSUFFICIENT_EVIDENCE,
        RootCauseCategory.CONTEXT_CONSTRUCTION_ERROR,
        RootCauseCategory.FACTUAL_REASONING_ERROR,
        RootCauseCategory.OUTPUT_PARSING_ERROR,
        RootCauseCategory.PROGRAMMATIC_VERIFICATION_ERROR,
        RootCauseCategory.RANDOM_VARIANCE_OR_SYSTEMATIC_BIAS,
    }
)


class AblationVariant(StrEnum):
    V1_RAW_LLM = "V1"
    V2_CURRENT_UNIVERSAL_JUDGE = "V2"
    V3_STRUCTURED_RUBRIC = "V3"
    V4_PROJECT_CONTEXT_EVIDENCE = "V4"
    V5_CITATION_TRIPLET = "V5"
    V6_MULTI_TRIAL = "V6"


class RetirementState(StrEnum):
    SEALED = "SEALED"
    EVALUATED = "EVALUATED"
    RESTRICTED_FAILURE_ANALYSIS = "RESTRICTED_FAILURE_ANALYSIS"
    DISCLOSURE_APPROVED = "DISCLOSURE_APPROVED"
    RETIRED_FROM_HIDDEN_SET = "RETIRED_FROM_HIDDEN_SET"
    PUBLIC_REGRESSION = "PUBLIC_REGRESSION"


RETIREMENT_LIFECYCLE_ORDER: tuple[RetirementState, ...] = (
    RetirementState.SEALED,
    RetirementState.EVALUATED,
    RetirementState.RESTRICTED_FAILURE_ANALYSIS,
    RetirementState.DISCLOSURE_APPROVED,
    RetirementState.RETIRED_FROM_HIDDEN_SET,
    RetirementState.PUBLIC_REGRESSION,
)


def _require_nonempty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value


def _require_bool(value: Any, field_name: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{field_name} must be a boolean, got {type(value).__name__}")
    return value


def _require_int(value: Any, field_name: str, *, minimum: int | None = None) -> int:
    if type(value) is not int:
        raise ValueError(f"{field_name} must be an integer, got {type(value).__name__}")
    if minimum is not None and value < minimum:
        raise ValueError(f"{field_name} must be >= {minimum}, got {value}")
    return value


def _optional_nonneg_int(value: Any, field_name: str) -> int | None:
    if value is None:
        return None
    return _require_int(value, field_name, minimum=0)


def _optional_nonneg_decimal(value: Any, field_name: str) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field_name} cannot be boolean")
    dec = Decimal(str(value))
    if not dec.is_finite() or dec < 0:
        raise ValueError(f"{field_name} must be finite and >= 0, got {value!r}")
    return dec


@dataclass(frozen=True)
class EvidenceDocument:
    evidence_id: str
    version: str
    authority_tier: str  # T1..T5
    content: str
    content_sha256: str = ""

    def __post_init__(self) -> None:
        _require_nonempty_str(self.evidence_id, "evidence_id")
        _require_nonempty_str(self.version, "version")
        if not isinstance(self.content, str):
            raise ValueError("EvidenceDocument.content must be a string")
        computed = sha256_bytes(self.content.encode("utf-8"))
        if self.content_sha256:
            if self.content_sha256 != computed:
                raise ValueError(
                    f"EvidenceDocument {self.evidence_id!r} content_sha256 mismatch"
                )
        else:
            object.__setattr__(self, "content_sha256", computed)
        if self.authority_tier not in {"T1", "T2", "T3", "T4", "T5"}:
            raise ValueError(f"Invalid authority_tier: {self.authority_tier!r}")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EvidenceDocument:
        return cls(
            evidence_id=_require_nonempty_str(data.get("evidence_id"), "evidence_id"),
            version=_require_nonempty_str(data.get("version"), "version"),
            authority_tier=_require_nonempty_str(data.get("authority_tier"), "authority_tier"),
            content=str(data["content"]) if isinstance(data.get("content"), str) else _require_nonempty_str(data.get("content"), "content"),
            content_sha256=str(data.get("content_sha256", "")),
        )


@dataclass(frozen=True)
class CitationSpan:
    evidence_id: str
    version: str
    start_utf8: int
    end_utf8: int
    quoted_text: str
    claim_text: str
    expected_claim_value: str | None = None
    observed_claim_value: str | None = None

    def span_key(self) -> str:
        return f"{self.evidence_id}@{self.version}:{self.start_utf8}-{self.end_utf8}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CitationSpan:
        return cls(
            evidence_id=_require_nonempty_str(data.get("evidence_id"), "evidence_id"),
            version=_require_nonempty_str(data.get("version"), "version"),
            start_utf8=_require_int(data.get("start_utf8"), "start_utf8"),
            end_utf8=_require_int(data.get("end_utf8"), "end_utf8"),
            quoted_text=str(data["quoted_text"]),
            claim_text=str(data["claim_text"]),
            expected_claim_value=data.get("expected_claim_value"),
            observed_claim_value=data.get("observed_claim_value"),
        )


@dataclass(frozen=True)
class DeterministicAssertion:
    assertion_type: str
    parameters: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DeterministicAssertion:
        return cls(
            assertion_type=_require_nonempty_str(
                data.get("assertion_type"), "assertion_type"
            ),
            parameters=dict(data.get("parameters") or {}),
        )


@dataclass(frozen=True)
class BenchmarkCase:
    """Frozen benchmark case without gold human verdict (stored separately for sealed splits)."""

    case_key: str
    project_id: str
    source_document_id: str
    source_document_sha256: str
    business_case_group_id: str
    risk_stratum: RiskStratum
    question: str
    target_answer: str
    rubric_id: str
    rubric_criteria: str
    project_context: str = ""
    conversation_history: list[dict[str, str]] = field(default_factory=list)
    authoritative_evidence: list[EvidenceDocument] = field(default_factory=list)
    target_citations: list[CitationSpan] = field(default_factory=list)
    deterministic_assertions: list[DeterministicAssertion] = field(default_factory=list)
    adversarial_type: str | None = None
    paraphrase_group: str | None = None
    tags: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for attr in (
            "case_key",
            "project_id",
            "source_document_id",
            "source_document_sha256",
            "business_case_group_id",
            "rubric_id",
        ):
            _require_nonempty_str(getattr(self, attr), f"BenchmarkCase.{attr}")
        if not isinstance(self.risk_stratum, RiskStratum):
            object.__setattr__(self, "risk_stratum", RiskStratum(str(self.risk_stratum)))
        # Verify embedded source document hash matches declared source_document_sha256.
        for doc in self.authoritative_evidence:
            if (
                doc.evidence_id == self.source_document_id
                and doc.content_sha256 != self.source_document_sha256
            ):
                raise ValueError(
                    f"BenchmarkCase {self.case_key!r} source_document_sha256 does not match "
                    f"authoritative_evidence {doc.evidence_id!r}"
                )

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_key": self.case_key,
            "project_id": self.project_id,
            "source_document_id": self.source_document_id,
            "source_document_sha256": self.source_document_sha256,
            "business_case_group_id": self.business_case_group_id,
            "risk_stratum": self.risk_stratum.value,
            "question": self.question,
            "target_answer": self.target_answer,
            "rubric_id": self.rubric_id,
            "rubric_criteria": self.rubric_criteria,
            "project_context": self.project_context,
            "conversation_history": list(self.conversation_history),
            "authoritative_evidence": [d.to_dict() for d in self.authoritative_evidence],
            "target_citations": [c.to_dict() for c in self.target_citations],
            "deterministic_assertions": [a.to_dict() for a in self.deterministic_assertions],
            "adversarial_type": self.adversarial_type,
            "paraphrase_group": self.paraphrase_group,
            "tags": list(self.tags),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BenchmarkCase:
        return cls(
            case_key=_require_nonempty_str(data.get("case_key"), "case_key"),
            project_id=_require_nonempty_str(data.get("project_id"), "project_id"),
            source_document_id=_require_nonempty_str(
                data.get("source_document_id"), "source_document_id"
            ),
            source_document_sha256=_require_nonempty_str(
                data.get("source_document_sha256"), "source_document_sha256"
            ),
            business_case_group_id=_require_nonempty_str(
                data.get("business_case_group_id"), "business_case_group_id"
            ),
            risk_stratum=RiskStratum(str(data["risk_stratum"])),
            question=str(data["question"]),
            target_answer=str(data["target_answer"]),
            rubric_id=_require_nonempty_str(data.get("rubric_id"), "rubric_id"),
            rubric_criteria=str(data["rubric_criteria"]),
            project_context=str(data.get("project_context", "")),
            conversation_history=list(data.get("conversation_history") or []),
            authoritative_evidence=[
                EvidenceDocument.from_dict(d)
                for d in (data.get("authoritative_evidence") or [])
            ],
            target_citations=[
                CitationSpan.from_dict(c) for c in (data.get("target_citations") or [])
            ],
            deterministic_assertions=[
                DeterministicAssertion.from_dict(a)
                for a in (data.get("deterministic_assertions") or [])
            ],
            adversarial_type=data.get("adversarial_type"),
            paraphrase_group=data.get("paraphrase_group"),
            tags=list(data.get("tags") or []),
            metadata=dict(data.get("metadata") or {}),
        )


@dataclass(frozen=True)
class AdjudicationRecord:
    """Independent human adjudication stored separately from sealed case inputs."""

    case_key: str
    human_verdict: HumanVerdict
    adjudicator_id: str
    adjudication_version: str
    evidence_support_verdict: bool | None = None
    citation_support_verdicts: dict[str, bool] = field(default_factory=dict)
    critical_failure_type: str | None = None
    notes: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.human_verdict, HumanVerdict):
            object.__setattr__(
                self, "human_verdict", HumanVerdict(str(self.human_verdict))
            )
        _require_nonempty_str(self.case_key, "case_key")
        _require_nonempty_str(self.adjudicator_id, "adjudicator_id")
        _require_nonempty_str(self.adjudication_version, "adjudication_version")
        if self.evidence_support_verdict is not None:
            _require_bool(self.evidence_support_verdict, "evidence_support_verdict")
        for span_k, v in self.citation_support_verdicts.items():
            _require_nonempty_str(span_k, "citation_support_verdicts key")
            _require_bool(v, f"citation_support_verdicts[{span_k!r}]")

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_key": self.case_key,
            "human_verdict": self.human_verdict.value,
            "adjudicator_id": self.adjudicator_id,
            "adjudication_version": self.adjudication_version,
            "evidence_support_verdict": self.evidence_support_verdict,
            "citation_support_verdicts": dict(sorted(self.citation_support_verdicts.items())),
            "critical_failure_type": self.critical_failure_type,
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AdjudicationRecord:
        return cls(
            case_key=_require_nonempty_str(data.get("case_key"), "case_key"),
            human_verdict=HumanVerdict(str(data["human_verdict"])),
            adjudicator_id=_require_nonempty_str(
                data.get("adjudicator_id"), "adjudicator_id"
            ),
            adjudication_version=_require_nonempty_str(
                data.get("adjudication_version"), "adjudication_version"
            ),
            evidence_support_verdict=data.get("evidence_support_verdict"),
            citation_support_verdicts=dict(data.get("citation_support_verdicts") or {}),
            critical_failure_type=data.get("critical_failure_type"),
            notes=str(data.get("notes", "")),
        )


@dataclass(frozen=True)
class RetiredFamilyRecord:
    business_case_group_id: str
    project_id: str
    source_document_ids: list[str]
    source_document_sha256s: list[str]
    retired_from_split: SplitKind
    promoted_regression_file: str
    disclosure_approver: str
    disclosure_approval_id: str
    disclosure_reason: str
    retired_at: str
    lifecycle_states: list[str] = field(
        default_factory=lambda: [s.value for s in RETIREMENT_LIFECYCLE_ORDER]
    )
    replenishment_family_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "business_case_group_id": self.business_case_group_id,
            "project_id": self.project_id,
            "source_document_ids": sorted(set(self.source_document_ids)),
            "source_document_sha256s": sorted(set(self.source_document_sha256s)),
            "retired_from_split": self.retired_from_split.value,
            "promoted_regression_file": self.promoted_regression_file,
            "disclosure_approver": self.disclosure_approver,
            "disclosure_approval_id": self.disclosure_approval_id,
            "disclosure_reason": self.disclosure_reason,
            "retired_at": self.retired_at,
            "lifecycle_states": list(self.lifecycle_states),
            "replenishment_family_id": self.replenishment_family_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RetiredFamilyRecord:
        return cls(
            business_case_group_id=_require_nonempty_str(
                data.get("business_case_group_id"), "business_case_group_id"
            ),
            project_id=_require_nonempty_str(data.get("project_id"), "project_id"),
            source_document_ids=list(data.get("source_document_ids") or []),
            source_document_sha256s=list(data.get("source_document_sha256s") or []),
            retired_from_split=SplitKind(str(data["retired_from_split"])),
            promoted_regression_file=_require_nonempty_str(
                data.get("promoted_regression_file"), "promoted_regression_file"
            ),
            disclosure_approver=_require_nonempty_str(
                data.get("disclosure_approver"), "disclosure_approver"
            ),
            disclosure_approval_id=_require_nonempty_str(
                data.get("disclosure_approval_id"), "disclosure_approval_id"
            ),
            disclosure_reason=_require_nonempty_str(
                data.get("disclosure_reason"), "disclosure_reason"
            ),
            retired_at=_require_nonempty_str(data.get("retired_at"), "retired_at"),
            lifecycle_states=list(
                data.get("lifecycle_states") or [s.value for s in RETIREMENT_LIFECYCLE_ORDER]
            ),
            replenishment_family_id=data.get("replenishment_family_id"),
        )


@dataclass(frozen=True)
class SplitManifest:
    manifest_version: int
    split_kind: SplitKind
    cases_file: str
    cases_sha256: str
    adjudications_file: str | None
    adjudications_sha256: str | None
    project_ids: list[str]
    source_document_ids: list[str]
    source_document_sha256s: list[str]
    business_case_group_ids: list[str]
    retired_families: list[RetiredFamilyRecord] = field(default_factory=list)
    created_at: str = field(default_factory=utc_now_iso)
    schema_version: str = "pqa-manifest-v1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "manifest_version": self.manifest_version,
            "split_kind": self.split_kind.value,
            "cases_file": self.cases_file,
            "cases_sha256": self.cases_sha256,
            "adjudications_file": self.adjudications_file,
            "adjudications_sha256": self.adjudications_sha256,
            "project_ids": sorted(set(self.project_ids)),
            "source_document_ids": sorted(set(self.source_document_ids)),
            "source_document_sha256s": sorted(set(self.source_document_sha256s)),
            "business_case_group_ids": sorted(set(self.business_case_group_ids)),
            "retired_families": [r.to_dict() for r in self.retired_families],
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SplitManifest:
        return cls(
            schema_version=str(data.get("schema_version", "pqa-manifest-v1")),
            manifest_version=_require_int(data.get("manifest_version"), "manifest_version", minimum=1),
            split_kind=SplitKind(str(data["split_kind"])),
            cases_file=_require_nonempty_str(data.get("cases_file"), "cases_file"),
            cases_sha256=_require_nonempty_str(data.get("cases_sha256"), "cases_sha256"),
            adjudications_file=data.get("adjudications_file"),
            adjudications_sha256=data.get("adjudications_sha256"),
            project_ids=list(data.get("project_ids") or []),
            source_document_ids=list(data.get("source_document_ids") or []),
            source_document_sha256s=list(data.get("source_document_sha256s") or []),
            business_case_group_ids=list(data.get("business_case_group_ids") or []),
            retired_families=[
                RetiredFamilyRecord.from_dict(r)
                for r in (data.get("retired_families") or [])
            ],
            created_at=str(data.get("created_at") or utc_now_iso()),
        )


@dataclass(frozen=True)
class CallRecord:
    case_key: str
    trial_index: int
    role: str
    model: str
    resolved_model_revision: str | None
    prompt_tokens: int | None
    completion_tokens: int | None
    latency_ms: int | None
    input_cost_per_1m_usd: Decimal | None = None
    output_cost_per_1m_usd: Decimal | None = None
    estimated_cost_usd: Decimal | None = None
    succeeded: bool = True
    error_code: str | None = None

    def __post_init__(self) -> None:
        _require_nonempty_str(self.case_key, "CallRecord.case_key")
        _require_int(self.trial_index, "CallRecord.trial_index", minimum=1)
        _require_nonempty_str(self.role, "CallRecord.role")
        _require_nonempty_str(self.model, "CallRecord.model")
        _optional_nonneg_int(self.prompt_tokens, "CallRecord.prompt_tokens")
        _optional_nonneg_int(self.completion_tokens, "CallRecord.completion_tokens")
        _optional_nonneg_int(self.latency_ms, "CallRecord.latency_ms")
        _optional_nonneg_decimal(self.input_cost_per_1m_usd, "CallRecord.input_cost_per_1m_usd")
        _optional_nonneg_decimal(self.output_cost_per_1m_usd, "CallRecord.output_cost_per_1m_usd")
        _optional_nonneg_decimal(self.estimated_cost_usd, "CallRecord.estimated_cost_usd")
        _require_bool(self.succeeded, "CallRecord.succeeded")

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_key": self.case_key,
            "trial_index": self.trial_index,
            "role": self.role,
            "model": self.model,
            "resolved_model_revision": self.resolved_model_revision,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "latency_ms": self.latency_ms,
            "input_cost_per_1m_usd": (
                format(self.input_cost_per_1m_usd, "f")
                if self.input_cost_per_1m_usd is not None
                else None
            ),
            "output_cost_per_1m_usd": (
                format(self.output_cost_per_1m_usd, "f")
                if self.output_cost_per_1m_usd is not None
                else None
            ),
            "estimated_cost_usd": (
                format(self.estimated_cost_usd, "f")
                if self.estimated_cost_usd is not None
                else None
            ),
            "succeeded": self.succeeded,
            "error_code": self.error_code,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CallRecord:
        return cls(
            case_key=_require_nonempty_str(data.get("case_key"), "case_key"),
            trial_index=_require_int(data.get("trial_index"), "trial_index", minimum=1),
            role=_require_nonempty_str(data.get("role"), "role"),
            model=_require_nonempty_str(data.get("model"), "model"),
            resolved_model_revision=data.get("resolved_model_revision"),
            prompt_tokens=_optional_nonneg_int(data.get("prompt_tokens"), "prompt_tokens"),
            completion_tokens=_optional_nonneg_int(
                data.get("completion_tokens"), "completion_tokens"
            ),
            latency_ms=_optional_nonneg_int(data.get("latency_ms"), "latency_ms"),
            input_cost_per_1m_usd=_optional_nonneg_decimal(
                data.get("input_cost_per_1m_usd"), "input_cost_per_1m_usd"
            ),
            output_cost_per_1m_usd=_optional_nonneg_decimal(
                data.get("output_cost_per_1m_usd"), "output_cost_per_1m_usd"
            ),
            estimated_cost_usd=_optional_nonneg_decimal(
                data.get("estimated_cost_usd"), "estimated_cost_usd"
            ),
            succeeded=_require_bool(data.get("succeeded", True), "succeeded"),
            error_code=data.get("error_code"),
        )


@dataclass(frozen=True)
class TrialVerdictRecord:
    """Preserves individual trial verdicts and scores inside multi-trial (V6) runs (P1-12)."""

    trial_index: int
    raw_llm_verdict: JudgeVerdict
    final_hybrid_verdict: JudgeVerdict
    raw_score: Decimal | None = None
    failure_reason: str | None = None

    def __post_init__(self) -> None:
        _require_int(self.trial_index, "trial_index", minimum=1)
        if not isinstance(self.raw_llm_verdict, JudgeVerdict):
            object.__setattr__(
                self, "raw_llm_verdict", JudgeVerdict(str(self.raw_llm_verdict))
            )
        if not isinstance(self.final_hybrid_verdict, JudgeVerdict):
            object.__setattr__(
                self,
                "final_hybrid_verdict",
                JudgeVerdict(str(self.final_hybrid_verdict)),
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "trial_index": self.trial_index,
            "raw_llm_verdict": self.raw_llm_verdict.value,
            "final_hybrid_verdict": self.final_hybrid_verdict.value,
            "raw_score": format(self.raw_score, "f") if self.raw_score is not None else None,
            "failure_reason": self.failure_reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TrialVerdictRecord:
        rs = data.get("raw_score")
        return cls(
            trial_index=_require_int(data.get("trial_index"), "trial_index", minimum=1),
            raw_llm_verdict=JudgeVerdict(str(data["raw_llm_verdict"])),
            final_hybrid_verdict=JudgeVerdict(str(data["final_hybrid_verdict"])),
            raw_score=Decimal(str(rs)) if rs is not None else None,
            failure_reason=data.get("failure_reason"),
        )


@dataclass(frozen=True)
class CitationCheckResult:
    """Strictly separates Existence, Integrity, and Conclusion Support (ADR-0008)."""

    evidence_id: str
    existence_passed: bool
    integrity_passed: bool
    conclusion_support_passed: bool | None
    span_key: str = ""
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CitationCheckResult:
        sup = data.get("conclusion_support_passed")
        if sup is not None:
            _require_bool(sup, "conclusion_support_passed")
        return cls(
            evidence_id=_require_nonempty_str(data.get("evidence_id"), "evidence_id"),
            existence_passed=_require_bool(data.get("existence_passed"), "existence_passed"),
            integrity_passed=_require_bool(data.get("integrity_passed"), "integrity_passed"),
            conclusion_support_passed=sup,
            span_key=str(data.get("span_key", "")),
            reasons=list(data.get("reasons") or []),
        )


@dataclass(frozen=True)
class CaseObservation:
    """Immutable per-case/per-trial evaluation observation."""

    case_key: str
    project_id: str
    business_case_group_id: str
    risk_stratum: RiskStratum
    variant: AblationVariant
    raw_llm_verdict: JudgeVerdict
    final_hybrid_verdict: JudgeVerdict
    trial_index: int = 1
    total_trials: int = 1
    is_cache_hit: bool = False
    cache_source_case_key: str | None = None
    adversarial_type: str | None = None
    raw_score: Decimal | None = None
    citation_checks: list[CitationCheckResult] = field(default_factory=list)
    deterministic_override_applied: bool = False
    call_records: list[CallRecord] = field(default_factory=list)
    trial_results: list[TrialVerdictRecord] = field(default_factory=list)
    failure_reason: str | None = None

    def __post_init__(self) -> None:
        _require_nonempty_str(self.case_key, "CaseObservation.case_key")
        _require_nonempty_str(self.project_id, "CaseObservation.project_id")
        _require_nonempty_str(
            self.business_case_group_id, "CaseObservation.business_case_group_id"
        )
        _require_int(self.trial_index, "CaseObservation.trial_index", minimum=1)
        _require_int(self.total_trials, "CaseObservation.total_trials", minimum=1)
        if self.trial_index > self.total_trials:
            raise ValueError("trial_index cannot exceed total_trials")
        if not isinstance(self.risk_stratum, RiskStratum):
            object.__setattr__(self, "risk_stratum", RiskStratum(str(self.risk_stratum)))
        if not isinstance(self.variant, AblationVariant):
            object.__setattr__(self, "variant", AblationVariant(str(self.variant)))
        if not isinstance(self.raw_llm_verdict, JudgeVerdict):
            object.__setattr__(
                self, "raw_llm_verdict", JudgeVerdict(str(self.raw_llm_verdict))
            )
        if not isinstance(self.final_hybrid_verdict, JudgeVerdict):
            object.__setattr__(
                self,
                "final_hybrid_verdict",
                JudgeVerdict(str(self.final_hybrid_verdict)),
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_key": self.case_key,
            "project_id": self.project_id,
            "business_case_group_id": self.business_case_group_id,
            "risk_stratum": self.risk_stratum.value,
            "variant": self.variant.value,
            "raw_llm_verdict": self.raw_llm_verdict.value,
            "final_hybrid_verdict": self.final_hybrid_verdict.value,
            "trial_index": self.trial_index,
            "total_trials": self.total_trials,
            "is_cache_hit": self.is_cache_hit,
            "cache_source_case_key": self.cache_source_case_key,
            "adversarial_type": self.adversarial_type,
            "raw_score": format(self.raw_score, "f") if self.raw_score is not None else None,
            "citation_checks": [c.to_dict() for c in self.citation_checks],
            "deterministic_override_applied": self.deterministic_override_applied,
            "call_records": [c.to_dict() for c in self.call_records],
            "trial_results": [t.to_dict() for t in self.trial_results],
            "failure_reason": self.failure_reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CaseObservation:
        raw_score = data.get("raw_score")
        return cls(
            case_key=_require_nonempty_str(data.get("case_key"), "case_key"),
            project_id=_require_nonempty_str(data.get("project_id"), "project_id"),
            business_case_group_id=_require_nonempty_str(
                data.get("business_case_group_id"), "business_case_group_id"
            ),
            risk_stratum=RiskStratum(str(data["risk_stratum"])),
            variant=AblationVariant(str(data["variant"])),
            raw_llm_verdict=JudgeVerdict(str(data["raw_llm_verdict"])),
            final_hybrid_verdict=JudgeVerdict(str(data["final_hybrid_verdict"])),
            trial_index=_require_int(data.get("trial_index", 1), "trial_index", minimum=1),
            total_trials=_require_int(data.get("total_trials", 1), "total_trials", minimum=1),
            is_cache_hit=_require_bool(data.get("is_cache_hit", False), "is_cache_hit"),
            cache_source_case_key=data.get("cache_source_case_key"),
            adversarial_type=data.get("adversarial_type"),
            raw_score=Decimal(str(raw_score)) if raw_score is not None else None,
            citation_checks=[
                CitationCheckResult.from_dict(c)
                for c in (data.get("citation_checks") or [])
            ],
            deterministic_override_applied=_require_bool(
                data.get("deterministic_override_applied", False),
                "deterministic_override_applied",
            ),
            call_records=[
                CallRecord.from_dict(c) for c in (data.get("call_records") or [])
            ],
            trial_results=[
                TrialVerdictRecord.from_dict(t)
                for t in (data.get("trial_results") or [])
            ],
            failure_reason=data.get("failure_reason"),
        )


@dataclass(frozen=True)
class GeneralizationCheckItem:
    check_name: str
    passed: bool
    evidence_ref: str
    sample_count: int
    notes: str = ""

    def __post_init__(self) -> None:
        _require_nonempty_str(self.check_name, "GeneralizationCheckItem.check_name")
        _require_bool(self.passed, "GeneralizationCheckItem.passed")
        _require_nonempty_str(self.evidence_ref, "GeneralizationCheckItem.evidence_ref")
        _require_int(self.sample_count, "GeneralizationCheckItem.sample_count", minimum=1)
        if not isinstance(self.notes, str):
            raise ValueError("GeneralizationCheckItem.notes must be a string")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GeneralizationCheckItem:
        if not isinstance(data, dict):
            raise ValueError("GeneralizationCheckItem must be a JSON object")
        return cls(
            check_name=_require_nonempty_str(data.get("check_name"), "check_name"),
            passed=_require_bool(data.get("passed"), "passed"),
            evidence_ref=_require_nonempty_str(data.get("evidence_ref"), "evidence_ref"),
            sample_count=_require_int(data.get("sample_count"), "sample_count", minimum=1),
            notes=data["notes"] if isinstance(data.get("notes", ""), str) else _require_nonempty_str(data.get("notes"), "notes"),
        )


MANDATORY_SIX_GENERALIZATION_CHECKS: tuple[str, ...] = (
    "original_failed_case",
    "unseen_sibling_cases",
    "semantic_paraphrases",
    "entity_document_param_substitutions",
    "contrast_pairs",
    "cross_project_zero_regression",
)


@dataclass(frozen=True)
class JudgeFixDossier:
    """Structured PR verification record enforcing AGENTS.md §9 (PQA-07, PQA-08)."""

    fix_id: str
    summary: str
    primary_root_cause: RootCauseCategory
    root_cause_evidence: str
    remediation_strategy: str
    checks: list[GeneralizationCheckItem]
    affected_files: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "fix_id": self.fix_id,
            "summary": self.summary,
            "primary_root_cause": self.primary_root_cause.value,
            "root_cause_evidence": self.root_cause_evidence,
            "remediation_strategy": self.remediation_strategy,
            "checks": [c.to_dict() for c in self.checks],
            "affected_files": list(self.affected_files),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> JudgeFixDossier:
        if not isinstance(data, dict):
            raise ValueError("JudgeFixDossier must be a JSON object")
        raw_checks = data.get("checks")
        if not isinstance(raw_checks, list):
            raise ValueError("JudgeFixDossier.checks must be a list")
        return cls(
            fix_id=_require_nonempty_str(data.get("fix_id"), "fix_id"),
            summary=_require_nonempty_str(data.get("summary"), "summary"),
            primary_root_cause=RootCauseCategory(
                _require_nonempty_str(data.get("primary_root_cause"), "primary_root_cause")
            ),
            root_cause_evidence=_require_nonempty_str(
                data.get("root_cause_evidence"), "root_cause_evidence"
            ),
            remediation_strategy=_require_nonempty_str(
                data.get("remediation_strategy"), "remediation_strategy"
            ),
            checks=[GeneralizationCheckItem.from_dict(c) for c in raw_checks],
            affected_files=[
                _require_nonempty_str(f, "affected_files[]")
                for f in (data.get("affected_files") or [])
            ],
        )


@dataclass(frozen=True)
class CalibrationPolicyThresholds:
    """Configurable, versioned calibration thresholds (ADR-0008; never hardcoded globally)."""

    preset_id: str
    preset_version: str
    allow_protected_release: bool
    min_agreement: Decimal | None
    max_overall_fpr_upper_95: Decimal | None
    max_critical_fpr_upper_95: Decimal | None
    require_citation_existence_100: bool
    require_citation_integrity_100: bool
    require_citation_support_100: bool
    max_unknown_rate: Decimal | None = None
    max_fbr: Decimal | None = None
    require_deterministic_hard_gates: bool = False
    require_human_review: bool = False
    required_risk_strata: tuple[RiskStratum, ...] = (
        RiskStratum.CRITICAL_HIGH_RISK,
        RiskStratum.STANDARD,
    )
    alpha: Decimal = Decimal("0.05")

    def to_dict(self) -> dict[str, Any]:
        return {
            "preset_id": self.preset_id,
            "preset_version": self.preset_version,
            "allow_protected_release": self.allow_protected_release,
            "min_agreement": (
                format(self.min_agreement, "f") if self.min_agreement is not None else None
            ),
            "max_overall_fpr_upper_95": (
                format(self.max_overall_fpr_upper_95, "f")
                if self.max_overall_fpr_upper_95 is not None
                else None
            ),
            "max_critical_fpr_upper_95": (
                format(self.max_critical_fpr_upper_95, "f")
                if self.max_critical_fpr_upper_95 is not None
                else None
            ),
            "require_citation_existence_100": self.require_citation_existence_100,
            "require_citation_integrity_100": self.require_citation_integrity_100,
            "require_citation_support_100": self.require_citation_support_100,
            "max_unknown_rate": (
                format(self.max_unknown_rate, "f")
                if self.max_unknown_rate is not None
                else None
            ),
            "max_fbr": format(self.max_fbr, "f") if self.max_fbr is not None else None,
            "require_deterministic_hard_gates": self.require_deterministic_hard_gates,
            "require_human_review": self.require_human_review,
            "required_risk_strata": [s.value for s in self.required_risk_strata],
            "alpha": format(self.alpha, "f"),
        }


DEFAULT_CALIBRATION_PRESETS: dict[str, CalibrationPolicyThresholds] = {
    "DEV_EXPLORATORY": CalibrationPolicyThresholds(
        preset_id="DEV_EXPLORATORY",
        preset_version="1.0",
        allow_protected_release=False,
        min_agreement=None,
        max_overall_fpr_upper_95=None,
        max_critical_fpr_upper_95=None,
        require_citation_existence_100=False,
        require_citation_integrity_100=False,
        require_citation_support_100=False,
        required_risk_strata=(),
    ),
    "STANDARD_PRODUCTION": CalibrationPolicyThresholds(
        preset_id="STANDARD_PRODUCTION",
        preset_version="1.0",
        allow_protected_release=True,
        min_agreement=Decimal("0.90"),
        max_overall_fpr_upper_95=Decimal("0.05"),
        max_critical_fpr_upper_95=Decimal("0.01"),
        require_citation_existence_100=True,
        require_citation_integrity_100=True,
        require_citation_support_100=True,
        required_risk_strata=(RiskStratum.CRITICAL_HIGH_RISK,),
    ),
    "HIGH_RISK_PRODUCTION": CalibrationPolicyThresholds(
        preset_id="HIGH_RISK_PRODUCTION",
        preset_version="1.0",
        allow_protected_release=True,
        min_agreement=Decimal("0.95"),
        max_overall_fpr_upper_95=Decimal("0.02"),
        max_critical_fpr_upper_95=Decimal("0.005"),
        require_citation_existence_100=True,
        require_citation_integrity_100=True,
        require_citation_support_100=True,
        max_unknown_rate=Decimal("0.05"),
        max_fbr=Decimal("0.10"),
        require_deterministic_hard_gates=True,
        require_human_review=True,
        required_risk_strata=(RiskStratum.CRITICAL_HIGH_RISK, RiskStratum.STANDARD),
    ),
}
