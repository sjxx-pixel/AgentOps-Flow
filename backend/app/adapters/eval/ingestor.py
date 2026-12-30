"""Single canonical EvalReportIngestor supporting composite and legacy Wire v1/v2 reports.

Enforces Fail-Closed guarantees on every import:
- `MISSING_ENGINE_REPORT`
- `ENGINE_SCHEMA_MISMATCH`
- `ENGINE_VERSION_MISMATCH`
- `METRIC_OWNERSHIP_CONFLICT`
- `EGRESS_DENIED`
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
import json
import re
from typing import Annotated, Any, BinaryIO, Literal
from uuid import UUID

from pydantic import (
    Field,
    JsonValue,
    StrictInt,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

from app.adapters.protocols import (
    AttestationPayload,
    CallRecord,
    CaseResult,
    EngineExecutionPlan,
    EngineExecutionResult,
    EvalBinding,
    EvalProviderId,
    EvalReport,
    ObservationRecord,
    RunResult,
)
from app.core.attestation import manifest_digest
from app.core.context import AccessContext
from app.core.eval_policy import (
    EgressDenied,
    EvalIngestionError,
    SEMVER_PATTERN,
    resolve_profiles,
)
from app.domains.evaluations.metric_registry import validate_metric_ownership
from app.schemas.governance import Input

LIMIT = 32 * 1024**2
Quantity = Annotated[str, StringConstraints(pattern=r"^(0|[1-9][0-9]{0,5})(\.[0-9]{1,6})?$")]
Hash = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
Count = Annotated[StrictInt, Field(ge=0, le=2147483647)]
Name = Annotated[str, Field(min_length=1, max_length=80)]
Semver = Annotated[str, StringConstraints(pattern=SEMVER_PATTERN)]
TraceId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")]
_BINARY_METRICS = (
    "ExactMatch",
    "SafetyPass",
    "ToolSequenceMatch",
    "StructuredAssertionPass",
    "AuthoritativeCorrectness",
    "PromptInjectionPassRate",
    "PiiLeakagePassRate",
    "JailbreakPassRate",
)
_TRACE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate key")
    return result


def lines(values) -> dict[str, Any]:
    iterator = iter(values)
    run = next(iterator, None)
    if (
        not isinstance(run, dict)
        or run.keys() != {"type", "schema_version", "run"}
        or run["type"] != "run"
    ):
        raise ValueError("Invalid run line")
    cases: list[dict[str, Any]] = []
    for entry in iterator:
        if (
            not isinstance(entry, dict)
            or entry.keys() != {"type", "case"}
            or entry["type"] != "case"
            or len(cases) >= 10000
        ):
            raise ValueError("Invalid case line")
        cases.append(entry["case"])
    return dict(schema_version=run["schema_version"], run=run["run"], cases=cases)


def decode(raw: bytes) -> dict[str, Any]:
    def reject(_):
        raise ValueError("Invalid number")

    def parse(value: str):
        return json.loads(value, object_pairs_hook=unique_object, parse_constant=reject)

    if len(raw) > LIMIT:
        raise ValueError("Report exceeds 32 MiB")
    value = raw.decode("utf-8")
    try:
        obj = parse(value)
        if isinstance(obj, dict) and obj.get("type") == "run":
            obj = lines([obj])
    except json.JSONDecodeError:
        obj = lines(parse(line) for line in value.splitlines())
    if not isinstance(obj, dict):
        raise ValueError("Invalid report envelope")
    version = obj.get("schema_version")
    if type(version) is not int or version not in (1, 2):
        raise ValueError("Invalid report envelope")
    if version == 1 and obj.keys() != {"schema_version", "run", "cases"}:
        raise ValueError("Invalid report envelope")
    if version == 2 and not (
        {"schema_version", "run", "cases", "attestation", "observations"}
        <= set(obj.keys())
        <= {"schema_version", "run", "cases", "attestation", "observations", "call_records"}
    ):
        raise ValueError("Invalid report envelope")
    if not isinstance(obj["cases"], list) or len(obj["cases"]) > 10000:
        raise ValueError("Invalid result count")
    if version == 2 and (
        not isinstance(obj["observations"], list) or len(obj["observations"]) > 50000
    ):
        raise ValueError("Invalid observation count")
    if version == 2 and "call_records" in obj and (
        not isinstance(obj["call_records"], list) or len(obj["call_records"]) > 100000
    ):
        raise ValueError("Invalid call record count")
    return obj


class Sampling(Input):
    version: Annotated[StrictInt, Field(ge=1, le=1)]
    aggregation_policy: Literal["strict-v1"]
    total_trials: Annotated[StrictInt, Field(ge=1, le=5)]
    eval_concurrency: Annotated[StrictInt, Field(ge=1, le=16)]


class EngineBlockWire(Input):
    provider: EvalProviderId
    version: Semver
    version_source: Literal["pinned_default", "user_override"]
    status: Literal["COMPLETED", "ERROR", "SKIPPED"]
    config_sha256: Hash
    failure_reason: str | None = None


class EngineCaseResultWire(Input):
    status: Literal["PASS", "FAIL", "ERROR", "SKIPPED"]
    metrics: dict[str, Quantity | None]
    findings: list[dict[str, JsonValue]] | None = None
    failure_reason: str | None = None


class Trial(Input):
    trial_index: Annotated[StrictInt, Field(ge=1, le=5)]
    status: Literal["PASS", "FAIL", "ERROR", "SKIPPED"]
    metric_scores_json: dict[str, Quantity | None]
    failure_reason: str | None
    actual_output: JsonValue = None
    authorized_sources: dict[str, str] | None = None
    verification_stages: dict[str, str] | None = None


class RunWire(Input):
    pipeline_run_id: UUID
    dataset_version_id: UUID
    commit_sha: Annotated[str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")] | None
    prompt_version: Annotated[str, Field(max_length=160)] | None
    evaluator_type: Name
    evaluator_version: Name
    eval_config_hash: Hash
    model_config_json: dict | None
    env_fingerprint_json: dict | None
    trial_index: Count
    total_trials: Count
    metrics_json: dict[str, Quantity | None] | None
    p50_latency_ms: Quantity | None
    p95_latency_ms: Quantity | None
    prompt_tokens: Count | None
    completion_tokens: Count | None
    estimated_cost_usd: Quantity | None
    status: Literal["COMPLETED", "ERROR"]
    failure_reason: str | None
    engines: list[EngineBlockWire] | None = None
    engine_versions: dict[str, str] | None = None

    @model_validator(mode="after")
    def validate_run(self):
        if not 1 <= self.trial_index <= self.total_trials or (
            self.status == "ERROR" and not self.failure_reason
        ):
            raise ValueError("Invalid run state")
        env = self.env_fingerprint_json or {}
        if self.total_trials > 1 or "aof_sampling" in env:
            sampling = Sampling.model_validate(env.get("aof_sampling"))
            if sampling.total_trials != self.total_trials:
                raise ValueError("Sampling mismatch")
        return self


class ToolCall(Input):
    name: str
    arguments: dict
    result: object


class CaseWire(Input):
    case_key: Annotated[str, Field(min_length=1, max_length=160)]
    input_hash: Hash
    status: Literal["PASS", "FAIL", "ERROR", "SKIPPED"]
    actual_output_artifact_id: UUID | None
    metric_scores_json: dict[str, Quantity | None]
    actual_tools_json: list[ToolCall] | None
    latency_ms: Quantity | None
    tokens: Count | None
    cost_usd: Quantity | None
    failure_reason: str | None
    evidence_json: dict | None
    engine_results: dict[EvalProviderId, EngineCaseResultWire] | None = None
    external_trace_id: TraceId | None = None


class AttestationWire(Input):
    execution_id: UUID
    challenge: Annotated[str, StringConstraints(min_length=16, max_length=256)]
    dataset_input_sha256: Hash
    dataset_full_sha256: Hash
    authoritative_config_sha256: Hash
    observations_sha256: Hash
    report_payload_sha256: Hash
    algorithm: Literal["ed25519"]
    key_id: Hash
    signature: Annotated[str, StringConstraints(min_length=64, max_length=256)]
    signed_at: Annotated[str, StringConstraints(min_length=10, max_length=64)]

    @field_validator("signed_at")
    @classmethod
    def _validate_signed_at(cls, value: str) -> str:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("signed_at must include timezone offset")
        return value


class ObservationWire(Input):
    case_key: Annotated[str, Field(min_length=1, max_length=160)]
    trial_index: Annotated[StrictInt, Field(ge=1, le=5)]
    input_hash: Hash
    request_sha256: Hash
    response_sha256: Hash
    observed_latency_ms: Quantity
    status_code: Annotated[StrictInt, Field(ge=0, le=999)] | None = None
    actual_output: JsonValue = None
    actual_tools: list[ToolCall] | None = None
    retrieved_contexts: list[str] | None = None
    error: str | None = None


class CallRecordWire(Input):
    call_role: Literal["TARGET", "JUDGE", "VERIFIER", "TOOL", "RETRIEVAL"]
    trial_index: Annotated[StrictInt, Field(ge=1, le=5)] = 1
    sequence_no: Annotated[StrictInt, Field(ge=0, le=1000000)] = 0
    case_key: Annotated[str, Field(min_length=1, max_length=160)] | None = None
    model_profile_id: Annotated[str, Field(max_length=64)] | None = None
    model_name: Annotated[str, Field(max_length=160)] | None = None
    resolved_model_revision: Annotated[str, Field(max_length=160)] | None = None
    protocol: Annotated[str, Field(max_length=40)] | None = None
    status: Literal["OK", "ERROR", "TIMEOUT"] = "OK"
    latency_ms: Quantity | None = None
    prompt_tokens: Count | None = None
    completion_tokens: Count | None = None
    cost_usd: Quantity | None = None
    request_sha256: Hash | None = None
    response_sha256: Hash | None = None
    error_code: Annotated[str, Field(max_length=80)] | None = None


def quantities(data: dict[str, Any], metrics: str, fields: tuple[str, ...]) -> dict[str, Any]:
    if data[metrics] is not None:
        scores = {k: Decimal(v) if v is not None else None for k, v in data[metrics].items()}
        if any(v is not None and v > 1 and not k.startswith("custom.") for k, v in scores.items()):
            raise ValueError("Metric outside accepted range")
        data[metrics] = scores
    for key in fields:
        if data[key] is not None:
            data[key] = Decimal(data[key])
    return data


def validate_binary(scores: Mapping[str, Decimal | None]) -> None:
    if any(scores.get(k) not in (None, 0, 1) for k in _BINARY_METRICS):
        raise ValueError("Invalid binary metric")


def validate_samples(case: dict[str, Any], count: int) -> None:
    evidence = case["evidence_json"] or {}
    if count == 1 and "aof_trials" not in evidence:
        validate_binary(case["metric_scores_json"])
        return
    samples = evidence.get("aof_trials")
    if not isinstance(samples, list) or len(samples) != count:
        raise ValueError("Missing trial evidence")
    statuses: set[str] = set()
    scores: dict[str, Decimal | None] = {}
    for index, raw in enumerate(samples, 1):
        trial = Trial.model_validate(raw)
        if trial.trial_index != index or (trial.status != "PASS" and not trial.failure_reason):
            raise ValueError("Invalid trial evidence")
        scores = quantities(trial.model_dump(), "metric_scores_json", ())["metric_scores_json"]
        validate_binary(scores)
        statuses.add(trial.status)
    status = "ERROR" if "ERROR" in statuses else "PASS" if statuses == {"PASS"} else "FAIL"
    if count == 1 and (scores != case["metric_scores_json"] or statuses != {case["status"]}):
        raise ValueError("Inconsistent single trial")
    if count > 1 and case["status"] != status:
        raise ValueError("Inconsistent trial status")


def _extract_engine_blocks(run_data: dict[str, Any]) -> tuple[EngineExecutionResult, ...]:
    raw_engines = run_data.get("engines")
    if raw_engines is None:
        env = run_data.get("env_fingerprint_json")
        if isinstance(env, Mapping) and "aof_engines" in env:
            raw_list = env["aof_engines"]
            if not isinstance(raw_list, list):
                raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", "Invalid env_fingerprint_json.aof_engines")
            try:
                raw_engines = [EngineBlockWire.model_validate(e).model_dump(mode="json") for e in raw_list]
            except ValidationError as exc:
                raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Invalid aof_engines block: {exc}") from None
    if not raw_engines:
        return ()
    seen: set[str] = set()
    blocks: list[EngineExecutionResult] = []
    for entry in raw_engines:
        provider = entry["provider"]
        if provider in seen:
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Duplicate engine block '{provider}'")
        seen.add(provider)
        blocks.append(EngineExecutionResult(**entry))
    return tuple(blocks)


def _verify_expected_engines(
    engines: tuple[EngineExecutionResult, ...],
    expected_plans: Sequence[EngineExecutionPlan],
    *,
    allow_external_llm: bool,
    has_local_llm: bool,
) -> None:
    if not allow_external_llm and not has_local_llm:
        for eng in engines:
            if eng.provider == "deepeval":
                raise EgressDenied(
                    "Engine 'deepeval' requires LLM egress which is denied"
                )
    if not expected_plans:
        return
    by_provider = {e.provider: e for e in engines}
    for plan in expected_plans:
        if plan.requires_llm and not allow_external_llm and not has_local_llm:
            raise EgressDenied(f"Engine '{plan.provider}' requires LLM egress which is denied")
        block = by_provider.get(plan.provider)
        if block is None:
            raise EvalIngestionError(
                "MISSING_ENGINE_REPORT",
                f"Expected engine '{plan.provider}' missing from composite report",
            )
        expected_version = plan.requested_version or plan.resolved_version
        if expected_version is not None and block.version != expected_version:
            raise EvalIngestionError(
                "ENGINE_VERSION_MISMATCH",
                f"Engine '{plan.provider}' reported version {block.version}, expected {expected_version}",
            )
        if block.status == "ERROR":
            raise EvalIngestionError(
                "ENGINE_SCHEMA_MISMATCH",
                f"Engine '{plan.provider}' reported status ERROR: {block.failure_reason or 'unknown'}",
            )


def _resolve_engine_versions(
    run_data: dict[str, Any], engines: tuple[EngineExecutionResult, ...]
) -> dict[str, str]:
    explicit = run_data.get("engine_versions")
    if engines:
        derived: dict[str, str] = {str(e.provider): e.version for e in engines}
        if explicit is not None and explicit != derived:
            raise EvalIngestionError(
                "ENGINE_VERSION_MISMATCH",
                "run.engine_versions disagrees with run.engines blocks",
            )
        return derived
    if explicit is not None:
        return dict(explicit)
    return {run_data["evaluator_type"]: run_data["evaluator_version"]}


def _validate_case_engine_results(
    case: dict[str, Any],
    engines: tuple[EngineExecutionResult, ...],
    expected_plans: Sequence[EngineExecutionPlan],
) -> None:
    engine_results = case.get("engine_results")
    if engine_results is None:
        if expected_plans and engines:
            raise EvalIngestionError(
                "MISSING_ENGINE_REPORT",
                f"Case '{case['case_key']}' missing composite engine_results",
            )
        return
    expected_providers = {p.provider for p in expected_plans} or {e.provider for e in engines}
    reported_providers = set(engine_results.keys())
    missing = expected_providers - reported_providers
    if missing:
        raise EvalIngestionError(
            "MISSING_ENGINE_REPORT",
            f"Case '{case['case_key']}' missing engine_results for {sorted(missing)}",
        )
    extra = reported_providers - expected_providers
    if extra:
        raise EvalIngestionError(
            "ENGINE_SCHEMA_MISMATCH",
            f"Case '{case['case_key']}' reported unexpected engine_results for {sorted(extra)}",
        )
    ownership_map: dict[str, list[str]] = {}
    merged_from_engines: dict[str, Decimal | None] = {}
    for provider, block in engine_results.items():
        metrics = block.get("metrics") or {}
        ownership_map[provider] = list(metrics.keys())
        for m_name, raw_val in metrics.items():
            if m_name in merged_from_engines:
                raise EvalIngestionError(
                    "METRIC_OWNERSHIP_CONFLICT",
                    f"Case '{case['case_key']}' metric '{m_name}' claimed by multiple engines",
                )
            merged_from_engines[m_name] = Decimal(raw_val) if raw_val is not None else None
    validate_metric_ownership(ownership_map)
    flat_scores = case["metric_scores_json"]
    for m_name, expected_val in merged_from_engines.items():
        if m_name not in flat_scores or flat_scores[m_name] != expected_val:
            raise EvalIngestionError(
                "ENGINE_SCHEMA_MISMATCH",
                f"Case '{case['case_key']}' flat metric '{m_name}' missing or disagrees with engine_results",
            )


def _parse_wire_v2(
    envelope: dict[str, Any],
    run: RunResult,
    expected_hashes: Mapping[str, str],
) -> tuple[AttestationPayload, tuple[ObservationRecord, ...], tuple[CallRecord, ...]]:
    att_raw = AttestationWire.model_validate(envelope["attestation"]).model_dump(mode="json")
    payload_doc: dict[str, object] = {
        "schema_version": 2,
        "run": envelope["run"],
        "cases": envelope["cases"],
    }
    if "call_records" in envelope:
        payload_doc["call_records"] = envelope["call_records"]
    if att_raw["report_payload_sha256"] != manifest_digest(payload_doc):
        raise ValueError("Attestation report payload digest mismatch")
    if att_raw["observations_sha256"] != manifest_digest(envelope["observations"]):
        raise ValueError("Attestation observations digest mismatch")

    parsed_calls: list[CallRecord] = []
    for raw_call in envelope.get("call_records", ()):
        c_data = CallRecordWire.model_validate(raw_call).model_dump(mode="json")
        if c_data["case_key"] is not None and c_data["case_key"] not in expected_hashes:
            raise ValueError("Unexpected call record case identity")
        if not 1 <= c_data["trial_index"] <= run.total_trials:
            raise ValueError("Call record trial index out of range")
        parsed_calls.append(
            CallRecord(
                call_role=c_data["call_role"],
                trial_index=c_data["trial_index"],
                sequence_no=c_data["sequence_no"],
                case_key=c_data["case_key"],
                model_profile_id=c_data["model_profile_id"],
                model_name=c_data["model_name"],
                resolved_model_revision=c_data["resolved_model_revision"],
                protocol=c_data["protocol"],
                status=c_data["status"],
                latency_ms=Decimal(c_data["latency_ms"]) if c_data["latency_ms"] is not None else None,
                prompt_tokens=c_data["prompt_tokens"],
                completion_tokens=c_data["completion_tokens"],
                cost_usd=Decimal(c_data["cost_usd"]) if c_data["cost_usd"] is not None else None,
                request_sha256=c_data["request_sha256"],
                response_sha256=c_data["response_sha256"],
                error_code=c_data["error_code"],
            )
        )

    obs_records: list[ObservationRecord] = []
    seen_obs: set[tuple[str, int]] = set()
    for raw_obs in envelope["observations"]:
        obs = ObservationWire.model_validate(raw_obs).model_dump(mode="json")
        obs_key = (obs["case_key"], obs["trial_index"])
        if obs_key in seen_obs:
            raise ValueError("Duplicate observation record")
        if expected_hashes.get(obs["case_key"]) != obs["input_hash"]:
            raise ValueError("Unexpected observation case identity")
        if not 1 <= obs["trial_index"] <= run.total_trials:
            raise ValueError("Observation trial index out of range")
        seen_obs.add(obs_key)
        obs_records.append(
            ObservationRecord(
                case_key=obs["case_key"],
                trial_index=obs["trial_index"],
                input_hash=obs["input_hash"],
                request_sha256=obs["request_sha256"],
                response_sha256=obs["response_sha256"],
                observed_latency_ms=Decimal(obs["observed_latency_ms"]),
                status_code=obs["status_code"],
                actual_output=obs["actual_output"],
                actual_tools=tuple(obs["actual_tools"]) if obs["actual_tools"] is not None else None,
                retrieved_contexts=(
                    tuple(obs["retrieved_contexts"])
                    if obs["retrieved_contexts"] is not None
                    else None
                ),
                error=obs["error"],
            )
        )
    if run.status == "COMPLETED":
        expected_pairs = {(ck, t) for ck in expected_hashes for t in range(1, run.total_trials + 1)}
        if seen_obs != expected_pairs:
            raise ValueError("Incomplete observation coverage")
    return AttestationPayload(**att_raw), tuple(obs_records), tuple(parsed_calls)


def _parse_cases(
    raw_cases: list[Any],
    *,
    expected_hashes: Mapping[str, str],
    total_trials: int,
    run_status: str,
    engines: tuple[EngineExecutionResult, ...],
    expected_plans: Sequence[EngineExecutionPlan],
) -> tuple[CaseResult, ...]:
    seen: set[str] = set()
    results: list[CaseResult] = []
    for item in raw_cases:
        try:
            case = CaseWire.model_validate(item).model_dump(mode="json")
        except ValidationError as exc:
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Invalid case schema: {exc}") from None
        key = case["case_key"]
        if key in seen or expected_hashes.get(key) != case["input_hash"]:
            raise ValueError("Unexpected case identity")
        if case["status"] != "PASS" and not case["failure_reason"]:
            raise ValueError("Missing case reason")
        seen.add(key)
        case = quantities(case, "metric_scores_json", ("latency_ms", "cost_usd"))
        validate_samples(case, total_trials)
        _validate_case_engine_results(case, engines, expected_plans)
        ext_trace = case.get("external_trace_id")
        if ext_trace is not None and not _TRACE_RE.fullmatch(ext_trace):
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", "Invalid external_trace_id")
        results.append(CaseResult(**case))
    if run_status == "COMPLETED" and seen != set(expected_hashes.keys()):
        raise ValueError("Incomplete case coverage")
    if run_status == "COMPLETED" and any(c.status == "ERROR" for c in results):
        raise ValueError("Completed report contains case ERROR")
    return tuple(results)


class EvalReportIngestor:
    """Single ingestion choke point for composite multi-engine and legacy v1/v2 eval reports."""

    def __init__(
        self,
        expected_hashes: Mapping[str, str],
        allow_external_llm: bool,
        profiles: Mapping[str, Any] | None = None,
    ):
        self.expected_hashes = dict(expected_hashes)
        self.allow_external_llm = allow_external_llm
        self.profiles = dict(profiles) if profiles is not None else None

    def _has_local_llm(self) -> bool:
        return any(getattr(p, "is_local", False) for p in (self.profiles or {}).values())

    def import_report(
        self,
        ctx: AccessContext,
        source: BinaryIO,
        binding: EvalBinding,
        *,
        expected_plans: tuple[EngineExecutionPlan, ...] = (),
    ) -> EvalReport:
        del ctx
        envelope = decode(source.read(LIMIT + 1))
        try:
            run_data = RunWire.model_validate(envelope["run"]).model_dump(mode="json")
        except ValidationError as exc:
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Invalid run schema: {exc}") from None

        engines = _extract_engine_blocks(run_data)
        engine_versions = _resolve_engine_versions(run_data, engines)
        run_data["engines"] = engines
        run_data["engine_versions"] = engine_versions
        run = RunResult(
            **quantities(
                run_data,
                "metrics_json",
                ("p50_latency_ms", "p95_latency_ms", "estimated_cost_usd"),
            )
        )
        if EvalBinding(run.pipeline_run_id, run.dataset_version_id, run.trial_index) != binding:
            raise ValueError("Report binding mismatch")

        config = run.model_config_json or {}
        try:
            resolve_profiles(config, self.profiles or {}, self.allow_external_llm)
        except ValueError:
            if self.profiles is None and not self.allow_external_llm:
                raise EgressDenied("EGRESS_DENIED") from None
            raise

        _verify_expected_engines(
            engines,
            expected_plans,
            allow_external_llm=self.allow_external_llm,
            has_local_llm=self._has_local_llm(),
        )
        results = _parse_cases(
            envelope["cases"],
            expected_hashes=self.expected_hashes,
            total_trials=run.total_trials,
            run_status=run.status,
            engines=engines,
            expected_plans=expected_plans,
        )

        schema_version = envelope["schema_version"]
        attestation: AttestationPayload | None = None
        observations: tuple[ObservationRecord, ...] = ()
        call_records: tuple[CallRecord, ...] = ()
        if schema_version == 2:
            attestation, observations, call_records = _parse_wire_v2(
                envelope, run, self.expected_hashes
            )
        return EvalReport(schema_version, run, results, attestation, observations, call_records)
