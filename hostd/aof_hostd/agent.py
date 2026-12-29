"""Outbound command loop. Persist ownership before acknowledging a launch."""

import os
import sys
import time
from collections import OrderedDict
from dataclasses import asdict
from datetime import UTC, datetime
from http.client import HTTPException
from pathlib import Path

from .client import Client, RequestError
from .compose_deps import (
    inspect_project_dependencies,
    start_project_dependencies,
    stop_project_dependencies,
)
from .config import Config
from .data_package import package_local_data
from .discovery import directory_identity, discover
from .health import probe
from .network_addrs import normalize_bind_address
from .knowledge_files import read_knowledge_files
from .process import ManagedProcessIdentity, ProcessManager
from .process_linux import LinuxProcessManager
from .process_win32 import Win32ProcessManager
from .project_discovery import (
    browse_directory,
    detect_host_environments,
    discover_projects,
    inspect_project,
)
from .snapshot import capture_and_upload_snapshot
from .win32_ports import recommend_available_port

MAX_PENDING_RESULTS = 64
MAX_RESULT_DELIVERY_ATTEMPTS = 20
MAX_EXECUTED_COMMANDS = 256
MAX_PENDING_FORGETS = 64
PORT_MISMATCH_GRACE_SECONDS = 8.0
STARTUP_PORT_TIMEOUT_SECONDS = 25.0


def default_process_manager() -> ProcessManager:
    if os.name == "nt":
        return Win32ProcessManager()
    if sys.platform.startswith("linux"):
        return LinuxProcessManager()
    raise NotImplementedError("Host companion is supported on Windows and Linux")


def _identity(row) -> ManagedProcessIdentity:
    return ManagedProcessIdentity(
        row["pid"], row["process_started_at"], row["job_name"]
    )


def _timestamp(value):
    return (
        datetime.fromisoformat(value).astimezone(UTC).isoformat(timespec="microseconds")
    )


def _matches(row, source):
    return (
        source.get("os_pid") == row["pid"]
        and source.get("os_group_id") == row["job_name"]
        and _timestamp(source["process_started_at"]) == row["process_started_at"]
    )


def _report(identifier, row, status, failure_reason=None):
    reason = failure_reason if failure_reason is not None else row.get("failure_reason")
    data = dict(
        runtime_id=identifier,
        client_run_token=row["client_run_token"],
        status=status,
        health_status=row.get("health", "UNKNOWN")
        if status == "RUNNING"
        else "UNKNOWN",
    )
    if reason:
        data["failure_reason"] = reason
    if row.get("pid"):
        data.update(
            os_pid=row["pid"],
            process_started_at=row["process_started_at"],
            os_group_id=row["job_name"],
        )
    observed_port = row.get("observed_port")
    if isinstance(observed_port, int) and 1 <= observed_port <= 65535:
        data["observed_port"] = observed_port
    return data


class HostAgent:
    def __init__(
        self,
        config: Config,
        manager: ProcessManager | None = None,
        client: Client | None = None,
    ):
        self.config = config
        self.process = manager or default_process_manager()
        self.client = client or Client(config)
        self.active = config.data["active_runtimes"]
        self.due: dict[str, float] = {}
        self.pending_results: OrderedDict[str, tuple[dict, str, bool, int]] = OrderedDict()
        self._pending_forgets: OrderedDict[str, None] = OrderedDict()
        self._executed_commands: OrderedDict[str, None] = OrderedDict()

    def _refresh_roots(self) -> None:
        reload_fn = getattr(self.config, "reload_roots", None)
        if callable(reload_fn):
            try:
                reload_fn()
            except OSError:
                pass

    def _exit_failure_reason(self, row: dict) -> str | None:
        if row.get("failure_reason"):
            return row["failure_reason"]
        code_fn = getattr(self.process, "last_exit_code", None)
        if callable(code_fn) and row.get("pid"):
            code = code_fn(_identity(row))
            if isinstance(code, int) and code != 0:
                return "PROCESS_EXITED_NONZERO"
        return None

    def _flush_logs_safe(self, identifier: str, row: dict, *, max_batches: int = 3) -> None:
        try:
            self._flush_logs(identifier, row, max_batches=max_batches)
        except RequestError as exc:
            if exc.status in {401, 403}:
                raise

    def _finish_runtime_command(self, identifier: str, row: dict, status: str) -> dict:
        if status == "UNKNOWN":
            return {
                "status": "FAILED",
                "error_code": "OWNERSHIP_UNVERIFIED",
                "observation": _report(identifier, row, status),
            }
        if status == "EXITED":
            self._flush_logs_safe(identifier, row)
            return {
                "observation": _report(
                    identifier, row, status, self._exit_failure_reason(row)
                )
            }
        return {"observation": _report(identifier, row, status)}

    def _inspect_safe(self, row: dict) -> str:
        try:
            return self.process.inspect(_identity(row))
        except OSError:
            return "UNKNOWN"

    def _drain_pending_forgets(self) -> None:
        for identifier in list(self._pending_forgets):
            self._forget(identifier)

    def _remember_executed(self, command_id: str) -> None:
        self._executed_commands[command_id] = None
        while len(self._executed_commands) > MAX_EXECUTED_COMMANDS:
            self._executed_commands.popitem(last=False)

    def _recover(self):
        # Refresh also after dropped replies, including a START claimed but never received.
        observations = []
        remote_rows = self.client.request("/runtimes/active")
        # A terminal acknowledgement may have been committed before the reply was lost.
        for identifier in self.active.keys() - {r["runtime_id"] for r in remote_rows}:
            row = self.active[identifier]
            if row.get("terminal_confirmed") or self._inspect_safe(row) == "EXITED":
                self._forget(identifier)
        for remote in remote_rows:
            identifier = remote["runtime_id"]
            row = self.active.get(identifier)
            if row and row.get("pending_terminal"):
                pt = row["pending_terminal"]
                observations.append(_report(identifier, row, pt["status"], pt["failure_reason"]))
                continue
            if row and row.get("terminal_confirmed"):
                continue
            if not row and remote["os_pid"]:
                row = dict(
                    client_run_token=remote["client_run_token"],
                    pid=remote["os_pid"],
                    process_started_at=_timestamp(remote["process_started_at"]),
                    job_name=remote["os_group_id"],
                    bind_address=remote["bind_address"],
                    port=remote["port"],
                    configured_port=remote.get("configured_port", remote["port"]),
                    is_override=bool(
                        remote.get("configured_port", remote["port"]) != remote["port"]
                    ),
                    started_monotonic=time.monotonic(),
                    observed_port=remote.get("observed_port"),
                    port_verified=remote.get("observed_port") == remote["port"],
                    health_probe_json=remote["health_probe_json"],
                )
                self.active[identifier] = row
                try:
                    self.config.save()
                except OSError:
                    pass
            if not row:
                if remote["status"] == "UNKNOWN":
                    observations.append(_report(identifier, remote, "EXITED"))
                continue
            if row["client_run_token"] != remote["client_run_token"] or (
                remote["os_pid"] and not _matches(row, remote)
            ):
                continue
            status = self._inspect_safe(row)
            if status == "EXITED":
                self._flush_logs_safe(identifier, row)
                observations.append(
                    _report(identifier, row, status, self._exit_failure_reason(row))
                )
            else:
                observations.append(_report(identifier, row, status))
        return observations

    def _flush_logs(
        self, identifier: str, row: dict, *, max_batches: int = 1
    ) -> None:
        peek_fn = getattr(self.process, "peek_logs", None)
        ack_fn = getattr(self.process, "ack_logs", None)
        if not callable(peek_fn) or not callable(ack_fn) or not row.get("pid"):
            return
        ident = _identity(row)
        for _ in range(max_batches):
            lines, dropped_lines, dropped_bytes, high_seq = peek_fn(ident)
            if not lines and dropped_lines == 0 and dropped_bytes == 0:
                return
            payload = {
                "client_run_token": row["client_run_token"],
                "lines": lines,
                "dropped_lines": dropped_lines,
                "dropped_bytes": dropped_bytes,
            }
            try:
                self.client.request(f"/runtimes/{identifier}/logs", payload)
            except RequestError as exc:
                if exc.status in {401, 403}:
                    raise
                if exc.status in {404, 409}:
                    ack_fn(ident, high_seq, dropped_lines, dropped_bytes)
                return
            except (HTTPException, OSError):
                return
            ack_fn(ident, high_seq, dropped_lines, dropped_bytes)

    def _forget(self, identifier):
        saved = self.active.pop(identifier, None)
        saved_due = self.due.pop(identifier, None)
        if saved is not None and saved.get("pid"):
            try:
                self._flush_logs(identifier, saved, max_batches=3)
            except RequestError as exc:
                if exc.status in {401, 403}:
                    raise
            discard_fn = getattr(self.process, "discard_logs", None)
            if callable(discard_fn):
                discard_fn(_identity(saved))
        try:
            self.config.save()
        except OSError:
            if saved is not None:
                saved["terminal_confirmed"] = True
                self.active[identifier] = saved
            if saved_due is not None:
                self.due[identifier] = saved_due
            self._pending_forgets[identifier] = None
            while len(self._pending_forgets) > MAX_PENDING_FORGETS:
                self._pending_forgets.popitem(last=False)
            return
        self._pending_forgets.pop(identifier, None)

    def _managed_pids(self) -> set[int]:
        pids: set[int] = set()
        job_pids_fn = getattr(self.process, "job_pids", None)
        for row in self.active.values():
            if row.get("terminal_confirmed"):
                continue
            pid = row.get("pid")
            if isinstance(pid, int) and pid > 0:
                pids.add(pid)
            if callable(job_pids_fn) and row.get("job_name"):
                try:
                    found = job_pids_fn(_identity(row))
                    if found:
                        pids.update(found)
                except OSError:
                    pass
        return pids

    def _check_ports_command(self, payload: dict) -> dict:
        bind_address = normalize_bind_address(payload.get("bind_address", "127.0.0.1"))
        raw_ports = payload.get("ports") or []
        raw_exclude = payload.get("exclude_ports") or []
        if (
            bind_address is None
            or not isinstance(raw_ports, list)
            or not isinstance(raw_exclude, list)
        ):
            raise ValueError("INVALID_LAUNCH_PROFILE")
        valid_ports = [
            p for p in raw_ports[:32] if type(p) is int and 1 <= p <= 65535
        ]
        leased_ports = {
            p for p in raw_exclude[:256] if type(p) is int and 1 <= p <= 65535
        }
        exclude = leased_ports | set(valid_ports)
        managed_pids = self._managed_pids()
        owner_fn = getattr(self.process, "inspect_port_owner", None)
        statuses: dict[str, dict] = {}
        for port in valid_ports:
            os_available = self.process.check_port_available(bind_address, port)
            if os_available and port not in leased_ports:
                statuses[str(port)] = {
                    "available": True,
                    "owner_kind": None,
                    "pid": None,
                    "process_name": None,
                    "recommended_port": None,
                }
                continue
            pid, proc_name = (
                owner_fn(bind_address, port)
                if callable(owner_fn) and not os_available
                else (None, None)
            )
            if port in leased_ports or (pid is not None and pid in managed_pids):
                owner_kind = "MANAGED"
            elif pid is not None:
                owner_kind = "EXTERNAL"
            else:
                owner_kind = "UNKNOWN"
            recommended = recommend_available_port(
                self.process.check_port_available, bind_address, port, exclude
            )
            if recommended is not None:
                exclude.add(recommended)
            statuses[str(port)] = {
                "available": False,
                "owner_kind": owner_kind,
                "pid": pid,
                "process_name": proc_name,
                "recommended_port": recommended,
            }
        return {
            "result_json": {
                "mode": "check_ports",
                "bind_address": bind_address,
                "ports": statuses,
            }
        }

    def _make_identity_fn(self, root_path):
        workspace_id = self.config.data.get("workspace_id") or ""
        if not workspace_id:
            return None
        try:
            key_id, secret = self.config.directory_identity_key()
        except (OSError, RuntimeError, NotImplementedError):
            return None

        def _compute(rel: str) -> dict | None:
            try:
                return directory_identity(
                    root_path,
                    rel,
                    workspace_id=workspace_id,
                    key_id=key_id,
                    secret=secret,
                )
            except (ValueError, OSError):
                return None

        return _compute

    def _execute_discover(self, payload: dict) -> dict:
        self._refresh_roots()
        root_path = self.config.root(payload["opaque_root_key"])
        mode = payload.get("mode", "legacy")
        rel = payload.get("relative_path", ".")
        excluded = payload.get("excluded_paths") or ()
        pinned = payload.get("pinned_roots") or ()
        identity_fn = self._make_identity_fn(root_path)
        if mode == "check_ports":
            return self._check_ports_command(payload)
        if mode == "compose_deps_inspect":
            return {
                "result_json": inspect_project_dependencies(
                    root_path,
                    rel,
                    compose_file=payload.get("compose_file"),
                    selected_services=payload.get("selected_services"),
                    local_service_ports=payload.get("local_service_ports"),
                    external_hints=payload.get("external_hints"),
                    managed_pids=self._managed_pids(),
                    check_port_available=self.process.check_port_available,
                    inspect_port_owner=getattr(self.process, "inspect_port_owner", None),
                )
            }
        if mode == "knowledge_read":
            return {
                "result_json": read_knowledge_files(
                    root_path,
                    payload["opaque_root_key"],
                    relative_path=rel,
                    allowed_extensions=payload.get("allowed_extensions") or (".md", ".txt"),
                    max_depth=int(payload.get("max_depth", 3)),
                    query=payload.get("query"),
                    item_ids=payload.get("item_ids"),
                    offset=int(payload.get("offset", 0)),
                    max_items=int(payload.get("max_items", 50)),
                    max_bytes=int(payload.get("max_bytes", 512 * 1024)),
                    max_item_bytes=int(payload.get("max_item_bytes", 32 * 1024)),
                    test_only=bool(payload.get("test_only", False)),
                )
            }
        if mode == "browse":
            return {
                "result_json": browse_directory(
                    root_path,
                    rel,
                    excluded,
                    pinned_roots=pinned,
                    identity_fn=identity_fn,
                )
            }
        if mode == "inspect":
            return {
                "result_json": {
                    "mode": "inspect",
                    "project": inspect_project(
                        root_path,
                        rel,
                        excluded,
                        pinned_roots=pinned,
                        identity_fn=identity_fn,
                    ),
                    "host_environments": detect_host_environments(),
                }
            }
        if mode == "projects":
            return {
                "result_json": discover_projects(
                    root_path,
                    payload.get("max_depth", 5),
                    rel,
                    excluded_paths=excluded,
                    pinned_roots=pinned,
                    identity_fn=identity_fn,
                )
            }
        return {"result_json": discover(root_path, payload["max_depth"], rel)}

    def _verify_start_directory(self, root, payload: dict) -> None:
        expected_dir_self = payload.get("expected_directory_self")
        if not isinstance(expected_dir_self, str) or not expected_dir_self:
            return
        id_fn = self._make_identity_fn(root)
        actual_ident = id_fn(payload.get("relative_path", ".")) if id_fn else None
        if not actual_ident or actual_ident.get("self") != expected_dir_self:
            raise ValueError("DIRECTORY_IDENTITY_MISMATCH")

    def _execute_snapshot(self, command: dict) -> dict:
        payload = command["payload_json"]
        self._refresh_roots()
        root_path = self.config.root(payload["opaque_root_key"])
        self._verify_start_directory(root_path, payload)
        rel = payload.get("relative_path", ".")
        kwargs: dict = {
            "command_id": command["id"],
            "client": self.client,
            "label": payload.get("label"),
        }
        for key in (
            "max_compressed_bytes",
            "max_uncompressed_bytes",
            "max_files",
            "max_file_bytes",
            "chunk_size_bytes",
        ):
            if isinstance(payload.get(key), int) and payload[key] > 0:
                kwargs[key] = payload[key]
        return {"result_json": capture_and_upload_snapshot(root_path, rel, **kwargs)}

    def _execute_data_package(self, command: dict) -> dict:
        payload = command["payload_json"]
        self._refresh_roots()
        root_path = self.config.root(payload["opaque_root_key"])
        self._verify_start_directory(root_path, payload)
        project_rel = payload.get("relative_path", ".")
        source_rel = str(payload.get("source_relative_path") or "").strip()
        payload_kind = str(payload.get("payload_kind") or "SQLITE_DB")
        if payload_kind not in {"SQLITE_DB", "DIRECTORY_ARCHIVE", "SQL_DUMP"}:
            raise ValueError("UNSUPPORTED_PAYLOAD_KIND")
        project_dir = (
            root_path if project_rel in {"", "."} else (root_path / project_rel)
        ).resolve()
        if not project_dir.is_relative_to(root_path.resolve()):
            raise ValueError("UNSAFE_PATH")
        staging_dir = Path(self.config.path).parent / "bootstrap-staging"
        ext = (
            ".sqlite3"
            if payload_kind == "SQLITE_DB"
            else (".tar.gz" if payload_kind == "DIRECTORY_ARCHIVE" else ".sql")
        )
        out_path = staging_dir / f"{command['id']}{ext}"
        max_bytes = int(payload.get("max_bytes") or 256 * 1024 * 1024)
        res = package_local_data(
            project_dir,
            source_rel,
            payload_kind,  # type: ignore[arg-type]
            out_path,
            max_bytes=max_bytes,
        )
        return {"result_json": res.to_dict()}

    def _execute_compose_deps(self, command: dict) -> dict:
        payload = command["payload_json"]
        self._refresh_roots()
        root_path = self.config.root(payload["opaque_root_key"])
        self._verify_start_directory(root_path, payload)
        rel = payload.get("relative_path", ".")
        action = str(payload.get("action") or "").upper()
        common_kwargs = dict(
            compose_file=payload.get("compose_file"),
            services=payload.get("services"),
            local_service_ports=payload.get("local_service_ports"),
            external_hints=payload.get("external_hints"),
            managed_pids=self._managed_pids(),
            check_port_available=self.process.check_port_available,
            inspect_port_owner=getattr(self.process, "inspect_port_owner", None),
        )
        if action == "START":
            return {"result_json": start_project_dependencies(root_path, rel, **common_kwargs)}
        if action == "STOP":
            return {"result_json": stop_project_dependencies(root_path, rel, **common_kwargs)}
        raise ValueError("UNSUPPORTED_COMMAND")

    def _dispatch_aux_command(self, kind: str, command: dict, payload: dict) -> dict | None:
        if kind == "DISCOVER":
            return self._execute_discover(payload)
        if kind == "SNAPSHOT":
            return self._execute_snapshot(command)
        if kind == "DATA_PACKAGE":
            return self._execute_data_package(command)
        if kind == "COMPOSE_DEPS":
            return self._execute_compose_deps(command)
        return None

    def _execute(self, command):
        identifier = command["target_id"]
        kind = command["command_type"]
        payload = command["payload_json"]
        token = command["client_run_token"]
        if command["host_id"] != self.config.data["host_id"] or datetime.fromisoformat(
            command["expires_at"]
        ) <= datetime.now(UTC):
            raise ValueError("COMMAND_EXPIRED")
        aux = self._dispatch_aux_command(kind, command, payload)
        if aux is not None:
            return aux
        if kind not in {"START", "STOP", "OBSERVE"}:
            raise ValueError("UNSUPPORTED_COMMAND")
        row = self.active.get(identifier)
        if row and (
            row["client_run_token"] != token
            or (payload.get("os_pid") and not _matches(row, payload))
        ):
            raise ValueError("OWNERSHIP_MISMATCH")
        if kind == "START" and not row:
            if (
                payload["host_id"] != command["host_id"]
                or payload["service_version"] < 1
            ):
                raise ValueError("INVALID_PROFILE")
            self._refresh_roots()
            root = self.config.root(payload["opaque_root_key"])
            self._verify_start_directory(root, payload)
            identity = self.process.spawn(root, payload)
            configured_port = payload.get("configured_port", payload["port"])
            row = dict(
                **asdict(identity),
                client_run_token=token,
                bind_address=payload["bind_address"],
                port=payload["port"],
                configured_port=configured_port,
                is_override=bool(payload["port"] != configured_port),
                started_monotonic=time.monotonic(),
                observed_port=None,
                port_verified=False,
                health_probe_json=payload.get("health_probe_json"),
            )
            self.active[identifier] = row
            try:
                self.config.save()
            except OSError:
                try:
                    cleanup = self.process.terminate(identity)
                except OSError:
                    cleanup = "UNKNOWN"
                if cleanup == "STOPPED":
                    self.active.pop(identifier, None)
                    return {
                        "status": "FAILED",
                        "error_code": "PERSISTENCE_FAILED",
                        "observation": _report(
                            identifier, row, "FAILED", "PERSISTENCE_FAILED"
                        ),
                    }
                return {
                    "status": "FAILED",
                    "error_code": "PERSISTENCE_FAILED_CLEANUP_UNCERTAIN",
                    "observation": _report(
                        identifier,
                        row,
                        "UNKNOWN",
                        "PERSISTENCE_FAILED_CLEANUP_UNCERTAIN",
                    ),
                }
        if not row:
            if payload.get("os_pid"):
                raise ValueError("OWNERSHIP_MISMATCH")
            return {"observation": _report(identifier, command, "EXITED")}
        identity = _identity(row)
        try:
            status = (
                self.process.terminate(identity)
                if kind == "STOP"
                else self.process.inspect(identity)
            )
        except OSError:
            status = "UNKNOWN"
        return self._finish_runtime_command(identifier, row, status)

    def _queue_result(
        self, command_id: str, result: dict, identifier: str, terminal: bool, attempts: int
    ) -> None:
        if attempts >= MAX_RESULT_DELIVERY_ATTEMPTS:
            self.pending_results.pop(command_id, None)
            return
        if command_id not in self.pending_results:
            while len(self.pending_results) >= MAX_PENDING_RESULTS:
                self.pending_results.popitem(last=False)
        self.pending_results[command_id] = (result, identifier, terminal, attempts)

    def _deliver_result(
        self,
        command_id: str,
        result: dict,
        identifier: str,
        terminal: bool,
        attempts: int = 0,
    ) -> None:
        try:
            self.client.request(f"/commands/{command_id}/result", result)
        except RequestError as exc:
            if exc.status in {401, 403}:
                raise
            if exc.status == 409:
                self.pending_results.pop(command_id, None)
                return
            self._queue_result(command_id, result, identifier, terminal, attempts + 1)
            return
        except (HTTPException, OSError):
            self._queue_result(command_id, result, identifier, terminal, attempts + 1)
            return
        self.pending_results.pop(command_id, None)
        if terminal:
            self._forget(identifier)

    def _command(self, command):
        command_id = command["id"]
        if command_id in self._executed_commands:
            pending = self.pending_results.get(command_id)
            if pending is not None:
                res, ident, term, attempts = pending
                self._deliver_result(command_id, res, ident, term, attempts)
            return
        try:
            result = {"status": "SUCCEEDED", **self._execute(command)}
        except (ValueError, OSError, KeyError, TypeError) as exc:
            code = str(exc)
            if code not in {
                "PORT_IN_USE_EXTERNAL",
                "COMMAND_EXPIRED",
                "ROOT_UNAVAILABLE",
                "OWNERSHIP_MISMATCH",
                "INVALID_LAUNCH_PROFILE",
                "INVALID_ENTRYPOINT",
                "INVALID_DEPTH",
                "EXECUTABLE_UNAVAILABLE",
                "PYTHON_ENV_UNAVAILABLE",
                "PACKAGE_MANAGER_UNAVAILABLE",
                "SCRIPT_CHANGED_RECONFIRM_REQUIRED",
                "UNSAFE_PATH",
                "PORT_OVERRIDE_FAILED",
                "LISTENING_PORT_MISMATCH",
                "PORT_NOT_LISTENING",
                "PORT_OVERRIDE_UNSUPPORTED",
                "DIRECTORY_IDENTITY_MISMATCH",
                "SNAPSHOT_EMPTY",
                "SNAPSHOT_TOO_MANY_FILES",
                "SNAPSHOT_FILE_TOO_LARGE",
                "SNAPSHOT_UNCOMPRESSED_TOO_LARGE",
                "SNAPSHOT_ARCHIVE_TOO_LARGE",
                "SNAPSHOT_CASE_COLLISION",
                "SNAPSHOT_UPLOAD_FAILED",
                "SECRET_FILE_DETECTED",
                "DATA_SOURCE_NOT_FOUND",
                "DATA_SOURCE_EMPTY",
                "INVALID_SQLITE_FILE",
                "INVALID_SQL_DUMP",
                "DATA_PACKAGE_TOO_LARGE",
                "UNSUPPORTED_PAYLOAD_KIND",
                "DOCKER_NOT_INSTALLED",
                "DOCKER_DAEMON_UNAVAILABLE",
                "DOCKER_COMMAND_TIMEOUT",
                "DEPENDENCY_PORT_CONFLICT",
                "COMPOSE_UP_FAILED",
                "COMPOSE_STOP_FAILED",
                "COMPOSE_FILE_NOT_FOUND",
                "INVALID_COMPOSE_FILE",
                "UNKNOWN_COMPOSE_SERVICE",
            }:
                code = "COMMAND_FAILED"
            result = {"status": "FAILED", "error_code": code}
        self._remember_executed(command_id)
        observation = result.get("observation", {})
        identifier = command["target_id"]
        terminal = observation.get("status") in {"EXITED", "STOPPED"}
        self._deliver_result(command_id, result, identifier, terminal)

    def _fail_managed_runtime(
        self, identifier: str, row: dict, failure_reason: str
    ) -> None:
        try:
            term_status = self.process.terminate(_identity(row))
        except OSError:
            term_status = "UNKNOWN"
        if term_status in {"STOPPED", "EXITED"}:
            row["failure_reason"] = failure_reason
            row["pending_terminal"] = {
                "status": "STOPPED",
                "failure_reason": failure_reason,
                "observed_port": row.get("observed_port"),
            }
            try:
                self.config.save()
            except OSError:
                pass
            try:
                self.client.request(
                    f"/runtimes/{identifier}/observe",
                    _report(identifier, row, "STOPPED", failure_reason),
                )
            except (HTTPException, OSError, RequestError) as exc:
                if isinstance(exc, RequestError) and exc.status in {401, 403}:
                    raise
                return
            self._forget(identifier)
        else:
            row["failure_reason"] = "OWNERSHIP_UNVERIFIED"
            self.client.request(
                f"/runtimes/{identifier}/observe",
                _report(identifier, row, "UNKNOWN", "OWNERSHIP_UNVERIFIED"),
            )

    def _report_verified_listening(
        self, identifier: str, row: dict, spec: dict | None, now: float, interval: int
    ) -> None:
        row["observed_port"] = row["port"]
        row["port_verified"] = True
        row["failure_reason"] = None
        row["health"] = (
            probe(row["bind_address"], row["port"], spec) if spec else "UNKNOWN"
        )
        self.due[identifier] = now + interval
        self.client.request(
            f"/runtimes/{identifier}/observe", _report(identifier, row, "RUNNING")
        )

    def _observe_unmatched_listener(
        self,
        identifier: str,
        row: dict,
        owned_ports: list[int],
        list_ports_fn,
        spec: dict | None,
        now: float,
        interval: int,
    ) -> None:
        was_verified = bool(row.get("port_verified"))
        row["observed_port"] = None
        row["port_verified"] = False
        started_at = row.get("started_monotonic")
        if started_at is None:
            started_at = now
            row["started_monotonic"] = started_at
        elapsed = now - started_at
        if owned_ports:
            is_override = bool(row.get("is_override"))
            if (
                is_override and row.get("configured_port") in owned_ports
            ) or elapsed >= PORT_MISMATCH_GRACE_SECONDS:
                row["observed_port"] = owned_ports[0]
                reason = (
                    "PORT_OVERRIDE_FAILED"
                    if is_override
                    else "LISTENING_PORT_MISMATCH"
                )
                self._fail_managed_runtime(identifier, row, reason)
                return
            self.due[identifier] = now + 1.0
            return
        if not self.process.check_port_available(row["bind_address"], row["port"]):
            recheck = list_ports_fn(_identity(row), row["bind_address"])
            if recheck is None:
                row["health"] = "UNKNOWN"
                self.due[identifier] = now + interval
                return
            if row["port"] in recheck:
                self._report_verified_listening(identifier, row, spec, now, interval)
                return
            self._fail_managed_runtime(identifier, row, "PORT_IN_USE_EXTERNAL")
            return
        if was_verified or elapsed >= STARTUP_PORT_TIMEOUT_SECONDS:
            row["health"] = "UNHEALTHY" if spec else "UNKNOWN"
            row["failure_reason"] = "PORT_NOT_LISTENING"
            self.due[identifier] = now + interval
            self.client.request(
                f"/runtimes/{identifier}/observe",
                _report(identifier, row, "RUNNING", "PORT_NOT_LISTENING"),
            )
            return
        row["health"] = "UNKNOWN"
        self.due[identifier] = now + 1.0
        if spec:
            self.client.request(
                f"/runtimes/{identifier}/observe", _report(identifier, row, "RUNNING")
            )

    def _observe_runtime(self, identifier: str, row: dict) -> None:
        if row.get("pending_terminal"):
            return
        spec = row.get("health_probe_json")
        now = time.monotonic()
        if self.due.get(identifier, 0) > now:
            return
        state = self._inspect_safe(row)
        if state == "EXITED":
            self._flush_logs_safe(identifier, row)
            self.client.request(
                f"/runtimes/{identifier}/observe",
                _report(identifier, row, "EXITED", self._exit_failure_reason(row)),
            )
            self._forget(identifier)
            return
        if state != "RUNNING":
            return
        list_ports_fn = getattr(self.process, "list_owned_listening_ports", None)
        interval = spec.get("interval_seconds", 5) if spec else 5
        if callable(list_ports_fn):
            owned_ports = list_ports_fn(_identity(row), row["bind_address"])
            if owned_ports is None:
                # Inspection transiently unavailable: preserve runtime, never kill (F01).
                row["health"] = "UNKNOWN"
                self.due[identifier] = now + interval
                if spec:
                    self.client.request(
                        f"/runtimes/{identifier}/observe",
                        _report(identifier, row, "RUNNING"),
                    )
                return
            if row["port"] in owned_ports:
                self._report_verified_listening(identifier, row, spec, now, interval)
                return
            self._observe_unmatched_listener(
                identifier, row, owned_ports, list_ports_fn, spec, now, interval
            )
            return
        if not spec:
            return
        row["health"] = probe(row["bind_address"], row["port"], spec)
        self.due[identifier] = now + interval
        self.client.request(
            f"/runtimes/{identifier}/observe", _report(identifier, row, "RUNNING")
        )

    def run_once(self):
        self._refresh_roots()
        self._drain_pending_forgets()
        for cmd_id, (res, ident, term, attempts) in list(self.pending_results.items()):
            self._deliver_result(cmd_id, res, ident, term, attempts)
        observations = self._recover()
        for index in range(0, max(1, len(observations)), 256):
            batch = observations[index : index + 256]
            response = self.client.request("/poll", {"observations": batch})
            for item in batch:
                if item["status"] in {"EXITED", "STOPPED"} and item["runtime_id"] in self.active:
                    self._forget(item["runtime_id"])
            for command in response["commands"]:
                self._command(command)
        for identifier, row in list(self.active.items()):
            if row.get("terminal_confirmed") or row.get("pending_terminal"):
                continue
            self._flush_logs(identifier, row)
            self._observe_runtime(identifier, row)

    def run_forever(self, poll_interval: float = 1.0):
        while True:
            try:
                self.run_once()
            except RequestError as exc:
                if exc.status in {401, 403}:
                    raise
            except ValueError as exc:
                if str(exc) == "PAIR_FIRST":
                    raise
                print(
                    f"[aof-hostd] transient poll error ({type(exc).__name__}): {exc}",
                    file=sys.stderr,
                    flush=True,
                )
            except (HTTPException, OSError):
                pass
            time.sleep(max(0.1, poll_interval))
