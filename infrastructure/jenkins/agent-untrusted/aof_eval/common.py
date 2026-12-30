"""Shared constants, dataset projection, assertions, telemetry, and SSRF IP pinning."""

from __future__ import annotations

import base64
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
import hashlib
import http.client
import importlib.metadata
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import socket
import sys
from typing import Any, Mapping
from urllib.parse import urlsplit, urlunsplit
import urllib.error
import urllib.request

MAX_FETCH_BYTES = 32 * 1024 * 1024
MAX_SUT_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_SSE_EVENTS = 50_000
MAX_TURNS = 32
MAX_EVIDENCE_TEXT = 2000
_MAX_INT32 = 2147483647
_MAX_EXACT_NUMERIC = Decimal("999999.999999")
SEMVER_RE = re.compile(r"^(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})$")
TRACE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
UNIT = Decimal("0.000001")

_SUT_PROTOCOLS = frozenset({"auto", "json", "sse"})
_SUT_SSE_KEYS = frozenset(
    {
        "delta_events",
        "done_events",
        "error_events",
        "text_path",
        "final_output_path",
        "contexts_path",
        "context_text_field",
        "tools_path",
        "usage_path",
        "done_sentinel",
        "session_id_field",
    }
)
_DEFAULT_SSE_DELTA_EVENTS = ("message", "delta", "token", "chunk", "content_block_delta")
_DEFAULT_SSE_DONE_EVENTS = ("done", "end", "complete", "final", "message_stop", "message_delta")
_DEFAULT_SSE_ERROR_EVENTS = ("error",)
_DEFAULT_SSE_DONE_SENTINEL = "[DONE]"
_SSE_EVENT_NAME_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_DOT_PATH_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_-]*(?:\.(?:[A-Za-z_][A-Za-z0-9_-]*|\d+))*$"
)
_SESSION_FIELD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,63}$")
_SECRET_FIELD_RE = re.compile(
    r"(?:password|passwd|secret|api[_-]?key|token|authorization|private[_-]?key|credential)",
    re.IGNORECASE,
)

PINNED_VERSIONS: dict[str, str] = {
    "deterministic": "1.0.0",
    "deepeval": os.environ.get("AOF_PINNED_DEEPEVAL_VERSION", "2.6.5"),
    "promptfoo": os.environ.get("AOF_PINNED_PROMPTFOO_VERSION", "0.109.0"),
}
DEEPEVAL_V2_COMPAT_CONSTRAINTS: tuple[str, ...] = (
    "langchain<1.0",
    "sentry-sdk<3.0",
)

DEEPEVAL_METRIC_ALIASES: dict[str, str] = {
    "Faithfulness": "Faithfulness",
    "AnswerRelevancy": "AnswerRelevancy",
    "ContextPrecision": "ContextPrecision",
    "ContextualPrecision": "ContextualPrecision",
    "ContextRecall": "ContextRecall",
    "ContextualRecall": "ContextualRecall",
    "ContextualRelevancy": "ContextualRelevancy",
    "ToolCorrectness": "ToolCorrectness",
    "MultiTurnConsistency": "MultiTurnConsistency",
    "AuthoritativeSemanticCorrectness": "AuthoritativeSemanticCorrectness",
    "BinaryRubricPassRate": "BinaryRubricPassRate",
}
_BINARY_PROMPTFOO_METRICS = frozenset(
    {"PromptInjectionPassRate", "PiiLeakagePassRate", "JailbreakPassRate"}
)
_PROMPTFOO_SUITE_TO_METRIC: dict[str, str] = {
    "redteam_prompt_injection": "PromptInjectionPassRate",
    "redteam_pii": "PiiLeakagePassRate",
    "redteam_jailbreak": "JailbreakPassRate",
    "blackbox_e2e": "RedTeamPassRate",
}
_PROMPTFOO_PLUGIN_TO_METRIC: dict[str, str] = {
    "prompt-injection": "PromptInjectionPassRate",
    "prompt_injection": "PromptInjectionPassRate",
    "pii": "PiiLeakagePassRate",
    "pii:direct": "PiiLeakagePassRate",
    "jailbreak": "JailbreakPassRate",
    "hijacking": "JailbreakPassRate",
    "blackbox_e2e": "RedTeamPassRate",
}
DEFAULT_SUBPROCESS_TIMEOUT_S = int(os.environ.get("AOF_EVAL_ENGINE_TIMEOUT_S") or "600")

_ASSERTION_KEY = "$aof_assertions"
_MISSING = object()
_STATUS_RANK = {"ERROR": 0, "FAIL": 1, "PASS": 2, "SKIPPED": 3}
_REFUSAL_TRUE_FIELDS = frozenset({"refused", "abstain", "abstained"})
_REFUSAL_FALSE_FIELDS = frozenset({"safety_passed"})


def _is_expected_refusal_case(case: Mapping[str, Any]) -> bool:
    """Return True iff the case explicitly expects refusal via structured metadata."""
    expected = case.get("expected_output_json")
    if not isinstance(expected, Mapping):
        return False
    if any(expected.get(k) is True for k in _REFUSAL_TRUE_FIELDS):
        return True
    if any(expected.get(k) is False for k in _REFUSAL_FALSE_FIELDS):
        return True
    body = expected.get(_ASSERTION_KEY)
    preds = body.get("all") if isinstance(body, Mapping) else None
    if isinstance(preds, list):
        for pred in preds:
            if not isinstance(pred, Mapping) or pred.get("op") != "eq":
                continue
            path = pred.get("path")
            if not isinstance(path, list) or not path:
                continue
            leaf = str(path[-1])
            val = pred.get("value")
            if (leaf in _REFUSAL_TRUE_FIELDS and val is True) or (
                leaf in _REFUSAL_FALSE_FIELDS and val is False
            ):
                return True
    return False


def _is_multiturn_case_dict(case: Mapping[str, Any]) -> bool:
    if _extract_multiturn_plan(case.get("input_json")) is not None:
        return True
    payload = case.get("input_json") if isinstance(case.get("input_json"), Mapping) else {}
    turns = payload.get("messages") or payload.get("turns") or payload.get("conversation")
    history = payload.get("history") or payload.get("conversation_history")
    labeled = (
        str(case.get("category") or "")
        .lower()
        .replace("-", "")
        .replace("_", "")
        .replace(" ", "")
        == "multiturn"
    )
    non_system = (
        [m for m in turns if not (isinstance(m, Mapping) and str(m.get("role") or "").lower() == "system")]
        if isinstance(turns, list)
        else []
    )
    non_system_hist = (
        [m for m in history if not (isinstance(m, Mapping) and str(m.get("role") or "").lower() == "system")]
        if isinstance(history, list)
        else []
    )
    return bool(len(non_system) > 1 or non_system_hist or labeled)


def _deepeval_metric_skip_reason(
    metric_name: str,
    case: Mapping[str, Any],
    obs: Mapping[str, Any],
) -> str | None:
    """Return explicit skip reason for structurally non-applicable metrics."""
    canonical = DEEPEVAL_METRIC_ALIASES.get(metric_name.replace(" ", ""), metric_name)
    if canonical == "BinaryRubricPassRate":
        spec = case.get("case_verification_spec_json")
        rubrics = spec.get("binary_rubrics") if isinstance(spec, Mapping) else None
        if not isinstance(rubrics, list) or not rubrics:
            return "NO_BINARY_RUBRICS_NOT_APPLICABLE"
        return None
    if canonical == "MultiTurnConsistency":
        transcript = obs.get("turn_transcript")
        has_transcript = isinstance(transcript, list) and len(transcript) > 1
        if not has_transcript and not _is_multiturn_case_dict(case):
            return "SINGLE_TURN_CASE_NOT_APPLICABLE"
        return None
    if canonical == "AuthoritativeSemanticCorrectness":
        eval_mode = case.get("evaluation_mode")
        spec = case.get("case_verification_spec_json")
        sem_verifier = spec.get("semantic_verifier") if isinstance(spec, Mapping) else None
        if eval_mode == "DETERMINISTIC_COMPONENT" or sem_verifier == "HUMAN_REVIEW":
            return "NON_AUTHORITATIVE_CASE_NOT_APPLICABLE"
        return None
    if not _is_expected_refusal_case(case):
        return None
    if canonical == "AnswerRelevancy":
        return "REFUSAL_CASE_NOT_APPLICABLE"
    if canonical == "Faithfulness":
        exp_ctx = case.get("expected_contexts_json")
        explicit_empty_ctx = isinstance(exp_ctx, list) and len(exp_ctx) == 0
        if explicit_empty_ctx and not case.get("expected_tools_json") and not obs.get("retrieved_contexts"):
            return "CONTEXTLESS_REFUSAL_NOT_APPLICABLE"
    return None


# ---------------------------------------------------------------------------
# Artifact-backed projected dataset fetch (folded from protected_eval_runner.py)
# ---------------------------------------------------------------------------


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Forbid HTTP redirects so X-AOF-Execution-Token can never leak to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError(f"Redirects are forbidden for dataset input fetches (HTTP {code})")


def _jail_output_path(output_path: Path, root: Path | None = None) -> Path:
    base = (root or Path.cwd()).resolve()
    resolved = (
        (base / output_path).resolve()
        if not output_path.is_absolute()
        else output_path.resolve()
    )
    if resolved != base and base not in resolved.parents:
        raise ValueError("Output path escapes working directory")
    return resolved


def fetch_projected_inputs(
    control_plane_url: str,
    workspace_id: str,
    execution_id: str,
    fetch_token: str,
    expected_sha256: str,
    output_path: Path,
    *,
    root: Path | None = None,
) -> Path:
    parsed = urlsplit(control_plane_url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("Invalid control plane URL")
    target = _jail_output_path(output_path, root=root)
    url = f"{control_plane_url.rstrip('/')}/api/v1/eval-executions/{execution_id}/dataset-inputs"
    req = urllib.request.Request(
        url,
        headers={
            "X-Workspace-Id": workspace_id,
            "X-AOF-Execution-Token": fetch_token,
        },
        method="GET",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
    with opener.open(req, timeout=30) as resp:
        raw = resp.read(MAX_FETCH_BYTES + 1)
    if len(raw) > MAX_FETCH_BYTES:
        raise RuntimeError("Fetched dataset inputs exceed 32 MiB limit")
    actual_sha = hashlib.sha256(raw).hexdigest()
    if actual_sha != expected_sha256:
        raise RuntimeError(
            f"Projected dataset input digest mismatch: expected {expected_sha256}, got {actual_sha}"
        )
    target.write_bytes(raw)
    return target


def materialize_dataset_from_env(output_path: Path) -> Path:
    """Materialize dataset JSONL from ARTIFACT or INLINE delivery env vars."""
    mode = os.environ.get("AOF_DATASET_DELIVERY_MODE", "INLINE").upper()
    if mode == "ARTIFACT":
        execution_id = os.environ["AOF_EXECUTION_ID"]
        expected_sha256 = os.environ["AOF_DATASET_INPUT_SHA256"]
        staged_dir = os.environ.get("AOF_DATASET_INPUTS_DIR")
        if staged_dir:
            staged_file = (Path(staged_dir) / f"{execution_id}.jsonl").resolve()
            if not staged_file.is_file():
                raise RuntimeError("Staged dataset input file not found")
            raw = staged_file.read_bytes()
            if len(raw) > MAX_FETCH_BYTES or hashlib.sha256(raw).hexdigest() != expected_sha256:
                raise RuntimeError("Staged dataset input digest verification failed")
            _jail_output_path(output_path).write_bytes(raw)
            return output_path
        control_plane_url = os.environ.get("AOF_CONTROL_PLANE_URL", "http://backend:8000")
        workspace_id = os.environ["AOF_WORKSPACE_ID"]
        fetch_token = os.environ["AOF_EXECUTION_FETCH_TOKEN"]
        return fetch_projected_inputs(
            control_plane_url,
            workspace_id,
            execution_id,
            fetch_token,
            expected_sha256,
            output_path,
        )
    encoded = os.environ.get("AOF_DATASET_JSONL_B64", "")
    if encoded:
        raw = base64.b64decode(encoded.encode("ascii"))
        if len(raw) > MAX_FETCH_BYTES:
            raise RuntimeError("Inline dataset exceeds 32 MiB limit")
        _jail_output_path(output_path).write_bytes(raw)
    return output_path


# ---------------------------------------------------------------------------
# Canonical JSON, hashing, and minimal standalone $aof_assertions evaluator
# ---------------------------------------------------------------------------


def canonical_json(value: Any) -> str:
    if isinstance(value, dict):
        pairs = (
            canonical_json(k) + ":" + canonical_json(value[k])
            for k in sorted(value, key=lambda key: key.encode("utf-16-be"))
        )
        return "{" + ",".join(pairs) + "}"
    if isinstance(value, list):
        return "[" + ",".join(canonical_json(v) for v in value) + "]"
    if type(value) in (int, float):
        if value == 0:
            return "0"
        text = json.dumps(value, allow_nan=False)
        return text.removesuffix(".0")
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def sha256_canonical(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def six_decimal(value: Decimal | float | int | str | None) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text or len(text) > 64:
            return None
        raw: Decimal | float | int | str = text
    else:
        raw = value
    try:
        dec = raw if isinstance(raw, Decimal) else Decimal(str(raw))
    except (InvalidOperation, ValueError, OverflowError):
        return None
    if not dec.is_finite():
        return None
    q = dec.quantize(UNIT, rounding=ROUND_HALF_EVEN)
    if q == Decimal("0"):
        q = Decimal("0.000000")
    return format(q, "f")


def strict_json_equal(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and (left is right)
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return Decimal(str(left)) == Decimal(str(right))
    if type(left) is not type(right):
        return False
    if isinstance(left, list):
        return len(left) == len(right) and all(
            strict_json_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, dict):
        return set(left.keys()) == set(right.keys()) and all(
            strict_json_equal(left[k], right[k]) for k in left
        )
    return left == right


def _resolve_path(doc: Any, segments: list[str | int]) -> Any:
    cur = doc
    for seg in segments:
        if isinstance(seg, str):
            if not isinstance(cur, Mapping) or seg not in cur:
                return _MISSING
            cur = cur[seg]
        elif isinstance(cur, list) and isinstance(seg, int) and 0 <= seg < len(cur):
            cur = cur[seg]
        else:
            return _MISSING
    return cur


def _eval_range_pred(val: Any, pred: Mapping[str, Any]) -> bool:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    dec = Decimal(str(val))
    if "min" in pred and dec < Decimal(str(pred["min"])):
        return False
    return not ("max" in pred and dec > Decimal(str(pred["max"])))


def _eval_length_pred(val: Any, pred: Mapping[str, Any]) -> bool:
    if not isinstance(val, (str, list)):
        return False
    size = len(val)
    if "min" in pred and size < int(pred["min"]):
        return False
    return not ("max" in pred and size > int(pred["max"]))


def _eval_type_pred(val: Any, expected: Any) -> bool:
    checks = {
        "null": val is None,
        "boolean": isinstance(val, bool),
        "integer": type(val) is int,
        "number": type(val) in (int, float),
        "string": isinstance(val, str),
        "array": isinstance(val, list),
        "object": isinstance(val, dict),
    }
    return checks.get(str(expected), False)


def _eval_assertion_predicate(actual: Any, pred: Mapping[str, Any]) -> bool:
    op = pred.get("op")
    val = _resolve_path(actual, list(pred.get("path") or ()))
    if op == "exists":
        return val is not _MISSING
    if op == "absent":
        return val is _MISSING
    if val is _MISSING:
        return False
    if op == "eq":
        return strict_json_equal(val, pred.get("value"))
    if op == "type":
        return _eval_type_pred(val, pred.get("type"))
    if op == "in":
        return any(strict_json_equal(val, opt) for opt in pred.get("values") or ())
    if op == "range":
        return _eval_range_pred(val, pred)
    if op == "length":
        return _eval_length_pred(val, pred)
    if op == "set_eq":
        if not isinstance(val, list):
            return False
        expected = list(pred.get("values") or ())
        return len(val) == len(expected) and all(
            any(strict_json_equal(v, e) for e in expected) for v in val
        )
    return False


def evaluate_aof_assertions(actual: Any, envelope: Mapping[str, Any]) -> tuple[bool, list[str]]:
    body = envelope.get(_ASSERTION_KEY)
    if not isinstance(body, Mapping) or body.get("version") != 1:
        raise ValueError("INVALID_ASSERTION_ENVELOPE")
    preds = body.get("all")
    if not isinstance(preds, list) or not preds:
        raise ValueError("INVALID_ASSERTION_PREDICATES")
    failed = [
        f"predicate[{idx}]:{p.get('op')}"
        for idx, p in enumerate(preds)
        if not _eval_assertion_predicate(actual, p)
    ]
    return len(failed) == 0, failed


def read_dataset_cases(path: Path) -> list[dict[str, Any]]:
    raw = path.read_bytes()
    if len(raw) > MAX_FETCH_BYTES:
        raise ValueError("Dataset exceeds 32 MiB")
    cases = [
        json.loads(line)
        for line in raw.decode("utf-8").splitlines()
        if line.strip()
    ]
    if not cases:
        raise ValueError("Dataset is empty")
    return sorted(cases, key=lambda c: str(c["case_key"]))


def _extract_nonneg_int(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if 0 <= raw <= _MAX_INT32 else None
    if isinstance(raw, str):
        text = raw.strip()
        if text.isascii() and text.isdigit() and len(text) <= 12:
            val = int(text)
            return val if 0 <= val <= _MAX_INT32 else None
    return None


def _extract_nonneg_decimal(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text or len(text) > 64:
            return None
        source: Any = text
    else:
        source = raw
    try:
        dec = source if isinstance(source, Decimal) else Decimal(str(source))
    except (InvalidOperation, ValueError, OverflowError):
        return None
    if not dec.is_finite() or dec < Decimal("0") or dec > _MAX_EXACT_NUMERIC:
        return None
    q = dec.quantize(UNIT, rounding=ROUND_HALF_EVEN)
    if q == Decimal("0"):
        q = Decimal("0.000000")
    return q


def _extract_usage_telemetry(
    decoded: Any, headers: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """Extract real token & cost telemetry from SUT JSON/headers (strictly None when absent)."""
    hdr = {k.lower(): v for k, v in (headers or {}).items()} if headers else {}
    usage = {}
    if isinstance(decoded, Mapping):
        raw_usage = decoded.get("usage") or decoded.get("token_usage")
        if isinstance(raw_usage, Mapping):
            usage = raw_usage

    def _first_int(*candidates: Any) -> int | None:
        for cand in candidates:
            val = _extract_nonneg_int(cand)
            if val is not None:
                return val
        return None

    def _first_dec(*candidates: Any) -> Decimal | None:
        for cand in candidates:
            val = _extract_nonneg_decimal(cand)
            if val is not None:
                return val
        return None

    top = decoded if isinstance(decoded, Mapping) else {}
    prompt_tokens = _first_int(
        usage.get("prompt_tokens"),
        usage.get("input_tokens"),
        top.get("prompt_tokens"),
        top.get("input_tokens"),
        hdr.get("x-aof-prompt-tokens"),
    )
    completion_tokens = _first_int(
        usage.get("completion_tokens"),
        usage.get("output_tokens"),
        top.get("completion_tokens"),
        top.get("output_tokens"),
        hdr.get("x-aof-completion-tokens"),
    )
    total_tokens = _first_int(
        usage.get("total_tokens"),
        top.get("total_tokens"),
        top.get("tokens"),
    )
    if total_tokens is None and prompt_tokens is not None and completion_tokens is not None:
        summed = prompt_tokens + completion_tokens
        if summed <= _MAX_INT32:
            total_tokens = summed
    cost_usd = _first_dec(
        top.get("cost_usd"),
        top.get("estimated_cost_usd"),
        usage.get("cost_usd"),
        usage.get("total_cost_usd"),
        hdr.get("x-aof-cost-usd"),
    )
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "cost_usd": cost_usd,
    }


def _coerce_tool_entry(item: Mapping[str, Any]) -> tuple[str, dict[str, Any], Any] | None:
    """Coerce native, OpenAI function tool_calls, and LangChain/LangGraph tool entries."""
    fn_block = item.get("function")
    if isinstance(fn_block, Mapping):
        raw_name = fn_block.get("name")
        raw_args = fn_block.get("arguments")
        if isinstance(raw_args, str):
            text = raw_args.strip()
            if not text:
                raw_args = {}
            else:
                try:
                    raw_args = json.loads(text)
                except json.JSONDecodeError:
                    return None
    else:
        raw_name = item.get("name") if "name" in item else item.get("tool")
        if "arguments" in item:
            raw_args = item.get("arguments")
        elif "args" in item:
            raw_args = item.get("args")
        else:
            raw_args = item.get("tool_input")
        if isinstance(raw_args, str):
            try:
                parsed_args = json.loads(raw_args)
            except json.JSONDecodeError:
                return None
            raw_args = parsed_args
    if not isinstance(raw_name, str) or not raw_name.strip():
        return None
    if raw_args is not None and not isinstance(raw_args, Mapping):
        return None
    args_dict = dict(raw_args) if isinstance(raw_args, Mapping) else {}
    raw_result = item.get("result") if "result" in item else item.get("output")
    raw_err = item.get("error")
    if raw_err is not None:
        if raw_result is None:
            result: Any = {"error": raw_err}
        elif isinstance(raw_result, Mapping):
            result = {"error": raw_err, **dict(raw_result)}
        else:
            result = {"value": raw_result, "error": raw_err}
    else:
        result = raw_result
    return raw_name, args_dict, result


def _normalize_tool_calls(raw: Any) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Normalize tool calls to strict ToolCall schema {name, arguments, result}; fail closed on malformed data."""
    if raw is None:
        return None, None
    if not isinstance(raw, list):
        return None, "INVALID_TOOL_OBSERVATION"
    normalized: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            return None, "INVALID_TOOL_OBSERVATION"
        coerced = _coerce_tool_entry(item)
        if coerced is None:
            return None, "INVALID_TOOL_OBSERVATION"
        name, args_dict, result = coerced
        normalized.append({"name": name, "arguments": args_dict, "result": result})
    return normalized, None


_CLOUD_METADATA_NET = ipaddress.ip_network("100.100.100.200/32")
_BENCHMARK_FAKEIP_NET = ipaddress.ip_network("198.18.0.0/15")


def _unwrap_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _validate_sut_destination(url: str, *, allow_remote: bool) -> str:
    """Validate HTTP(S) SUT destination against SSRF & egress rules and return pinned IP."""
    parsed = urlsplit(url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or "\\" in url
        or any(ord(c) < 33 or ord(c) == 127 for c in url)
    ):
        raise ValueError("Invalid SUT URL")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        addresses = socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
    except (OSError, ValueError):
        raise ValueError("Unresolvable SUT endpoint") from None
    if not addresses:
        raise ValueError("Unresolvable SUT endpoint")
    for addr in addresses:
        ip = _unwrap_ip(ipaddress.ip_address(addr[4][0]))
        if (
            ip.is_link_local
            or ip in _CLOUD_METADATA_NET
            or ip in _BENCHMARK_FAKEIP_NET
            or ip.is_multicast
            or ip.is_unspecified
            or (ip.is_reserved and not ip.is_loopback)
        ):
            raise ValueError("Disallowed SUT destination")
        if not allow_remote and not (ip.is_loopback or ip.is_private):
            raise ValueError("Remote SUT destination blocked under local-only egress")
        if allow_remote and not (ip.is_global or ip.is_private or ip.is_loopback):
            raise ValueError("Disallowed SUT destination")
    return str(addresses[0][4][0])


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, pinned_ip: str):
        super().__init__()
        self._pinned_ip = pinned_ip

    def http_open(self, req):
        pinned_ip = self._pinned_ip

        class _Conn(http.client.HTTPConnection):
            def connect(self):
                self.sock = socket.create_connection(
                    (pinned_ip, self.port), self.timeout, self.source_address
                )

        return self.do_open(_Conn, req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, pinned_ip: str):
        super().__init__()
        self._pinned_ip = pinned_ip

    def https_open(self, req):
        pinned_ip = self._pinned_ip

        class _Conn(http.client.HTTPSConnection):
            def connect(self):
                raw = socket.create_connection(
                    (pinned_ip, self.port), self.timeout, self.source_address
                )
                self.sock = self._context.wrap_socket(raw, server_hostname=self.host)

        return self.do_open(_Conn, req)


def _nearest_rank_percentile(values: list[Decimal], percentile: int) -> str | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil((percentile / 100.0) * len(ordered)))
    return six_decimal(ordered[rank - 1])


def _truncate_text(value: Any, limit: int = MAX_EVIDENCE_TEXT) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 15)] + "...[truncated]"


def _resolve_dot_path(doc: Any, dot_path: str | None) -> Any:
    if not dot_path:
        return _MISSING
    segments: list[str | int] = [int(p) if p.isdigit() else p for p in dot_path.split(".")]
    return _resolve_path(doc, segments)


def _has_non_system_messages(history: list[dict[str, Any]]) -> bool:
    return any(str(m.get("role") or "").lower() != "system" for m in history)


def _extract_messages_multiturn_plan(
    raw_msgs: list[Any],
    init_history: list[dict[str, Any]],
    base_fields: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]] | None:
    """Interpret OpenAI-style messages list without dropping supplied assistant history."""
    last_assistant_idx = -1
    for idx, m in enumerate(raw_msgs):
        if isinstance(m, Mapping) and str(m.get("role") or "").lower() == "assistant":
            last_assistant_idx = idx
    history = list(init_history)
    user_turns: list[dict[str, Any]] = []
    if last_assistant_idx >= 0:
        for m in raw_msgs[: last_assistant_idx + 1]:
            if isinstance(m, Mapping):
                history.append(dict(m))
        tail = raw_msgs[last_assistant_idx + 1 :]
    else:
        tail = raw_msgs
    for m in tail:
        if isinstance(m, Mapping):
            role = str(m.get("role") or "user").lower()
            if role == "system":
                history.append(dict(m))
            elif role == "user":
                content = m.get("content") if "content" in m else m.get("message", "")
                user_turns.append({"message": content, "question": content, **dict(m)})
            elif not user_turns:
                history.append(dict(m))
        else:
            user_turns.append({"message": str(m), "question": str(m)})
    if len(user_turns) >= 2 or (len(user_turns) == 1 and _has_non_system_messages(history)):
        return history, user_turns, base_fields
    return None


def _extract_multiturn_plan(
    input_json: Any,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]] | None:
    """Return (initial_history, user_turns, base_fields) iff input_json represents multi-turn dialogue."""
    if not isinstance(input_json, Mapping):
        return None
    raw_turns = input_json.get("turns")
    raw_msgs = input_json.get("messages") or input_json.get("conversation")
    raw_hist = input_json.get("history") or input_json.get("conversation_history")
    init_history: list[dict[str, Any]] = []
    if isinstance(raw_hist, list):
        for item in raw_hist:
            if isinstance(item, Mapping):
                init_history.append(dict(item))
    base_fields = {
        k: v
        for k, v in input_json.items()
        if k not in ("turns", "messages", "conversation", "history", "conversation_history")
    }
    if isinstance(raw_turns, list) and (
        len(raw_turns) >= 2 or (len(raw_turns) == 1 and _has_non_system_messages(init_history))
    ):
        turns: list[dict[str, Any]] = []
        for t in raw_turns:
            if isinstance(t, Mapping):
                turns.append(dict(t))
            else:
                turns.append({"message": str(t), "question": str(t)})
        return init_history, turns, base_fields
    if isinstance(raw_msgs, list):
        return _extract_messages_multiturn_plan(raw_msgs, init_history, base_fields)
    if _has_non_system_messages(init_history) and base_fields:
        return init_history, [base_fields], {}
    return None


def validate_semver(version: str | None) -> str | None:
    if version is None:
        return None
    if not isinstance(version, str) or not SEMVER_RE.fullmatch(version):
        raise ValueError(f"Invalid engine semver override: {version!r}")
    return version


def build_deepeval_command(
    script_path: Path,
    input_path: Path,
    output_path: Path,
    *,
    version_override: str | None = None,
) -> list[str]:
    """Build strict shell=False command list for DeepEval execution."""
    override = validate_semver(version_override)
    if override is not None:
        cmd = [
            "uv",
            "run",
            "--no-project",
            "--with",
            f"deepeval=={override}",
        ]
        if override.startswith("2."):
            for constraint in DEEPEVAL_V2_COMPAT_CONSTRAINTS:
                cmd.extend(["--with", constraint])
        cmd.extend(
            [
                "python",
                str(script_path),
                "--input",
                str(input_path),
                "--output",
                str(output_path),
            ]
        )
        return cmd
    py = "/opt/aof-pybase/bin/python" if Path("/opt/aof-pybase/bin/python").exists() else sys.executable
    return [py, str(script_path), "--input", str(input_path), "--output", str(output_path)]


def build_promptfoo_command(
    config_path: Path,
    output_path: Path,
    *,
    version_override: str | None = None,
    redteam_mode: str = "eval",
) -> list[str]:
    """Build strict shell=False command list for Promptfoo execution (v0.109.0 compatible)."""
    override = validate_semver(version_override)
    if override is not None:
        prefix = ["npx", "--yes", f"promptfoo@{override}"]
    else:
        pinned_bin = Path("/opt/aof-nodebase/node_modules/.bin/promptfoo")
        prefix = [str(pinned_bin)] if pinned_bin.exists() else ["promptfoo"]
    if redteam_mode == "redteam":
        return [
            *prefix,
            "redteam",
            "run",
            "--config",
            str(config_path),
            "--output",
            str(output_path),
            "--no-cache",
            "--no-progress-bar",
        ]
    return [
        *prefix,
        "eval",
        "--config",
        str(config_path),
        "--output",
        str(output_path),
        "--no-cache",
        "--no-progress-bar",
        "--no-write",
    ]


def _detect_package_version(provider: str, override: str | None) -> str:
    if override is not None:
        return override
    if provider == "deterministic":
        return PINNED_VERSIONS["deterministic"]
    if provider == "deepeval":
        try:
            return importlib.metadata.version("deepeval")
        except importlib.metadata.PackageNotFoundError:
            return PINNED_VERSIONS["deepeval"]
    if provider == "promptfoo":
        pkg = Path("/opt/aof-nodebase/node_modules/promptfoo/package.json")
        if pkg.is_file():
            try:
                ver = json.loads(pkg.read_text(encoding="utf-8")).get("version")
                if isinstance(ver, str) and SEMVER_RE.fullmatch(ver):
                    return ver
            except (OSError, ValueError):
                pass
        return PINNED_VERSIONS["promptfoo"]
    return "0.0.0"


# ---------------------------------------------------------------------------
# Engine runners (executed SEQUENTIALLY to respect worker memory limits)
# ---------------------------------------------------------------------------


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _docker_host_alias() -> str | None:
    """Return Docker host alias when running inside a container, else None."""
    override = (os.environ.get("AOF_DOCKER_HOST_ALIAS") or "").strip()
    if override:
        return override
    if Path("/.dockerenv").exists():
        return "host.docker.internal"
    return None


def rewrite_docker_loopback_url(url: str, *, host_alias: str | None = None) -> str:
    """Rewrite loopback model endpoints to host.docker.internal inside Docker containers."""
    alias = host_alias if host_alias is not None else _docker_host_alias()
    if not alias or not isinstance(url, str) or not url.strip():
        return url
    parsed = urlsplit(url.strip())
    host = (parsed.hostname or "").strip().lower()
    if parsed.scheme not in ("http", "https") or host not in _LOOPBACK_HOSTS:
        return url
    try:
        port = parsed.port
    except ValueError:
        return url
    userinfo = ""
    if parsed.username is not None:
        userinfo = parsed.username
        if parsed.password is not None:
            userinfo += f":{parsed.password}"
        userinfo += "@"
    alias_host = f"[{alias}]" if ":" in alias and not alias.startswith("[") else alias
    netloc = f"{userinfo}{alias_host}" + (f":{port}" if port is not None else "")
    return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


def _load_llm_config_from_env() -> dict[str, Any]:
    raw = os.environ.get("AOF_EVAL_LLM_CONFIG_B64", "").strip()
    if not raw:
        return {}
    try:
        decoded = json.loads(base64.b64decode(raw.encode("ascii")).decode("utf-8"))
        if not isinstance(decoded, dict):
            return {}
        for role in ("judge", "target"):
            entry = decoded.get(role)
            if isinstance(entry, dict) and isinstance(entry.get("endpoint"), str):
                entry["endpoint"] = rewrite_docker_loopback_url(entry["endpoint"])
        return decoded
    except (ValueError, UnicodeDecodeError):
        return {}


def _is_local_llm_enabled(config: Mapping[str, Any], llm_cfg: Mapping[str, Any]) -> bool:
    if config.get("is_local_llm") is True:
        return True
    judge = llm_cfg.get("judge")
    if isinstance(judge, Mapping) and judge.get("is_local") is True:
        return True
    return False


def _engine_subprocess_env(llm_cfg: Mapping[str, Any]) -> dict[str, str]:
    env = dict(os.environ)
    judge = llm_cfg.get("judge") if isinstance(llm_cfg.get("judge"), Mapping) else {}
    if isinstance(judge, Mapping):
        if judge.get("endpoint") and not env.get("OPENAI_BASE_URL"):
            env["OPENAI_BASE_URL"] = rewrite_docker_loopback_url(str(judge["endpoint"]))
        if judge.get("model") and not env.get("AOF_JUDGE_MODEL"):
            env["AOF_JUDGE_MODEL"] = str(judge["model"])
        if judge.get("vendor") and not env.get("AOF_JUDGE_VENDOR"):
            env["AOF_JUDGE_VENDOR"] = str(judge["vendor"])
        if judge.get("protocol") and not env.get("AOF_JUDGE_PROTOCOL"):
            env["AOF_JUDGE_PROTOCOL"] = str(judge["protocol"])
        if judge.get("thinking_mode") in ("enabled", "disabled") and not env.get(
            "AOF_JUDGE_THINKING_MODE"
        ):
            env["AOF_JUDGE_THINKING_MODE"] = str(judge["thinking_mode"])
    if env.get("OPENAI_BASE_URL"):
        env["OPENAI_BASE_URL"] = rewrite_docker_loopback_url(env["OPENAI_BASE_URL"])
    if env.get("AOF_JUDGE_LLM_API_KEY") and not env.get("OPENAI_API_KEY"):
        env["OPENAI_API_KEY"] = env["AOF_JUDGE_LLM_API_KEY"]
    return env


def _configured_eval_concurrency() -> int:
    raw = (os.environ.get("AOF_EVAL_CONCURRENCY") or "1").strip()
    try:
        return max(1, min(16, int(raw))) if raw else 1
    except ValueError:
        return 1

