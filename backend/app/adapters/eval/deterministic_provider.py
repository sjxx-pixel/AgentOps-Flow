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
    EgressDenied,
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

from .sut_protocol import SUT_PROTOCOL_CONFIG_KEYS, validate_sut_protocol_config

PINNED_DETERMINISTIC_VERSION = "1.0.0"
MAX_SUT_RESPONSE_BYTES = 4 * 1024 * 1024
_UNIT = Decimal("0.000001")
_ALLOWED_CONFIG_KEYS = frozenset({"sut_url", "timeout_seconds"}) | SUT_PROTOCOL_CONFIG_KEYS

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


def _tool_call_has_error(call: Mapping[str, Any]) -> bool:
    if call.get("error"):
        return True
    res = call.get("result")
    if isinstance(res, Mapping):
        if res.get("error") or res.get("ok") is False or res.get("success") is False:
            return True
        if str(res.get("status") or "").lower() in ("error", "failed", "timeout"):
            return True
    return False


def _compute_tool_selection_score(
    exp_names: set[str], act_names: set[str], *, allow_extra: bool
) -> Decimal:
    if not exp_names and (not act_names or allow_extra):
        return Decimal("1")
    if not exp_names or not act_names:
        return Decimal("0")
    inter = Decimal(len(exp_names & act_names))
    if allow_extra:
        return inter / Decimal(len(exp_names))
    return (Decimal("2") * inter) / Decimal(len(exp_names) + len(act_names))


def evaluate_tool_trajectory(
    actual_tools: list[Any],
    expected_tools: list[Any] | None,
    trajectory_policy: Mapping[str, Any] | None = None,
) -> tuple[dict[str, str], dict[str, Any]]:
    """Compute deterministic flexible tool & trajectory metrics (zero LLM)."""
    policy = trajectory_policy if isinstance(trajectory_policy, Mapping) else {}
    act_list = [t for t in actual_tools if isinstance(t, Mapping)]
    exp_list = [t for t in (expected_tools or ()) if isinstance(t, Mapping)]

    metrics: dict[str, str] = {}
    if expected_tools is not None:
        seq_ok = len(actual_tools) == len(expected_tools) and all(
            isinstance(a, Mapping)
            and isinstance(e, Mapping)
            and a.get("name") == e.get("name")
            and strict_json_equal(a.get("arguments") or {}, e.get("arguments") or {})
            for a, e in zip(actual_tools, expected_tools, strict=True)
        )
        metrics["ToolSequenceMatch"] = "1.000000" if seq_ok else "0.000000"

        exp_names = {str(e.get("name") or "") for e in exp_list if e.get("name")}
        act_names = {str(a.get("name") or "") for a in act_list if a.get("name")}
        sel_score = _compute_tool_selection_score(
            exp_names, act_names, allow_extra=(policy.get("allow_extra_tools") is True)
        )
        metrics["ToolSelectionAccuracy"] = _six(sel_score)

        if exp_list:
            matched_args = 0
            used_actual: set[int] = set()
            for exp_call in exp_list:
                e_name = exp_call.get("name")
                e_args = exp_call.get("arguments") or {}
                for idx, act_call in enumerate(act_list):
                    if idx in used_actual:
                        continue
                    if act_call.get("name") == e_name and strict_json_equal(
                        act_call.get("arguments") or {}, e_args
                    ):
                        used_actual.add(idx)
                        matched_args += 1
                        break
            metrics["ToolArgumentAccuracy"] = _six(Decimal(matched_args) / Decimal(len(exp_list)))

    # Trajectory efficiency & correlated tool error recovery
    total_steps = len(act_list)
    default_max = max(len(exp_list) * 2, 10) if expected_tools is not None else 10
    raw_max = policy.get("max_steps")
    max_steps = int(raw_max) if type(raw_max) is int and raw_max >= 1 else default_max
    forbid_identical = policy.get("forbid_identical_retries") is not False

    identical_retries = 0
    for prev, curr in zip(act_list, act_list[1:], strict=False):
        if prev.get("name") == curr.get("name") and strict_json_equal(
            prev.get("arguments") or {}, curr.get("arguments") or {}
        ):
            identical_retries += 1

    step_factor = (
        Decimal("1")
        if total_steps <= max_steps
        else (Decimal(max_steps) / Decimal(total_steps))
    )
    if forbid_identical and total_steps > 0:
        dup_factor = Decimal(total_steps - identical_retries) / Decimal(total_steps)
    else:
        dup_factor = Decimal("1")
    efficiency = min(step_factor, dup_factor)
    metrics["TrajectoryEfficiency"] = _six(efficiency)

    error_indices = [idx for idx, call in enumerate(act_list) if _tool_call_has_error(call)]
    recovered = 0
    for idx in error_indices:
        failed_name = act_list[idx].get("name")
        if any(
            later.get("name") == failed_name and not _tool_call_has_error(later)
            for later in act_list[idx + 1 :]
        ):
            recovered += 1
    unrecovered = len(error_indices) - recovered
    recovery_rate = (
        Decimal("1")
        if not error_indices
        else (Decimal(recovered) / Decimal(len(error_indices)))
    )
    metrics["ToolRecoveryRate"] = _six(recovery_rate)

    summary = {
        "total_steps": total_steps,
        "max_steps": max_steps,
        "identical_retries": identical_retries,
        "error_calls": len(error_indices),
        "recovered_errors": recovered,
        "unrecovered_errors": unrecovered,
    }
    return metrics, summary


def _score_tools_and_trajectory(
    obs: Mapping[str, Any],
    expected: Mapping[str, Any],
    scores: dict[str, str | None],
    failures: list[str],
) -> tuple[str, dict[str, str | None], str] | None:
    spec = expected.get("case_verification_spec_json")
    traj_policy = spec.get("trajectory_policy") if isinstance(spec, Mapping) else None
    exp_tools = expected.get("expected_tools_json")
    if exp_tools is None and not isinstance(traj_policy, Mapping):
        return None
    act_tools = obs.get("actual_tools")
    if act_tools is None:
        err_metric = "ToolSequenceMatch" if exp_tools is not None else "TrajectoryEfficiency"
        return "ERROR", {**scores, err_metric: None}, "MISSING_TOOL_OBSERVATION"
    if not isinstance(act_tools, list) or any(not isinstance(item, Mapping) for item in act_tools):
        err_metric = "ToolSequenceMatch" if exp_tools is not None else "TrajectoryEfficiency"
        return "ERROR", {**scores, err_metric: None}, "INVALID_TOOL_OBSERVATION"
    tool_scores, traj_meta = evaluate_tool_trajectory(list(act_tools), exp_tools, traj_policy)
    scores.update(tool_scores)
    allow_extra = isinstance(traj_policy, Mapping) and traj_policy.get("allow_extra_tools") is True
    if exp_tools is not None:
        if allow_extra:
            if tool_scores.get("ToolSelectionAccuracy") != "1.000000":
                failures.append("TOOL_SELECTION_MISMATCH")
            if exp_tools and tool_scores.get("ToolArgumentAccuracy") != "1.000000":
                failures.append("TOOL_ARGUMENT_MISMATCH")
        elif tool_scores.get("ToolSequenceMatch") == "0.000000":
            failures.append("TOOL_SEQUENCE_OR_ARGUMENT_MISMATCH")
    if isinstance(traj_policy, Mapping):
        if traj_meta["total_steps"] > traj_meta["max_steps"]:
            failures.append("TRAJECTORY_MAX_STEPS_EXCEEDED")
        if traj_policy.get("forbid_identical_retries") is not False and traj_meta["identical_retries"] > 0:
            failures.append("TRAJECTORY_IDENTICAL_RETRY_LOOP")
        if traj_policy.get("require_error_recovery") is not False and traj_meta["unrecovered_errors"] > 0:
            failures.append("TRAJECTORY_UNRECOVERED_TOOL_ERROR")
    return None


def score_deterministic_case(
    obs: Mapping[str, Any],
    expected: Mapping[str, Any],
) -> tuple[str, dict[str, str | None], str | None]:
    """Pure deterministic case scoring: `$aof_assertions`, `ExactMatch`, tool/trajectory metrics, `SourceAttributionAccuracy`."""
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

    tool_err = _score_tools_and_trajectory(obs, expected, scores, failures)
    if tool_err is not None:
        return tool_err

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
        del has_local_llm  # Strictly offline / zero-LLM engine.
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
            try:
                _validate_and_pin_sut_url(
                    str(spec.config["sut_url"]), allow_remote=allow_external_llm
                )
            except ValueError as exc:
                if "allow_remote" in str(exc):
                    raise EgressDenied("Remote deterministic sut_url requires allow_external_llm=True") from None
                raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Invalid deterministic sut_url: {exc}") from None
        validate_sut_protocol_config(spec.config or {}, provider=self.provider_id)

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
