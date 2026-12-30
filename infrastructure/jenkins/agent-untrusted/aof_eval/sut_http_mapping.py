"""Zero-code SUT HTTP request templating, preset expansion, auth headers, and JSON response extraction."""

from __future__ import annotations

import copy
import json
import os
import re
from typing import Any, Mapping

from .common import (
    TRACE_ID_RE,
    _DOT_PATH_RE,
    _MISSING,
    _SECRET_FIELD_RE,
    _SESSION_FIELD_RE,
    _extract_nonneg_decimal,
    _extract_usage_telemetry,
    _normalize_tool_calls,
    _resolve_dot_path,
)

SUT_HTTP_PRESETS = frozenset(
    {"passthrough", "openai_chat", "langserve_invoke", "dify_chat", "custom"}
)
SUT_HTTP_METHODS = frozenset({"POST", "PUT"})
SUT_HTTP_KEYS = frozenset(
    {
        "preset",
        "method",
        "headers",
        "auth_header",
        "auth_scheme",
        "auth_env",
        "input_prompt_path",
        "request_template",
        "output_path",
        "contexts_path",
        "context_text_field",
        "tools_path",
        "usage_path",
        "trace_id_path",
        "session_id_field",
        "response_session_id_path",
    }
)
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_AUTH_ENV_RE = re.compile(r"^AOF_SUT_[A-Z0-9_]{1,48}$")
_FORBIDDEN_HEADER_NAMES = frozenset(
    {"host", "content-length", "transfer-encoding", "connection", "upgrade"}
)
_SECRET_VAL_RE = re.compile(
    r"(?:^\s*(?:Bearer|Basic|Token)\s+\S+|sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{16,}|aof_tok_[A-Za-z0-9_-]{12,})",
    re.IGNORECASE,
)
_TOKEN_EXACT_RE = re.compile(r"^\{\{([A-Za-z0-9_.-]+)(?::-([^}]*))?\}\}$")
_TOKEN_INLINE_RE = re.compile(r"\{\{([A-Za-z0-9_.-]+)(?::-([^}]*))?\}\}")

PRESET_DEFAULTS: dict[str, dict[str, Any]] = {
    "openai_chat": {
        "request_template": {
            "model": "{{input.model:-default}}",
            "messages": "{{messages}}",
        },
        "output_path": "choices.0.message.content",
        "tools_path": "choices.0.message.tool_calls",
        "usage_path": "usage",
        "trace_id_path": "id",
    },
    "langserve_invoke": {
        "request_template": {
            "input": "{{input_json}}",
            "config": {"configurable": {"session_id": "{{session_id}}"}},
        },
        "output_path": "output",
        "trace_id_path": "metadata.run_id",
    },
    "dify_chat": {
        "request_template": {
            "inputs": {},
            "query": "{{prompt}}",
            "response_mode": "blocking",
            "user": "{{session_id}}",
            "conversation_id": "{{server_session_id}}",
        },
        "output_path": "answer",
        "contexts_path": "metadata.retriever_resources",
        "context_text_field": "content",
        "usage_path": "metadata.usage",
        "trace_id_path": "message_id",
        "response_session_id_path": "conversation_id",
    },
}


def _validate_dot_path(raw: Any, field_name: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not _DOT_PATH_RE.fullmatch(raw):
        raise ValueError(f"INVALID_SUT_HTTP:{field_name}")
    parts = raw.split(".")
    if len(parts) > 8 or any(len(p) > 128 for p in parts):
        raise ValueError(f"INVALID_SUT_HTTP:{field_name}")
    if any(p.isdigit() and int(p) > 32 for p in parts):
        raise ValueError(f"INVALID_SUT_HTTP:{field_name}")
    return raw


def _validate_template_node(node: Any, depth: int = 0) -> None:
    if depth > 6:
        raise ValueError("INVALID_SUT_HTTP:request_template_depth")
    if node is None or isinstance(node, (bool, int, float, str)):
        if isinstance(node, float) and (node != node or node in (float("inf"), float("-inf"))):
            raise ValueError("INVALID_SUT_HTTP:request_template_nan")
        return
    if isinstance(node, list):
        if len(node) > 64:
            raise ValueError("INVALID_SUT_HTTP:request_template_len")
        for item in node:
            _validate_template_node(item, depth + 1)
        return
    if isinstance(node, Mapping):
        if len(node) > 64:
            raise ValueError("INVALID_SUT_HTTP:request_template_len")
        for k, val in node.items():
            if not isinstance(k, str) or not 1 <= len(k) <= 128:
                raise ValueError("INVALID_SUT_HTTP:request_template_key")
            _validate_template_node(val, depth + 1)
        return
    raise ValueError("INVALID_SUT_HTTP:request_template_type")


def _validate_headers_and_auth(raw: Mapping[str, Any], out: dict[str, Any]) -> None:
    headers = raw.get("headers")
    if headers is not None:
        if not isinstance(headers, Mapping) or len(headers) > 16:
            raise ValueError("INVALID_SUT_HTTP:headers")
        clean_hdrs: dict[str, str] = {}
        for k, v in headers.items():
            if (
                not isinstance(k, str)
                or not _HEADER_NAME_RE.fullmatch(k)
                or k.lower() in _FORBIDDEN_HEADER_NAMES
                or _SECRET_FIELD_RE.search(k)
            ):
                raise ValueError(f"INVALID_SUT_HTTP:headers:{k}")
            if (
                not isinstance(v, str)
                or len(v) > 512
                or any(ord(c) < 32 or ord(c) == 127 for c in v)
                or _SECRET_VAL_RE.search(v)
            ):
                raise ValueError(f"INVALID_SUT_HTTP:headers_value:{k}")
            clean_hdrs[k] = v
        out["headers"] = clean_hdrs

    auth_env = raw.get("auth_env")
    if auth_env is not None:
        if not isinstance(auth_env, str) or not _AUTH_ENV_RE.fullmatch(auth_env):
            raise ValueError("INVALID_SUT_HTTP:auth_env")
        out["auth_env"] = auth_env
    auth_hdr = raw.get("auth_header")
    if auth_hdr is not None:
        if (
            not isinstance(auth_hdr, str)
            or not _HEADER_NAME_RE.fullmatch(auth_hdr)
            or auth_hdr.lower() in _FORBIDDEN_HEADER_NAMES
        ):
            raise ValueError("INVALID_SUT_HTTP:auth_header")
        out["auth_header"] = auth_hdr
    auth_scheme = raw.get("auth_scheme")
    if auth_scheme is not None:
        if (
            not isinstance(auth_scheme, str)
            or len(auth_scheme) > 32
            or any(ord(c) < 32 or ord(c) == 127 or c == " " for c in auth_scheme)
        ):
            raise ValueError("INVALID_SUT_HTTP:auth_scheme")
        out["auth_scheme"] = auth_scheme


def _apply_request_template(
    raw: Mapping[str, Any],
    out: dict[str, Any],
    *,
    preset: Any,
    sut_protocol: str,
) -> None:
    if "request_template" in raw and raw["request_template"] is not None:
        tpl = raw["request_template"]
        if not isinstance(tpl, (Mapping, list)):
            raise ValueError("INVALID_SUT_HTTP:request_template")
        _validate_template_node(tpl)
        if len(json.dumps(tpl, ensure_ascii=False)) > 8192:
            raise ValueError("INVALID_SUT_HTTP:request_template_size")
        out["request_template"] = copy.deepcopy(tpl)

    req_tpl = out.get("request_template")
    if sut_protocol == "sse" and isinstance(req_tpl, dict):
        if preset == "openai_chat":
            req_tpl.setdefault("stream", True)
        elif preset == "dify_chat" and raw.get("request_template") is None:
            req_tpl["response_mode"] = "streaming"


def normalize_sut_http_config(
    config: Mapping[str, Any], *, sut_protocol: str = "auto"
) -> dict[str, Any]:
    """Validate optional `sut_http` config and merge built-in preset defaults."""
    raw = config.get("sut_http")
    if raw is None:
        return {}
    if not isinstance(raw, Mapping) or (set(raw.keys()) - SUT_HTTP_KEYS):
        raise ValueError("INVALID_SUT_HTTP_KEYS")

    preset = raw.get("preset")
    if preset is not None and (not isinstance(preset, str) or preset not in SUT_HTTP_PRESETS):
        raise ValueError(f"INVALID_SUT_HTTP:preset:{preset!r}")

    out: dict[str, Any] = copy.deepcopy(PRESET_DEFAULTS.get(str(preset or ""), {}))
    if preset:
        out["preset"] = preset

    method = raw.get("method")
    if method is not None:
        if not isinstance(method, str) or method not in SUT_HTTP_METHODS:
            raise ValueError(f"INVALID_SUT_HTTP:method:{method!r}")
        out["method"] = method

    _validate_headers_and_auth(raw, out)
    _apply_request_template(raw, out, preset=preset, sut_protocol=sut_protocol)

    for path_key in (
        "input_prompt_path",
        "output_path",
        "contexts_path",
        "context_text_field",
        "tools_path",
        "usage_path",
        "trace_id_path",
        "response_session_id_path",
    ):
        parsed = _validate_dot_path(raw.get(path_key), path_key)
        if parsed is not None:
            out[path_key] = parsed

    session_field = raw.get("session_id_field")
    if session_field is not None:
        if (
            not isinstance(session_field, str)
            or not _SESSION_FIELD_RE.fullmatch(session_field)
            or _SECRET_FIELD_RE.search(session_field)
        ):
            raise ValueError("INVALID_SUT_HTTP:session_id_field")
        out["session_id_field"] = session_field
    return out


def resolve_sut_request_headers(
    sut_http: Mapping[str, Any] | None, *, sut_protocol: str
) -> tuple[dict[str, str] | None, str | None]:
    """Build outbound SUT HTTP headers and fail closed if a configured `auth_env` is missing."""
    cfg = sut_http or {}
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if sut_protocol == "sse":
        headers["Accept"] = "text/event-stream"
    elif sut_protocol == "json":
        headers["Accept"] = "application/json"
    custom = cfg.get("headers")
    if isinstance(custom, Mapping):
        for k, v in custom.items():
            headers[str(k)] = str(v)
    auth_env = cfg.get("auth_env")
    if isinstance(auth_env, str) and auth_env:
        secret_val = (os.environ.get(auth_env) or "").strip()
        if not secret_val:
            return None, f"SUT_MISSING_AUTH_ENV:{auth_env}"
        hdr_name = str(cfg.get("auth_header") or "Authorization")
        if "auth_scheme" in cfg and cfg["auth_scheme"] is not None:
            scheme = str(cfg["auth_scheme"])
        else:
            scheme = "Bearer" if hdr_name.lower() == "authorization" else ""
        headers[hdr_name] = f"{scheme} {secret_val}".strip() if scheme else secret_val
    return headers, None


def extract_prompt_text(input_json: Any, prompt_path: str | None = None) -> str:
    if isinstance(input_json, str):
        return input_json
    if isinstance(input_json, Mapping):
        if prompt_path:
            val = _resolve_dot_path(input_json, prompt_path)
            if val is not _MISSING and val is not None:
                return val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
        for key in ("question", "message", "query", "prompt", "input", "text", "content"):
            val = input_json.get(key)
            if isinstance(val, str) and val.strip():
                return val
        msgs = input_json.get("messages")
        if isinstance(msgs, list) and msgs:
            last = msgs[-1]
            if isinstance(last, Mapping) and isinstance(last.get("content"), str):
                return last["content"]
    return json.dumps(input_json, ensure_ascii=False)


def _resolve_placeholder_token(
    token_name: str, fallback: str | None, ctx_vars: Mapping[str, Any]
) -> Any:
    if token_name in ctx_vars:
        val = ctx_vars[token_name]
        if (val is None or val == "") and fallback is not None:
            return fallback
        return val
    if token_name.startswith("input."):
        sub_path = token_name[6:]
        val = _resolve_dot_path(ctx_vars.get("input_json"), sub_path)
        if val is _MISSING or val is None:
            return fallback if fallback is not None else None
        return val
    return fallback if fallback is not None else ""


def _render_template_node(node: Any, ctx_vars: Mapping[str, Any]) -> Any:
    if isinstance(node, str):
        exact = _TOKEN_EXACT_RE.fullmatch(node)
        if exact:
            return _resolve_placeholder_token(exact.group(1), exact.group(2), ctx_vars)
        if "{{" in node and "}}" in node:
            return _TOKEN_INLINE_RE.sub(
                lambda m: str(
                    _resolve_placeholder_token(m.group(1), m.group(2), ctx_vars) or ""
                ),
                node,
            )
        return node
    if isinstance(node, list):
        return [_render_template_node(item, ctx_vars) for item in node]
    if isinstance(node, Mapping):
        return {str(k): _render_template_node(v, ctx_vars) for k, v in node.items()}
    return node


def build_sut_request_payload(
    input_json: Any,
    *,
    sut_http: Mapping[str, Any] | None,
    sut_sse: Mapping[str, Any] | None = None,
    case_key: str = "",
    session_id: str = "",
    server_session_id: str = "",
    turn_index: int = 1,
    history: list[dict[str, Any]] | None = None,
    prompt_override: str | None = None,
    multiturn_default_payload: Mapping[str, Any] | None = None,
) -> Any:
    """Render single-turn or multi-turn SUT request payload according to `sut_http`."""
    cfg = sut_http or {}
    tpl = cfg.get("request_template")
    if tpl is None:
        if multiturn_default_payload is not None:
            return dict(multiturn_default_payload)
        session_field = cfg.get("session_id_field") or (sut_sse or {}).get("session_id_field")
        if (
            isinstance(session_field, str)
            and session_id
            and isinstance(input_json, Mapping)
            and session_field not in input_json
        ):
            return {**dict(input_json), session_field: server_session_id or session_id}
        return input_json

    prompt = (
        prompt_override
        if prompt_override is not None
        else extract_prompt_text(input_json, cfg.get("input_prompt_path"))
    )
    hist_list = list(history or ())
    if not hist_list and isinstance(input_json, Mapping):
        raw_hist = input_json.get("history")
        if isinstance(raw_hist, list):
            hist_list = [dict(m) for m in raw_hist if isinstance(m, Mapping)]
    if not hist_list and isinstance(input_json, Mapping) and isinstance(input_json.get("messages"), list) and prompt_override is None:
        messages = [dict(m) for m in input_json["messages"] if isinstance(m, Mapping)]
    else:
        messages = [*hist_list, {"role": "user", "content": prompt}]

    ctx_vars = {
        "input_json": input_json,
        "prompt": prompt,
        "messages": messages,
        "history": hist_list,
        "session_id": server_session_id or session_id,
        "client_session_id": session_id,
        "server_session_id": server_session_id,
        "case_key": case_key,
        "turn_index": turn_index,
    }
    return _render_template_node(tpl, ctx_vars)


def _extract_contexts_list(
    decoded: Any, contexts_path: str | None, text_field: str | None
) -> list[str] | None:
    if contexts_path:
        raw_ctx = _resolve_dot_path(decoded, contexts_path)
        if raw_ctx is _MISSING or raw_ctx is None:
            return None
    elif isinstance(decoded, Mapping):
        raw_ctx = decoded.get("retrieved_contexts")
    else:
        return None
    if not isinstance(raw_ctx, list):
        return None
    out: list[str] = []
    for item in raw_ctx:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, Mapping):
            if text_field:
                sub = _resolve_dot_path(item, text_field)
                if sub is not _MISSING and sub is not None:
                    out.append(str(sub))
                    continue
            for cand in ("content", "page_content", "text", "snippet"):
                if isinstance(item.get(cand), str):
                    out.append(item[cand])
                    break
            else:
                out.append(json.dumps(item, ensure_ascii=False))
        elif item is not None:
            out.append(str(item))
    return out


def extract_mapped_json_response(
    decoded: Any,
    resp_headers: Mapping[str, str],
    sut_http: Mapping[str, Any] | None,
    *,
    trace_hdr: str | None,
) -> tuple[
    Any,
    list[dict[str, Any]] | None,
    list[str] | None,
    str | None,
    str | None,
    dict[str, Any],
    str | None,
]:
    """Extract (actual_output, tools, contexts, trace_id, err, telemetry, server_session_id)."""
    cfg = sut_http or {}
    empty_tel = {
        "prompt_tokens": None,
        "completion_tokens": None,
        "total_tokens": None,
        "cost_usd": None,
        "ttft_ms": None,
    }

    tools_path = cfg.get("tools_path")
    if tools_path:
        raw_tools = _resolve_dot_path(decoded, tools_path)
        if raw_tools is _MISSING:
            raw_tools = None
    else:
        raw_tools = decoded.get("actual_tools") if isinstance(decoded, Mapping) else None
    tools, tool_err = _normalize_tool_calls(raw_tools)
    if tool_err:
        return None, None, None, None, tool_err, empty_tel, None

    output_path = cfg.get("output_path")
    if output_path:
        actual = _resolve_dot_path(decoded, output_path)
        if actual is _MISSING:
            return None, None, None, None, "SUT_MISSING_OUTPUT_PATH", empty_tel, None
        if actual is None and tools:
            actual = ""
    else:
        actual = decoded.get("actual_output", decoded) if isinstance(decoded, Mapping) else decoded

    contexts = _extract_contexts_list(
        decoded, cfg.get("contexts_path"), cfg.get("context_text_field")
    )

    trace_path = cfg.get("trace_id_path")
    if trace_path:
        raw_trace = _resolve_dot_path(decoded, trace_path)
        body_trace = raw_trace if isinstance(raw_trace, str) else None
    else:
        body_trace = (
            decoded.get("trace_id")
            if isinstance(decoded, Mapping) and isinstance(decoded.get("trace_id"), str)
            else None
        )
    trace_id = trace_hdr or body_trace
    if trace_id is not None and not TRACE_ID_RE.fullmatch(trace_id):
        trace_id = None

    usage_target: Any = decoded
    usage_path = cfg.get("usage_path")
    if usage_path:
        resolved_usage = _resolve_dot_path(decoded, usage_path)
        if isinstance(resolved_usage, Mapping):
            usage_target = {"usage": resolved_usage}
            if (
                "cost_usd" not in resolved_usage
                and "total_price" in resolved_usage
                and str(resolved_usage.get("currency") or "USD").upper() == "USD"
            ):
                dec_price = _extract_nonneg_decimal(resolved_usage.get("total_price"))
                if dec_price is not None:
                    usage_target["cost_usd"] = dec_price
    telemetry = {**_extract_usage_telemetry(usage_target, resp_headers), "ttft_ms": None}

    server_sid: str | None = None
    sid_path = cfg.get("response_session_id_path")
    if sid_path:
        raw_sid = _resolve_dot_path(decoded, sid_path)
        if isinstance(raw_sid, str) and raw_sid.strip():
            server_sid = raw_sid.strip()[:128]
    return actual, tools, contexts, trace_id, None, telemetry, server_sid
