"""Read-only Windows TCP listener and Job Object PID inspection (stdlib ctypes only).

Never terminates external processes and never returns absolute host paths (process
basenames only).
"""

from __future__ import annotations

import ctypes as c
import os
import re
import socket
from collections.abc import Callable
from ctypes import wintypes as w
from pathlib import Path

from .network_addrs import addrs_conflict, is_ipv6_address, normalize_bind_address

AF_INET = 2
AF_INET6 = 23
TCP_TABLE_OWNER_PID_LISTENER = 3
ERROR_INSUFFICIENT_BUFFER = 122
ERROR_MORE_DATA = 234
JOB_OBJECT_QUERY = 0x0004
JOB_OBJECT_BASIC_PROCESS_ID_LIST = 3
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
JOB_NAME_RE = re.compile(r"^Local\\aof-[0-9a-f]{32}$")


class _TcpRow4(c.Structure):
    _fields_ = [
        ("dwState", w.DWORD),
        ("dwLocalAddr", w.DWORD),
        ("dwLocalPort", w.DWORD),
        ("dwRemoteAddr", w.DWORD),
        ("dwRemotePort", w.DWORD),
        ("dwOwningPid", w.DWORD),
    ]


class _TcpRow6(c.Structure):
    _fields_ = [
        ("ucLocalAddr", c.c_ubyte * 16),
        ("dwLocalScopeId", w.DWORD),
        ("dwLocalPort", w.DWORD),
        ("ucRemoteAddr", c.c_ubyte * 16),
        ("dwRemoteScopeId", w.DWORD),
        ("dwRemotePort", w.DWORD),
        ("dwState", w.DWORD),
        ("dwOwningPid", w.DWORD),
    ]


if os.name == "nt":
    _kernel = c.WinDLL("kernel32", use_last_error=True)
    _iphlp = c.WinDLL("iphlpapi", use_last_error=True)

    _open_job = _kernel.OpenJobObjectW
    _open_job.argtypes = (w.DWORD, w.BOOL, w.LPCWSTR)
    _open_job.restype = w.HANDLE

    _query_job = _kernel.QueryInformationJobObject
    _query_job.argtypes = (w.HANDLE, c.c_int, c.c_void_p, w.DWORD, c.POINTER(w.DWORD))
    _query_job.restype = w.BOOL

    _open_proc = _kernel.OpenProcess
    _open_proc.argtypes = (w.DWORD, w.BOOL, w.DWORD)
    _open_proc.restype = w.HANDLE

    _query_image = _kernel.QueryFullProcessImageNameW
    _query_image.argtypes = (w.HANDLE, w.DWORD, w.LPWSTR, c.POINTER(w.DWORD))
    _query_image.restype = w.BOOL

    _close_handle = _kernel.CloseHandle
    _close_handle.argtypes = (w.HANDLE,)
    _close_handle.restype = w.BOOL

    _get_tcp_table = _iphlp.GetExtendedTcpTable
    _get_tcp_table.argtypes = (
        c.c_void_p,
        c.POINTER(w.DWORD),
        w.BOOL,
        w.ULONG,
        c.c_int,
        w.ULONG,
    )
    _get_tcp_table.restype = w.DWORD


def _port_from_dword(raw: int) -> int:
    return socket.ntohs(raw & 0xFFFF)


def _v4_addr_str(raw_addr: int) -> str:
    return socket.inet_ntoa(raw_addr.to_bytes(4, "little"))


def _v6_addr_str(raw_bytes: c.Array) -> str:
    return socket.inet_ntop(socket.AF_INET6, bytes(raw_bytes))


def _fetch_tcp_table(family: int) -> bytes | None:
    if os.name != "nt":
        return None
    size = w.DWORD(0)
    rc = _get_tcp_table(None, c.byref(size), False, family, TCP_TABLE_OWNER_PID_LISTENER, 0)
    if rc != ERROR_INSUFFICIENT_BUFFER or size.value == 0:
        return None
    for _ in range(3):
        buf = (c.c_ubyte * (size.value + 512))()
        buf_size = w.DWORD(len(buf))
        rc = _get_tcp_table(
            buf, c.byref(buf_size), False, family, TCP_TABLE_OWNER_PID_LISTENER, 0
        )
        if rc == 0:
            return bytes(buf[: buf_size.value])
        if rc != ERROR_INSUFFICIENT_BUFFER:
            return None
        size = buf_size
    return None


def list_tcp_listeners(bind_address: str) -> list[tuple[int, int]] | None:
    """Return [(port, pid)] for TCP listeners conflicting with bind_address, or None on error."""
    normalized = normalize_bind_address(bind_address)
    if os.name != "nt" or normalized is None:
        return None
    family = AF_INET6 if is_ipv6_address(normalized) else AF_INET
    raw = _fetch_tcp_table(family)
    if raw is None or len(raw) < 4:
        return None
    count = int.from_bytes(raw[:4], "little")
    row_cls = _TcpRow6 if family == AF_INET6 else _TcpRow4
    row_size = c.sizeof(row_cls)
    out: list[tuple[int, int]] = []
    offset = 4
    for _ in range(count):
        if offset + row_size > len(raw):
            break
        row = row_cls.from_buffer_copy(raw, offset)
        offset += row_size
        listen_ip = (
            _v6_addr_str(row.ucLocalAddr)
            if family == AF_INET6
            else _v4_addr_str(row.dwLocalAddr)
        )
        if addrs_conflict(normalized, listen_ip):
            port = _port_from_dword(row.dwLocalPort)
            if 1 <= port <= 65535 and row.dwOwningPid > 0:
                out.append((port, int(row.dwOwningPid)))
    return out


def query_job_pids(job_name: str, fallback_pid: int | None = None) -> set[int] | None:
    """Return live PIDs in a validated AgentOpsFlow Job Object, or None on query failure."""
    if os.name != "nt" or not JOB_NAME_RE.fullmatch(job_name):
        return None
    job = _open_job(JOB_OBJECT_QUERY, False, job_name)
    if not job:
        return None
    pids: set[int] = set()
    succeeded = False
    try:
        capacity = 32
        for _ in range(3):
            class _PidList(c.Structure):
                _fields_ = [
                    ("NumberOfAssignedProcesses", w.DWORD),
                    ("NumberOfProcessIdsInList", w.DWORD),
                    ("ProcessIdList", c.c_size_t * capacity),
                ]

            data = _PidList()
            ok = _query_job(
                job,
                JOB_OBJECT_BASIC_PROCESS_ID_LIST,
                c.byref(data),
                c.sizeof(data),
                None,
            )
            if ok:
                succeeded = True
                for i in range(min(data.NumberOfProcessIdsInList, capacity)):
                    pid = int(data.ProcessIdList[i])
                    if pid > 0:
                        pids.add(pid)
                break
            err = c.get_last_error()
            if err == ERROR_MORE_DATA and capacity < 256:
                capacity = min(256, max(capacity * 2, int(data.NumberOfAssignedProcesses) + 4))
                continue
            break
    finally:
        _close_handle(job)
    if not succeeded:
        return None
    if fallback_pid and fallback_pid > 0 and fallback_pid in pids:
        pids.add(fallback_pid)
    return pids


def query_process_basename(pid: int) -> str | None:
    """Return executable basename (e.g. 'node.exe') without leaking host directories."""
    if os.name != "nt" or pid <= 0:
        return None
    proc = _open_proc(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not proc:
        return None
    try:
        buf = c.create_unicode_buffer(1024)
        size = w.DWORD(len(buf))
        if not _query_image(proc, 0, buf, c.byref(size)):
            return None
        name = Path(buf.value).name.strip()
        return name[:120] if name else None
    finally:
        _close_handle(proc)


def inspect_port_owner(bind_address: str, port: int) -> tuple[int | None, str | None]:
    """Best-effort read-only owner lookup for an occupied TCP loopback port."""
    listeners = list_tcp_listeners(bind_address)
    if not listeners:
        return None, None
    for listen_port, pid in listeners:
        if listen_port == port:
            return pid, query_process_basename(pid)
    return None, None


def recommend_available_port(
    check_available: Callable[[str, int], bool],
    bind_address: str,
    preferred_port: int,
    exclude_ports: set[int],
    *,
    max_attempts: int = 64,
) -> int | None:
    """Find a nearby available loopback port without touching external processes."""
    start = max(1024, preferred_port + 1)
    for offset in range(max_attempts):
        candidate = start + offset
        if candidate > 65535:
            break
        if candidate in exclude_ports:
            continue
        if check_available(bind_address, candidate):
            return candidate
    return None
