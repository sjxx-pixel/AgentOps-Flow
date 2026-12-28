"""Tests for bounded, redacted, workspace-isolated local dev runtime logs (v1.7)."""

from __future__ import annotations

from test_v15_p10a_schema_and_projects import _runtime
from test_v15_p10b_local_workspace_runtime import API, DEVICE, Workspace

from app.adapters.protocols import DevelopmentRuntimeProvider
from app.models.base import new_id, utcnow


def test_bounded_redacted_runtime_logs_ingest_read_cursor_tail_and_provider(authenticated):
    ws = Workspace(authenticated)
    secret_val = "WORKSPACE_CRED_SECRET_XYZ_998877"
    cred_resp = ws.client.post(
        "/api/v1/credentials",
        headers=ws.headers,
        json={"name": "local-log-secret", "kind": "llm", "secret": secret_val},
    )
    assert cred_resp.status_code == 201

    runtime = ws.start()
    (start_cmd,) = ws.poll()
    ws.result(start_cmd, observation=ws.observation)
    rt_id = runtime["id"]
    token = runtime["client_run_token"]

    # 1. Companion uploads stdout & stderr lines containing workspace secrets + standard token patterns
    upload = ws.client.post(
        f"{DEVICE}/runtimes/{rt_id}/logs",
        headers=ws.device(),
        json={
            "client_run_token": token,
            "lines": [
                {"stream": "stdout", "text": f"server started with {secret_val}", "ts": utcnow().isoformat()},
                {"stream": "stderr", "text": "warn ghp_secret1234567890 Bearer jwt-secret-val DB_PASSWORD=my_pw"},
                {"stream": "stdout", "text": "ready on http://127.0.0.1:8000\x1b[32m!\x1b[0m"},
            ],
        },
    )
    assert upload.status_code == 200, upload.text
    assert upload.headers.get("Cache-Control") == "no-store"
    ack = upload.json()
    assert ack == {
        "runtime_id": rt_id,
        "accepted_lines": 3,
        "last_seq": 3,
        "truncated": False,
    }

    # 2. Stored artifact file is workspace-scoped, under artifacts dir, and ALREADY redacted on disk
    log_file = (
        ws.state.artifacts.root
        / ws.headers["X-Workspace-Id"]
        / "local-runtime-logs"
        / f"{rt_id}.jsonl"
    )
    assert log_file.is_file()
    raw_disk = log_file.read_text(encoding="utf-8")
    for forbidden in (secret_val, "ghp_secret1234567890", "jwt-secret-val", "my_pw", "\x1b["):
        assert forbidden not in raw_disk, f"Unredacted secret/escape persisted on disk: {forbidden}"
    assert "********" in raw_disk

    # 3. User-facing GET /runtimes/{id}/logs supports tail, cursor, and Cache-Control: no-store
    tail_resp = ws.client.get(f"{API}/runtimes/{rt_id}/logs?tail=2", headers=ws.headers)
    assert tail_resp.status_code == 200
    assert tail_resp.headers.get("Cache-Control") == "no-store"
    tail_data = tail_resp.json()
    assert tail_data["runtime_id"] == rt_id
    assert tail_data["status"] == "RUNNING"
    assert [line["seq"] for line in tail_data["lines"]] == [2, 3]
    assert tail_data["next_cursor"] == 3
    assert tail_data["total_retained_lines"] == 3
    assert tail_data["truncated"] is False
    assert "ready on http://127.0.0.1:8000!" == tail_data["lines"][1]["text"]

    # Cursor incremental polling
    cur_resp = ws.client.get(f"{API}/runtimes/{rt_id}/logs?cursor=1&limit=1", headers=ws.headers)
    assert cur_resp.status_code == 200
    cur_data = cur_resp.json()
    assert [line["seq"] for line in cur_data["lines"]] == [2]
    assert cur_data["next_cursor"] == 2

    # 4. DevelopmentRuntimeProvider.logs() returns real redacted bytes + monotonic cursor (replaces 501)
    provider: DevelopmentRuntimeProvider = ws.state.development_runtime_provider
    handle = provider.find(ws.ctx, ws.host, token).handle
    assert handle is not None
    chunk1 = provider.logs(ws.ctx, handle, 0)
    decoded = chunk1.content.decode("utf-8")
    assert chunk1.next_cursor == 3
    assert "[stdout] server started with ********" in decoded
    assert secret_val not in decoded
    chunk2 = provider.logs(ws.ctx, handle, chunk1.next_cursor)
    assert chunk2.content == b"" and chunk2.next_cursor == 3

    # 5. Secret added AFTER log write is still masked on read (defense-in-depth)
    later_secret = "LATE_ADDED_CREDENTIAL_776655"
    ws.client.post(
        f"{DEVICE}/runtimes/{rt_id}/logs",
        headers=ws.device(),
        json={"client_run_token": token, "lines": [{"stream": "stdout", "text": f"val={later_secret}"}]},
    )
    assert ws.client.post(
        "/api/v1/credentials",
        headers=ws.headers,
        json={"name": "later-secret", "kind": "llm", "secret": later_secret},
    ).status_code == 201
    after_resp = ws.client.get(f"{API}/runtimes/{rt_id}/logs?cursor=3", headers=ws.headers)
    assert after_resp.status_code == 200
    assert later_secret not in after_resp.json()["lines"][0]["text"]
    assert "********" in after_resp.json()["lines"][0]["text"]


def test_runtime_logs_ring_cap_auth_workspace_isolation_and_cleanup(authenticated):
    ws = Workspace(authenticated)
    runtime = ws.start()
    (start_cmd,) = ws.poll()
    ws.result(start_cmd, observation=ws.observation)
    rt_id = runtime["id"]
    token = runtime["client_run_token"]

    # 1. Wrong client_run_token or wrong companion device rejected with 404
    bad_tok = ws.client.post(
        f"{DEVICE}/runtimes/{rt_id}/logs",
        headers=ws.device(),
        json={"client_run_token": new_id(), "lines": [{"stream": "stdout", "text": "spoof"}]},
    )
    assert bad_tok.status_code == 404

    other_host = Workspace((ws.app, ws.client, ws.headers))
    wrong_host = ws.client.post(
        f"{DEVICE}/runtimes/{rt_id}/logs",
        headers=other_host.device(),
        json={"client_run_token": token, "lines": [{"stream": "stdout", "text": "spoof"}]},
    )
    assert wrong_host.status_code == 404

    # 2. Unauthenticated user rejected with 401 (and missing workspace header with 400)
    assert ws.client.get(f"{API}/runtimes/{rt_id}/logs").status_code == 400
    assert (
        ws.client.get(
            f"{API}/runtimes/{rt_id}/logs",
            headers={"X-Workspace-Id": ws.headers["X-Workspace-Id"]},
        ).status_code
        == 401
    )

    # 3. Cross-workspace isolation returns 404
    with ws.state.sessions() as db:
        _, other_rt, _, _, _ = _runtime(db, "other-ws-logs")
        other_rt_id = other_rt.id
        db.commit()
    assert ws.client.get(f"{API}/runtimes/{other_rt_id}/logs", headers=ws.headers).status_code == 404

    # 4. Oversized single batch (> 256 KiB) rejected with 422
    huge_lines = [{"stream": "stdout", "text": "X" * 4000} for _ in range(70)]
    too_big = ws.client.post(
        f"{DEVICE}/runtimes/{rt_id}/logs",
        headers=ws.device(),
        json={"client_run_token": token, "lines": huge_lines},
    )
    assert too_big.status_code == 422

    # 5. Bounded ring eviction caps retained lines <= 500 and bytes <= 256 KiB
    for batch_idx in range(3):
        lines = [{"stream": "stdout", "text": f"b{batch_idx}-line-{i:03d}"} for i in range(250)]
        r = ws.client.post(
            f"{DEVICE}/runtimes/{rt_id}/logs",
            headers=ws.device(),
            json={"client_run_token": token, "lines": lines},
        )
        assert r.status_code == 200, r.text
    view = ws.client.get(f"{API}/runtimes/{rt_id}/logs?cursor=0&limit=500", headers=ws.headers).json()
    assert view["total_retained_lines"] == 500
    assert len(view["lines"]) == 500
    assert view["first_seq"] == 251
    assert view["next_cursor"] == 750
    assert view["truncated"] is True
    assert view["dropped_lines"] == 250
    assert view["total_retained_bytes"] <= 256 * 1024

    # 6. Deleting service cleans up persisted local runtime log artifact file
    ws.post(f"/runtimes/{rt_id}/stop", key="stop-for-cleanup")
    (stop_cmd,) = ws.poll()
    ws.result(stop_cmd, observation={**ws.observation, "status": "STOPPED"})
    log_file = (
        ws.state.artifacts.root
        / ws.headers["X-Workspace-Id"]
        / "local-runtime-logs"
        / f"{rt_id}.jsonl"
    )
    assert log_file.is_file()
    del_resp = ws.client.delete(API + ws.service, headers=ws.headers)
    assert del_resp.status_code == 204
    assert not log_file.exists()


def test_linux_and_wsl2_host_pairing_and_workspace_view(authenticated):
    ws = Workspace(authenticated)
    tok = ws.post("/hosts/pairing-token", {"name": "ubuntu-wsl", "os_family": "WSL2"})
    pair_resp = ws.client.post(
        DEVICE + "/pair",
        json={
            "pairing_token": tok["pairing_token"],
            "host_fingerprint": "b" * 64,
            "os_family": "WSL2",
        },
    )
    assert pair_resp.status_code == 200
    host = ws.get(f"/hosts/{tok['host_id']}")
    assert host["os_family"] == "WSL2" and host["status"] == "ONLINE"


def test_project_deletion_cleans_up_local_runtime_log_files(authenticated):
    ws = Workspace(authenticated)
    runtime = ws.start()
    (start_cmd,) = ws.poll()
    ws.result(start_cmd, observation=ws.observation)
    rt_id = runtime["id"]
    token = runtime["client_run_token"]

    upload = ws.client.post(
        f"{DEVICE}/runtimes/{rt_id}/logs",
        headers=ws.device(),
        json={
            "client_run_token": token,
            "lines": [{"stream": "stdout", "text": "boot ok before project delete"}],
        },
    )
    assert upload.status_code == 200, upload.text
    log_file = (
        ws.state.artifacts.root
        / ws.headers["X-Workspace-Id"]
        / "local-runtime-logs"
        / f"{rt_id}.jsonl"
    )
    assert log_file.is_file()

    ws.post(f"/runtimes/{rt_id}/stop", key="stop-for-project-delete")
    (stop_cmd,) = ws.poll()
    ws.result(stop_cmd, observation={**ws.observation, "status": "STOPPED"})

    projects = ws.client.get("/api/v1/projects", headers=ws.headers).json()["items"]
    proj = next(item for item in projects if item["slug"] == "sample")
    pid = proj["id"]
    preview = ws.client.get(
        f"/api/v1/projects/{pid}/deletion-preview", headers=ws.headers
    )
    assert preview.status_code == 200, preview.text
    p_data = preview.json()
    assert p_data["can_delete"] is True

    del_resp = ws.client.request(
        "DELETE",
        f"/api/v1/projects/{pid}",
        headers=ws.headers,
        json={
            "version_no": p_data["version_no"],
            "confirmed": True,
            "confirm_project_name": proj["name"],
            "impact_digest": p_data["impact_digest"],
        },
    )
    assert del_resp.status_code == 200, del_resp.text
    assert del_resp.json()["deleted"] is True
    assert not log_file.exists()
