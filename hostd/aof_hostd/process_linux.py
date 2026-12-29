"""Linux POSIX process-group (setsid/killpg) + best-effort cgroup v2 ProcessManager."""

from __future__ import annotations

import os
import re
import signal
import socket
import subprocess
import sys
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from .linux_ports import (
    inspect_port_owner as _linux_inspect_port_owner,
    list_cgroup_pids as _linux_list_cgroup_pids,
    list_pgid_pids as _linux_list_pgid_pids,
    list_tcp_listeners as _linux_list_tcp_listeners,
    parse_proc_stat as _linux_parse_proc_stat,
    process_started_at_iso as _linux_process_started_at_iso,
)
from .log_buffer import PipeCollector
from .network_addrs import is_ipv6_address, normalize_bind_address
from .process import ManagedProcessIdentity, launch

PGID_NAME_RE = re.compile(r"^pgid:([1-9][0-9]*)$")
CG2_NAME_RE = re.compile(r"^cg2:([1-9][0-9]*):(aof-[0-9a-f]{32})$")
MAX_RETAINED_BUFFERS = 64


@dataclass
class _OwnedLinuxProcess:
    proc: subprocess.Popen[bytes]
    pgid: int
    cgroup_dir: Path | None
    collector: PipeCollector


def _current_cgroup_v2_dir() -> Path | None:
    """Locate current process's cgroup v2 directory if unified hierarchy is mounted."""
    cg_root = Path("/sys/fs/cgroup")
    if not (cg_root / "cgroup.controllers").is_file():
        return None
    try:
        lines = Path("/proc/self/cgroup").read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return None
    for line in lines:
        if line.startswith("0::"):
            rel = line[3:].strip()
            if not rel or rel == "/":
                return cg_root
            candidate = (cg_root / rel.lstrip("/")).resolve()
            if candidate.is_relative_to(cg_root) and candidate.is_dir():
                return candidate
    return None


def _try_create_cgroup(pid: int) -> tuple[str | None, Path | None]:
    """Best-effort delegated cgroup v2 sub-cgroup creation for child ownership."""
    parent = _current_cgroup_v2_dir()
    if parent is None:
        return None, None
    cg_name = "aof-" + uuid4().hex
    cg_dir = parent / cg_name
    try:
        cg_dir.mkdir(mode=0o755, exist_ok=False)
        (cg_dir / "cgroup.procs").write_text(f"{pid}\n", encoding="ascii")
        return cg_name, cg_dir
    except OSError:
        try:
            cg_dir.rmdir()
        except OSError:
            pass
        return None, None


def _resolve_cgroup_dir(cg_name: str | None) -> Path | None:
    if not cg_name:
        return None
    parent = _current_cgroup_v2_dir()
    if parent is None:
        return None
    candidate = parent / cg_name
    return candidate if candidate.is_dir() else None


def _parse_group_name(job_name: str) -> tuple[int, str | None] | None:
    m_pgid = PGID_NAME_RE.fullmatch(job_name)
    if m_pgid:
        return int(m_pgid.group(1)), None
    m_cg2 = CG2_NAME_RE.fullmatch(job_name)
    if m_cg2:
        return int(m_cg2.group(1)), m_cg2.group(2)
    return None


class LinuxProcessManager:
    """Manage trusted local runtimes on Linux via setsid/killpg + best-effort cgroup v2."""

    def __init__(self) -> None:
        if not sys.platform.startswith("linux"):
            raise NotImplementedError("LinuxProcessManager requires Linux")
        self.owned: dict[ManagedProcessIdentity, _OwnedLinuxProcess] = {}
        self._collectors: OrderedDict[ManagedProcessIdentity, PipeCollector] = OrderedDict()
        self._exit_codes: OrderedDict[ManagedProcessIdentity, int] = OrderedDict()

    def check_port_available(self, bind_address: str, port: int) -> bool:
        normalized = normalize_bind_address(bind_address)
        if normalized is None or type(port) is not int or not 1 <= port <= 65535:
            return False
        family = socket.AF_INET6 if is_ipv6_address(normalized) else socket.AF_INET
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if family == socket.AF_INET6 and hasattr(socket, "IPV6_V6ONLY"):
                try:
                    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                except OSError:
                    pass
            try:
                sock.bind((normalized, port))
                return True
            except OSError:
                return False

    def _remember_collector(
        self, identity: ManagedProcessIdentity, collector: PipeCollector
    ) -> None:
        self._collectors[identity] = collector
        while len(self._collectors) > MAX_RETAINED_BUFFERS:
            self._collectors.popitem(last=False)

    def spawn(self, root: Path, spec: dict[str, Any]) -> ManagedProcessIdentity:
        cwd, argv, env = launch(root, spec)
        if not self.check_port_available(spec["bind_address"], spec["port"]):
            raise ValueError("PORT_IN_USE_EXTERNAL")
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            close_fds=True,
            start_new_session=True,
        )
        started_at = (
            _linux_process_started_at_iso(proc.pid, include_zombie=True)
            or datetime.now(UTC).isoformat(timespec="microseconds")
        )
        cg_name, cg_dir = _try_create_cgroup(proc.pid)
        job_name = f"cg2:{proc.pid}:{cg_name}" if cg_name else f"pgid:{proc.pid}"
        collector = PipeCollector(proc.stdout, proc.stderr)
        identity = ManagedProcessIdentity(proc.pid, started_at, job_name)
        self.owned[identity] = _OwnedLinuxProcess(
            proc=proc, pgid=proc.pid, cgroup_dir=cg_dir, collector=collector
        )
        self._remember_collector(identity, collector)
        return identity

    def _reap_if_owned(self, identity: ManagedProcessIdentity) -> None:
        owned = self.owned.get(identity)
        if owned is not None:
            owned.proc.poll()

    def _verify(
        self, identity: ManagedProcessIdentity
    ) -> tuple[str, int | None, Path | None]:
        parsed_group = _parse_group_name(identity.job_name)
        if parsed_group is None:
            return "UNKNOWN", None, None
        pgid, cg_name = parsed_group
        owned = self.owned.get(identity)
        cg_dir = owned.cgroup_dir if owned is not None else _resolve_cgroup_dir(cg_name)
        self._reap_if_owned(identity)

        stat_info = _linux_parse_proc_stat(identity.pid)
        if stat_info is None or stat_info[0] == "Z":
            self._reap_if_owned(identity)
            return "EXITED", pgid, cg_dir

        actual_started = _linux_process_started_at_iso(identity.pid)
        if actual_started is None or actual_started != identity.process_started_at:
            return "EXITED", None, None

        _, _, actual_pgrp, _ = stat_info
        in_cgroup = False
        if cg_dir is not None:
            cg_pids = _linux_list_cgroup_pids(cg_dir)
            in_cgroup = bool(cg_pids and identity.pid in cg_pids)
        if actual_pgrp != pgid and not in_cgroup:
            return "UNKNOWN", None, None
        return "RUNNING", pgid, cg_dir

    def _record_exit_code(self, identity: ManagedProcessIdentity, code: int) -> None:
        self._exit_codes[identity] = code
        while len(self._exit_codes) > MAX_RETAINED_BUFFERS:
            self._exit_codes.popitem(last=False)

    def last_exit_code(self, identity: ManagedProcessIdentity) -> int | None:
        return self._exit_codes.get(identity)

    def _cleanup_owned(self, identity: ManagedProcessIdentity, cg_dir: Path | None) -> None:
        owned = self.owned.pop(identity, None)
        if owned is not None:
            try:
                owned.proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                pass
            if owned.proc.returncode is not None:
                self._record_exit_code(identity, int(owned.proc.returncode))
            owned.collector.join(timeout=0.3)
            if cg_dir is None:
                cg_dir = owned.cgroup_dir
        if cg_dir is not None:
            try:
                cg_dir.rmdir()
            except OSError:
                pass

    def _signal_group(
        self, pgid: int, cg_dir: Path | None, sig: int, *, use_cgroup_kill: bool = False
    ) -> None:
        if use_cgroup_kill and cg_dir is not None:
            kill_file = cg_dir / "cgroup.kill"
            if kill_file.exists():
                try:
                    kill_file.write_text("1\n", encoding="ascii")
                except OSError:
                    pass
        killpg = getattr(os, "killpg", None)
        if callable(killpg):
            try:
                killpg(pgid, sig)
            except ProcessLookupError:
                pass
            except PermissionError:
                pass
        if cg_dir is not None:
            for pid in _linux_list_cgroup_pids(cg_dir) or set():
                try:
                    os.kill(pid, sig)
                except OSError:
                    pass

    def _group_alive_pids(self, pgid: int, cg_dir: Path | None) -> set[int]:
        pids = _linux_list_pgid_pids(pgid)
        if cg_dir is not None:
            pids |= _linux_list_cgroup_pids(cg_dir) or set()
        return pids

    def _wait_group_exit(
        self,
        identity: ManagedProcessIdentity,
        pgid: int,
        cg_dir: Path | None,
        timeout: float,
    ) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self._reap_if_owned(identity)
            if not self._group_alive_pids(pgid, cg_dir):
                return True
            time.sleep(0.05)
        self._reap_if_owned(identity)
        return not self._group_alive_pids(pgid, cg_dir)

    def inspect(self, identity: ManagedProcessIdentity) -> str:
        try:
            status, _, cg_dir = self._verify(identity)
        except OSError:
            return "UNKNOWN"
        if status == "EXITED":
            self._cleanup_owned(identity, cg_dir)
        return status

    def terminate(self, identity: ManagedProcessIdentity) -> str:
        try:
            status, pgid, cg_dir = self._verify(identity)
        except OSError:
            return "UNKNOWN"
        if status == "UNKNOWN":
            return "UNKNOWN"
        sigkill = int(getattr(signal, "SIGKILL", signal.SIGTERM))
        if status == "EXITED":
            if identity in self.owned and pgid is not None:
                if self._group_alive_pids(pgid, cg_dir):
                    self._signal_group(pgid, cg_dir, signal.SIGTERM)
                    if not self._wait_group_exit(identity, pgid, cg_dir, 1.0):
                        self._signal_group(
                            pgid, cg_dir, sigkill, use_cgroup_kill=True
                        )
                        self._wait_group_exit(identity, pgid, cg_dir, 1.5)
                self._cleanup_owned(identity, cg_dir)
            return "EXITED"
        assert pgid is not None
        self._signal_group(pgid, cg_dir, signal.SIGTERM)
        if not self._wait_group_exit(identity, pgid, cg_dir, 1.5):
            self._signal_group(pgid, cg_dir, sigkill, use_cgroup_kill=True)
            if not self._wait_group_exit(identity, pgid, cg_dir, 2.0):
                return "UNKNOWN"
        self._cleanup_owned(identity, cg_dir)
        return "STOPPED"

    def job_pids(self, identity: ManagedProcessIdentity) -> set[int] | None:
        parsed_group = _parse_group_name(identity.job_name)
        if parsed_group is None:
            return None
        pgid, cg_name = parsed_group
        owned = self.owned.get(identity)
        cg_dir = owned.cgroup_dir if owned is not None else _resolve_cgroup_dir(cg_name)
        pids = _linux_list_pgid_pids(pgid)
        if cg_dir is not None:
            pids |= _linux_list_cgroup_pids(cg_dir) or set()
        return pids

    def inspect_port_owner(
        self, bind_address: str, port: int
    ) -> tuple[int | None, str | None]:
        return _linux_inspect_port_owner(bind_address, port)

    def list_owned_listening_ports(
        self, identity: ManagedProcessIdentity, bind_address: str
    ) -> list[int] | None:
        pids = self.job_pids(identity)
        if pids is None:
            return None
        listeners = _linux_list_tcp_listeners(bind_address)
        if listeners is None:
            return None
        if not pids:
            return []
        return sorted({port for port, owner_pid in listeners if owner_pid in pids})

    def peek_logs(
        self, identity: ManagedProcessIdentity
    ) -> tuple[list[dict[str, Any]], int, int, int]:
        collector = self._collectors.get(identity)
        if collector is None:
            return [], 0, 0, 0
        return collector.buffer.peek_batch()

    def ack_logs(
        self,
        identity: ManagedProcessIdentity,
        high_seq: int,
        dropped_lines: int = 0,
        dropped_bytes: int = 0,
    ) -> None:
        collector = self._collectors.get(identity)
        if collector is not None:
            collector.buffer.ack(high_seq, dropped_lines, dropped_bytes)

    def discard_logs(self, identity: ManagedProcessIdentity) -> None:
        collector = self._collectors.pop(identity, None)
        self._exit_codes.pop(identity, None)
        if collector is not None:
            collector.join(timeout=0.1)
