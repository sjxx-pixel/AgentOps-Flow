"""Platform-isolated Input-only Runner, Independent Recorder, and Protected Ed25519 Verifier."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_EVEN
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Protocol
from urllib.parse import urlsplit, urlunsplit

import httpx

from app.core.attestation import (
    LocalEd25519Signer,
    canonical_manifest_bytes,
    compute_judge_config_fingerprint as compute_judge_config_fingerprint,
    manifest_digest,
    serialize_projected_inputs_jsonl,
    sha256_str,
)
from app.core.security_guards import resolve_endpoint
from app.core.statistics import nearest_rank_percentile as nearest_rank_percentile
from app.domains.evaluations.metric_registry import resolve_metric_definition

SAFE_SUT_ENV_KEYS = frozenset(
    {
        "PATH",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "TEMP",
        "TMP",
        "LANG",
        "LC_ALL",
        "PYTHONIOENCODING",
        "PYTHONUTF8",
        "PYTHONPATH",
    }
)
FORBIDDEN_SUT_ENV_PREFIXES = (
    "AOF_",
    "OPENAI_",
    "ANTHROPIC_",
    "GEMINI_",
    "GOOGLE_API",
    "DEEPSEEK_",
    "JUDGE_",
    "VERIFIER_",
    "JWT_",
    "AGENTOPSFLOW_",
    "MASTER_KEY",
    "ED25519_",
)
MAX_SUT_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_TOTAL_RECORDING_BYTES = 32 * 1024 * 1024
_CASE_INPUT_FIELDS = (
    "case_key",
    "category",
    "tags_json",
    "is_critical",
    "input_json",
    "expected_output_json",
    "expected_tools_json",
    "expected_contexts_json",
)


def _six(value: Decimal) -> str:
    return str(value.quantize(Decimal("0.000001"), rounding=ROUND_HALF_EVEN))


def json_strict_equal(left: Any, right: Any) -> bool:
    """Type-sensitive JSON equality (rejects Python bool==int coercion like True == 1)."""
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    if type(left) is not type(right):
        return False
    if isinstance(left, list):
        return len(left) == len(right) and all(
            json_strict_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, dict):
        if left.keys() != right.keys():
            return False
        return all(json_strict_equal(left[k], right[k]) for k in left)
    return left == right


def _sanitize_sut_env(extra_env: dict[str, str] | None = None) -> dict[str, str]:
    """Construct a minimal, secret-free environment for an untrusted SUT process."""
    env: dict[str, str] = {}
    for key in SAFE_SUT_ENV_KEYS:
        if key in os.environ:
            env[key] = os.environ[key]
    for key, value in (extra_env or {}).items():
        upper = key.upper()
        if any(upper.startswith(prefix) for prefix in FORBIDDEN_SUT_ENV_PREFIXES):
            raise ValueError(f"Forbidden secret/platform environment variable for SUT: {key}")
        env[key] = value
    return env


def _sut_request_payload(projected_case: dict[str, Any]) -> dict[str, Any]:
    """Strictly project ONLY input fields sent across the SUT boundary."""
    return {
        "case_key": projected_case["case_key"],
        "input_json": projected_case["input_json"],
        "input_hash": projected_case["input_hash"],
    }


def compute_projected_inputs_sha256(cases: list[dict[str, Any]]) -> str:
    _, digest_hex = serialize_projected_inputs_jsonl(cases)
    return digest_hex


def compute_full_dataset_sha256(expected_cases: dict[str, dict[str, Any]]) -> str:
    ordered = [
        {field: expected_cases[k][field] for field in _CASE_INPUT_FIELDS}
        for k in sorted(expected_cases)
    ]
    return hashlib.sha256(canonical_manifest_bytes(ordered)).hexdigest()


def _validate_and_pin_sut_url(base_url: str, *, allow_remote: bool) -> tuple[str, str, str]:
    """Validate SUT URL and return (normalized_base_url, pinned_ip_base_url, host_header)."""
    parsed = urlsplit(base_url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("Invalid SUT endpoint URL")
    resolved_ip_str = resolve_endpoint(
        base_url, allow_operator_local=True, allow_benchmark_fakeip=False
    )
    resolved_ip = ipaddress.ip_address(resolved_ip_str)
    if not allow_remote and not (resolved_ip.is_loopback or resolved_ip.is_private):
        raise ValueError("Remote SUT endpoints require explicit allow_remote=True")
    host_ip = f"[{resolved_ip_str}]" if resolved_ip.version == 6 else resolved_ip_str
    port = parsed.port
    pinned_netloc = f"{host_ip}:{port}" if port else host_ip
    pinned_base = urlunsplit((parsed.scheme, pinned_netloc, parsed.path.rstrip("/"), "", ""))
    host_header = f"{parsed.hostname}:{port}" if port else parsed.hostname
    return base_url.rstrip("/"), pinned_base, host_header


if os.name == "nt":
    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    _JobObjectExtendedLimitInformation = 9
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateJobObject.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL


def _create_win_job_for_process(proc: subprocess.Popen) -> int | None:
    """Assign a Windows subprocess to a Job Object with KILL_ON_JOB_CLOSE so descendants cannot survive."""
    if os.name != "nt":
        return None
    job = _kernel32.CreateJobObjectW(None, None)
    if not job:
        return None
    info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not _kernel32.SetInformationJobObject(
        job,
        _JobObjectExtendedLimitInformation,
        ctypes.byref(info),
        ctypes.sizeof(info),
    ):
        _kernel32.CloseHandle(job)
        return None
    if not _kernel32.AssignProcessToJobObject(job, int(proc._handle)):
        _kernel32.CloseHandle(job)
        return None
    return int(job)


def _terminate_process_tree(
    proc: subprocess.Popen,
    *,
    pgid: int | None = None,
    win_job: int | None = None,
) -> None:
    """Terminate the entire process group/job unconditionally, even if the parent already exited."""
    try:
        if os.name == "nt":
            if win_job is not None:
                _kernel32.TerminateJobObject(win_job, 1)
                _kernel32.CloseHandle(win_job)
            else:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    check=False,
                )
        elif pgid is not None:
            os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass
    try:
        if proc.poll() is None:
            proc.kill()
    except OSError:
        pass


class _SyncToAsyncTransport(httpx.AsyncBaseTransport):
    """Bridge synchronous httpx.BaseTransport (e.g. MockTransport) cleanly into AsyncClient."""

    def __init__(self, sync_transport: httpx.BaseTransport):
        self._sync = sync_transport

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await asyncio.to_thread(self._sync.handle_request, request)

    async def aclose(self) -> None:
        self._sync.close()


@dataclass(frozen=True)
class SUTRawResponse:
    status_code: int | None
    raw_body: bytes
    parsed: dict[str, Any] | None
    error: str | None = None


class SUTTarget(Protocol):
    def invoke(self, projected_case: dict[str, Any]) -> SUTRawResponse: ...


class HttpSUTTarget:
    """Isolated HTTP SUT client with pinned IP connection, trust_env=False, bounded streaming, and wall-clock deadline."""

    def __init__(
        self,
        base_url: str,
        *,
        path: str = "/invoke",
        timeout_seconds: float = 30.0,
        allow_remote: bool = False,
        transport: httpx.BaseTransport | None = None,
    ):
        self.base_url, self._pinned_base_url, self._host_header = _validate_and_pin_sut_url(
            base_url, allow_remote=allow_remote
        )
        self._sni_hostname = urlsplit(self.base_url).hostname or ""
        self.path = path if path.startswith("/") else f"/{path}"
        self.timeout_seconds = timeout_seconds
        self._transport = transport

    async def ainvoke(self, projected_case: dict[str, Any]) -> SUTRawResponse:
        body = canonical_manifest_bytes(_sut_request_payload(projected_case))
        target_base = self.base_url if self._transport is not None else self._pinned_base_url
        headers = {"Content-Type": "application/json", "Host": self._host_header}
        extensions = (
            {"sni_hostname": self._sni_hostname}
            if self._transport is None and target_base.startswith("https://")
            else None
        )
        async_transport: httpx.AsyncBaseTransport | None
        if self._transport is None:
            async_transport = None
        elif isinstance(self._transport, httpx.AsyncBaseTransport):
            async_transport = self._transport
        else:
            async_transport = _SyncToAsyncTransport(self._transport)

        deadline = asyncio.get_running_loop().time() + self.timeout_seconds
        client = httpx.AsyncClient(
            base_url=target_base,
            timeout=self.timeout_seconds,
            follow_redirects=False,
            trust_env=False,
            transport=async_transport,
        )
        try:
            async with asyncio.timeout_at(deadline):
                async with client.stream(
                    "POST",
                    self.path,
                    content=body,
                    headers=headers,
                    extensions=extensions,
                ) as resp:
                    status_code = resp.status_code
                    buf = bytearray()
                    async for chunk in resp.aiter_bytes():
                        if len(buf) + len(chunk) > MAX_SUT_RESPONSE_BYTES:
                            return SUTRawResponse(
                                status_code,
                                bytes(buf[:1024]),
                                None,
                                error="SUT_RESPONSE_TOO_LARGE",
                            )
                        buf.extend(chunk)
                    raw = bytes(buf)
        except (TimeoutError, httpx.TimeoutException):
            return SUTRawResponse(None, b"", None, error="SUT_TIMEOUT")
        except httpx.HTTPError as exc:
            return SUTRawResponse(None, b"", None, error=f"SUT_HTTP_ERROR:{type(exc).__name__}")
        finally:
            try:
                async with asyncio.timeout(min(0.2, self.timeout_seconds)):
                    await client.aclose()
            except (TimeoutError, httpx.HTTPError, OSError):
                pass
        try:
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                parsed = {"actual_output": parsed}
        except (UnicodeDecodeError, json.JSONDecodeError):
            return SUTRawResponse(status_code, raw, None, error="SUT_INVALID_JSON")
        err = None if 200 <= status_code < 300 else f"SUT_HTTP_{status_code}"
        return SUTRawResponse(status_code, raw, parsed, error=err)

    def invoke(self, projected_case: dict[str, Any]) -> SUTRawResponse:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self.ainvoke(projected_case))
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, self.ainvoke(projected_case)).result()


class SubprocessSUTTarget:
    """Isolated subprocess SUT runner with process-group termination, bounded pipes, and enforced wall-clock deadline."""

    def __init__(
        self,
        command: list[str],
        *,
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
        timeout_seconds: float = 30.0,
    ):
        if not command:
            raise ValueError("SUT command must not be empty")
        if cwd is not None and any(cwd.glob("*.key")):
            raise ValueError("SUT working directory must not contain private key files")
        self.command = list(command)
        self.cwd = cwd
        self.env = _sanitize_sut_env(extra_env)
        self.timeout_seconds = timeout_seconds

    def invoke(self, projected_case: dict[str, Any]) -> SUTRawResponse:
        req_bytes = canonical_manifest_bytes(_sut_request_payload(projected_case))
        popen_kwargs: dict[str, Any] = {}
        if os.name == "nt":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_kwargs["start_new_session"] = True
        with tempfile.TemporaryDirectory(prefix="aof-sut-") as isolated_dir:
            run_cwd = str(self.cwd) if self.cwd is not None else isolated_dir
            try:
                proc = subprocess.Popen(
                    self.command,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    cwd=run_cwd,
                    env=self.env,
                    shell=False,
                    **popen_kwargs,
                )
            except OSError as exc:
                return SUTRawResponse(None, b"", None, error=f"SUT_EXEC_ERROR:{type(exc).__name__}")

            pgid: int | None = None
            win_job: int | None = None
            if os.name == "nt":
                win_job = _create_win_job_for_process(proc)
            else:
                try:
                    pgid = os.getpgid(proc.pid)
                except OSError:
                    pgid = proc.pid

            buf = bytearray()
            oversized = threading.Event()

            def _writer() -> None:
                assert proc.stdin is not None
                try:
                    proc.stdin.write(req_bytes)
                    proc.stdin.flush()
                except OSError:
                    pass
                finally:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass

            def _reader() -> None:
                assert proc.stdout is not None
                try:
                    while True:
                        chunk = proc.stdout.read(65536)
                        if not chunk:
                            break
                        if len(buf) + len(chunk) > MAX_SUT_RESPONSE_BYTES:
                            oversized.set()
                            _terminate_process_tree(proc, pgid=pgid, win_job=win_job)
                            break
                        buf.extend(chunk)
                except OSError:
                    pass
                finally:
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass

            wt = threading.Thread(target=_writer, daemon=True)
            rt = threading.Thread(target=_reader, daemon=True)
            wt.start()
            rt.start()
            timed_out = False
            try:
                rc = proc.wait(timeout=self.timeout_seconds)
            except subprocess.TimeoutExpired:
                timed_out = True
                _terminate_process_tree(proc, pgid=pgid, win_job=win_job)
                win_job = None
                rc = proc.wait()
            finally:
                _terminate_process_tree(proc, pgid=pgid, win_job=win_job)
                win_job = None
                if proc.poll() is None:
                    proc.wait()
                wt.join(timeout=2.0)
                rt.join(timeout=2.0)

        if oversized.is_set():
            return SUTRawResponse(None, bytes(buf[:1024]), None, error="SUT_RESPONSE_TOO_LARGE")
        if timed_out:
            return SUTRawResponse(None, b"", None, error="SUT_TIMEOUT")
        if rt.is_alive():
            return SUTRawResponse(None, b"", None, error="SUT_READER_UNFINISHED")
        raw = bytes(buf)
        if rc != 0:
            return SUTRawResponse(rc, raw, None, error=f"SUT_EXIT_{rc}")
        try:
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                parsed = {"actual_output": parsed}
        except (UnicodeDecodeError, json.JSONDecodeError):
            return SUTRawResponse(rc, raw, None, error="SUT_INVALID_JSON")
        return SUTRawResponse(0, raw, parsed, error=None)


def _validate_hex64(value: str | None, label: str) -> str | None:
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(c not in "0123456789abcdef" for c in value)
    ):
        raise ValueError(f"Invalid {label}")
    return value


def _bundle_binding_digest(
    *,
    execution_id: str,
    challenge_sha256: str,
    commit_sha: str | None,
    authoritative_config_sha256: str,
    dataset_input_sha256: str,
    observations_json: tuple[str, ...],
    tools_independently_observed: bool = False,
    contexts_independently_observed: bool = False,
    sut_artifact_sha256: str | None = None,
    hmac_key: bytes | None = None,
) -> str:
    raw = canonical_manifest_bytes(
        {
            "version": 4,
            "execution_id": execution_id,
            "challenge_sha256": challenge_sha256,
            "commit_sha": commit_sha,
            "authoritative_config_sha256": authoritative_config_sha256,
            "dataset_input_sha256": dataset_input_sha256,
            "tools_independently_observed": bool(tools_independently_observed),
            "contexts_independently_observed": bool(contexts_independently_observed),
            "sut_artifact_sha256": sut_artifact_sha256,
            "observations_json": list(observations_json),
        }
    )
    if hmac_key is not None:
        return hmac.new(hmac_key, raw, hashlib.sha256).hexdigest()
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class ObservedBundle:
    """Immutable, execution-bound recording bundle preventing cross-execution/commit reuse."""

    execution_id: str
    challenge_sha256: str
    commit_sha: str | None
    authoritative_config_sha256: str
    dataset_input_sha256: str
    observations_json: tuple[str, ...]
    bundle_binding_sha256: str
    tools_independently_observed: bool = False
    contexts_independently_observed: bool = False
    sut_artifact_sha256: str | None = None

    @property
    def observations(self) -> tuple[dict[str, Any], ...]:
        return tuple(json.loads(item) for item in self.observations_json)


class IndependentRecorder:
    """Platform-controlled Input-only Runner & Independent Recorder."""

    def __init__(
        self,
        sut: SUTTarget,
        *,
        hmac_key: bytes | None = None,
        tool_observer: Callable[[str, int], list[dict[str, Any]] | None] | None = None,
        context_observer: Callable[[str, int], list[str] | None] | None = None,
    ):
        self.sut = sut
        self._hmac_key = hmac_key
        self._tool_observer = tool_observer
        self._context_observer = context_observer

    def run(
        self,
        projected_cases: list[dict[str, Any]],
        *,
        execution_id: str,
        challenge: str,
        authoritative_config_sha256: str,
        commit_sha: str | None = None,
        dataset_input_sha256: str | None = None,
        sut_artifact_sha256: str | None = None,
        total_trials: int = 1,
    ) -> ObservedBundle:
        if not projected_cases:
            raise ValueError("Dataset must contain at least one case")
        validated_sut_sha = _validate_hex64(sut_artifact_sha256, "sut_artifact_sha256")
        ordered = sorted(projected_cases, key=lambda c: c["case_key"])
        computed_input_sha = compute_projected_inputs_sha256(ordered)
        if dataset_input_sha256 is not None and dataset_input_sha256 != computed_input_sha:
            raise ValueError("Projected dataset input digest mismatch")

        observations_json: list[str] = []
        total_recorded_bytes = 0
        for case in ordered:
            recomputed_hash = manifest_digest(case["input_json"])
            if case.get("input_hash") != recomputed_hash:
                raise ValueError(f"Projected case input_hash mismatch for {case['case_key']}")
            req_bytes = canonical_manifest_bytes(_sut_request_payload(case))
            req_sha = hashlib.sha256(req_bytes).hexdigest()
            for trial_index in range(1, total_trials + 1):
                start = time.perf_counter()
                resp = self.sut.invoke(case)
                elapsed_ms = Decimal(str((time.perf_counter() - start) * 1000.0))
                if elapsed_ms < 0:
                    elapsed_ms = Decimal("0")
                resp_sha = hashlib.sha256(resp.raw_body).hexdigest()
                parsed = resp.parsed or {}

                # Prefer independent platform-controlled observers when configured.
                if self._tool_observer is not None:
                    actual_tools = self._tool_observer(case["case_key"], trial_index)
                else:
                    actual_tools = parsed.get("actual_tools")
                if not isinstance(actual_tools, list):
                    actual_tools = None

                if self._context_observer is not None:
                    retrieved_contexts = self._context_observer(case["case_key"], trial_index)
                else:
                    retrieved_contexts = parsed.get("retrieved_contexts")
                if not isinstance(retrieved_contexts, list) or not all(
                    isinstance(x, str) for x in retrieved_contexts
                ):
                    retrieved_contexts = None

                obs = {
                    "case_key": case["case_key"],
                    "trial_index": trial_index,
                    "input_hash": recomputed_hash,
                    "request_sha256": req_sha,
                    "response_sha256": resp_sha,
                    "observed_latency_ms": _six(elapsed_ms),
                    "status_code": resp.status_code,
                    "actual_output": parsed.get("actual_output"),
                    "actual_tools": actual_tools,
                    "retrieved_contexts": retrieved_contexts,
                    "error": resp.error,
                }
                encoded_obs = canonical_manifest_bytes(obs).decode("utf-8")
                total_recorded_bytes += len(encoded_obs.encode("utf-8"))
                if total_recorded_bytes > MAX_TOTAL_RECORDING_BYTES:
                    raise ValueError("Recorded observations exceed 32 MiB budget")
                observations_json.append(encoded_obs)

        obs_tuple = tuple(observations_json)
        challenge_sha = sha256_str(challenge)
        tools_indep = self._tool_observer is not None
        contexts_indep = self._context_observer is not None
        binding_sha = _bundle_binding_digest(
            execution_id=execution_id,
            challenge_sha256=challenge_sha,
            commit_sha=commit_sha,
            authoritative_config_sha256=authoritative_config_sha256,
            dataset_input_sha256=computed_input_sha,
            observations_json=obs_tuple,
            tools_independently_observed=tools_indep,
            contexts_independently_observed=contexts_indep,
            sut_artifact_sha256=validated_sut_sha,
            hmac_key=self._hmac_key,
        )
        return ObservedBundle(
            execution_id=execution_id,
            challenge_sha256=challenge_sha,
            commit_sha=commit_sha,
            authoritative_config_sha256=authoritative_config_sha256,
            dataset_input_sha256=computed_input_sha,
            observations_json=obs_tuple,
            bundle_binding_sha256=binding_sha,
            tools_independently_observed=tools_indep,
            contexts_independently_observed=contexts_indep,
            sut_artifact_sha256=validated_sut_sha,
        )


def _normalize_tool_calls(raw_tools: Any) -> list[dict[str, Any]] | None:
    if not isinstance(raw_tools, list):
        return None
    normalized: list[dict[str, Any]] = []
    for item in raw_tools:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            normalized.append(
                {
                    "name": item["name"],
                    "arguments": item.get("arguments")
                    if isinstance(item.get("arguments"), dict)
                    else {},
                    "result": item.get("result"),
                }
            )
    return normalized


def _trial_judge_severity(entry: dict[str, Any]) -> tuple[int, int]:
    """Rank trial representative Judge evidence strictly by Judge verdict severity first (P1-02)."""
    jv2 = entry.get("judge_v2")
    jv2_rank = (
        {"ERROR": 0, "FAIL": 1, "UNKNOWN": 2, "PASS": 3}.get(
            str(jv2.get("verdict") or ""), 0
        )
        if isinstance(jv2, dict)
        else 4
    )
    status_rank = {"ERROR": 0, "FAIL": 1, "SKIPPED": 2, "PASS": 3}.get(
        entry.get("status", "ERROR"), 0
    )
    return (jv2_rank, status_rank)


class ProtectedVerifier:
    """Isolated Verifier that scores execution-bound ObservedBundle against authoritative expected answers and signs Wire v2."""

    def __init__(
        self,
        *,
        signer: LocalEd25519Signer,
        hmac_key: bytes | None = None,
        require_independent_instrumentation: bool = True,
        evaluator_type: str = "platform-deterministic-verifier",
        evaluator_version: str = "2.0.0",
    ):
        self.signer = signer
        self._hmac_key = hmac_key
        self._require_independent_instrumentation = require_independent_instrumentation
        self.evaluator_type = evaluator_type
        self.evaluator_version = evaluator_version

    def _score_trial(
        self,
        obs: dict[str, Any],
        expected: dict[str, Any],
        *,
        tools_independently_observed: bool = False,
        contexts_independently_observed: bool = False,
    ) -> tuple[str, dict[str, str | None], str | None]:
        if obs.get("error"):
            return "ERROR", {"ExactMatch": None}, obs["error"]

        scores: dict[str, str | None] = {}
        failures: list[str] = []

        exp_output = expected.get("expected_output_json")
        if exp_output is not None:
            matched = json_strict_equal(obs.get("actual_output"), exp_output)
            scores["ExactMatch"] = "1.000000" if matched else "0.000000"
            if not matched:
                failures.append("OUTPUT_MISMATCH")

        exp_tools = expected.get("expected_tools_json")
        if exp_tools is not None:
            if self._require_independent_instrumentation and not tools_independently_observed:
                return (
                    "ERROR",
                    {**scores, "ToolSequenceMatch": None},
                    "UNINSTRUMENTED_TOOL_OBSERVATION",
                )
            if obs.get("actual_tools") is None:
                return "ERROR", {**scores, "ToolSequenceMatch": None}, "MISSING_TOOL_OBSERVATION"
            actual_tools = obs["actual_tools"]
            seq_ok = len(actual_tools) == len(exp_tools) and all(
                isinstance(act, dict)
                and isinstance(exp, dict)
                and act.get("name") == exp.get("name")
                and json_strict_equal(act.get("arguments") or {}, exp.get("arguments") or {})
                for act, exp in zip(actual_tools, exp_tools, strict=True)
            )
            scores["ToolSequenceMatch"] = "1.000000" if seq_ok else "0.000000"
            if not seq_ok:
                failures.append("TOOL_SEQUENCE_OR_ARGUMENT_MISMATCH")

        exp_contexts = expected.get("expected_contexts_json")
        if exp_contexts is not None:
            if self._require_independent_instrumentation and not contexts_independently_observed:
                return (
                    "ERROR",
                    {**scores, "SourceAttributionAccuracy": None},
                    "UNINSTRUMENTED_CONTEXT_OBSERVATION",
                )
            if obs.get("retrieved_contexts") is None:
                return (
                    "ERROR",
                    {**scores, "SourceAttributionAccuracy": None},
                    "MISSING_CONTEXT_OBSERVATION",
                )
            actual_ctx = set(obs["retrieved_contexts"])
            expected_ctx = set(exp_contexts)
            attr_ok = actual_ctx == expected_ctx
            scores["SourceAttributionAccuracy"] = "1.000000" if attr_ok else "0.000000"
            if not attr_ok:
                failures.append("SOURCE_ATTRIBUTION_MISMATCH")

        # Never fabricate a passing score when a case has no applicable expectations (fail closed).
        if not scores:
            return "ERROR", {}, "NO_APPLICABLE_ASSERTIONS"

        if failures:
            return "FAIL", scores, "; ".join(failures)
        return "PASS", scores, None

    def _validate_bundle_and_inputs(
        self,
        *,
        bundle: ObservedBundle,
        expected_cases: dict[str, dict[str, Any]],
        execution_id: str,
        challenge: str,
        authoritative_config_sha256: str,
        dataset_full_sha256: str | None,
        commit_sha: str | None,
        model_config_json: dict[str, Any] | None,
        sut_artifact_sha256: str | None,
        judge_config: dict[str, Any] | None,
        judge_fingerprint_sha256: str | None,
        has_judge_evaluator: bool,
    ) -> tuple[str, str, str | None, str | None, dict[str, Any]]:
        if not expected_cases:
            raise ValueError("Dataset must contain at least one case")
        bundle_sut = _validate_hex64(bundle.sut_artifact_sha256, "bundle.sut_artifact_sha256")
        caller_sut = _validate_hex64(sut_artifact_sha256, "sut_artifact_sha256")
        if caller_sut is not None:
            if bundle_sut is None:
                raise ValueError("sut_artifact_sha256 must be bound inside ObservedBundle")
            if caller_sut != bundle_sut:
                raise ValueError("sut_artifact_sha256 mismatches ObservedBundle")
        effective_sut = bundle_sut

        resolved_judge_fp = _validate_hex64(judge_fingerprint_sha256, "judge_fingerprint_sha256")
        if judge_config is not None:
            computed_fp = compute_judge_config_fingerprint(judge_config)
            if resolved_judge_fp is not None and resolved_judge_fp != computed_fp:
                raise ValueError("judge_fingerprint_sha256 mismatches judge_config")
            resolved_judge_fp = computed_fp

        judge_active = has_judge_evaluator or judge_config is not None or resolved_judge_fp is not None
        if judge_active:
            if (
                not isinstance(model_config_json, dict)
                or model_config_json.get("mode") != "live"
                or not isinstance(model_config_json.get("judge"), dict)
            ):
                raise ValueError(
                    "Judge-enabled protected verification requires explicit live model_config_json"
                )
            effective_model_cfg = dict(model_config_json)
        else:
            effective_model_cfg = dict(model_config_json) if model_config_json else {"mode": "deterministic"}

        expected_challenge_sha = sha256_str(challenge)
        if (
            bundle.execution_id != execution_id
            or bundle.challenge_sha256 != expected_challenge_sha
            or bundle.commit_sha != commit_sha
            or bundle.authoritative_config_sha256 != authoritative_config_sha256
        ):
            raise ValueError("Observed bundle execution/commit/challenge binding mismatch")
        recomputed_binding = _bundle_binding_digest(
            execution_id=bundle.execution_id,
            challenge_sha256=bundle.challenge_sha256,
            commit_sha=bundle.commit_sha,
            authoritative_config_sha256=bundle.authoritative_config_sha256,
            dataset_input_sha256=bundle.dataset_input_sha256,
            observations_json=bundle.observations_json,
            tools_independently_observed=bundle.tools_independently_observed,
            contexts_independently_observed=bundle.contexts_independently_observed,
            sut_artifact_sha256=bundle.sut_artifact_sha256,
            hmac_key=self._hmac_key,
        )
        if not hmac.compare_digest(bundle.bundle_binding_sha256, recomputed_binding):
            raise ValueError("Observed bundle integrity binding mismatch")

        computed_full_sha = compute_full_dataset_sha256(expected_cases)
        if dataset_full_sha256 is not None and dataset_full_sha256 != computed_full_sha:
            raise ValueError("Expected dataset full digest mismatch")
        computed_input_sha = compute_projected_inputs_sha256(list(expected_cases.values()))
        if bundle.dataset_input_sha256 != computed_input_sha:
            raise ValueError("Observed bundle input digest does not match authoritative dataset")
        return computed_input_sha, computed_full_sha, effective_sut, resolved_judge_fp, effective_model_cfg

    def _apply_judge_trial(
        self,
        *,
        case_key: str,
        obs: dict[str, Any],
        expected: dict[str, Any],
        status: str,
        scores: dict[str, str | None],
        reason: str | None,
        contexts_independently_observed: bool,
        judge_evaluator: Callable[[dict[str, Any], dict[str, Any], dict[str, Any]], dict[str, Any]],
        all_call_records: list[dict[str, Any]],
    ) -> tuple[str, str | None, dict[str, Any] | None, dict[str, str] | None]:
        # Only expose independently observed retrieval contexts as trusted context provenance (P0-03).
        obs_for_judge = {
            **obs,
            "retrieved_contexts": (
                obs.get("retrieved_contexts") if contexts_independently_observed else None
            ),
            "_contexts_independently_observed": contexts_independently_observed,
        }
        j_out = judge_evaluator(obs_for_judge, expected, dict(scores)) or {}
        for k, v in (j_out.get("scores") or {}).items():
            defn = resolve_metric_definition(str(k))
            if k in scores or defn is None or not defn.requires_judge_calibration:
                raise ValueError(
                    f"Judge evaluator cannot write or overwrite deterministic metric: {k}"
                )
            scores[k] = v
        trial_jv2: dict[str, Any] | None = None
        raw_jv2 = j_out.get("judge_v2")
        if isinstance(raw_jv2, dict):
            trial_jv2 = dict(raw_jv2)
            jv = trial_jv2.get("verdict")
            if jv == "ERROR":
                status = "ERROR"
                reason = reason or "JUDGE_ERROR"
            elif jv == "FAIL" and status == "PASS":
                status = "FAIL"
                reason = reason or "JUDGE_FAIL"
        raw_auth = j_out.get("authorized_sources")
        trial_auth_sources = (
            {str(k): str(v) for k, v in raw_auth.items()}
            if isinstance(raw_auth, dict)
            else None
        )
        for j_rec in j_out.get("call_records") or ():
            entry_rec = dict(j_rec)
            entry_rec.setdefault("case_key", case_key)
            entry_rec.setdefault("trial_index", obs["trial_index"])
            entry_rec.setdefault("sequence_no", len(all_call_records))
            all_call_records.append(entry_rec)
        return status, reason, trial_jv2, trial_auth_sources

    def _evaluate_case_observations(
        self,
        *,
        case_key: str,
        expected: dict[str, Any],
        trials_obs: list[dict[str, Any]],
        bundle: ObservedBundle,
        total_trials: int,
        judge_evaluator: Callable[[dict[str, Any], dict[str, Any], dict[str, Any]], dict[str, Any]] | None,
        all_call_records: list[dict[str, Any]],
    ) -> tuple[dict[str, Any], set[str], bool]:
        expected_input_hash = manifest_digest(expected["input_json"])
        trial_entries: list[dict[str, Any]] = []
        case_latencies: list[Decimal] = []
        case_metric_names: set[str] = set()
        last_tools = None
        for obs in trials_obs:
            if obs["input_hash"] != expected_input_hash:
                raise ValueError(f"Observation input_hash mismatch for {case_key}")
            status, scores, reason = self._score_trial(
                obs,
                expected,
                tools_independently_observed=bundle.tools_independently_observed,
                contexts_independently_observed=bundle.contexts_independently_observed,
            )
            trial_jv2 = trial_auth_sources = None
            if judge_evaluator is not None:
                status, reason, trial_jv2, trial_auth_sources = self._apply_judge_trial(
                    case_key=case_key,
                    obs=obs,
                    expected=expected,
                    status=status,
                    scores=scores,
                    reason=reason,
                    contexts_independently_observed=bundle.contexts_independently_observed,
                    judge_evaluator=judge_evaluator,
                    all_call_records=all_call_records,
                )
            case_metric_names.update(scores.keys())
            case_latencies.append(Decimal(obs["observed_latency_ms"]))
            if obs.get("actual_tools") is not None:
                last_tools = _normalize_tool_calls(obs["actual_tools"])
            trial_doc: dict[str, Any] = {
                "trial_index": obs["trial_index"],
                "status": status,
                "metric_scores_json": scores,
                "failure_reason": reason,
            }
            if trial_jv2 is not None:
                trial_doc["judge_v2"] = trial_jv2
            if trial_auth_sources is not None:
                trial_doc["authorized_sources"] = trial_auth_sources
            trial_entries.append(trial_doc)

        case_status, failure_reason, has_err = _reduce_trial_statuses(trial_entries)
        case_scores = _reduce_trial_scores(trial_entries, case_metric_names, total_trials)
        mean_latency = (
            _six(sum(case_latencies, Decimal(0)) / len(case_latencies))
            if case_latencies
            else None
        )
        evidence: dict[str, Any] = {
            "observed_trials": [
                {
                    "trial_index": o["trial_index"],
                    "request_sha256": o["request_sha256"],
                    "response_sha256": o["response_sha256"],
                    "observed_latency_ms": o["observed_latency_ms"],
                }
                for o in trials_obs
            ]
        }
        if trial_entries:
            rep_trial = min(trial_entries, key=_trial_judge_severity)
            if "judge_v2" in rep_trial:
                evidence["aof_judge_v2"] = rep_trial["judge_v2"]
            if "authorized_sources" in rep_trial:
                evidence["aof_authorized_sources"] = rep_trial["authorized_sources"]
        if total_trials > 1:
            evidence["aof_trials"] = trial_entries
        return (
            {
                "case_key": case_key,
                "input_hash": expected_input_hash,
                "status": case_status,
                "actual_output_artifact_id": None,
                "metric_scores_json": case_scores,
                "actual_tools_json": last_tools,
                "latency_ms": mean_latency,
                "tokens": None,
                "cost_usd": None,
                "failure_reason": failure_reason,
                "evidence_json": evidence,
            },
            case_metric_names,
            has_err,
        )

    def _assemble_signed_envelope(
        self,
        *,
        execution_id: str,
        challenge: str,
        pipeline_run_id: str,
        dataset_version_id: str,
        authoritative_config_sha256: str,
        computed_input_sha: str,
        computed_full_sha: str,
        commit_sha: str | None,
        trial_index: int,
        total_trials: int,
        eval_config_hash: str | None,
        effective_model_cfg: dict[str, Any],
        effective_sut_sha: str | None,
        judge_config: dict[str, Any] | None,
        resolved_judge_fp: str | None,
        cases_wire: list[dict[str, Any]],
        observations_list: list[dict[str, Any]],
        all_call_records: list[dict[str, Any]],
        include_call_records: bool,
        tools_independently_observed: bool,
        contexts_independently_observed: bool,
        metric_names: set[str],
        all_latencies: list[Decimal],
        any_error: bool,
    ) -> bytes:
        env_fp: dict[str, Any] = {
            "verifier": self.evaluator_type,
            "wire_version": 2,
            "tools_independently_observed": bool(tools_independently_observed),
            "contexts_independently_observed": bool(contexts_independently_observed),
        }
        if effective_sut_sha is not None:
            env_fp["sut_artifact_sha256"] = effective_sut_sha
        if judge_config is not None:
            env_fp["aof_judge_config"] = judge_config
        if resolved_judge_fp is not None:
            env_fp["judge_fingerprint_sha256"] = resolved_judge_fp
        if total_trials > 1:
            env_fp["aof_sampling"] = {
                "version": 1,
                "aggregation_policy": "strict-v1",
                "total_trials": total_trials,
                "eval_concurrency": 1,
            }
        cfg_hash_doc: dict[str, Any] = {
            "evaluator_type": self.evaluator_type,
            "evaluator_version": self.evaluator_version,
            "model_config_json": effective_model_cfg,
        }
        if resolved_judge_fp is not None:
            cfg_hash_doc["judge_fingerprint_sha256"] = resolved_judge_fp
        stable_eval_cfg_hash = eval_config_hash or manifest_digest(cfg_hash_doc)
        run_wire = {
            "pipeline_run_id": pipeline_run_id,
            "dataset_version_id": dataset_version_id,
            "commit_sha": commit_sha,
            "prompt_version": None,
            "evaluator_type": self.evaluator_type,
            "evaluator_version": self.evaluator_version,
            "eval_config_hash": stable_eval_cfg_hash,
            "model_config_json": effective_model_cfg,
            "env_fingerprint_json": env_fp,
            "trial_index": trial_index,
            "total_trials": total_trials,
            "metrics_json": {m: None for m in sorted(metric_names)},
            "p50_latency_ms": nearest_rank_percentile(all_latencies, 50),
            "p95_latency_ms": nearest_rank_percentile(all_latencies, 95),
            "prompt_tokens": None,
            "completion_tokens": None,
            "estimated_cost_usd": None,
            "status": "ERROR" if any_error else "COMPLETED",
            "failure_reason": "CASE_ERROR" if any_error else None,
        }
        report_payload_doc: dict[str, Any] = {
            "schema_version": 2,
            "run": run_wire,
            "cases": cases_wire,
        }
        if include_call_records:
            report_payload_doc["call_records"] = all_call_records
        report_payload_sha256 = manifest_digest(report_payload_doc)
        observations_sha256 = manifest_digest(observations_list)
        signed_at = datetime.now(timezone.utc).isoformat()
        manifest_body = {
            "schema_version": 2,
            "execution_id": execution_id,
            "challenge": challenge,
            "dataset_input_sha256": computed_input_sha,
            "dataset_full_sha256": computed_full_sha,
            "authoritative_config_sha256": authoritative_config_sha256,
            "observations_sha256": observations_sha256,
            "report_payload_sha256": report_payload_sha256,
            "signed_at": signed_at,
        }
        signature = self.signer.sign_manifest(manifest_body)
        attestation_wire = {
            "execution_id": execution_id,
            "challenge": challenge,
            "dataset_input_sha256": computed_input_sha,
            "dataset_full_sha256": computed_full_sha,
            "authoritative_config_sha256": authoritative_config_sha256,
            "observations_sha256": observations_sha256,
            "report_payload_sha256": report_payload_sha256,
            "algorithm": "ed25519",
            "key_id": self.signer.key_id,
            "signature": signature,
            "signed_at": signed_at,
        }
        envelope: dict[str, Any] = {
            "schema_version": 2,
            "run": run_wire,
            "cases": cases_wire,
            "observations": observations_list,
            "attestation": attestation_wire,
        }
        if include_call_records:
            envelope["call_records"] = all_call_records
        return canonical_manifest_bytes(envelope)

    def build_signed_report(
        self,
        *,
        bundle: ObservedBundle,
        expected_cases: dict[str, dict[str, Any]],
        execution_id: str,
        challenge: str,
        pipeline_run_id: str,
        dataset_version_id: str,
        authoritative_config_sha256: str,
        dataset_full_sha256: str | None = None,
        commit_sha: str | None = None,
        trial_index: int = 1,
        total_trials: int = 1,
        eval_config_hash: str | None = None,
        model_config_json: dict[str, Any] | None = None,
        sut_artifact_sha256: str | None = None,
        judge_config: dict[str, Any] | None = None,
        judge_fingerprint_sha256: str | None = None,
        judge_evaluator: Callable[[dict[str, Any], dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None,
        call_records: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
    ) -> bytes:
        (
            computed_input_sha,
            computed_full_sha,
            effective_sut_sha,
            resolved_judge_fp,
            effective_model_cfg,
        ) = self._validate_bundle_and_inputs(
            bundle=bundle,
            expected_cases=expected_cases,
            execution_id=execution_id,
            challenge=challenge,
            authoritative_config_sha256=authoritative_config_sha256,
            dataset_full_sha256=dataset_full_sha256,
            commit_sha=commit_sha,
            model_config_json=model_config_json,
            sut_artifact_sha256=sut_artifact_sha256,
            judge_config=judge_config,
            judge_fingerprint_sha256=judge_fingerprint_sha256,
            has_judge_evaluator=judge_evaluator is not None,
        )
        observations_list = list(bundle.observations)
        by_case: dict[str, list[dict[str, Any]]] = {}
        all_latencies: list[Decimal] = []
        for obs in observations_list:
            by_case.setdefault(obs["case_key"], []).append(obs)
            all_latencies.append(Decimal(obs["observed_latency_ms"]))

        cases_wire: list[dict[str, Any]] = []
        metric_names: set[str] = set()
        any_error = False
        all_call_records: list[dict[str, Any]] = [dict(rec) for rec in (call_records or ())]
        include_call_records = call_records is not None or judge_evaluator is not None
        for case_key in sorted(expected_cases):
            trials_obs = sorted(by_case.get(case_key, []), key=lambda o: o["trial_index"])
            case_wire, case_metrics, case_has_err = self._evaluate_case_observations(
                case_key=case_key,
                expected=expected_cases[case_key],
                trials_obs=trials_obs,
                bundle=bundle,
                total_trials=total_trials,
                judge_evaluator=judge_evaluator,
                all_call_records=all_call_records,
            )
            cases_wire.append(case_wire)
            metric_names.update(case_metrics)
            any_error = any_error or case_has_err

        return self._assemble_signed_envelope(
            execution_id=execution_id,
            challenge=challenge,
            pipeline_run_id=pipeline_run_id,
            dataset_version_id=dataset_version_id,
            authoritative_config_sha256=authoritative_config_sha256,
            computed_input_sha=computed_input_sha,
            computed_full_sha=computed_full_sha,
            commit_sha=commit_sha,
            trial_index=trial_index,
            total_trials=total_trials,
            eval_config_hash=eval_config_hash,
            effective_model_cfg=effective_model_cfg,
            effective_sut_sha=effective_sut_sha,
            judge_config=judge_config,
            resolved_judge_fp=resolved_judge_fp,
            cases_wire=cases_wire,
            observations_list=observations_list,
            all_call_records=all_call_records,
            include_call_records=include_call_records,
            tools_independently_observed=bundle.tools_independently_observed,
            contexts_independently_observed=bundle.contexts_independently_observed,
            metric_names=metric_names,
            all_latencies=all_latencies,
            any_error=any_error,
        )


def _reduce_trial_statuses(
    trial_entries: list[dict[str, Any]],
) -> tuple[str, str | None, bool]:
    statuses = {t["status"] for t in trial_entries}
    if not trial_entries or "ERROR" in statuses:
        reason = next(
            (t["failure_reason"] for t in trial_entries if t["status"] == "ERROR"),
            "MISSING_OBSERVATION",
        )
        return "ERROR", reason, True
    if statuses == {"PASS"}:
        return "PASS", None, False
    reason = next(
        (t["failure_reason"] for t in trial_entries if t["status"] != "PASS"),
        "CASE_FAILED",
    )
    return "FAIL", reason, False


def _reduce_trial_scores(
    trial_entries: list[dict[str, Any]], metric_names: set[str], total_trials: int
) -> dict[str, str | None]:
    if total_trials == 1 and trial_entries:
        return trial_entries[0]["metric_scores_json"]
    case_scores: dict[str, str | None] = {}
    for m in sorted(metric_names):
        vals = [
            Decimal(t["metric_scores_json"][m])
            for t in trial_entries
            if t["metric_scores_json"].get(m) is not None
        ]
        case_scores[m] = (
            _six(sum(vals, Decimal(0)) / len(vals))
            if len(vals) == len(trial_entries) and vals
            else None
        )
    return case_scores
