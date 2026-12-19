import json
import socket
import sys
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest

from aof_hostd import discovery
from aof_hostd.config import Config, loopback
from aof_hostd.health import probe
from aof_hostd.process import launch
from aof_hostd.process_win32 import Win32ProcessManager

windows = pytest.mark.skipif(sys.platform != "win32", reason="Win32 Job Objects")


def spec(port=8000):
    return dict(
        executable="python",
        args=["main.py"],
        shell=False,
        port=port,
        bind_address="127.0.0.1",
        relative_path=".",
        relative_root=".",
    )


def test_static_discovery(tmp_path):
    api = tmp_path / "api"
    web = tmp_path / "web"
    api.mkdir()
    web.mkdir()
    marker = tmp_path / "executed"
    (api / "main.py").write_text(f"open({str(marker)!r},'w')\napp = FastAPI()")
    (api / "pyproject.toml").write_text('dependencies = ["fastapi"]')
    (web / "package.json").write_text('{"scripts":{"start":"npm run build"}}')
    (web / "index.mjs").touch()
    for ignored in discovery.SKIP:
        (tmp_path / ignored).mkdir()
        (tmp_path / ignored / "app.py").touch()
    found = discovery.discover(tmp_path)
    assert not found["truncated"] and found == discovery.discover(tmp_path)
    assert not marker.exists()
    assert [c["relative_path"] for c in found["candidates"]] == ["api", "web"]
    py, js = [c["services"][0]["launch_profile_json"] for c in found["candidates"]]
    assert py["args"] == ["-m", "uvicorn", "main:app"] and js["args"] == ["index.mjs"]
    assert not py["shell"] and not js["shell"]
    assert str(tmp_path) not in json.dumps(found)
    _, args, _ = launch(tmp_path, {**spec(), **py, "relative_path": "api"})
    assert args[-4:] == ["--host", "127.0.0.1", "--port", "8000"]


def test_discovery_caps(tmp_path, monkeypatch):
    deep = tmp_path / "a" / "b"
    deep.mkdir(parents=True)
    (deep / "main.py").touch()
    assert not discovery.discover(tmp_path, 1)["candidates"]
    assert discovery.discover(tmp_path, 2)["candidates"]
    (deep / "main.py").write_bytes(b"x" * (256 * 1024 + 1))
    assert (
        discovery.discover(tmp_path)["truncated"]
        and not discovery.discover(tmp_path)["candidates"]
    )
    with pytest.raises(ValueError):
        discovery.discover(tmp_path, 5)
    for i in range(70):
        folder = tmp_path / str(i)
        folder.mkdir()
        (folder / "server.js").touch()
    result = discovery.discover(tmp_path)
    assert result["truncated"] and len(result["candidates"]) == 64
    monkeypatch.setattr(discovery, "MAX_ENTRIES", 3)
    assert (
        discovery.discover(tmp_path)["truncated"]
        and not discovery.discover(tmp_path)["candidates"]
    )
    monkeypatch.setattr(discovery, "DEADLINE_SECONDS", 0)
    assert discovery.discover(tmp_path)["truncated"]


def _escape(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "main.py").touch()
    return root, tmp_path / "outside"


@windows
def test_junction(tmp_path):
    import _winapi

    root, outside = _escape(tmp_path)
    _winapi.CreateJunction(str(outside), str(root / "linked"))
    assert not discovery.discover(root)["candidates"]
    with pytest.raises(ValueError):
        launch(root, {**spec(), "args": ["linked/main.py"]})


def test_symlink(tmp_path):
    root, outside = _escape(tmp_path)
    try:
        (root / "main.py").symlink_to(outside / "main.py")
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows token lacks symlink privilege")
        raise
    assert not discovery.discover(root)["candidates"]
    with pytest.raises(ValueError):
        launch(root, spec())


@pytest.mark.parametrize(
    "change",
    [
        dict(shell=True),
        dict(executable="cmd"),
        dict(executable="npm", args=["run", "start"]),
        dict(args=["-c", "pass"]),
        dict(args=["../other.py"]),
        dict(relative_root=".."),
        dict(bind_address="0.0.0.0"),
    ],
)
def test_revalidate(tmp_path, change):
    with pytest.raises(ValueError):
        launch(tmp_path, {**spec(), **change})


def test_http_no_redirect():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == "/health" else 302)
            self.send_header("Location", "/health")
            self.end_headers()

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        t = Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            port = server.server_port
            assert probe("127.0.0.1", port, {"kind": "HTTP"}) == "HEALTHY"
            assert (
                probe("127.0.0.1", port, {"kind": "HTTP", "path": "/redirect"})
                == "UNHEALTHY"
            )
            assert (
                probe("127.0.0.1", port, {"kind": "HTTP", "path": "//example.org"})
                == "UNKNOWN"
            )
            assert probe("example.org", port, {"kind": "TCP"}) == "UNKNOWN"
        finally:
            server.shutdown()
            t.join()


@windows
def test_port_conflict(tmp_path):
    manager = Win32ProcessManager()
    (tmp_path / "main.py").touch()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        with pytest.raises(ValueError, match="PORT_IN_USE_EXTERNAL"):
            manager.spawn(tmp_path, spec(port))
        assert probe("127.0.0.1", port, {"kind": "TCP"}) == "HEALTHY"
        assert not manager.owned


def _wait(check):
    end = time.monotonic() + 8
    while time.monotonic() < end:
        if check():
            return
        time.sleep(0.05)
    assert check()


@windows
def test_job_tree_creation_time_pid_fence_and_environment(tmp_path, monkeypatch):
    import _winapi

    monkeypatch.setenv("AOF_DEVICE_SECRET", "must-never-reach-child")
    evidence = tmp_path / "evidence.txt"
    (tmp_path / "main.py").write_text(f"""import os,subprocess,sys,time
from pathlib import Path
child=subprocess.Popen([sys.executable,"-c","import socket,time,os;s=socket.socket();s.bind((os.environ['HOST'],int(os.environ['PORT'])));s.listen();time.sleep(45)"])
Path({str(evidence)!r}).write_text(f"env {{os.environ.get('AOF_DEVICE_SECRET','clean')}}\\n{{child.pid}}\\n")
time.sleep(45)
""")
    manager = Win32ProcessManager()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    identity = manager.spawn(tmp_path, spec(port))
    try:
        assert manager.inspect(identity) == "RUNNING"
        assert (
            identity.process_started_at.endswith("+00:00")
            and "." in identity.process_started_at
        )
        reused = replace(
            identity, process_started_at="2001-01-01T00:00:00.000000+00:00"
        )
        assert manager.inspect(reused) == manager.terminate(reused) == "EXITED"
        assert manager.terminate(replace(identity, job_name="missing-job")) == "UNKNOWN"
        assert manager.inspect(identity) == "RUNNING"
        _wait(lambda: evidence.exists() and len(evidence.read_text().splitlines()) >= 2)
        assert "env clean" in evidence.read_text()
        child = int(evidence.read_text().splitlines()[1])
        _wait(lambda: probe("127.0.0.1", port, {"kind": "TCP"}) == "HEALTHY")
        handle = _winapi.OpenProcess(0x100000, False, child)
        try:
            assert manager.terminate(identity) == "STOPPED"
            assert _winapi.WaitForSingleObject(handle, 3000) == 0
        finally:
            _winapi.CloseHandle(handle)
        assert manager.inspect(identity) == "EXITED"
    finally:
        manager.terminate(identity)


@windows
def test_config(tmp_path):
    config = Config(tmp_path)
    config.data["device_secret"] = "temporary-test-value"
    config.save()
    assert "temporary-test-value" not in config.path.read_text()
    assert Config(tmp_path).data == config.data
    for url in (
        "http://localhost@remote",
        "https://localhost",
        "http://127.0.0.1/x",
        "http://localhost:65536",
    ):
        with pytest.raises(ValueError):
            loopback(url)
    assert loopback("http://[::1]:18000/") == "http://[::1]:18000"


@windows
def test_agent_recovers_lost_start_and_stop_replies(tmp_path):
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    from aof_hostd.agent import HostAgent
    from aof_hostd.process import ManagedProcessIdentity

    root = tmp_path / "source"
    root.mkdir()
    (root / "main.py").write_text("import time\nprint('online')\ntime.sleep(45)")
    config = Config(tmp_path / "state")
    config.data.update(host_id="host", roots={"source": str(root)})
    config.save()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    runtime = str(uuid4())
    token = str(uuid4())
    remote = dict(
        runtime_id=runtime, status="STARTING", os_pid=None, client_run_token=token
    )
    payload = dict(
        **spec(port),
        host_id="host",
        opaque_root_key="source",
        service_version=2,
        health_probe_json={"kind": "TCP"},
    )
    command = dict(
        id="start",
        host_id="host",
        target_id=runtime,
        command_type="START",
        client_run_token=token,
        payload_json=payload,
        expires_at=(datetime.now(UTC) + timedelta(seconds=60)).isoformat(),
    )

    class Transport:
        def __init__(self):
            self.commands = [command]
            self.active = [remote]
            self.calls = []

        def request(self, path, body=None):
            self.calls.append((path, body))
            if path == "/runtimes/active":
                return self.active
            if path == "/poll":
                pending, self.commands = self.commands, []
                return {"commands": pending}
            if path.endswith("/result"):
                if path == "/commands/stop/result":
                    self.active = []
                raise OSError("lost result")

    transport = Transport()
    manager = Win32ProcessManager()
    agent = HostAgent(config, manager, transport)
    try:
        agent.run_once()
        assert "start" in agent.pending_results
        state = Config(config.directory)
        entry = state.data["active_runtimes"][runtime]
        identity = ManagedProcessIdentity(
            entry["pid"], entry["process_started_at"], entry["job_name"]
        )
        assert manager.inspect(identity) == "RUNNING"
        # Option C: no local runtime log file created and no /logs upload performed.
        assert not list(config.directory.glob("*.log"))
        agent = HostAgent(state, manager, transport)
        agent.run_once()
        polls = [body for path, body in transport.calls if path == "/poll"]
        observed = polls[-1]["observations"][0]
        assert observed["status"] == "RUNNING" and observed["client_run_token"] == token
        assert len(manager.owned) == 1
        assert not any(path.endswith("/logs") for path, _ in transport.calls)
        assert any(path.endswith("/observe") for path, _ in transport.calls)
        transport.commands = [
            {**command, "id": "stop", "command_type": "STOP", "payload_json": observed}
        ]
        agent.run_once()
        assert "stop" in agent.pending_results
        assert manager.inspect(identity) == "EXITED"
        agent.run_once()
        assert not Config(config.directory).data["active_runtimes"]
    finally:
        for identity in list(manager.owned):
            manager.terminate(identity)


@windows
def test_p10b_audit_fixes_identity_depth_timeout_persistence_and_batch(tmp_path):
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    from aof_hostd.agent import HostAgent
    from aof_hostd.discovery import discover
    from aof_hostd.process import ManagedProcessIdentity

    # P10B-01 & P10B-06: Two independent state dirs share physical Windows host_fingerprint,
    # and reading Config() does not create state.json before explicit save().
    dir_a, dir_b = tmp_path / "state_a", tmp_path / "state_b"
    cfg_a, cfg_b = Config(dir_a), Config(dir_b)
    assert not (dir_a / "state.json").exists()
    assert not (dir_b / "state.json").exists()
    assert cfg_a.data["host_fingerprint"] == cfg_b.data["host_fingerprint"]
    assert len(cfg_a.data["host_fingerprint"]) == 64

    # P10B-07: Discovery collects valid candidates at depths 3 and 4 when max_depth=4.
    deep_root = tmp_path / "monorepo"
    (deep_root / "a" / "b" / "c").mkdir(parents=True)
    (deep_root / "a" / "b" / "c" / "main.py").write_text("print('d3')\n")
    (deep_root / "a" / "b" / "c" / "d").mkdir(parents=True)
    (deep_root / "a" / "b" / "c" / "d" / "server.js").write_text("console.log('d4')\n")
    found = discover(deep_root, max_depth=4)
    cand_paths = {c["relative_path"] for c in found["candidates"]}
    assert "a/b/c" in cand_paths and "a/b/c/d" in cand_paths

    # P10B-09: Health probe honors timeout_seconds up to 5s (matching API schema).
    seen_timeouts = []

    class _FakeSock:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    orig_conn = socket.create_connection

    def _capture_conn(addr, timeout=None):
        seen_timeouts.append(timeout)
        return _FakeSock()

    socket.create_connection = _capture_conn
    try:
        assert probe("127.0.0.1", 8000, {"kind": "TCP", "timeout_seconds": 5}) == "HEALTHY"
    finally:
        socket.create_connection = orig_conn
    assert seen_timeouts == [5]

    # P10B-02 & P10B-04: Persistence failure + uncertain cleanup reports UNKNOWN (never FAILED
    # without cleanup proof), and a transport error on command 1 does not abandon command 2.
    cfg = Config(tmp_path / "agent_state")
    cfg.data["host_id"] = "host"
    cfg.data["roots"]["r1"] = str(deep_root)
    cfg.save()

    class _UncertainManager:
        def spawn(self, root, spec):
            return ManagedProcessIdentity(4242, "2026-12-16T00:00:00.000000+00:00", "Local\\aof-" + "0" * 32)

        def inspect(self, identity):
            return "UNKNOWN"

        def terminate(self, identity):
            return "UNKNOWN"

        def check_port_available(self, bind_address, port):
            return True

    rt_id = str(uuid4())
    tok = str(uuid4())
    exp = (datetime.now(UTC) + timedelta(seconds=60)).isoformat()
    cmd1 = dict(
        id="cmd-start",
        host_id="host",
        target_id=rt_id,
        command_type="START",
        client_run_token=tok,
        payload_json=dict(
            host_id="host",
            opaque_root_key="r1",
            relative_path=".",
            relative_root=".",
            service_version=1,
            executable="python",
            args=["main.py"],
            shell=False,
            port=8123,
            bind_address="127.0.0.1",
        ),
        expires_at=exp,
    )
    cmd2 = dict(
        id="cmd-disc",
        host_id="host",
        target_id="root-1",
        command_type="DISCOVER",
        client_run_token=str(uuid4()),
        payload_json=dict(opaque_root_key="r1", max_depth=4),
        expires_at=exp,
    )

    class _BatchClient:
        def __init__(self):
            self.delivered = []
            self.sent_cmds = [cmd1, cmd2]

        def request(self, path, body=None):
            if path == "/runtimes/active":
                return []
            if path == "/poll":
                batch, self.sent_cmds = self.sent_cmds, []
                return {"commands": batch}
            if path == "/commands/cmd-start/result":
                self.delivered.append((path, body))
                raise OSError("transient drop on cmd1")
            if path == "/commands/cmd-disc/result":
                self.delivered.append((path, body))
                return {}
            return {}

    def _boom_save():
        raise OSError("disk full")

    cfg.save = _boom_save
    client = _BatchClient()
    agent = HostAgent(cfg, _UncertainManager(), client)
    agent.run_once()
    assert len(client.delivered) == 2
    assert client.delivered[0][1]["status"] == "FAILED"
    assert client.delivered[0][1]["observation"]["status"] == "UNKNOWN"
    assert client.delivered[1][0] == "/commands/cmd-disc/result"
    assert client.delivered[1][1]["status"] == "SUCCEEDED"
    assert rt_id in agent.active


@windows
def test_p10b01_host_identity_fail_closed(tmp_path, monkeypatch):
    import winreg

    # Valid state created first for load-time fault injection.
    valid_dir = tmp_path / "valid_state"
    valid_cfg = Config(valid_dir)
    valid_cfg.save()
    real_fp = valid_cfg.data["host_fingerprint"]

    def _deny_open_key(*args, **kwargs):
        raise OSError("registry access denied")

    # Registry failure fails closed on both fresh init AND loading existing state.
    monkeypatch.setattr(winreg, "OpenKey", _deny_open_key)
    with pytest.raises(RuntimeError, match="HOST_IDENTITY_UNAVAILABLE"):
        Config(tmp_path / "no_registry")
    with pytest.raises(RuntimeError, match="HOST_IDENTITY_UNAVAILABLE"):
        Config(valid_dir)
    monkeypatch.undo()

    # Persisted mismatched valid-format hex, 64-digit JSON int, and missing/null all fail closed.
    other_fp = ("0" if real_fp[0] != "0" else "1") + real_fp[1:]
    for idx, payload in enumerate(
        (
            f'{{"control_plane_url":"http://127.0.0.1:18000","host_fingerprint":"{other_fp}"}}',
            f'{{"control_plane_url":"http://127.0.0.1:18000","host_fingerprint":{"1" * 64}}}',
            '{"control_plane_url":"http://127.0.0.1:18000","host_fingerprint":null}',
            '{"control_plane_url":"http://127.0.0.1:18000"}',
        )
    ):
        bad_dir = tmp_path / f"bad_state_{idx}"
        bad_dir.mkdir()
        (bad_dir / "state.json").write_text(payload, encoding="utf8")
        with pytest.raises(RuntimeError, match="HOST_IDENTITY_UNAVAILABLE"):
            Config(bad_dir)

    # In-memory tampering (mismatched, int, null, missing) is also rejected on save().
    for mutator in (
        lambda d: d.__setitem__("host_fingerprint", other_fp),
        lambda d: d.__setitem__("host_fingerprint", int("1" * 64)),
        lambda d: d.__setitem__("host_fingerprint", None),
        lambda d: d.pop("host_fingerprint", None),
    ):
        loaded = Config(valid_dir)
        mutator(loaded.data)
        with pytest.raises(RuntimeError, match="HOST_IDENTITY_UNAVAILABLE"):
            loaded.save()


@windows
def test_p10b02_uncertain_cleanup_exception_preserves_unknown(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    from aof_hostd.agent import HostAgent
    from aof_hostd.process import ManagedProcessIdentity

    root_dir = tmp_path / "root"
    root_dir.mkdir()
    (root_dir / "main.py").write_text("print('ok')\n", encoding="utf8")
    cfg = Config(tmp_path / "p10b02_state")
    cfg.data["host_id"] = "host"
    cfg.data["roots"]["r1"] = str(root_dir)
    cfg.save()

    class _RaisingTerminateManager:
        def spawn(self, root, spec):
            return ManagedProcessIdentity(
                5151, "2026-12-16T00:00:00.000000+00:00", "Local\\aof-" + "1" * 32
            )

        def inspect(self, identity):
            return "UNKNOWN"

        def terminate(self, identity):
            raise OSError("Access denied terminating job")

        def check_port_available(self, bind_address, port):
            return True

    rt_id = str(uuid4())
    tok = str(uuid4())
    exp = (datetime.now(UTC) + timedelta(seconds=60)).isoformat()
    start_cmd = dict(
        id="cmd-start-exc",
        host_id="host",
        target_id=rt_id,
        command_type="START",
        client_run_token=tok,
        payload_json=dict(
            host_id="host",
            opaque_root_key="r1",
            relative_path=".",
            relative_root=".",
            service_version=1,
            executable="python",
            args=["main.py"],
            shell=False,
            port=8124,
            bind_address="127.0.0.1",
        ),
        expires_at=exp,
    )

    class _CaptureClient:
        def __init__(self, commands):
            self.commands = list(commands)
            self.results = []

        def request(self, path, body=None):
            if path == "/runtimes/active":
                return []
            if path == "/poll":
                batch, self.commands = self.commands, []
                return {"commands": batch}
            if path.endswith("/result"):
                self.results.append((path, body))
                return {}
            return {}

    monkeypatch.setattr(cfg, "save", lambda: (_ for _ in ()).throw(OSError("disk full")))
    c2 = _CaptureClient([start_cmd])
    a2 = HostAgent(cfg, _RaisingTerminateManager(), c2)
    a2.run_once()
    assert len(c2.results) == 1
    assert c2.results[0][1]["status"] == "FAILED"
    assert c2.results[0][1]["error_code"] == "PERSISTENCE_FAILED_CLEANUP_UNCERTAIN"
    assert c2.results[0][1]["observation"]["status"] == "UNKNOWN"
    assert c2.results[0][1]["observation"]["os_pid"] == 5151
    assert rt_id in a2.active


@windows
def test_p10b02_recovery_and_health_isolate_inspect_errors(tmp_path):
    from uuid import uuid4

    from aof_hostd.agent import HostAgent

    cfg_rec = Config(tmp_path / "p10b02_rec")
    cfg_rec.data["host_id"] = "host"
    rt_bad, rt_ok = str(uuid4()), str(uuid4())
    tok_bad, tok_ok = str(uuid4()), str(uuid4())
    ts = "2026-12-16T00:00:00.000000+00:00"
    cfg_rec.data["active_runtimes"] = {
        rt_bad: dict(
            pid=7001,
            process_started_at=ts,
            job_name="Local\\aof-" + "a" * 32,
            client_run_token=tok_bad,
            bind_address="127.0.0.1",
            port=8131,
            health_probe_json={"kind": "TCP", "timeout_seconds": 1},
        ),
        rt_ok: dict(
            pid=7002,
            process_started_at=ts,
            job_name="Local\\aof-" + "b" * 32,
            client_run_token=tok_ok,
            bind_address="127.0.0.1",
            port=8132,
            health_probe_json=None,
        ),
    }
    cfg_rec.save()

    class _PartialInspectManager:
        def inspect(self, identity):
            if identity.pid == 7001:
                raise OSError("Access denied inspecting pid 7001")
            return "RUNNING"

        def spawn(self, root, spec):
            raise AssertionError("unexpected spawn")

        def terminate(self, identity):
            return "UNKNOWN"

        def check_port_available(self, bind_address, port):
            return True

    class _RecClient:
        def __init__(self):
            self.polls = []

        def request(self, path, body=None):
            if path == "/runtimes/active":
                return [
                    dict(
                        runtime_id=rt_bad,
                        client_run_token=tok_bad,
                        status="RUNNING",
                        os_pid=7001,
                        process_started_at=ts,
                        os_group_id="Local\\aof-" + "a" * 32,
                        bind_address="127.0.0.1",
                        port=8131,
                        health_probe_json=None,
                    ),
                    dict(
                        runtime_id=rt_ok,
                        client_run_token=tok_ok,
                        status="RUNNING",
                        os_pid=7002,
                        process_started_at=ts,
                        os_group_id="Local\\aof-" + "b" * 32,
                        bind_address="127.0.0.1",
                        port=8132,
                        health_probe_json=None,
                    ),
                ]
            if path == "/poll":
                self.polls.append(body["observations"])
                return {"commands": []}
            return {}

    rec_client = _RecClient()
    ag_rec = HostAgent(cfg_rec, _PartialInspectManager(), rec_client)
    ag_rec.run_once()
    assert len(rec_client.polls) == 1
    by_id = {obs["runtime_id"]: obs["status"] for obs in rec_client.polls[0]}
    assert by_id == {rt_bad: "UNKNOWN", rt_ok: "RUNNING"}
    assert rt_bad in ag_rec.active and rt_ok in ag_rec.active


@windows
def test_p10b04_forget_isolation_and_command_dedup(tmp_path):
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    from aof_hostd.agent import HostAgent

    root_dir = tmp_path / "root"
    root_dir.mkdir()
    (root_dir / "main.py").write_text("print('ok')\n", encoding="utf8")
    exp = (datetime.now(UTC) + timedelta(seconds=60)).isoformat()

    cfg4 = Config(tmp_path / "p10b04_state")
    cfg4.data["host_id"] = "host"
    cfg4.data["roots"]["r1"] = str(root_dir)
    rt4 = str(uuid4())
    tok4 = str(uuid4())
    cfg4.directory.mkdir(parents=True, exist_ok=True)
    cfg4.data["active_runtimes"][rt4] = dict(
        pid=6161,
        process_started_at="2026-12-16T00:00:00.000000+00:00",
        job_name="Local\\aof-" + "2" * 32,
        client_run_token=tok4,
        bind_address="127.0.0.1",
        port=8125,
        health_probe_json=None,
    )
    cfg4.save()

    class _CountStopManager:
        def __init__(self):
            self.stop_calls = 0

        def spawn(self, root, spec):
            raise AssertionError("unexpected spawn")

        def inspect(self, identity):
            return "EXITED"

        def terminate(self, identity):
            self.stop_calls += 1
            return "STOPPED"

        def check_port_available(self, bind_address, port):
            return True

    stop_cmd = dict(
        id="cmd-stop-once",
        host_id="host",
        target_id=rt4,
        command_type="STOP",
        client_run_token=tok4,
        payload_json=dict(
            os_pid=6161,
            process_started_at="2026-12-16T00:00:00.000000+00:00",
            os_group_id="Local\\aof-" + "2" * 32,
        ),
        expires_at=exp,
    )
    disc_cmd = dict(
        id="cmd-disc-after-stop",
        host_id="host",
        target_id="root-1",
        command_type="DISCOVER",
        client_run_token=str(uuid4()),
        payload_json=dict(opaque_root_key="r1", max_depth=4),
        expires_at=exp,
    )

    class _LogRetryClient:
        def __init__(self):
            self.commands = [stop_cmd, disc_cmd]
            self.results = []
            self.logs = []

        def request(self, path, body=None):
            if path == "/runtimes/active":
                return []
            if path == "/poll":
                batch, self.commands = self.commands, []
                return {"commands": batch}
            if path.endswith("/logs"):
                self.logs.append((path, body))
                return None
            if path.endswith("/result"):
                self.results.append((path, body))
                return {}
            return {}

    orig_save = cfg4.save
    fail_save = [True]

    def _flaky_save():
        if fail_save[0]:
            raise OSError("disk read-only")
        orig_save()

    cfg4.save = _flaky_save
    mgr4 = _CountStopManager()
    cli4 = _LogRetryClient()
    ag4 = HostAgent(cfg4, mgr4, cli4)
    ag4.run_once()
    assert [p for p, _ in cli4.results] == [
        "/commands/cmd-stop-once/result",
        "/commands/cmd-disc-after-stop/result",
    ]
    assert rt4 in ag4._pending_forgets
    assert mgr4.stop_calls == 1

    # Re-delivering already-executed STOP command ID does NOT re-execute terminate().
    cli4.commands = [stop_cmd]
    fail_save[0] = False
    ag4.run_once()
    assert mgr4.stop_calls == 1
    assert not cli4.logs
    assert not ag4._pending_forgets
    assert rt4 not in ag4.active


@windows
def test_option_c_local_logs_disabled_zero_disk_or_transport(tmp_path):
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    from aof_hostd.agent import HostAgent

    class _ExitedManager:
        def inspect(self, identity):
            return "RUNNING" if identity.pid == 9999 else "EXITED"

        def terminate(self, identity):
            return "STOPPED"

        def spawn(self, root, spec):
            raise AssertionError("unexpected spawn")

        def check_port_available(self, bind_address, port):
            return True

    exp = (datetime.now(UTC) + timedelta(seconds=60)).isoformat()
    ts = "2026-12-16T00:00:00.000000+00:00"
    cfg = Config(tmp_path / "opt_c_state")
    cfg.data["host_id"] = "host"
    cfg.directory.mkdir(parents=True, exist_ok=True)

    remote_active = []
    for idx in range(17):
        rt_id, tok = str(uuid4()), str(uuid4())
        cfg.data["active_runtimes"][rt_id] = dict(
            pid=9000 + idx,
            process_started_at=ts,
            job_name=f"Local\\aof-{idx:032x}",
            client_run_token=tok,
            bind_address="127.0.0.1",
            port=8200 + idx,
            health_probe_json=None,
        )
        remote_active.append(
            dict(
                runtime_id=rt_id,
                client_run_token=tok,
                status="RUNNING",
                os_pid=9000 + idx,
                process_started_at=ts,
                os_group_id=f"Local\\aof-{idx:032x}",
                bind_address="127.0.0.1",
                port=8200 + idx,
                health_probe_json=None,
            )
        )

    stop_rt, stop_tok = str(uuid4()), str(uuid4())
    cfg.data["active_runtimes"][stop_rt] = dict(
        pid=9999,
        process_started_at=ts,
        job_name="Local\\aof-" + "f" * 32,
        client_run_token=stop_tok,
        bind_address="127.0.0.1",
        port=8299,
        health_probe_json=None,
    )
    cfg.save()
    stop_cmd = dict(
        id="cmd-stop-optc",
        host_id="host",
        target_id=stop_rt,
        command_type="STOP",
        client_run_token=stop_tok,
        payload_json=dict(
            os_pid=9999, process_started_at=ts, os_group_id="Local\\aof-" + "f" * 32
        ),
        expires_at=exp,
    )

    class _NoLogsClient:
        def __init__(self):
            self.commands = [stop_cmd]
            self.poll_obs = []
            self.results = []

        def request(self, path, body=None):
            assert not path.endswith("/logs"), "Option C must never upload logs"
            if path == "/runtimes/active":
                return remote_active
            if path == "/poll":
                self.poll_obs.extend(body["observations"])
                batch, self.commands = self.commands, []
                return {"commands": batch}
            if path.endswith("/result"):
                self.results.append(body)
                return {}
            return {}

    client = _NoLogsClient()
    agent = HostAgent(cfg, _ExitedManager(), client)
    agent.run_once()

    assert len(client.poll_obs) == 17
    assert all(obs["status"] == "EXITED" for obs in client.poll_obs)
    assert len(client.results) == 1
    assert client.results[0]["observation"]["status"] == "STOPPED"
    assert not list(cfg.directory.glob("*.log"))
    assert not agent.active
