"""Comprehensive v1.6-A P11-A test suite: connectors, authority tiers, Cache Key v2, and project deletion."""

from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.adapters.knowledge.mysql_view import MysqlViewKnowledgeConnector
from app.adapters.protocols import KnowledgeReadBudget
from app.core.config import Settings
from app.core.context import AccessContext, Principal
from app.core.db import create_db_engine
from app.core.errors import ServiceError
from app.domains.evaluations.dispatch import plan_evaluation
from app.domains.knowledge.authority import detect_authority_conflicts
from app.main import create_app
from app.models import (
    AuthorizedRoot,
    DevelopmentHost,
    DevelopmentHostCommand,
    EvalDataset,
    EvalDatasetVersion,
    KnowledgeSnapshot,
    KnowledgeSnapshotItem,
)
from app.models.base import new_id, utcnow

import sys

_HOSTD_DIR = str(Path(__file__).resolve().parents[2] / "hostd")
if _HOSTD_DIR not in sys.path:
    sys.path.insert(0, _HOSTD_DIR)
from aof_hostd.knowledge_files import read_knowledge_files  # noqa: E402


# ---------------------------------------------------------------------------
# Ephemeral real local HTTP & Milvus v2 REST servers for live read-only tests
# ---------------------------------------------------------------------------


def _start_http_server(handler_cls: type[BaseHTTPRequestHandler]):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}"


class _KnowledgeHttpHandler(BaseHTTPRequestHandler):
    expected_token = "kb-secret-token-999"
    etag = '"v1-etag-abc"'
    docs: list[dict[str, Any]] = [
        {"id": "doc-1", "title": "Refund Policy", "content": "Refunds allowed within 14 days."},
        {"id": "doc-2", "title": "SLA Policy", "content": "Response SLA is 4 hours with kb-secret-token-999 leaked."},
        {"id": "doc-3", "title": "Security FAQ", "content": "Never share API keys."},
    ]

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        if parsed.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
            self.end_headers()
            return
        if self.headers.get("Authorization") != f"Bearer {self.expected_token}":
            self.send_response(401)
            self.end_headers()
            return
        if parsed.path == "/huge":
            body = json.dumps({"items": [{"id": "big", "content": "X" * (1024 * 600)}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path.startswith("/items/"):
            wanted = parsed.path.split("/items/", 1)[1]
            match = next((d for d in self.docs if d["id"] == wanted), None)
            if match is None:
                self.send_response(404)
                self.end_headers()
                return
            body = json.dumps(match).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("ETag", self.etag)
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path == "/items":
            qs = parse_qs(parsed.query)
            q = (qs.get("q") or [""])[0].lower()
            limit = int((qs.get("limit") or ["50"])[0])
            rows = [d for d in self.docs if not q or q in d["content"].lower() or q in d["title"].lower()]
            body = json.dumps({"items": rows[:limit], "total": len(rows)}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("ETag", self.etag)
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()


class _MilvusRestHandler(BaseHTTPRequestHandler):
    expected_token = "milvus-ro-token-777"
    seen_endpoints: list[str] = []
    entities: list[dict[str, Any]] = [
        {"id": "c1", "title": "Refund Chunk", "text": "Refunds allowed within 7 days (stale index).", "category": "billing"},
        {"id": "c2", "title": "Runtime Only Chunk", "text": "Unverified runtime note.", "category": "ops"},
    ]

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_POST(self) -> None:
        self.seen_endpoints.append(self.path)
        if self.headers.get("Authorization") != f"Bearer {self.expected_token}":
            self.send_response(401)
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        if self.path == "/v2/vectordb/collections/describe":
            resp = {"code": 0, "data": {"collectionID": 42, "collectionName": body.get("collectionName")}}
        elif self.path == "/v2/vectordb/collections/get_stats":
            resp = {"code": 0, "data": {"rowCount": len(self.entities)}}
        elif self.path == "/v2/vectordb/entities/get":
            wanted = set(str(x) for x in (body.get("id") or []))
            rows = [e for e in self.entities if str(e["id"]) in wanted]
            resp = {"code": 0, "data": rows}
        elif self.path == "/v2/vectordb/entities/query":
            flt = str(body.get("filter") or "")
            rows = list(self.entities)
            if 'category == "billing"' in flt:
                rows = [e for e in rows if e["category"] == "billing"]
            limit = int(body.get("limit", 50))
            offset = int(body.get("offset", 0))
            resp = {"code": 0, "data": rows[offset : offset + limit]}
        else:
            self.send_response(404)
            self.end_headers()
            return
        encoded = json.dumps(resp).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(encoded)


# ---------------------------------------------------------------------------
# App fixture & helpers
# ---------------------------------------------------------------------------


@pytest.fixture()
def kb_client(tmp_path: Path):
    cp_root_base = tmp_path / "cp_knowledge"
    cp_root_base.mkdir()

    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'kb.db'}",
        artifacts_dir=tmp_path / "artifacts",
        secret_key_file=tmp_path / "master.key",
        bootstrap_admin_subject="admin",
        bootstrap_admin_password="TestPassword123!",
        enable_background_reconciler=False,
        local_knowledge_roots=(cp_root_base,),
    )
    app = create_app(settings)
    with TestClient(app) as client:
        ws_id = app.state.bootstrap_workspace_id
        # F-09: Workspace-isolated control-plane knowledge directory <cp_root_base>/<workspace_id>
        cp_root = cp_root_base / ws_id
        cp_root.mkdir(parents=True, exist_ok=True)
        (cp_root / "refund_policy.md").write_text("Refunds allowed within 14 days.", encoding="utf-8")
        (cp_root / "sla.txt").write_text("Response SLA is 4 hours.", encoding="utf-8")
        (cp_root / "ignored.bin").write_bytes(b"\x00\x01\x02\x03")

        login = client.post(
            "/api/v1/auth/login",
            json={"subject": "admin", "password": "TestPassword123!"},
            headers={"X-Workspace-Id": ws_id},
        )
        assert login.status_code == 200
        token = login.json()["access_token"]
        headers = {"Authorization": f"Bearer {token}", "X-Workspace-Id": ws_id}
        yield client, app, headers, ws_id, cp_root


def _create_cred(client: TestClient, headers: dict[str, str], name: str, kind: str, secret: str) -> str:
    res = client.post(
        "/api/v1/credentials",
        json={"name": name, "kind": kind, "secret": secret},
        headers=headers,
    )
    assert res.status_code == 201, res.text
    return res.json()["id"]


def _create_project(client: TestClient, headers: dict[str, str], slug: str, name: str) -> dict[str, Any]:
    res = client.post(
        "/api/v1/projects",
        json={"slug": slug, "name": name},
        headers=headers,
    )
    assert res.status_code == 201, res.text
    return res.json()


# ---------------------------------------------------------------------------
# 1. LOCAL_FILE connector (CONTROL_PLANE_ROOT + bounded reading + symlinks)
# ---------------------------------------------------------------------------


def test_local_file_control_plane_connector_and_bounded_reads(kb_client, tmp_path: Path):
    client, _app, headers, _ws, cp_root = kb_client

    # Create a large directory with 120 files + an oversized 80 KiB file to verify bounded reads
    large_dir = cp_root / "large_corpus"
    large_dir.mkdir()
    for i in range(120):
        (large_dir / f"doc_{i:03d}.md").write_text(f"Knowledge document #{i} content.", encoding="utf-8")
    (large_dir / "oversized.md").write_text("A" * 80_000, encoding="utf-8")

    # Outside file for symlink escape check (skip symlink creation if OS denies privilege)
    outside = tmp_path / "outside_secret.md"
    outside.write_text("TOP SECRET OUTSIDE ROOT", encoding="utf-8")
    symlink_created = False
    try:
        os.symlink(outside, cp_root / "escape_link.md")
        symlink_created = True
    except OSError:
        symlink_created = False

    # Reject credential binding on LOCAL_FILE
    git_cred = _create_cred(client, headers, "git-cred", "git", "ghp_dummy")
    bad_cred = client.post(
        "/api/v1/knowledge/sources",
        json={
            "name": "bad-local",
            "connector_kind": "LOCAL_FILE",
            "authority_tier": "T1",
            "credential_id": git_cred,
            "config_json": {"file_boundary_kind": "CONTROL_PLANE_ROOT", "relative_path": "."},
        },
        headers=headers,
    )
    assert bad_cred.status_code == 422

    # Create valid CONTROL_PLANE_ROOT source
    src_res = client.post(
        "/api/v1/knowledge/sources",
        json={
            "name": "cp-specs",
            "connector_kind": "LOCAL_FILE",
            "authority_tier": "T1",
            "config_json": {
                "file_boundary_kind": "CONTROL_PLANE_ROOT",
                "root_name": cp_root.parent.name,
                "relative_path": ".",
            },
            "read_budget": {"max_items": 10, "max_bytes": 40_000, "max_item_bytes": 4096},
        },
        headers=headers,
    )
    assert src_res.status_code == 201, src_res.text
    src = src_res.json()
    assert src["ownership_scope"] == "WORKSPACE_SHARED"

    # Test connection
    test_res = client.post(f"/api/v1/knowledge/sources/{src['id']}/test-connection", headers=headers)
    assert test_res.status_code == 200
    assert test_res.json()["ok"] is True
    assert test_res.json()["provenance_json"]["file_boundary_kind"] == "CONTROL_PLANE_ROOT"

    # Capture bounded snapshot on large_corpus -> must enforce max_items=10 and mark SAMPLED + truncated
    snap_res = client.post(
        f"/api/v1/knowledge/sources/{src['id']}/snapshots",
        json={"path": "large_corpus", "limit": 10},
        headers=headers,
    )
    assert snap_res.status_code == 201, snap_res.text
    snap = snap_res.json()
    assert snap["captured_item_count"] <= 10
    assert snap["captured_bytes"] <= 40_000
    assert snap["truncated"] is True
    assert snap["coverage_status"] in {"SAMPLED", "UNKNOWN"}
    assert "BOUNDED_SAMPLE" in snap["limitation_badges_json"]
    assert snap["provenance_json"]["file_boundary_kind"] == "CONTROL_PLANE_ROOT"

    # Resolve specific IDs & verify symlink escape never included
    resolve_res = client.post(
        f"/api/v1/knowledge/sources/{src['id']}/snapshots",
        json={"item_ids": ["refund_policy.md", "../outside_secret.md", "escape_link.md"]},
        headers=headers,
    )
    assert resolve_res.status_code == 201
    resolved = resolve_res.json()
    assert [i["external_id"] for i in resolved["items"]] == ["refund_policy.md"]
    assert all("TOP SECRET" not in i["content_text"] for i in resolved["items"])
    if symlink_created:
        assert all("escape_link" not in i["external_id"] for i in resolved["items"])


# ---------------------------------------------------------------------------
# 2. LOCAL_FILE HOST_COMPANION_ROOT via v1.5 DevelopmentHost + AuthorizedRoot + hostd
# ---------------------------------------------------------------------------


def test_local_file_host_companion_boundary_and_revocation(kb_client, tmp_path: Path):
    client, app, headers, ws_id, _cp_root = kb_client
    host_dir = tmp_path / "host_docs"
    host_dir.mkdir()
    (host_dir / "guide.md").write_text("Host Companion authorized spec.", encoding="utf-8")

    # Seed ONLINE DevelopmentHost + AuthorizedRoot in DB
    host_id = new_id()
    root_id = new_id()
    with app.state.sessions() as db:
        db.add(
            DevelopmentHost(
                id=host_id,
                workspace_id=ws_id,
                name="win-dev-box",
                os_family="WINDOWS",
                status="ONLINE",
                host_fingerprint="a" * 64,
                last_seen_at=utcnow(),
            )
        )
        db.flush()
        db.add(
            AuthorizedRoot(
                id=root_id,
                workspace_id=ws_id,
                host_id=host_id,
                opaque_root_key="docs-root",
                display_label="Docs Root",
            )
        )
        db.commit()

    # Background thread simulating aof-hostd executing queued DISCOVER mode=knowledge_read using real hostd code
    stop_flag = threading.Event()

    def _companion_worker():
        while not stop_flag.is_set():
            with app.state.sessions() as db:
                cmd = db.scalar(
                    select(DevelopmentHostCommand).where(
                        DevelopmentHostCommand.host_id == host_id,
                        DevelopmentHostCommand.status == "PENDING",
                    )
                )
                if cmd is not None:
                    p = cmd.payload_json
                    cmd.result_json = read_knowledge_files(
                        host_dir,
                        p["opaque_root_key"],
                        relative_path=p.get("relative_path", "."),
                        allowed_extensions=p.get("allowed_extensions", [".md"]),
                        max_depth=p.get("max_depth", 3),
                        query=p.get("query"),
                        item_ids=p.get("item_ids"),
                        offset=p.get("offset", 0),
                        max_items=p.get("max_items", 50),
                        max_bytes=p.get("max_bytes", 512 * 1024),
                        max_item_bytes=p.get("max_item_bytes", 32 * 1024),
                        test_only=bool(p.get("test_only", False)),
                    )
                    cmd.status = "SUCCEEDED"
                    cmd.finished_at = utcnow()
                    db.commit()
            stop_flag.wait(0.05)

    worker = threading.Thread(target=_companion_worker, daemon=True)
    worker.start()
    try:
        src_res = client.post(
            "/api/v1/knowledge/sources",
            json={
                "name": "host-companion-specs",
                "connector_kind": "LOCAL_FILE",
                "authority_tier": "T1",
                "config_json": {
                    "file_boundary_kind": "HOST_COMPANION_ROOT",
                    "host_id": host_id,
                    "authorized_root_id": root_id,
                    "relative_path": ".",
                },
            },
            headers=headers,
        )
        assert src_res.status_code == 201, src_res.text
        src_id = src_res.json()["id"]

        snap_res = client.post(
            f"/api/v1/knowledge/sources/{src_id}/snapshots",
            json={},
            headers=headers,
        )
        assert snap_res.status_code == 201, snap_res.text
        snap = snap_res.json()
        assert snap["provenance_json"]["file_boundary_kind"] == "HOST_COMPANION_ROOT"
        assert snap["captured_item_count"] == 1
        assert snap["items"][0]["locator"] == "host-root://docs-root/guide.md"
        assert str(host_dir) not in snap["items"][0]["locator"]

        # Revoking the AuthorizedRoot must immediately block future reads (409 ROOT_REVOKED)
        with app.state.sessions() as db:
            root = db.get(AuthorizedRoot, root_id)
            assert root is not None
            root.revoked_at = utcnow()
            db.commit()

        blocked = client.post(
            f"/api/v1/knowledge/sources/{src_id}/snapshots",
            json={},
            headers=headers,
        )
        assert blocked.status_code == 409
        assert blocked.json()["error"]["code"] == "ROOT_REVOKED"
    finally:
        stop_flag.set()
        worker.join(timeout=2)


# ---------------------------------------------------------------------------
# 3. HTTP_API connector (real local HTTP server, SSRF toggle, redaction, redirects)
# ---------------------------------------------------------------------------


def test_http_api_real_readonly_ssrf_and_redaction(kb_client):
    client, _app, headers, _ws, _cp = kb_client
    server, base_url = _start_http_server(_KnowledgeHttpHandler)
    try:
        cred_id = _create_cred(client, headers, "http-ro", "knowledge_http", _KnowledgeHttpHandler.expected_token)

        # 1) Default allow_local_or_private_network=False MUST reject 127.0.0.1
        denied_src = client.post(
            "/api/v1/knowledge/sources",
            json={
                "name": "local-http-denied",
                "connector_kind": "HTTP_API",
                "authority_tier": "T2",
                "credential_id": cred_id,
                "config_json": {
                    "base_url": base_url,
                    "allow_local_or_private_network": False,
                    "allowed_paths": ["/items"],
                    "default_path": "/items",
                    "auth_scheme": "bearer",
                },
            },
            headers=headers,
        )
        assert denied_src.status_code == 201
        test_denied = client.post(
            f"/api/v1/knowledge/sources/{denied_src.json()['id']}/test-connection",
            headers=headers,
        )
        assert test_denied.status_code == 422
        assert test_denied.json()["error"]["code"] == "DISALLOWED_KNOWLEDGE_ENDPOINT"

        # 2) Explicitly authorized local/private network works cleanly
        ok_src = client.post(
            "/api/v1/knowledge/sources",
            json={
                "name": "local-http-ok",
                "connector_kind": "HTTP_API",
                "authority_tier": "T2",
                "credential_id": cred_id,
                "config_json": {
                    "base_url": base_url,
                    "allow_local_or_private_network": True,
                    "allowed_paths": ["/items", "/redirect", "/huge"],
                    "default_path": "/items",
                    "item_by_id_path_template": "/items/{id}",
                    "auth_scheme": "bearer",
                },
                "read_budget": {"max_items": 20, "max_bytes": 128 * 1024},
            },
            headers=headers,
        )
        assert ok_src.status_code == 201, ok_src.text
        src_id = ok_src.json()["id"]

        tc = client.post(f"/api/v1/knowledge/sources/{src_id}/test-connection", headers=headers)
        assert tc.status_code == 200
        assert tc.json()["ok"] is True
        assert tc.json()["version_strength"] == "CONSISTENT_SNAPSHOT"
        assert tc.json()["observed_total_items"] == 3

        # Capture full snapshot -> verify secret scrubbing on doc-2!
        snap_res = client.post(f"/api/v1/knowledge/sources/{src_id}/snapshots", json={}, headers=headers)
        assert snap_res.status_code == 201, snap_res.text
        snap = snap_res.json()
        assert snap["coverage_status"] == "COMPLETE"
        assert snap["captured_item_count"] == 3
        all_text = " ".join(i["content_text"] for i in snap["items"])
        assert _KnowledgeHttpHandler.expected_token not in all_text

        # Resolve single ID
        res_id = client.post(
            f"/api/v1/knowledge/sources/{src_id}/snapshots",
            json={"item_ids": ["doc-1"]},
            headers=headers,
        )
        assert res_id.status_code == 201
        assert [i["external_id"] for i in res_id.json()["items"]] == ["doc-1"]

        # Disallowed path rejected
        bad_path = client.post(
            f"/api/v1/knowledge/sources/{src_id}/snapshots",
            json={"path": "/admin/secrets"},
            headers=headers,
        )
        assert bad_path.status_code == 422
        assert bad_path.json()["error"]["code"] == "DISALLOWED_KNOWLEDGE_PATH"

        # Redirect SSRF bypass rejected
        redir = client.post(
            f"/api/v1/knowledge/sources/{src_id}/snapshots",
            json={"path": "/redirect"},
            headers=headers,
        )
        assert redir.status_code == 422
        assert redir.json()["error"]["code"] == "DISALLOWED_KNOWLEDGE_REDIRECT"

        # Oversized HTTP body rejected by read budget
        huge = client.post(
            f"/api/v1/knowledge/sources/{src_id}/snapshots",
            json={"path": "/huge"},
            headers=headers,
        )
        assert huge.status_code == 422
        assert huge.json()["error"]["code"] == "KNOWLEDGE_RESPONSE_TOO_LARGE"
    finally:
        server.shutdown()


# ---------------------------------------------------------------------------
# 4. MILVUS_REST connector + T1 vs T4 authority conflict check (AC86)
# ---------------------------------------------------------------------------


def test_milvus_rest_readonly_and_t1_vs_t4_authority_conflict(kb_client):
    client, _app, headers, _ws, cp_root = kb_client
    _MilvusRestHandler.seen_endpoints.clear()
    server, base_url = _start_http_server(_MilvusRestHandler)
    try:
        cred_id = _create_cred(client, headers, "milvus-ro", "knowledge_milvus", _MilvusRestHandler.expected_token)

        # T1 authoritative local file source (doc external_id='c1' -> 14 days)
        (cp_root / "t1_ref").mkdir()
        (cp_root / "t1_ref" / "c1.md").write_text("Refunds allowed within 14 days.", encoding="utf-8")
        t1_src = client.post(
            "/api/v1/knowledge/sources",
            json={
                "name": "t1-authoritative",
                "connector_kind": "LOCAL_FILE",
                "authority_tier": "T1",
                "config_json": {
                    "file_boundary_kind": "CONTROL_PLANE_ROOT",
                    "root_name": cp_root.parent.name,
                    "relative_path": "t1_ref",
                },
            },
            headers=headers,
        ).json()
        t1_snap = client.post(f"/api/v1/knowledge/sources/{t1_src['id']}/snapshots", json={}, headers=headers).json()

        # T4 runtime Milvus source
        m_src_res = client.post(
            "/api/v1/knowledge/sources",
            json={
                "name": "milvus-runtime-rag",
                "connector_kind": "MILVUS_REST",
                "authority_tier": "T4",
                "credential_id": cred_id,
                "config_json": {
                    "base_url": base_url,
                    "allow_local_or_private_network": True,
                    "collection_name": "faq_chunks",
                    "id_field": "id",
                    "title_field": "title",
                    "content_field": "text",
                    "allowed_filter_fields": ["category"],
                },
            },
            headers=headers,
        )
        assert m_src_res.status_code == 201, m_src_res.text
        m_src_id = m_src_res.json()["id"]

        tc = client.post(f"/api/v1/knowledge/sources/{m_src_id}/test-connection", headers=headers)
        assert tc.status_code == 200
        assert tc.json()["ok"] is True
        assert tc.json()["observed_total_items"] == 2

        # Filter on allowed field works; unallowlisted field rejected
        m_snap = client.post(
            f"/api/v1/knowledge/sources/{m_src_id}/snapshots",
            json={"filters": {"category": "billing"}},
            headers=headers,
        )
        assert m_snap.status_code == 201
        assert m_snap.json()["captured_item_count"] == 1
        assert "RUNTIME_GROUNDEDNESS_ONLY" in m_snap.json()["limitation_badges_json"]

        bad_filter = client.post(
            f"/api/v1/knowledge/sources/{m_src_id}/snapshots",
            json={"filters": {"secret_field": "x"}},
            headers=headers,
        )
        assert bad_filter.status_code == 422
        assert bad_filter.json()["error"]["code"] == "DISALLOWED_FILTER_FIELD"

        # Capture full T4 Milvus snapshot (c1 + c2)
        t4_snap = client.post(
            f"/api/v1/knowledge/sources/{m_src_id}/snapshots",
            json={},
            headers=headers,
        ).json()
        assert t4_snap["captured_item_count"] == 2
        # Verify strictly read-only Milvus endpoints were ever invoked
        assert set(_MilvusRestHandler.seen_endpoints).issubset(
            {
                "/v2/vectordb/collections/describe",
                "/v2/vectordb/collections/get_stats",
                "/v2/vectordb/entities/query",
                "/v2/vectordb/entities/get",
            }
        )

        # Direct T1 vs T4 authority conflict check on overlapping ID 'c1'
        with _app.state.sessions() as db:
            # Create matching external_id='c1' T1 item for direct overlap check
            s_ref = db.get(KnowledgeSnapshot, t1_snap["id"])
            s_cmp = db.get(KnowledgeSnapshot, t4_snap["id"])
            assert s_ref is not None and s_cmp is not None
            ref_items = list(
                db.scalars(select(KnowledgeSnapshotItem).where(KnowledgeSnapshotItem.snapshot_id == s_ref.id))
            )
            cmp_items = list(
                db.scalars(select(KnowledgeSnapshotItem).where(KnowledgeSnapshotItem.snapshot_id == s_cmp.id))
            )
            ref_items[0].external_id = "c1"
            report = detect_authority_conflicts(s_ref, ref_items, s_cmp, cmp_items)
            assert report["authoritative_winner"] == "REFERENCE"
            assert report["has_blocking_conflict"] is True
            codes = {f["code"] for f in report["findings"]}
            assert "AUTHORITY_CONFLICT_RUNTIME_DIVERGES" in codes
            assert "UNVERIFIED_RUNTIME_ONLY" in codes
    finally:
        server.shutdown()


# ---------------------------------------------------------------------------
# 5. MYSQL_VIEW connector unit guards (VIEW-only, READ ONLY session, SSRF)
# ---------------------------------------------------------------------------


def test_mysql_view_connector_enforces_readonly_view_and_ssrf(monkeypatch):
    conn_adapter = MysqlViewKnowledgeConnector()
    ctx = AccessContext(Principal("u1", "admin"), "ws1", "admin", "corr1")
    budget = KnowledgeReadBudget()

    # SSRF: 127.0.0.1 blocked when allow_local_or_private_network=False
    with pytest.raises(ServiceError) as exc:
        conn_adapter.test_connection(
            ctx,
            {
                "host": "127.0.0.1",
                "port": 3306,
                "database": "appdb",
                "view_name": "v_faq",
                "id_column": "id",
                "content_columns": ["body"],
                "allow_local_or_private_network": False,
            },
            None,
            budget,
        )
    assert exc.value.code == "DISALLOWED_KNOWLEDGE_ENDPOINT"

    # Base table (TABLE_TYPE='BASE TABLE') MUST be rejected!
    executed_sql: list[str] = []

    class _FakeCursor:
        def __init__(self, table_type: str):
            self.table_type = table_type
            self._last = ""

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql: str, params: Any = None):
            self._last = sql
            executed_sql.append(sql)

        def fetchone(self):
            if "INFORMATION_SCHEMA.TABLES" in self._last:
                return {"TABLE_TYPE": self.table_type, "UPDATE_TIME": None}
            return {"cnt": 0}

        def fetchall(self):
            return [{"COLUMN_NAME": "id"}, {"COLUMN_NAME": "body"}]

    class _FakeConn:
        def __init__(self, table_type: str):
            self.table_type = table_type

        def cursor(self):
            return _FakeCursor(self.table_type)

        def close(self):
            pass

    monkeypatch.setattr("pymysql.connect", lambda **kw: _FakeConn("BASE TABLE"))
    from pydantic import SecretBytes

    with pytest.raises(ServiceError) as exc2:
        conn_adapter.test_connection(
            ctx,
            {
                "host": "127.0.0.1",
                "port": 3306,
                "database": "appdb",
                "view_name": "raw_users_table",
                "id_column": "id",
                "content_columns": ["body"],
                "allow_local_or_private_network": True,
            },
            SecretBytes(b"ro_user:ro_pass"),
            budget,
        )
    assert exc2.value.code == "KNOWLEDGE_TARGET_NOT_VIEW"
    assert any("SET SESSION TRANSACTION READ ONLY" in q for q in executed_sql)


# ---------------------------------------------------------------------------
# 6. Cache Key v2 knowledge invalidation, T4/T5 binding rejection, & Egress interlock
# ---------------------------------------------------------------------------


def test_cache_key_v2_knowledge_invalidation_authority_and_egress(kb_client):
    client, app, headers, ws_id, cp_root = kb_client
    proj = _create_project(client, headers, "rag-proj", "RAG Project")
    pid = proj["id"]

    # Create T1 source (allow_external_llm=True), T4 source (allow_external_llm=False), T5 source
    t1_src = client.post(
        "/api/v1/knowledge/sources",
        json={
            "project_id": pid,
            "name": "proj-t1",
            "connector_kind": "LOCAL_FILE",
            "authority_tier": "T1",
            "allow_external_llm": True,
            "config_json": {"file_boundary_kind": "CONTROL_PLANE_ROOT", "root_name": cp_root.parent.name, "relative_path": "."},
        },
        headers=headers,
    ).json()
    t4_src = client.post(
        "/api/v1/knowledge/sources",
        json={
            "project_id": pid,
            "name": "proj-t4-restricted",
            "connector_kind": "LOCAL_FILE",
            "authority_tier": "T4",
            "allow_external_llm": False,
            "config_json": {"file_boundary_kind": "CONTROL_PLANE_ROOT", "root_name": cp_root.parent.name, "relative_path": "."},
        },
        headers=headers,
    ).json()
    t5_src = client.post(
        "/api/v1/knowledge/sources",
        json={
            "project_id": pid,
            "name": "proj-t5-sut",
            "connector_kind": "LOCAL_FILE",
            "authority_tier": "T5",
            "allow_external_llm": True,
            "config_json": {"file_boundary_kind": "CONTROL_PLANE_ROOT", "root_name": cp_root.parent.name, "relative_path": "."},
        },
        headers=headers,
    ).json()

    snap_t1_v1 = client.post(f"/api/v1/knowledge/sources/{t1_src['id']}/snapshots", json={}, headers=headers).json()
    # Modify underlying file and capture v2 snapshot -> different content_sha256
    (cp_root / "refund_policy.md").write_text("Refunds allowed within 30 days (updated).", encoding="utf-8")
    snap_t1_v2 = client.post(f"/api/v1/knowledge/sources/{t1_src['id']}/snapshots", json={}, headers=headers).json()
    assert snap_t1_v1["content_sha256"] != snap_t1_v2["content_sha256"]

    snap_t4 = client.post(f"/api/v1/knowledge/sources/{t4_src['id']}/snapshots", json={}, headers=headers).json()
    snap_t5 = client.post(f"/api/v1/knowledge/sources/{t5_src['id']}/snapshots", json={}, headers=headers).json()

    # Seed dataset + version (allow_external_llm=True) + external model profile
    ds_id = new_id()
    ver_id = new_id()
    with app.state.sessions() as db:
        from app.models import Workspace

        ws = db.get(Workspace, ws_id)
        assert ws is not None
        ws.model_settings_json = {
            "default_profile_id": "cloud-llm",
            "profiles": [
                {
                    "id": "cloud-llm",
                    "name": "Cloud LLM",
                    "vendor": "openai",
                    "protocol": "openai_compatible",
                    "endpoint": "https://api.openai.com/v1",
                    "model": "gpt-4.1",
                    "is_local": False,
                }
            ],
        }
        db.add(
            EvalDataset(
                id=ds_id,
                workspace_id=ws_id,
                project_id=pid,
                name="ds-rag",
                sensitivity_level="PUBLIC",
                allow_external_llm=True,
            )
        )
        db.add(
            EvalDatasetVersion(
                id=ver_id,
                workspace_id=ws_id,
                dataset_id=ds_id,
                version_tag="v1",
                content_sha256="b" * 64,
                case_count=1,
                critical_case_count=1,
            )
        )
        db.commit()

        ctx = AccessContext(Principal("admin", "admin"), ws_id, "admin", "corr-cache")
        commit_sha = "c" * 40

        def _cfg(ref_id=None, rt_id=None, live=False):
            stage_params: dict[str, Any] = {
                "dataset_version_id": ver_id,
                "allow_cache": True,
                "eval_config_hash": "d" * 64,
            }
            if ref_id:
                stage_params["reference_knowledge_snapshot_id"] = ref_id
            if rt_id:
                stage_params["runtime_knowledge_snapshot_id"] = rt_id
            if live:
                stage_params["model_config_json"] = {"mode": "live", "judge_profile_id": "cloud-llm"}
            return {"stages": [{"key": "eval", "enabled": True, "parameters": stage_params}]}

        # Non-knowledge plan still works unchanged
        p_none = plan_evaluation(db, ctx, pid, commit_sha, _cfg(), [])
        # Knowledge v1 vs v2 MUST produce distinct cache keys!
        p_v1 = plan_evaluation(db, ctx, pid, commit_sha, _cfg(ref_id=snap_t1_v1["id"]), [])
        p_v2 = plan_evaluation(db, ctx, pid, commit_sha, _cfg(ref_id=snap_t1_v2["id"]), [])
        assert p_none["cache_key_sha256"] != p_v1["cache_key_sha256"]
        assert p_v1["cache_key_sha256"] != p_v2["cache_key_sha256"]

        # Binding T4 or T5 as reference_knowledge_snapshot_id MUST fail closed (INVALID_AUTHORITY_TIER)
        with pytest.raises(ServiceError) as e_t4:
            plan_evaluation(db, ctx, pid, commit_sha, _cfg(ref_id=snap_t4["id"]), [])
        assert e_t4.value.code == "INVALID_AUTHORITY_TIER"

        with pytest.raises(ServiceError) as e_t5:
            plan_evaluation(db, ctx, pid, commit_sha, _cfg(ref_id=snap_t5["id"]), [])
        assert e_t5.value.code == "INVALID_AUTHORITY_TIER"

        # Transitive egress interlock: dataset allows external LLM, but bound T4 runtime snapshot does NOT -> EGRESS_DENIED!
        with pytest.raises(ServiceError) as e_egress:
            plan_evaluation(
                db, ctx, pid, commit_sha, _cfg(ref_id=snap_t1_v1["id"], rt_id=snap_t4["id"], live=True), []
            )
        assert e_egress.value.status == 422
        assert "EGRESS_DENIED" in str(e_egress.value)


# ---------------------------------------------------------------------------
# 7. Project Lifecycle: Archive, Restore, Permanent Deletion, & Shared Preservation
# ---------------------------------------------------------------------------


def test_knowledge_project_lifecycle_archive_restore_and_deletion(kb_client):
    client, app, headers, ws_id, cp_root = kb_client
    proj_a = _create_project(client, headers, "proj-a", "Project Alpha")
    proj_b = _create_project(client, headers, "proj-b", "Project Beta")

    # Workspace-shared source & snapshot (MUST be preserved when Project A is deleted!)
    shared_src = client.post(
        "/api/v1/knowledge/sources",
        json={
            "name": "ws-shared-kb",
            "connector_kind": "LOCAL_FILE",
            "authority_tier": "T1",
            "config_json": {"file_boundary_kind": "CONTROL_PLANE_ROOT", "root_name": cp_root.parent.name, "relative_path": "."},
        },
        headers=headers,
    ).json()
    shared_snap = client.post(
        f"/api/v1/knowledge/sources/{shared_src['id']}/snapshots",
        json={},
        headers=headers,
    ).json()

    # Project-A exclusive source & snapshot (MUST be purged when Project A is deleted!)
    excl_src = client.post(
        "/api/v1/knowledge/sources",
        json={
            "project_id": proj_a["id"],
            "name": "proj-a-kb",
            "connector_kind": "LOCAL_FILE",
            "authority_tier": "T1",
            "config_json": {"file_boundary_kind": "CONTROL_PLANE_ROOT", "root_name": cp_root.parent.name, "relative_path": "."},
        },
        headers=headers,
    ).json()
    excl_snap = client.post(
        f"/api/v1/knowledge/sources/{excl_src['id']}/snapshots",
        json={},
        headers=headers,
    ).json()

    # Archive Project A -> knowledge source becomes read-only (409 PROJECT_ARCHIVED)
    arch = client.patch(
        f"/api/v1/projects/{proj_a['id']}",
        json={"version_no": proj_a["version_no"], "status": "ARCHIVED"},
        headers=headers,
    )
    assert arch.status_code == 200
    blocked_snap = client.post(
        f"/api/v1/knowledge/sources/{excl_src['id']}/snapshots",
        json={},
        headers=headers,
    )
    assert blocked_snap.status_code == 409
    assert blocked_snap.json()["error"]["code"] == "PROJECT_ARCHIVED"

    # Restore Project A -> capturing works again
    rest = client.patch(
        f"/api/v1/projects/{proj_a['id']}",
        json={"version_no": arch.json()["version_no"], "status": "ACTIVE"},
        headers=headers,
    )
    assert rest.status_code == 200
    ok_again = client.post(
        f"/api/v1/knowledge/sources/{excl_src['id']}/snapshots",
        json={},
        headers=headers,
    )
    assert ok_again.status_code == 201

    # Deletion preview via HTTP API includes knowledge counts, requires PROJECT_NAME strong confirmation, preserves workspace_knowledge_sources
    prev_res = client.get(
        f"/api/v1/projects/{proj_a['id']}/deletion-preview",
        headers=headers,
    )
    assert prev_res.status_code == 200, prev_res.text
    preview = prev_res.json()
    assert preview["can_delete"] is True
    assert preview["has_business_history"] is True
    assert preview["confirmation_mode"] == "PROJECT_NAME"
    assert preview["counts"]["knowledge_sources"] == 1
    assert preview["counts"]["knowledge_snapshots"] == 2
    assert preview["counts"]["knowledge_snapshot_items"] >= 2
    assert "workspace_knowledge_sources" in preview["preserved_shared_resources"]

    del_res = client.request(
        "DELETE",
        f"/api/v1/projects/{proj_a['id']}",
        json={
            "version_no": preview["version_no"],
            "confirmed": True,
            "confirm_project_name": proj_a["name"],
            "impact_digest": preview["impact_digest"],
        },
        headers=headers,
    )
    assert del_res.status_code == 200, del_res.text
    result = del_res.json()
    assert result["deleted"] is True
    assert result["deleted_counts"]["knowledge_sources"] == 1
    assert result["deleted_counts"]["knowledge_snapshots"] == 2

    # Verify Project A knowledge purged while workspace-shared source & snapshot and Project B remain intact
    remaining_sources = client.get("/api/v1/knowledge/sources", headers=headers).json()
    assert [s["id"] for s in remaining_sources] == [shared_src["id"]]
    remaining_snaps = client.get("/api/v1/knowledge/snapshots", headers=headers).json()
    assert [s["id"] for s in remaining_snaps] == [shared_snap["id"]]
    assert client.get(f"/api/v1/projects/{proj_b['id']}", headers=headers).status_code == 200
    assert excl_snap["id"] not in [s["id"] for s in remaining_snaps]


# ---------------------------------------------------------------------------
# 8. Populated SQLite 0011 -> 0012 migration & PostgreSQL offline DDL check
# ---------------------------------------------------------------------------


def test_populated_0011_to_0012_migration_and_pg_ddl(tmp_path: Path):
    db_path = tmp_path / "pop_0011.db"
    url = f"sqlite:///{db_path}"
    cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)

    command.upgrade(cfg, "0011")
    engine = create_db_engine(url)
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO workspaces (id, created_at, slug, name, jenkins_settings_json, model_settings_json) "
            "VALUES ('ws-1', '2026-12-16 00:00:00', 'default', 'Default', '{}', '{}')"
        )
    command.upgrade(cfg, "0012")
    command.downgrade(cfg, "0011")
    command.upgrade(cfg, "0012")
    engine.dispose()

    # PostgreSQL offline DDL compilation for 0011 -> 0012
    pg_cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    pg_cfg.set_main_option("sqlalchemy.url", "postgresql+psycopg://user:pass@localhost/aof")
    command.upgrade(pg_cfg, "0011:0012", sql=True)


# ---------------------------------------------------------------------------
# 9. Audit Regression Suite (F-01 through F-14)
# ---------------------------------------------------------------------------


def _seed_eval_pipeline(
    app, ws_id: str, pid: str, *, allow_external_llm: bool, stage_params: dict[str, Any], revision: int = 1
):
    from app.models import (
        EvalCase,
        PipelineBlueprint,
        PipelineRun,
        QualityGatePolicy,
        Workspace,
    )

    ds_id, ver_id, bp_id, pol_id, pr_id = new_id(), new_id(), new_id(), new_id(), new_id()
    commit_sha = "e" * 40
    with app.state.sessions() as db:
        ws = db.get(Workspace, ws_id)
        assert ws is not None
        ws.model_settings_json = {
            "default_profile_id": "cloud-llm",
            "profiles": [
                {
                    "id": "cloud-llm",
                    "name": "Cloud LLM",
                    "vendor": "openai",
                    "protocol": "openai_compatible",
                    "endpoint": "https://api.openai.com/v1",
                    "model": "gpt-4.1",
                    "is_local": False,
                }
            ],
        }
        db.add(
            EvalDataset(
                id=ds_id,
                workspace_id=ws_id,
                project_id=pid,
                name=f"ds-{ds_id[:6]}",
                sensitivity_level="PUBLIC",
                allow_external_llm=allow_external_llm,
            )
        )
        db.flush()
        db.add(
            EvalDatasetVersion(
                id=ver_id,
                workspace_id=ws_id,
                dataset_id=ds_id,
                version_tag="v1",
                content_sha256="b" * 64,
                case_count=1,
                critical_case_count=1,
            )
        )
        db.flush()
        db.add(
            EvalCase(
                workspace_id=ws_id,
                dataset_version_id=ver_id,
                case_key="c-1",
                category="qa",
                tags_json=[],
                is_critical=True,
                input_json={"question": "What is refund window?"},
                expected_output_json={"answer": "14 days"},
            )
        )
        stage_cfg = {"stages": [{"key": "eval", "enabled": True, "parameters": {"dataset_version_id": ver_id, **stage_params}}]}
        db.add(
            PipelineBlueprint(
                id=bp_id,
                workspace_id=ws_id,
                project_id=pid,
                revision=10 + revision,
                stage_config_json=stage_cfg,
                template_version="1.0",
                rendered_jenkinsfile="pipeline { agent any }",
                existing_jenkinsfile_mode="GENERATED",
            )
        )
        db.add(
            QualityGatePolicy(
                id=pol_id,
                workspace_id=ws_id,
                project_id=pid,
                revision=10 + revision,
                enabled=True,
                rules_json=[],
            )
        )
        db.flush()
        db.add(
            PipelineRun(
                id=pr_id,
                workspace_id=ws_id,
                project_id=pid,
                blueprint_id=bp_id,
                policy_id=pol_id,
                client_run_token=new_id(),
                branch="main",
                trigger_type="MANUAL",
                status="RUNNING",
                commit_sha=commit_sha,
                parameters_json={},
            )
        )
        db.commit()
    return ds_id, ver_id, bp_id, pol_id, pr_id, stage_cfg, commit_sha


def _minimal_report_bytes(
    *,
    pipeline_run_id: str,
    dataset_version_id: str,
    commit_sha: str,
    model_config_json: dict[str, Any] | None = None,
    eval_config_hash: str = "d" * 64,
) -> bytes:
    from app.domains.evaluations.datasets import digest as eval_digest

    case_input = {"question": "What is refund window?"}
    payload = {
        "schema_version": 1,
        "run": {
            "pipeline_run_id": pipeline_run_id,
            "dataset_version_id": dataset_version_id,
            "commit_sha": commit_sha,
            "prompt_version": None,
            "evaluator_type": "custom",
            "evaluator_version": "1.0",
            "eval_config_hash": eval_config_hash,
            "model_config_json": model_config_json or {},
            "env_fingerprint_json": None,
            "trial_index": 1,
            "total_trials": 1,
            "metrics_json": {"ExactMatch": "1.000000"},
            "p50_latency_ms": None,
            "p95_latency_ms": None,
            "prompt_tokens": None,
            "completion_tokens": None,
            "estimated_cost_usd": None,
            "status": "COMPLETED",
            "failure_reason": None,
        },
        "cases": [
            {
                "case_key": "c-1",
                "input_hash": eval_digest(case_input),
                "status": "PASS",
                "actual_output_artifact_id": None,
                "metric_scores_json": {"ExactMatch": "1.000000"},
                "actual_tools_json": None,
                "latency_ms": None,
                "tokens": None,
                "cost_usd": None,
                "failure_reason": None,
                "evidence_json": {},
            }
        ],
    }
    return json.dumps(payload).encode("utf-8")


def test_f01_f02_f03_f04_ingestion_egress_digest_compat_integrity_and_provenance(kb_client):
    from app.adapters.protocols import EvalBinding
    from app.core.redaction import Redactor
    from app.domains.evaluations.runs import import_report, materialize_cached_run
    from app.models import PipelineRun

    client, app, headers, ws_id, cp_root = kb_client
    proj = _create_project(client, headers, "audit-eval-proj", "Audit Eval Proj")
    pid = proj["id"]

    # Create T1 source (allow_external_llm=False) and capture snapshot
    t1_src = client.post(
        "/api/v1/knowledge/sources",
        json={
            "project_id": pid,
            "name": "restricted-t1",
            "connector_kind": "LOCAL_FILE",
            "authority_tier": "T1",
            "allow_external_llm": False,
            "config_json": {
                "file_boundary_kind": "CONTROL_PLANE_ROOT",
                "root_name": cp_root.parent.name,
                "relative_path": ".",
            },
        },
        headers=headers,
    ).json()
    t1_snap = client.post(f"/api/v1/knowledge/sources/{t1_src['id']}/snapshots", json={}, headers=headers).json()

    # F-01: Ingestion rejects external LLM when bound snapshot has allow_external_llm=False (even if dataset allows it)
    _ds1, ver1, _bp1, _pol1, pr1, cfg1, sha1 = _seed_eval_pipeline(
        app,
        ws_id,
        pid,
        allow_external_llm=True,
        stage_params={
            "allow_cache": False,
            "evaluator_type": "custom",
            "eval_config_hash": "d" * 64,
            "reference_knowledge_snapshot_id": t1_snap["id"],
            "retrieval_config_sha256": t1_snap["retrieval_config_sha256"],
        },
    )
    ctx = AccessContext(Principal("admin", "admin"), ws_id, "admin", "corr-f01")
    with app.state.sessions() as db:
        stage1 = cfg1["stages"][0]["parameters"]
        raw_ext = _minimal_report_bytes(
            pipeline_run_id=pr1,
            dataset_version_id=ver1,
            commit_sha=sha1,
            model_config_json={"mode": "live", "judge_profile_id": "cloud-llm"},
        )
        failed_run = import_report(
            db,
            ctx,
            raw_ext,
            EvalBinding(pr1, ver1, 1),
            Redactor([]),
            scheduled=True,
            stage=stage1,
        )
        assert failed_run.status == "ERROR"
        assert failed_run.failure_reason == "EGRESS_DENIED"
        db.commit()

    # F-04: Knowledge provenance persists unconditionally even when allow_cache=False
    _ds2, ver2, _bp2, _pol2, pr2, cfg2, sha2 = _seed_eval_pipeline(
        app,
        ws_id,
        pid,
        allow_external_llm=True,
        revision=2,
        stage_params={
            "allow_cache": False,
            "evaluator_type": "custom",
            "eval_config_hash": "d" * 64,
            "reference_knowledge_snapshot_id": t1_snap["id"],
            "retrieval_config_sha256": t1_snap["retrieval_config_sha256"],
        },
    )
    with app.state.sessions() as db:
        ok_run = import_report(
            db,
            ctx,
            _minimal_report_bytes(pipeline_run_id=pr2, dataset_version_id=ver2, commit_sha=sha2),
            EvalBinding(pr2, ver2, 1),
            Redactor([]),
            scheduled=True,
            stage=cfg2["stages"][0]["parameters"],
        )
        assert ok_run.status == "COMPLETED"
        assert ok_run.reference_knowledge_snapshot_id == t1_snap["id"]
        assert ok_run.retrieval_config_sha256 == t1_snap["retrieval_config_sha256"]
        db.commit()

    # F-02: Non-knowledge EvalRun preserves legacy v2 evidence_digest and materializes cache HIT cleanly
    _ds3, ver3, bp3, pol3, pr3, cfg3, sha3 = _seed_eval_pipeline(
        app,
        ws_id,
        pid,
        allow_external_llm=True,
        revision=3,
        stage_params={
            "allow_cache": True,
            "evaluator_type": "custom",
            "eval_config_hash": "d" * 64,
        },
    )
    with app.state.sessions() as db:
        plan3 = plan_evaluation(db, ctx, pid, sha3, cfg3, [])
        assert plan3["cache_decision"] == "MISS"
        pr3_row = db.get(PipelineRun, pr3)
        assert pr3_row is not None
        pr3_row.eval_plan_json = plan3
        db.flush()
        src_run = import_report(
            db,
            ctx,
            _minimal_report_bytes(pipeline_run_id=pr3, dataset_version_id=ver3, commit_sha=sha3),
            EvalBinding(pr3, ver3, 1),
            Redactor([]),
            scheduled=True,
            stage=cfg3["stages"][0]["parameters"],
            eval_plan=plan3,
        )
        assert src_run.verified_evidence_sha256 is not None
        assert src_run.reference_knowledge_snapshot_id is None
        db.commit()

        # Plan second run -> cache HIT and materialize
        pr3b = new_id()
        db.flush()
        db.add(
            PipelineRun(
                id=pr3b,
                workspace_id=ws_id,
                project_id=pid,
                blueprint_id=bp3,
                policy_id=pol3,
                client_run_token=new_id(),
                branch="main",
                trigger_type="MANUAL",
                status="RUNNING",
                commit_sha=sha3,
                parameters_json={},
            )
        )
        db.flush()
        plan3b = plan_evaluation(db, ctx, pid, sha3, cfg3, [])
        assert plan3b["cache_decision"] == "HIT"
        pr3b_row = db.get(PipelineRun, pr3b)
        assert pr3b_row is not None
        pr3b_row.eval_plan_json = plan3b
        db.flush()
        cached_row = materialize_cached_run(db, ctx, pr3b, plan3b)
        assert cached_row.status == "COMPLETED"
        assert cached_row.integrity_status == "VERIFIED"
        assert cached_row.cache_source_eval_run_id == src_run.id
        db.commit()

    # F-03: Tampering a persisted KnowledgeSnapshotItem content fails integrity check on plan & conflict check
    with app.state.sessions() as db:
        item = db.scalars(
            select(KnowledgeSnapshotItem).where(KnowledgeSnapshotItem.snapshot_id == t1_snap["id"])
        ).first()
        assert item is not None
        item.content_text = "TAMPERED KNOWLEDGE TEXT"
        db.commit()

        with pytest.raises(ServiceError) as exc_tamper:
            plan_evaluation(db, ctx, pid, sha1, cfg1, [])
        assert exc_tamper.value.status == 409
        assert exc_tamper.value.code == "KNOWLEDGE_SNAPSHOT_INTEGRITY_FAILED"

    # Also verify tampered snapshot rejected on HTTP authority conflict endpoint
    tamper_http = client.post(
        "/api/v1/knowledge/authority-conflicts/check",
        json={"reference_snapshot_id": t1_snap["id"], "comparison_snapshot_id": t1_snap["id"]},
        headers=headers,
    )
    assert tamper_http.status_code in (409, 422)


def test_f05_blueprint_generator_accepts_and_validates_knowledge_stage_params(kb_client):
    from app.adapters.generator import DeclarativeJenkinsfileGenerator, JenkinsBlueprintSpec, TEMPLATE_VERSION

    client, _app, headers, ws_id, cp_root = kb_client
    proj = _create_project(client, headers, "bp-kb-proj", "Blueprint KB Proj")
    pid = proj["id"]

    src = client.post(
        "/api/v1/knowledge/sources",
        json={
            "project_id": pid,
            "name": "bp-t1",
            "connector_kind": "LOCAL_FILE",
            "authority_tier": "T1",
            "config_json": {
                "file_boundary_kind": "CONTROL_PLANE_ROOT",
                "root_name": cp_root.parent.name,
                "relative_path": ".",
            },
        },
        headers=headers,
    ).json()
    snap = client.post(f"/api/v1/knowledge/sources/{src['id']}/snapshots", json={}, headers=headers).json()

    gen = DeclarativeJenkinsfileGenerator()
    ctx = AccessContext(Principal("admin", "admin"), ws_id, "admin", "corr-f05")
    base_stack = {"languages": ["Python"], "frameworks": [], "package_managers": ["pip"], "test_runners": ["pytest"]}

    # Valid UUID + 64-hex retrieval_config_sha256 accepted by real blueprint generator
    good_spec = JenkinsBlueprintSpec(
        stages=(
            {"key": "checkout", "enabled": True, "parameters": {}},
            {
                "key": "eval",
                "enabled": True,
                "parameters": {
                    "script": "python run_eval.py",
                    "reference_knowledge_snapshot_id": snap["id"],
                    "retrieval_config_sha256": snap["retrieval_config_sha256"],
                },
            },
        ),
        jenkinsfile_mode="GENERATED",
        template_revision=TEMPLATE_VERSION,
        repository_url="https://github.com/example/bp-kb-proj.git",
        stack=base_stack,
        commit_sha="a" * 40,
        existing_jenkinsfile=None,
    )
    rendered = gen.render(ctx, good_spec)
    assert rendered.text

    # Malformed 8-char retrieval_config_sha256 rejected
    bad_spec = JenkinsBlueprintSpec(
        stages=(
            {"key": "checkout", "enabled": True, "parameters": {}},
            {
                "key": "eval",
                "enabled": True,
                "parameters": {
                    "script": "python run_eval.py",
                    "reference_knowledge_snapshot_id": snap["id"],
                    "retrieval_config_sha256": "deadbeef",
                },
            },
        ),
        jenkinsfile_mode="GENERATED",
        template_revision=TEMPLATE_VERSION,
        repository_url="https://github.com/example/bp-kb-proj.git",
        stack=base_stack,
        commit_sha="a" * 40,
        existing_jenkinsfile=None,
    )
    with pytest.raises(ServiceError) as exc_bad:
        gen.render(ctx, bad_spec)
    assert exc_bad.value.status == 422


def test_f06_f07_f08_f11_rbac_redaction_url_hardening_and_fail_closed_caps(kb_client):
    from app.models import WorkspaceMembership

    client, app, headers, ws_id, _cp_root = kb_client
    server, base_url = _start_http_server(_KnowledgeHttpHandler)
    try:
        cred_id = _create_cred(client, headers, "http-f06", "knowledge_http", _KnowledgeHttpHandler.expected_token)
        # F-07: Embedded credentials in base_url rejected at schema validation
        emb = client.post(
            "/api/v1/knowledge/sources",
            json={
                "name": "embedded-cred-url",
                "connector_kind": "HTTP_API",
                "authority_tier": "T2",
                "config_json": {
                    "base_url": "http://user:supersecret@127.0.0.1:9999",
                    "allow_local_or_private_network": True,
                    "allowed_paths": ["/items"],
                    "default_path": "/items",
                },
            },
            headers=headers,
        )
        assert emb.status_code == 422

        # F-08: Milvus non-root path prefix rejected
        milvus_bad = client.post(
            "/api/v1/knowledge/sources",
            json={
                "name": "milvus-bad-path",
                "connector_kind": "MILVUS_REST",
                "authority_tier": "T4",
                "config_json": {
                    "base_url": f"{base_url}/tenant-prefix",
                    "allow_local_or_private_network": True,
                    "collection_name": "faq",
                },
            },
            headers=headers,
        )
        assert milvus_bad.status_code == 422

        # Create admin-owned credential-bearing HTTP source with explicit empty capabilities -> F-11 fail-closed
        empty_cap_src = client.post(
            "/api/v1/knowledge/sources",
            json={
                "name": "http-empty-caps",
                "connector_kind": "HTTP_API",
                "authority_tier": "T2",
                "credential_id": cred_id,
                "enabled_capabilities": [],
                "config_json": {
                    "base_url": base_url,
                    "allow_local_or_private_network": True,
                    "allowed_paths": ["/items"],
                    "default_path": "/items",
                    "item_by_id_path_template": "/items/{id}",
                    "auth_scheme": "bearer",
                },
            },
            headers=headers,
        )
        assert empty_cap_src.status_code == 201, empty_cap_src.text
        ec_id = empty_cap_src.json()["id"]
        assert empty_cap_src.json()["effective_capabilities"] == []
        denied_cap = client.post(f"/api/v1/knowledge/sources/{ec_id}/test-connection", headers=headers)
        assert denied_cap.status_code == 422
        assert denied_cap.json()["error"]["code"] == "UNSUPPORTED_KNOWLEDGE_OPERATION"

        # Normal HTTP source for F-08 path traversal, F-11 reserved filter param, F-06 operator RBAC
        ok_src = client.post(
            "/api/v1/knowledge/sources",
            json={
                "name": "http-hardened",
                "connector_kind": "HTTP_API",
                "authority_tier": "T2",
                "credential_id": cred_id,
                "config_json": {
                    "base_url": base_url,
                    "allow_local_or_private_network": True,
                    "allowed_paths": ["/items"],
                    "default_path": "/items",
                    "item_by_id_path_template": "/items/{id}",
                    "auth_scheme": "bearer",
                },
            },
            headers=headers,
        ).json()

        # F-08: item_ids traversal rejected
        trav = client.post(
            f"/api/v1/knowledge/sources/{ok_src['id']}/snapshots",
            json={"item_ids": ["../admin"]},
            headers=headers,
        )
        assert trav.status_code == 422
        assert trav.json()["error"]["code"] == "INVALID_ITEM_ID"

        # F-11: Reserved HTTP query param overwrite in filters rejected
        res_flt = client.post(
            f"/api/v1/knowledge/sources/{ok_src['id']}/snapshots",
            json={"filters": {"limit": "99999"}},
            headers=headers,
        )
        assert res_flt.status_code == 422
        assert res_flt.json()["error"]["code"] == "DISALLOWED_FILTER_PARAM"

        # F-06: Downgrade caller to operator -> blocked from creating/redirecting credential-bearing source
        with app.state.sessions.begin() as db:
            membership = db.scalars(
                select(WorkspaceMembership).where(
                    WorkspaceMembership.workspace_id == ws_id,
                    WorkspaceMembership.role == "admin",
                )
            ).one()
            membership.role = "operator"
            mid = membership.id
        try:
            op_create = client.post(
                "/api/v1/knowledge/sources",
                json={
                    "name": "op-cred-src",
                    "connector_kind": "HTTP_API",
                    "authority_tier": "T2",
                    "credential_id": cred_id,
                    "config_json": {
                        "base_url": base_url,
                        "allow_local_or_private_network": True,
                        "allowed_paths": ["/items"],
                        "default_path": "/items",
                    },
                },
                headers=headers,
            )
            assert op_create.status_code == 403

            op_patch = client.patch(
                f"/api/v1/knowledge/sources/{ok_src['id']}",
                json={
                    "version_no": ok_src["version_no"],
                    "config_json": {**ok_src["config_json"], "base_url": "http://127.0.0.1:1"},
                },
                headers=headers,
            )
            assert op_patch.status_code == 403
        finally:
            with app.state.sessions.begin() as db:
                membership = db.get(WorkspaceMembership, mid)
                assert membership is not None
                membership.role = "admin"

        # F-07: Workspace-wide compound credential fragment (MySQL JSON password) scrubbed from snapshots
        _create_cred(
            client,
            headers,
            "mysql-compound",
            "knowledge_mysql",
            json.dumps({"username": "ro_u", "password": "MySqlSecretPassword#42"}),
        )
        # Inject secret fragment into HTTP mock doc temporarily and capture
        orig_docs = list(_KnowledgeHttpHandler.docs)
        try:
            _KnowledgeHttpHandler.docs = [
                {
                    "id": "MySqlSecretPassword#42",
                    "title": "Secret Leak Test",
                    "content": "Leaked MySqlSecretPassword#42 in content",
                }
            ]
            snap_r = client.post(
                f"/api/v1/knowledge/sources/{ok_src['id']}/snapshots",
                json={},
                headers=headers,
            )
            assert snap_r.status_code == 201
            dumped = json.dumps(snap_r.json())
            assert "MySqlSecretPassword#42" not in dumped
        finally:
            _KnowledgeHttpHandler.docs = orig_docs
    finally:
        server.shutdown()


def test_f09_f10_f12_f13_f14_isolation_stale_version_scrub_and_conflicts(kb_client, tmp_path: Path):
    from app.adapters.knowledge.local_files import LocalFileKnowledgeConnector

    client, app, headers, ws_id, cp_root = kb_client

    # F-09: Workspace B cannot read Workspace A's files under CONTROL_PLANE_ROOT
    cp_base = cp_root.parent
    local_conn = LocalFileKnowledgeConnector((cp_base,), shared_control_plane_roots=())
    ctx_b = AccessContext(Principal("u2", "admin"), "workspace-other", "admin", "corr-ws-b")
    with pytest.raises(ServiceError) as exc_ws:
        local_conn.read_snapshot(
            ctx_b,
            {"file_boundary_kind": "CONTROL_PLANE_ROOT", "root_name": cp_base.name, "relative_path": "."},
            None,
            {},
            KnowledgeReadBudget(),
        )
    assert exc_ws.value.status == 404
    assert exc_ws.value.code == "KNOWLEDGE_ROOT_NOT_FOUND"

    # F-10: Oversized file strictly capped by max_item_bytes without reading full file
    (cp_root / "big_f10.md").write_text("Z" * 200_000, encoding="utf-8")
    ctx_a = AccessContext(Principal("u1", "admin"), ws_id, "admin", "corr-f10")
    res_a = local_conn.read_snapshot(
        ctx_a,
        {"file_boundary_kind": "CONTROL_PLANE_ROOT", "root_name": cp_base.name, "relative_path": "."},
        None,
        {"item_ids": ["big_f10.md"]},
        KnowledgeReadBudget(max_items=5, max_bytes=16_384, max_item_bytes=1024),
    )
    assert len(res_a.items) == 1
    assert len(res_a.items[0].content_text.encode("utf-8")) <= 1024
    assert res_a.truncated is True

    # F-12: Mid-flight source config mutation during capture returns 409 STALE_VERSION
    src = client.post(
        "/api/v1/knowledge/sources",
        json={
            "name": "stale-test-src",
            "connector_kind": "LOCAL_FILE",
            "authority_tier": "T1",
            "config_json": {
                "file_boundary_kind": "CONTROL_PLANE_ROOT",
                "root_name": cp_base.name,
                "relative_path": ".",
            },
        },
        headers=headers,
    ).json()

    orig_read = app.state.knowledge_connectors["LOCAL_FILE"].read_snapshot

    def _racy_read(*args, **kwargs):
        # Simulate concurrent admin modifying source version_no while external I/O is in flight
        patch_r = client.patch(
            f"/api/v1/knowledge/sources/{src['id']}",
            json={"version_no": src["version_no"], "allow_external_llm": True},
            headers=headers,
        )
        assert patch_r.status_code == 200
        return orig_read(*args, **kwargs)

    app.state.knowledge_connectors["LOCAL_FILE"].read_snapshot = _racy_read
    try:
        stale_r = client.post(
            f"/api/v1/knowledge/sources/{src['id']}/snapshots",
            json={},
            headers=headers,
        )
        assert stale_r.status_code == 409
        assert stale_r.json()["error"]["code"] == "STALE_VERSION"
    finally:
        app.state.knowledge_connectors["LOCAL_FILE"].read_snapshot = orig_read

    # F-13: Verify DevelopmentHostCommand.result_json is scrubbed on consumption
    host_dir = tmp_path / "host_f13"
    host_dir.mkdir()
    (host_dir / "secret_doc.md").write_text("CONFIDENTIAL_HOST_PAYLOAD_F13", encoding="utf-8")
    host_id, root_id = new_id(), new_id()
    with app.state.sessions() as db:
        db.add(
            DevelopmentHost(
                id=host_id,
                workspace_id=ws_id,
                name="win-f13",
                os_family="WINDOWS",
                status="ONLINE",
                host_fingerprint="f" * 64,
                last_seen_at=utcnow(),
            )
        )
        db.flush()
        db.add(
            AuthorizedRoot(
                id=root_id,
                workspace_id=ws_id,
                host_id=host_id,
                opaque_root_key="f13-root",
                display_label="F13 Root",
            )
        )
        db.commit()

    stop_flag = threading.Event()

    def _worker():
        while not stop_flag.is_set():
            with app.state.sessions() as db:
                cmd = db.scalar(
                    select(DevelopmentHostCommand).where(
                        DevelopmentHostCommand.host_id == host_id,
                        DevelopmentHostCommand.status == "PENDING",
                    )
                )
                if cmd is not None:
                    p = cmd.payload_json
                    cmd.result_json = read_knowledge_files(
                        host_dir,
                        p["opaque_root_key"],
                        relative_path=p.get("relative_path", "."),
                        allowed_extensions=p.get("allowed_extensions", [".md"]),
                        max_depth=p.get("max_depth", 3),
                        max_items=p.get("max_items", 50),
                        max_bytes=p.get("max_bytes", 512 * 1024),
                        max_item_bytes=p.get("max_item_bytes", 32 * 1024),
                        test_only=bool(p.get("test_only", False)),
                    )
                    cmd.status = "SUCCEEDED"
                    cmd.finished_at = utcnow()
                    db.commit()
            stop_flag.wait(0.05)

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    try:
        hc_src = client.post(
            "/api/v1/knowledge/sources",
            json={
                "name": "f13-host-src",
                "connector_kind": "LOCAL_FILE",
                "authority_tier": "T1",
                "config_json": {
                    "file_boundary_kind": "HOST_COMPANION_ROOT",
                    "host_id": host_id,
                    "authorized_root_id": root_id,
                    "relative_path": ".",
                },
            },
            headers=headers,
        ).json()
        snap_hc = client.post(f"/api/v1/knowledge/sources/{hc_src['id']}/snapshots", json={}, headers=headers)
        assert snap_hc.status_code == 201
        with app.state.sessions() as db:
            cmds = list(
                db.scalars(select(DevelopmentHostCommand).where(DevelopmentHostCommand.host_id == host_id))
            )
            assert len(cmds) >= 1
            for c in cmds:
                assert c.result_json == {"mode": "knowledge_read", "consumed": True}
                assert "CONFIDENTIAL_HOST_PAYLOAD_F13" not in json.dumps(c.result_json)
    finally:
        stop_flag.set()
        t.join(timeout=2)

    # F-14: End-to-end HTTP authority conflict check (T1 vs T4, order-independent T2 vs T1, duplicate IDs, Milvus item_ids+filters)
    milvus_srv, milvus_url = _start_http_server(_MilvusRestHandler)
    http_srv, http_url = _start_http_server(_KnowledgeHttpHandler)
    orig_docs = list(_KnowledgeHttpHandler.docs)
    try:
        _KnowledgeHttpHandler.docs = [
            {"id": "c1", "title": "Refund Policy", "content": "Refunds allowed within 14 days."},
        ]
        h_cred = _create_cred(client, headers, "http-f14", "knowledge_http", _KnowledgeHttpHandler.expected_token)
        m_cred = _create_cred(client, headers, "milvus-f14", "knowledge_milvus", _MilvusRestHandler.expected_token)

        t1_http = client.post(
            "/api/v1/knowledge/sources",
            json={
                "name": "t1-http-f14",
                "connector_kind": "HTTP_API",
                "authority_tier": "T1",
                "credential_id": h_cred,
                "config_json": {
                    "base_url": http_url,
                    "allow_local_or_private_network": True,
                    "allowed_paths": ["/items"],
                    "default_path": "/items",
                    "auth_scheme": "bearer",
                },
            },
            headers=headers,
        ).json()
        t2_http = client.post(
            "/api/v1/knowledge/sources",
            json={
                "name": "t2-http-f14",
                "connector_kind": "HTTP_API",
                "authority_tier": "T2",
                "credential_id": h_cred,
                "config_json": {
                    "base_url": http_url,
                    "allow_local_or_private_network": True,
                    "allowed_paths": ["/items"],
                    "default_path": "/items",
                    "auth_scheme": "bearer",
                },
            },
            headers=headers,
        ).json()
        t4_milvus = client.post(
            "/api/v1/knowledge/sources",
            json={
                "name": "t4-milvus-f14",
                "connector_kind": "MILVUS_REST",
                "authority_tier": "T4",
                "credential_id": m_cred,
                "config_json": {
                    "base_url": milvus_url,
                    "allow_local_or_private_network": True,
                    "collection_name": "faq_chunks",
                    "id_field": "id",
                    "title_field": "title",
                    "content_field": "text",
                    "allowed_filter_fields": ["category"],
                },
            },
            headers=headers,
        ).json()

        # F-11: Milvus item_ids + filters rejected
        combo = client.post(
            f"/api/v1/knowledge/sources/{t4_milvus['id']}/snapshots",
            json={"item_ids": ["c1"], "filters": {"category": "billing"}},
            headers=headers,
        )
        assert combo.status_code == 422
        assert combo.json()["error"]["code"] == "UNSUPPORTED_RETRIEVAL_COMBINATION"

        s_t1 = client.post(f"/api/v1/knowledge/sources/{t1_http['id']}/snapshots", json={}, headers=headers).json()
        _KnowledgeHttpHandler.docs = [
            {"id": "c1", "title": "Refund Policy", "content": "Refunds allowed within 30 days (T2 differs)."},
        ]
        s_t2 = client.post(f"/api/v1/knowledge/sources/{t2_http['id']}/snapshots", json={}, headers=headers).json()
        s_t4 = client.post(f"/api/v1/knowledge/sources/{t4_milvus['id']}/snapshots", json={}, headers=headers).json()

        # Real HTTP T1 vs T4 conflict check (no ORM mutation!)
        c_t1_t4 = client.post(
            "/api/v1/knowledge/authority-conflicts/check",
            json={"reference_snapshot_id": s_t1["id"], "comparison_snapshot_id": s_t4["id"]},
            headers=headers,
        )
        assert c_t1_t4.status_code == 200, c_t1_t4.text
        rep = c_t1_t4.json()
        assert rep["authoritative_winner"] == "REFERENCE"
        assert rep["has_blocking_conflict"] is True
        assert "AUTHORITY_CONFLICT_RUNTIME_DIVERGES" in {f["code"] for f in rep["findings"]}

        # F-14: Order-independent T2 ref vs T1 cmp -> UNRESOLVED_CONFLICT
        c_t2_t1 = client.post(
            "/api/v1/knowledge/authority-conflicts/check",
            json={"reference_snapshot_id": s_t2["id"], "comparison_snapshot_id": s_t1["id"]},
            headers=headers,
        )
        assert c_t2_t1.status_code == 200, c_t2_t1.text
        rep2 = c_t2_t1.json()
        assert rep2["authoritative_winner"] == "UNRESOLVED_CONFLICT"
        assert rep2["has_blocking_conflict"] is True
    finally:
        _KnowledgeHttpHandler.docs = orig_docs
        milvus_srv.shutdown()
        http_srv.shutdown()


# ---------------------------------------------------------------------------
# 10. Re-Review Closure Regressions (F-03, F-01/F-04, F-07, F-10, F-11, F-13, N-01)
# ---------------------------------------------------------------------------


def test_rereview_f03_t1_to_t2_authority_drift_blocks_cache_and_integrity(kb_client):
    """F-03: Changing persisted snapshot authority_tier from T1 to T2 MUST fail integrity & cache reuse."""
    from app.adapters.protocols import EvalBinding
    from app.core.redaction import Redactor
    from app.domains.evaluations.runs import import_report, materialize_cached_run
    from app.models import PipelineRun

    client, app, headers, ws_id, cp_root = kb_client
    proj = _create_project(client, headers, "f03-drift-proj", "F03 Drift Proj")
    pid = proj["id"]

    t1_src = client.post(
        "/api/v1/knowledge/sources",
        json={
            "project_id": pid,
            "name": "f03-t1-src",
            "connector_kind": "LOCAL_FILE",
            "authority_tier": "T1",
            "allow_external_llm": True,
            "config_json": {
                "file_boundary_kind": "CONTROL_PLANE_ROOT",
                "root_name": cp_root.parent.name,
                "relative_path": ".",
            },
        },
        headers=headers,
    ).json()
    t1_snap = client.post(f"/api/v1/knowledge/sources/{t1_src['id']}/snapshots", json={}, headers=headers).json()

    _ds, ver, bp, pol, pr1, cfg, sha = _seed_eval_pipeline(
        app,
        ws_id,
        pid,
        allow_external_llm=True,
        revision=1,
        stage_params={
            "allow_cache": True,
            "evaluator_type": "custom",
            "eval_config_hash": "d" * 64,
            "reference_knowledge_snapshot_id": t1_snap["id"],
            "retrieval_config_sha256": t1_snap["retrieval_config_sha256"],
        },
    )
    ctx = AccessContext(Principal("admin", "admin"), ws_id, "admin", "corr-f03")
    with app.state.sessions() as db:
        plan1 = plan_evaluation(db, ctx, pid, sha, cfg, [])
        assert plan1["cache_decision"] == "MISS"
        assert plan1["reference_knowledge_authority_tier"] == "T1"
        pr1_row = db.get(PipelineRun, pr1)
        assert pr1_row is not None
        pr1_row.eval_plan_json = plan1
        db.flush()
        src_run = import_report(
            db,
            ctx,
            _minimal_report_bytes(pipeline_run_id=pr1, dataset_version_id=ver, commit_sha=sha),
            EvalBinding(pr1, ver, 1),
            Redactor([]),
            scheduled=True,
            stage=cfg["stages"][0]["parameters"],
            eval_plan=plan1,
        )
        assert src_run.status == "COMPLETED"
        assert src_run.verified_evidence_sha256 is not None
        db.commit()

        # Plan second run -> cache HIT
        pr2 = new_id()
        db.add(
            PipelineRun(
                id=pr2,
                workspace_id=ws_id,
                project_id=pid,
                blueprint_id=bp,
                policy_id=pol,
                client_run_token=new_id(),
                branch="main",
                trigger_type="MANUAL",
                status="RUNNING",
                commit_sha=sha,
                parameters_json={},
            )
        )
        db.flush()
        plan2 = plan_evaluation(db, ctx, pid, sha, cfg, [])
        assert plan2["cache_decision"] == "HIT"
        pr2_row = db.get(PipelineRun, pr2)
        assert pr2_row is not None
        pr2_row.eval_plan_json = plan2
        db.commit()

        # Mutate snapshot authority_tier T1 -> T2 BEFORE materialization (badges remain identical!)
        snap_row = db.get(KnowledgeSnapshot, t1_snap["id"])
        assert snap_row is not None
        snap_row.authority_tier = "T2"
        db.commit()

        # Materialization MUST fail closed with CACHE_SOURCE_INVALID (never COMPLETED / VERIFIED!)
        mat = materialize_cached_run(db, ctx, pr2, plan2)
        assert mat.status == "ERROR"
        assert mat.failure_reason == "CACHE_SOURCE_INVALID"
        assert mat.integrity_status == "FAILED"

        # And direct planning MUST raise 409 KNOWLEDGE_SNAPSHOT_INTEGRITY_FAILED
        with pytest.raises(ServiceError) as exc:
            plan_evaluation(db, ctx, pid, sha, cfg, [])
        assert exc.value.status == 409
        assert exc.value.code == "KNOWLEDGE_SNAPSHOT_INTEGRITY_FAILED"


def test_rereview_f01_f04_manual_and_failed_eval_preserve_egress_and_provenance(kb_client):
    """F-01/F-04: Manual /eval-runs/import and failed scheduled runs enforce Blueprint knowledge egress & provenance."""
    from app.adapters.protocols import EvalBinding
    from app.core.redaction import Redactor
    from app.domains.evaluations.runs import import_report

    client, app, headers, ws_id, cp_root = kb_client
    proj = _create_project(client, headers, "f01-f04-proj", "F01 F04 Proj")
    pid = proj["id"]

    t1_src = client.post(
        "/api/v1/knowledge/sources",
        json={
            "project_id": pid,
            "name": "f01-restricted",
            "connector_kind": "LOCAL_FILE",
            "authority_tier": "T1",
            "allow_external_llm": False,
            "config_json": {
                "file_boundary_kind": "CONTROL_PLANE_ROOT",
                "root_name": cp_root.parent.name,
                "relative_path": ".",
            },
        },
        headers=headers,
    ).json()
    t1_snap = client.post(f"/api/v1/knowledge/sources/{t1_src['id']}/snapshots", json={}, headers=headers).json()

    # Manual import against Blueprint-bound restricted knowledge snapshot
    _ds1, ver1, _bp1, _pol1, pr1, _cfg1, sha1 = _seed_eval_pipeline(
        app,
        ws_id,
        pid,
        allow_external_llm=True,
        revision=1,
        stage_params={
            "allow_cache": False,
            "reference_knowledge_snapshot_id": t1_snap["id"],
            "retrieval_config_sha256": t1_snap["retrieval_config_sha256"],
        },
    )
    # 1) Manual import using external cloud LLM MUST be rejected with 422 EGRESS_DENIED
    ext_report = _minimal_report_bytes(
        pipeline_run_id=pr1,
        dataset_version_id=ver1,
        commit_sha=sha1,
        model_config_json={"mode": "live", "judge_profile_id": "cloud-llm"},
    )
    manual_denied = client.post(
        "/api/v1/eval-runs/import",
        content=ext_report,
        headers={**headers, "Content-Type": "application/json"},
    )
    assert manual_denied.status_code == 422
    assert "EGRESS_DENIED" in manual_denied.text

    # 2) Manual import offline MUST succeed AND persist Blueprint knowledge snapshot provenance
    _ds2, ver2, _bp2, _pol2, pr2, _cfg2, sha2 = _seed_eval_pipeline(
        app,
        ws_id,
        pid,
        allow_external_llm=True,
        revision=2,
        stage_params={
            "allow_cache": False,
            "reference_knowledge_snapshot_id": t1_snap["id"],
            "retrieval_config_sha256": t1_snap["retrieval_config_sha256"],
        },
    )
    ok_report = _minimal_report_bytes(pipeline_run_id=pr2, dataset_version_id=ver2, commit_sha=sha2)
    manual_ok = client.post(
        "/api/v1/eval-runs/import",
        content=ok_report,
        headers={**headers, "Content-Type": "application/json"},
    )
    assert manual_ok.status_code == 201, manual_ok.text
    body = manual_ok.json()
    assert body["reference_knowledge_snapshot_id"] == t1_snap["id"]
    assert body["retrieval_config_sha256"] == t1_snap["retrieval_config_sha256"]

    # 3) Failed scheduled evaluation (evaluator_failed=True) MUST preserve validated knowledge provenance
    _ds3, ver3, _bp3, _pol3, pr3, cfg3, _sha3 = _seed_eval_pipeline(
        app,
        ws_id,
        pid,
        allow_external_llm=True,
        revision=3,
        stage_params={
            "allow_cache": False,
            "reference_knowledge_snapshot_id": t1_snap["id"],
            "retrieval_config_sha256": t1_snap["retrieval_config_sha256"],
        },
    )
    ctx = AccessContext(Principal("admin", "admin"), ws_id, "admin", "corr-f04-fail")
    with app.state.sessions() as db:
        err_run = import_report(
            db,
            ctx,
            b"",
            EvalBinding(pr3, ver3, 1),
            Redactor([]),
            scheduled=True,
            stage=cfg3["stages"][0]["parameters"],
            evaluator_failed=True,
        )
        assert err_run.status == "ERROR"
        assert err_run.reference_knowledge_snapshot_id == t1_snap["id"]
        assert err_run.retrieval_config_sha256 == t1_snap["retrieval_config_sha256"]
        db.commit()


def test_knowledge_metadata_cap_and_secret_redaction_on_snapshot(kb_client):
    """Metadata cap never exceeds MAX_METADATA_BYTES and snapshot provenance/config scrub workspace secrets."""
    from app.core.redaction import Redactor
    from app.domains.knowledge import MAX_METADATA_BYTES, _bound_metadata

    client, _app, headers, _ws_id, cp_root = kb_client

    big_meta = {f"k{i:03d}": "x" * 100 for i in range(60)}
    bounded, final_len, was_trunc = _bound_metadata(big_meta, Redactor([]))
    assert was_trunc is True
    assert bounded.get("_metadata_truncated") is True
    actual_bytes = len(json.dumps(bounded, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    assert actual_bytes == final_len <= MAX_METADATA_BYTES

    secret_tok = "WorkspaceSecretCanary_F07!"
    _create_cred(client, headers, "f07-canary", "knowledge_http", secret_tok)
    src = client.post(
        "/api/v1/knowledge/sources",
        json={
            "name": f"src-{secret_tok}",
            "connector_kind": "LOCAL_FILE",
            "authority_tier": "T1",
            "config_json": {
                "file_boundary_kind": "CONTROL_PLANE_ROOT",
                "root_name": cp_root.parent.name,
                "relative_path": ".",
            },
        },
        headers=headers,
    ).json()
    snap = client.post(
        f"/api/v1/knowledge/sources/{src['id']}/snapshots",
        json={"query": secret_tok},
        headers=headers,
    )
    assert snap.status_code == 201
    snap_body = snap.json()
    assert secret_tok not in json.dumps(snap_body["retrieval_config_json"])
    assert secret_tok not in json.dumps(snap_body["provenance_json"])
    conflict_ok = client.post(
        "/api/v1/knowledge/authority-conflicts/check",
        json={"reference_snapshot_id": snap_body["id"], "comparison_snapshot_id": snap_body["id"]},
        headers=headers,
    )
    assert conflict_ok.status_code == 200


def test_knowledge_local_disk_budget_and_milvus_combo_rejection(kb_client):
    """Local file reads stop at disk byte budget and Milvus rejects item_ids+query combinations."""
    from app.adapters.knowledge.local_files import LocalFileKnowledgeConnector

    client, _app, headers, ws_id, cp_root = kb_client

    noise_dir = cp_root / "noise_f10"
    noise_dir.mkdir()
    for i in range(20):
        (noise_dir / f"a_{i:02d}.md").write_text("M" * 1024, encoding="utf-8")
    (noise_dir / "z_match.md").write_text("NEEDLE_FOUND", encoding="utf-8")
    conn = LocalFileKnowledgeConnector((cp_root.parent,), shared_control_plane_roots=())
    ctx = AccessContext(Principal("admin", "admin"), ws_id, "admin", "corr-f10-disk")
    res = conn.read_snapshot(
        ctx,
        {"file_boundary_kind": "CONTROL_PLANE_ROOT", "root_name": cp_root.parent.name, "relative_path": "noise_f10"},
        None,
        {"query": "NEEDLE_FOUND"},
        KnowledgeReadBudget(max_items=50, max_bytes=4096, max_item_bytes=2048),
    )
    assert res.truncated is True
    assert res.items == ()

    milvus_srv, milvus_url = _start_http_server(_MilvusRestHandler)
    try:
        m_cred = _create_cred(client, headers, "milvus-f11q", "knowledge_milvus", _MilvusRestHandler.expected_token)
        m_src = client.post(
            "/api/v1/knowledge/sources",
            json={
                "name": "milvus-f11-query",
                "connector_kind": "MILVUS_REST",
                "authority_tier": "T4",
                "credential_id": m_cred,
                "config_json": {
                    "base_url": milvus_url,
                    "allow_local_or_private_network": True,
                    "collection_name": "faq_chunks",
                    "id_field": "id",
                    "content_field": "text",
                },
            },
            headers=headers,
        ).json()
        bad_q = client.post(
            f"/api/v1/knowledge/sources/{m_src['id']}/snapshots",
            json={"item_ids": ["c1"], "query": "refund"},
            headers=headers,
        )
        assert bad_q.status_code == 422
        assert bad_q.json()["error"]["code"] == "UNSUPPORTED_RETRIEVAL_COMBINATION"
    finally:
        milvus_srv.shutdown()


def test_knowledge_mysql_streaming_cursor_used(kb_client, monkeypatch):
    """MysqlViewKnowledgeConnector requests SSDictCursor for streaming reads."""
    from pydantic import SecretBytes
    import pymysql
    from pymysql.cursors import SSDictCursor

    _client, _app, _headers, ws_id, _cp_root = kb_client
    ctx = AccessContext(Principal("admin", "admin"), ws_id, "admin", "corr-mysql-stream")
    seen_cursor_classes: list[Any] = []

    class _FakeDictCur:
        def __init__(self):
            self._last = ""

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql: str, params: Any = None):
            self._last = sql

        def fetchone(self):
            if "INFORMATION_SCHEMA.TABLES" in self._last:
                return {"TABLE_TYPE": "VIEW", "UPDATE_TIME": None}
            return {"cnt": 2}

        def fetchall(self):
            return [{"COLUMN_NAME": "id"}, {"COLUMN_NAME": "body"}]

    class _FakeStreamCur:
        def __init__(self):
            self.connection = object()
            self._sent = False

        def execute(self, sql: str, params: Any = None):
            pass

        def fetchmany(self, size: int = 32):
            if self._sent:
                return ()
            self._sent = True
            return [{"id": "1", "body": "row one"}, {"id": "2", "body": "row two"}]

        def close(self):
            pass

    class _FakeConn:
        def cursor(self, cursor_cls=None):
            seen_cursor_classes.append(cursor_cls)
            return _FakeStreamCur() if cursor_cls is SSDictCursor else _FakeDictCur()

        def close(self):
            pass

    monkeypatch.setattr(pymysql, "connect", lambda **kw: _FakeConn())
    m_res = MysqlViewKnowledgeConnector().read_snapshot(
        ctx,
        {
            "host": "127.0.0.1",
            "port": 3306,
            "database": "appdb",
            "view_name": "v_faq",
            "id_column": "id",
            "content_columns": ["body"],
            "allow_local_or_private_network": True,
        },
        SecretBytes(b"ro:pw"),
        {},
        KnowledgeReadBudget(),
    )
    assert len(m_res.items) == 2
    assert SSDictCursor in seen_cursor_classes


def test_rereview_f13_unconsumed_command_ttl_scrub_and_project_deletion_cleanup(kb_client):
    """F-13: Unconsumed/expired/failed knowledge_read commands are scrubbed and purged with project deletion."""
    from datetime import timedelta
    from app.domains.local_workspace.reconciler import reconcile_local_runtimes

    client, app, headers, ws_id, _cp_root = kb_client
    proj = _create_project(client, headers, "f13-del-proj", "F13 Del Proj")
    pid = proj["id"]

    host_id, root_id, stale_cmd_id, proj_cmd_id = new_id(), new_id(), new_id(), new_id()
    old_ts = utcnow() - timedelta(minutes=10)
    with app.state.sessions() as db:
        db.add(
            DevelopmentHost(
                id=host_id,
                workspace_id=ws_id,
                name="win-f13-reconcile",
                os_family="WINDOWS",
                status="ONLINE",
                host_fingerprint="1" * 64,
                last_seen_at=utcnow(),
            )
        )
        db.flush()
        db.add(
            AuthorizedRoot(
                id=root_id,
                workspace_id=ws_id,
                host_id=host_id,
                opaque_root_key="f13-rec-root",
                display_label="F13 Reconcile Root",
            )
        )
        db.flush()
        # 1) Unconsumed SUCCEEDED knowledge_read command older than 5 min -> reconciler MUST scrub items
        db.add(
            DevelopmentHostCommand(
                id=stale_cmd_id,
                workspace_id=ws_id,
                host_id=host_id,
                command_type="DISCOVER",
                target_type="AUTHORIZED_ROOT",
                target_id=root_id,
                client_run_token=new_id(),
                payload_json={"mode": "knowledge_read", "opaque_root_key": "f13-rec-root"},
                status="SUCCEEDED",
                result_json={"mode": "knowledge_read", "ok": True, "items": [{"content_text": "SECRET_LEAK"}]},
                expires_at=old_ts,
                finished_at=old_ts,
            )
        )
        # 2) Project-scoped terminal knowledge_read command -> MUST appear in project deletion preview & purge
        db.add(
            DevelopmentHostCommand(
                id=proj_cmd_id,
                workspace_id=ws_id,
                host_id=host_id,
                command_type="DISCOVER",
                target_type="AUTHORIZED_ROOT",
                target_id=root_id,
                client_run_token=new_id(),
                payload_json={"mode": "knowledge_read", "opaque_root_key": "f13-rec-root", "project_id": pid},
                status="FAILED",
                result_json={"mode": "knowledge_read", "scrubbed": True, "reason": "failed"},
                expires_at=old_ts,
                finished_at=old_ts,
            )
        )
        db.commit()

    # Reconcile scrubs unconsumed stale command payload
    reconcile_local_runtimes(app.state, AccessContext(Principal("sys", ws_id), ws_id, "admin", "corr-rec"))
    with app.state.sessions() as db:
        scrubbed = db.get(DevelopmentHostCommand, stale_cmd_id)
        assert scrubbed is not None
        assert "SECRET_LEAK" not in json.dumps(scrubbed.result_json)
        assert scrubbed.result_json == {"mode": "knowledge_read", "scrubbed": True, "reason": "ttl_expired"}

    # Project deletion preview accounts for project-scoped knowledge_read command and purge removes it
    prev = client.get(f"/api/v1/projects/{pid}/deletion-preview", headers=headers).json()
    assert prev["counts"]["host_commands"] >= 1
    del_r = client.request(
        "DELETE",
        f"/api/v1/projects/{pid}",
        json={
            "version_no": prev["version_no"],
            "confirmed": True,
            "confirm_project_name": proj["name"],
            "impact_digest": prev["impact_digest"],
        },
        headers=headers,
    )
    assert del_r.status_code == 200, del_r.text
    with app.state.sessions() as db:
        assert db.get(DevelopmentHostCommand, proj_cmd_id) is None


# ---------------------------------------------------------------------------
# 11. Final Scoped Micro-Closure Regressions (F-10, F-11, F-04, F-13)
# ---------------------------------------------------------------------------


class _FakeMysqlDictCursor:
    def __init__(self, columns: list[str], row_count: int):
        self._columns = columns
        self._row_count = row_count
        self._last = ""

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql: str, params: Any = None):
        self._last = sql

    def fetchone(self):
        if "INFORMATION_SCHEMA.TABLES" in self._last:
            return {"TABLE_TYPE": "VIEW", "UPDATE_TIME": None}
        return {"cnt": self._row_count}

    def fetchall(self):
        return [{"COLUMN_NAME": c} for c in self._columns]


class _FakeMysqlStreamCursor:
    def __init__(self, rows: list[dict[str, Any]]):
        self.connection = object()
        self._rows = rows
        self._sent = False

    def execute(self, sql: str, params: Any = None):
        pass

    def fetchmany(self, size: int = 32):
        if self._sent:
            return ()
        self._sent = True
        return self._rows

    def close(self):
        pass


class _FakeMysqlConn:
    def __init__(self, columns: list[str], rows: list[dict[str, Any]], seen_cursors: list[Any] | None = None):
        self._columns = columns
        self._rows = rows
        self._seen = seen_cursors

    def cursor(self, cursor_cls=None):
        from pymysql.cursors import SSDictCursor

        if self._seen is not None:
            self._seen.append(cursor_cls)
        if cursor_cls is SSDictCursor:
            return _FakeMysqlStreamCursor(self._rows)
        return _FakeMysqlDictCursor(self._columns, len(self._rows))

    def close(self):
        pass


def test_mysql_multicolumn_row_truncation_respects_budget(kb_client, monkeypatch):
    """MySQL truncates huge multi-column rows before retention and stays within cumulative max_bytes."""
    from pydantic import SecretBytes
    import pymysql

    _client, _app, _headers, ws_id, _cp_root = kb_client
    ctx = AccessContext(Principal("admin", "admin"), ws_id, "admin", "corr-mysql-trunc")
    fake_rows = [
        {"id": "r1", "col_a": "A" * 260_000, "col_b": "B" * 260_000},
        {"id": "r2", "col_a": "C" * 5_000, "col_b": "D" * 5_000},
    ]
    monkeypatch.setattr(
        pymysql,
        "connect",
        lambda **kw: _FakeMysqlConn(["id", "col_a", "col_b"], fake_rows),
    )
    m_res = MysqlViewKnowledgeConnector().read_snapshot(
        ctx,
        {
            "host": "127.0.0.1",
            "port": 3306,
            "database": "appdb",
            "view_name": "v_big",
            "id_column": "id",
            "content_columns": ["col_a", "col_b"],
            "allow_local_or_private_network": True,
        },
        SecretBytes(b"ro:pw"),
        {},
        KnowledgeReadBudget(max_items=10, max_bytes=4096, max_item_bytes=2048),
    )
    assert m_res.truncated is True
    assert len(m_res.items) == 2
    for it in m_res.items:
        assert len(it.content_text.encode("utf-8")) <= 2048
    assert sum(len(it.content_text.encode("utf-8")) for it in m_res.items) <= 4096


def test_milvus_rejects_invalid_retrieval_combinations_before_network_io(kb_client):
    """Milvus rejects unsupported item_ids+query and item_ids+filters locally before any upstream I/O."""
    from app.adapters.knowledge.milvus_rest import MilvusRestKnowledgeConnector

    _client, _app, _headers, ws_id, _cp_root = kb_client
    ctx = AccessContext(Principal("admin", "admin"), ws_id, "admin", "corr-milvus-predispatch")
    milvus_conn = MilvusRestKnowledgeConnector()
    dead_cfg = {
        "base_url": "http://127.0.0.1:1",
        "allow_local_or_private_network": True,
        "collection_name": "faq_chunks",
        "id_field": "id",
        "content_field": "text",
        "allowed_filter_fields": ["category"],
    }
    for bad_rc in (
        {"item_ids": ["c1"], "query": "refund"},
        {"item_ids": ["c1"], "filters": {"category": "billing"}},
    ):
        with pytest.raises(ServiceError) as exc_m:
            milvus_conn.read_snapshot(ctx, dead_cfg, None, bad_rc, KnowledgeReadBudget())
        assert exc_m.value.status == 422
        assert exc_m.value.code == "UNSUPPORTED_RETRIEVAL_COMBINATION"


def test_local_and_hostd_exact_disk_read_byte_budget(kb_client, monkeypatch):
    """Both control-plane and hostd local file readers respect exact max_bytes disk read budgets."""
    from app.adapters.knowledge.local_files import LocalFileKnowledgeConnector

    _client, _app, _headers, ws_id, cp_root = kb_client
    ctx = AccessContext(Principal("admin", "admin"), ws_id, "admin", "corr-exact-budget")

    exact_dir = cp_root / "exact_budget"
    exact_dir.mkdir()
    for i in range(10):
        (exact_dir / f"f_{i:02d}.md").write_text("X" * 512, encoding="utf-8")

    bytes_read_total = {"count": 0}
    real_open = Path.open

    class _CountingReader:
        def __init__(self, fh):
            self._fh = fh

        def fileno(self):
            return self._fh.fileno()

        def read(self, n=-1):
            data = self._fh.read(n)
            bytes_read_total["count"] += len(data)
            return data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self._fh.__exit__(*args)

    def _tracked_open(self_path, mode="r", *args, **kwargs):
        fh = real_open(self_path, mode, *args, **kwargs)
        if "b" in mode and str(self_path).startswith(str(exact_dir)):
            return _CountingReader(fh)
        return fh

    monkeypatch.setattr(Path, "open", _tracked_open)
    cp_res = LocalFileKnowledgeConnector((cp_root.parent,), shared_control_plane_roots=()).read_snapshot(
        ctx,
        {"file_boundary_kind": "CONTROL_PLANE_ROOT", "root_name": cp_root.parent.name, "relative_path": "exact_budget"},
        None,
        {"query": "NEVER_MATCHES"},
        KnowledgeReadBudget(max_items=50, max_bytes=4096, max_item_bytes=1024),
    )
    assert cp_res.truncated is True
    assert bytes_read_total["count"] <= 4096

    bytes_read_total["count"] = 0
    hd_res = read_knowledge_files(
        exact_dir,
        "exact-root",
        relative_path=".",
        allowed_extensions=[".md"],
        query="NEVER_MATCHES",
        max_items=50,
        max_bytes=4096,
        max_item_bytes=1024,
    )
    assert hd_res["truncated"] is True
    assert bytes_read_total["count"] <= 4096


def test_final_closure_f04_cache_error_refs_and_f13_payload_scrubbing(kb_client):
    from datetime import timedelta
    from app.adapters.protocols import EvalBinding
    from app.core.redaction import Redactor
    from app.domains.evaluations.runs import import_report, materialize_cached_run
    from app.domains.local_workspace import LocalWorkspace
    from app.domains.local_workspace.reconciler import reconcile_local_runtimes
    from app.models import EvalRun, PipelineRun

    client, app, headers, ws_id, cp_root = kb_client
    proj = _create_project(client, headers, "final-f04-f13", "Final F04 F13")
    pid = proj["id"]

    # F-04: CACHE_SOURCE_INVALID error row preserves valid knowledge snapshot refs while staying ERROR/UNVERIFIED/FAILED
    src = client.post(
        "/api/v1/knowledge/sources",
        json={
            "project_id": pid,
            "name": "f04-valid-t1",
            "connector_kind": "LOCAL_FILE",
            "authority_tier": "T1",
            "config_json": {
                "file_boundary_kind": "CONTROL_PLANE_ROOT",
                "root_name": cp_root.parent.name,
                "relative_path": ".",
            },
        },
        headers=headers,
    ).json()
    snap = client.post(f"/api/v1/knowledge/sources/{src['id']}/snapshots", json={}, headers=headers).json()

    _ds, ver, bp, pol, pr1, cfg, sha = _seed_eval_pipeline(
        app,
        ws_id,
        pid,
        allow_external_llm=True,
        revision=1,
        stage_params={
            "allow_cache": True,
            "evaluator_type": "custom",
            "eval_config_hash": "d" * 64,
            "reference_knowledge_snapshot_id": snap["id"],
            "retrieval_config_sha256": snap["retrieval_config_sha256"],
        },
    )
    ctx = AccessContext(Principal("admin", "admin"), ws_id, "admin", "corr-final-f04")
    with app.state.sessions() as db:
        plan1 = plan_evaluation(db, ctx, pid, sha, cfg, [])
        pr1_row = db.get(PipelineRun, pr1)
        assert pr1_row is not None
        pr1_row.eval_plan_json = plan1
        db.flush()
        src_run = import_report(
            db,
            ctx,
            _minimal_report_bytes(pipeline_run_id=pr1, dataset_version_id=ver, commit_sha=sha),
            EvalBinding(pr1, ver, 1),
            Redactor([]),
            scheduled=True,
            stage=cfg["stages"][0]["parameters"],
            eval_plan=plan1,
        )
        db.commit()

        pr2 = new_id()
        db.add(
            PipelineRun(
                id=pr2,
                workspace_id=ws_id,
                project_id=pid,
                blueprint_id=bp,
                policy_id=pol,
                client_run_token=new_id(),
                branch="main",
                trigger_type="MANUAL",
                status="RUNNING",
                commit_sha=sha,
                parameters_json={},
            )
        )
        db.flush()
        plan2 = plan_evaluation(db, ctx, pid, sha, cfg, [])
        assert plan2["cache_decision"] == "HIT"
        pr2_row = db.get(PipelineRun, pr2)
        assert pr2_row is not None
        pr2_row.eval_plan_json = plan2
        # Tamper ONLY the source eval_run evidence digest while keeping KnowledgeSnapshot valid!
        src_row = db.get(EvalRun, src_run.id)
        assert src_row is not None
        src_row.verified_evidence_sha256 = "0" * 64
        db.commit()

        err_row = materialize_cached_run(db, ctx, pr2, plan2)
        assert err_row.status == "ERROR"
        assert err_row.failure_reason == "CACHE_SOURCE_INVALID"
        assert err_row.trust_level == "UNVERIFIED"
        assert err_row.integrity_status == "FAILED"
        assert err_row.reference_knowledge_snapshot_id == snap["id"]
        assert err_row.retrieval_config_sha256 == snap["retrieval_config_sha256"]

    # F-13: Consumption & TTL sweep scrub sensitive query/item_ids from payload_json & non-items results,
    # while leaving active PENDING commands and project_id intact!
    host_id, root_id = new_id(), new_id()
    consumed_id, active_id, stale_no_items_id = new_id(), new_id(), new_id()
    old_ts = utcnow() - timedelta(minutes=10)
    with app.state.sessions() as db:
        db.add(
            DevelopmentHost(
                id=host_id,
                workspace_id=ws_id,
                name="win-f13-final",
                os_family="WINDOWS",
                status="ONLINE",
                host_fingerprint="2" * 64,
                last_seen_at=utcnow(),
            )
        )
        db.flush()
        db.add(
            AuthorizedRoot(
                id=root_id,
                workspace_id=ws_id,
                host_id=host_id,
                opaque_root_key="f13-final-root",
                display_label="F13 Final Root",
            )
        )
        db.flush()
        db.add(
            DevelopmentHostCommand(
                id=consumed_id,
                workspace_id=ws_id,
                host_id=host_id,
                command_type="DISCOVER",
                target_type="AUTHORIZED_ROOT",
                target_id=root_id,
                client_run_token=new_id(),
                payload_json={
                    "mode": "knowledge_read",
                    "opaque_root_key": "f13-final-root",
                    "project_id": pid,
                    "query": "SENSITIVE_QUERY_CANARY",
                    "item_ids": ["SENSITIVE_ITEM_ID"],
                },
                status="SUCCEEDED",
                result_json={"mode": "knowledge_read", "ok": True, "items": []},
                expires_at=utcnow() + timedelta(seconds=60),
                finished_at=utcnow(),
            )
        )
        db.add(
            DevelopmentHostCommand(
                id=active_id,
                workspace_id=ws_id,
                host_id=host_id,
                command_type="DISCOVER",
                target_type="AUTHORIZED_ROOT",
                target_id=root_id,
                client_run_token=new_id(),
                payload_json={
                    "mode": "knowledge_read",
                    "opaque_root_key": "f13-final-root",
                    "project_id": pid,
                    "query": "ACTIVE_IN_FLIGHT_QUERY",
                    "item_ids": ["doc-live"],
                },
                status="PENDING",
                result_json=None,
                expires_at=utcnow() + timedelta(seconds=60),
            )
        )
        db.add(
            DevelopmentHostCommand(
                id=stale_no_items_id,
                workspace_id=ws_id,
                host_id=host_id,
                command_type="DISCOVER",
                target_type="AUTHORIZED_ROOT",
                target_id=root_id,
                client_run_token=new_id(),
                payload_json={
                    "mode": "knowledge_read",
                    "opaque_root_key": "f13-final-root",
                    "query": "STALE_QUERY_CANARY",
                    "item_ids": ["STALE_ID"],
                },
                status="SUCCEEDED",
                result_json={"mode": "knowledge_read", "ok": True, "note": "NO_ITEMS_KEY_STALE"},
                expires_at=old_ts,
                finished_at=old_ts,
            )
        )
        db.commit()

        LocalWorkspace(db).consume_knowledge_read_result(
            ctx, command_id=consumed_id, host_id=host_id, root_id=root_id
        )

    reconcile_local_runtimes(app.state, ctx)
    with app.state.sessions() as db:
        c_row = db.get(DevelopmentHostCommand, consumed_id)
        a_row = db.get(DevelopmentHostCommand, active_id)
        s_row = db.get(DevelopmentHostCommand, stale_no_items_id)
        assert c_row is not None and a_row is not None and s_row is not None

        # Consumed command scrubbed both query/item_ids and result_json, keeping project_id intact
        assert c_row.payload_json["query"] is None
        assert c_row.payload_json["item_ids"] is None
        assert c_row.payload_json["project_id"] == pid
        assert c_row.result_json == {"mode": "knowledge_read", "consumed": True}

        # Active PENDING command was NOT touched
        assert a_row.status == "PENDING"
        assert a_row.payload_json["query"] == "ACTIVE_IN_FLIGHT_QUERY"

        # Stale terminal command without "items" key was ALSO scrubbed on TTL
        assert s_row.payload_json["query"] is None
        assert s_row.payload_json["item_ids"] is None
        assert s_row.result_json == {"mode": "knowledge_read", "scrubbed": True, "reason": "ttl_expired"}
        assert "NO_ITEMS_KEY_STALE" not in json.dumps(s_row.result_json)


def test_local_file_control_plane_cjk_truncation_bom_gbk_and_missing_path_404(kb_client):
    client, _app, headers, _ws, cp_root = kb_client

    # 1. Non-existent relative_path returns clean 404 (never HTTP 500) on test-connection & snapshots
    missing_src = client.post(
        "/api/v1/knowledge/sources",
        json={
            "name": "cp-missing-dir",
            "connector_kind": "LOCAL_FILE",
            "authority_tier": "T1",
            "config_json": {
                "file_boundary_kind": "CONTROL_PLANE_ROOT",
                "root_name": cp_root.parent.name,
                "relative_path": "does_not_exist/sub",
            },
        },
        headers=headers,
    )
    assert missing_src.status_code == 201, missing_src.text
    missing_id = missing_src.json()["id"]

    tc_missing = client.post(
        f"/api/v1/knowledge/sources/{missing_id}/test-connection", headers=headers
    )
    assert tc_missing.status_code == 404
    assert tc_missing.json()["error"]["code"] == "KNOWLEDGE_PATH_NOT_FOUND"

    snap_missing = client.post(
        f"/api/v1/knowledge/sources/{missing_id}/snapshots", json={}, headers=headers
    )
    assert snap_missing.status_code == 404
    assert snap_missing.json()["error"]["code"] == "KNOWLEDGE_PATH_NOT_FOUND"

    # Path pointing to a regular file instead of directory returns 422 INVALID_PATH (never 500)
    file_src = client.post(
        "/api/v1/knowledge/sources",
        json={
            "name": "cp-file-not-dir",
            "connector_kind": "LOCAL_FILE",
            "authority_tier": "T1",
            "config_json": {
                "file_boundary_kind": "CONTROL_PLANE_ROOT",
                "root_name": cp_root.parent.name,
                "relative_path": "refund_policy.md",
            },
        },
        headers=headers,
    ).json()
    tc_file = client.post(
        f"/api/v1/knowledge/sources/{file_src['id']}/test-connection", headers=headers
    )
    assert tc_file.status_code == 422
    assert tc_file.json()["error"]["code"] == "INVALID_PATH"

    # 2. UTF-8 CJK mid-char truncation + UTF-8 BOM + Windows GBK/CP936 docs
    enc_dir = cp_root / "encoding_cases"
    enc_dir.mkdir()
    (enc_dir / "a_cjk_long.md").write_text("中文退款规范说明文档" * 200, encoding="utf-8")
    (enc_dir / "b_bom.md").write_bytes(b"\xef\xbb\xbf" + "UTF8带BOM文档内容。".encode("utf-8"))
    (enc_dir / "c_gbk.txt").write_bytes("Windows默认GBK编码知识库条目。".encode("gbk"))

    # Direct connector test at exact equal budget (max_bytes == max_item_bytes == 1024, 1024 % 3 == 1)
    from app.adapters.knowledge.local_files import LocalFileKnowledgeConnector

    direct_conn = LocalFileKnowledgeConnector((cp_root.parent,))
    direct_ctx = AccessContext(Principal("u1", _ws), _ws, "admin", new_id())
    direct_res = direct_conn.read_snapshot(
        direct_ctx,
        {
            "file_boundary_kind": "CONTROL_PLANE_ROOT",
            "root_name": cp_root.parent.name,
            "relative_path": "encoding_cases",
            "allowed_extensions": [".md", ".txt"],
        },
        None,
        {"item_ids": ["a_cjk_long.md"]},
        KnowledgeReadBudget(max_items=10, max_bytes=1024, max_item_bytes=1024),
    )
    assert len(direct_res.items) == 1
    assert direct_res.truncated is True
    assert "\ufffd" not in direct_res.items[0].content_text
    assert len(direct_res.items[0].content_text.encode("utf-8")) <= 1024

    cjk_src = client.post(
        "/api/v1/knowledge/sources",
        json={
            "name": "cp-cjk-truncate",
            "connector_kind": "LOCAL_FILE",
            "authority_tier": "T1",
            "config_json": {
                "file_boundary_kind": "CONTROL_PLANE_ROOT",
                "root_name": cp_root.parent.name,
                "relative_path": "encoding_cases",
                "allowed_extensions": [".md", ".txt"],
            },
            "read_budget": {"max_items": 10, "max_bytes": 2048, "max_item_bytes": 1024},
        },
        headers=headers,
    ).json()

    # HTTP API snapshot with CJK mid-char truncation at max_item_bytes=1024 (1024 % 3 == 1)
    cjk_snap = client.post(
        f"/api/v1/knowledge/sources/{cjk_src['id']}/snapshots",
        json={"item_ids": ["a_cjk_long.md"]},
        headers=headers,
    )
    assert cjk_snap.status_code == 201, cjk_snap.text
    cjk_body = cjk_snap.json()
    assert cjk_body["captured_item_count"] == 1
    assert cjk_body["truncated"] is True
    cjk_text = cjk_body["items"][0]["content_text"]
    assert "\ufffd" not in cjk_text
    assert cjk_text.startswith("中文退款规范说明文档")
    assert len(cjk_text.encode("utf-8")) <= 1024

    # BOM + GBK/CP936 decoding without mojibake
    full_src = client.post(
        "/api/v1/knowledge/sources",
        json={
            "name": "cp-bom-gbk",
            "connector_kind": "LOCAL_FILE",
            "authority_tier": "T1",
            "config_json": {
                "file_boundary_kind": "CONTROL_PLANE_ROOT",
                "root_name": cp_root.parent.name,
                "relative_path": "encoding_cases",
                "allowed_extensions": [".md", ".txt"],
            },
            "read_budget": {"max_items": 10, "max_bytes": 16384, "max_item_bytes": 4096},
        },
        headers=headers,
    ).json()
    enc_snap = client.post(
        f"/api/v1/knowledge/sources/{full_src['id']}/snapshots",
        json={"item_ids": ["b_bom.md", "c_gbk.txt"]},
        headers=headers,
    )
    assert enc_snap.status_code == 201, enc_snap.text
    by_id = {it["external_id"]: it for it in enc_snap.json()["items"]}
    assert by_id["encoding_cases/b_bom.md"]["content_text"] == "UTF8带BOM文档内容。"
    assert not by_id["encoding_cases/b_bom.md"]["content_text"].startswith("\ufeff")
    assert by_id["encoding_cases/c_gbk.txt"]["content_text"] == "Windows默认GBK编码知识库条目。"
    assert "\ufffd" not in by_id["encoding_cases/c_gbk.txt"]["content_text"]
    assert by_id["encoding_cases/c_gbk.txt"]["metadata_json"]["encoding"] == "gb18030"
