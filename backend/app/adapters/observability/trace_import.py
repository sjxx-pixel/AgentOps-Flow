"""Vendor-neutral failure log & trace normalizer (OTLP JSON, OpenInference, and JSONL/JSON).

Security & governance invariants:
- Zero external SDK dependencies (pure Python stdlib + project Redactor).
- Strict payload bounds (<= 4 MiB raw input, <= 2,000 raw spans/records, bounded JSON depth & field sizes).
- Workspace secret redaction runs BEFORE any string slicing/truncation so boundary-straddling tokens never leak.
- Online SUT outputs, tool calls, and retrieved documents are normalized strictly as T4/T5 Observation Evidence;
  any `expected_output` / ground-truth keys in raw logs are ignored to preserve anti-circularity.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import JsonValue

from app.adapters.observability.langfuse import _is_safe_base_url_syntax
from app.adapters.protocols import JsonObject
from app.core.errors import ServiceError, invalid
from app.core.redaction import Redactor

FailureLogFormat = Literal["otlp_json", "openinference_json", "jsonl"]
FailureLogFormatHint = Literal["auto", "otlp_json", "openinference_json", "jsonl"]
NormalizedFailureStatus = Literal["ERROR", "FAILED", "LOW_SCORE", "OK"]

FAILURE_LOG_MAX_BYTES = 4 * 1024 * 1024  # 4 MiB hard cap
MAX_RAW_SPANS_OR_RECORDS = 2000
MAX_RETURNED_FAILURE_RECORDS = 200
_MAX_JSON_DEPTH = 12
_MAX_STRING_CHARS = 16384
_MAX_COLLECTION_ITEMS = 32
_MAX_TAGS = 16
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,128}$")
_ZERO_SPAN_ID_RE = re.compile(r"^0+$")

_ERROR_MARKERS = frozenset({"ERROR", "STATUS_CODE_ERROR", "EXCEPTION", "CRASH", "FATAL", "PANIC"})
_FAIL_MARKERS = frozenset({"FAIL", "FAILED", "CRITICAL", "REJECTED", "BLOCKED", "TIMEOUT", "INVALID"})
_OK_MARKERS = frozenset({"OK", "PASS", "PASSED", "SUCCESS", "SUCCEEDED", "STATUS_CODE_OK", "UNSET", "STATUS_CODE_UNSET"})

_OPENINFERENCE_ATTR_PREFIXES = (
    "openinference.",
    "input.value",
    "input.mime_type",
    "output.value",
    "output.mime_type",
    "llm.input_messages",
    "llm.output_messages",
    "llm.model_name",
    "retrieval.documents",
    "tool.name",
    "tool.parameters",
)

_WRAPPER_LIST_KEYS = ("records", "logs", "traces", "failures", "items", "data")
_INPUT_KEYS = ("input", "input_json", "request", "query", "question", "prompt", "messages")
_OUTPUT_KEYS = ("observed_output", "actual_output", "output", "response", "answer", "completion")
_TOOL_KEYS = ("observed_tools", "actual_tools", "tool_calls", "tools")
_CONTEXT_KEYS = ("retrieved_contexts", "contexts", "documents", "chunks")
_IGNORED_META_KEYS = frozenset(
    {
        *_INPUT_KEYS,
        *_OUTPUT_KEYS,
        *_TOOL_KEYS,
        *_CONTEXT_KEYS,
        "expected_output",
        "expected_output_json",
        "expected_tools",
        "expected_tools_json",
        "expected_contexts",
        "expected_contexts_json",
        "id",
        "trace_id",
        "traceId",
        "span_id",
        "spanId",
        "request_id",
        "requestId",
        "run_id",
        "name",
        "span_name",
        "operation",
        "endpoint",
        "status",
        "level",
        "severity",
        "outcome",
        "ok",
        "success",
        "error",
        "error_message",
        "exception",
        "failure_reason",
        "score",
        "scores",
        "latency_ms",
        "duration_ms",
        "tags",
        "labels",
        "timestamp",
        "created_at",
        "time",
        "trace_url",
        "external_trace_url",
    }
)


@dataclass(frozen=True)
class NormalizedFailureRecord:
    record_id: str
    trace_id: str | None
    span_id: str | None
    source_format: FailureLogFormat
    name: str | None
    status: NormalizedFailureStatus
    is_failure: bool
    failure_summary: str | None
    input_payload: JsonValue
    observed_output: JsonValue = None
    observed_tools: tuple[JsonObject, ...] = ()
    retrieved_contexts: tuple[str, ...] = ()
    score: Decimal | None = None
    latency_ms: Decimal | None = None
    tags: tuple[str, ...] = ()
    timestamp: datetime | None = None
    external_trace_url: str | None = None
    metadata: JsonObject = field(default_factory=dict)


@dataclass(frozen=True)
class ParsedFailureBatch:
    detected_format: FailureLogFormat
    total_parsed: int
    failed_count: int
    matched_count: int
    truncated: bool
    records: tuple[NormalizedFailureRecord, ...]
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class _ParsedSpan:
    trace_id: str
    span_id: str
    parent_span_id: str | None
    name: str | None
    start_ns: int | None
    end_ns: int | None
    status_code: str | int | None
    status_message: str | None
    attributes: dict[str, Any]
    resource_attributes: dict[str, Any]
    events: tuple[dict[str, Any], ...]
    has_openinference: bool


def _redact_and_bound(value: Any, redactor: Redactor, *, depth: int = 0) -> JsonValue:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
            return None
        return value
    if isinstance(value, Decimal):
        return str(value) if value.is_finite() else None
    if isinstance(value, str):
        # Always redact full string BEFORE slicing so split secrets never survive truncation.
        return redactor.redact(value)[:_MAX_STRING_CHARS]
    if depth >= _MAX_JSON_DEPTH:
        return redactor.redact(str(value))[:512]
    if isinstance(value, (list, tuple)):
        return [
            _redact_and_bound(item, redactor, depth=depth + 1)
            for item in list(value)[:_MAX_COLLECTION_ITEMS]
        ]
    if isinstance(value, Mapping):
        out: dict[str, JsonValue] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= 64:
                break
            clean_k = redactor.redact(str(k))[:128]
            out[clean_k] = _redact_and_bound(v, redactor, depth=depth + 1)
        return out
    return redactor.redact(str(value))[:_MAX_STRING_CHARS]


def _redact_short_str(raw: Any, redactor: Redactor, max_len: int) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    return redactor.redact(cleaned)[:max_len]


def _sanitize_identifier(raw: Any, redactor: Redactor) -> str | None:
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text:
        return None
    redacted = redactor.redact(text)
    if "********" in redacted:
        return None
    return text[:128] if _SAFE_ID_RE.fullmatch(text) else None


def _safe_external_url(raw: Any, redactor: Redactor) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    cleaned = raw.strip()
    if len(cleaned) > 512 or "********" in redactor.redact(cleaned):
        return None
    parsed = urlsplit(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    if parsed.username is not None or parsed.password is not None or parsed.fragment:
        return None
    base_only = f"{parsed.scheme}://{parsed.netloc}"
    return cleaned if _is_safe_base_url_syntax(base_only) else None


def _to_decimal(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        dec = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        return None
    return dec if dec.is_finite() else None


def _to_int(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.strip().isdigit():
        try:
            return int(raw.strip())
        except ValueError:
            return None
    return None


def _parse_timestamp(raw: Any) -> datetime | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val > 1e16:  # unix nanoseconds
            val = val / 1e9
        elif val > 1e12:  # unix milliseconds
            val = val / 1e3
        if 0 < val < 4e10:
            return datetime.fromtimestamp(val, tz=timezone.utc)
        return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        if text.isdigit():
            return _parse_timestamp(int(text))
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return None


def _try_parse_json_string(raw: Any, *, force: bool = False) -> Any:
    if not isinstance(raw, str):
        return raw
    stripped = raw.strip()
    if not stripped or len(stripped) > 262144:
        return raw
    looks_json = (stripped[0] == "{" and stripped[-1] == "}") or (
        stripped[0] == "[" and stripped[-1] == "]"
    )
    if not force and not looks_json:
        return raw
    try:
        return json.loads(stripped)
    except ValueError:
        return raw


def _decode_otlp_int_or_raw(raw_val: Any) -> Any:
    return int(raw_val) if isinstance(raw_val, str) and raw_val.lstrip("-").isdigit() else raw_val


def _decode_otlp_any_value(val: Any, depth: int = 0) -> Any:
    if depth > _MAX_JSON_DEPTH or not isinstance(val, Mapping):
        return val
    for key in ("stringValue", "string_value", "doubleValue", "double_value"):
        if key in val:
            return val[key]
    for key in ("intValue", "int_value"):
        if key in val:
            return _decode_otlp_int_or_raw(val[key])
    for key in ("boolValue", "bool_value"):
        if key in val:
            return bool(val[key])
    for key in ("bytesValue", "bytes_value"):
        if key in val:
            return str(val[key])
    arr_box = val.get("arrayValue") if "arrayValue" in val else val.get("array_value")
    if isinstance(arr_box, Mapping):
        arr = arr_box.get("values")
        if isinstance(arr, list):
            return [_decode_otlp_any_value(item, depth + 1) for item in arr[:_MAX_COLLECTION_ITEMS]]
        return []
    kv_box = val.get("kvlistValue") if "kvlistValue" in val else val.get("kvlist_value")
    if isinstance(kv_box, Mapping):
        return _decode_otlp_attributes(kv_box.get("values"), depth + 1)
    return dict(val)


def _decode_otlp_attributes(raw_attrs: Any, depth: int = 0) -> dict[str, Any]:
    if isinstance(raw_attrs, Mapping):
        return {str(k): _decode_otlp_any_value(v, depth + 1) for k, v in raw_attrs.items()}
    if not isinstance(raw_attrs, list):
        return {}
    out: dict[str, Any] = {}
    for item in raw_attrs[:256]:
        if isinstance(item, Mapping) and "key" in item:
            key = str(item["key"])
            raw_val = item.get("value")
            out[key] = _decode_otlp_any_value(raw_val, depth + 1)
    return out


def _has_openinference_keys(attrs: Mapping[str, Any], scope_name: str | None = None) -> bool:
    if scope_name and "openinference" in scope_name.lower():
        return True
    return any(
        any(k == p or k.startswith(p) for p in _OPENINFERENCE_ATTR_PREFIXES)
        for k in attrs
    )


def _is_span_like(item: Any) -> bool:
    if not isinstance(item, Mapping):
        return False
    if any(k in item for k in ("spanId", "span_id", "parentSpanId", "parent_span_id", "startTimeUnixNano")):
        return True
    ctx = item.get("context")
    return isinstance(ctx, Mapping) and ("span_id" in ctx or "trace_id" in ctx)


def _parse_single_span(
    raw_span: Mapping[str, Any],
    *,
    resource_attrs: dict[str, Any],
    scope_name: str | None,
    fallback_idx: int,
) -> _ParsedSpan:
    ctx_map = raw_span.get("context") if isinstance(raw_span.get("context"), Mapping) else {}
    raw_tid = (
        raw_span.get("traceId")
        or raw_span.get("trace_id")
        or (ctx_map.get("trace_id") if isinstance(ctx_map, Mapping) else None)
    )
    raw_sid = (
        raw_span.get("spanId")
        or raw_span.get("span_id")
        or (ctx_map.get("span_id") if isinstance(ctx_map, Mapping) else None)
        or f"span-{fallback_idx}"
    )
    trace_id = str(raw_tid).strip() if raw_tid else str(raw_sid).strip()
    span_id = str(raw_sid).strip()
    raw_parent = raw_span.get("parentSpanId") or raw_span.get("parent_span_id") or raw_span.get("parent_id")
    parent_id = str(raw_parent).strip() if raw_parent else None
    if parent_id and _ZERO_SPAN_ID_RE.fullmatch(parent_id):
        parent_id = None

    attrs = _decode_otlp_attributes(raw_span.get("attributes"))
    start_ns = _to_int(raw_span.get("startTimeUnixNano") or raw_span.get("start_time_unix_nano"))
    end_ns = _to_int(raw_span.get("endTimeUnixNano") or raw_span.get("end_time_unix_nano"))
    if start_ns is None and raw_span.get("start_time"):
        dt_s = _parse_timestamp(raw_span.get("start_time"))
        start_ns = int(dt_s.timestamp() * 1e9) if dt_s else None
    if end_ns is None and raw_span.get("end_time"):
        dt_e = _parse_timestamp(raw_span.get("end_time"))
        end_ns = int(dt_e.timestamp() * 1e9) if dt_e else None

    raw_status = raw_span.get("status")
    status_code: str | int | None = None
    status_msg: str | None = None
    if isinstance(raw_status, Mapping):
        status_code = raw_status.get("code") or raw_status.get("status_code")
        if isinstance(raw_status.get("message"), str):
            status_msg = raw_status["message"]
    elif isinstance(raw_status, (str, int)):
        status_code = raw_status
    if status_code is None and raw_span.get("status_code") is not None:
        status_code = raw_span.get("status_code")
    if status_msg is None and isinstance(raw_span.get("status_message"), str):
        status_msg = raw_span.get("status_message")

    events_out: list[dict[str, Any]] = []
    raw_events = raw_span.get("events")
    if isinstance(raw_events, list):
        for ev in raw_events[:16]:
            if isinstance(ev, Mapping):
                events_out.append(
                    {
                        "name": str(ev.get("name") or ""),
                        "attributes": _decode_otlp_attributes(ev.get("attributes")),
                    }
                )

    raw_name = raw_span.get("name")
    return _ParsedSpan(
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=parent_id,
        name=str(raw_name).strip() if isinstance(raw_name, str) and raw_name.strip() else None,
        start_ns=start_ns,
        end_ns=end_ns,
        status_code=status_code,
        status_message=status_msg,
        attributes=attrs,
        resource_attributes=resource_attrs,
        events=tuple(events_out),
        has_openinference=_has_openinference_keys(attrs, scope_name),
    )


def _extract_otlp_spans_from_doc(doc: Mapping[str, Any]) -> list[_ParsedSpan]:
    res_spans = doc.get("resourceSpans") if "resourceSpans" in doc else doc.get("resource_spans")
    if not isinstance(res_spans, list):
        return []
    spans: list[_ParsedSpan] = []
    for res_block in res_spans:
        if not isinstance(res_block, Mapping):
            continue
        res_obj = res_block.get("resource")
        res_attrs = (
            _decode_otlp_attributes(res_obj.get("attributes"))
            if isinstance(res_obj, Mapping)
            else {}
        )
        scope_blocks = (
            res_block.get("scopeSpans")
            or res_block.get("scope_spans")
            or res_block.get("instrumentationLibrarySpans")
            or ()
        )
        if not isinstance(scope_blocks, list):
            continue
        for sc_block in scope_blocks:
            if not isinstance(sc_block, Mapping):
                continue
            scope_obj = sc_block.get("scope") or sc_block.get("instrumentationLibrary")
            scope_name = (
                str(scope_obj.get("name"))
                if isinstance(scope_obj, Mapping) and scope_obj.get("name")
                else None
            )
            raw_list = sc_block.get("spans")
            if not isinstance(raw_list, list):
                continue
            for sp in raw_list:
                if len(spans) >= MAX_RAW_SPANS_OR_RECORDS:
                    raise invalid(
                        f"Failure log batch exceeds {MAX_RAW_SPANS_OR_RECORDS} spans limit"
                    )
                if isinstance(sp, Mapping):
                    spans.append(
                        _parse_single_span(
                            sp,
                            resource_attrs=res_attrs,
                            scope_name=scope_name,
                            fallback_idx=len(spans) + 1,
                        )
                    )
    return spans


def _collect_indexed_messages(attrs: Mapping[str, Any], prefix: str) -> list[dict[str, Any]]:
    pattern = re.compile(rf"^{re.escape(prefix)}\.(\d+)\.message\.(.+)$")
    by_idx: dict[int, dict[str, Any]] = {}
    for key, val in attrs.items():
        m = pattern.match(key)
        if not m:
            continue
        idx = int(m.group(1))
        if idx >= _MAX_COLLECTION_ITEMS:
            continue
        by_idx.setdefault(idx, {})[m.group(2)] = val
    messages: list[dict[str, Any]] = []
    for idx in sorted(by_idx):
        entry = by_idx[idx]
        msg: dict[str, Any] = {}
        if "role" in entry:
            msg["role"] = entry["role"]
        if "content" in entry:
            msg["content"] = entry["content"]
        if msg:
            messages.append(msg)
    return messages


def _extract_span_input(attrs: Mapping[str, Any]) -> Any:
    if "input.value" in attrs and attrs["input.value"] is not None:
        force = str(attrs.get("input.mime_type") or "").lower() == "application/json"
        return _try_parse_json_string(attrs["input.value"], force=force)
    oi_msgs = _collect_indexed_messages(attrs, "llm.input_messages")
    if oi_msgs:
        return {"messages": oi_msgs}
    for key in ("gen_ai.input.messages", "gen_ai.prompt", "app.input", "request.body", "input", "query", "question", "prompt"):
        if key in attrs and attrs[key] is not None:
            return _try_parse_json_string(attrs[key])
    # Flattened gen_ai.prompt.0.content
    genai_msgs: list[dict[str, Any]] = []
    for idx in range(16):
        c_key = f"gen_ai.prompt.{idx}.content"
        if c_key in attrs:
            genai_msgs.append(
                {
                    "role": attrs.get(f"gen_ai.prompt.{idx}.role", "user"),
                    "content": attrs[c_key],
                }
            )
    if genai_msgs:
        return {"messages": genai_msgs}
    return None


def _extract_span_output(attrs: Mapping[str, Any]) -> Any:
    if "output.value" in attrs and attrs["output.value"] is not None:
        force = str(attrs.get("output.mime_type") or "").lower() == "application/json"
        return _try_parse_json_string(attrs["output.value"], force=force)
    oi_msgs = _collect_indexed_messages(attrs, "llm.output_messages")
    if oi_msgs:
        return oi_msgs[-1].get("content") if len(oi_msgs) == 1 and "content" in oi_msgs[0] else {"messages": oi_msgs}
    for key in ("gen_ai.output.messages", "gen_ai.completion", "app.output", "response.body", "output", "answer", "response"):
        if key in attrs and attrs[key] is not None:
            return _try_parse_json_string(attrs[key])
    if "gen_ai.completion.0.content" in attrs:
        return attrs["gen_ai.completion.0.content"]
    return None


def _extract_span_contexts(attrs: Mapping[str, Any]) -> list[str]:
    out: list[str] = []
    raw_docs = attrs.get("retrieval.documents")
    if raw_docs is not None:
        parsed = _try_parse_json_string(raw_docs)
        if isinstance(parsed, list):
            for item in parsed[:_MAX_COLLECTION_ITEMS]:
                if isinstance(item, str) and item.strip():
                    out.append(item.strip())
                elif isinstance(item, Mapping):
                    doc_inner = item.get("document") if isinstance(item.get("document"), Mapping) else item
                    text = doc_inner.get("content") or doc_inner.get("text") or doc_inner.get("id")
                    if text is not None and str(text).strip():
                        out.append(str(text).strip())
    pattern = re.compile(r"^retrieval\.documents\.(\d+)\.document\.(content|id)$")
    by_idx: dict[int, dict[str, str]] = {}
    for k, v in attrs.items():
        m = pattern.match(k)
        if m and v is not None:
            idx = int(m.group(1))
            if idx < _MAX_COLLECTION_ITEMS:
                by_idx.setdefault(idx, {})[m.group(2)] = str(v).strip()
    for idx in sorted(by_idx):
        doc_entry = by_idx[idx]
        val = doc_entry.get("content") or doc_entry.get("id")
        if val and val not in out:
            out.append(val)
    return out


def _extract_span_tool_calls(span: _ParsedSpan) -> list[dict[str, Any]]:
    attrs = span.attributes
    calls: list[dict[str, Any]] = []
    kind = str(attrs.get("openinference.span.kind") or "").upper()
    op_name = str(attrs.get("gen_ai.operation.name") or "").lower()
    if kind == "TOOL" or op_name == "execute_tool" or "tool.name" in attrs or "gen_ai.tool.name" in attrs:
        t_name = str(
            attrs.get("tool.name")
            or attrs.get("gen_ai.tool.name")
            or span.name
            or "tool"
        ).strip()
        raw_args = (
            attrs.get("tool.parameters")
            or attrs.get("gen_ai.tool.call.arguments")
            or attrs.get("input.value")
        )
        parsed_args = _try_parse_json_string(raw_args)
        args_obj = parsed_args if isinstance(parsed_args, dict) else ({"value": parsed_args} if parsed_args is not None else {})
        entry: dict[str, Any] = {"name": t_name, "arguments": args_obj}
        out_val = _extract_span_output(attrs)
        if out_val is not None:
            entry["output"] = out_val
        calls.append(entry)

    # Also inspect indexed OpenInference llm.output_messages.*.message.tool_calls.*.tool_call.function.{name,arguments}
    tc_pattern = re.compile(
        r"^llm\.output_messages\.(\d+)\.message\.tool_calls\.(\d+)\.tool_call\.function\.(name|arguments)$"
    )
    by_pair: dict[tuple[int, int], dict[str, Any]] = {}
    for k, v in attrs.items():
        m = tc_pattern.match(k)
        if m:
            pair = (int(m.group(1)), int(m.group(2)))
            by_pair.setdefault(pair, {})[m.group(3)] = v
    for pair in sorted(by_pair):
        fn = by_pair[pair]
        if fn.get("name"):
            parsed_args = _try_parse_json_string(fn.get("arguments"))
            args_obj = parsed_args if isinstance(parsed_args, dict) else ({"value": parsed_args} if parsed_args is not None else {})
            calls.append({"name": str(fn["name"]).strip(), "arguments": args_obj})
    return calls


def _collect_single_span_signals(
    sp: _ParsedSpan,
    error_reasons: list[str],
    fail_reasons: list[str],
    scores: list[Decimal],
) -> None:
    code = sp.status_code
    code_upper = str(code).strip().upper() if code is not None else ""
    span_label = sp.name or sp.span_id
    if code in (2, "2") or code_upper in _ERROR_MARKERS:
        error_reasons.append(sp.status_message or f"Span '{span_label}' reported ERROR")
    elif code_upper in _FAIL_MARKERS:
        fail_reasons.append(sp.status_message or f"Span '{span_label}' reported {code_upper}")

    for ev in sp.events:
        if ev["name"].lower() == "exception":
            ev_attrs = ev["attributes"]
            exc_type = str(ev_attrs.get("exception.type") or "Exception")
            exc_msg = str(ev_attrs.get("exception.message") or "").strip()
            error_reasons.append(f"{exc_type}: {exc_msg}" if exc_msg else exc_type)

    attrs = sp.attributes
    err_msg = attrs.get("exception.message") or attrs.get("error.message")
    if err_msg or attrs.get("error.type"):
        err_t = attrs.get("error.type") or "Error"
        error_reasons.append(f"{err_t}: {err_msg or ''}".strip(": "))

    http_code = _to_int(attrs.get("http.response.status_code") or attrs.get("http.status_code"))
    if http_code is not None and http_code >= 400:
        target = error_reasons if http_code >= 500 else fail_reasons
        target.append(f"HTTP {http_code}")

    for s_key in ("eval.score", "feedback.score", "openinference.feedback.score", "score"):
        sc = _to_decimal(attrs.get(s_key))
        if sc is not None:
            scores.append(sc)

    for st_key in ("eval.status", "outcome", "level"):
        st_val = attrs.get(st_key)
        if isinstance(st_val, str) and st_val.strip().upper() in _FAIL_MARKERS:
            fail_reasons.append(f"{st_key}={st_val.strip()}")


def _is_low_score(min_score: Decimal | None, max_score: Decimal | None) -> bool:
    if min_score is None:
        return False
    if max_score is not None:
        return min_score <= max_score
    return min_score < Decimal("1")


def _classify_span_failure(
    spans: Sequence[_ParsedSpan],
    *,
    max_score: Decimal | None,
) -> tuple[NormalizedFailureStatus, str | None, Decimal | None]:
    scores: list[Decimal] = []
    error_reasons: list[str] = []
    fail_reasons: list[str] = []
    for sp in spans:
        _collect_single_span_signals(sp, error_reasons, fail_reasons, scores)

    min_score = min(scores) if scores else None
    if error_reasons:
        return "ERROR", error_reasons[0], min_score
    if fail_reasons:
        return "FAILED", fail_reasons[0], min_score
    if _is_low_score(min_score, max_score):
        return "LOW_SCORE", f"score={min_score}", min_score
    return "OK", None, min_score


def _select_root_span(spans: Sequence[_ParsedSpan]) -> _ParsedSpan:
    by_id = {sp.span_id: sp for sp in spans}
    roots = [sp for sp in spans if not sp.parent_span_id or sp.parent_span_id not in by_id]
    candidates = roots or list(spans)
    return sorted(
        candidates,
        key=lambda sp: (sp.start_ns if sp.start_ns is not None else (1 << 62), sp.span_id),
    )[0]


def _resolve_trace_io(root: _ParsedSpan, ordered: Sequence[_ParsedSpan]) -> tuple[Any, Any]:
    raw_input = _extract_span_input(root.attributes)
    if raw_input is None:
        raw_input = next(
            (val for sp in ordered if (val := _extract_span_input(sp.attributes)) is not None),
            None,
        )
    raw_output = _extract_span_output(root.attributes)
    if raw_output is None:
        raw_output = next(
            (
                val
                for sp in reversed(ordered)
                if str(sp.attributes.get("openinference.span.kind") or "").upper() != "TOOL"
                and (val := _extract_span_output(sp.attributes)) is not None
            ),
            None,
        )
    return raw_input, raw_output


def _collect_trace_artifacts(
    ordered: Sequence[_ParsedSpan],
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    tools: list[dict[str, Any]] = []
    contexts: list[str] = []
    raw_tags: list[str] = []
    for sp in ordered:
        tools.extend(_extract_span_tool_calls(sp))
        for ctx_doc in _extract_span_contexts(sp.attributes):
            if ctx_doc not in contexts:
                contexts.append(ctx_doc)
        sp_tags = sp.attributes.get("tag.tags") or sp.attributes.get("tags")
        parsed_tags = _try_parse_json_string(sp_tags) if isinstance(sp_tags, str) else sp_tags
        if isinstance(parsed_tags, list):
            raw_tags.extend(str(t) for t in parsed_tags if str(t).strip())
        elif isinstance(parsed_tags, str) and parsed_tags.strip():
            raw_tags.append(parsed_tags.strip())
    return tools, contexts, raw_tags


def _collect_trace_metadata(root: _ParsedSpan, ordered: Sequence[_ParsedSpan]) -> dict[str, Any]:
    meta_raw = {
        k: root.resource_attributes[k]
        for k in ("service.name", "deployment.environment", "service.version")
        if k in root.resource_attributes
    }
    for sp in ordered:
        for a_key in ("llm.model_name", "gen_ai.request.model", "gen_ai.system", "openinference.span.kind"):
            if a_key in sp.attributes and a_key not in meta_raw:
                meta_raw[a_key] = sp.attributes[a_key]
    meta_raw["span_count"] = len(ordered)
    return meta_raw


def _dedup_redacted_tags(raw_tags: Sequence[str], redactor: Redactor) -> tuple[str, ...]:
    out: list[str] = []
    for t in raw_tags:
        rt = _redact_short_str(t, redactor, 64)
        if rt and rt not in out:
            out.append(rt)
        if len(out) >= _MAX_TAGS:
            break
    return tuple(out)


def _normalize_trace_group(
    trace_id: str,
    spans: Sequence[_ParsedSpan],
    *,
    redactor: Redactor,
    max_score: Decimal | None,
) -> NormalizedFailureRecord:
    ordered = sorted(
        spans,
        key=lambda sp: (sp.start_ns if sp.start_ns is not None else (1 << 62), sp.span_id),
    )
    root = _select_root_span(ordered)
    fmt: FailureLogFormat = (
        "openinference_json" if any(sp.has_openinference for sp in ordered) else "otlp_json"
    )
    raw_input, raw_output = _resolve_trace_io(root, ordered)
    tools, contexts, raw_tags = _collect_trace_artifacts(ordered)
    status, raw_summary, min_score = _classify_span_failure(ordered, max_score=max_score)
    latency_ms = (
        (Decimal(root.end_ns - root.start_ns) / Decimal("1000000")).quantize(Decimal("0.01"))
        if root.start_ns is not None and root.end_ns is not None and root.end_ns >= root.start_ns
        else None
    )
    clean_tid = _sanitize_identifier(trace_id, redactor)
    rec_id = clean_tid or f"otlp-{hashlib.sha256(trace_id.encode('utf-8')).hexdigest()[:16]}"
    redacted_tools = tuple(
        t_red
        for t in tools[:_MAX_COLLECTION_ITEMS]
        if isinstance((t_red := _redact_and_bound(t, redactor)), dict)
    )
    redacted_meta = _redact_and_bound(_collect_trace_metadata(root, ordered), redactor)
    return NormalizedFailureRecord(
        record_id=rec_id,
        trace_id=clean_tid,
        span_id=_sanitize_identifier(root.span_id, redactor),
        source_format=fmt,
        name=_redact_short_str(root.name, redactor, 160),
        status=status,
        is_failure=status != "OK",
        failure_summary=_redact_short_str(raw_summary, redactor, 500),
        input_payload=_redact_and_bound(raw_input, redactor),
        observed_output=_redact_and_bound(raw_output, redactor),
        observed_tools=redacted_tools,
        retrieved_contexts=tuple(
            redactor.redact(c)[:_MAX_STRING_CHARS] for c in contexts[:_MAX_COLLECTION_ITEMS]
        ),
        score=min_score,
        latency_ms=latency_ms,
        tags=_dedup_redacted_tags(raw_tags, redactor),
        timestamp=_parse_timestamp(root.start_ns),
        external_trace_url=_safe_external_url(root.attributes.get("trace_url"), redactor),
        metadata=redacted_meta if isinstance(redacted_meta, dict) else {},
    )


def _extract_first_key(obj: Mapping[str, Any], keys: Sequence[str]) -> Any:
    for k in keys:
        if k in obj and obj[k] is not None:
            return obj[k]
    return None


def _normalize_generic_tools(raw_tools: Any, redactor: Redactor) -> tuple[JsonObject, ...]:
    if not isinstance(raw_tools, list):
        return ()
    out: list[JsonObject] = []
    for item in raw_tools[:_MAX_COLLECTION_ITEMS]:
        if isinstance(item, Mapping):
            fn = item.get("function") if isinstance(item.get("function"), Mapping) else None
            name = item.get("name") or (fn.get("name") if fn else None) or item.get("tool")
            raw_args = (
                item.get("arguments")
                if "arguments" in item
                else (fn.get("arguments") if fn and "arguments" in fn else item.get("input"))
            )
            parsed_args = _try_parse_json_string(raw_args)
            args_dict = (
                parsed_args
                if isinstance(parsed_args, dict)
                else ({"value": parsed_args} if parsed_args is not None else {})
            )
            entry: dict[str, Any] = {"name": str(name or "tool"), "arguments": args_dict}
            if item.get("output") is not None:
                entry["output"] = item["output"]
            red_item = _redact_and_bound(entry, redactor)
            if isinstance(red_item, dict):
                out.append(red_item)
    return tuple(out)


def _normalize_generic_contexts(raw_ctx: Any, redactor: Redactor) -> tuple[str, ...]:
    if not isinstance(raw_ctx, list):
        return ()
    out: list[str] = []
    for item in raw_ctx[:_MAX_COLLECTION_ITEMS]:
        text: str | None = None
        if isinstance(item, str) and item.strip():
            text = item.strip()
        elif isinstance(item, Mapping):
            cand = item.get("content") or item.get("text") or item.get("page_content") or item.get("id")
            if cand is not None and str(cand).strip():
                text = str(cand).strip()
        if text:
            out.append(redactor.redact(text)[:_MAX_STRING_CHARS])
    return tuple(out)


def _extract_generic_min_score(obj: Mapping[str, Any]) -> Decimal | None:
    scores: list[Decimal] = []
    direct = _to_decimal(obj.get("score"))
    if direct is not None:
        scores.append(direct)
    raw_scores = obj.get("scores")
    if isinstance(raw_scores, list):
        for entry in raw_scores[:16]:
            if isinstance(entry, Mapping):
                sc = _to_decimal(entry.get("value") if "value" in entry else entry.get("score"))
                if sc is not None:
                    scores.append(sc)
    elif isinstance(raw_scores, Mapping):
        for val in list(raw_scores.values())[:16]:
            sc = _to_decimal(val)
            if sc is not None:
                scores.append(sc)
    return min(scores) if scores else None


def _extract_error_string(obj: Mapping[str, Any]) -> str | None:
    err_val = _extract_first_key(obj, ("error", "error_message", "exception", "failure_reason"))
    if isinstance(err_val, str) and err_val.strip():
        return err_val.strip()
    if isinstance(err_val, Mapping) and err_val:
        return str(err_val.get("message") or err_val.get("type") or json.dumps(err_val, ensure_ascii=False))
    return None


def _check_explicit_status_fields(
    obj: Mapping[str, Any], err_str: str | None
) -> tuple[NormalizedFailureStatus | None, str | None, bool]:
    explicit_ok = False
    for st_field in ("status", "level", "severity", "outcome"):
        raw_st = obj.get(st_field)
        if not isinstance(raw_st, str) or not raw_st.strip():
            continue
        upper = raw_st.strip().upper()
        if upper in _ERROR_MARKERS:
            return "ERROR", err_str or f"{st_field}={raw_st.strip()}", False
        if upper in _FAIL_MARKERS:
            return "FAILED", err_str or f"{st_field}={raw_st.strip()}", False
        if upper in _OK_MARKERS:
            explicit_ok = True
    return None, None, explicit_ok


def _classify_generic_status(
    obj: Mapping[str, Any],
    *,
    tags: Sequence[str],
    min_score: Decimal | None,
    max_score: Decimal | None,
    assume_unmarked_failure: bool,
) -> tuple[NormalizedFailureStatus, str | None]:
    err_str = _extract_error_string(obj)
    direct_status, direct_summary, explicit_ok = _check_explicit_status_fields(obj, err_str)
    if direct_status is not None:
        return direct_status, direct_summary

    http_code = _to_int(obj.get("status_code") or obj.get("http_status"))
    if http_code is not None and http_code >= 400:
        return ("ERROR" if http_code >= 500 else "FAILED"), (err_str or f"HTTP {http_code}")
    if http_code is not None and 200 <= http_code < 300:
        explicit_ok = True

    if obj.get("ok") is False or obj.get("success") is False:
        return "FAILED", err_str or "success=false"
    if obj.get("ok") is True or obj.get("success") is True:
        explicit_ok = True

    if err_str:
        return "ERROR", err_str
    if any(t.lower() in {"error", "fail", "failed", "regression"} for t in tags):
        return "FAILED", "tagged failure"
    if _is_low_score(min_score, max_score):
        return "LOW_SCORE", f"score={min_score}"
    if min_score is not None:
        explicit_ok = True
    if not explicit_ok and assume_unmarked_failure:
        return "FAILED", "imported failure log record"
    return "OK", None


def _normalize_generic_record(
    obj: Mapping[str, Any],
    *,
    redactor: Redactor,
    max_score: Decimal | None,
    assume_unmarked_failure: bool = False,
) -> NormalizedFailureRecord:
    raw_id = _extract_first_key(
        obj, ("trace_id", "traceId", "request_id", "requestId", "run_id", "id", "case_key")
    )
    clean_tid = _sanitize_identifier(raw_id, redactor)
    clean_sid = _sanitize_identifier(obj.get("span_id") or obj.get("spanId"), redactor)
    raw_input = _extract_first_key(obj, _INPUT_KEYS)
    if raw_input is None and "messages" in obj:
        raw_input = {"messages": obj["messages"]}
    raw_output = _extract_first_key(obj, _OUTPUT_KEYS)

    redacted_input = _redact_and_bound(raw_input, redactor)
    redacted_output = _redact_and_bound(raw_output, redactor)

    if clean_tid:
        rec_id = clean_tid
    else:
        canonical_seed = json.dumps(
            {"in": redacted_input, "out": redacted_output, "name": obj.get("name")},
            sort_keys=True,
            ensure_ascii=False,
            default=str,
        )
        rec_id = f"rec-{hashlib.sha256(canonical_seed.encode('utf-8')).hexdigest()[:16]}"

    raw_tags = obj.get("tags") if "tags" in obj else obj.get("labels")
    tags_list: list[str] = []
    if isinstance(raw_tags, list):
        for t in raw_tags:
            rt = _redact_short_str(str(t), redactor, 64) if t is not None else None
            if rt and rt not in tags_list:
                tags_list.append(rt)
            if len(tags_list) >= _MAX_TAGS:
                break

    min_score = _extract_generic_min_score(obj)
    status, summary = _classify_generic_status(
        obj,
        tags=tags_list,
        min_score=min_score,
        max_score=max_score,
        assume_unmarked_failure=assume_unmarked_failure,
    )
    lat = _to_decimal(obj.get("latency_ms") if "latency_ms" in obj else obj.get("duration_ms"))
    ts = _parse_timestamp(_extract_first_key(obj, ("timestamp", "created_at", "time")))
    raw_name = _extract_first_key(obj, ("name", "span_name", "operation", "endpoint", "route"))
    ext_url = _safe_external_url(
        obj.get("external_trace_url") or obj.get("trace_url"), redactor
    )

    raw_meta = obj.get("metadata") if isinstance(obj.get("metadata"), Mapping) else {}
    merged_meta: dict[str, Any] = dict(raw_meta)
    for k, v in obj.items():
        if k not in _IGNORED_META_KEYS and k != "metadata" and len(merged_meta) < 24:
            merged_meta[str(k)] = v
    red_meta = _redact_and_bound(merged_meta, redactor)

    return NormalizedFailureRecord(
        record_id=rec_id,
        trace_id=clean_tid,
        span_id=clean_sid,
        source_format="jsonl",
        name=_redact_short_str(str(raw_name), redactor, 160) if raw_name is not None else None,
        status=status,
        is_failure=status != "OK",
        failure_summary=_redact_short_str(summary, redactor, 500),
        input_payload=redacted_input,
        observed_output=redacted_output,
        observed_tools=_normalize_generic_tools(_extract_first_key(obj, _TOOL_KEYS), redactor),
        retrieved_contexts=_normalize_generic_contexts(_extract_first_key(obj, _CONTEXT_KEYS), redactor),
        score=min_score,
        latency_ms=lat,
        tags=tuple(tags_list),
        timestamp=ts,
        external_trace_url=ext_url,
        metadata=red_meta if isinstance(red_meta, dict) else {},
    )


def _decode_raw_text(raw_payload: bytes | str) -> str:
    if isinstance(raw_payload, bytes):
        if len(raw_payload) > FAILURE_LOG_MAX_BYTES:
            raise ServiceError(413, "TOO_LARGE", "Failure log payload exceeds 4 MiB limit")
        try:
            text = raw_payload.decode("utf-8")
        except UnicodeDecodeError:
            raise invalid("Failure log payload must be valid UTF-8") from None
    elif isinstance(raw_payload, str):
        if len(raw_payload.encode("utf-8")) > FAILURE_LOG_MAX_BYTES:
            raise ServiceError(413, "TOO_LARGE", "Failure log payload exceeds 4 MiB limit")
        text = raw_payload
    else:
        raise invalid("Failure log payload must be UTF-8 text or bytes")
    stripped = text.strip()
    if not stripped:
        raise invalid("Failure log payload must not be empty")
    return stripped


def _spans_to_format_and_list(
    raw_spans: Sequence[Any], format_hint: FailureLogFormatHint
) -> tuple[FailureLogFormat, list[_ParsedSpan], list[Mapping[str, Any]]]:
    if len(raw_spans) > MAX_RAW_SPANS_OR_RECORDS:
        raise invalid(f"Failure log batch exceeds {MAX_RAW_SPANS_OR_RECORDS} spans limit")
    spans = [
        _parse_single_span(sp, resource_attrs={}, scope_name=None, fallback_idx=i + 1)
        for i, sp in enumerate(raw_spans)
        if isinstance(sp, Mapping)
    ]
    has_oi = format_hint == "openinference_json" or any(s.has_openinference for s in spans)
    return ("openinference_json" if has_oi else "otlp_json"), spans, []


def _parse_json_doc(
    doc: Any, format_hint: FailureLogFormatHint
) -> tuple[FailureLogFormat, list[_ParsedSpan], list[Mapping[str, Any]]]:
    if isinstance(doc, Mapping) and ("resourceSpans" in doc or "resource_spans" in doc):
        spans = _extract_otlp_spans_from_doc(doc)
        has_oi = format_hint == "openinference_json" or any(s.has_openinference for s in spans)
        return ("openinference_json" if has_oi else "otlp_json"), spans, []
    if isinstance(doc, Mapping) and isinstance(doc.get("spans"), list):
        return _spans_to_format_and_list(doc["spans"], format_hint)
    if isinstance(doc, list):
        if len(doc) > MAX_RAW_SPANS_OR_RECORDS:
            raise invalid(f"Failure log batch exceeds {MAX_RAW_SPANS_OR_RECORDS} records limit")
        is_spans = format_hint in ("otlp_json", "openinference_json") or (
            bool(doc) and all(_is_span_like(x) for x in doc[:8] if isinstance(x, Mapping))
        )
        if is_spans:
            return _spans_to_format_and_list(doc, format_hint)
        records = [item for item in doc if isinstance(item, Mapping)]
        if len(records) != len(doc):
            raise invalid("JSON failure log array items must be JSON objects")
        return "jsonl", [], records
    if isinstance(doc, Mapping):
        for w_key in _WRAPPER_LIST_KEYS:
            raw_list = doc.get(w_key)
            if isinstance(raw_list, list):
                if len(raw_list) > MAX_RAW_SPANS_OR_RECORDS:
                    raise invalid(f"Failure log batch exceeds {MAX_RAW_SPANS_OR_RECORDS} records limit")
                return "jsonl", [], [item for item in raw_list if isinstance(item, Mapping)]
        if format_hint in ("otlp_json", "openinference_json"):
            if not _is_span_like(doc):
                raise invalid(f"Payload does not match requested format '{format_hint}'")
            return _spans_to_format_and_list([doc], format_hint)
        return "jsonl", [], [doc]
    raise invalid("Failure log payload must be a JSON object, JSON array, or JSONL")


def _parse_jsonl_lines(
    text: str, format_hint: FailureLogFormatHint
) -> tuple[FailureLogFormat, list[_ParsedSpan], list[Mapping[str, Any]]]:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        raise invalid("Failure log payload must not be empty")
    if len(lines) > MAX_RAW_SPANS_OR_RECORDS:
        raise invalid(f"Failure log batch exceeds {MAX_RAW_SPANS_OR_RECORDS} JSONL lines limit")
    parsed_lines: list[Mapping[str, Any]] = []
    for idx, line in enumerate(lines, 1):
        try:
            item = json.loads(line)
        except ValueError:
            raise invalid(f"Invalid JSON on JSONL line {idx}") from None
        if not isinstance(item, Mapping):
            raise invalid(f"JSONL line {idx} must be a JSON object")
        parsed_lines.append(item)
    if format_hint == "auto" and all(_is_span_like(x) for x in parsed_lines[:8]):
        return _spans_to_format_and_list(parsed_lines, format_hint)
    return "jsonl", [], parsed_lines


def _parse_raw_documents(
    text: str,
    *,
    format_hint: FailureLogFormatHint,
) -> tuple[FailureLogFormat, list[_ParsedSpan], list[Mapping[str, Any]]]:
    """Decode text into either OTLP/OpenInference spans or generic log record dicts."""
    if format_hint != "jsonl":
        try:
            doc = json.loads(text)
        except ValueError:
            doc = None
        if doc is not None:
            return _parse_json_doc(doc, format_hint)
    if format_hint in ("otlp_json", "openinference_json"):
        raise invalid(f"Invalid JSON for format '{format_hint}'")
    return _parse_jsonl_lines(text, format_hint)


def _parse_sequence_payload(
    raw_payload: Sequence[Mapping[str, Any]], format_hint: FailureLogFormatHint
) -> tuple[FailureLogFormat, list[_ParsedSpan], list[Mapping[str, Any]]]:
    if not raw_payload:
        raise invalid("Failure log records list must not be empty")
    if len(raw_payload) > MAX_RAW_SPANS_OR_RECORDS:
        raise invalid(f"Failure log batch exceeds {MAX_RAW_SPANS_OR_RECORDS} records limit")
    raw_bytes_est = len(json.dumps(list(raw_payload), ensure_ascii=False, default=str).encode("utf-8"))
    if raw_bytes_est > FAILURE_LOG_MAX_BYTES:
        raise ServiceError(413, "TOO_LARGE", "Failure log payload exceeds 4 MiB limit")
    if all(_is_span_like(x) for x in list(raw_payload)[:8] if isinstance(x, Mapping)):
        return _spans_to_format_and_list(raw_payload, format_hint)
    return "jsonl", [], [item for item in raw_payload if isinstance(item, Mapping)]


def _filter_normalized_records(
    records: Sequence[NormalizedFailureRecord],
    *,
    failed_only: bool,
    tag: str | None,
    max_score: Decimal | None,
) -> list[NormalizedFailureRecord]:
    clean_tag = tag.strip() if isinstance(tag, str) and tag.strip() else None
    matched: list[NormalizedFailureRecord] = []
    for rec in records:
        if failed_only and not rec.is_failure:
            continue
        if clean_tag and clean_tag not in rec.tags:
            continue
        if max_score is not None and not rec.is_failure and not _is_low_score(rec.score, max_score):
            continue
        matched.append(rec)
    return matched


def parse_failure_logs(
    raw_payload: bytes | str | Sequence[Mapping[str, Any]],
    *,
    redactor: Redactor,
    format_hint: FailureLogFormatHint = "auto",
    failed_only: bool = False,
    max_score: Decimal | None = None,
    tag: str | None = None,
    limit: int = MAX_RETURNED_FAILURE_RECORDS,
) -> ParsedFailureBatch:
    """Normalize OTLP JSON, OpenInference, or JSONL/JSON logs into redacted T4/T5 observation records."""
    clamped_limit = max(1, min(int(limit), MAX_RETURNED_FAILURE_RECORDS))
    if isinstance(raw_payload, Sequence) and not isinstance(raw_payload, (bytes, str)):
        detected, spans, raw_records = _parse_sequence_payload(raw_payload, format_hint)
    else:
        detected, spans, raw_records = _parse_raw_documents(
            _decode_raw_text(raw_payload), format_hint=format_hint
        )

    if spans:
        by_trace: dict[str, list[_ParsedSpan]] = {}
        for sp in spans:
            by_trace.setdefault(sp.trace_id, []).append(sp)
        all_normalized = [
            _normalize_trace_group(tid, group, redactor=redactor, max_score=max_score)
            for tid, group in by_trace.items()
        ]
    else:
        all_normalized = [
            _normalize_generic_record(
                rec_map, redactor=redactor, max_score=max_score, assume_unmarked_failure=False
            )
            for rec_map in raw_records
        ]

    failed_count = sum(1 for r in all_normalized if r.is_failure)
    matched = _filter_normalized_records(
        all_normalized, failed_only=failed_only, tag=tag, max_score=max_score
    )
    truncated = len(matched) > clamped_limit
    warnings = (f"Showing first {clamped_limit} of {len(matched)} matching records.",) if truncated else ()
    return ParsedFailureBatch(
        detected_format=detected,
        total_parsed=len(all_normalized),
        failed_count=failed_count,
        matched_count=len(matched),
        truncated=truncated,
        records=tuple(matched[:clamped_limit]),
        warnings=warnings,
    )


__all__ = [
    "FAILURE_LOG_MAX_BYTES",
    "MAX_RAW_SPANS_OR_RECORDS",
    "MAX_RETURNED_FAILURE_RECORDS",
    "FailureLogFormat",
    "FailureLogFormatHint",
    "NormalizedFailureRecord",
    "NormalizedFailureStatus",
    "ParsedFailureBatch",
    "parse_failure_logs",
]
