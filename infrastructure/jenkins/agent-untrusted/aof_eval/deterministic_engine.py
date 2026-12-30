"""Zero-LLM deterministic structured assertions and agent trajectory scoring."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Mapping

from .common import (
    PINNED_VERSIONS,
    _ASSERTION_KEY,
    evaluate_aof_assertions,
    sha256_canonical,
    six_decimal,
    strict_json_equal,
    validate_semver,
)
from .sse_stream import _normalize_sut_protocol_config
from .sut_client import _populate_sut_observations
from .sut_http_mapping import normalize_sut_http_config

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


def _match_tool_arguments_1to1(
    act_list: list[Mapping[str, Any]], exp_list: list[Mapping[str, Any]]
) -> Decimal:
    used_actual: set[int] = set()
    matched = 0
    for exp_call in exp_list:
        for idx, act_call in enumerate(act_list):
            if idx in used_actual:
                continue
            if act_call.get("name") == exp_call.get("name") and strict_json_equal(
                act_call.get("arguments") or {}, exp_call.get("arguments") or {}
            ):
                used_actual.add(idx)
                matched += 1
                break
    return Decimal(matched) / Decimal(len(exp_list))


def _evaluate_tool_trajectory(
    actual_tools: list[Any],
    expected_tools: list[Any] | None,
    trajectory_policy: Mapping[str, Any] | None = None,
) -> tuple[dict[str, str], dict[str, Any]]:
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
        allow_extra = policy.get("allow_extra_tools") is True
        if not exp_names and not act_names:
            sel_score = Decimal("1")
        elif not exp_names and allow_extra:
            sel_score = Decimal("1")
        elif not exp_names or not act_names:
            sel_score = Decimal("0")
        elif allow_extra:
            sel_score = Decimal(len(exp_names & act_names)) / Decimal(len(exp_names))
        else:
            sel_score = (Decimal("2") * Decimal(len(exp_names & act_names))) / Decimal(
                len(exp_names) + len(act_names)
            )
        metrics["ToolSelectionAccuracy"] = six_decimal(sel_score) or "0.000000"
        if exp_list:
            metrics["ToolArgumentAccuracy"] = (
                six_decimal(_match_tool_arguments_1to1(act_list, exp_list)) or "0.000000"
            )

    total_steps = len(act_list)
    default_max = max(len(exp_list) * 2, 10) if expected_tools is not None else 10
    raw_max = policy.get("max_steps")
    max_steps = int(raw_max) if type(raw_max) is int and raw_max >= 1 else default_max
    forbid_identical = policy.get("forbid_identical_retries", True) is not False

    identical_retries = sum(
        1
        for prev, curr in zip(act_list, act_list[1:], strict=False)
        if prev.get("name") == curr.get("name")
        and strict_json_equal(prev.get("arguments") or {}, curr.get("arguments") or {})
    )
    step_factor = Decimal("1") if total_steps <= max_steps else (Decimal(max_steps) / Decimal(total_steps))
    dup_factor = (
        Decimal(total_steps - identical_retries) / Decimal(total_steps)
        if forbid_identical and total_steps > 0
        else Decimal("1")
    )
    metrics["TrajectoryEfficiency"] = six_decimal(min(step_factor, dup_factor)) or "0.000000"

    error_indices = [idx for idx, call in enumerate(act_list) if _tool_call_has_error(call)]
    recovered = sum(
        1
        for idx in error_indices
        if str(act_list[idx].get("name") or "")
        and any(
            str(later.get("name") or "") == str(act_list[idx].get("name") or "")
            and not _tool_call_has_error(later)
            for later in act_list[idx + 1 :]
        )
    )
    unrecovered = len(error_indices) - recovered
    rec_rate = Decimal("1") if not error_indices else (Decimal(recovered) / Decimal(len(error_indices)))
    metrics["ToolRecoveryRate"] = six_decimal(rec_rate) or "0.000000"

    summary = {
        "total_steps": total_steps,
        "max_steps": max_steps,
        "identical_retries": identical_retries,
        "error_calls": len(error_indices),
        "recovered_errors": recovered,
        "unrecovered_errors": unrecovered,
        **metrics,
    }
    return metrics, summary


_BACKEND_DERIVED_METRICS = frozenset({"CriticalCasePassRate"})


def _check_deterministic_tools(
    exp_tools: Any,
    traj_policy: Mapping[str, Any] | None,
    act_tools: Any,
    *,
    explicit: bool,
    direct_requested: set[str],
    want_seq: bool,
    scores: dict[str, str | None],
    failures: list[str],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if act_tools is None:
        err_metric = "ToolSequenceMatch" if (exp_tools is not None and want_seq) else "TrajectoryEfficiency"
        return None, {
            "status": "ERROR",
            "metrics": {**scores, err_metric: None},
            "failure_reason": "MISSING_TOOL_OBSERVATION",
        }
    tool_scores, trajectory_meta = _evaluate_tool_trajectory(list(act_tools), exp_tools, traj_policy)
    for m_name, m_val in tool_scores.items():
        if (not explicit) or (m_name in direct_requested):
            scores[m_name] = m_val
    allow_extra = isinstance(traj_policy, Mapping) and traj_policy.get("allow_extra_tools") is True
    if exp_tools is not None:
        if want_seq and not allow_extra:
            if tool_scores.get("ToolSequenceMatch") == "0.000000":
                failures.append("TOOL_SEQUENCE_OR_ARGUMENT_MISMATCH")
        else:
            if tool_scores.get("ToolSelectionAccuracy") != "1.000000":
                failures.append("TOOL_SELECTION_MISMATCH")
            if exp_tools and tool_scores.get("ToolArgumentAccuracy") != "1.000000":
                failures.append("TOOL_ARGUMENT_MISMATCH")
    if isinstance(traj_policy, Mapping):
        if trajectory_meta["total_steps"] > trajectory_meta["max_steps"]:
            failures.append("TRAJECTORY_MAX_STEPS_EXCEEDED")
        if (
            traj_policy.get("forbid_identical_retries", True) is not False
            and trajectory_meta["identical_retries"] > 0
        ):
            failures.append("TRAJECTORY_IDENTICAL_RETRY_LOOP")
        if (
            traj_policy.get("require_error_recovery", True) is not False
            and trajectory_meta["unrecovered_errors"] > 0
        ):
            failures.append("TRAJECTORY_UNRECOVERED_TOOL_ERROR")
    return trajectory_meta, None


def _score_deterministic_observation(
    case: Mapping[str, Any],
    obs: Mapping[str, Any],
    *,
    requested_metrics: set[str] | None = None,
) -> dict[str, Any]:
    if obs.get("error"):
        return {"status": "ERROR", "metrics": {}, "failure_reason": str(obs["error"])}
    scores: dict[str, str | None] = {}
    failures: list[str] = []
    trajectory_meta: dict[str, Any] | None = None
    direct_requested = (set(requested_metrics) - _BACKEND_DERIVED_METRICS) if requested_metrics else set()
    explicit = bool(direct_requested)
    want_seq = (not explicit) or ("ToolSequenceMatch" in direct_requested)
    checked_any = False

    exp_out = case.get("expected_output_json")
    if exp_out is not None:
        checked_any = True
        if isinstance(exp_out, Mapping) and _ASSERTION_KEY in exp_out:
            try:
                passed, failed_preds = evaluate_aof_assertions(obs.get("actual_output"), exp_out)
            except ValueError as exc:
                return {
                    "status": "ERROR",
                    "metrics": {**scores, "StructuredAssertionPass": None},
                    "failure_reason": str(exc),
                }
            if (not explicit) or ("StructuredAssertionPass" in direct_requested):
                scores["StructuredAssertionPass"] = "1.000000" if passed else "0.000000"
            if not passed:
                failures.append("STRUCTURED_ASSERTION_FAILED:" + ",".join(failed_preds))
        else:
            matched = strict_json_equal(obs.get("actual_output"), exp_out)
            if (not explicit) or ("ExactMatch" in direct_requested):
                scores["ExactMatch"] = "1.000000" if matched else "0.000000"
            if not matched:
                failures.append("OUTPUT_MISMATCH")

    spec = case.get("case_verification_spec_json")
    traj_policy = spec.get("trajectory_policy") if isinstance(spec, Mapping) else None
    exp_tools = case.get("expected_tools_json")
    if exp_tools is not None or isinstance(traj_policy, Mapping):
        checked_any = True
        trajectory_meta, tool_error_result = _check_deterministic_tools(
            exp_tools,
            traj_policy if isinstance(traj_policy, Mapping) else None,
            obs.get("actual_tools"),
            explicit=explicit,
            direct_requested=direct_requested,
            want_seq=want_seq,
            scores=scores,
            failures=failures,
        )
        if tool_error_result is not None:
            return tool_error_result

    exp_ctx = case.get("expected_contexts_json")
    if exp_ctx is not None:
        checked_any = True
        act_ctx = obs.get("retrieved_contexts")
        if act_ctx is None:
            return {
                "status": "ERROR",
                "metrics": {**scores, "SourceAttributionAccuracy": None},
                "failure_reason": "MISSING_CONTEXT_OBSERVATION",
            }
        attr_ok = set(act_ctx) == set(exp_ctx)
        if (not explicit) or ("SourceAttributionAccuracy" in direct_requested):
            scores["SourceAttributionAccuracy"] = "1.000000" if attr_ok else "0.000000"
        if not attr_ok:
            failures.append("SOURCE_ATTRIBUTION_MISMATCH")

    if not checked_any and not scores:
        return {
            "status": "ERROR",
            "metrics": {},
            "failure_reason": "NO_APPLICABLE_ASSERTIONS",
        }

    result: dict[str, Any] = {
        "status": "FAIL" if failures else "PASS",
        "metrics": scores,
        "failure_reason": "; ".join(failures) or None,
    }
    if trajectory_meta is not None:
        result["_trajectory"] = trajectory_meta
    return result


def _run_deterministic_engine(
    plan: Mapping[str, Any],
    cases: list[dict[str, Any]],
    sut_observations: dict[str, dict[str, Any]],
    *,
    allow_external_llm: bool = False,
    pipeline_run_id: str = "",
    trial_index: int = 1,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    config = dict(plan.get("config") or {})
    sut_url = str(config["sut_url"]) if config.get("sut_url") else None
    timeout_s = float(config.get("timeout_seconds", 30.0))
    requested_metrics = {str(m) for m in (plan.get("metrics") or ()) if str(m).strip()} or None
    version = PINNED_VERSIONS["deterministic"]
    requested = validate_semver(plan.get("version"))
    if requested is not None and requested != version:
        block = {
            "provider": "deterministic",
            "version": version,
            "version_source": "user_override",
            "status": "ERROR",
            "config_sha256": plan.get("config_sha256") or sha256_canonical(plan),
            "failure_reason": f"ENGINE_VERSION_MISMATCH: expected {requested}, got {version}",
        }
        return block, {}
    try:
        sut_protocol, sut_sse = _normalize_sut_protocol_config(config)
        sut_http = normalize_sut_http_config(config, sut_protocol=sut_protocol)
    except ValueError as exc:
        block = {
            "provider": "deterministic",
            "version": version,
            "version_source": "user_override" if requested is not None else "pinned_default",
            "status": "ERROR",
            "config_sha256": plan.get("config_sha256") or sha256_canonical(plan),
            "failure_reason": f"ENGINE_SCHEMA_MISMATCH:{exc}",
        }
        return block, {}

    _populate_sut_observations(
        cases,
        sut_observations,
        sut_url=sut_url,
        timeout_s=timeout_s,
        allow_remote=allow_external_llm,
        pipeline_run_id=pipeline_run_id,
        trial_index=trial_index,
        sut_protocol=sut_protocol,
        sut_sse=sut_sse,
        sut_http=sut_http,
    )
    case_results: dict[str, dict[str, Any]] = {}
    has_error = False
    for case in cases:
        key = str(case["case_key"])
        obs = sut_observations[key]
        scored = _score_deterministic_observation(
            case, obs, requested_metrics=requested_metrics
        )
        if scored["status"] == "ERROR":
            has_error = True
        case_results[key] = scored

    block = {
        "provider": "deterministic",
        "version": version,
        "version_source": "user_override" if requested is not None else "pinned_default",
        "status": "ERROR" if has_error else "COMPLETED",
        "config_sha256": plan.get("config_sha256") or sha256_canonical(plan),
        "failure_reason": "DETERMINISTIC_CASE_ERROR" if has_error else None,
    }
    return block, case_results

