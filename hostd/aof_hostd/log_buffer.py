"""Bounded, non-blocking, secret-scrubbed ring buffer for local runtime stdio capture.

Zero third-party dependencies. Never writes unredacted log files to disk and never
blocks child stdout/stderr writes even under sustained high-volume output.
"""

from __future__ import annotations

import locale
import os
import re
import threading
from collections import deque
from datetime import UTC, datetime
from typing import IO, Any

MAX_BUFFER_LINES = 500
MAX_BUFFER_BYTES = 256 * 1024
MAX_LINE_BYTES = 4096
MAX_DRAIN_LINES = 200
MAX_DRAIN_BYTES = 128 * 1024
MASK = "********"

_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SECRET_TOKEN_RE = re.compile(
    r"(?:github_pat_|gh[pousr]_|sk-|aof_tok_|xox[baprs]-|AKIA[0-9A-Z]{16})[A-Za-z0-9_.-]*"
    r"|(?:Bearer|Basic)[ \t]+[^\s,;\"']+"
    r"|https?://[^/\s@]+@"
    r"|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----",
    re.IGNORECASE,
)
_SECRET_ASSIGN_RE = re.compile(
    r"(?i)(\b[A-Z0-9_]*(?:PASSWORD|PASSWD|SECRET|TOKEN|API_?KEY|PRIVATE_KEY|ACCESS_KEY)[A-Z0-9_]*\s*[=:]\s*)([^\s,;\"'`]+)"
)


def _truncate_utf8(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return text
    suffix = " ... [truncated]"
    budget = max(0, max_bytes - len(suffix.encode("utf-8")))
    return raw[:budget].decode("utf-8", errors="ignore") + suffix


def scrub_log_line(text: str, *, max_bytes: int = MAX_LINE_BYTES) -> str:
    """Strip terminal control garbage, scrub obvious secret patterns, and cap byte size."""
    cleaned = text.rstrip("\r\n")
    cleaned = _ANSI_CSI_RE.sub("", cleaned)
    cleaned = _CTRL_RE.sub("", cleaned)
    cleaned = _SECRET_TOKEN_RE.sub(MASK, cleaned)
    cleaned = _SECRET_ASSIGN_RE.sub(rf"\1{MASK}", cleaned)
    return _truncate_utf8(cleaned, max_bytes)


class BoundedLogBuffer:
    """Thread-safe ring buffer capped by both line count and UTF-8 byte size."""

    def __init__(
        self,
        *,
        max_lines: int = MAX_BUFFER_LINES,
        max_bytes: int = MAX_BUFFER_BYTES,
    ):
        self.max_lines = max_lines
        self.max_bytes = max_bytes
        self._lock = threading.Lock()
        self._entries: deque[dict[str, Any]] = deque()
        self._total_bytes = 0
        self._next_seq = 1
        self._acked_seq = 0
        self._dropped_lines = 0
        self._dropped_bytes = 0
        self._pending_dropped_lines = 0
        self._pending_dropped_bytes = 0

    def append_line(
        self, stream: str, raw_line: str, ts: str | None = None
    ) -> None:
        stream_name = stream if stream in ("stdout", "stderr", "system") else "stdout"
        cleaned = scrub_log_line(raw_line)
        size = len(cleaned.encode("utf-8"))
        timestamp = ts or datetime.now(UTC).isoformat(timespec="microseconds")
        with self._lock:
            seq = self._next_seq
            self._next_seq += 1
            self._entries.append(
                {
                    "seq": seq,
                    "ts": timestamp,
                    "stream": stream_name,
                    "text": cleaned,
                    "_bytes": size,
                }
            )
            self._total_bytes += size
            while (
                len(self._entries) > self.max_lines
                or self._total_bytes > self.max_bytes
            ):
                if len(self._entries) <= 1 and self._total_bytes <= self.max_bytes:
                    break
                evicted = self._entries.popleft()
                evicted_bytes = int(evicted["_bytes"])
                self._total_bytes = max(0, self._total_bytes - evicted_bytes)
                self._dropped_lines += 1
                self._dropped_bytes += evicted_bytes
                if int(evicted["seq"]) > self._acked_seq:
                    self._pending_dropped_lines += 1
                    self._pending_dropped_bytes += evicted_bytes

    def peek_batch(
        self,
        *,
        max_lines: int = MAX_DRAIN_LINES,
        max_bytes: int = MAX_DRAIN_BYTES,
    ) -> tuple[list[dict[str, Any]], int, int, int]:
        """Return (lines, dropped_lines, dropped_bytes, high_seq) since last ack."""
        with self._lock:
            lines: list[dict[str, Any]] = []
            used_bytes = 0
            high_seq = self._acked_seq
            for entry in self._entries:
                seq = int(entry["seq"])
                if seq <= self._acked_seq:
                    continue
                size = int(entry["_bytes"])
                if lines and (
                    len(lines) >= max_lines or used_bytes + size > max_bytes
                ):
                    break
                lines.append(
                    {
                        "stream": entry["stream"],
                        "text": entry["text"],
                        "ts": entry["ts"],
                    }
                )
                used_bytes += size
                high_seq = seq
            return (
                lines,
                self._pending_dropped_lines,
                self._pending_dropped_bytes,
                high_seq,
            )

    def ack(
        self, high_seq: int, dropped_lines: int = 0, dropped_bytes: int = 0
    ) -> None:
        with self._lock:
            if high_seq > self._acked_seq:
                self._acked_seq = high_seq
            self._pending_dropped_lines = max(
                0, self._pending_dropped_lines - max(0, dropped_lines)
            )
            self._pending_dropped_bytes = max(
                0, self._pending_dropped_bytes - max(0, dropped_bytes)
            )

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "lines": [
                    {
                        "seq": e["seq"],
                        "ts": e["ts"],
                        "stream": e["stream"],
                        "text": e["text"],
                    }
                    for e in self._entries
                ],
                "total_bytes": self._total_bytes,
                "dropped_lines": self._dropped_lines,
                "dropped_bytes": self._dropped_bytes,
            }


def _read_chunk(stream: IO[bytes] | int, size: int) -> bytes:
    if isinstance(stream, int):
        return os.read(stream, size)
    read1 = getattr(stream, "read1", None)
    if callable(read1):
        return read1(size)
    return stream.read(size)


def _close_stream(stream: IO[bytes] | int) -> None:
    try:
        if isinstance(stream, int):
            os.close(stream)
        else:
            stream.close()
    except OSError:
        pass


def _is_utf8_encoding(name: str | None) -> bool:
    return name is not None and name.lower().replace("_", "-") in {"utf-8", "utf8"}


def _decode_log_bytes(raw: bytes) -> str:
    """Decode child output as UTF-8 first, falling back to OS/locale encoding on Windows."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        preferred = locale.getpreferredencoding(False)
        fallback = preferred
        if _is_utf8_encoding(fallback):
            get_os_enc = getattr(locale, "getencoding", None)
            os_enc = get_os_enc() if callable(get_os_enc) else None
            if os_enc and not _is_utf8_encoding(os_enc):
                fallback = os_enc
        if not fallback or _is_utf8_encoding(fallback):
            return raw.decode("utf-8", errors="replace")
        try:
            return raw.decode(fallback, errors="replace")
        except LookupError:
            return raw.decode("utf-8", errors="replace")


def _split_chunk_boundary(pending: bytearray, limit: int) -> bytes:
    cut = limit
    while cut > limit - 4 and cut > 0 and (pending[cut] & 0xC0) == 0x80:
        cut -= 1
    raw_line = bytes(pending[:cut])
    del pending[:cut]
    return raw_line


class PipeCollector:
    """Continuously drain child stdout/stderr pipes into a BoundedLogBuffer."""

    def __init__(
        self,
        stdout: IO[bytes] | int | None,
        stderr: IO[bytes] | int | None,
        *,
        max_lines: int = MAX_BUFFER_LINES,
        max_bytes: int = MAX_BUFFER_BYTES,
    ):
        self.buffer = BoundedLogBuffer(max_lines=max_lines, max_bytes=max_bytes)
        self._threads: list[threading.Thread] = []
        for name, source in (("stdout", stdout), ("stderr", stderr)):
            if source is None:
                continue
            thread = threading.Thread(
                target=self._pump,
                args=(name, source),
                name=f"aof-log-{name}",
                daemon=True,
            )
            thread.start()
            self._threads.append(thread)

    def _pump(self, stream_name: str, source: IO[bytes] | int) -> None:
        pending = bytearray()
        try:
            while True:
                try:
                    chunk = _read_chunk(source, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                pending.extend(chunk)
                while True:
                    nl = pending.find(b"\n")
                    if nl != -1:
                        raw_line = bytes(pending[:nl])
                        del pending[: nl + 1]
                        self.buffer.append_line(stream_name, _decode_log_bytes(raw_line))
                    elif len(pending) > MAX_LINE_BYTES:
                        raw_line = _split_chunk_boundary(pending, MAX_LINE_BYTES)
                        self.buffer.append_line(
                            stream_name,
                            _decode_log_bytes(raw_line) + " ... [truncated]",
                        )
                    else:
                        break
            if pending:
                self.buffer.append_line(stream_name, _decode_log_bytes(bytes(pending)))
        finally:
            _close_stream(source)

    def join(self, timeout: float = 0.3) -> None:
        for thread in self._threads:
            thread.join(timeout=timeout)
