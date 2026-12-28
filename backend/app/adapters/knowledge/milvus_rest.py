"""Read-only Milvus v2 REST knowledge connector (zero pymilvus dependency, zero mutating calls)."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlsplit, urlunsplit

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

# Strict read-only Milvus v2 REST allowlist.
READONLY_ENDPOINTS = frozenset(
    {
        "/v2/vectordb/collections/describe",
        "/v2/vectordb/collections/get_stats",
        "/v2/vectordb/entities/query",
        "/v2/vectordb/entities/get",
    }
)


def _milvus_headers(secret: SecretBytes | None) -> dict[str, str]:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if secret is not None:
        token = secret.get_secret_value().decode("utf-8").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
    return headers


def _canonical_milvus_origin(base_url: str) -> str:
    parsed = urlsplit(base_url)
    if parsed.path not in {"", "/"}:
        raise ServiceError(
            422,
            "DISALLOWED_KNOWLEDGE_ENDPOINT",
            "Milvus base_url must be a root origin without a custom path prefix",
        )
    return urlunsplit((parsed.scheme.lower(), parsed.netloc, "", "", ""))


def _milvus_post(
    client: httpx.Client,
    base_url: str,
    endpoint: str,
    body: dict[str, Any],
    *,
    headers: dict[str, str],
    max_bytes: int,
) -> dict[str, Any]:
    if endpoint not in READONLY_ENDPOINTS:
        raise ServiceError(422, "DISALLOWED_KNOWLEDGE_OPERATION", "Non-readonly Milvus endpoint")
    origin = _canonical_milvus_origin(base_url)
    full_url = f"{origin}{endpoint}"
    if urlsplit(full_url).path not in READONLY_ENDPOINTS:
        raise ServiceError(422, "DISALLOWED_KNOWLEDGE_OPERATION", "Normalized Milvus route not allowlisted")
    try:
        with client.stream("POST", full_url, headers=headers, json=body) as resp:
            if resp.status_code in {301, 302, 303, 307, 308}:
                raise ServiceError(422, "DISALLOWED_KNOWLEDGE_REDIRECT", "Redirects are blocked on Milvus endpoints")
            if resp.status_code in {401, 403}:
                raise ServiceError(502, "KNOWLEDGE_AUTH_FAILED", "Milvus REST authentication failed")
            if resp.status_code >= 400:
                raise ServiceError(502, "KNOWLEDGE_UPSTREAM_ERROR", f"Milvus REST HTTP {resp.status_code}")
            raw, truncated = read_bounded_bytes(resp, max_bytes)
    except ServiceError:
        raise
    except httpx.HTTPError as exc:
        raise ServiceError(
            502, "KNOWLEDGE_UNREACHABLE", f"Milvus REST request failed: {type(exc).__name__}"
        ) from None
    if truncated:
        raise ServiceError(
            422, "KNOWLEDGE_RESPONSE_TOO_LARGE", "Milvus REST response exceeded max_bytes budget"
        )
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ServiceError(502, "INVALID_KNOWLEDGE_PAYLOAD", "Invalid JSON from Milvus REST") from None
    if not isinstance(parsed, dict):
        raise ServiceError(502, "INVALID_KNOWLEDGE_PAYLOAD", "Milvus REST returned non-object JSON")
    code = parsed.get("code")
    if code not in (None, 0, 200):
        raise ServiceError(
            502,
            "KNOWLEDGE_UPSTREAM_ERROR",
            f"Milvus REST error code {code}: {parsed.get('message', '')}",
        )
    return parsed


def _build_safe_filter(
    filters: dict[str, Any] | None, allowed_fields: set[str]
) -> str:
    if not filters:
        return ""
    clauses: list[str] = []
    for field_name, val in filters.items():
        if field_name not in allowed_fields:
            raise ServiceError(
                422,
                "DISALLOWED_FILTER_FIELD",
                f"Milvus filter field '{field_name}' is not in allowed_filter_fields",
            )
        if isinstance(val, bool):
            clauses.append(f"{field_name} == {'true' if val else 'false'}")
        elif isinstance(val, (int, float)):
            clauses.append(f"{field_name} == {val}")
        else:
            escaped = str(val).replace("\\", "\\\\").replace('"', '\\"')
            clauses.append(f'{field_name} == "{escaped}"')
    return " and ".join(clauses)


def _extract_milvus_item(
    row: dict[str, Any],
    idx: int,
    *,
    collection: str,
    id_field: str,
    title_field: str | None,
    content_field: str,
) -> KnowledgeItemData:
    ext_id = str(row.get(id_field) if row.get(id_field) is not None else f"entity-{idx}")
    raw_content = row.get(content_field)
    content = "" if raw_content is None else str(raw_content)
    title = str(row[title_field]) if title_field and row.get(title_field) is not None else None
    meta = {
        k: v
        for k, v in row.items()
        if k != content_field and isinstance(v, (str, int, float, bool, type(None)))
    }
    return KnowledgeItemData(
        external_id=ext_id,
        title=title,
        locator=f"milvus://{collection}#{ext_id}",
        content_text=content,
        metadata=meta,
    )


class MilvusRestKnowledgeConnector:
    kind = "MILVUS_REST"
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
        headers = _milvus_headers(secret)
        base_body: dict[str, Any] = {"collectionName": str(cfg["collection_name"])}
        if cfg.get("db_name"):
            base_body["dbName"] = str(cfg["db_name"])

        with make_pinned_client(pinned_ip, budget.timeout_seconds) as client:
            desc = _milvus_post(
                client,
                base_url,
                "/v2/vectordb/collections/describe",
                base_body,
                headers=headers,
                max_bytes=256 * 1024,
            )
            stats = _milvus_post(
                client,
                base_url,
                "/v2/vectordb/collections/get_stats",
                base_body,
                headers=headers,
                max_bytes=128 * 1024,
            )

        raw_desc = desc.get("data")
        desc_data: dict[str, Any] = raw_desc if isinstance(raw_desc, dict) else {}
        raw_stats = stats.get("data")
        stats_data: dict[str, Any] = raw_stats if isinstance(raw_stats, dict) else {}
        row_count_raw = stats_data.get("rowCount")
        observed_total = (
            int(row_count_raw)
            if isinstance(row_count_raw, (int, str)) and str(row_count_raw).isdigit()
            else None
        )
        col_id = desc_data.get("collectionID") or desc_data.get("collectionName")
        return KnowledgeConnectionTestResult(
            ok=True,
            version_strength="WEAK" if observed_total is not None else "UNKNOWN",
            source_version_label=f"milvus:{col_id}:rows={observed_total}" if col_id else None,
            observed_total_items=observed_total,
            detail="Verified read-only Milvus v2 REST collection access",
            provenance={
                "endpoint": safe_endpoint_label(base_url),
                "collection_name": str(cfg["collection_name"]),
            },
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
        raw_ids = rc.get("item_ids")
        resolved_ids: list[Any] | None = raw_ids if isinstance(raw_ids, list) and raw_ids else None
        # Validate retrieval parameter combinations and filter allowlists BEFORE any network I/O (F-11).
        if resolved_ids is not None:
            if rc.get("filters") or str(rc.get("query") or "").strip():
                raise ServiceError(
                    422,
                    "UNSUPPORTED_RETRIEVAL_COMBINATION",
                    "Milvus item_ids resolution (/entities/get) cannot be combined with filters or query",
                )
            filter_expr = ""
        else:
            allowed_filters = set(str(f) for f in cfg.get("allowed_filter_fields") or ())
            filter_expr = _build_safe_filter(
                rc.get("filters") if isinstance(rc.get("filters"), dict) else None,
                allowed_filters,
            )

        base_url, pinned_ip = validate_and_pin_http_url(
            str(cfg["base_url"]),
            allow_local_or_private=bool(cfg.get("allow_local_or_private_network", False)),
        )
        headers = _milvus_headers(secret)
        collection = str(cfg["collection_name"])
        id_field = str(cfg.get("id_field") or "id")
        title_field = str(cfg["title_field"]) if cfg.get("title_field") else None
        content_field = str(cfg.get("content_field") or "text")
        output_fields = list(
            dict.fromkeys(
                [
                    id_field,
                    *([title_field] if title_field else []),
                    content_field,
                    *(str(f) for f in cfg.get("output_fields") or ()),
                ]
            )
        )
        common: dict[str, Any] = {"collectionName": collection}
        if cfg.get("db_name"):
            common["dbName"] = str(cfg["db_name"])
        if cfg.get("partition_names"):
            common["partitionNames"] = [str(p) for p in cfg["partition_names"]]

        with make_pinned_client(pinned_ip, budget.timeout_seconds) as client:
            stats = _milvus_post(
                client,
                base_url,
                "/v2/vectordb/collections/get_stats",
                {"collectionName": collection, **({"dbName": common["dbName"]} if "dbName" in common else {})},
                headers=headers,
                max_bytes=128 * 1024,
            )
            raw_stats = stats.get("data")
            stats_data: dict[str, Any] = raw_stats if isinstance(raw_stats, dict) else {}
            row_count_raw = stats_data.get("rowCount")
            observed_total = (
                int(row_count_raw)
                if isinstance(row_count_raw, (int, str)) and str(row_count_raw).isdigit()
                else None
            )

            if resolved_ids is not None:
                body = {
                    **common,
                    "id": resolved_ids[: budget.max_items],
                    "outputFields": output_fields,
                }
                resp = _milvus_post(
                    client,
                    base_url,
                    "/v2/vectordb/entities/get",
                    body,
                    headers=headers,
                    max_bytes=budget.max_bytes,
                )
            else:
                body = {
                    **common,
                    "filter": filter_expr,
                    "outputFields": output_fields,
                    "limit": budget.max_items,
                    "offset": int(rc.get("offset") or 0),
                }
                resp = _milvus_post(
                    client,
                    base_url,
                    "/v2/vectordb/entities/query",
                    body,
                    headers=headers,
                    max_bytes=budget.max_bytes,
                )

        raw_rows = resp.get("data")
        if not isinstance(raw_rows, list):
            raise ServiceError(502, "INVALID_KNOWLEDGE_PAYLOAD", "Milvus REST did not return entity list")

        query_text = str(rc.get("query") or "").strip().lower()
        items: list[KnowledgeItemData] = []
        for idx, row in enumerate(raw_rows):
            if not isinstance(row, dict):
                continue
            item = _extract_milvus_item(
                row,
                idx,
                collection=collection,
                id_field=id_field,
                title_field=title_field,
                content_field=content_field,
            )
            if query_text and query_text not in item.content_text.lower() and query_text not in (item.title or "").lower():
                continue
            items.append(item)

        truncated = len(raw_rows) >= budget.max_items and (
            observed_total is None or observed_total > len(items)
        )
        if observed_total is None:
            coverage: str = "UNKNOWN"
        elif truncated or bool(resolved_ids) or bool(rc.get("filters")) or bool(query_text) or int(rc.get("offset") or 0) > 0 or len(items) < observed_total:
            coverage = "SAMPLED"
        else:
            coverage = "COMPLETE"

        return KnowledgeReadResult(
            items=tuple(items[: budget.max_items]),
            version_strength="OBSERVED_HASH",
            coverage_status=coverage,  # type: ignore[arg-type]
            observed_total_items=observed_total,
            truncated=truncated,
            source_version_label=f"milvus:{collection}:rows={observed_total}",
            provenance={
                "endpoint": safe_endpoint_label(base_url),
                "collection_name": collection,
                "allow_local_or_private_network": bool(
                    cfg.get("allow_local_or_private_network", False)
                ),
            },
        )
