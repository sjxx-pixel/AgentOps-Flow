"""Unified standalone sidecar dispatcher for AgentOpsFlow Desktop.

Shares one frozen Python runtime across all local desktop roles:
- `aof-sidecar backend [args...]`         -> Zero-port FastAPI ASGI IPC host (`app.desktop_ipc`)
- `aof-sidecar hostd [args...]`           -> Zero-port local host companion (`aof_hostd`)
- `aof-sidecar mcp [args...]`             -> Zero-port MCP stdio bridge (`app.mcp`)
- `aof-sidecar eval [args...]`            -> Local Eval SDK inner-loop runner (`aof_eval_sdk.cli`)
- `aof-sidecar import-failures [args...]` -> Failure log flywheel importer (`aof_eval_sdk.cli`)
"""

from __future__ import annotations

import multiprocessing
from pathlib import Path
import sys


def _configure_utf8_stdio() -> None:
    """Force UTF-8 stdio so Windows cp936/GBK locales never corrupt JSON/IPC streams."""
    for name, errors in (("stdin", None), ("stdout", None), ("stderr", "replace")):
        stream = getattr(sys, name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            kwargs: dict[str, str] = {"encoding": "utf-8"}
            if errors is not None:
                kwargs["errors"] = errors
            try:
                reconfigure(**kwargs)
            except (OSError, ValueError, AttributeError):
                pass


def _ensure_dev_paths() -> None:
    if getattr(sys, "frozen", False):
        return
    repo_root = Path(__file__).resolve().parents[2]
    for sub in ("backend", "hostd", "sdk/python"):
        candidate = str(repo_root / sub)
        if candidate not in sys.path:
            sys.path.insert(0, candidate)


def main(argv: list[str] | None = None) -> int:
    multiprocessing.freeze_support()
    _configure_utf8_stdio()
    _ensure_dev_paths()
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        sys.stdout.write(
            "Usage: aof-sidecar <backend|hostd|mcp|eval|import-failures> [args...]\n"
            "  backend          Start zero-port FastAPI Named Pipe / UDS control plane\n"
            "  hostd            Run local host companion (pair / root / run / status)\n"
            "  mcp              Run zero-port MCP stdio bridge (--pipe auto)\n"
            "  eval             Run local Eval SDK inner-loop suite (`aof eval ...`)\n"
            "  import-failures  Stage OTLP/OpenInference/JSONL failures as DRAFT candidates\n"
        )
        return 0

    role, rest = args[0], args[1:]
    if role == "backend":
        from app.desktop_ipc import main as backend_main

        return int(backend_main(rest) or 0)
    if role == "hostd":
        from aof_hostd.cli import main as hostd_main

        hostd_main(rest)
        return 0
    if role == "mcp":
        from app.mcp.__main__ import main as mcp_main

        return int(mcp_main(rest) or 0)
    if role in ("eval", "import-failures"):
        from aof_eval_sdk.cli import main as eval_main

        return int(eval_main([role, *rest]) or 0)

    sys.stderr.write(
        f"[aof-sidecar] Unknown subcommand '{role}'. Expected backend|hostd|mcp|eval|import-failures.\n"
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
