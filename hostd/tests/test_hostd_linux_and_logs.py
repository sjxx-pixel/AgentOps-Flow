"""P10-D Linux companion (PGID/cgroup v2, identity, ports) & bounded redacted log tests."""

from __future__ import annotations

import json
import os
import socket
import stat
import sys
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from aof_hostd import config as hostd_config
from aof_hostd.agent import HostAgent, default_process_manager
from aof_hostd.config import Config, detect_os_family
from aof_hostd.health import probe
from aof_hostd.log_buffer import (
    MASK,
    MAX_BUFFER_BYTES,
    MAX_BUFFER_LINES,
    BoundedLogBuffer,
    PipeCollector,
    scrub_log_line,
)

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux-only process and /proc tests"
)
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Win32 process tests")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait(predicate, timeout: float = 8.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    assert predicate()


def _spec(script: str, port: int) -> dict:
    return {
        "executable": "python",
        "args": [script],
        "shell": False,
        "port": port,
        "bind_address": "127.0.0.1",
        "relative_path": ".",
        "relative_root": ".",
    }


def test_bounded_log_buffer_scrubs_secrets_and_enforces_caps():
    buf = BoundedLogBuffer(max_lines=10, max_bytes=1024)
    samples = [
        "token=ghp_1234567890abcdef token2=sk-proj-secret999 aof_tok_xyz123",
        "Authorization: Bearer super-secret-jwt-value",
        "DB_PASSWORD=top_secret_pw API_KEY=my_secret_key_99",
        "connecting to https://alice:hunter2@db.internal/app",
        "-----BEGIN RSA PRIVATE KEY-----",
        "\x1b[31merror line\x1b[0m\x07",
    ]
    for line in samples:
        buf.append_line("stdout", line)

    lines, dropped_lines, dropped_bytes, high_seq = buf.peek_batch()
    assert dropped_lines == 0 and dropped_bytes == 0 and high_seq == len(samples)
    combined = "\n".join(item["text"] for item in lines)
    for forbidden in (
        "ghp_1234567890abcdef",
        "sk-proj-secret999",
        "aof_tok_xyz123",
        "super-secret-jwt-value",
        "top_secret_pw",
        "my_secret_key_99",
        "hunter2",
        "BEGIN RSA PRIVATE KEY",
        "\x1b[",
        "\x07",
    ):
        assert forbidden not in combined, f"Unredacted secret/control leaked: {forbidden}"
    assert MASK in combined
    assert "error line" in combined

    # Acknowledge batch, then flood past cap -> oldest lines dropped, ring stays bounded
    buf.ack(high_seq, dropped_lines, dropped_bytes)
    assert buf.peek_batch()[0] == []
    for i in range(60):
        buf.append_line("stderr", f"flood-line-{i:03d} " + ("x" * 80))
    snap = buf.snapshot()
    assert len(snap["lines"]) <= 10
    assert snap["total_bytes"] <= 1024
    assert snap["dropped_lines"] > 0 and snap["dropped_bytes"] > 0
    batch, pend_dropped_lines, pend_dropped_bytes, seq2 = buf.peek_batch()
    assert len(batch) == len(snap["lines"])
    assert pend_dropped_lines > 0 and pend_dropped_bytes > 0
    assert seq2 > high_seq

    # Huge single line without newline is truncated cleanly
    huge = scrub_log_line("A" * 10_000)
    assert len(huge.encode("utf-8")) <= 4096
    assert huge.endswith("[truncated]")


def test_pipe_collector_drains_non_blocking_high_volume_without_deadlock():
    r_fd, w_fd = os.pipe()
    collector = PipeCollector(r_fd, None)
    # Write > 512 KiB (> OS pipe buffer size 64 KiB) to prove reader thread never blocks writer
    chunk = (b"stdout flood line with ghp_secret1234567890 " + b"Z" * 200 + b"\n") * 2600
    view = memoryview(chunk)
    written = 0
    while written < len(chunk):
        written += os.write(w_fd, view[written : written + 8192])
    os.close(w_fd)
    collector.join(timeout=5.0)
    snap = collector.buffer.snapshot()
    assert len(snap["lines"]) <= MAX_BUFFER_LINES
    assert snap["total_bytes"] <= MAX_BUFFER_BYTES
    assert snap["dropped_lines"] > 0
    assert all("ghp_secret1234567890" not in item["text"] for item in snap["lines"])


@windows_only
def test_win32_bounded_redacted_log_capture_end_to_end(tmp_path):
    from aof_hostd.process_win32 import Win32ProcessManager

    root = tmp_path / "src"
    root.mkdir()
    (root / "main.py").write_text(
        "import http.server, os, sys\n"
        "print('win-boot-ok token=ghp_win_secret_987654', flush=True)\n"
        "print('win-err-note DB_PASSWORD=win_secret_pw', file=sys.stderr, flush=True)\n"
        "s = http.server.HTTPServer(('127.0.0.1', int(os.environ['PORT'])), http.server.BaseHTTPRequestHandler)\n"
        "s.serve_forever()\n",
        encoding="utf-8",
    )
    cfg = Config(tmp_path / "state")
    cfg.data.update(host_id="host-win", roots={"r1": str(root)})
    cfg.save()
    port = _free_port()
    rt_id, tok = str(uuid4()), str(uuid4())
    start_cmd = {
        "id": "cmd-start-win-logs",
        "host_id": "host-win",
        "target_id": rt_id,
        "command_type": "START",
        "client_run_token": tok,
        "expires_at": (datetime.now(UTC) + timedelta(seconds=60)).isoformat(),
        "payload_json": {
            **_spec("main.py", port),
            "host_id": "host-win",
            "opaque_root_key": "r1",
            "service_version": 1,
            "health_probe_json": {"kind": "TCP", "interval_seconds": 2, "timeout_seconds": 1},
        },
    }

    class _Client:
        def __init__(self):
            self.cmds = [start_cmd]
            self.log_uploads = []

        def request(self, path, body=None):
            if path == "/runtimes/active":
                return []
            if path == "/poll":
                batch, self.cmds = self.cmds, []
                return {"commands": batch}
            if path.endswith("/logs"):
                self.log_uploads.append((path, body))
                return {"accepted_lines": len(body["lines"]), "last_seq": len(body["lines"]), "truncated": False}
            return {}

    mgr = Win32ProcessManager()
    client = _Client()
    agent = HostAgent(cfg, mgr, client)
    try:
        agent.run_once()
        _wait(lambda: probe("127.0.0.1", port, {"kind": "TCP"}) == "HEALTHY")
        _wait(lambda: (agent.run_once() or True) and len(client.log_uploads) > 0)
        uploaded_lines = [
            line for _, payload in client.log_uploads for line in payload["lines"]
        ]
        joined = "\n".join(line["text"] for line in uploaded_lines)
        assert "win-boot-ok" in joined
        assert "win-err-note" in joined
        assert "ghp_win_secret_987654" not in joined
        assert "win_secret_pw" not in joined
        assert any(line["stream"] == "stderr" for line in uploaded_lines)
        assert not list(cfg.directory.glob("*.log"))
    finally:
        for ident in list(mgr.owned):
            mgr.terminate(ident)


@linux_only
def test_linux_identity_secret_storage_and_fallback(tmp_path, monkeypatch):
    # 1. Machine-id identity is deterministic across independent state dirs without touching disk
    dir_a, dir_b = tmp_path / "state_a", tmp_path / "state_b"
    cfg_a, cfg_b = Config(dir_a), Config(dir_b)
    assert not (dir_a / "state.json").exists()
    assert not (dir_b / "state.json").exists()
    assert cfg_a.data["host_fingerprint"] == cfg_b.data["host_fingerprint"]
    assert len(cfg_a.data["host_fingerprint"]) == 64
    assert detect_os_family() in {"LINUX", "WSL2"}

    # 2. Encrypted secret storage with strict 0o600 permissions on state.json & host.key
    cfg_a.data["device_secret"] = "linux-device-secret-token-xyz"
    cfg_a.save()
    raw_state = cfg_a.path.read_text(encoding="utf-8")
    assert "linux-device-secret-token-xyz" not in raw_state
    assert stat.S_IMODE(os.lstat(cfg_a.path).st_mode) == 0o600
    assert stat.S_IMODE(os.lstat(dir_a / "host.key").st_mode) == 0o600
    reloaded = Config(dir_a)
    assert reloaded.data["device_secret"] == "linux-device-secret-token-xyz"

    # 3. Fail closed if host.key has insecure permissions or state fingerprint is tampered
    os.chmod(dir_a / "host.key", 0o644)
    with pytest.raises(RuntimeError, match="HOST_KEY_UNAVAILABLE"):
        Config(dir_a)
    os.chmod(dir_a / "host.key", 0o600)

    tampered = json.loads(cfg_a.path.read_text(encoding="utf-8"))
    tampered["host_fingerprint"] = "0" * 64
    cfg_a.path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(RuntimeError, match="HOST_IDENTITY_UNAVAILABLE"):
        Config(dir_a)

    # 4. Durable fallback identity in state_dir when /etc/machine-id is absent
    monkeypatch.setattr(hostd_config, "_LINUX_MACHINE_ID_PATHS", (tmp_path / "missing-mid",))
    fb_dir = tmp_path / "fallback_state"
    fb_cfg = Config(fb_dir)
    assert not (fb_dir / "host_identity").exists()
    fb_cfg.data["device_secret"] = "fallback-secret-123"
    fb_cfg.save()
    assert (fb_dir / "host_identity").is_file()
    assert stat.S_IMODE(os.lstat(fb_dir / "host_identity").st_mode) == 0o600
    fb_reloaded = Config(fb_dir)
    assert fb_reloaded.data["host_fingerprint"] == fb_cfg.data["host_fingerprint"]
    assert fb_reloaded.data["device_secret"] == "fallback-secret-123"


@linux_only
def test_linux_process_group_port_probe_health_logs_and_grandchild_cleanup(tmp_path, monkeypatch):
    from aof_hostd.process_linux import LinuxProcessManager

    monkeypatch.setenv("AOF_DEVICE_SECRET", "must-never-reach-linux-child")
    mgr = default_process_manager()
    assert isinstance(mgr, LinuxProcessManager)

    # 1. External occupied port is detected (PID + basename only) and never terminated
    ext_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    ext_sock.bind(("127.0.0.1", 0))
    ext_sock.listen(1)
    ext_port = int(ext_sock.getsockname()[1])
    try:
        assert mgr.check_port_available("127.0.0.1", ext_port) is False
        owner_pid, owner_name = mgr.inspect_port_owner("127.0.0.1", ext_port)
        assert owner_pid == os.getpid()
        assert owner_name and "/" not in owner_name
        (tmp_path / "dummy.py").write_text("import time\ntime.sleep(5)\n", encoding="utf-8")
        with pytest.raises(ValueError, match="PORT_IN_USE_EXTERNAL"):
            mgr.spawn(tmp_path, _spec("dummy.py", ext_port))
        assert probe("127.0.0.1", ext_port, {"kind": "TCP"}) == "HEALTHY"
    finally:
        ext_sock.close()

    # 2. Spawn parent -> spawns grandchild HTTP /health server -> verify PGID/cgroup ownership,
    #    health probe, stdout/stderr bounded redacted log capture, PID-reuse fence, & full cleanup!
    port = _free_port()
    evidence = tmp_path / "evidence.json"
    (tmp_path / "server_parent.py").write_text(
        f"""import json, os, subprocess, sys, time
from pathlib import Path

child_code = '''
import http.server, os
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if self.path == "/health" else 404)
        self.end_headers()
        self.wfile.write(b"ok")
    def log_message(self, *args):
        pass
srv = http.server.HTTPServer((os.environ["HOST"], int(os.environ["PORT"])), H)
srv.serve_forever()
'''
child = subprocess.Popen([sys.executable, "-c", child_code])
print("linux-started token=ghp_linux_secret_abc123", flush=True)
print("linux-stderr DB_PASSWORD=linux_pw_secret", file=sys.stderr, flush=True)
Path({str(evidence)!r}).write_text(json.dumps({{
    "parent_pid": os.getpid(),
    "parent_pgid": os.getpgrp(),
    "child_pid": child.pid,
    "aof_env": os.environ.get("AOF_DEVICE_SECRET", "clean"),
}}), encoding="utf-8")
time.sleep(60)
""",
        encoding="utf-8",
    )

    identity = mgr.spawn(tmp_path, _spec("server_parent.py", port))
    try:
        assert mgr.inspect(identity) == "RUNNING"
        assert identity.process_started_at.endswith("+00:00")
        assert identity.job_name.startswith(("pgid:", "cg2:"))

        # PID-reuse & tampered group fence
        reused = replace(identity, process_started_at="2001-01-01T00:00:00.000000+00:00")
        assert mgr.inspect(reused) == "EXITED"
        assert mgr.terminate(reused) == "EXITED"
        assert mgr.terminate(replace(identity, job_name="missing-group")) == "UNKNOWN"
        assert mgr.inspect(identity) == "RUNNING"

        _wait(lambda: evidence.is_file())
        ev = json.loads(evidence.read_text(encoding="utf-8"))
        assert ev["aof_env"] == "clean"
        assert ev["parent_pgid"] == ev["parent_pid"] == identity.pid
        child_pid = int(ev["child_pid"])

        # Loopback HTTP health probe + owned listener verification (grandchild PID is in PGID!)
        _wait(lambda: probe("127.0.0.1", port, {"kind": "HTTP", "path": "/health"}) == "HEALTHY")
        owned_pids = mgr.job_pids(identity)
        assert owned_pids is not None and identity.pid in owned_pids and child_pid in owned_pids
        owned_ports = mgr.list_owned_listening_ports(identity, "127.0.0.1")
        assert owned_ports is not None and port in owned_ports

        # Bounded redacted log capture on Linux
        _wait(lambda: len(mgr.peek_logs(identity)[0]) >= 2)
        lines, dropped_l, dropped_b, high_seq = mgr.peek_logs(identity)
        assert dropped_l == 0 and dropped_b == 0 and high_seq >= 2
        text_all = "\n".join(item["text"] for item in lines)
        assert "linux-started" in text_all
        assert "linux-stderr" in text_all
        assert "ghp_linux_secret_abc123" not in text_all
        assert "linux_pw_secret" not in text_all
        assert any(item["stream"] == "stderr" for item in lines)

        # Terminate kills BOTH parent and grandchild in PGID/cgroup and releases loopback port
        assert mgr.terminate(identity) == "STOPPED"
        assert mgr.inspect(identity) == "EXITED"
        _wait(lambda: not Path(f"/proc/{child_pid}").exists())
        _wait(lambda: mgr.check_port_available("127.0.0.1", port) is True)
    finally:
        mgr.terminate(identity)


@linux_only
def test_linux_host_agent_full_companion_loop(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "app.py").write_text(
        "import http.server, os, sys\n"
        "print('agent-boot-line sk-live-secret-999', flush=True)\n"
        "class H(http.server.BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        self.send_response(200)\n"
        "        self.end_headers()\n"
        "        self.wfile.write(b'ok')\n"
        "    def log_message(self, *args): pass\n"
        "http.server.HTTPServer(('127.0.0.1', int(os.environ['PORT'])), H).serve_forever()\n",
        encoding="utf-8",
    )
    cfg = Config(tmp_path / "agent_state")
    cfg.data.update(host_id="linux-host-1", roots={"repo": str(root)})
    cfg.save()
    port = _free_port()
    rt_id, tok = str(uuid4()), str(uuid4())
    exp = (datetime.now(UTC) + timedelta(seconds=60)).isoformat()
    start_cmd = {
        "id": "cmd-linux-start",
        "host_id": "linux-host-1",
        "target_id": rt_id,
        "command_type": "START",
        "client_run_token": tok,
        "expires_at": exp,
        "payload_json": {
            **_spec("app.py", port),
            "host_id": "linux-host-1",
            "opaque_root_key": "repo",
            "service_version": 1,
            "health_probe_json": {"kind": "HTTP", "path": "/health", "interval_seconds": 2, "timeout_seconds": 1},
        },
    }

    class _MockControlPlane:
        def __init__(self):
            self.commands = [start_cmd]
            self.active_rows = []
            self.observations = []
            self.log_uploads = []
            self.results = []

        def request(self, path, body=None):
            if path == "/runtimes/active":
                return list(self.active_rows)
            if path == "/poll":
                batch, self.commands = self.commands, []
                return {"commands": batch}
            if path.endswith("/result"):
                self.results.append((path, body))
                obs = body.get("observation")
                if obs and obs.get("status") == "RUNNING":
                    self.active_rows = [
                        {
                            "runtime_id": rt_id,
                            "client_run_token": tok,
                            "status": "RUNNING",
                            "os_pid": obs["os_pid"],
                            "process_started_at": obs["process_started_at"],
                            "os_group_id": obs["os_group_id"],
                            "bind_address": "127.0.0.1",
                            "port": port,
                            "configured_port": port,
                            "health_probe_json": start_cmd["payload_json"]["health_probe_json"],
                        }
                    ]
                elif obs and obs.get("status") in {"STOPPED", "EXITED"}:
                    self.active_rows = []
                return {}
            if path.endswith("/observe"):
                self.observations.append(body)
                return {}
            if path.endswith("/logs"):
                self.log_uploads.append(body)
                return {"accepted_lines": len(body["lines"]), "last_seq": len(body["lines"]), "truncated": False}
            return {}

    cp = _MockControlPlane()
    agent = HostAgent(cfg, client=cp)
    try:
        agent.run_once()
        assert cp.results and cp.results[0][1]["status"] == "SUCCEEDED"
        _wait(lambda: (agent.due.clear() or agent.run_once() or True) and any(
            o.get("health_status") == "HEALTHY" and o.get("observed_port") == port
            for o in cp.observations
        ))
        _wait(lambda: (agent.run_once() or True) and len(cp.log_uploads) > 0)
        uploaded_text = "\n".join(
            line["text"] for batch in cp.log_uploads for line in batch["lines"]
        )
        assert "agent-boot-line" in uploaded_text
        assert "sk-live-secret-999" not in uploaded_text
        assert MASK in uploaded_text

        # Stop via STOP command
        obs = cp.results[0][1]["observation"]
        cp.commands = [
            {
                "id": "cmd-linux-stop",
                "host_id": "linux-host-1",
                "target_id": rt_id,
                "command_type": "STOP",
                "client_run_token": tok,
                "expires_at": exp,
                "payload_json": {
                    "os_pid": obs["os_pid"],
                    "process_started_at": obs["process_started_at"],
                    "os_group_id": obs["os_group_id"],
                },
            }
        ]
        agent.run_once()
        assert cp.results[-1][1]["observation"]["status"] == "STOPPED"
        assert rt_id not in agent.active
        _wait(lambda: agent.process.check_port_available("127.0.0.1", port) is True)
    finally:
        for ident in list(agent.process.owned):
            agent.process.terminate(ident)
