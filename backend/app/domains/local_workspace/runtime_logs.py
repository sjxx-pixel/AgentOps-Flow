"""Bounded, workspace-isolated, redacted local runtime log storage under artifacts dir.

Persists capped JSONL ring files under `<artifacts_root>/<workspace_id>/local-runtime-logs/`
so SQLite never bloats and secrets are scrubbed via workspace Redactor before hitting disk.
"""

from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from uuid import UUID

from app.core.context import AccessContext
from app.core.redaction import MASK, Redactor
from app.core.security_guards import jail_path
from app.models.base import utcnow
from app.schemas import local_workspace as s

_LOG_IO_LOCK = threading.RLock()
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_EXTRA_SECRET_RE = re.compile(
    r"(?:gh[pousr]_|xox[baprs]-|AKIA[0-9A-Z]{16})[A-Za-z0-9_.-]*"
    r"|Basic[ \t]+[^\s,;\"']+"
    r"|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----",
    re.IGNORECASE,
)
_SECRET_ASSIGN_RE = re.compile(
    r"(?i)(\b[A-Z0-9_]*(?:PASSWORD|PASSWD|SECRET|TOKEN|API_?KEY|PRIVATE_KEY|ACCESS_KEY)[A-Z0-9_]*\s*[=:]\s*)([^\s,;\"'`]+)"
)


def _runtime_log_path(artifacts_root: Path, workspace_id: str, runtime_id: str) -> Path:
    if str(UUID(workspace_id)) != workspace_id or str(UUID(runtime_id)) != runtime_id:
        raise ValueError("Invalid local runtime log reference")
    return jail_path(
        artifacts_root, f"{workspace_id}/local-runtime-logs/{runtime_id}.jsonl"
    )


def _truncate_utf8(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return text
    suffix = " ... [truncated]"
    budget = max(0, max_bytes - len(suffix.encode("utf-8")))
    return raw[:budget].decode("utf-8", errors="ignore") + suffix


def scrub_runtime_log_text(text: str, redactor: Redactor | None) -> str:
    cleaned = text.rstrip("\r\n")
    cleaned = _ANSI_CSI_RE.sub("", cleaned)
    cleaned = _CTRL_RE.sub("", cleaned)
    if redactor is not None:
        cleaned = redactor.redact(cleaned)
    cleaned = _EXTRA_SECRET_RE.sub(MASK, cleaned)
    cleaned = _SECRET_ASSIGN_RE.sub(rf"\1{MASK}", cleaned)
    return _truncate_utf8(cleaned, s.MAX_RUNTIME_LOG_LINE_CHARS)


def _load_ring_unlocked(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    meta: dict[str, Any] = {
        "first_seq": 0,
        "last_seq": 0,
        "dropped_lines": 0,
        "dropped_bytes": 0,
        "truncated": False,
    }
    entries: list[dict[str, Any]] = []
    if not path.is_file():
        return meta, entries
    try:
        raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return meta, entries
    for raw in raw_lines:
        if not raw.strip():
            continue
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        if isinstance(row.get("meta"), dict):
            meta.update(row["meta"])
        elif (
            isinstance(row.get("seq"), int)
            and isinstance(row.get("ts"), str)
            and row.get("stream") in ("stdout", "stderr", "system")
            and isinstance(row.get("text"), str)
        ):
            entries.append(row)
    return meta, entries


def _write_ring_unlocked(
    path: Path, meta: dict[str, Any], entries: list[dict[str, Any]]
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as tmp:
        tmp.write(json.dumps({"meta": meta}, separators=(",", ":")) + "\n")
        for entry in entries:
            tmp.write(json.dumps(entry, separators=(",", ":")) + "\n")
        tmp.flush()
        os.fsync(tmp.fileno())
        tmp_name = tmp.name
    try:
        if os.name != "nt":
            os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def _trim_ring(
    entries: list[dict[str, Any]],
    *,
    max_lines: int = s.MAX_RUNTIME_LOG_LINES,
    max_bytes: int = s.MAX_RUNTIME_LOG_BYTES,
) -> tuple[list[dict[str, Any]], int, int, int]:
    """Enforce bounded line and UTF-8 byte limits, returning (kept, retained_bytes, dropped_lines, dropped_bytes)."""
    sizes = [len(item["text"].encode("utf-8")) for item in entries]
    total_bytes = sum(sizes)
    start = 0
    dropped_lines = 0
    dropped_bytes = 0
    while (len(entries) - start) > max_lines or total_bytes > max_bytes:
        if (len(entries) - start) <= 1 and total_bytes <= max_bytes:
            break
        total_bytes -= sizes[start]
        dropped_bytes += sizes[start]
        dropped_lines += 1
        start += 1
    return entries[start:], max(0, total_bytes), dropped_lines, dropped_bytes


def append_runtime_logs(
    artifacts_root: Path,
    ctx: AccessContext,
    runtime_id: str,
    data: s.CompanionRuntimeLogsInput,
    redactor: Redactor,
) -> s.CompanionRuntimeLogsAckView:
    """Scrub and persist bounded runtime log lines under the workspace artifacts directory."""
    path = _runtime_log_path(artifacts_root, ctx.workspace_id, runtime_id)
    now_iso = utcnow().isoformat(timespec="microseconds")
    with _LOG_IO_LOCK:
        meta, entries = _load_ring_unlocked(path)
        next_seq = max(
            int(meta.get("last_seq", 0)),
            entries[-1]["seq"] if entries else 0,
        )
        accepted = 0
        for line in data.lines:
            next_seq += 1
            ts_str = (
                line.ts.isoformat(timespec="microseconds") if line.ts else now_iso
            )
            entries.append(
                {
                    "seq": next_seq,
                    "ts": ts_str,
                    "stream": line.stream,
                    "text": scrub_runtime_log_text(line.text, redactor),
                }
            )
            accepted += 1
        kept, _, evicted_lines, evicted_bytes = _trim_ring(entries)
        total_dropped_lines = (
            int(meta.get("dropped_lines", 0)) + data.dropped_lines + evicted_lines
        )
        total_dropped_bytes = (
            int(meta.get("dropped_bytes", 0)) + data.dropped_bytes + evicted_bytes
        )
        truncated = bool(
            meta.get("truncated", False)
            or data.dropped_lines > 0
            or data.dropped_bytes > 0
            or evicted_lines > 0
        )
        new_meta = {
            "first_seq": kept[0]["seq"] if kept else 0,
            "last_seq": next_seq,
            "dropped_lines": total_dropped_lines,
            "dropped_bytes": total_dropped_bytes,
            "truncated": truncated,
        }
        _write_ring_unlocked(path, new_meta, kept)
    return s.CompanionRuntimeLogsAckView(
        runtime_id=runtime_id,
        accepted_lines=accepted,
        last_seq=next_seq,
        truncated=truncated,
    )


def read_runtime_logs(
    artifacts_root: Path,
    ctx: AccessContext,
    runtime_id: str,
    *,
    status: str,
    redactor: Redactor | None = None,
    cursor: int | None = None,
    tail: int | None = None,
    limit: int = 200,
) -> s.RuntimeLogsView:
    """Return bounded, redacted local runtime log lines with cursor or tail support."""
    path = _runtime_log_path(artifacts_root, ctx.workspace_id, runtime_id)
    capped_limit = max(1, min(int(limit), s.MAX_RUNTIME_LOG_LINES))
    with _LOG_IO_LOCK:
        meta, entries = _load_ring_unlocked(path)
    retained_bytes = sum(len(item["text"].encode("utf-8")) for item in entries)
    first_seq = entries[0]["seq"] if entries else int(meta.get("first_seq", 0))
    last_seq = max(
        int(meta.get("last_seq", 0)),
        entries[-1]["seq"] if entries else 0,
    )
    truncated = bool(meta.get("truncated", False))
    if cursor is not None:
        selected = [item for item in entries if item["seq"] > cursor][:capped_limit]
        if cursor > 0 and first_seq > 1 and cursor < first_seq - 1:
            truncated = True
        next_cursor = selected[-1]["seq"] if selected else max(cursor, last_seq)
    else:
        tail_count = (
            max(1, min(int(tail), s.MAX_RUNTIME_LOG_LINES))
            if tail is not None
            else capped_limit
        )
        selected = entries[-tail_count:]
        next_cursor = last_seq
    lines = [
        s.RuntimeLogLineView(
            seq=int(item["seq"]),
            ts=datetime.fromisoformat(item["ts"]),
            stream=item["stream"],
            text=(
                scrub_runtime_log_text(item["text"], redactor)
                if redactor is not None
                else item["text"]
            ),
        )
        for item in selected
    ]
    return s.RuntimeLogsView(
        runtime_id=runtime_id,
        status=status,
        lines=lines,
        next_cursor=next_cursor,
        first_seq=first_seq,
        total_retained_lines=len(entries),
        total_retained_bytes=retained_bytes,
        truncated=truncated,
        dropped_lines=int(meta.get("dropped_lines", 0)),
        dropped_bytes=int(meta.get("dropped_bytes", 0)),
    )


def delete_runtime_logs(
    artifacts_root: Path | None, workspace_id: str, runtime_ids: list[str]
) -> None:
    """Best-effort cleanup of persisted local runtime log files on deletion."""
    if artifacts_root is None or not runtime_ids:
        return
    with _LOG_IO_LOCK:
        for runtime_id in runtime_ids:
            try:
                path = _runtime_log_path(artifacts_root, workspace_id, runtime_id)
                path.unlink(missing_ok=True)
            except (ValueError, OSError):
                continue
