"""Single-turn and stateful multi-turn HTTP/SSE SUT invocation with SSRF IP pinning."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_EVEN
import json
import re
import socket
import time
from typing import Any, Mapping
import urllib.error
import urllib.request

from .common import (
    MAX_SUT_RESPONSE_BYTES,
    MAX_TURNS,
    UNIT,
    _MAX_EXACT_NUMERIC,
    _MAX_INT32,
    _NoRedirectHandler,
    _PinnedHTTPHandler,
    _PinnedHTTPSHandler,
    _configured_eval_concurrency,
    _extract_multiturn_plan,
    _extract_nonneg_decimal,
    _extract_usage_telemetry,
    _normalize_tool_calls,
    _truncate_text,
    _validate_sut_destination,
    six_decimal,
)
from .sse_stream import (
    _read_and_parse_sse_response,
    _read_bounded_body,
)
from .sut_http_mapping import (
    build_sut_request_payload,
    extract_mapped_json_response,
    resolve_sut_request_headers,
)

def _parse_json_sut_response(
    raw: bytes,
    resp_headers: Mapping[str, str],
    *,
    elapsed: Decimal,
    trace_hdr: str | None,
    sut_http: Mapping[str, Any] | None = None,
) -> tuple[Any, list[dict[str, Any]] | None, list[str] | None, str | None, str | None, Decimal, dict[str, Any]]:
    empty_tel = {
        "prompt_tokens": None,
        "completion_tokens": None,
        "total_tokens": None,
        "cost_usd": None,
        "ttft_ms": None,
    }
    try:
        decoded = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, None, None, None, "SUT_INVALID_JSON", elapsed, empty_tel
    actual, tools, contexts, trace_id, err, telemetry, server_sid = extract_mapped_json_response(
        decoded, resp_headers, sut_http, trace_hdr=trace_hdr
    )
    if err:
        return None, None, None, None, err, elapsed, empty_tel
    if server_sid is not None:
        telemetry = {**telemetry, "server_session_id": server_sid}
    return actual, tools, contexts, trace_id, None, elapsed, telemetry


def _invoke_http_sut(
    url: str,
    payload: Mapping[str, Any] | list[Any],
    *,
    timeout_seconds: float = 30.0,
    allow_remote: bool = False,
    sut_protocol: str = "auto",
    sut_sse: Mapping[str, Any] | None = None,
    sut_http: Mapping[str, Any] | None = None,
) -> tuple[Any, list[dict[str, Any]] | None, list[str] | None, str | None, str | None, Decimal, dict[str, Any]]:
    """Call validated, IP-pinned HTTP/SSE SUT endpoint and capture output, tools, contexts, trace_id, error, latency, telemetry."""
    empty_tel = {
        "prompt_tokens": None,
        "completion_tokens": None,
        "total_tokens": None,
        "cost_usd": None,
        "ttft_ms": None,
    }
    pinned_ip = _validate_sut_destination(url, allow_remote=allow_remote)
    req_headers, auth_err = resolve_sut_request_headers(sut_http, sut_protocol=sut_protocol)
    if auth_err or req_headers is None:
        return None, None, None, None, auth_err or "SUT_MISSING_AUTH_ENV", Decimal("0"), empty_tel
    method = str((sut_http or {}).get("method") or "POST")
    body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers=req_headers,
        method=method,
    )
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirectHandler(),
        _PinnedHTTPHandler(pinned_ip),
        _PinnedHTTPSHandler(pinned_ip),
    )
    started = time.perf_counter()
    deadline = started + max(0.05, float(timeout_seconds))
    try:
        with opener.open(req, timeout=max(0.05, float(timeout_seconds))) as resp:
            resp_headers = dict(resp.headers.items()) if resp.headers else {}
            trace_hdr = resp.headers.get("X-AOF-Trace-Id") or resp.headers.get("X-Trace-Id")
            status_code = getattr(resp, "status", 200)
            if not 200 <= status_code < 300:
                elapsed = Decimal(str((time.perf_counter() - started) * 1000.0))
                return None, None, None, None, f"SUT_HTTP_{status_code}", elapsed, empty_tel
            content_type = (resp.headers.get("Content-Type") or "") if resp.headers else ""
            media_type = content_type.split(";", 1)[0].strip().lower()
            use_sse = sut_protocol == "sse" or (
                sut_protocol == "auto" and media_type == "text/event-stream"
            )
            if use_sse:
                if sut_protocol == "sse" and media_type not in ("", "text/event-stream", "text/plain"):
                    elapsed = Decimal(str((time.perf_counter() - started) * 1000.0))
                    return None, None, None, None, "SUT_INVALID_SSE", elapsed, empty_tel
                return _read_and_parse_sse_response(
                    resp,
                    resp_headers,
                    started=started,
                    deadline=deadline,
                    sse_cfg=sut_sse or {},
                    strict_sse=(sut_protocol == "sse"),
                    trace_hdr=trace_hdr,
                )
            raw, read_err = _read_bounded_body(
                resp, deadline=deadline, max_bytes=MAX_SUT_RESPONSE_BYTES
            )
    except urllib.error.HTTPError as exc:
        elapsed = Decimal(str((time.perf_counter() - started) * 1000.0))
        return None, None, None, None, f"SUT_HTTP_{exc.code}", elapsed, empty_tel
    except (TimeoutError, socket.timeout):
        elapsed = Decimal(str((time.perf_counter() - started) * 1000.0))
        return None, None, None, None, "SUT_TIMEOUT", elapsed, empty_tel
    except urllib.error.URLError as exc:
        elapsed = Decimal(str((time.perf_counter() - started) * 1000.0))
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            return None, None, None, None, "SUT_TIMEOUT", elapsed, empty_tel
        return None, None, None, None, f"SUT_ERROR:{type(exc).__name__}", elapsed, empty_tel
    except Exception as exc:
        elapsed = Decimal(str((time.perf_counter() - started) * 1000.0))
        return None, None, None, None, f"SUT_ERROR:{type(exc).__name__}", elapsed, empty_tel
    elapsed = Decimal(str((time.perf_counter() - started) * 1000.0))
    if read_err or raw is None:
        return None, None, None, None, read_err or "SUT_ERROR:EmptyRead", elapsed, empty_tel
    return _parse_json_sut_response(
        raw, resp_headers, elapsed=elapsed, trace_hdr=trace_hdr, sut_http=sut_http
    )


def _scoped_session_id(case_key: str, *, pipeline_run_id: str = "", trial_index: int = 1) -> str:
    run_tag = re.sub(r"[^A-Za-z0-9_-]", "", str(pipeline_run_id or ""))[:12] or "local"
    return f"aof-{run_tag}-t{trial_index}-{case_key}"


def _invoke_multiturn_sut(
    url: str,
    case_key: str,
    input_json: Mapping[str, Any],
    *,
    timeout_seconds: float = 30.0,
    allow_remote: bool = False,
    pipeline_run_id: str = "",
    trial_index: int = 1,
    sut_protocol: str = "auto",
    sut_sse: Mapping[str, Any] | None = None,
    sut_http: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute a stateful multi-turn conversation against the HTTP/SSE SUT and collect per-turn transcript & usage."""
    mt_plan = _extract_multiturn_plan(input_json)
    assert mt_plan is not None
    init_history, user_turns, base_fields = mt_plan
    session_id = _scoped_session_id(
        case_key, pipeline_run_id=pipeline_run_id, trial_index=trial_index
    )
    session_field = str(
        (sut_http or {}).get("session_id_field")
        or (sut_sse or {}).get("session_id_field")
        or "session_id"
    )
    server_session_id = ""
    if len(user_turns) > MAX_TURNS:
        return {
            "actual_output": None,
            "actual_tools": None,
            "retrieved_contexts": None,
            "external_trace_id": None,
            "error": "SUT_MAX_TURNS_EXCEEDED",
            "latency_ms": None,
            "ttft_ms": None,
            "prompt_tokens": None,
            "completion_tokens": None,
            "total_tokens": None,
            "cost_usd": None,
            "turn_transcript": [],
            "initial_history": list(init_history),
            "session_id": session_id,
        }

    history: list[dict[str, Any]] = list(init_history)
    transcript: list[dict[str, Any]] = []
    all_tools: list[dict[str, Any]] = []
    turns_with_tools = 0
    all_contexts: list[str] = []
    saw_contexts = False
    trace_id: str | None = None
    total_latency = Decimal("0")
    ttft_vals: list[Decimal] = []
    prompt_vals: list[int] = []
    completion_vals: list[int] = []
    total_tok_vals: list[int] = []
    cost_vals: list[Decimal] = []
    final_output: Any = None

    for idx, turn_data in enumerate(user_turns, 1):
        user_msg = (
            turn_data.get("content")
            or turn_data.get("message")
            or turn_data.get("question")
            or turn_data.get("input")
            or json.dumps(turn_data, ensure_ascii=False)
        )
        default_turn_payload = {
            **base_fields,
            **turn_data,
            session_field: server_session_id or session_id,
            "turn_index": idx,
            "history": list(history),
            "messages": [*history, {"role": "user", "content": user_msg}],
        }
        req_payload = build_sut_request_payload(
            {**base_fields, **turn_data},
            sut_http=sut_http,
            sut_sse=sut_sse,
            case_key=case_key,
            session_id=session_id,
            server_session_id=server_session_id,
            turn_index=idx,
            history=history,
            prompt_override=str(user_msg),
            multiturn_default_payload=default_turn_payload,
        )
        try:
            actual, tools, contexts, t_trace, err, elapsed, tel = _invoke_http_sut(
                url,
                req_payload,
                timeout_seconds=timeout_seconds,
                allow_remote=allow_remote,
                sut_protocol=sut_protocol,
                sut_sse=sut_sse,
                sut_http=sut_http,
            )
        except ValueError as exc:
            return {
                "actual_output": None,
                "actual_tools": None,
                "retrieved_contexts": None,
                "external_trace_id": None,
                "error": f"DISALLOWED_SUT_DESTINATION:{exc}",
                "latency_ms": None,
                "ttft_ms": None,
                "prompt_tokens": None,
                "completion_tokens": None,
                "total_tokens": None,
                "cost_usd": None,
                "turn_transcript": transcript,
                "initial_history": list(init_history),
                "session_id": session_id,
            }
        total_latency += elapsed
        if isinstance(tel.get("server_session_id"), str) and tel["server_session_id"]:
            server_session_id = tel["server_session_id"]
        if tel.get("ttft_ms") is not None:
            ttft_vals.append(tel["ttft_ms"])
        if t_trace and trace_id is None:
            trace_id = t_trace
        if tools is not None:
            turns_with_tools += 1
            all_tools.extend(tools)
        if contexts is not None:
            saw_contexts = True
            all_contexts.extend(str(c) for c in contexts)
        if tel["prompt_tokens"] is not None:
            prompt_vals.append(tel["prompt_tokens"])
        if tel["completion_tokens"] is not None:
            completion_vals.append(tel["completion_tokens"])
        if tel["total_tokens"] is not None:
            total_tok_vals.append(tel["total_tokens"])
        if tel["cost_usd"] is not None:
            cost_vals.append(tel["cost_usd"])

        turn_entry: dict[str, Any] = {
            "turn_index": idx,
            "user_input": _truncate_text(user_msg),
            "assistant_output": _truncate_text(actual) if actual is not None else None,
            "latency_ms": six_decimal(elapsed),
            "prompt_tokens": tel["prompt_tokens"],
            "completion_tokens": tel["completion_tokens"],
            "cost_usd": six_decimal(tel["cost_usd"]),
            "tool_count": len(tools) if tools is not None else None,
            "error": err,
        }
        if tel.get("ttft_ms") is not None:
            turn_entry["ttft_ms"] = six_decimal(tel["ttft_ms"])
        transcript.append(turn_entry)
        if err:
            return {
                "actual_output": final_output,
                "actual_tools": None,
                "retrieved_contexts": all_contexts if saw_contexts else None,
                "external_trace_id": trace_id,
                "error": f"TURN_{idx}_{err}",
                "latency_ms": six_decimal(total_latency),
                "ttft_ms": None,
                "prompt_tokens": None,
                "completion_tokens": None,
                "total_tokens": None,
                "cost_usd": None,
                "turn_transcript": transcript,
                "initial_history": list(init_history),
                "session_id": session_id,
            }
        final_output = actual
        assistant_text = (
            actual if isinstance(actual, str) else json.dumps(actual, ensure_ascii=False)
        )
        history.append({"role": "user", "content": user_msg})
        history.append({"role": "assistant", "content": assistant_text})

    turn_count = len(user_turns)
    prompt_sum = sum(prompt_vals) if len(prompt_vals) == turn_count else None
    completion_sum = sum(completion_vals) if len(completion_vals) == turn_count else None
    total_tok_sum = sum(total_tok_vals) if len(total_tok_vals) == turn_count else None
    cost_sum = (
        sum(cost_vals, Decimal("0")).quantize(UNIT, rounding=ROUND_HALF_EVEN)
        if len(cost_vals) == turn_count
        else None
    )
    mean_ttft = (
        six_decimal(sum(ttft_vals, Decimal("0")) / Decimal(turn_count))
        if len(ttft_vals) == turn_count
        else None
    )
    if prompt_sum is not None and prompt_sum > _MAX_INT32:
        prompt_sum = None
    if completion_sum is not None and completion_sum > _MAX_INT32:
        completion_sum = None
    if total_tok_sum is not None and total_tok_sum > _MAX_INT32:
        total_tok_sum = None
    if cost_sum is not None and cost_sum > _MAX_EXACT_NUMERIC:
        cost_sum = None
    return {
        "actual_output": final_output,
        "actual_tools": all_tools if turns_with_tools == turn_count else None,
        "retrieved_contexts": all_contexts if saw_contexts else None,
        "external_trace_id": trace_id,
        "error": None,
        "latency_ms": six_decimal(total_latency),
        "ttft_ms": mean_ttft,
        "prompt_tokens": prompt_sum,
        "completion_tokens": completion_sum,
        "total_tokens": total_tok_sum,
        "cost_usd": cost_sum,
        "turn_transcript": transcript,
        "initial_history": list(init_history),
        "session_id": session_id,
    }



def _ensure_sut_observation(
    case: Mapping[str, Any],
    sut_observations: dict[str, dict[str, Any]],
    *,
    sut_url: str | None,
    timeout_s: float,
    allow_remote: bool = False,
    pipeline_run_id: str = "",
    trial_index: int = 1,
    sut_protocol: str = "auto",
    sut_sse: Mapping[str, Any] | None = None,
    sut_http: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    key = str(case["case_key"])
    obs = sut_observations.get(key)
    if obs is not None:
        return obs
    if sut_url:
        if _extract_multiturn_plan(case.get("input_json")) is not None:
            obs = _invoke_multiturn_sut(
                sut_url,
                key,
                case["input_json"],
                timeout_seconds=timeout_s,
                allow_remote=allow_remote,
                pipeline_run_id=pipeline_run_id,
                trial_index=trial_index,
                sut_protocol=sut_protocol,
                sut_sse=sut_sse,
                sut_http=sut_http,
            )
        else:
            scoped_sid = _scoped_session_id(
                key, pipeline_run_id=pipeline_run_id, trial_index=trial_index
            )
            single_payload = build_sut_request_payload(
                case["input_json"],
                sut_http=sut_http,
                sut_sse=sut_sse,
                case_key=key,
                session_id=scoped_sid,
            )
            try:
                actual, tools, contexts, trace_id, err, latency, tel = _invoke_http_sut(
                    sut_url,
                    single_payload,
                    timeout_seconds=timeout_s,
                    allow_remote=allow_remote,
                    sut_protocol=sut_protocol,
                    sut_sse=sut_sse,
                    sut_http=sut_http,
                )
            except ValueError as exc:
                actual, tools, contexts, trace_id = None, None, None, None
                err = f"DISALLOWED_SUT_DESTINATION:{exc}"
                latency = None
                tel = {
                    "prompt_tokens": None,
                    "completion_tokens": None,
                    "total_tokens": None,
                    "cost_usd": None,
                    "ttft_ms": None,
                }
            obs = {
                "actual_output": actual,
                "actual_tools": tools,
                "retrieved_contexts": contexts,
                "external_trace_id": trace_id,
                "error": err,
                "latency_ms": six_decimal(latency),
                "ttft_ms": six_decimal(tel.get("ttft_ms")),
                "prompt_tokens": tel["prompt_tokens"],
                "completion_tokens": tel["completion_tokens"],
                "total_tokens": tel["total_tokens"],
                "cost_usd": tel["cost_usd"],
                "turn_transcript": None,
                "initial_history": None,
            }
    elif "actual_output" in case:
        tel = _extract_usage_telemetry(case)
        raw_transcript = case.get("turn_transcript") or case.get("actual_turns")
        norm_tools, tool_err = _normalize_tool_calls(case.get("actual_tools"))
        obs = {
            "actual_output": case.get("actual_output"),
            "actual_tools": norm_tools,
            "retrieved_contexts": case.get("retrieved_contexts"),
            "external_trace_id": case.get("external_trace_id"),
            "error": tool_err,
            "latency_ms": six_decimal(_extract_nonneg_decimal(case.get("latency_ms"))),
            "prompt_tokens": tel["prompt_tokens"],
            "completion_tokens": tel["completion_tokens"],
            "total_tokens": tel["total_tokens"],
            "cost_usd": tel["cost_usd"],
            "turn_transcript": raw_transcript if isinstance(raw_transcript, list) else None,
            "initial_history": (
                case["input_json"].get("history")
                if isinstance(case.get("input_json"), Mapping)
                and isinstance(case["input_json"].get("history"), list)
                else None
            ),
        }
    else:
        obs = {
            "actual_output": None,
            "actual_tools": None,
            "retrieved_contexts": None,
            "external_trace_id": None,
            "error": "MISSING_SUT_OR_ACTUAL_OUTPUT",
            "latency_ms": None,
            "prompt_tokens": None,
            "completion_tokens": None,
            "total_tokens": None,
            "cost_usd": None,
            "turn_transcript": None,
            "initial_history": None,
        }
    sut_observations[key] = obs
    return obs


def _populate_sut_observations(
    cases: list[dict[str, Any]],
    sut_observations: dict[str, dict[str, Any]],
    *,
    sut_url: str | None,
    timeout_s: float,
    allow_remote: bool = False,
    pipeline_run_id: str = "",
    trial_index: int = 1,
    sut_protocol: str = "auto",
    sut_sse: Mapping[str, Any] | None = None,
    sut_http: Mapping[str, Any] | None = None,
) -> None:
    missing = [c for c in cases if str(c["case_key"]) not in sut_observations]
    if not missing:
        return
    workers = _configured_eval_concurrency() if sut_url else 1
    if workers <= 1 or len(missing) <= 1:
        for case in missing:
            _ensure_sut_observation(
                case,
                sut_observations,
                sut_url=sut_url,
                timeout_s=timeout_s,
                allow_remote=allow_remote,
                pipeline_run_id=pipeline_run_id,
                trial_index=trial_index,
                sut_protocol=sut_protocol,
                sut_sse=sut_sse,
                sut_http=sut_http,
            )
        return
    from concurrent.futures import ThreadPoolExecutor

    def _fetch_one(case_item: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        local_store: dict[str, dict[str, Any]] = {}
        obs = _ensure_sut_observation(
            case_item,
            local_store,
            sut_url=sut_url,
            timeout_s=timeout_s,
            allow_remote=allow_remote,
            pipeline_run_id=pipeline_run_id,
            trial_index=trial_index,
            sut_protocol=sut_protocol,
            sut_sse=sut_sse,
            sut_http=sut_http,
        )
        return str(case_item["case_key"]), obs

    with ThreadPoolExecutor(max_workers=min(workers, len(missing))) as pool:
        for key, obs in pool.map(_fetch_one, missing):
            sut_observations[key] = obs

