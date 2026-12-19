"""Tests for v1.5 port conflict closure, S01 quoted ports, and listener ownership verification."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from aof_hostd.agent import HostAgent
from aof_hostd.config import Config
from aof_hostd.process import _explicit_script_port, _explicit_vite_port, launch
from aof_hostd.process_win32 import Win32ProcessManager
from aof_hostd.project_discovery import _explicit_vite_port as discovery_explicit_port
from aof_hostd.win32_ports import recommend_available_port

windows = pytest.mark.skipif(sys.platform != "win32", reason="Win32 Job Objects")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_s01_quoted_vite_and_framework_explicit_ports(tmp_path):
    assert _explicit_vite_port('vite --port "4100"') == 4100
    assert _explicit_vite_port("vite --port='4101'") == 4101
    assert discovery_explicit_port('vite --port "4100"') == 4100
    assert discovery_explicit_port("vue-cli-service serve --port '8085'") == 8085
    assert _explicit_script_port('next dev -p "3005"') == ("next", 3005)

    fe = tmp_path / "proj" / "web"
    fe.mkdir(parents=True)
    for cmd, expected_tail in (
        ("vue-cli-service serve", ["--", "--host", "127.0.0.1", "--port", "9528"]),
        ("next dev", ["--", "-H", "127.0.0.1", "-p", "9528"]),
    ):
        sha = hashlib.sha256(cmd.encode("utf-8")).hexdigest()
        (fe / "package.json").write_text(
            json.dumps({"name": "web", "scripts": {"dev": cmd}}), encoding="utf-8"
        )
        if shutil.which("node.exe" if os.name == "nt" else "node"):
            _, argv, env = launch(
                tmp_path,
                {
                    "kind": "package_script",
                    "executable": "npm",
                    "script_name": "dev",
                    "script_sha256": sha,
                    "port": 9528,
                    "bind_address": "127.0.0.1",
                    "shell": False,
                    "relative_path": "proj",
                    "relative_root": "web",
                },
            )
            assert argv[-5:] == expected_tail
            assert env["PORT"] == "9528"

    # Quoted fixed port must reject mismatched override port
    cmd_quoted = 'vite --port "4100"'
    sha_quoted = hashlib.sha256(cmd_quoted.encode("utf-8")).hexdigest()
    (fe / "package.json").write_text(
        json.dumps({"name": "web", "scripts": {"dev": cmd_quoted}}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="INVALID_LAUNCH_PROFILE"):
        launch(
            tmp_path,
            {
                "kind": "package_script",
                "executable": "npm",
                "script_name": "dev",
                "script_sha256": sha_quoted,
                "port": 5173,
                "bind_address": "127.0.0.1",
                "shell": False,
                "relative_path": "proj",
                "relative_root": "web",
            },
        )


def test_recommend_available_port_skips_excluded():
    busy = {8080, 8081, 8082}
    rec = recommend_available_port(
        lambda _addr, p: p not in busy, "127.0.0.1", 8080, {8083}
    )
    assert rec == 8084


def test_audit_f01_f02_f03_f04_f06_regressions(tmp_path):
    from aof_hostd.project_discovery import _deduplicate_services

    # F04: Fixed script port is reserved first and never mutated into invalid profile
    svcs = [
        {
            "name": "web-a",
            "launch_profile_json": {
                "kind": "package_script",
                "script_command": "next dev",
                "port": 3000,
            },
        },
        {
            "name": "web-b",
            "launch_profile_json": {
                "kind": "package_script",
                "script_command": 'next dev -p "3000"',
                "port": 3000,
            },
        },
    ]
    _deduplicate_services(svcs)
    assert svcs[1]["launch_profile_json"]["port"] == 3000
    assert svcs[0]["launch_profile_json"]["port"] == 3001

    # F01, F02, F03, F06 via FakeProcessManager
    class FakeProc:
        def __init__(self):
            self.terminated = []
            self.list_result: list[int] | None = None
            self.port_avail = False

        def spawn(self, root, spec):
            raise NotImplementedError

        def inspect(self, identity):
            return "RUNNING"

        def terminate(self, identity):
            self.terminated.append(identity)
            return "STOPPED"

        def check_port_available(self, bind_address, port):
            return self.port_avail

        def list_owned_listening_ports(self, identity, bind_address):
            return self.list_result

    class FakeClient:
        def __init__(self):
            self.obs = []
            self.fail_observe = False
            self.polls = []

        def request(self, path, body=None):
            if path == "/runtimes/active":
                return []
            if path == "/poll":
                self.polls.append(body)
                return {"commands": []}
            if path.endswith("/observe"):
                if self.fail_observe:
                    raise OSError("network dropped")
                self.obs.append(body)
            return {}

    cfg = Config(tmp_path / "s")
    cfg.data.update(host_id="h1", roots={"r1": str(tmp_path)})
    cfg.save()
    proc = FakeProc()
    client = FakeClient()
    agent = HostAgent(cfg, proc, client)

    # F06: leased port reported unavailable (MANAGED) even when OS bind says free
    proc.port_avail = True
    chk = agent._check_ports_command(
        {"bind_address": "127.0.0.1", "ports": [8100], "exclude_ports": [8100]}
    )["result_json"]
    assert chk["ports"]["8100"]["available"] is False
    assert chk["ports"]["8100"]["owner_kind"] == "MANAGED"
    assert chk["ports"]["8100"]["recommended_port"] == 8101

    # F01: listener inspection returning None preserves healthy runtime (never terminates!)
    proc.port_avail = False
    proc.list_result = None
    rt_id = str(uuid4())
    tok = str(uuid4())
    agent.active[rt_id] = {
        "client_run_token": tok,
        "pid": 1234,
        "process_started_at": "2026-12-16T06:00:00+00:00",
        "job_name": "Local\\aof-" + "a" * 32,
        "bind_address": "127.0.0.1",
        "port": 8100,
        "configured_port": 8100,
        "is_override": False,
        "started_monotonic": time.monotonic() - 30.0,
        "observed_port": 8100,
        "port_verified": True,
        "health_probe_json": {"kind": "TCP", "interval_seconds": 5, "timeout_seconds": 1},
    }
    agent._observe_runtime(rt_id, agent.active[rt_id])
    assert proc.terminated == []
    assert rt_id in agent.active
    assert client.obs[-1]["status"] == "RUNNING"
    assert client.obs[-1]["health_status"] == "UNKNOWN"

    # F03: listener disappears after timeout -> PORT_NOT_LISTENING retained across routine poll
    proc.port_avail = True
    proc.list_result = []
    agent.due.pop(rt_id, None)
    agent._observe_runtime(rt_id, agent.active[rt_id])
    assert client.obs[-1]["failure_reason"] == "PORT_NOT_LISTENING"
    assert "observed_port" not in client.obs[-1]
    from aof_hostd.agent import _report

    poll_rep = _report(rt_id, agent.active[rt_id], "RUNNING")
    assert poll_rep["failure_reason"] == "PORT_NOT_LISTENING"

    # F03 (probe-less): health_probe_json=None must STILL report PORT_NOT_LISTENING on listener loss
    rt_noprobe = str(uuid4())
    agent.active[rt_noprobe] = {
        "client_run_token": str(uuid4()),
        "pid": 5678,
        "process_started_at": "2026-12-16T06:00:00+00:00",
        "job_name": "Local\\aof-" + "b" * 32,
        "bind_address": "127.0.0.1",
        "port": 8200,
        "configured_port": 8200,
        "is_override": False,
        "started_monotonic": time.monotonic() - 40.0,
        "observed_port": 8200,
        "port_verified": True,
        "health_probe_json": None,
    }
    client.obs.clear()
    agent._observe_runtime(rt_noprobe, agent.active[rt_noprobe])
    assert len(client.obs) == 1
    assert client.obs[0]["status"] == "RUNNING"
    assert client.obs[0]["health_status"] == "UNKNOWN"
    assert client.obs[0]["failure_reason"] == "PORT_NOT_LISTENING"
    assert "observed_port" not in client.obs[0]
    assert agent.active[rt_noprobe]["observed_port"] is None
    assert _report(rt_noprobe, agent.active[rt_noprobe], "RUNNING")["failure_reason"] == "PORT_NOT_LISTENING"
    # Inspection failure (None) while probe-less must still preserve process without killing
    proc.port_avail = False
    proc.list_result = None
    agent.due.pop(rt_noprobe, None)
    agent._observe_runtime(rt_noprobe, agent.active[rt_noprobe])
    assert proc.terminated == []
    agent.active.pop(rt_noprobe, None)

    # F02: dropped /observe during _fail_managed_runtime preserves pending_terminal for replay
    client.fail_observe = True
    agent.active[rt_id]["observed_port"] = 8080
    agent._fail_managed_runtime(rt_id, agent.active[rt_id], "PORT_OVERRIDE_FAILED")
    assert rt_id in agent.active
    assert agent.active[rt_id]["pending_terminal"]["failure_reason"] == "PORT_OVERRIDE_FAILED"
    client.fail_observe = False
    client.request = lambda path, body=None: (
        [
            {
                "runtime_id": rt_id,
                "client_run_token": tok,
                "status": "RUNNING",
                "os_pid": 1234,
                "process_started_at": "2026-12-16T06:00:00+00:00",
                "os_group_id": "Local\\aof-" + "a" * 32,
                "bind_address": "127.0.0.1",
                "port": 8100,
                "health_probe_json": None,
            }
        ]
        if path == "/runtimes/active"
        else (client.polls.append(body) or {"commands": []})
        if path == "/poll"
        else {}
    )
    agent.run_once()
    replayed = client.polls[-1]["observations"][0]
    assert replayed["status"] == "STOPPED"
    assert replayed["failure_reason"] == "PORT_OVERRIDE_FAILED"
    assert replayed["observed_port"] == 8080
    assert rt_id not in agent.active


@windows
def test_win32_port_owner_inspection_and_override_verification(tmp_path):
    # Bind an external listener in this test process to simulate an external occupant
    ext_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    ext_sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    ext_sock.bind(("127.0.0.1", 0))
    ext_sock.listen(1)
    occupied_port = ext_sock.getsockname()[1]

    root = tmp_path / "src"
    root.mkdir()
    # App 1: honors PORT env var (override succeeds)
    (root / "good_app.py").write_text(
        "import http.server, os\n"
        "p = int(os.environ['PORT'])\n"
        "s = http.server.HTTPServer(('127.0.0.1', p), http.server.BaseHTTPRequestHandler)\n"
        "s.serve_forever()\n",
        encoding="utf-8",
    )
    # App 2: ignores PORT env var and binds hardcoded port (override must fail honestly)
    hardcoded_port = _free_port()
    while hardcoded_port == occupied_port:
        hardcoded_port = _free_port()
    (root / "fixed_app.py").write_text(
        "import http.server\n"
        f"s = http.server.HTTPServer(('127.0.0.1', {hardcoded_port}), http.server.BaseHTTPRequestHandler)\n"
        "s.serve_forever()\n",
        encoding="utf-8",
    )

    config = Config(tmp_path / "state")
    config.data.update(host_id="host-1", roots={"r1": str(root)})
    config.save()

    mgr = Win32ProcessManager()
    try:
        # 1. check_ports detects external owner (basename only, no path) and recommends free port
        class DummyClient:
            def __init__(self):
                self.observations = []

            def request(self, path, body=None):
                if path == "/runtimes/active":
                    return []
                if path == "/poll":
                    return {"commands": []}
                if path.endswith("/observe"):
                    self.observations.append(body)
                return {}

        client = DummyClient()
        agent = HostAgent(config, mgr, client)
        res = agent._check_ports_command(
            {
                "bind_address": "127.0.0.1",
                "ports": [occupied_port],
                "exclude_ports": [],
            }
        )["result_json"]
        info = res["ports"][str(occupied_port)]
        assert info["available"] is False
        assert info["owner_kind"] == "EXTERNAL"
        assert info["pid"] == os.getpid()
        assert info["process_name"] and "\\" not in info["process_name"] and "/" not in info["process_name"]
        rec_port = info["recommended_port"]
        assert isinstance(rec_port, int) and rec_port != occupied_port

        # 2. Start good_app on recommended temporary port -> verified owned listening port
        rt_good = str(uuid4())
        tok_good = str(uuid4())
        start_cmd = {
            "id": "cmd-good",
            "host_id": "host-1",
            "target_id": rt_good,
            "command_type": "START",
            "client_run_token": tok_good,
            "expires_at": (datetime.now(UTC) + timedelta(seconds=60)).isoformat(),
            "payload_json": {
                "host_id": "host-1",
                "opaque_root_key": "r1",
                "relative_path": ".",
                "relative_root": ".",
                "service_version": 1,
                "executable": "python",
                "args": ["good_app.py"],
                "bind_address": "127.0.0.1",
                "port": rec_port,
                "configured_port": occupied_port,
                "shell": False,
                "health_probe_json": {"kind": "TCP", "interval_seconds": 2, "timeout_seconds": 1},
            },
        }
        exec_res = agent._execute(start_cmd)
        assert exec_res["observation"]["status"] == "RUNNING"
        verified = False
        for _ in range(30):
            agent.due.pop(rt_good, None)
            agent._observe_runtime(rt_good, agent.active[rt_good])
            if client.observations and client.observations[-1].get("observed_port") == rec_port:
                verified = True
                assert client.observations[-1]["health_status"] == "HEALTHY"
                break
            time.sleep(0.15)
        assert verified, f"Expected verified observed_port={rec_port}, got {client.observations}"
        # Stop good_app cleanly
        stop_res = agent._execute(
            {
                "id": "cmd-stop-good",
                "host_id": "host-1",
                "target_id": rt_good,
                "command_type": "STOP",
                "client_run_token": tok_good,
                "expires_at": (datetime.now(UTC) + timedelta(seconds=60)).isoformat(),
                "payload_json": {},
            }
        )
        assert stop_res["observation"]["status"] == "STOPPED"
        agent._forget(rt_good)

        # 3. Start fixed_app with temporary override_port -> ignores PORT -> caught as PORT_OVERRIDE_FAILED
        override_port = _free_port()
        while override_port in (occupied_port, hardcoded_port):
            override_port = _free_port()
        rt_bad = str(uuid4())
        tok_bad = str(uuid4())
        client.observations.clear()
        agent._execute(
            {
                "id": "cmd-bad",
                "host_id": "host-1",
                "target_id": rt_bad,
                "command_type": "START",
                "client_run_token": tok_bad,
                "expires_at": (datetime.now(UTC) + timedelta(seconds=60)).isoformat(),
                "payload_json": {
                    "host_id": "host-1",
                    "opaque_root_key": "r1",
                    "relative_path": ".",
                    "relative_root": ".",
                    "service_version": 1,
                    "executable": "python",
                    "args": ["fixed_app.py"],
                    "bind_address": "127.0.0.1",
                    "port": override_port,
                    "configured_port": hardcoded_port,
                    "shell": False,
                    "health_probe_json": {"kind": "TCP", "interval_seconds": 2, "timeout_seconds": 1},
                },
            }
        )
        caught = False
        for _ in range(30):
            if rt_bad not in agent.active:
                break
            agent.due.pop(rt_bad, None)
            agent._observe_runtime(rt_bad, agent.active[rt_bad])
            if client.observations and client.observations[-1].get("failure_reason") == "PORT_OVERRIDE_FAILED":
                caught = True
                assert client.observations[-1]["status"] == "STOPPED"
                assert client.observations[-1]["observed_port"] == hardcoded_port
                assert client.observations[-1]["health_status"] == "UNKNOWN"
                break
            time.sleep(0.15)
        assert caught, f"Expected PORT_OVERRIDE_FAILED, got {client.observations}"
        assert rt_bad not in agent.active
        # External listener must remain completely untouched
        assert mgr.check_port_available("127.0.0.1", occupied_port) is False
    finally:
        ext_sock.close()
        for ident in list(mgr.owned):
            try:
                mgr.terminate(ident)
            except OSError:
                pass
