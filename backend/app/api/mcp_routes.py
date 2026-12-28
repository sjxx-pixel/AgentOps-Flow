"""Thin Streamable HTTP MCP endpoint (`/mcp`) implementing Anthropic MCP 2025-03-26."""

from __future__ import annotations

import json
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import APIRouter, Header, Request, Response
from fastapi.responses import JSONResponse
from pydantic import SecretBytes

from app.api.deps import Database, canonical_id
from app.core.context import AccessContext, Principal
from app.core.errors import forbidden, unauthenticated
from app.domains.workspaces.agent_tokens import AGENT_TOKEN_PREFIX, authenticate_agent_token
from app.domains.workspaces.membership import resolve
from app.mcp.protocol import MCP_PROTOCOL_VERSION, handle_mcp_payload

router = APIRouter()
_MAX_MCP_BODY_BYTES = 1 * 1024 * 1024  # 1 MiB cap on MCP JSON-RPC requests
_ALLOWED_ORIGIN_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _check_origin(origin: str | None) -> None:
    """Enforce Anthropic Streamable HTTP 2025-03-26 Origin check to prevent DNS rebinding / CSRF."""
    if not origin:
        return
    parsed = urlsplit(origin)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or host not in _ALLOWED_ORIGIN_HOSTS:
        raise forbidden()


def _authenticate_mcp(
    request: Request,
    db: Database,
    authorization: str | None,
    x_workspace_id: str | None,
) -> AccessContext:
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise unauthenticated()
    expected_wid = canonical_id(x_workspace_id) if x_workspace_id else None
    corr = request.state.correlation_id
    if token.startswith(AGENT_TOKEN_PREFIX):
        ctx = authenticate_agent_token(
            db, token, expected_workspace_id=expected_wid, correlation_id=corr
        )
        request.state.access_context = ctx
        return ctx
    principal = request.app.state.identity.verify(SecretBytes(token.encode("utf-8")))
    wid = expected_wid or principal.workspace_id
    base_ctx = resolve(db, wid, principal, corr)
    db.commit()
    # Any caller operating via `/mcp` is strictly constrained as a machine principal (ADR-0014).
    scoped_ctx = AccessContext(
        principal=Principal(
            id=base_ctx.principal.id,
            workspace_id=base_ctx.workspace_id,
            display_name=base_ctx.principal.display_name,
            machine=True,
        ),
        workspace_id=base_ctx.workspace_id,
        role=base_ctx.role,
        correlation_id=corr,
    )
    request.state.access_context = scoped_ctx
    return scoped_ctx


@router.post("/mcp")
async def mcp_post(
    request: Request,
    db: Database,
    authorization: Annotated[str | None, Header()] = None,
    x_workspace_id: Annotated[str | None, Header()] = None,
    origin: Annotated[str | None, Header()] = None,
) -> Response:
    _check_origin(origin)
    ctx = _authenticate_mcp(request, db, authorization, x_workspace_id)
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > _MAX_MCP_BODY_BYTES:
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "MCP request exceeds 1 MiB limit"},
                },
                status_code=413,
                headers={"Cache-Control": "no-store"},
            )
        raw.extend(chunk)
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Parse error"},
            },
            status_code=400,
            headers={"Cache-Control": "no-store"},
        )
    result = handle_mcp_payload(db, request.app.state, ctx, payload)
    headers = {
        "Cache-Control": "no-store",
        "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
    }
    if result is None:
        return Response(status_code=202, headers=headers)
    return JSONResponse(result, status_code=200, headers=headers)


@router.get("/mcp")
def mcp_get() -> Response:
    """Stateless Streamable HTTP MCP server does not open unsolicited SSE streams (405 per spec)."""
    return Response(
        status_code=405,
        headers={"Allow": "POST, DELETE", "Cache-Control": "no-store"},
    )


@router.delete("/mcp")
def mcp_delete(
    request: Request,
    db: Database,
    authorization: Annotated[str | None, Header()] = None,
    x_workspace_id: Annotated[str | None, Header()] = None,
    origin: Annotated[str | None, Header()] = None,
) -> Response:
    _check_origin(origin)
    _authenticate_mcp(request, db, authorization, x_workspace_id)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})
