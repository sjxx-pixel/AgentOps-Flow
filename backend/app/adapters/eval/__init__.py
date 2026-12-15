"""Strict, bounded imports of unified JSON and NDJSON evaluator output (Wire v1 and v2)."""
from datetime import datetime
import json
from decimal import Decimal
from typing import Annotated, BinaryIO, Literal
from uuid import UUID

from pydantic import Field, JsonValue, StrictInt, StringConstraints, field_validator, model_validator
from app.adapters.protocols import (
    AttestationPayload,
    CallRecord,
    CaseResult,
    EvalBinding,
    EvalReport,
    ObservationRecord,
    RunResult,
)
from app.core.attestation import manifest_digest
from app.core.context import AccessContext
from app.core.eval_policy import EgressDenied as EgressDenied, resolve_profiles
from app.schemas.governance import Input
from .deepeval import normalize_deepeval_output as normalize_deepeval_output

LIMIT = 32 * 1024**2
Quantity = Annotated[str, StringConstraints(pattern=r"^(0|[1-9][0-9]{0,5})(\.[0-9]{1,6})?$")]
Hash = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
Count = Annotated[StrictInt, Field(ge=0, le=2147483647)]
Name = Annotated[str, Field(min_length=1, max_length=80)]


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate key")
    return result


def decode(raw):
    def reject(_):
        raise ValueError("Invalid number")
    def parse(value):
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


def lines(values):
    values = iter(values)
    run = next(values, None)
    if not isinstance(run, dict) or run.keys() != {"type","schema_version","run"} or run["type"] != "run":
        raise ValueError("Invalid run line")
    cases: list[dict] = []
    for entry in values:
        if not isinstance(entry, dict) or entry.keys() != {"type","case"} or entry["type"] != "case" or len(cases) >= 10000:
            raise ValueError("Invalid case line")
        cases.append(entry["case"])
    return dict(schema_version=run["schema_version"], run=run["run"], cases=cases)


class Sampling(Input):
    version: Annotated[StrictInt, Field(ge=1, le=1)]
    aggregation_policy: Literal["strict-v1"]
    total_trials: Annotated[StrictInt, Field(ge=1, le=5)]
    eval_concurrency: Annotated[StrictInt, Field(ge=1, le=16)]


class Trial(Input):
    trial_index: Annotated[StrictInt, Field(ge=1, le=5)]
    status: Literal["PASS", "FAIL", "ERROR", "SKIPPED"]
    metric_scores_json: dict[str, Quantity | None]
    failure_reason: str | None
    judge_v2: dict | None = None
    authorized_sources: dict[str, str] | None = None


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
    status: Literal["COMPLETED","ERROR"]
    failure_reason: str | None

    @model_validator(mode="after")
    def validate_run(self):
        if not 1 <= self.trial_index <= self.total_trials or self.status == "ERROR" and not self.failure_reason:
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
    status: Literal["PASS","FAIL","ERROR","SKIPPED"]
    actual_output_artifact_id: UUID | None
    metric_scores_json: dict[str, Quantity | None]
    actual_tools_json: list[ToolCall] | None
    latency_ms: Quantity | None
    tokens: Count | None
    cost_usd: Quantity | None
    failure_reason: str | None
    evidence_json: dict | None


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


def quantities(data, metrics, fields):
    if data[metrics] is not None:
        scores = {k: Decimal(v) if v is not None else None for k,v in data[metrics].items()}
        if any(v is not None and v > 1 and not k.startswith("custom.") for k,v in scores.items()):
            raise ValueError("Metric outside accepted range")
        data[metrics] = scores
    for key in fields:
        if data[key] is not None:
            data[key] = Decimal(data[key])
    return data


def validate_binary(scores):
    if any(scores.get(k) not in (None, 0, 1) for k in ("ExactMatch", "SafetyPass", "ToolSequenceMatch")):
        raise ValueError("Invalid binary metric")


def _validate_confidence(value: object) -> None:
    if value is None or isinstance(value, bool):
        raise ValueError("Invalid aof_judge_v2 confidence")
    try:
        dec = Decimal(str(value))
    except Exception:
        raise ValueError("Invalid aof_judge_v2 confidence") from None
    if not dec.is_finite() or dec < Decimal("0") or dec > Decimal("1"):
        raise ValueError("Invalid aof_judge_v2 confidence")


def _validate_judge_v2_payload(
    judge_v2: object, authorized_sources: object, *, require_confidence: bool = False
) -> None:
    """Validate canonical bounded Judge v2 and authorized source shapes on every import (F16, P2R-10)."""
    if authorized_sources is not None:
        if not isinstance(authorized_sources, dict) or len(authorized_sources) > 500:
            raise ValueError("Invalid aof_authorized_sources")
        if any(
            not isinstance(k, str) or not isinstance(v, str)
            for k, v in authorized_sources.items()
        ):
            raise ValueError("Invalid aof_authorized_sources entry")
    if judge_v2 is None:
        return
    if not isinstance(judge_v2, dict):
        raise ValueError("Invalid aof_judge_v2 payload")
    verdict = judge_v2.get("verdict")
    if verdict not in ("PASS", "FAIL", "UNKNOWN", "ERROR"):
        raise ValueError("Invalid aof_judge_v2 verdict")
    if "confidence" in judge_v2:
        if verdict != "ERROR" or judge_v2["confidence"] is not None:
            _validate_confidence(judge_v2["confidence"])
    elif require_confidence and verdict != "ERROR":
        raise ValueError("Missing aof_judge_v2 confidence")
    claims = judge_v2.get("claims")
    if claims is not None:
        if not isinstance(claims, list) or len(claims) > 500:
            raise ValueError("Invalid aof_judge_v2 claims")
        for claim in claims:
            if not isinstance(claim, dict):
                raise ValueError("Invalid aof_judge_v2 claim entry")
            citations = claim.get("citations")
            if citations is not None:
                if not isinstance(citations, list) or len(citations) > 200:
                    raise ValueError("Invalid aof_judge_v2 citations")
                if any(not isinstance(c, dict) for c in citations):
                    raise ValueError("Invalid aof_judge_v2 citation entry")


_JUDGE_RANK = {"ERROR": 0, "FAIL": 1, "UNKNOWN": 2, "PASS": 3}


def validate_samples(case, count, *, require_confidence: bool = False):
    evidence = case["evidence_json"] or {}
    top_jv2 = evidence.get("aof_judge_v2")
    _validate_judge_v2_payload(
        top_jv2,
        evidence.get("aof_authorized_sources"),
        require_confidence=require_confidence,
    )
    if count == 1 and "aof_trials" not in evidence:
        validate_binary(case["metric_scores_json"])
        return
    samples = evidence.get("aof_trials")
    if not isinstance(samples, list) or len(samples) != count:
        raise ValueError("Missing trial evidence")
    statuses = set()
    trial_judge_verdicts: list[str] = []
    for index, raw in enumerate(samples, 1):
        trial = Trial.model_validate(raw)
        if trial.trial_index != index or (trial.status != "PASS" and not trial.failure_reason):
            raise ValueError("Invalid trial evidence")
        _validate_judge_v2_payload(
            trial.judge_v2,
            trial.authorized_sources,
            require_confidence=require_confidence,
        )
        if isinstance(trial.judge_v2, dict):
            trial_judge_verdicts.append(str(trial.judge_v2["verdict"]))
        scores = quantities(trial.model_dump(), "metric_scores_json", ())["metric_scores_json"]
        validate_binary(scores)
        statuses.add(trial.status)
    status = "ERROR" if "ERROR" in statuses else "PASS" if statuses == {"PASS"} else "FAIL"
    if count == 1 and (scores != case["metric_scores_json"] or statuses != {case["status"]}):
        raise ValueError("Inconsistent single trial")
    if count > 1 and case["status"] != status:
        raise ValueError("Inconsistent trial status")
    # P2R-05: Reject contradictory top-level vs nested trial Judge assessments bidirectionally.
    if isinstance(top_jv2, dict) and trial_judge_verdicts:
        top_rank = _JUDGE_RANK[str(top_jv2["verdict"])]
        worst_trial_rank = min(_JUDGE_RANK[v] for v in trial_judge_verdicts)
        if count == 1 and top_jv2.get("verdict") != trial_judge_verdicts[0]:
            raise ValueError("Contradictory single-trial Judge assessment")
        if top_rank != worst_trial_rank:
            raise ValueError("Contradictory top-level and trial Judge assessment")


class UnifiedJsonEvalAdapter:
    def __init__(self, expected_hashes: dict[str,str], allow_external_llm: bool, profiles=None):
        self.profiles = profiles
        self.expected_hashes = expected_hashes
        self.allow_external_llm = allow_external_llm

    def import_report(self, ctx: AccessContext, source: BinaryIO, binding: EvalBinding) -> EvalReport:
        envelope = decode(source.read(LIMIT + 1))
        data = RunWire.model_validate(envelope["run"]).model_dump(mode="json")
        run = RunResult(**quantities(data, "metrics_json", ("p50_latency_ms","p95_latency_ms","estimated_cost_usd")))
        if EvalBinding(run.pipeline_run_id, run.dataset_version_id, run.trial_index) != binding:
            raise ValueError("Report binding mismatch")
        config = run.model_config_json or {}
        try:
            resolve_profiles(config, self.profiles or {}, self.allow_external_llm)
        except ValueError:
            if self.profiles is None and not self.allow_external_llm:
                raise EgressDenied("EGRESS_DENIED") from None
            raise
        seen = set()
        results = []
        schema_version = envelope["schema_version"]
        for item in envelope["cases"]:
            case = CaseWire.model_validate(item).model_dump(mode="json")
            key = case["case_key"]
            if key in seen or self.expected_hashes.get(key) != case["input_hash"]:
                raise ValueError("Unexpected case identity")
            if case["status"] != "PASS" and not case["failure_reason"]:
                raise ValueError("Missing case reason")
            seen.add(key)
            case = quantities(case,"metric_scores_json",("latency_ms","cost_usd"))
            validate_samples(case, run.total_trials, require_confidence=(schema_version == 2))
            results.append(CaseResult(**case))
        if run.status == "COMPLETED" and seen != self.expected_hashes.keys():
            raise ValueError("Incomplete case coverage")
        if run.status == "COMPLETED" and any(c.status == "ERROR" for c in results):
            raise ValueError("Completed report contains case ERROR")
        attestation: AttestationPayload | None = None
        observations: tuple[ObservationRecord, ...] = ()
        call_records: tuple[CallRecord, ...] = ()
        if schema_version == 2:
            att_raw = AttestationWire.model_validate(envelope["attestation"]).model_dump(
                mode="json"
            )
            payload_doc: dict[str, object] = {
                "schema_version": 2,
                "run": envelope["run"],
                "cases": envelope["cases"],
            }
            if "call_records" in envelope:
                payload_doc["call_records"] = envelope["call_records"]
            expected_payload_sha = manifest_digest(payload_doc)
            if att_raw["report_payload_sha256"] != expected_payload_sha:
                raise ValueError("Attestation report payload digest mismatch")
            expected_obs_sha = manifest_digest(envelope["observations"])
            if att_raw["observations_sha256"] != expected_obs_sha:
                raise ValueError("Attestation observations digest mismatch")
            parsed_calls: list[CallRecord] = []
            for raw_call in envelope.get("call_records", ()):
                c_data = CallRecordWire.model_validate(raw_call).model_dump(mode="json")
                if c_data["case_key"] is not None and c_data["case_key"] not in self.expected_hashes:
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
                        latency_ms=(
                            Decimal(c_data["latency_ms"])
                            if c_data["latency_ms"] is not None
                            else None
                        ),
                        prompt_tokens=c_data["prompt_tokens"],
                        completion_tokens=c_data["completion_tokens"],
                        cost_usd=(
                            Decimal(c_data["cost_usd"])
                            if c_data["cost_usd"] is not None
                            else None
                        ),
                        request_sha256=c_data["request_sha256"],
                        response_sha256=c_data["response_sha256"],
                        error_code=c_data["error_code"],
                    )
                )
            call_records = tuple(parsed_calls)
            obs_records: list[ObservationRecord] = []
            seen_obs: set[tuple[str, int]] = set()
            for raw_obs in envelope["observations"]:
                obs = ObservationWire.model_validate(raw_obs).model_dump(mode="json")
                obs_key = (obs["case_key"], obs["trial_index"])
                if obs_key in seen_obs:
                    raise ValueError("Duplicate observation record")
                if self.expected_hashes.get(obs["case_key"]) != obs["input_hash"]:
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
                        actual_tools=(
                            tuple(obs["actual_tools"])
                            if obs["actual_tools"] is not None
                            else None
                        ),
                        retrieved_contexts=(
                            tuple(obs["retrieved_contexts"])
                            if obs["retrieved_contexts"] is not None
                            else None
                        ),
                        error=obs["error"],
                    )
                )
            if run.status == "COMPLETED":
                expected_pairs = {
                    (ck, t)
                    for ck in self.expected_hashes
                    for t in range(1, run.total_trials + 1)
                }
                if seen_obs != expected_pairs:
                    raise ValueError("Incomplete observation coverage")
            attestation = AttestationPayload(**att_raw)
            observations = tuple(obs_records)
        return EvalReport(
            schema_version, run, tuple(results), attestation, observations, call_records
        )


class DeepEvalAdapter(UnifiedJsonEvalAdapter):
    normalize_deepeval_output = staticmethod(normalize_deepeval_output)
