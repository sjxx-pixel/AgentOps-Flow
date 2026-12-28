"""Deterministic built-in EvalProvider + pure HTTP SUT & `$aof_assertions` helpers.

Control Plane contract (`AGENTS.md` §4):
- `DeterministicEvalProvider.validate_and_plan()` and `normalize_raw_output()` perform
  ONLY planning, validation, and output normalization inside FastAPI (zero SUT or
  subprocess execution).
- Pure deterministic helpers (`HttpSUTTarget`, `project_sut_request`,
  `score_deterministic_case`, `compute_full_dataset_sha256`,
  `compute_projected_inputs_sha256`) are extracted from the retired `protected_runner.py`
  for worker/test use.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
import hashlib
import ipaddress
import json
import threading
import time
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx

from app.adapters.git.remote import PinnedGitTransport
from app.adapters.protocols import (
    EngineExecutionPlan,
    EngineExecutionResult,
    EvalEngineSpec,
    EvalProviderId,
    NormalizedEngineCaseResult,
    NormalizedEngineOutput,
)
from app.core.attestation import (
    canonical_manifest_bytes,
    serialize_projected_inputs_jsonl,
)
from app.core.context import AccessContext
from app.core.eval_policy import (
    EvalIngestionError,
    canonical_single_engine_config_hash,
    validate_semver,
)
from app.core.security_guards import resolve_endpoint
from app.domains.evaluations.assertions import (
    evaluate_assertions,
    is_assertion_envelope,
    strict_json_equal,
)
from app.domains.evaluations.datasets import canonical_case_for_digest
from app.domains.evaluations.metric_registry import (
    SUPPORTED_METRICS_BY_ENGINE,
    validate_metric_ownership,
)
from app.schemas.projects import SutContract, path_segments

PINNED_DETERMINISTIC_VERSION = "1.0.0"
MAX_SUT_RESPONSE_BYTES = 4 * 1024 * 1024
_UNIT = Decimal("0.000001")
_ALLOWED_CONFIG_KEYS = frozenset({"sut_url", "timeout_seconds"})

# Preserve backward compatibility alias for callers referencing strict JSON equality.
json_strict_equal = strict_json_equal


def _six(value: Decimal) -> str:
    return format(value.quantize(_UNIT, rounding=ROUND_HALF_EVEN), "f")


def _coerce_sut_contract(
    sut_contract: SutContract | Mapping[str, Any] | None,
) -> SutContract | None:
    if sut_contract is None or isinstance(sut_contract, SutContract):
        return sut_contract
    return SutContract.model_validate(sut_contract)


def _resolve_path(doc: Any, segments: list[str | int]) -> tuple[bool, Any]:
    cur = doc
    for seg in segments:
        if isinstance(seg, str):
            if not isinstance(cur, Mapping) or seg not in cur:
                return False, None
            cur = cur[seg]
        elif isinstance(cur, list) and 0 <= seg < len(cur):
            cur = cur[seg]
        else:
            return False, None
    return True, cur


def _merge_missing_defaults(target: dict[str, Any], defaults: Mapping[str, Any]) -> None:
    for key, val in defaults.items():
        if key not in target:
            target[key] = json.loads(json.dumps(val))
        elif isinstance(target[key], dict) and isinstance(val, Mapping):
            _merge_missing_defaults(target[key], val)


def project_sut_request(
    projected_case: Mapping[str, Any],
    sut_contract: SutContract | None = None,
) -> dict[str, Any]:
    """Strictly project ONLY SUT-visible input fields across the untrusted boundary."""
    if sut_contract is None:
        return {
            "case_key": projected_case["case_key"],
            "input_json": projected_case["input_json"],
            "input_hash": projected_case["input_hash"],
        }
    raw_input = projected_case.get("input_json")
    if not isinstance(raw_input, Mapping):
        raise ValueError("SutContract mode requires projected_case['input_json'] to be a JSON object")
    payload: dict[str, Any] = json.loads(json.dumps(dict(raw_input)))
    if sut_contract.fixed_fields:
        _merge_missing_defaults(payload, sut_contract.fixed_fields)
    found, _ = _resolve_path(payload, path_segments(sut_contract.question_path))
    if not found:
        raise ValueError(
            f"Projected case input_json missing SutContract.question_path: {sut_contract.question_path}"
        )
    return payload


def compute_projected_inputs_sha256(cases: list[dict[str, Any]]) -> str:
    _, digest_hex = serialize_projected_inputs_jsonl(cases)
    return digest_hex


def compute_full_dataset_sha256(expected_cases: dict[str, dict[str, Any]]) -> str:
    ordered = [canonical_case_for_digest(expected_cases[k]) for k in sorted(expected_cases)]
    return hashlib.sha256(canonical_manifest_bytes(ordered)).hexdigest()


def _validate_and_pin_sut_url(base_url: str, *, allow_remote: bool) -> tuple[str, str]:
    parsed = urlsplit(base_url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("Invalid SUT endpoint URL")
    resolved_ip_str = resolve_endpoint(
        base_url, allow_operator_local=True, allow_benchmark_fakeip=False
    )
    resolved_ip = ipaddress.ip_address(resolved_ip_str)
    if not allow_remote and not (resolved_ip.is_loopback or resolved_ip.is_private):
        raise ValueError("Remote SUT endpoints require explicit allow_remote=True")
    return base_url.rstrip("/"), resolved_ip_str


@dataclass(frozen=True)
class SUTRawResponse:
    status_code: int | None
    raw_body: bytes
    parsed: dict[str, Any] | None
    error: str | None = None
    request_body: bytes | None = None


class SUTTarget(Protocol):
    def invoke(self, projected_case: dict[str, Any]) -> SUTRawResponse: ...


def _read_bounded_stream(
    resp: httpx.Response,
    deadline: float,
    request_body: bytes,
    cancelled: threading.Event,
) -> tuple[int, bytes] | SUTRawResponse:
    if cancelled.is_set() or time.monotonic() > deadline:
        return SUTRawResponse(None, b"", None, error="SUT_TIMEOUT", request_body=request_body)
    status_code = resp.status_code
    buf = bytearray()
    for chunk in resp.iter_bytes():
        if cancelled.is_set() or time.monotonic() > deadline:
            return SUTRawResponse(None, b"", None, error="SUT_TIMEOUT", request_body=request_body)
        if len(buf) + len(chunk) > MAX_SUT_RESPONSE_BYTES:
            return SUTRawResponse(
                status_code,
                bytes(buf[:1024]),
                None,
                error="SUT_RESPONSE_TOO_LARGE",
                request_body=request_body,
            )
        buf.extend(chunk)
    if cancelled.is_set() or time.monotonic() > deadline:
        return SUTRawResponse(None, b"", None, error="SUT_TIMEOUT", request_body=request_body)
    return status_code, bytes(buf)


def _decode_sut_json(raw: bytes) -> dict[str, Any] | None:
    try:
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {"actual_output": parsed}
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


class HttpSUTTarget:
    """Synchronous isolated HTTP SUT client with DNS pinning, SutContract support, and hard deadline."""

    def __init__(
        self,
        base_url: str,
        *,
        path: str | None = None,
        sut_contract: SutContract | Mapping[str, Any] | None = None,
        timeout_seconds: float = 30.0,
        allow_remote: bool = False,
        transport: httpx.BaseTransport | None = None,
    ):
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self.sut_contract = _coerce_sut_contract(sut_contract)
        self.base_url, self._pinned_ip = _validate_and_pin_sut_url(
            base_url, allow_remote=allow_remote
        )
        raw_path = (
            path
            if path is not None
            else (self.sut_contract.endpoint_path if self.sut_contract is not None else "/invoke")
        )
        self.path = raw_path if raw_path.startswith("/") else f"/{raw_path}"
        self.timeout_seconds = timeout_seconds
        self._transport = transport

    def _stream_response(
        self, url: str, body: bytes, deadline: float
    ) -> tuple[int, bytes] | SUTRawResponse:
        transport = (
            self._transport if self._transport is not None else PinnedGitTransport(self._pinned_ip)
        )
        client = httpx.Client(
            timeout=httpx.Timeout(self.timeout_seconds),
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        )
        result: list[tuple[int, bytes] | SUTRawResponse] = []
        done = threading.Event()
        cancelled = threading.Event()

        def _worker() -> None:
            outcome: tuple[int, bytes] | SUTRawResponse | None = None
            try:
                with client.stream(
                    "POST", url, content=body, headers={"Content-Type": "application/json"}
                ) as resp:
                    outcome = _read_bounded_stream(resp, deadline, body, cancelled)
            except (TimeoutError, httpx.TimeoutException):
                outcome = SUTRawResponse(None, b"", None, error="SUT_TIMEOUT", request_body=body)
            except httpx.HTTPError as exc:
                outcome = SUTRawResponse(
                    None, b"", None, error=f"SUT_HTTP_ERROR:{type(exc).__name__}", request_body=body
                )
            except OSError:
                err = (
                    "SUT_TIMEOUT"
                    if cancelled.is_set() or time.monotonic() >= deadline
                    else "SUT_HTTP_ERROR:OSError"
                )
                outcome = SUTRawResponse(None, b"", None, error=err, request_body=body)
            finally:
                try:
                    client.close()
                except (httpx.HTTPError, OSError):
                    pass
                if outcome is not None and not cancelled.is_set():
                    result.append(outcome)
                done.set()

        worker = threading.Thread(target=_worker, daemon=True)
        worker.start()
        if not done.wait(timeout=max(0.0, deadline - time.monotonic())) or time.monotonic() > deadline:
            cancelled.set()
            return SUTRawResponse(None, b"", None, error="SUT_TIMEOUT", request_body=body)
        return result[0] if result else SUTRawResponse(None, b"", None, error="SUT_TIMEOUT", request_body=body)

    def invoke(self, projected_case: dict[str, Any]) -> SUTRawResponse:
        body = canonical_manifest_bytes(project_sut_request(projected_case, self.sut_contract))
        deadline = time.monotonic() + self.timeout_seconds
        streamed = self._stream_response(f"{self.base_url}{self.path}", body, deadline)
        if isinstance(streamed, SUTRawResponse):
            return streamed
        status_code, raw = streamed
        parsed = _decode_sut_json(raw)
        if 200 <= status_code < 300:
            if parsed is None:
                return SUTRawResponse(status_code, raw, None, error="SUT_INVALID_JSON", request_body=body)
            return SUTRawResponse(status_code, raw, parsed, error=None, request_body=body)
        return SUTRawResponse(status_code, raw, parsed, error=f"SUT_HTTP_{status_code}", request_body=body)


def score_deterministic_case(
    obs: Mapping[str, Any],
    expected: Mapping[str, Any],
) -> tuple[str, dict[str, str | None], str | None]:
    """Pure deterministic case scoring: `$aof_assertions`, `ExactMatch`, `ToolSequenceMatch`, `SourceAttributionAccuracy`."""
    if obs.get("error"):
        return "ERROR", {"ExactMatch": None}, str(obs["error"])

    scores: dict[str, str | None] = {}
    failures: list[str] = []
    exp_out = expected.get("expected_output_json")
    if exp_out is not None:
        if is_assertion_envelope(exp_out):
            try:
                ares = evaluate_assertions(obs.get("actual_output"), exp_out)
            except ValueError as exc:
                return "ERROR", {**scores, "StructuredAssertionPass": None}, f"INVALID_ASSERTIONS:{exc}"
            scores["StructuredAssertionPass"] = "1.000000" if ares.passed else "0.000000"
            if not ares.passed:
                failures.append("STRUCTURED_ASSERTION_FAILED")
        else:
            matched = strict_json_equal(obs.get("actual_output"), exp_out)
            scores["ExactMatch"] = "1.000000" if matched else "0.000000"
            if not matched:
                failures.append("OUTPUT_MISMATCH")

    exp_tools = expected.get("expected_tools_json")
    if exp_tools is not None:
        act_tools = obs.get("actual_tools")
        if act_tools is None:
            return "ERROR", {**scores, "ToolSequenceMatch": None}, "MISSING_TOOL_OBSERVATION"
        seq_ok = len(act_tools) == len(exp_tools) and all(
            isinstance(a, Mapping)
            and isinstance(e, Mapping)
            and a.get("name") == e.get("name")
            and strict_json_equal(a.get("arguments") or {}, e.get("arguments") or {})
            for a, e in zip(act_tools, exp_tools, strict=True)
        )
        scores["ToolSequenceMatch"] = "1.000000" if seq_ok else "0.000000"
        if not seq_ok:
            failures.append("TOOL_SEQUENCE_OR_ARGUMENT_MISMATCH")

    exp_ctx = expected.get("expected_contexts_json")
    if exp_ctx is not None:
        act_ctx = obs.get("retrieved_contexts")
        if act_ctx is None:
            return "ERROR", {**scores, "SourceAttributionAccuracy": None}, "MISSING_CONTEXT_OBSERVATION"
        attr_ok = set(act_ctx) == set(exp_ctx)
        scores["SourceAttributionAccuracy"] = "1.000000" if attr_ok else "0.000000"
        if not attr_ok:
            failures.append("SOURCE_ATTRIBUTION_MISMATCH")

    if not scores:
        return "ERROR", {}, "NO_APPLICABLE_ASSERTIONS"
    if failures:
        return "FAIL", scores, "; ".join(failures)
    return "PASS", scores, None


def _parse_score(raw: Any, metric_name: str) -> Decimal | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Invalid boolean score for {metric_name}")
    try:
        dec = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Invalid score for {metric_name}") from None
    if not dec.is_finite() or dec < Decimal("0") or (dec > Decimal("1") and not metric_name.startswith("custom.")):
        raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Out-of-range score for {metric_name}")
    return dec.quantize(_UNIT, rounding=ROUND_HALF_EVEN)


class DeterministicEvalProvider:
    """Control Plane planner and normalizer for the built-in deterministic evaluation engine."""

    provider_id: EvalProviderId = "deterministic"
    pinned_version: str = PINNED_DETERMINISTIC_VERSION
    supported_metrics: frozenset[str] = SUPPORTED_METRICS_BY_ENGINE["deterministic"]
    requires_llm: bool = False

    def validate_and_plan(
        self,
        spec: EvalEngineSpec,
        *,
        allow_external_llm: bool,
        has_local_llm: bool,
    ) -> EngineExecutionPlan:
        del allow_external_llm, has_local_llm  # Strictly offline / zero-LLM engine.
        if spec.provider != self.provider_id:
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Expected provider '{self.provider_id}'")
        override = validate_semver(spec.version)
        if override is not None and override != self.pinned_version:
            raise EvalIngestionError(
                "ENGINE_VERSION_MISMATCH",
                f"Deterministic built-in engine is fixed at {self.pinned_version}, got {override}",
            )
        unknown_keys = set((spec.config or {}).keys()) - _ALLOWED_CONFIG_KEYS
        if unknown_keys:
            raise EvalIngestionError(
                "ENGINE_SCHEMA_MISMATCH",
                f"Unsupported deterministic config keys: {sorted(unknown_keys)}",
            )
        if "timeout_seconds" in (spec.config or {}):
            ts = spec.config["timeout_seconds"]
            if type(ts) is not int or not 1 <= ts <= 300:
                raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", "Invalid deterministic timeout_seconds")
        if "sut_url" in (spec.config or {}) and spec.config["sut_url"] is not None:
            parsed = urlsplit(str(spec.config["sut_url"]))
            if (
                parsed.scheme not in ("http", "https")
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
            ):
                raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", "Invalid deterministic sut_url")

        metrics = tuple(dict.fromkeys(spec.metrics))
        if metrics:
            validate_metric_ownership({self.provider_id: metrics})
        resolved = override or self.pinned_version
        cfg = dict(spec.config or {})
        return EngineExecutionPlan(
            provider=self.provider_id,
            requested_version=override,
            resolved_version=resolved,
            version_source="user_override" if override is not None else "pinned_default",
            metrics=metrics,
            requires_llm=False,
            config=cfg,
            config_sha256=canonical_single_engine_config_hash(
                self.provider_id, resolved, metrics, cfg
            ),
        )

    def normalize_raw_output(
        self,
        ctx: AccessContext,
        raw: bytes,
        *,
        expected_hashes: Mapping[str, str],
        expected_version: str | None,
    ) -> NormalizedEngineOutput:
        del ctx
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Invalid deterministic output JSON: {exc}") from None
        if not isinstance(payload, Mapping) or not isinstance(payload.get("cases"), list):
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", "Missing deterministic cases list")

        actual_version = str(payload.get("engine_version") or self.pinned_version)
        try:
            validate_semver(actual_version)
        except ValueError as exc:
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", str(exc)) from None
        if expected_version is not None and actual_version != expected_version:
            raise EvalIngestionError(
                "ENGINE_VERSION_MISMATCH",
                f"deterministic expected {expected_version}, got {actual_version}",
            )

        norm_cases: list[NormalizedEngineCaseResult] = []
        buckets: dict[str, list[Decimal]] = {}
        seen: set[str] = set()
        has_error = False
        for item in payload["cases"]:
            if not isinstance(item, Mapping) or not isinstance(item.get("case_key"), str):
                raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", "Malformed deterministic case row")
            key = item["case_key"]
            if key in seen or key not in expected_hashes:
                raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Unexpected case_key '{key}'")
            if "input_hash" in item and item["input_hash"] != expected_hashes[key]:
                raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Input hash mismatch for '{key}'")
            seen.add(key)
            raw_scores = item.get("metrics") or item.get("metric_scores_json") or {}
            if not isinstance(raw_scores, Mapping):
                raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Invalid scores map for '{key}'")
            scores: dict[str, Decimal | None] = {}
            for m_name, m_val in raw_scores.items():
                validate_metric_ownership({self.provider_id: [m_name]})
                parsed = _parse_score(m_val, m_name)
                scores[m_name] = parsed
                if parsed is not None:
                    buckets.setdefault(m_name, []).append(parsed)
            status = str(item.get("status") or "ERROR")
            if status not in ("PASS", "FAIL", "ERROR", "SKIPPED"):
                raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Invalid case status '{status}'")
            if status == "ERROR":
                has_error = True
            norm_cases.append(
                NormalizedEngineCaseResult(
                    case_key=key,
                    status=status,  # type: ignore[arg-type]
                    metric_scores=scores,
                    failure_reason=item.get("failure_reason"),
                    external_trace_id=item.get("external_trace_id"),
                )
            )

        if not has_error and seen != set(expected_hashes.keys()):
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", "Incomplete deterministic case coverage")
        run_metrics: dict[str, Decimal | None] = {
            k: (sum(v, Decimal("0")) / Decimal(len(v))).quantize(_UNIT, rounding=ROUND_HALF_EVEN)
            for k, v in buckets.items()
            if v
        }
        engine = EngineExecutionResult(
            provider=self.provider_id,
            version=actual_version,
            version_source="user_override" if expected_version is not None else "pinned_default",
            status="ERROR" if has_error else "COMPLETED",
            config_sha256=str(payload.get("config_sha256") or canonical_single_engine_config_hash(self.provider_id, actual_version, (), {})),
            failure_reason="DETERMINISTIC_CASE_ERROR" if has_error else None,
        )
        return NormalizedEngineOutput(engine=engine, cases=tuple(norm_cases), run_metrics=run_metrics)
