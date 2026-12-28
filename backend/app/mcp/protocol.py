"""Anthropic MCP JSON-RPC 2.0 (2025-03-26) protocol dispatcher over the Scoped Operation Catalog."""

from __future__ import annotations

from collections.abc import Mapping
import json
from typing import Any

from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.core.context import AccessContext
from app.core.errors import ServiceError
from app.core.redaction import Redactor
from app.domains.workspaces.governance import redactor_for
from .catalog import (
    ToolRuntime,
    execute_scoped_operation,
    list_scoped_operations,
    read_mcp_resource,
)

MCP_PROTOCOL_VERSION = "2025-03-26"
MCP_SUPPORTED_VERSIONS = ("2025-03-26", "2024-11-05")
_SERVER_INFO = {"name": "agentopsflow", "version": "1.7.0"}
_SERVER_INSTRUCTIONS = (
    "AgentOpsFlow local-first AI DevOps MCP Server. "
    "Use these scoped tools to inspect projects, manage pre-confirmed local dev services, "
    "trigger and diagnose CI/Eval pipeline runs, inspect sanitized evaluation failures, "
    "stage human-reviewable evaluation candidates, and view deployment status. "
    "Sensitive governance actions (secrets, gate waivers, candidate/proposal approvals, "
    "policy edits, and releases) remain strictly human-only."
)


def _scrub(value: Any, redactor: Redactor) -> Any:
    if isinstance(value, str):
        return redactor.redact(value)
    if isinstance(value, list):
        return [_scrub(item, redactor) for item in value]
    if isinstance(value, dict):
        return {redactor.redact(str(k)): _scrub(v, redactor) for k, v in value.items()}
    return value


def _ok(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _err(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err_obj: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err_obj["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err_obj}


def _handle_initialize(params: Mapping[str, Any]) -> dict[str, Any]:
    requested = params.get("protocolVersion")
    version = (
        requested
        if isinstance(requested, str) and requested in MCP_SUPPORTED_VERSIONS
        else MCP_PROTOCOL_VERSION
    )
    return {
        "protocolVersion": version,
        "capabilities": {
            "tools": {"listChanged": False},
            "resources": {"subscribe": False, "listChanged": False},
        },
        "serverInfo": dict(_SERVER_INFO),
        "instructions": _SERVER_INSTRUCTIONS,
    }


def _handle_tools_list(ctx: AccessContext) -> dict[str, Any]:
    tools = [
        {
            "name": op.name,
            "description": op.description,
            "inputSchema": op.input_schema,
            "annotations": op.mcp_annotations(),
        }
        for op in list_scoped_operations(ctx.role)
    ]
    return {"tools": tools}


def _tool_error_result(code: str, message: str, redactor: Redactor) -> dict[str, Any]:
    payload = {"error": {"code": code, "message": redactor.redact(message)}}
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
        "structuredContent": payload,
        "isError": True,
    }


def _handle_tools_call(
    db: Session,
    state: Any,
    ctx: AccessContext,
    params: Mapping[str, Any],
) -> dict[str, Any]:
    name = params.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Missing tool name")
    raw_args = params.get("arguments")
    if raw_args is None:
        args: Mapping[str, Any] = {}
    elif isinstance(raw_args, Mapping):
        args = raw_args
    else:
        raise ValueError("Tool arguments must be a JSON object")
    redactor = redactor_for(state, ctx)
    rt = ToolRuntime(db=db, state=state, ctx=ctx, redactor=redactor)
    try:
        raw_result = execute_scoped_operation(rt, name.strip(), args)
    except ServiceError as exc:
        db.rollback()
        return _tool_error_result(exc.code, str(exc), redactor)
    except ValidationError as exc:
        db.rollback()
        return _tool_error_result("VALIDATION_ERROR", str(exc.errors()[0]["msg"]), redactor)
    clean_result = _scrub(raw_result, redactor)
    return {
        "content": [
            {"type": "text", "text": json.dumps(clean_result, ensure_ascii=False)}
        ],
        "structuredContent": clean_result,
        "isError": False,
    }


def _handle_resources_list() -> dict[str, Any]:
    return {
        "resources": [
            {
                "uri": "aof://projects",
                "name": "Workspace Projects",
                "description": "Active projects in the current Workspace with local dev workspace summaries.",
                "mimeType": "application/json",
            }
        ]
    }


def _handle_resource_templates_list() -> dict[str, Any]:
    return {
        "resourceTemplates": [
            {
                "uriTemplate": "aof://projects/{project_id}/context",
                "name": "Project Context",
                "description": "Sanitized local_dev_workspace ProjectContext for a project.",
                "mimeType": "application/json",
            },
            {
                "uriTemplate": "aof://projects/{project_id}/workspace",
                "name": "Project Local Workspace",
                "description": "Local bindings, services, runtimes, and port leases for a project.",
                "mimeType": "application/json",
            },
        ]
    }


def _handle_resources_read(
    db: Session,
    state: Any,
    ctx: AccessContext,
    params: Mapping[str, Any],
) -> dict[str, Any]:
    uri = params.get("uri")
    if not isinstance(uri, str) or not uri.strip():
        raise ValueError("Missing resource URI")
    redactor = redactor_for(state, ctx)
    rt = ToolRuntime(db=db, state=state, ctx=ctx, redactor=redactor)
    clean_result = _scrub(read_mcp_resource(rt, uri.strip()), redactor)
    return {
        "contents": [
            {
                "uri": uri.strip(),
                "mimeType": "application/json",
                "text": json.dumps(clean_result, ensure_ascii=False),
            }
        ]
    }


def _dispatch_one(
    db: Session,
    state: Any,
    ctx: AccessContext,
    message: Any,
) -> dict[str, Any] | None:
    if not isinstance(message, Mapping) or message.get("jsonrpc") != "2.0":
        return _err(None, -32600, "Invalid Request")
    method = message.get("method")
    if not isinstance(method, str) or not method:
        return _err(message.get("id"), -32600, "Invalid Request")
    is_notification = "id" not in message
    req_id = message.get("id")
    raw_params = message.get("params")
    if raw_params is not None and not isinstance(raw_params, Mapping):
        return None if is_notification else _err(req_id, -32602, "Invalid params")
    params: Mapping[str, Any] = raw_params or {}

    if method == "notifications/initialized" or method.startswith("notifications/"):
        return None
    if method == "ping":
        return None if is_notification else _ok(req_id, {})
    if method == "initialize":
        return None if is_notification else _ok(req_id, _handle_initialize(params))
    if method == "tools/list":
        return None if is_notification else _ok(req_id, _handle_tools_list(ctx))
    if method == "resources/list":
        return None if is_notification else _ok(req_id, _handle_resources_list())
    if method == "resources/templates/list":
        return None if is_notification else _ok(req_id, _handle_resource_templates_list())

    try:
        if method == "tools/call":
            result = _handle_tools_call(db, state, ctx, params)
            return None if is_notification else _ok(req_id, result)
        if method == "resources/read":
            result = _handle_resources_read(db, state, ctx, params)
            return None if is_notification else _ok(req_id, result)
    except ValueError as exc:
        return None if is_notification else _err(req_id, -32602, str(exc))
    except ServiceError as exc:
        db.rollback()
        return None if is_notification else _err(req_id, -32001, str(exc), {"code": exc.code})
    return None if is_notification else _err(req_id, -32601, f"Method not found: {method}")


def handle_mcp_payload(
    db: Session,
    state: Any,
    ctx: AccessContext,
    payload: Any,
) -> dict[str, Any] | list[dict[str, Any]] | None:
    """Process one MCP JSON-RPC 2.0 request or batch. Returns None for pure notifications."""
    if isinstance(payload, list):
        if not payload or len(payload) > 32:
            return _err(None, -32600, "Invalid JSON-RPC batch")
        responses = [
            resp
            for item in payload
            if (resp := _dispatch_one(db, state, ctx, item)) is not None
        ]
        return responses or None
    return _dispatch_one(db, state, ctx, payload)
