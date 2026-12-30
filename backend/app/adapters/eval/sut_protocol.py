"""Shared Control Plane validation for HTTP/SSE SUT protocol and zero-code mapping config."""

from __future__ import annotations

from collections.abc import Mapping
import json
import re
from typing import Any

from app.core.eval_policy import EvalIngestionError

ALLOWED_SUT_PROTOCOLS = frozenset({"auto", "json", "sse"})
ALLOWED_SUT_SSE_KEYS = frozenset(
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
ALLOWED_SUT_HTTP_PRESETS = frozenset(
    {"passthrough", "openai_chat", "langserve_invoke", "dify_chat", "custom"}
)
ALLOWED_SUT_HTTP_METHODS = frozenset({"POST", "PUT"})
ALLOWED_SUT_HTTP_KEYS = frozenset(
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
SUT_PROTOCOL_CONFIG_KEYS = frozenset({"sut_protocol", "sut_sse", "sut_http"})

_EVENT_NAME_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_JSON_PATH_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_-]*(?:\.(?:[A-Za-z_][A-Za-z0-9_-]*|\d+))*$"
)
_SESSION_FIELD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,63}$")
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_AUTH_ENV_RE = re.compile(r"^AOF_SUT_[A-Z0-9_]{1,48}$")
_FORBIDDEN_HEADER_NAMES = frozenset(
    {"host", "content-length", "transfer-encoding", "connection", "upgrade"}
)
_SECRET_KEY_RE = re.compile(
    r"(?:password|passwd|secret|api[_-]?key|token|authorization|private[_-]?key|credential)",
    re.IGNORECASE,
)
_SECRET_VAL_RE = re.compile(
    r"(?:^\s*(?:Bearer|Basic|Token)\s+\S+|sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{16,}|aof_tok_[A-Za-z0-9_-]{12,})",
    re.IGNORECASE,
)


def _validate_event_list(
    raw: Any, *, field_name: str, provider: str, min_items: int
) -> None:
    if raw is None:
        return
    if not isinstance(raw, list) or len(raw) < min_items or len(raw) > 16:
        raise EvalIngestionError(
            "ENGINE_SCHEMA_MISMATCH",
            f"Invalid {provider} sut_sse.{field_name}",
        )
    for item in raw:
        if not isinstance(item, str) or not _EVENT_NAME_RE.fullmatch(item):
            raise EvalIngestionError(
                "ENGINE_SCHEMA_MISMATCH",
                f"Invalid event name in {provider} sut_sse.{field_name}: {item!r}",
            )


def _validate_dot_path(
    raw: Any, *, field_name: str, provider: str, section: str = "sut_sse"
) -> None:
    if raw is None:
        return
    if not isinstance(raw, str) or not _JSON_PATH_RE.fullmatch(raw):
        raise EvalIngestionError(
            "ENGINE_SCHEMA_MISMATCH",
            f"Invalid {provider} {section}.{field_name}: {raw!r}",
        )
    parts = raw.split(".")
    if len(parts) > 8 or any(len(part) > 128 for part in parts):
        raise EvalIngestionError(
            "ENGINE_SCHEMA_MISMATCH",
            f"{provider} {section}.{field_name} exceeds depth or segment limit",
        )
    if any(part.isdigit() and int(part) > 32 for part in parts):
        raise EvalIngestionError(
            "ENGINE_SCHEMA_MISMATCH",
            f"{provider} {section}.{field_name} array index exceeds limit (32)",
        )


def _validate_template_tree(node: Any, *, depth: int, provider: str) -> None:
    if depth > 6:
        raise EvalIngestionError(
            "ENGINE_SCHEMA_MISMATCH",
            f"{provider} sut_http.request_template exceeds max nesting depth (6)",
        )
    if node is None or isinstance(node, (bool, int, float, str)):
        if isinstance(node, float) and (node != node or node in (float("inf"), float("-inf"))):
            raise EvalIngestionError(
                "ENGINE_SCHEMA_MISMATCH",
                f"{provider} sut_http.request_template contains non-finite number",
            )
        return
    if isinstance(node, list):
        if len(node) > 64:
            raise EvalIngestionError(
                "ENGINE_SCHEMA_MISMATCH",
                f"{provider} sut_http.request_template list exceeds 64 items",
            )
        for item in node:
            _validate_template_tree(item, depth=depth + 1, provider=provider)
        return
    if isinstance(node, Mapping):
        if len(node) > 64:
            raise EvalIngestionError(
                "ENGINE_SCHEMA_MISMATCH",
                f"{provider} sut_http.request_template object exceeds 64 keys",
            )
        for k, val in node.items():
            if not isinstance(k, str) or not 1 <= len(k) <= 128:
                raise EvalIngestionError(
                    "ENGINE_SCHEMA_MISMATCH",
                    f"Invalid key in {provider} sut_http.request_template",
                )
            _validate_template_tree(val, depth=depth + 1, provider=provider)
        return
    raise EvalIngestionError(
        "ENGINE_SCHEMA_MISMATCH",
        f"Unsupported value type in {provider} sut_http.request_template",
    )


def _validate_sut_headers(raw_headers: Any, *, provider: str) -> None:
    if raw_headers is None:
        return
    if not isinstance(raw_headers, Mapping) or len(raw_headers) > 16:
        raise EvalIngestionError(
            "ENGINE_SCHEMA_MISMATCH",
            f"Invalid {provider} sut_http.headers (must be an object with <= 16 entries)",
        )
    for k, v in raw_headers.items():
        if (
            not isinstance(k, str)
            or not _HEADER_NAME_RE.fullmatch(k)
            or k.lower() in _FORBIDDEN_HEADER_NAMES
        ):
            raise EvalIngestionError(
                "ENGINE_SCHEMA_MISMATCH",
                f"Invalid or forbidden header name in {provider} sut_http.headers: {k!r}",
            )
        if _SECRET_KEY_RE.search(k):
            raise EvalIngestionError(
                "ENGINE_SCHEMA_MISMATCH",
                f"Secret header {k!r} must use sut_http.auth_env (AOF_SUT_*), never plaintext headers",
            )
        if (
            not isinstance(v, str)
            or len(v) > 512
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in v)
            or _SECRET_VAL_RE.search(v)
        ):
            raise EvalIngestionError(
                "ENGINE_SCHEMA_MISMATCH",
                f"Invalid or secret-bearing header value for {k!r} in {provider} sut_http.headers",
            )


def _validate_sut_auth_fields(raw_http: Mapping[str, Any], *, provider: str) -> None:
    auth_env = raw_http.get("auth_env")
    if auth_env is not None and (
        not isinstance(auth_env, str) or not _AUTH_ENV_RE.fullmatch(auth_env)
    ):
        raise EvalIngestionError(
            "ENGINE_SCHEMA_MISMATCH",
            f"Invalid {provider} sut_http.auth_env (must match AOF_SUT_<UPPER_SNAKE>)",
        )
    auth_hdr = raw_http.get("auth_header")
    if auth_hdr is not None and (
        not isinstance(auth_hdr, str)
        or not _HEADER_NAME_RE.fullmatch(auth_hdr)
        or auth_hdr.lower() in _FORBIDDEN_HEADER_NAMES
    ):
        raise EvalIngestionError(
            "ENGINE_SCHEMA_MISMATCH",
            f"Invalid {provider} sut_http.auth_header: {auth_hdr!r}",
        )
    auth_scheme = raw_http.get("auth_scheme")
    if auth_scheme is not None and (
        not isinstance(auth_scheme, str)
        or len(auth_scheme) > 32
        or any(ord(ch) < 32 or ord(ch) == 127 or ch == " " for ch in auth_scheme)
    ):
        raise EvalIngestionError(
            "ENGINE_SCHEMA_MISMATCH",
            f"Invalid {provider} sut_http.auth_scheme",
        )


def _validate_sut_http_block(raw_http: Any, *, provider: str) -> None:
    if raw_http is None:
        return
    if not isinstance(raw_http, Mapping):
        raise EvalIngestionError(
            "ENGINE_SCHEMA_MISMATCH",
            f"Invalid {provider} sut_http (must be a JSON object)",
        )
    unknown = set(raw_http.keys()) - ALLOWED_SUT_HTTP_KEYS
    if unknown:
        raise EvalIngestionError(
            "ENGINE_SCHEMA_MISMATCH",
            f"Unsupported {provider} sut_http keys: {sorted(unknown)}",
        )
    preset = raw_http.get("preset")
    if preset is not None and (
        not isinstance(preset, str) or preset not in ALLOWED_SUT_HTTP_PRESETS
    ):
        raise EvalIngestionError(
            "ENGINE_SCHEMA_MISMATCH",
            f"Unsupported {provider} sut_http.preset: {preset!r}",
        )
    method = raw_http.get("method")
    if method is not None and (
        not isinstance(method, str) or method not in ALLOWED_SUT_HTTP_METHODS
    ):
        raise EvalIngestionError(
            "ENGINE_SCHEMA_MISMATCH",
            f"Unsupported {provider} sut_http.method: {method!r}",
        )
    _validate_sut_headers(raw_http.get("headers"), provider=provider)
    _validate_sut_auth_fields(raw_http, provider=provider)

    tpl = raw_http.get("request_template")
    if tpl is not None:
        if not isinstance(tpl, (Mapping, list)):
            raise EvalIngestionError(
                "ENGINE_SCHEMA_MISMATCH",
                f"{provider} sut_http.request_template must be a JSON object or array",
            )
        _validate_template_tree(tpl, depth=0, provider=provider)
        if len(json.dumps(tpl, ensure_ascii=False)) > 8192:
            raise EvalIngestionError(
                "ENGINE_SCHEMA_MISMATCH",
                f"{provider} sut_http.request_template exceeds 8192 bytes",
            )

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
        _validate_dot_path(
            raw_http.get(path_key), field_name=path_key, provider=provider, section="sut_http"
        )

    session_field = raw_http.get("session_id_field")
    if session_field is not None and (
        not isinstance(session_field, str)
        or not _SESSION_FIELD_RE.fullmatch(session_field)
        or _SECRET_KEY_RE.search(session_field)
    ):
        raise EvalIngestionError(
            "ENGINE_SCHEMA_MISMATCH",
            f"Invalid {provider} sut_http.session_id_field: {session_field!r}",
        )


def _validate_sut_sse_block(raw_sse: Any, *, protocol: str | None, provider: str) -> None:
    if raw_sse is None:
        return
    if protocol == "json":
        raise EvalIngestionError(
            "ENGINE_SCHEMA_MISMATCH",
            f"{provider} sut_sse is not allowed when sut_protocol='json'",
        )
    if not isinstance(raw_sse, Mapping):
        raise EvalIngestionError(
            "ENGINE_SCHEMA_MISMATCH",
            f"Invalid {provider} sut_sse (must be a JSON object)",
        )
    unknown = set(raw_sse.keys()) - ALLOWED_SUT_SSE_KEYS
    if unknown:
        raise EvalIngestionError(
            "ENGINE_SCHEMA_MISMATCH",
            f"Unsupported {provider} sut_sse keys: {sorted(unknown)}",
        )
    _validate_event_list(
        raw_sse.get("delta_events"), field_name="delta_events", provider=provider, min_items=1
    )
    _validate_event_list(
        raw_sse.get("done_events"), field_name="done_events", provider=provider, min_items=0
    )
    _validate_event_list(
        raw_sse.get("error_events"), field_name="error_events", provider=provider, min_items=0
    )
    for path_key in (
        "text_path",
        "final_output_path",
        "contexts_path",
        "context_text_field",
        "tools_path",
        "usage_path",
    ):
        _validate_dot_path(raw_sse.get(path_key), field_name=path_key, provider=provider)

    sentinel = raw_sse.get("done_sentinel")
    if sentinel is not None and (
        not isinstance(sentinel, str)
        or not 1 <= len(sentinel) <= 64
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in sentinel)
    ):
        raise EvalIngestionError(
            "ENGINE_SCHEMA_MISMATCH",
            f"Invalid {provider} sut_sse.done_sentinel",
        )

    session_field = raw_sse.get("session_id_field")
    if session_field is not None and (
        not isinstance(session_field, str)
        or not _SESSION_FIELD_RE.fullmatch(session_field)
        or _SECRET_KEY_RE.search(session_field)
    ):
        raise EvalIngestionError(
            "ENGINE_SCHEMA_MISMATCH",
            f"Invalid {provider} sut_sse.session_id_field: {session_field!r}",
        )


def validate_sut_protocol_config(cfg: Mapping[str, Any], *, provider: str) -> None:
    """Validate optional `sut_protocol`, `sut_sse`, and `sut_http` engine config fields (Fail Closed)."""
    protocol = cfg.get("sut_protocol")
    if protocol is not None:
        if not isinstance(protocol, str) or protocol not in ALLOWED_SUT_PROTOCOLS:
            raise EvalIngestionError(
                "ENGINE_SCHEMA_MISMATCH",
                f"Unsupported {provider} sut_protocol: {protocol!r}",
            )
    _validate_sut_sse_block(cfg.get("sut_sse"), protocol=protocol, provider=provider)
    _validate_sut_http_block(cfg.get("sut_http"), provider=provider)
