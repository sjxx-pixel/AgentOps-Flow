"""Read-only MySQL View knowledge connector using PyMySQL (MIT, ADR-0005 verified).

Enforces:
- DNS-pinned host connection with explicit allow_local_or_private_network policy
- SET SESSION TRANSACTION READ ONLY before any query
- INFORMATION_SCHEMA.TABLES verification that target is a VIEW (not arbitrary table/SQL)
- Strictly quoted allowlisted identifiers and parameterized LIMIT/OFFSET & WHERE clauses
"""

from __future__ import annotations

import json
import ssl
from typing import Any

import pymysql  # type: ignore[import-untyped]
from pydantic import SecretBytes
from pymysql.cursors import DictCursor, SSDictCursor  # type: ignore[import-untyped]

from app.adapters.protocols import (
    KnowledgeConnectionTestResult,
    KnowledgeItemData,
    KnowledgeReadBudget,
    KnowledgeReadResult,
)
from app.core.context import AccessContext
from app.core.errors import ServiceError
from app.schemas.knowledge import SQL_IDENT_RE

from ._network import validate_and_pin_tcp_host


def _quote_ident(name: str) -> str:
    cleaned = name.strip()
    if not SQL_IDENT_RE.fullmatch(cleaned):
        raise ServiceError(422, "INVALID_SQL_IDENTIFIER", f"Invalid SQL identifier: {name}")
    return f"`{cleaned}`"


def _parse_mysql_secret(secret: SecretBytes | None) -> tuple[str, str]:
    if secret is None:
        raise ServiceError(
            422, "CREDENTIAL_REQUIRED", "MYSQL_VIEW requires a knowledge_mysql credential"
        )
    raw = secret.get_secret_value().decode("utf-8").strip()
    if raw.startswith("{"):
        try:
            parsed = json.loads(raw)
        except ValueError:
            raise ServiceError(422, "INVALID_CREDENTIAL", "Malformed JSON MySQL credential") from None
        user = str(parsed.get("username") or parsed.get("user") or "").strip()
        password = str(parsed.get("password") or "")
        if not user:
            raise ServiceError(422, "INVALID_CREDENTIAL", "MySQL credential JSON requires username")
        return user, password
    user, sep, password = raw.partition(":")
    if not sep or not user.strip():
        raise ServiceError(
            422,
            "INVALID_CREDENTIAL",
            "MySQL credential must be 'username:password' or JSON {'username': ..., 'password': ...}",
        )
    return user.strip(), password


def _connect_readonly(
    config: dict[str, Any], secret: SecretBytes | None, timeout_seconds: float
) -> tuple[pymysql.connections.Connection, str]:
    host = str(config["host"])
    port = int(config.get("port", 3306))
    pinned_ip = validate_and_pin_tcp_host(
        host,
        port,
        allow_local_or_private=bool(config.get("allow_local_or_private_network", False)),
    )
    user, password = _parse_mysql_secret(secret)
    kwargs: dict[str, Any] = {
        "host": pinned_ip,
        "port": port,
        "user": user,
        "password": password,
        "database": str(config["database"]),
        "charset": "utf8mb4",
        "connect_timeout": min(timeout_seconds, 10.0),
        "read_timeout": timeout_seconds,
        "write_timeout": timeout_seconds,
        "cursorclass": DictCursor,
        "autocommit": False,
    }
    if config.get("use_tls"):
        kwargs["ssl"] = ssl.create_default_context()
    try:
        conn = pymysql.connect(**kwargs)
        with conn.cursor() as cur:
            cur.execute("SET SESSION TRANSACTION READ ONLY")
            try:
                cur.execute(
                    "SET SESSION MAX_EXECUTION_TIME = %s",
                    (int(timeout_seconds * 1000),),
                )
            except pymysql.MySQLError:
                pass
            cur.execute("START TRANSACTION READ ONLY")
        return conn, pinned_ip
    except pymysql.MySQLError as exc:
        raise ServiceError(
            502, "KNOWLEDGE_UNREACHABLE", f"MySQL read-only connection failed: {exc.args[0]}"
        ) from None


def _verify_view_and_columns(
    cur: DictCursor, config: dict[str, Any]
) -> tuple[str | None, set[str]]:
    db_name = str(config["database"])
    view_name = str(config["view_name"])
    cur.execute(
        "SELECT TABLE_TYPE, UPDATE_TIME FROM INFORMATION_SCHEMA.TABLES "
        "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s",
        (db_name, view_name),
    )
    table_row = cur.fetchone()
    if table_row is None:
        raise ServiceError(
            404,
            "KNOWLEDGE_VIEW_NOT_FOUND",
            f"MySQL view '{db_name}.{view_name}' was not found or is not accessible",
        )
    if str(table_row.get("TABLE_TYPE", "")).upper() != "VIEW":
        raise ServiceError(
            422,
            "KNOWLEDGE_TARGET_NOT_VIEW",
            f"Target '{db_name}.{view_name}' is not a SQL VIEW; only read-only views are allowed",
        )
    cur.execute(
        "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s",
        (db_name, view_name),
    )
    available_cols = {str(r["COLUMN_NAME"]) for r in cur.fetchall()}
    required = {
        str(config["id_column"]),
        *(str(c) for c in config["content_columns"]),
        *(str(c) for c in config.get("filter_columns") or ()),
    }
    if config.get("title_column"):
        required.add(str(config["title_column"]))
    if config.get("order_by_column"):
        required.add(str(config["order_by_column"]))
    missing_cols = sorted(required - available_cols)
    if missing_cols:
        raise ServiceError(
            422,
            "INVALID_VIEW_COLUMNS",
            f"Configured columns not found in view: {', '.join(missing_cols)}",
        )
    update_time = table_row.get("UPDATE_TIME")
    return (str(update_time) if update_time is not None else None), available_cols


def _build_where_clause(
    cfg: dict[str, Any],
    rc: dict[str, Any],
    budget: KnowledgeReadBudget,
    *,
    id_col: str,
    content_cols: list[str],
    filter_cols: set[str],
) -> tuple[str, list[Any]]:
    where_parts: list[str] = []
    params: list[Any] = []

    item_ids = rc.get("item_ids")
    if isinstance(item_ids, list) and item_ids:
        bounded_ids = [str(x) for x in item_ids[: budget.max_items]]
        placeholders = ", ".join(["%s"] * len(bounded_ids))
        where_parts.append(f"{_quote_ident(id_col)} IN ({placeholders})")
        params.extend(bounded_ids)

    filters = rc.get("filters")
    if isinstance(filters, dict) and filters:
        for col, val in filters.items():
            if col not in filter_cols:
                raise ServiceError(
                    422,
                    "DISALLOWED_FILTER_COLUMN",
                    f"Column '{col}' is not in filter_columns allowlist",
                )
            where_parts.append(f"{_quote_ident(col)} = %s")
            params.append(val)

    query_text = str(rc.get("query") or "").strip()
    if query_text:
        like_clauses = [f"{_quote_ident(c)} LIKE %s" for c in content_cols]
        where_parts.append("(" + " OR ".join(like_clauses) + ")")
        escaped = (
            query_text.replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )
        for _ in content_cols:
            params.append(f"%{escaped}%")

    where_sql = f" WHERE {' AND '.join(where_parts)}" if where_parts else ""
    return where_sql, params


def _format_and_bound_row(
    row: dict[str, Any],
    *,
    db_name: str,
    view_name: str,
    id_col: str,
    title_col: str | None,
    content_cols: list[str],
    max_item_bytes: int,
) -> tuple[KnowledgeItemData, int, bool]:
    """Format multi-column row content and truncate to max_item_bytes before retention (F-10)."""
    ext_id = str(row.get(id_col))[:255]
    title = str(row[title_col])[:255] if title_col and row.get(title_col) is not None else None
    if len(content_cols) == 1:
        raw_val = row.get(content_cols[0])
        content = "" if raw_val is None else str(raw_val)
    else:
        content = "\n".join(
            f"{c}: {'' if row.get(c) is None else row.get(c)}" for c in content_cols
        )
    encoded = content.encode("utf-8")
    item_truncated = len(encoded) > max_item_bytes
    if item_truncated:
        content = encoded[:max_item_bytes].decode("utf-8", errors="ignore")
    item_bytes = len(content.encode("utf-8"))
    item = KnowledgeItemData(
        external_id=ext_id,
        title=title,
        locator=f"mysql://{db_name}/{view_name}#{ext_id}",
        content_text=content,
        metadata={"database": db_name, "view": view_name, "truncated": item_truncated},
    )
    return item, item_bytes, item_truncated


def _stream_bounded_items(
    conn: Any,
    sql: str,
    query_params: tuple[Any, ...],
    *,
    db_name: str,
    view_name: str,
    id_col: str,
    title_col: str | None,
    content_cols: list[str],
    budget: KnowledgeReadBudget,
) -> tuple[list[KnowledgeItemData], bool]:
    """Stream rows via unbuffered SSDictCursor, truncating multi-column content before retention (F-10)."""
    fetch_limit = budget.max_items + 1
    items: list[KnowledgeItemData] = []
    retained_bytes = 0
    truncated = False
    early_abort = False
    stream_cur = conn.cursor(SSDictCursor)
    try:
        stream_cur.execute(sql, query_params)
        while len(items) < fetch_limit:
            batch = stream_cur.fetchmany(min(32, fetch_limit - len(items)))
            if not batch:
                break
            for row in batch:
                if len(items) >= budget.max_items:
                    truncated = True
                    early_abort = True
                    break
                item, item_bytes, item_trunc = _format_and_bound_row(
                    row,
                    db_name=db_name,
                    view_name=view_name,
                    id_col=id_col,
                    title_col=title_col,
                    content_cols=content_cols,
                    max_item_bytes=budget.max_item_bytes,
                )
                if retained_bytes + item_bytes > budget.max_bytes:
                    truncated = True
                    early_abort = True
                    break
                if item_trunc:
                    truncated = True
                retained_bytes += item_bytes
                items.append(item)
            if early_abort:
                break
    finally:
        if early_abort:
            # Detach before outer conn.close() so SSDictCursor does not drain unread rows.
            if hasattr(stream_cur, "connection"):
                stream_cur.connection = None
        else:
            stream_cur.close()
    return items, truncated


class MysqlViewKnowledgeConnector:
    kind = "MYSQL_VIEW"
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
        conn, _ = _connect_readonly(cfg, secret, budget.timeout_seconds)
        try:
            with conn.cursor() as cur:
                update_label, _ = _verify_view_and_columns(cur, cfg)
                q_db = _quote_ident(str(cfg["database"]))
                q_view = _quote_ident(str(cfg["view_name"]))
                cur.execute(f"SELECT COUNT(*) AS cnt FROM {q_db}.{q_view}")
                cnt_row = cur.fetchone()
                total = int(cnt_row["cnt"]) if cnt_row and cnt_row.get("cnt") is not None else None
        except ServiceError:
            raise
        except pymysql.MySQLError as exc:
            raise ServiceError(
                502, "KNOWLEDGE_UPSTREAM_ERROR", f"MySQL view query failed: {exc.args[0]}"
            ) from None
        finally:
            conn.close()

        return KnowledgeConnectionTestResult(
            ok=True,
            version_strength="CONSISTENT_SNAPSHOT",
            source_version_label=update_label,
            observed_total_items=total,
            detail="Verified read-only MySQL VIEW access under READ ONLY transaction",
            provenance={
                "host": str(cfg["host"]),
                "port": int(cfg.get("port", 3306)),
                "database": str(cfg["database"]),
                "view_name": str(cfg["view_name"]),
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
        conn, _ = _connect_readonly(cfg, secret, budget.timeout_seconds)
        try:
            with conn.cursor() as cur:
                update_label, _ = _verify_view_and_columns(cur, cfg)
                q_db = _quote_ident(str(cfg["database"]))
                q_view = _quote_ident(str(cfg["view_name"]))
                id_col = str(cfg["id_column"])
                title_col = str(cfg["title_column"]) if cfg.get("title_column") else None
                content_cols = [str(c) for c in cfg["content_columns"]]
                filter_cols = set(str(c) for c in (cfg.get("filter_columns") or ()))
                order_col = str(cfg.get("order_by_column") or id_col)

                select_cols = list(dict.fromkeys([id_col, *([title_col] if title_col else []), *content_cols]))
                quoted_select = ", ".join(_quote_ident(c) for c in select_cols)

                where_sql, params = _build_where_clause(
                    cfg,
                    rc,
                    budget,
                    id_col=id_col,
                    content_cols=content_cols,
                    filter_cols=filter_cols,
                )
                cur.execute(f"SELECT COUNT(*) AS cnt FROM {q_db}.{q_view}{where_sql}", tuple(params))
                cnt_row = cur.fetchone()
                observed_total = (
                    int(cnt_row["cnt"]) if cnt_row and cnt_row.get("cnt") is not None else None
                )

                offset = int(rc.get("offset") or 0)
                fetch_limit = budget.max_items + 1
                sql = (
                    f"SELECT {quoted_select} FROM {q_db}.{q_view}{where_sql} "
                    f"ORDER BY {_quote_ident(order_col)} ASC LIMIT %s OFFSET %s"
                )
            items, truncated = _stream_bounded_items(
                conn,
                sql,
                (*params, fetch_limit, offset),
                db_name=str(cfg["database"]),
                view_name=str(cfg["view_name"]),
                id_col=id_col,
                title_col=title_col,
                content_cols=content_cols,
                budget=budget,
            )
        except ServiceError:
            raise
        except pymysql.MySQLError as exc:
            raise ServiceError(
                502, "KNOWLEDGE_UPSTREAM_ERROR", f"MySQL view snapshot read failed: {exc.args[0]}"
            ) from None
        finally:
            conn.close()

        is_filtered = bool(rc.get("query") or rc.get("filters") or rc.get("item_ids") or offset > 0)
        coverage: str = (
            "SAMPLED" if (truncated or is_filtered) else "COMPLETE"
        )
        return KnowledgeReadResult(
            items=tuple(items),
            version_strength="CONSISTENT_SNAPSHOT",
            coverage_status=coverage,  # type: ignore[arg-type]
            observed_total_items=observed_total,
            truncated=truncated,
            source_version_label=update_label,
            provenance={
                "host": str(cfg["host"]),
                "port": int(cfg.get("port", 3306)),
                "database": str(cfg["database"]),
                "view_name": str(cfg["view_name"]),
            },
        )
