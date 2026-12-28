r"""Thin MCP stdio bridge forwarding JSON-RPC frames to AgentOpsFlow `/mcp`.

Supports two transport modes:
1. Zero-port Desktop IPC (Windows Named Pipe / Linux Unix Domain Socket):
       AOF_MCP_TOKEN=aof_tok_... python -m app.mcp --pipe \\.\pipe\agentopsflow-<id>
   Supports optional auto-wake-to-tray (`--auto-wake`, default ON in pipe mode): if
   AgentOpsFlow Desktop is not currently running and `desktop_runtime.json` (or
   `AOF_DESKTOP_EXE`) records the desktop executable, launches it silently with
   `--background`, waits until healthy, and seamlessly completes the MCP call.
2. Streamable HTTP:
       AOF_MCP_TOKEN=aof_tok_... python -m app.mcp --url http://127.0.0.1:18000/mcp

Protocol hygiene:
- Strictly writes ONLY JSON-RPC 2.0 lines to stdout.
- Writes diagnostic/transport errors strictly to stderr and never logs tokens.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, TextIO
from urllib.parse import urlsplit

import httpx

from app.desktop_ipc import (
    IPCTransportError,
    default_pipe_path,
    pipe_request,
    read_desktop_runtime_info,
)


def _validate_mcp_url(url: str) -> str:
    parsed = urlsplit(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("MCP URL must be a valid http:// or https:// endpoint")
    return url.strip()


def _resolve_desktop_exe(explicit: str | None = None) -> Path | None:
    candidate = (explicit or os.environ.get("AOF_DESKTOP_EXE") or "").strip()
    if not candidate:
        info = read_desktop_runtime_info()
        if info and isinstance(info.get("desktop_exe"), str):
            candidate = info["desktop_exe"].strip()
    if not candidate:
        return None
    path = Path(candidate)
    return path if path.is_file() else None


def _wake_desktop_background(
    pipe_path: str,
    *,
    desktop_exe: Path | None,
    stderr: TextIO,
    wait_seconds: float = 15.0,
    launcher: Callable[[Path], Any] | None = None,
) -> bool:
    if desktop_exe is None:
        return False
    stderr.write("[agentopsflow-mcp] Desktop not running; waking silently to tray...\n")
    stderr.flush()
    try:
        if launcher is not None:
            launcher(desktop_exe)
        else:
            kwargs: dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
            }
            if os.name == "nt":
                kwargs["creationflags"] = (
                    getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                    | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                )
            else:
                kwargs["start_new_session"] = True
            subprocess.Popen([str(desktop_exe), "--background"], shell=False, **kwargs)
    except OSError as exc:
        stderr.write(f"[agentopsflow-mcp] Failed to launch desktop: {type(exc).__name__}\n")
        stderr.flush()
        return False

    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        try:
            status, _, _ = pipe_request(
                pipe_path, method="GET", path="/api/v1/system/health", timeout=1.5
            )
            if status == 200:
                return True
        except (FileNotFoundError, IPCTransportError, OSError):
            pass
        time.sleep(0.25)
    return False


def _send_via_pipe(
    pipe_path: str,
    headers: dict[str, str],
    payload: Any,
    *,
    auto_wake: bool,
    desktop_exe: Path | None,
    stderr: TextIO,
    timeout: float,
    launcher: Callable[[Path], Any] | None = None,
) -> tuple[int, str]:
    raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    try:
        status, _, resp_body = pipe_request(
            pipe_path,
            method="POST",
            path="/mcp",
            headers=headers,
            body=raw_body,
            timeout=timeout,
        )
        return status, resp_body.decode("utf-8", errors="replace")
    except (FileNotFoundError, IPCTransportError):
        if auto_wake and _wake_desktop_background(
            pipe_path, desktop_exe=desktop_exe, stderr=stderr, launcher=launcher
        ):
            status, _, resp_body = pipe_request(
                pipe_path,
                method="POST",
                path="/mcp",
                headers=headers,
                body=raw_body,
                timeout=timeout,
            )
            return status, resp_body.decode("utf-8", errors="replace")
        raise


def _configure_utf8_stream(
    stream: TextIO, *, errors: str = "strict", newline: str | None = None
) -> TextIO:
    """Reconfigure TextIOWrapper streams to strict UTF-8 so Windows cp936 cannot corrupt JSON-RPC."""
    reconfigure = getattr(stream, "reconfigure", None)
    if callable(reconfigure):
        kwargs: dict[str, Any] = {"encoding": "utf-8", "errors": errors}
        if newline is not None:
            kwargs["newline"] = newline
        try:
            reconfigure(**kwargs)
        except (OSError, ValueError, AttributeError):
            pass
    return stream


def _configure_utf8_stdio() -> None:
    if sys.stdin is not None:
        _configure_utf8_stream(sys.stdin, errors="replace")
    if sys.stdout is not None:
        _configure_utf8_stream(sys.stdout, errors="strict", newline="\n")
    if sys.stderr is not None:
        _configure_utf8_stream(sys.stderr, errors="replace")


def _write_jsonrpc_error(stdout: TextIO, req_id: Any, code: int, message: str) -> None:
    err = {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": message},
    }
    stdout.write(json.dumps(err, ensure_ascii=False) + "\n")
    stdout.flush()


def run_stdio_bridge(
    *,
    url: str | None = None,
    pipe: str | None = None,
    token: str,
    workspace_id: str | None = None,
    auto_wake: bool = True,
    desktop_exe: Path | None = None,
    launcher: Callable[[Path], Any] | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout: float = 60.0,
) -> int:
    in_stream = _configure_utf8_stream(
        sys.stdin if stdin is None else stdin, errors="replace"
    )
    out_stream = _configure_utf8_stream(
        sys.stdout if stdout is None else stdout, errors="strict", newline="\n"
    )
    err_stream = _configure_utf8_stream(
        sys.stderr if stderr is None else stderr, errors="replace"
    )
    if not pipe and not url:
        raise ValueError("Either 'pipe' or 'url' must be provided")
    target_url = _validate_mcp_url(url) if (url and not pipe) else None
    headers: dict[str, str] = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if workspace_id:
        headers["X-Workspace-Id"] = workspace_id

    resolved_exe = desktop_exe or _resolve_desktop_exe() if pipe else None
    http_client = (
        httpx.Client(transport=transport, timeout=timeout, follow_redirects=False)
        if target_url is not None
        else None
    )
    try:
        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                _write_jsonrpc_error(out_stream, None, -32700, "Parse error")
                continue

            try:
                if pipe:
                    status_code, text = _send_via_pipe(
                        pipe,
                        headers,
                        parsed,
                        auto_wake=auto_wake,
                        desktop_exe=resolved_exe,
                        stderr=err_stream,
                        timeout=timeout,
                        launcher=launcher,
                    )
                else:
                    assert http_client is not None and target_url is not None
                    resp = http_client.post(target_url, headers=headers, json=parsed)
                    status_code = resp.status_code
                    text = resp.content.decode("utf-8", errors="replace")
            except (httpx.HTTPError, FileNotFoundError, IPCTransportError, OSError) as exc:
                err_stream.write(f"[agentopsflow-mcp] transport error: {type(exc).__name__}\n")
                err_stream.flush()
                if isinstance(parsed, dict) and "id" in parsed:
                    msg = (
                        "AgentOpsFlow Desktop is not running. Launch it from the tray/Start Menu or enable auto-wake."
                        if pipe
                        else "Upstream MCP server unreachable"
                    )
                    _write_jsonrpc_error(out_stream, parsed.get("id"), -32000, msg)
                continue

            if status_code == 202 or not text.strip():
                continue
            if status_code >= 400:
                if isinstance(parsed, dict) and "id" in parsed:
                    _write_jsonrpc_error(
                        out_stream,
                        parsed.get("id"),
                        -32002,
                        f"MCP HTTP error {status_code}",
                    )
                continue
            out_stream.write(text.strip() + "\n")
            out_stream.flush()
    finally:
        if http_client is not None:
            http_client.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    _configure_utf8_stdio()
    parser = argparse.ArgumentParser(
        prog="python -m app.mcp",
        description="AgentOpsFlow MCP stdio bridge -> Zero-port Desktop IPC or Streamable HTTP /mcp",
    )
    parser.add_argument(
        "--pipe",
        default=os.environ.get("AOF_MCP_PIPE") or None,
        help="Zero-port Desktop IPC endpoint (Windows Named Pipe or Linux UDS). Pass 'auto' to use default desktop pipe.",
    )
    parser.add_argument(
        "--url",
        default=os.environ.get("AOF_MCP_URL", "http://127.0.0.1:18000/mcp"),
        help="AgentOpsFlow Streamable HTTP MCP URL (used when --pipe is omitted)",
    )
    parser.add_argument(
        "--no-auto-wake",
        action="store_true",
        help="Disable silent auto-launch of AgentOpsFlow Desktop when --pipe is offline.",
    )
    args = parser.parse_args(argv)
    token = (os.environ.get("AOF_MCP_TOKEN") or "").strip()
    if not token:
        sys.stderr.write("[agentopsflow-mcp] AOF_MCP_TOKEN environment variable is required.\n")
        return 2
    workspace_id = (os.environ.get("AOF_WORKSPACE_ID") or "").strip() or None

    pipe_target: str | None = args.pipe
    if pipe_target == "auto":
        info = read_desktop_runtime_info()
        pipe_target = (
            str(info["pipe"])
            if info and isinstance(info.get("pipe"), str) and info["pipe"].strip()
            else default_pipe_path()
        )
    auto_wake = (
        not args.no_auto_wake
        and os.environ.get("AOF_MCP_AUTO_START", "1").strip().lower() not in ("0", "false", "no")
    )
    try:
        return run_stdio_bridge(
            url=None if pipe_target else args.url,
            pipe=pipe_target,
            token=token,
            workspace_id=workspace_id,
            auto_wake=auto_wake,
        )
    except ValueError as exc:
        sys.stderr.write(f"[agentopsflow-mcp] {exc}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
