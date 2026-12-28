"""Read-only Linux /proc TCP listener, PGID, and cgroup v2 inspection (stdlib only).

Never terminates external processes and never returns absolute host paths (process
basenames from /proc/<pid>/comm only).
"""

from __future__ import annotations

import os
import socket
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

_BOOT_TIME_CACHE: int | None = None
_TCP_LISTEN_STATE = "0A"


def boot_time_seconds() -> int:
    """Read kernel boot epoch seconds (btime) from /proc/stat."""
    global _BOOT_TIME_CACHE
    if _BOOT_TIME_CACHE is not None:
        return _BOOT_TIME_CACHE
    with open("/proc/stat", encoding="ascii", errors="ignore") as handle:
        for line in handle:
            if line.startswith("btime "):
                _BOOT_TIME_CACHE = int(line.split()[1])
                return _BOOT_TIME_CACHE
    raise OSError("Missing btime in /proc/stat")


def parse_proc_stat(pid: int) -> tuple[str, int, int, int] | None:
    """Return (state, ppid, pgrp, starttime_ticks) from /proc/<pid>/stat, or None."""
    if pid <= 0:
        return None
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="ignore")
    except OSError:
        return None
    close_paren = raw.rfind(")")
    if close_paren < 0:
        return None
    fields = raw[close_paren + 2 :].split()
    if len(fields) < 20:
        return None
    try:
        return fields[0], int(fields[1]), int(fields[2]), int(fields[19])
    except ValueError:
        return None


def process_started_at_iso(pid: int, *, include_zombie: bool = False) -> str | None:
    """Return deterministic UTC microsecond ISO start time for a Linux PID."""
    parsed = parse_proc_stat(pid)
    if parsed is None:
        return None
    state, _, _, starttime_ticks = parsed
    if state == "Z" and not include_zombie:
        return None
    try:
        sysconf = getattr(os, "sysconf", None)
        if not callable(sysconf):
            return None
        clk_tck = int(sysconf("SC_CLK_TCK"))
        btime = boot_time_seconds()
    except (OSError, ValueError):
        return None
    if clk_tck <= 0:
        return None
    micros = (starttime_ticks * 1_000_000) // clk_tck
    started = datetime.fromtimestamp(btime, tz=UTC) + timedelta(microseconds=micros)
    return started.isoformat(timespec="microseconds")


def list_pgid_pids(pgid: int) -> set[int]:
    """Return all live non-zombie PIDs currently belonging to POSIX process group pgid."""
    if pgid <= 0:
        return set()
    pids: set[int] = set()
    try:
        entries = os.scandir("/proc")
    except OSError:
        return pids
    with entries:
        for entry in entries:
            if not entry.name.isdecimal():
                continue
            pid = int(entry.name)
            parsed = parse_proc_stat(pid)
            if parsed is None:
                continue
            state, _, pgrp, _ = parsed
            if pgrp == pgid and state != "Z":
                pids.add(pid)
    return pids


def list_cgroup_pids(cgroup_dir: Path) -> set[int] | None:
    """Read live PIDs from a cgroup v2 directory's cgroup.procs file."""
    procs_file = cgroup_dir / "cgroup.procs"
    try:
        raw = procs_file.read_text(encoding="ascii", errors="ignore")
    except OSError:
        return None
    pids: set[int] = set()
    for line in raw.splitlines():
        cleaned = line.strip()
        if cleaned.isdecimal():
            pid = int(cleaned)
            parsed = parse_proc_stat(pid)
            if parsed is not None and parsed[0] != "Z":
                pids.add(pid)
    return pids


def _decode_ipv4_hex(hex_addr: str) -> str | None:
    if len(hex_addr) != 8:
        return None
    try:
        raw = int(hex_addr, 16).to_bytes(4, sys.byteorder)
        return socket.inet_ntop(socket.AF_INET, raw)
    except (ValueError, OSError):
        return None


def _decode_ipv6_hex(hex_addr: str) -> str | None:
    if len(hex_addr) != 32:
        return None
    try:
        chunks = [
            int(hex_addr[i : i + 8], 16).to_bytes(4, sys.byteorder)
            for i in range(0, 32, 8)
        ]
        return socket.inet_ntop(socket.AF_INET6, b"".join(chunks))
    except (ValueError, OSError):
        return None


def _parse_proc_tcp_table(
    path: str, *, ipv6: bool, bind_address: str
) -> list[tuple[int, int]]:
    """Return [(port, inode)] for matching TCP LISTEN entries in /proc/net/tcp{,6}."""
    try:
        lines = Path(path).read_text(encoding="ascii", errors="ignore").splitlines()
    except OSError:
        return []
    matches: list[tuple[int, int]] = []
    for line in lines[1:]:
        parts = line.split()
        if len(parts) < 10 or parts[3].upper() != _TCP_LISTEN_STATE:
            continue
        hex_ip, _, hex_port = parts[1].partition(":")
        if not hex_port:
            continue
        try:
            port = int(hex_port, 16)
            inode = int(parts[9])
        except ValueError:
            continue
        if not (1 <= port <= 65535) or inode <= 0:
            continue
        ip = _decode_ipv6_hex(hex_ip) if ipv6 else _decode_ipv4_hex(hex_ip)
        if ip is None:
            continue
        if bind_address == "127.0.0.1":
            if ip in ("127.0.0.1", "0.0.0.0", "::", "::ffff:127.0.0.1"):
                matches.append((port, inode))
        elif bind_address == "::1":
            if ip in ("::1", "::"):
                matches.append((port, inode))
    return matches


def _map_socket_inodes_to_pids(target_inodes: set[int]) -> dict[int, int]:
    """Map socket inodes to owning PIDs by inspecting readable /proc/<pid>/fd links."""
    if not target_inodes:
        return {}
    found: dict[int, int] = {}
    try:
        proc_entries = os.scandir("/proc")
    except OSError:
        return found
    with proc_entries:
        for entry in proc_entries:
            if not entry.name.isdecimal():
                continue
            pid = int(entry.name)
            fd_dir = f"/proc/{pid}/fd"
            try:
                fd_entries = os.scandir(fd_dir)
            except OSError:
                continue
            with fd_entries:
                for fd_entry in fd_entries:
                    try:
                        link = os.readlink(fd_entry.path)
                    except OSError:
                        continue
                    if link.startswith("socket:[") and link.endswith("]"):
                        inode_str = link[8:-1]
                        if inode_str.isdecimal():
                            inode = int(inode_str)
                            if inode in target_inodes and inode not in found:
                                found[inode] = pid
                                if len(found) == len(target_inodes):
                                    return found
    return found


def list_tcp_listeners(bind_address: str) -> list[tuple[int, int]] | None:
    """Return [(port, pid)] for loopback TCP listeners on Linux, or None if /proc unavailable."""
    if not sys.platform.startswith("linux") or bind_address not in ("127.0.0.1", "::1"):
        return None
    if not Path("/proc/net/tcp").is_file():
        return None
    entries: list[tuple[int, int]] = []
    if bind_address == "127.0.0.1":
        entries.extend(_parse_proc_tcp_table("/proc/net/tcp", ipv6=False, bind_address=bind_address))
        entries.extend(_parse_proc_tcp_table("/proc/net/tcp6", ipv6=True, bind_address=bind_address))
    else:
        entries.extend(_parse_proc_tcp_table("/proc/net/tcp6", ipv6=True, bind_address=bind_address))
    if not entries:
        return []
    inodes = {inode for _, inode in entries}
    inode_to_pid = _map_socket_inodes_to_pids(inodes)
    return [
        (port, inode_to_pid[inode])
        for port, inode in entries
        if inode in inode_to_pid
    ]


def query_process_basename(pid: int) -> str | None:
    """Return Linux process comm name (basename only, never host directory paths)."""
    if pid <= 0:
        return None
    try:
        name = Path(f"/proc/{pid}/comm").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    return name[:120] if name else None


def inspect_port_owner(bind_address: str, port: int) -> tuple[int | None, str | None]:
    """Best-effort read-only owner lookup for an occupied Linux TCP loopback port."""
    listeners = list_tcp_listeners(bind_address)
    if not listeners:
        return None, None
    for listen_port, pid in listeners:
        if listen_port == port:
            return pid, query_process_basename(pid)
    return None, None
