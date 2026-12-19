"""Create the child suspended, assign its entire tree to a job, then resume."""

import ctypes as c
import os
import re
import socket
import subprocess
from ctypes import wintypes as w
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from .process import ManagedProcessIdentity, launch
from .win32_ports import (
    inspect_port_owner as _win32_inspect_port_owner,
    list_tcp_listeners as _win32_list_tcp_listeners,
    query_job_pids as _win32_query_job_pids,
)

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
    # Local runtime log capture is disabled (Option C): redirect stdio to devnull.
    with open(os.devnull, "rb") as null_in, open(os.devnull, "wb") as null_out:
        stdin = msvcrt.get_osfhandle(null_in.fileno())
        out = msvcrt.get_osfhandle(null_out.fileno())
        os.set_handle_inheritable(stdin, True)
        os.set_handle_inheritable(out, True)
        info = subprocess.STARTUPINFO(
            dwFlags=subprocess.STARTF_USESTDHANDLES,
            hStdInput=stdin,
            hStdOutput=out,
            hStdError=out,
            lpAttributeList={"handle_list": [stdin, out]},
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
        return process, primary, pid


class Win32ProcessManager:
    def __init__(self):
        if os.name != "nt":
            raise NotImplementedError("Non-Windows process management is P10-D")
        self.owned = {}

    def check_port_available(self, bind_address: str, port: int) -> bool:
        if (
            bind_address not in {"127.0.0.1", "::1"}
            or type(port) is not int
            or not 1 <= port <= 65535
        ):
            return False
        with socket.socket(
            socket.AF_INET6 if bind_address == "::1" else socket.AF_INET
        ) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                sock.bind((bind_address, port))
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
            process, primary, pid = _suspended(cwd, argv, env)
            try:
                _check(assign(job, process))
                identity = ManagedProcessIdentity(pid, _started(process), name)
                _check(resume(primary) != 0xFFFFFFFF)
                self.owned[identity] = (job, process)
                return identity
            except BaseException:
                _winapi.TerminateProcess(process, 1)
                close(process)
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
