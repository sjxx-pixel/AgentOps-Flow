"""Bounded, incremental W3C SSE (text/event-stream) SUT response parser."""

from __future__ import annotations

from decimal import Decimal
import json
import time
from typing import Any, Mapping

from .common import (
    MAX_SSE_EVENTS,
    MAX_SUT_RESPONSE_BYTES,
    TRACE_ID_RE,
    _DEFAULT_SSE_DELTA_EVENTS,
    _DEFAULT_SSE_DONE_EVENTS,
    _DEFAULT_SSE_DONE_SENTINEL,
    _DEFAULT_SSE_ERROR_EVENTS,
    _DOT_PATH_RE,
    _MAX_INT32,
    _MISSING,
    _SECRET_FIELD_RE,
    _SESSION_FIELD_RE,
    _SSE_EVENT_NAME_RE,
    _SUT_PROTOCOLS,
    _SUT_SSE_KEYS,
    _extract_usage_telemetry,
    _normalize_tool_calls,
    _resolve_dot_path,
    _truncate_text,
)

def _validate_sse_event_list(raw: Any, *, field_name: str, min_items: int) -> list[str] | None:
    if raw is None:
        return None
    if not isinstance(raw, list) or len(raw) < min_items or len(raw) > 16:
        raise ValueError(f"INVALID_SUT_SSE:{field_name}")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not _SSE_EVENT_NAME_RE.fullmatch(item):
            raise ValueError(f"INVALID_SUT_SSE:{field_name}")
        out.append(item)
    return out


def _validate_sse_dot_path(raw: Any, *, field_name: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not _DOT_PATH_RE.fullmatch(raw):
        raise ValueError(f"INVALID_SUT_SSE:{field_name}")
    parts = raw.split(".")
    if len(parts) > 8 or any(len(p) > 128 for p in parts):
        raise ValueError(f"INVALID_SUT_SSE:{field_name}")
    if any(p.isdigit() and int(p) > 32 for p in parts):
        raise ValueError(f"INVALID_SUT_SSE:{field_name}")
    return raw


def _normalize_sut_protocol_config(config: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    raw_proto = config.get("sut_protocol")
    if raw_proto is None:
        protocol = "auto"
    elif isinstance(raw_proto, str) and raw_proto in _SUT_PROTOCOLS:
        protocol = raw_proto
    else:
        raise ValueError(f"INVALID_SUT_PROTOCOL:{raw_proto!r}")

    raw_sse = config.get("sut_sse")
    if raw_sse is None:
        return protocol, {}
    if protocol == "json":
        raise ValueError("SUT_SSE_DISALLOWED_FOR_JSON")
    if not isinstance(raw_sse, Mapping) or (set(raw_sse.keys()) - _SUT_SSE_KEYS):
        raise ValueError("INVALID_SUT_SSE_KEYS")

    sse: dict[str, Any] = {}
    for ev_key, min_items in (("delta_events", 1), ("done_events", 0), ("error_events", 0)):
        parsed_ev = _validate_sse_event_list(
            raw_sse.get(ev_key), field_name=ev_key, min_items=min_items
        )
        if parsed_ev is not None:
            sse[ev_key] = parsed_ev
    for path_key in (
        "text_path",
        "final_output_path",
        "contexts_path",
        "context_text_field",
        "tools_path",
        "usage_path",
    ):
        parsed_path = _validate_sse_dot_path(raw_sse.get(path_key), field_name=path_key)
        if parsed_path is not None:
            sse[path_key] = parsed_path

    sentinel = raw_sse.get("done_sentinel")
    if sentinel is not None:
        if (
            not isinstance(sentinel, str)
            or not 1 <= len(sentinel) <= 64
            or any(ord(c) < 32 or ord(c) == 127 for c in sentinel)
        ):
            raise ValueError("INVALID_SUT_SSE:done_sentinel")
        sse["done_sentinel"] = sentinel

    session_field = raw_sse.get("session_id_field")
    if session_field is not None:
        if (
            not isinstance(session_field, str)
            or not _SESSION_FIELD_RE.fullmatch(session_field)
            or _SECRET_FIELD_RE.search(session_field)
        ):
            raise ValueError("INVALID_SUT_SSE:session_id_field")
        sse["session_id_field"] = session_field
    return protocol, sse


def _set_resp_socket_timeout(resp: Any, remaining: float) -> None:
    try:
        raw_fp = getattr(resp, "fp", None)
        sock = getattr(getattr(raw_fp, "raw", None), "_sock", None)
        if sock is not None and hasattr(sock, "settimeout"):
            sock.settimeout(max(0.01, remaining))
    except (AttributeError, OSError):
        pass


def _read_resp_chunk(resp: Any, size: int = 8192) -> bytes:
    read1 = getattr(resp, "read1", None)
    if callable(read1):
        return read1(size)
    return resp.read(size)


def _read_bounded_body(resp: Any, *, deadline: float, max_bytes: int) -> tuple[bytes | None, str | None]:
    buf = bytearray()
    while True:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            return None, "SUT_TIMEOUT"
        _set_resp_socket_timeout(resp, remaining)
        chunk = _read_resp_chunk(resp, min(16384, max_bytes + 1 - len(buf)))
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > max_bytes:
            return None, "SUT_RESPONSE_TOO_LARGE"
        if time.perf_counter() > deadline:
            return None, "SUT_TIMEOUT"
    return bytes(buf), None


def _pop_next_sse_line(buf: bytearray) -> bytes | None:
    nl = buf.find(b"\n")
    cr = buf.find(b"\r")
    if nl == -1 and cr == -1:
        return None
    if cr != -1 and (nl == -1 or cr < nl):
        if cr == len(buf) - 1:
            return None
        step = 2 if buf[cr + 1] == 10 else 1
        raw_line = bytes(buf[:cr])
        del buf[: cr + step]
        return raw_line
    raw_line = bytes(buf[:nl])
    del buf[: nl + 1]
    return raw_line


def _iter_bounded_sse_lines(
    resp: Any, *, deadline: float, max_bytes: int
):
    """Yield decoded W3C SSE lines incrementally with wall-clock deadline & byte cap."""
    buf = bytearray()
    total_bytes = 0
    first_line = True

    def _decode_line(raw_line: bytes) -> str:
        nonlocal first_line
        try:
            text = raw_line.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("SUT_SSE_INVALID_UTF8") from exc
        if first_line:
            first_line = False
            if text.startswith("\ufeff"):
                text = text[1:]
        return text

    while True:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            raise TimeoutError("SUT_TIMEOUT")
        _set_resp_socket_timeout(resp, remaining)
        chunk = _read_resp_chunk(resp, 8192)
        if not chunk:
            break
        total_bytes += len(chunk)
        if total_bytes > max_bytes:
            raise OverflowError("SUT_RESPONSE_TOO_LARGE")
        buf.extend(chunk)
        while (raw_line := _pop_next_sse_line(buf)) is not None:
            yield _decode_line(raw_line)
        if time.perf_counter() > deadline:
            raise TimeoutError("SUT_TIMEOUT")

    if buf:
        yield _decode_line(bytes(buf[:-1] if buf[-1] == 13 else buf))


def _merge_usage_dict(acc: dict[str, Any], candidate: Mapping[str, Any]) -> None:
    for key in ("prompt_tokens", "completion_tokens", "total_tokens", "cost_usd"):
        val = candidate.get(key)
        if val is not None:
            acc[key] = val


def _extract_sse_delta_text(parsed: Any, payload: str, *, text_path: str | None) -> str | None:
    if text_path:
        val = _resolve_dot_path(parsed, text_path)
        return val if isinstance(val, str) else None
    if isinstance(parsed, Mapping):
        choices = parsed.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], Mapping):
            delta = choices[0].get("delta")
            if isinstance(delta, Mapping) and isinstance(delta.get("content"), str):
                return delta["content"]
        delta_obj = parsed.get("delta")
        if isinstance(delta_obj, Mapping) and isinstance(delta_obj.get("text"), str):
            return delta_obj["text"]
        for key in ("text", "content", "delta", "token", "chunk"):
            if isinstance(parsed.get(key), str):
                return parsed[key]
        return None
    if parsed is _MISSING:
        return payload
    return None


def _extract_sse_contexts(
    parsed: Any,
    event_name: str,
    *,
    contexts_path: str | None,
    context_text_field: str | None,
) -> list[str] | None:
    raw_list: Any = _MISSING
    if contexts_path:
        raw_list = _resolve_dot_path(parsed, contexts_path)
    elif isinstance(parsed, Mapping):
        for key in ("retrieved_contexts", "contexts", "sources", "citations"):
            if key in parsed and isinstance(parsed[key], list):
                raw_list = parsed[key]
                break
    elif isinstance(parsed, list) and event_name in (
        "sources",
        "context",
        "contexts",
        "retrieval",
        "citations",
    ):
        raw_list = parsed
    if not isinstance(raw_list, list):
        return None
    out: list[str] = []
    for item in raw_list:
        if isinstance(item, str):
            if item.strip():
                out.append(item)
        elif isinstance(item, Mapping):
            if context_text_field:
                val = _resolve_dot_path(item, context_text_field)
                if val is not _MISSING and val is not None:
                    text = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
                    if text.strip():
                        out.append(text)
            else:
                picked = next(
                    (
                        item[k]
                        for k in ("snippet", "text", "content", "chunk", "quote", "title")
                        if isinstance(item.get(k), str) and item[k].strip()
                    ),
                    None,
                )
                out.append(picked if picked is not None else json.dumps(item, ensure_ascii=False))
    return out


def _normalize_sse_tool_entry(item: Any) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(item, Mapping):
        return None, "INVALID_TOOL_OBSERVATION"
    if isinstance(item.get("function"), Mapping):
        fn = item["function"]
        raw_name = fn.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            return None, "INVALID_TOOL_OBSERVATION"
        raw_args = fn.get("arguments")
        if isinstance(raw_args, str):
            try:
                parsed_args = json.loads(raw_args) if raw_args.strip() else {}
            except json.JSONDecodeError:
                return None, "INVALID_TOOL_OBSERVATION"
            if not isinstance(parsed_args, Mapping):
                return None, "INVALID_TOOL_OBSERVATION"
            args_dict = dict(parsed_args)
        elif raw_args is None:
            args_dict = {}
        elif isinstance(raw_args, Mapping):
            args_dict = dict(raw_args)
        else:
            return None, "INVALID_TOOL_OBSERVATION"
        return {"name": raw_name, "arguments": args_dict, "result": item.get("result")}, None
    norm, err = _normalize_tool_calls([item])
    if err or not norm:
        return None, err or "INVALID_TOOL_OBSERVATION"
    return norm[0], None


class _SseStreamAccumulator:
    """Stateful W3C SSE accumulator supporting OpenAI, Anthropic, and custom app event streams."""

    def __init__(self, sse_cfg: Mapping[str, Any]):
        self.delta_events = frozenset(sse_cfg.get("delta_events") or _DEFAULT_SSE_DELTA_EVENTS)
        self.done_events = frozenset(sse_cfg.get("done_events") or _DEFAULT_SSE_DONE_EVENTS)
        self.error_events = frozenset(sse_cfg.get("error_events") or _DEFAULT_SSE_ERROR_EVENTS)
        self.text_path: str | None = sse_cfg.get("text_path")
        self.final_output_path: str | None = sse_cfg.get("final_output_path")
        self.contexts_path: str | None = sse_cfg.get("contexts_path")
        self.context_text_field: str | None = sse_cfg.get("context_text_field")
        self.tools_path: str | None = sse_cfg.get("tools_path")
        self.usage_path: str | None = sse_cfg.get("usage_path")
        self.done_sentinel: str = str(sse_cfg.get("done_sentinel") or _DEFAULT_SSE_DONE_SENTINEL)

        self.saw_data = False
        self.chunks: list[str] = []
        self.final_output: Any = _MISSING
        self.contexts: list[str] | None = None
        self.explicit_tools: list[Any] | None = None
        self.tool_deltas: dict[int, dict[str, Any]] = {}
        self.usage: dict[str, Any] = {
            "prompt_tokens": None,
            "completion_tokens": None,
            "total_tokens": None,
            "cost_usd": None,
        }
        self.body_trace: str | None = None
        self.ttft_ms: Decimal | None = None
        self.error: str | None = None

    def _record_ttft(self, elapsed_ms: Decimal) -> None:
        if self.ttft_ms is None:
            self.ttft_ms = elapsed_ms

    def _extract_event_usage(self, parsed: Mapping[str, Any]) -> None:
        if self.usage_path:
            raw_u = _resolve_dot_path(parsed, self.usage_path)
            if isinstance(raw_u, Mapping):
                _merge_usage_dict(self.usage, _extract_usage_telemetry({"usage": raw_u}))
            return
        _merge_usage_dict(self.usage, _extract_usage_telemetry(parsed))
        msg_obj = parsed.get("message")
        if isinstance(msg_obj, Mapping):
            _merge_usage_dict(self.usage, _extract_usage_telemetry(msg_obj))

    def _handle_streaming_tool_delta(self, parsed: Mapping[str, Any], event_name: str) -> None:
        choices = parsed.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], Mapping):
            delta = choices[0].get("delta")
            raw_tcs = delta.get("tool_calls") if isinstance(delta, Mapping) else None
            if isinstance(raw_tcs, list):
                for tc in raw_tcs:
                    if not isinstance(tc, Mapping):
                        continue
                    idx = tc.get("index") if type(tc.get("index")) is int else len(self.tool_deltas)
                    slot = self.tool_deltas.setdefault(idx, {"name": "", "args_parts": [], "args_dict": None})
                    fn = tc.get("function") if isinstance(tc.get("function"), Mapping) else {}
                    if isinstance(fn.get("name"), str) and fn["name"]:
                        slot["name"] = fn["name"]
                    if isinstance(fn.get("arguments"), str):
                        slot["args_parts"].append(fn["arguments"])
        if event_name == "content_block_start":
            cb = parsed.get("content_block")
            if isinstance(cb, Mapping) and cb.get("type") == "tool_use" and isinstance(cb.get("name"), str):
                idx = parsed.get("index") if type(parsed.get("index")) is int else len(self.tool_deltas)
                init_in = cb.get("input") if isinstance(cb.get("input"), Mapping) else None
                self.tool_deltas[idx] = {
                    "name": cb["name"],
                    "args_parts": [],
                    "args_dict": dict(init_in) if init_in else None,
                }
        elif event_name == "content_block_delta":
            delta = parsed.get("delta")
            if isinstance(delta, Mapping) and delta.get("type") == "input_json_delta":
                idx = parsed.get("index") if type(parsed.get("index")) is int else 0
                if idx in self.tool_deltas and isinstance(delta.get("partial_json"), str):
                    self.tool_deltas[idx]["args_parts"].append(delta["partial_json"])

    def _collect_explicit_tools(self, parsed: Mapping[str, Any], event_name: str) -> None:
        if self.tools_path:
            raw_t = _resolve_dot_path(parsed, self.tools_path)
            if raw_t is _MISSING or raw_t is None:
                return
            if not isinstance(raw_t, list):
                self.error = "INVALID_TOOL_OBSERVATION"
                return
            if raw_t or self.explicit_tools is None:
                self.explicit_tools = list(raw_t)
            return
        for key in ("actual_tools", "tool_calls"):
            if key in parsed and parsed[key] is not None:
                if not isinstance(parsed[key], list):
                    self.error = "INVALID_TOOL_OBSERVATION"
                    return
                if parsed[key] or self.explicit_tools is None:
                    self.explicit_tools = list(parsed[key])
                return
        if event_name == "tool_call" and isinstance(parsed.get("name"), str):
            if self.explicit_tools is None:
                self.explicit_tools = []
            self.explicit_tools.append(dict(parsed))
        elif event_name == "tool_result":
            self._attach_tool_result(parsed)

    def _attach_tool_result(self, parsed: Mapping[str, Any]) -> None:
        if self.explicit_tools:
            target_name = parsed.get("name")
            for prev in reversed(self.explicit_tools):
                if isinstance(prev, dict) and prev.get("result") is None and (
                    not target_name or prev.get("name") == target_name
                ):
                    if "result" in parsed:
                        prev["result"] = parsed["result"]
                    if "error" in parsed:
                        prev["error"] = parsed["error"]
                    return
        if isinstance(parsed.get("name"), str):
            if self.explicit_tools is None:
                self.explicit_tools = []
            self.explicit_tools.append(dict(parsed))

    def _handle_done_event(self, parsed: Mapping[str, Any], elapsed_ms: Decimal) -> None:
        if self.final_output_path:
            val = _resolve_dot_path(parsed, self.final_output_path)
            if val is not _MISSING and val is not None:
                self.final_output = val
                self._record_ttft(elapsed_ms)
            return
        for key in ("actual_output", "answer", "output", "response", "text", "content"):
            val = parsed.get(key)
            if val is not None and val != "":
                self.final_output = val
                self._record_ttft(elapsed_ms)
                break

    def feed_event(self, event_name: str, payload: str, *, elapsed_ms: Decimal) -> bool:
        """Process one W3C SSE event. Returns True when stream should terminate immediately."""
        stripped = payload.strip()
        if stripped == self.done_sentinel:
            self.saw_data = True
            return True
        self.saw_data = True

        parsed: Any = _MISSING
        if stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                self.error = "SUT_SSE_INVALID_JSON"
                return True
        elif self.text_path and event_name in self.delta_events:
            self.error = "SUT_SSE_INVALID_JSON"
            return True

        if event_name in self.error_events or (
            event_name not in ("tool_call", "tool_result")
            and isinstance(parsed, Mapping)
            and bool(parsed.get("error"))
        ):
            if isinstance(parsed, Mapping):
                err_obj = parsed.get("error")
                msg = (
                    parsed.get("message")
                    or (err_obj.get("message") if isinstance(err_obj, Mapping) else err_obj)
                    or parsed
                )
            else:
                msg = payload
            self.error = f"SUT_SSE_ERROR:{_truncate_text(msg, 200)}"
            return True

        if isinstance(parsed, Mapping):
            self._extract_event_usage(parsed)
            if self.body_trace is None and isinstance(parsed.get("trace_id"), str):
                self.body_trace = parsed["trace_id"]
            self._handle_streaming_tool_delta(parsed, event_name)
            self._collect_explicit_tools(parsed, event_name)
            if self.error:
                return True

        if event_name in self.delta_events:
            piece = _extract_sse_delta_text(parsed, payload, text_path=self.text_path)
            if isinstance(piece, str) and piece:
                self.chunks.append(piece)
                self._record_ttft(elapsed_ms)

        if event_name in self.done_events and isinstance(parsed, Mapping):
            self._handle_done_event(parsed, elapsed_ms)

        ctx_list = _extract_sse_contexts(
            parsed,
            event_name,
            contexts_path=self.contexts_path,
            context_text_field=self.context_text_field,
        )
        if ctx_list is not None and (self.contexts is None or bool(ctx_list)):
            self.contexts = ctx_list
        return False

    def _finalize_tools(self) -> tuple[list[dict[str, Any]] | None, str | None]:
        raw_items: list[Any] = []
        if self.explicit_tools is not None:
            raw_items.extend(self.explicit_tools)
        elif self.tool_deltas:
            for idx in sorted(self.tool_deltas):
                slot = self.tool_deltas[idx]
                joined = "".join(slot["args_parts"]).strip()
                if joined:
                    try:
                        parsed_args = json.loads(joined)
                    except json.JSONDecodeError:
                        return None, "INVALID_TOOL_OBSERVATION"
                    if not isinstance(parsed_args, Mapping):
                        return None, "INVALID_TOOL_OBSERVATION"
                    args_dict = dict(parsed_args)
                else:
                    args_dict = dict(slot["args_dict"] or {})
                raw_items.append({"name": slot["name"], "arguments": args_dict, "result": None})
        else:
            return None, None
        normalized: list[dict[str, Any]] = []
        for item in raw_items:
            entry, err = _normalize_sse_tool_entry(item)
            if err or entry is None:
                return None, err or "INVALID_TOOL_OBSERVATION"
            normalized.append(entry)
        return normalized, None

    def finalize(
        self,
        resp_headers: Mapping[str, str],
        *,
        strict_sse: bool,
        trace_hdr: str | None,
    ) -> tuple[Any, list[dict[str, Any]] | None, list[str] | None, str | None, str | None, dict[str, Any]]:
        empty_tel = {
            "prompt_tokens": None,
            "completion_tokens": None,
            "total_tokens": None,
            "cost_usd": None,
            "ttft_ms": None,
        }
        if self.error:
            return None, None, None, None, self.error, empty_tel
        if not self.saw_data:
            return None, None, None, None, "SUT_INVALID_SSE" if strict_sse else "SUT_EMPTY_SSE_STREAM", empty_tel

        tools, tool_err = self._finalize_tools()
        if tool_err:
            return None, None, None, None, tool_err, empty_tel

        if self.final_output_path and self.final_output is not _MISSING:
            actual = self.final_output
        elif self.chunks:
            actual = "".join(self.chunks)
        elif self.final_output is not _MISSING:
            actual = self.final_output
        elif tools is not None:
            actual = ""
        else:
            return None, None, None, None, "SUT_EMPTY_SSE_STREAM", empty_tel

        hdr_tel = _extract_usage_telemetry({}, resp_headers)
        for key in ("prompt_tokens", "completion_tokens", "total_tokens", "cost_usd"):
            if self.usage[key] is None and hdr_tel[key] is not None:
                self.usage[key] = hdr_tel[key]
        if (
            self.usage["total_tokens"] is None
            and self.usage["prompt_tokens"] is not None
            and self.usage["completion_tokens"] is not None
        ):
            summed = self.usage["prompt_tokens"] + self.usage["completion_tokens"]
            if summed <= _MAX_INT32:
                self.usage["total_tokens"] = summed

        trace_id = trace_hdr or self.body_trace
        if trace_id is not None and not TRACE_ID_RE.fullmatch(trace_id):
            trace_id = None
        tel = {**self.usage, "ttft_ms": self.ttft_ms}
        return actual, tools, self.contexts, trace_id, None, tel


def _read_and_parse_sse_response(
    resp: Any,
    resp_headers: Mapping[str, str],
    *,
    started: float,
    deadline: float,
    sse_cfg: Mapping[str, Any],
    strict_sse: bool,
    trace_hdr: str | None,
) -> tuple[Any, list[dict[str, Any]] | None, list[str] | None, str | None, str | None, Decimal, dict[str, Any]]:
    empty_tel = {
        "prompt_tokens": None,
        "completion_tokens": None,
        "total_tokens": None,
        "cost_usd": None,
        "ttft_ms": None,
    }
    acc = _SseStreamAccumulator(sse_cfg)
    event_name = "message"
    data_lines: list[str] = []
    event_count = 0

    def _flush() -> bool:
        nonlocal event_name, data_lines, event_count
        if not data_lines:
            event_name = "message"
            return False
        event_count += 1
        if event_count > MAX_SSE_EVENTS:
            acc.error = "SUT_SSE_TOO_MANY_EVENTS"
            return True
        payload = "\n".join(data_lines)
        cur_event = event_name
        event_name = "message"
        data_lines = []
        elapsed_ms = Decimal(str((time.perf_counter() - started) * 1000.0))
        return acc.feed_event(cur_event, payload, elapsed_ms=elapsed_ms)

    try:
        for line in _iter_bounded_sse_lines(resp, deadline=deadline, max_bytes=MAX_SUT_RESPONSE_BYTES):
            if line == "":
                if _flush():
                    break
                continue
            if line.startswith(":"):
                continue
            field, sep, val = line.partition(":")
            if sep and val.startswith(" "):
                val = val[1:]
            if field == "event":
                event_name = val.strip() or "message"
            elif field == "data":
                data_lines.append(val)
        else:
            _flush()
    except TimeoutError:
        elapsed = Decimal(str((time.perf_counter() - started) * 1000.0))
        return None, None, None, None, "SUT_TIMEOUT", elapsed, empty_tel
    except OverflowError:
        elapsed = Decimal(str((time.perf_counter() - started) * 1000.0))
        return None, None, None, None, "SUT_RESPONSE_TOO_LARGE", elapsed, empty_tel
    except ValueError as exc:
        elapsed = Decimal(str((time.perf_counter() - started) * 1000.0))
        return None, None, None, None, str(exc), elapsed, empty_tel

    elapsed = Decimal(str((time.perf_counter() - started) * 1000.0))
    actual, tools, contexts, trace_id, err, tel = acc.finalize(
        resp_headers, strict_sse=strict_sse, trace_hdr=trace_hdr
    )
    return actual, tools, contexts, trace_id, err, elapsed, tel

