"""Create the child suspended, assign its entire tree to a job, then resume."""

import ctypes as c
import os
import re
import socket
import subprocess
from collections import OrderedDict
from ctypes import wintypes as w
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from .log_buffer import PipeCollector
from .network_addrs import is_ipv6_address, normalize_bind_address
from .process import ManagedProcessIdentity, launch
from .win32_ports import (
    inspect_port_owner as _win32_inspect_port_owner,
    list_tcp_listeners as _win32_list_tcp_listeners,
    query_job_pids as _win32_query_job_pids,
)

MAX_RETAINED_BUFFERS = 64

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
CREATE_SUSPENDED = 0x4
STILL_ACTIVE = 259


class _Limits(c.Structure):
    _fields_ = [
        ("process_time", c.c_int64),
        ("job_time", c.c_int64),
        ("flags", w.DWORD),
        ("working_min", c.c_size_t),
        ("working_max", c.c_size_t),
        ("active", w.DWORD),
        ("affinity", c.c_size_t),
        ("priority", w.DWORD),
        ("scheduling", w.DWORD),
    ]


class _Extended(c.Structure):
    _fields_ = [
        ("basic", _Limits),
        ("counters", c.c_uint64 * 6),
        ("memory", c.c_size_t * 4),
    ]


if os.name == "nt":
    import _winapi
    import msvcrt

    kernel = c.WinDLL("kernel32", use_last_error=True)

    def _api(name, result, *args):
        fn = getattr(kernel, name)
        fn.argtypes = args
        fn.restype = result
        return fn

    create_job = _api("CreateJobObjectW", w.HANDLE, c.c_void_p, w.LPCWSTR)
    configure = _api(
        "SetInformationJobObject", w.BOOL, w.HANDLE, c.c_int, c.c_void_p, w.DWORD
    )
    assign = _api("AssignProcessToJobObject", w.BOOL, w.HANDLE, w.HANDLE)
    in_job = _api("IsProcessInJob", w.BOOL, w.HANDLE, w.HANDLE, c.POINTER(w.BOOL))
    open_job = _api("OpenJobObjectW", w.HANDLE, w.DWORD, w.BOOL, w.LPCWSTR)
    kill_job = _api("TerminateJobObject", w.BOOL, w.HANDLE, w.UINT)
    open_process = _api("OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
    get_times = _api(
        "GetProcessTimes", w.BOOL, w.HANDLE, *([c.POINTER(w.FILETIME)] * 4)
    )
    exit_code = _api("GetExitCodeProcess", w.BOOL, w.HANDLE, c.POINTER(w.DWORD))
    resume = _api("ResumeThread", w.DWORD, w.HANDLE)
    close = _api("CloseHandle", w.BOOL, w.HANDLE)


def _check(ok):
    if not ok:
        raise c.WinError(c.get_last_error())
    return ok


def _started(process) -> str:
    creation, exit_time, system, user = (w.FILETIME() for _ in range(4))
    _check(get_times(process, creation, exit_time, system, user))
    ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
    return (
        datetime(1601, 1, 1, tzinfo=UTC) + timedelta(microseconds=ticks // 10)
    ).isoformat(timespec="microseconds")


def _suspended(cwd, argv, env):
    # CPython's CreateProcess primitive retains the primary thread handle, which
    # Popen closes. Explicit application name, no command interpreter or shell.
    # Capture stdout/stderr via OS pipes into a bounded, non-blocking ring buffer.
    out_r, out_w = os.pipe()
    err_r, err_w = os.pipe()
    try:
        with open(os.devnull, "rb") as null_in:
            stdin = msvcrt.get_osfhandle(null_in.fileno())
            h_out = msvcrt.get_osfhandle(out_w)
            h_err = msvcrt.get_osfhandle(err_w)
            os.set_handle_inheritable(stdin, True)
            os.set_handle_inheritable(h_out, True)
            os.set_handle_inheritable(h_err, True)
            info = subprocess.STARTUPINFO(
                dwFlags=subprocess.STARTF_USESTDHANDLES,
                hStdInput=stdin,
                hStdOutput=h_out,
                hStdError=h_err,
                lpAttributeList={"handle_list": [stdin, h_out, h_err]},
            )
            flags = (
                CREATE_SUSPENDED
                | subprocess.CREATE_NEW_PROCESS_GROUP
                | subprocess.CREATE_NO_WINDOW
            )
            process, primary, pid, _ = _winapi.CreateProcess(
                argv[0],
                subprocess.list2cmdline(argv),
                None,
                None,
                True,
                flags,
                env,
                str(cwd),
                info,
            )
            return process, primary, pid, out_r, err_r
    except BaseException:
        os.close(out_r)
        os.close(err_r)
        raise
    finally:
        os.close(out_w)
        os.close(err_w)


class Win32ProcessManager:
    def __init__(self):
        if os.name != "nt":
            raise NotImplementedError("Win32ProcessManager requires Windows")
        self.owned = {}
        self._collectors: OrderedDict[ManagedProcessIdentity, PipeCollector] = OrderedDict()
        self._exit_codes: OrderedDict[ManagedProcessIdentity, int] = OrderedDict()

    def check_port_available(self, bind_address: str, port: int) -> bool:
        normalized = normalize_bind_address(bind_address)
        if normalized is None or type(port) is not int or not 1 <= port <= 65535:
            return False
        listeners = _win32_list_tcp_listeners(normalized)
        if listeners is not None and any(
            listen_port == port for listen_port, _pid in listeners
        ):
            return False
        with socket.socket(
            socket.AF_INET6 if is_ipv6_address(normalized) else socket.AF_INET
        ) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                sock.bind((normalized, port))
                return True
            except OSError:
                return False

    def spawn(self, root: Path, spec: dict) -> ManagedProcessIdentity:
        cwd, argv, env = launch(root, spec)
        if not self.check_port_available(spec["bind_address"], spec["port"]):
            raise ValueError("PORT_IN_USE_EXTERNAL")
        name = "Local\\aof-" + uuid4().hex
        c.set_last_error(0)
        job = _check(create_job(None, name))
        try:
            if c.get_last_error() == 183:
                raise ValueError("JOB_ALREADY_EXISTS")
            limits = _Extended()
            limits.basic.flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            _check(configure(job, 9, c.byref(limits), c.sizeof(limits)))
            process, primary, pid, out_r, err_r = _suspended(cwd, argv, env)
            collector_started = False
            try:
                _check(assign(job, process))
                identity = ManagedProcessIdentity(pid, _started(process), name)
                _check(resume(primary) != 0xFFFFFFFF)
                collector = PipeCollector(out_r, err_r)
                collector_started = True
                self.owned[identity] = (job, process)
                self._collectors[identity] = collector
                while len(self._collectors) > MAX_RETAINED_BUFFERS:
                    self._collectors.popitem(last=False)
                return identity
            except BaseException:
                _winapi.TerminateProcess(process, 1)
                close(process)
                if not collector_started:
                    os.close(out_r)
                    os.close(err_r)
                raise
            finally:
                close(primary)
        except BaseException:
            close(job)
            raise

    def _query(self, identity, terminate):
        process = open_process(PROCESS_QUERY_LIMITED_INFORMATION, False, identity.pid)
        if not process:
            return "EXITED" if c.get_last_error() == 87 else "UNKNOWN"
        job = None
        try:
            if _started(process) != identity.process_started_at:
                return "EXITED"
            code = w.DWORD()
            _check(exit_code(process, code))
            if code.value != STILL_ACTIVE:
                self._record_exit_code(identity, int(code.value))
                return "EXITED"
            if not re.fullmatch(r"Local\\aof-[0-9a-f]{32}", identity.job_name):
                return "UNKNOWN"
            job = open_job(0x0004 | 0x0008, False, identity.job_name)
            if not job:
                return "UNKNOWN"
            member = w.BOOL()
            _check(in_job(process, job, member))
            if not member.value:
                return "UNKNOWN"
            if not terminate:
                return "RUNNING"
            _check(kill_job(job, 1))
            return "STOPPED"
        finally:
            if job:
                close(job)
            close(process)

    def _observe(self, identity, terminate):
        try:
            status = self._query(identity, terminate)
        except OSError:
            return "UNKNOWN"
        if status in {"EXITED", "STOPPED"} and identity in self.owned:
            job, process = self.owned.pop(identity)
            close(job)
            _winapi.WaitForSingleObject(process, 2000)
            close(process)
            collector = self._collectors.get(identity)
            if collector is not None:
                collector.join(timeout=0.3)
        return status

    def inspect(self, identity: ManagedProcessIdentity) -> str:
        return self._observe(identity, False)

    def terminate(self, identity: ManagedProcessIdentity) -> str:
        return self._observe(identity, True)

    def job_pids(self, identity: ManagedProcessIdentity) -> set[int] | None:
        return _win32_query_job_pids(identity.job_name, identity.pid)

    def inspect_port_owner(
        self, bind_address: str, port: int
    ) -> tuple[int | None, str | None]:
        return _win32_inspect_port_owner(bind_address, port)

    def list_owned_listening_ports(
        self, identity: ManagedProcessIdentity, bind_address: str
    ) -> list[int] | None:
        pids = self.job_pids(identity)
        if pids is None:
            return None
        listeners = _win32_list_tcp_listeners(bind_address)
        if listeners is None:
            return None
        if not pids:
            return []
        ports = {port for port, owner_pid in listeners if owner_pid in pids}
        return sorted(ports)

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

    def _record_exit_code(self, identity: ManagedProcessIdentity, code: int) -> None:
        self._exit_codes[identity] = code
        while len(self._exit_codes) > MAX_RETAINED_BUFFERS:
            self._exit_codes.popitem(last=False)

    def last_exit_code(self, identity: ManagedProcessIdentity) -> int | None:
        return self._exit_codes.get(identity)

    def discard_logs(self, identity: ManagedProcessIdentity) -> None:
        collector = self._collectors.pop(identity, None)
        self._exit_codes.pop(identity, None)
        if collector is not None:
            collector.join(timeout=0.1)
