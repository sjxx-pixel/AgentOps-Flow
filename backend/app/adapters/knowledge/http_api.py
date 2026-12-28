"""Read-only generic HTTP API knowledge connector with DNS-pinned SSRF guard, path allowlist, and cumulative budget."""

from __future__ import annotations

import json
import posixpath
from time import monotonic
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from pydantic import SecretBytes

from app.adapters.protocols import (
    KnowledgeConnectionTestResult,
    KnowledgeItemData,
    KnowledgeReadBudget,
    KnowledgeReadResult,
)
from app.core.context import AccessContext
from app.core.errors import ServiceError

from ._network import (
    make_pinned_client,
    read_bounded_bytes,
    safe_endpoint_label,
    validate_and_pin_http_url,
)


def _dig(payload: Any, dotted: str | None) -> Any:
    if not dotted:
        return payload
    cur = payload
    for part in dotted.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def _auth_headers(config: dict[str, Any], secret: SecretBytes | None) -> dict[str, str]:
    scheme = str(config.get("auth_scheme") or "none")
    if scheme == "none":
        return {}
    if secret is None:
        raise ServiceError(
            422,
            "CREDENTIAL_REQUIRED",
            "HTTP API source auth_scheme requires a knowledge_http credential",
        )
    token = secret.get_secret_value().decode("utf-8").strip()
    header_name = str(config.get("auth_header_name") or "Authorization")
    if scheme == "bearer":
        return {header_name: f"Bearer {token}"}
    return {header_name: token}


def _safe_item_id_path(template: str, raw_id: str) -> str:
    """Validate item ID and ensure normalized path stays strictly inside template prefix (F-08)."""
    cleaned = str(raw_id).strip()
    if (
        not cleaned
        or cleaned in {".", ".."}
        or any(ch in cleaned for ch in "/\\%?#\r\n\t\x00")
        or any(ord(ch) < 32 for ch in cleaned)
    ):
        raise ServiceError(422, "INVALID_ITEM_ID", f"Invalid item_id for HTTP resolution: {raw_id}")
    encoded = quote(cleaned, safe="")
    composed = template.replace("{id}", encoded)
    normalized = posixpath.normpath(composed)
    prefix = template.split("{id}", 1)[0]
    norm_prefix = posixpath.normpath(prefix.rstrip("/") or "/")
    if not normalized.startswith(norm_prefix) or ".." in normalized.split("/"):
        raise ServiceError(422, "DISALLOWED_KNOWLEDGE_PATH", "Resolved item path escapes template boundary")
    return composed


def _extract_item(
    row: dict[str, Any],
    idx: int,
    *,
    path: str,
    id_field: str,
    title_field: str | None,
    content_field: str,
) -> KnowledgeItemData:
    ext_id = str(row.get(id_field) if row.get(id_field) is not None else f"row-{idx}")
    raw_content = row.get(content_field)
    if isinstance(raw_content, (dict, list)):
        content = json.dumps(raw_content, ensure_ascii=False, sort_keys=True)
    elif raw_content is None:
        content = ""
    else:
        content = str(raw_content)
    title = str(row[title_field]) if title_field and row.get(title_field) is not None else None
    meta = {
        k: v
        for k, v in row.items()
        if k != content_field and isinstance(v, (str, int, float, bool, type(None)))
    }
    return KnowledgeItemData(
        external_id=ext_id,
        title=title,
        locator=f"http:{path}#{ext_id}",
        content_text=content,
        metadata=meta,
    )


def _fetch_json(
    client: httpx.Client,
    url: str,
    *,
    expected_origin: tuple[str, str],
    headers: dict[str, str],
    params: dict[str, Any] | None,
    max_bytes: int,
) -> tuple[Any, httpx.Headers, int]:
    parts = urlsplit(url)
    if (parts.scheme.lower(), parts.netloc.lower()) != expected_origin:
        raise ServiceError(422, "DISALLOWED_KNOWLEDGE_ENDPOINT", "Composed URL origin drift detected")
    try:
        with client.stream("GET", url, headers=headers, params=params) as resp:
            if resp.status_code in {301, 302, 303, 307, 308}:
                raise ServiceError(
                    422,
                    "DISALLOWED_KNOWLEDGE_REDIRECT",
                    "HTTP redirects are blocked on knowledge endpoints to prevent SSRF bypass",
                )
            if resp.status_code in {401, 403}:
                raise ServiceError(
                    502,
                    "KNOWLEDGE_AUTH_FAILED",
                    f"Knowledge HTTP endpoint denied access ({resp.status_code})",
                )
            if resp.status_code >= 400:
                raise ServiceError(
                    502,
                    "KNOWLEDGE_UPSTREAM_ERROR",
                    f"Knowledge HTTP endpoint returned {resp.status_code}",
                )
            body, truncated = read_bounded_bytes(resp, max_bytes)
            resp_headers = resp.headers
    except ServiceError:
        raise
    except httpx.HTTPError as exc:
        raise ServiceError(
            502, "KNOWLEDGE_UNREACHABLE", f"Knowledge HTTP request failed: {type(exc).__name__}"
        ) from None

    if truncated:
        raise ServiceError(
            422,
            "KNOWLEDGE_RESPONSE_TOO_LARGE",
            "HTTP response exceeded the configured max_bytes read budget",
        )
    try:
        return json.loads(body.decode("utf-8")), resp_headers, len(body)
    except (UnicodeDecodeError, ValueError):
        raise ServiceError(
            502, "INVALID_KNOWLEDGE_PAYLOAD", "Knowledge HTTP endpoint did not return valid JSON"
        ) from None


def _build_query_params(
    cfg: dict[str, Any], rc: dict[str, Any], budget: KnowledgeReadBudget
) -> dict[str, Any]:
    reserved_params = {"offset"}
    if cfg.get("limit_param_name"):
        reserved_params.add(str(cfg["limit_param_name"]))
    if cfg.get("search_param_name"):
        reserved_params.add(str(cfg["search_param_name"]))

    params: dict[str, Any] = {}
    if isinstance(rc.get("filters"), dict):
        for k, v in rc["filters"].items():
            key = str(k)
            if key in reserved_params:
                raise ServiceError(
                    422,
                    "DISALLOWED_FILTER_PARAM",
                    f"Filter key '{key}' cannot overwrite reserved HTTP transport parameter",
                )
            params[key] = v
    if rc.get("query") and cfg.get("search_param_name"):
        params[str(cfg["search_param_name"])] = str(rc["query"])
    if cfg.get("limit_param_name"):
        params[str(cfg["limit_param_name"])] = budget.max_items
    if rc.get("offset"):
        params["offset"] = int(rc["offset"])
    return params


class HttpApiKnowledgeConnector:
    kind = "HTTP_API"
    supported_capabilities = frozenset(
        {"TEST_CONNECTION", "READ_ITEMS", "SEARCH", "RESOLVE_IDS", "DETECT_VERSION"}
    )

    def test_connection(
        self,
        ctx: AccessContext,
        config: dict[str, Any],
        secret: SecretBytes | None,
        budget: KnowledgeReadBudget,
    ) -> KnowledgeConnectionTestResult:
        del ctx
        cfg = dict(config)
        base_url, pinned_ip = validate_and_pin_http_url(
            str(cfg["base_url"]),
            allow_local_or_private=bool(cfg.get("allow_local_or_private_network", False)),
        )
        origin_parts = urlsplit(base_url)
        expected_origin = (origin_parts.scheme.lower(), origin_parts.netloc.lower())
        default_path = str(cfg["default_path"])
        headers = _auth_headers(cfg, secret)
        params: dict[str, Any] = {}
        if cfg.get("limit_param_name"):
            params[str(cfg["limit_param_name"])] = 1

        with make_pinned_client(pinned_ip, budget.timeout_seconds) as client:
            payload, resp_headers, _ = _fetch_json(
                client,
                f"{base_url}{default_path}",
                expected_origin=expected_origin,
                headers=headers,
                params=params,
                max_bytes=min(budget.max_bytes, 256 * 1024),
            )

        etag = resp_headers.get("etag") or resp_headers.get("last-modified")
        total_raw = _dig(payload, cfg.get("total_json_path"))
        observed_total = int(total_raw) if isinstance(total_raw, int) and total_raw >= 0 else None
        return KnowledgeConnectionTestResult(
            ok=True,
            version_strength="CONSISTENT_SNAPSHOT" if etag else "OBSERVED_HASH",
            source_version_label=etag[:255] if etag else None,
            observed_total_items=observed_total,
            detail="Verified read-only HTTP knowledge endpoint",
            provenance={
                "endpoint": safe_endpoint_label(f"{base_url}{default_path}"),
                "allow_local_or_private_network": bool(
                    cfg.get("allow_local_or_private_network", False)
                ),
            },
        )

    def _read_by_ids(
        self,
        *,
        base_url: str,
        pinned_ip: str,
        expected_origin: tuple[str, str],
        cfg: dict[str, Any],
        headers: dict[str, str],
        item_ids: list[Any],
        budget: KnowledgeReadBudget,
    ) -> KnowledgeReadResult:
        tpl = cfg.get("item_by_id_path_template")
        if not tpl:
            raise ServiceError(
                422,
                "UNSUPPORTED_KNOWLEDGE_OPERATION",
                "item_by_id_path_template must be configured to resolve specific item_ids",
            )
        id_field = str(cfg.get("id_field") or "id")
        title_field = str(cfg["title_field"]) if cfg.get("title_field") else None
        content_field = str(cfg.get("content_field") or "content")
        items: list[KnowledgeItemData] = []
        etags: list[str] = []
        spent_bytes = 0
        truncated = len(item_ids) > budget.max_items
        deadline = monotonic() + budget.timeout_seconds

        with make_pinned_client(pinned_ip, budget.timeout_seconds) as client:
            for idx, raw_id in enumerate(item_ids[: budget.max_items]):
                remaining_bytes = budget.max_bytes - spent_bytes
                if remaining_bytes <= 0 or monotonic() > deadline:
                    truncated = True
                    break
                item_path = _safe_item_id_path(str(tpl), str(raw_id))
                payload, resp_headers, nbytes = _fetch_json(
                    client,
                    f"{base_url}{item_path}",
                    expected_origin=expected_origin,
                    headers=headers,
                    params=None,
                    max_bytes=min(remaining_bytes, budget.max_item_bytes * 2),
                )
                spent_bytes += nbytes
                if resp_headers.get("etag"):
                    etags.append(resp_headers["etag"])
                if isinstance(payload, dict):
                    items.append(
                        _extract_item(
                            payload,
                            idx,
                            path=item_path,
                            id_field=id_field,
                            title_field=title_field,
                            content_field=content_field,
                        )
                    )
        return KnowledgeReadResult(
            items=tuple(items),
            version_strength="CONSISTENT_SNAPSHOT" if etags else "OBSERVED_HASH",
            coverage_status="SAMPLED",
            observed_total_items=None,
            truncated=truncated,
            source_version_label=etags[0][:255] if etags else None,
            provenance={"endpoint": safe_endpoint_label(base_url), "mode": "RESOLVE_IDS"},
        )

    def read_snapshot(
        self,
        ctx: AccessContext,
        config: dict[str, Any],
        secret: SecretBytes | None,
        retrieval_config: dict[str, Any],
        budget: KnowledgeReadBudget,
    ) -> KnowledgeReadResult:
        del ctx
        cfg = dict(config)
        rc = dict(retrieval_config)
        base_url, pinned_ip = validate_and_pin_http_url(
            str(cfg["base_url"]),
            allow_local_or_private=bool(cfg.get("allow_local_or_private_network", False)),
        )
        origin_parts = urlsplit(base_url)
        expected_origin = (origin_parts.scheme.lower(), origin_parts.netloc.lower())
        allowed_paths = [str(p) for p in cfg.get("allowed_paths", [])]
        req_path = str(rc.get("path") or cfg["default_path"])
        if req_path not in allowed_paths:
            raise ServiceError(
                422,
                "DISALLOWED_KNOWLEDGE_PATH",
                f"Requested path '{req_path}' is not in source allowed_paths",
            )
        headers = _auth_headers(cfg, secret)
        item_ids = rc.get("item_ids")
        if isinstance(item_ids, list) and item_ids:
            if rc.get("filters") or rc.get("query"):
                raise ServiceError(
                    422,
                    "UNSUPPORTED_RETRIEVAL_COMBINATION",
                    "item_ids resolution cannot be combined with filters or search query on HTTP_API",
                )
            return self._read_by_ids(
                base_url=base_url,
                pinned_ip=pinned_ip,
                expected_origin=expected_origin,
                cfg=cfg,
                headers=headers,
                item_ids=item_ids,
                budget=budget,
            )

        id_field = str(cfg.get("id_field") or "id")
        title_field = str(cfg["title_field"]) if cfg.get("title_field") else None
        content_field = str(cfg.get("content_field") or "content")
        params = _build_query_params(cfg, rc, budget)

        with make_pinned_client(pinned_ip, budget.timeout_seconds) as client:
            payload, resp_headers, _ = _fetch_json(
                client,
                f"{base_url}{req_path}",
                expected_origin=expected_origin,
                headers=headers,
                params=params,
                max_bytes=budget.max_bytes,
            )

        raw_rows = _dig(payload, cfg.get("items_json_path"))
        if raw_rows is None and isinstance(payload, list):
            raw_rows = payload
        if not isinstance(raw_rows, list):
            raise ServiceError(
                502, "INVALID_KNOWLEDGE_PAYLOAD", "Expected a JSON list of items from knowledge endpoint"
            )
        total_raw = _dig(payload, cfg.get("total_json_path"))
        observed_total = int(total_raw) if isinstance(total_raw, int) and total_raw >= 0 else None

        truncated = len(raw_rows) > budget.max_items
        extracted = tuple(
            _extract_item(
                row,
                idx,
                path=req_path,
                id_field=id_field,
                title_field=title_field,
                content_field=content_field,
            )
            for idx, row in enumerate(raw_rows[: budget.max_items])
            if isinstance(row, dict)
        )
        etag = resp_headers.get("etag") or resp_headers.get("last-modified")
        if observed_total is None:
            coverage: str = "UNKNOWN"
        elif truncated or int(rc.get("offset") or 0) > 0 or bool(rc.get("query")) or len(extracted) < observed_total:
            coverage = "SAMPLED"
        else:
            coverage = "COMPLETE"

        return KnowledgeReadResult(
            items=extracted,
            version_strength="CONSISTENT_SNAPSHOT" if etag else "OBSERVED_HASH",
            coverage_status=coverage,  # type: ignore[arg-type]
            observed_total_items=observed_total,
            truncated=truncated,
            source_version_label=etag[:255] if etag else None,
            provenance={
                "endpoint": safe_endpoint_label(f"{base_url}{req_path}"),
                "allow_local_or_private_network": bool(
                    cfg.get("allow_local_or_private_network", False)
                ),
            },
        )
