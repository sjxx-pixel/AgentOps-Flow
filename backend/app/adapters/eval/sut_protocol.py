"""Shared Control Plane validation for HTTP/SSE SUT protocol configuration."""

from __future__ import annotations

from collections.abc import Mapping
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
SUT_PROTOCOL_CONFIG_KEYS = frozenset({"sut_protocol", "sut_sse"})

_EVENT_NAME_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_JSON_PATH_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_-]*(?:\.(?:[A-Za-z_][A-Za-z0-9_-]*|\d+))*$"
)
_SESSION_FIELD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,63}$")
_SECRET_KEY_RE = re.compile(
    r"(?:password|passwd|secret|api[_-]?key|token|authorization|private[_-]?key|credential)",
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


def _validate_dot_path(raw: Any, *, field_name: str, provider: str) -> None:
    if raw is None:
        return
    if not isinstance(raw, str) or not _JSON_PATH_RE.fullmatch(raw):
        raise EvalIngestionError(
            "ENGINE_SCHEMA_MISMATCH",
            f"Invalid {provider} sut_sse.{field_name}: {raw!r}",
        )
    parts = raw.split(".")
    if len(parts) > 8 or any(len(part) > 128 for part in parts):
        raise EvalIngestionError(
            "ENGINE_SCHEMA_MISMATCH",
            f"{provider} sut_sse.{field_name} exceeds depth or segment limit",
        )
    if any(part.isdigit() and int(part) > 32 for part in parts):
        raise EvalIngestionError(
            "ENGINE_SCHEMA_MISMATCH",
            f"{provider} sut_sse.{field_name} array index exceeds limit (32)",
        )


def validate_sut_protocol_config(cfg: Mapping[str, Any], *, provider: str) -> None:
    """Validate optional `sut_protocol` and `sut_sse` engine config fields (Fail Closed)."""
    protocol = cfg.get("sut_protocol")
    if protocol is not None:
        if not isinstance(protocol, str) or protocol not in ALLOWED_SUT_PROTOCOLS:
            raise EvalIngestionError(
                "ENGINE_SCHEMA_MISMATCH",
                f"Unsupported {provider} sut_protocol: {protocol!r}",
            )

    raw_sse = cfg.get("sut_sse")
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
    if sentinel is not None:
        if (
            not isinstance(sentinel, str)
            or not 1 <= len(sentinel) <= 64
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in sentinel)
        ):
            raise EvalIngestionError(
                "ENGINE_SCHEMA_MISMATCH",
                f"Invalid {provider} sut_sse.done_sentinel",
            )

    session_field = raw_sse.get("session_id_field")
    if session_field is not None:
        if (
            not isinstance(session_field, str)
            or not _SESSION_FIELD_RE.fullmatch(session_field)
            or _SECRET_KEY_RE.search(session_field)
        ):
            raise EvalIngestionError(
                "ENGINE_SCHEMA_MISMATCH",
                f"Invalid {provider} sut_sse.session_id_field: {session_field!r}",
            )
