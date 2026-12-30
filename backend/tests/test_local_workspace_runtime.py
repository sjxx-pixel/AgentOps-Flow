"""Exercise both sides of the local workspace HTTP contract, without executing projects."""

import time
from datetime import timedelta

import pytest
from sqlalchemy import select
from test_local_workspace_schema_and_projects import PROFILE, _runtime

from app.adapters.local_workspace import CompanionCommandRuntimeProvider
from app.adapters.protocols import DevelopmentRuntimeProvider, DiscoveryRequest
from app.core.context import AccessContext, Principal
from app.core.errors import ServiceError
from app.domains.local_workspace import LocalWorkspace
from app.domains.local_workspace.reconciler import reconcile_local_runtimes
from app.models import (
    DevelopmentHost,
    DevelopmentHostCommand,
    DevelopmentRuntime,
    PortLease,
    Project,
    User,
)
from app.models.base import new_id, utcnow

API = "/api/v1/local-workspace"
DEVICE = API + "/companion"


class Workspace:
    def __init__(self, auth):
        self.app, self.client, self.headers = auth
        self.state = self.app.state
        token = self.post("/hosts/pairing-token", {"name": "desk"})
        self.host = token["host_id"]
        self.pairing = dict(
            pairing_token=token["pairing_token"],
            host_fingerprint="a" * 64,
            os_family="WINDOWS",
        )
        result = self.client.post(DEVICE + "/pair", json=self.pairing)
        assert (
            result.status_code == 200 and result.headers["Cache-Control"] == "no-store"
        )
        device = result.json()
        assert device["workspace_id"] == self.headers["X-Workspace-Id"]
        self.auth = "Bearer " + device["device_key_id"] + "." + device["device_secret"]
        self.root = self.post(
            f"/hosts/{self.host}/roots",
            dict(opaque_root_key="source", display_label="Code"),
        )["id"]
        wid = device["workspace_id"]
        with self.state.sessions() as db:
            user = db.scalar(
                select(User).where(
                    User.workspace_id == wid, User.subject == "system-reconciler"
                )
            )
            self.ctx = AccessContext(
                Principal(user.id, wid, machine=True), wid, "operator", new_id()
            )

    def device(self):
        return {
            "Authorization": self.auth,
            "X-AOF-Timestamp": str(int(time.time())),
            "X-AOF-Nonce": new_id(),
        }

    def post(self, path, data=None, key=None, error=None):
        device = path.startswith("/companion/")
        headers = self.device() if device else self.headers.copy()
        if key:
            headers["Idempotency-Key"] = key
        response = self.client.post(API + path, headers=headers, json=data or {})
        if error:
            assert response.is_error and response.json()["error"]["code"] == error, (
                response.text
            )
            return
        assert response.is_success, response.text
        return response.json() if response.content else None

    def get(self, path):
        response = self.client.get(
            API + path,
            headers=self.device() if path.startswith("/companion/") else self.headers,
        )
        assert response.is_success, response.text
        return response.json()

    def bind(self):
        data = dict(
            host_id=self.host,
            authorized_root_id=self.root,
            relative_path="api",
            slug="sample",
            name="Sample",
            discovery_digest="d" * 64,
            local_stack_evidence_json={"language": "JS"},
        )
        binding = self.post("/bindings", data)
        project = self.client.get(
            "/api/v1/projects/" + binding["project_id"], headers=self.headers
        ).json()
        assert (
            project["source_kind"] == "LOCAL_ONLY"
            and project["stack_profile_json"] is None
        )
        assert binding["local_stack_evidence_json"] == data["local_stack_evidence_json"]
        self.post("/bindings", {**data, "slug": "orphan"}, error="DIRECTORY_ALREADY_BOUND")
        with self.state.sessions() as db:
            assert db.scalar(select(Project).where(Project.slug == "orphan")) is None
        service = self.post(
            "/bindings/" + binding["id"] + "/services",
            dict(
                name="web",
                service_kind="FRONTEND",
                relative_root=".",
                launch_profile_json=PROFILE,
                health_probe_json={"kind": "TCP"},
            ),
        )
        self.service = "/services/" + service["id"]
        self.post(self.service + "/start", key="too-early", error="SERVICE_UNCONFIRMED")
        self.post(self.service + "/confirm", {"version_no": service["version_no"]})

    def poll(self, observations=None):
        return self.post("/companion/poll", {"observations": observations or []})[
            "commands"
        ]

    def result(self, command, **fields):
        return self.post(
            "/companion/commands/" + command["id"] + "/result",
            {"status": "SUCCEEDED", **fields},
        )

    def start(self):
        self.bind()
        runtime = self.post(self.service + "/start", key="start")
        self.path = "/runtimes/" + runtime["id"]
        self.observation = dict(
            runtime_id=runtime["id"],
            client_run_token=runtime["client_run_token"],
            status="RUNNING",
            health_status="HEALTHY",
            os_pid=999,
            process_started_at=utcnow().isoformat(),
            os_group_id="job",
        )
        return runtime


@pytest.fixture
def ws(authenticated):
    return Workspace(authenticated)


def test_device_scope_replay_and_revocation(ws):
    assert ws.client.post(DEVICE + "/pair", json=ws.pairing).status_code == 401
    headers = ws.device()

    def poll(**changes):
        return ws.client.post(DEVICE + "/poll", headers={**headers, **changes}, json={})

    assert poll().is_success
    assert poll().json()["error"]["code"] == "REPLAY_DETECTED"
    for change in (
        {"X-AOF-Timestamp": str(int(time.time()) - 61)},
        {"X-AOF-Nonce": "abc"},
        {"Authorization": ws.auth + "wrong"},
    ):
        assert poll(**change).json()["error"]["code"] == "UNAUTHENTICATED"
    host = ws.get("/hosts/" + ws.host)
    assert not {"credential_hash", "pairing_token_hash", "device_secret"}.intersection(
        host
    )
    ws.post(
        "/hosts/" + ws.host + "/roots",
        {"opaque_root_key": "D:/work", "display_label": "path"},
        error="VALIDATION_ERROR",
    )
    ws.post("/hosts/" + ws.host + "/revoke", dict(version_no=host["version_no"]))
    ws.post("/companion/poll", error="UNAUTHENTICATED")


def test_discover_and_revoke(ws):
    path = "/roots/" + ws.root
    command = ws.post(path + "/discover")
    (claimed,) = ws.poll()
    assert (
        claimed["id"] == command["id"]
        and claimed["payload_json"]["max_depth"] == 4
        and not ws.poll()
    )
    result = dict(
        discovery_digest="d" * 64,
        truncated=False,
        candidates=[
            {
                "relative_path": "api",
                "services": [
                    dict(name="web", service_kind="FRONTEND", relative_root=".")
                ],
            }
        ],
    )
    ws.result(claimed, result_json=result)
    assert ws.get("/commands/" + claimed["id"])["result_json"] == result
    provider = ws.state.development_runtime_provider
    assert (
        provider.discover(ws.ctx, DiscoveryRequest(ws.host, "source"))
        .candidates[0]
        .relative_path
        == "api"
    )
    assert provider.inspect(ws.ctx, ws.host, "source", "api").services[0].name == "web"
    ws.post(path + "/discover")
    ws.post(path + "/revoke", dict(version_no=1))
    assert not ws.poll()
    ws.post(path + "/discover", error="ROOT_REVOKED")


def test_lifecycle_and_provider(ws):
    runtime = ws.start()
    assert runtime["status"] == "STARTING" and runtime["port_lease"]["port"] == 8000
    assert ws.post(ws.service + "/start", key="start") == runtime
    ws.post(
        ws.service + "/start", {"bind_address": "::1"}, key="start", error="CONFLICT"
    )
    for action in ("start", "restart"):
        ws.post(ws.service + "/" + action, key="other", error="RUNTIME_ACTIVE")
    (command,) = ws.poll()
    assert command["payload_json"]["shell"] is False
    ws.result(command, observation=ws.observation)
    (active,) = ws.get("/companion/runtimes/active")
    assert active["status"] == "RUNNING" and active["os_pid"] == 999
    assert ws.get(ws.path)["health_status"] == "HEALTHY"
    ws.post(
        "/companion" + ws.path + "/observe",
        {**ws.observation, "os_pid": 998, "status": "EXITED"},
        error="OWNERSHIP_MISMATCH",
    )
    provider: DevelopmentRuntimeProvider = ws.state.development_runtime_provider
    assert isinstance(provider, CompanionCommandRuntimeProvider)
    handle = provider.find(ws.ctx, ws.host, runtime["client_run_token"]).handle
    assert handle and provider.observe(ws.ctx, handle).status == "RUNNING"
    chunk = provider.logs(ws.ctx, handle, 0)
    assert chunk.content == b"" and chunk.next_cursor == 0
    stopping = ws.post(ws.path + "/stop", key="stop")
    assert stopping["status"] == "STOPPING" and stopping["port_lease"]
    (stop,) = ws.poll([ws.observation])
    assert stop["command_type"] == "STOP" and stop["payload_json"]["os_pid"] == 999
    ws.result(stop, observation={**ws.observation, "status": "STOPPED"})
    assert ws.get(ws.path)["port_lease"] is None
    assert ws.post(ws.path + "/stop", key="stop") == stopping
    ws.post(ws.path + "/stop", key="again", error="RUNTIME_TERMINAL")
    fresh = ws.post(ws.service + "/restart", {"bind_address": "::1"}, key="restart")
    assert (
        fresh["client_run_token"] != runtime["client_run_token"]
        and fresh["port_lease"]["bind_address"] == "::1"
    )


def test_physical_port_collision_is_atomic(ws):
    ws.start()
    with ws.state.sessions() as db:
        ctx, unused, service, _, _ = _runtime(db, "other")
        db.delete(unused)
        identifier = service.id
        db.commit()
        with pytest.raises(ServiceError) as error:
            LocalWorkspace(db).start_service(ctx, identifier, "127.0.0.1", "first")
        assert error.value.code == "PORT_LEASE_CONFLICT"
        db.rollback()
        assert not db.scalar(
            select(DevelopmentRuntime).where(
                DevelopmentRuntime.workspace_id == ctx.workspace_id
            )
        )
        assert not db.scalar(
            select(DevelopmentHostCommand).where(
                DevelopmentHostCommand.workspace_id == ctx.workspace_id
            )
        )
        assert len(db.scalars(select(PortLease)).all()) == 1


@pytest.mark.parametrize("claim", [True, False])
def test_expire_and_offline_keep_lease(ws, claim):
    ws.start()
    if claim:
        ws.poll()
    with ws.state.sessions() as db:
        command = db.scalar(select(DevelopmentHostCommand))
        identifier = command.id
        command.expires_at = utcnow() - timedelta(seconds=1)
        db.commit()
    reconcile_local_runtimes(ws.state, ws.ctx)
    assert ws.get("/commands/" + identifier)["status"] == "EXPIRED"
    assert ws.get(ws.path)["status"] == "UNKNOWN" and ws.get(ws.path)["port_lease"]
    assert not ws.poll([ws.observation])
    assert ws.get(ws.path)["status"] == "RUNNING"
    with ws.state.sessions() as db:
        db.get(DevelopmentHost, ws.host).last_seen_at = utcnow() - timedelta(seconds=61)
        db.commit()
    reconcile_local_runtimes(ws.state, ws.ctx)
    assert ws.get("/hosts/" + ws.host)["status"] == "OFFLINE"
    assert ws.get(ws.path)["status"] == "UNKNOWN" and ws.get(ws.path)["port_lease"]
    assert not ws.poll([{**ws.observation, "status": "EXITED"}])
    assert ws.get(ws.path)["port_lease"] is None


def test_option_c_local_runtime_logs_disabled(ws):
    runtime = ws.start()
    (command,) = ws.poll()
    ws.result(command, observation=ws.observation)
    path = ws.path + "/logs"
    # Bounded redacted runtime logs are re-enabled via artifact-backed JSONL ring storage.
    empty = ws.client.get(API + path, headers=ws.headers)
    assert empty.status_code == 200
    assert empty.headers.get("Cache-Control") == "no-store"
    assert empty.json()["lines"] == []
    assert ws.client.get(API + path + "/stream", headers=ws.headers).status_code == 404
    upload = ws.client.post(
        DEVICE + path,
        headers=ws.device(),
        json=dict(
            client_run_token=runtime["client_run_token"],
            lines=[{"stream": "stdout", "text": "hello-runtime"}],
        ),
    )
    assert upload.status_code == 200
    assert upload.json()["accepted_lines"] == 1
    fetched = ws.client.get(API + path, headers=ws.headers)
    assert fetched.status_code == 200
    assert fetched.headers.get("Cache-Control") == "no-store"
    assert [line["text"] for line in fetched.json()["lines"]] == ["hello-runtime"]
    assert not (ws.state.artifacts.root / "local-runtime-logs").exists()
    assert (
        ws.state.artifacts.root
        / ws.headers["X-Workspace-Id"]
        / "local-runtime-logs"
        / f"{runtime['id']}.jsonl"
    ).is_file()


def test_cancel_before_claim_and_stop_unknown(ws):
    ws.start()
    ws.post(ws.path + "/stop", key="cancel")
    assert not ws.poll()
    assert (
        ws.get(ws.path)["status"] == "STOPPED" and ws.get(ws.path)["port_lease"] is None
    )
    next_run = ws.post(ws.service + "/restart", key="restart")
    (command,) = ws.poll()
    with ws.state.sessions() as db:
        db.get(DevelopmentHostCommand, command["id"]).expires_at = utcnow() - timedelta(
            seconds=1
        )
        db.commit()
    reconcile_local_runtimes(ws.state, ws.ctx)
    path = "/runtimes/" + next_run["id"]
    assert ws.post(path + "/stop", key="stop-lost")["status"] == "UNKNOWN"
    (stop,) = ws.poll()
    assert (
        stop["command_type"] == "STOP"
        and stop["client_run_token"] == next_run["client_run_token"]
    )
    ws.result(
        stop,
        observation=dict(
            runtime_id=next_run["id"],
            client_run_token=next_run["client_run_token"],
            status="EXITED",
            health_status="UNKNOWN",
        ),
    )
    assert ws.get(path)["port_lease"] is None


def test_failed_launch_and_revoked_root_fence(ws):
    ws.start()
    (command,) = ws.poll()
    ws.result(command, status="FAILED", error_code="PORT_IN_USE_EXTERNAL")
    assert (
        ws.get(ws.path)["status"] == "FAILED" and ws.get(ws.path)["port_lease"] is None
    )
    fresh = ws.post(ws.service + "/start", key="retry")
    ws.post("/roots/" + ws.root + "/revoke", dict(version_no=1))
    assert not ws.poll()
    assert ws.get("/runtimes/" + fresh["id"])["status"] == "FAILED"
    ws.post(ws.service + "/start", key="blocked", error="ROOT_REVOKED")


def test_other_device_cannot_claim_or_report(ws):
    ws.start()
    other = Workspace((ws.app, ws.client, ws.headers))
    assert not other.poll() and not other.get("/companion/runtimes/active")
    (command,) = ws.poll()
    other.post(
        "/companion/commands/" + command["id"] + "/result",
        dict(status="FAILED"),
        error="NOT_FOUND",
    )
    other.post("/companion" + ws.path + "/observe", ws.observation, error="NOT_FOUND")
    assert ws.get(ws.path)["status"] == "STARTING"


def test_p10b_audit_fixes_stop_expiry_uncertain_start_and_reconciler_isolation(ws, monkeypatch):
    # P10B-02: Failed START with UNKNOWN observation preserves PortLease.
    ws.start()
    (start_cmd,) = ws.poll()
    ws.result(
        start_cmd,
        status="FAILED",
        error_code="PERSISTENCE_FAILED_CLEANUP_UNCERTAIN",
        observation=ws.observation | {"status": "UNKNOWN", "health_status": "UNKNOWN"},
    )
    rt = ws.get(ws.path)
    assert rt["status"] == "UNKNOWN" and rt["port_lease"] is not None

    # Restore RUNNING then test P10B-03: expired STOP transitions STOPPING -> UNKNOWN,
    # allowing subsequent RUNNING observation to restore RUNNING + HEALTHY.
    ws.post("/companion" + ws.path + "/observe", ws.observation)
    assert ws.get(ws.path)["status"] == "RUNNING"
    ws.post(ws.path + "/stop", key="stop-expiring")
    (stop_cmd,) = ws.poll()
    assert ws.get(ws.path)["status"] == "STOPPING"
    with ws.state.sessions() as db:
        db.get(DevelopmentHostCommand, stop_cmd["id"]).expires_at = utcnow() - timedelta(
            seconds=1
        )
        db.commit()
    reconcile_local_runtimes(ws.state, ws.ctx)
    after_exp = ws.get(ws.path)
    assert after_exp["status"] == "UNKNOWN" and after_exp["port_lease"] is not None
    ws.post("/companion" + ws.path + "/observe", ws.observation)
    healed = ws.get(ws.path)
    assert healed["status"] == "RUNNING" and healed["health_status"] == "HEALTHY"

    # P10B-05: Local reconciliation failure does not abort unrelated domain reconciliation.
    from app import reconciliation as comp_root

    called = []
    monkeypatch.setattr(
        comp_root,
        "reconcile_local_runtimes",
        lambda state, ctx: (_ for _ in ()).throw(RuntimeError("simulated local db lock")),
    )
    monkeypatch.setattr(comp_root, "reconcile_releases", lambda state, ctx: called.append("releases"))
    monkeypatch.setattr(comp_root, "reconcile_remediations", lambda state, ctx: called.append("remediations"))
    monkeypatch.setattr(comp_root, "reconcile_pipelines", lambda state, ctx: called.append("pipelines") or False)
    comp_root.reconcile_once(ws.app)
    assert called == ["releases", "remediations", "pipelines"]


def test_p10b_fault_injection_skip_locked_convergence(ws, monkeypatch):
    from sqlalchemy.orm import Session

    from app.models import DevelopmentHost, DevelopmentRuntime

    runtime = ws.start()
    (start_cmd,) = ws.poll()
    ws.result(start_cmd, observation=ws.observation)
    ws.post(ws.path + "/stop", key="stop-after-start")
    (stop_cmd,) = ws.poll()

    # 1) P10B-03: Simulate skip_locked skipping the locked STOPPING runtime on sweep 1 ->
    # command MUST NOT be marked EXPIRED yet; on sweep 2 (unlocked), BOTH runtime -> UNKNOWN
    # (preserving PortLease) and command -> EXPIRED converge!
    with ws.state.sessions() as db:
        db.get(DevelopmentHostCommand, stop_cmd["id"]).expires_at = utcnow() - timedelta(
            seconds=1
        )
        db.commit()

    orig_scalar = Session.scalar
    skip_runtime_lock = [True]

    def _contended_scalar(self, stmt, *args, **kwargs):
        if (
            skip_runtime_lock[0]
            and getattr(stmt, "_for_update_arg", None) is not None
            and "development_runtimes" in str(stmt)
        ):
            return None
        return orig_scalar(self, stmt, *args, **kwargs)

    monkeypatch.setattr(Session, "scalar", _contended_scalar)
    reconcile_local_runtimes(ws.state, ws.ctx)
    with ws.state.sessions() as db:
        cmd_after_1 = db.get(DevelopmentHostCommand, stop_cmd["id"])
        rt_after_1 = db.get(DevelopmentRuntime, runtime["id"])
        assert cmd_after_1.status == "CLAIMED"
        assert rt_after_1.status == "STOPPING"

    skip_runtime_lock[0] = False
    monkeypatch.undo()
    reconcile_local_runtimes(ws.state, ws.ctx)
    with ws.state.sessions() as db:
        cmd_after_2 = db.get(DevelopmentHostCommand, stop_cmd["id"])
        rt_after_2 = db.get(DevelopmentRuntime, runtime["id"])
        assert cmd_after_2.status == "EXPIRED"
        assert rt_after_2.status == "UNKNOWN"
    assert ws.get(ws.path)["port_lease"] is not None

    # 2) P10B-05: Simulate skip_locked skipping an active runtime when host goes OFFLINE ->
    # sweep 1 marks host OFFLINE without blocking; sweep 2 re-sweeps OFFLINE hosts' active
    # runtimes and converges RUNNING -> UNKNOWN (preserving PortLease).
    ws.post("/companion" + ws.path + "/observe", ws.observation)
    assert ws.get(ws.path)["status"] == "RUNNING"
    with ws.state.sessions() as db:
        db.get(DevelopmentHost, ws.host).last_seen_at = utcnow() - timedelta(seconds=120)
        db.commit()

    orig_scalars = Session.scalars
    skip_offline_runtimes = [True]

    def _contended_scalars(self, stmt, *args, **kwargs):
        if (
            skip_offline_runtimes[0]
            and getattr(stmt, "_for_update_arg", None) is not None
            and "development_runtimes" in str(stmt)
        ):
            return iter(())
        return orig_scalars(self, stmt, *args, **kwargs)

    monkeypatch.setattr(Session, "scalars", _contended_scalars)
    reconcile_local_runtimes(ws.state, ws.ctx)
    assert ws.get("/hosts/" + ws.host)["status"] == "OFFLINE"
    assert ws.get(ws.path)["status"] == "RUNNING"

    skip_offline_runtimes[0] = False
    monkeypatch.undo()
    reconcile_local_runtimes(ws.state, ws.ctx)
    assert ws.get(ws.path)["status"] == "UNKNOWN"
    assert ws.get(ws.path)["port_lease"] is not None

    ws.post(
        "/companion" + ws.path + "/observe",
        ws.observation | {"status": "STOPPED", "health_status": "UNKNOWN"},
    )
    assert ws.get(ws.path)["port_lease"] is None
