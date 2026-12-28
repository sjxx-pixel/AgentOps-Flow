"""AgentOpsFlow Scoped Agent Operation Catalog and MCP Server (ADR-0014).

Lives at the application composition boundary (mirroring `project_context.py`,
`project_deletion.py`, and `reconciliation.py`) and delegates strictly to existing
domain public operations with workspace-scoped machine `AccessContext`s.
"""

from .catalog import ScopedOperation, list_scoped_operations
from .protocol import (
    MCP_PROTOCOL_VERSION,
    MCP_SUPPORTED_VERSIONS,
    handle_mcp_payload,
)

__all__ = [
    "MCP_PROTOCOL_VERSION",
    "MCP_SUPPORTED_VERSIONS",
    "ScopedOperation",
    "handle_mcp_payload",
    "list_scoped_operations",
]
