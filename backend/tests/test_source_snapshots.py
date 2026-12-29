"""Comprehensive tests for Immutable Source Snapshots, grants, unified CI/Eval/CD/Rollback,
Readiness, ProjectContext, MCP, and Project Deletion."""

from __future__ import annotations

from datetime import timedelta
import gzip
import hashlib
from io import BytesIO
from pathlib import Path
import stat
import tarfile
from urllib.parse import parse_qs
import zipfile

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.protocols import (
    DeploymentSnapshot,
    ExecutionRef,
    LookupResult,
)
from app.core.config import Settings, SnapshotLimits
from app.core.context import AccessContext, Principal
from app.core.errors import ServiceError
from app.core.redaction import Redactor
from app.domains.deployments.reconciler import reconcile_release
from app.domains.evaluations.dispatch import evaluation_plan, source_query
from app.domains.evaluations.executions import compute_authoritative_config_sha256
from app.domains.pipelines.authority import authority_input_for, validate_execution_authority
from app.domains.projects import (
    SNAPSHOT_BRANCH,
    create_snapshot_from_staged_file,
    issue_grant,
)
from app.domains.projects.snapshot_archive import canonicalize_archive
from app.main import create_app
from app.models import (
    PipelineBlueprint,
    Release,
    SourceSnapshot,
    SourceSnapshotGrant,
    User,
)
from app.models.base import new_id, utcnow
from app.project_context import _sanitize_repository_url
from app.reconciliation import reconcile_once

API = "/api/v1"


def _make_tar_gz(
    entries: list[tuple[str, bytes, int]],
    *,
    mtime: int = 1700000000,
    extra_members: list[tarfile.TarInfo] | None = None,
) -> bytes:
    buf = BytesIO()
    with gzip.GzipFile(filename="src.tar", mode="wb", mtime=mtime, fileobj=buf) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
            for name, content, mode in entries:
                info = tarfile.TarInfo(name=name)
                info.size = len(content)
                info.mode = mode
                info.mtime = mtime
                info.uid = 1000
                info.gid = 1000
                info.uname = "dev"
                info.gname = "staff"
                tar.addfile(info, BytesIO(content))
            for extra in extra_members or ():
                tar.addfile(extra)
    return buf.getvalue()


def _make_zip(
    entries: list[tuple[str, bytes, int]],
    *,
    unix_types: dict[str, int] | None = None,
) -> bytes:
    buf = BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content, mode in entries:
            zi = zipfile.ZipInfo(filename=name, date_time=(2026, 3, 1, 12, 0, 0))
            ftype = (unix_types or {}).get(name, stat.S_IFREG)
            zi.external_attr = (ftype | mode) << 16
            zf.writestr(zi, content)
    return buf.getvalue()


def _sample_project_files(*, version: str = "1", compose_extra: str = "") -> list[tuple[str, bytes, int]]:
    compose = (
        "services:\n"
        "  api:\n"
        "    build: .\n"
        "    ports:\n"
        '      - "127.0.0.1:8000:8000"\n'
        "    environment:\n"
        "      - APP_SECRET=${APP_SECRET}\n"
        "    volumes:\n"
        "      - app_data:/app/data\n"
        f"{compose_extra}"
        "volumes:\n"
        "  app_data:\n"
    ).encode("utf-8")
    return [
        ("pyproject.toml", b'[project]\nname = "snap-agent"\ndependencies = ["fastapi"]\n', 0o644),
        (
            "app/main.py",
            f'from fastapi import FastAPI\napp = FastAPI()\nVERSION = "{version}"\n'
            '@app.get("/health")\ndef health(): return {"ok": True}\n'
            'raise RuntimeError("control plane must never execute snapshot code")\n'.encode("utf-8"),
            0o644,
        ),
        ("tests/test_app.py", b"import pytest\ndef test_ok(): assert True\n", 0o644),
        ("Dockerfile", b"FROM python:3.12-slim\nEXPOSE 8000\n", 0o644),
        (".dockerignore", b".git\n.env\n", 0o644),
        (".gitignore", b".env\n", 0o644),
        (".env.example", b"APP_SECRET=changeme\nAPP_ENV=staging\n", 0o644),
        ("docker-compose.yml", compose, 0o644),
        ("scripts/run.sh", b"#!/bin/sh\necho ok\n", 0o755),
    ]


def _make_app(tmp_path: Path):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path}/snapshots.db",
        artifacts_dir=tmp_path / "artifacts",
        secret_key_file=tmp_path / "master.key",
        local_git_roots=(tmp_path / "repos",),
        bootstrap_admin_password=None,
        jwt_secret_key=None,
        agentopsflow_master_key=None,
        enable_background_reconciler=False,
    )
    return create_app(settings), settings


def _login(client: TestClient, app, settings: Settings) -> tuple[str, dict[str, str]]:
    ws_id = app.state.bootstrap_workspace_id
    password = (settings.secret_key_file.parent / "bootstrap_admin_secret.txt").read_text()
    headers = {"X-Workspace-Id": ws_id}
    res = client.post(
        f"{API}/auth/login",
        headers=headers,
        json={"subject": settings.bootstrap_admin_subject, "password": password},
    )
    assert res.status_code == 200, res.text
    headers["Authorization"] = "Bearer " + res.json()["access_token"]
    return ws_id, headers


def _admin_ctx(app, ws_id: str) -> AccessContext:
    with Session(app.state.engine) as db:
        admin_id = db.scalar(
            select(User.id).where(
                User.workspace_id == ws_id, User.subject == "admin"
            )
        )
    assert admin_id is not None
    return AccessContext(Principal(admin_id, ws_id), ws_id, "admin", new_id())


def _create_local_project(client: TestClient, headers: dict[str, str], slug: str = "snap-demo") -> dict:
    res = client.post(
        f"{API}/projects",
        headers=headers,
        json={"slug": slug, "name": f"Project {slug}"},
    )
    assert res.status_code == 201, res.text
    return res.json()


# ---------------------------------------------------------------------------
# 1. Archive canonicalizer determinism, limits, path & secret security
# ---------------------------------------------------------------------------


def test_archive_canonicalizer_determinism_across_tar_and_zip(tmp_path):
    tmp_dir = tmp_path / ".tmp"
    limits = SnapshotLimits()

    tar_bytes = _make_tar_gz(
        [
            ("./scripts/run.sh", b"#!/bin/sh\necho hi\n", 0o755),
            ("./app/main.py", b"print('hello')\n", 0o644),
            (".git/config", b"[core]\n", 0o644),
            (".env.example", b"KEY=changeme\n", 0o644),
            (".env.sample", b"SAMPLE=1\n", 0o644),
            (".env.template", b"TPL=1\n", 0o644),
            ("id_rsa.pub", b"ssh-rsa AAAAB3Nza\n", 0o644),
            ("secrets.json", b'{"hint": true}\n', 0o644),
        ],
        mtime=1700000123,
    )
    zip_bytes = _make_zip(
        [
            ("app\\main.py", b"print('hello')\n", 0o644),
            ("scripts\\run.sh", b"#!/bin/sh\necho hi\n", 0o644),  # shebang restores 0o755
            (".env.template", b"TPL=1\n", 0o644),
            (".env.sample", b"SAMPLE=1\n", 0o644),
            (".env.example", b"KEY=changeme\n", 0o644),
            ("id_rsa.pub", b"ssh-rsa AAAAB3Nza\n", 0o644),
            ("secrets.json", b'{"hint": true}\n', 0o644),
        ]
    )
    p_tar = tmp_path / "a.tar.gz"
    p_zip = tmp_path / "b.zip"
    p_tar.write_bytes(tar_bytes)
    p_zip.write_bytes(zip_bytes)

    c_tar = canonicalize_archive(p_tar, tmp_dir, limits)
    c_zip = canonicalize_archive(p_zip, tmp_dir, limits)
    try:
        assert c_tar.content_sha256 == c_zip.content_sha256
        assert c_tar.size_bytes == c_zip.size_bytes
        assert c_tar.file_count == c_zip.file_count == 7
        assert c_tar.excluded_counts.get("git_dir") == 1
        assert any("secrets.json" in w for w in c_tar.warnings)
        # Verify canonical tar has deterministic sorted entries, zero timestamps, and preserved +x
        with tarfile.open(c_tar.archive_path, mode="r:gz") as out_tar:
            members = out_tar.getmembers()
            file_members = [m for m in members if m.isfile()]
            assert [m.name for m in file_members] == sorted(m.name for m in file_members)
            for m in members:
                assert m.mtime == 0 and m.uid == 0 and m.gid == 0
            run_sh = next(m for m in file_members if m.name == "scripts/run.sh")
            assert run_sh.mode == 0o755
    finally:
        c_tar.archive_path.unlink(missing_ok=True)
        c_zip.archive_path.unlink(missing_ok=True)
    # Staging subdirectories must be completely cleaned up
    assert list(tmp_dir.iterdir()) == []


@pytest.mark.parametrize(
    "bad_secret_path",
    [
        ".env",
        ".env.local",
        "config/.env.production",
        "certs/server.pem",
        "tls/priv.key",
        "keystore/app.p12",
        "keystore/app.pfx",
        "ssh/id_rsa",
        "ssh/id_ed25519",
    ],
)
def test_archive_canonicalizer_hard_rejects_secret_files(tmp_path, bad_secret_path):
    p = tmp_path / "secret.tar.gz"
    p.write_bytes(_make_tar_gz([("app.py", b"x=1\n", 0o644), (bad_secret_path, b"SECRET=1\n", 0o644)]))
    with pytest.raises(ServiceError) as exc_info:
        canonicalize_archive(p, tmp_path / ".tmp", SnapshotLimits())
    assert exc_info.value.status == 422
    assert exc_info.value.code == "SECRET_FILE_DETECTED"
    assert bad_secret_path in exc_info.value.details["secret_paths"]


def test_archive_canonicalizer_rejects_traversal_symlinks_collisions_and_bombs(tmp_path):
    tmp_dir = tmp_path / ".tmp"
    limits = SnapshotLimits()

    # 1. Zip-slip, absolute, drive letter, control char, backslash in tar
    for bad_path in ("../escape.py", "a/../../b.py", "/etc/passwd", "C:/secret.txt", "a\x07b.py", "dir\\file.py"):
        p = tmp_path / "bad.tar.gz"
        p.write_bytes(_make_tar_gz([(bad_path, b"x", 0o644)]))
        with pytest.raises(ServiceError) as exc:
            canonicalize_archive(p, tmp_dir, limits)
        assert exc.value.status == 422

    # 2. Symlink, hardlink, FIFO in tar
    for kind, builder in (
        ("symlink", lambda: tarfile.TarInfo("link.py")),
        ("hardlink", lambda: tarfile.TarInfo("hlink.py")),
        ("fifo", lambda: tarfile.TarInfo("pipe")),
    ):
        info = builder()
        if kind == "symlink":
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
        elif kind == "hardlink":
            info.type = tarfile.LNKTYPE
            info.linkname = "app.py"
        else:
            info.type = tarfile.FIFOTYPE
        p = tmp_path / f"{kind}.tar.gz"
        p.write_bytes(_make_tar_gz([("app.py", b"ok\n", 0o644)], extra_members=[info]))
        with pytest.raises(ServiceError) as exc:
            canonicalize_archive(p, tmp_dir, limits)
        assert exc.value.status == 422

    # 3. Symlink in zip
    p_zsym = tmp_path / "zsym.zip"
    p_zsym.write_bytes(
        _make_zip([("sym.py", b"/etc/passwd", 0o777)], unix_types={"sym.py": stat.S_IFLNK})
    )
    with pytest.raises(ServiceError) as exc:
        canonicalize_archive(p_zsym, tmp_dir, limits)
    assert exc.value.status == 422

    # 4. Case-folded collision
    p_case = tmp_path / "case.tar.gz"
    p_case.write_bytes(_make_tar_gz([("App.py", b"1", 0o644), ("app.py", b"2", 0o644)]))
    with pytest.raises(ServiceError) as exc:
        canonicalize_archive(p_case, tmp_dir, limits)
    assert exc.value.status == 422

    # 5. Zip/tar bomb caps (small custom limits)
    tight = SnapshotLimits(
        max_compressed_bytes=1024 * 1024,
        max_uncompressed_bytes=4096,
        max_files=3,
        max_file_bytes=2048,
        max_path_length=32,
        max_depth=3,
    )
    p_file_big = tmp_path / "bigfile.tar.gz"
    p_file_big.write_bytes(_make_tar_gz([("big.bin", b"\x00" * 3000, 0o644)]))
    with pytest.raises(ServiceError) as exc:
        canonicalize_archive(p_file_big, tmp_dir, tight)
    assert exc.value.status == 413

    p_total_big = tmp_path / "bigtotal.tar.gz"
    p_total_big.write_bytes(
        _make_tar_gz([("a.bin", b"\x00" * 2000, 0o644), ("b.bin", b"\x00" * 2000, 0o644), ("c.bin", b"\x00" * 500, 0o644)])
    )
    with pytest.raises(ServiceError) as exc:
        canonicalize_archive(p_total_big, tmp_dir, tight)
    assert exc.value.status == 413

    p_many = tmp_path / "many.tar.gz"
    p_many.write_bytes(_make_tar_gz([(f"f{i}.py", b"1", 0o644) for i in range(4)]))
    with pytest.raises(ServiceError) as exc:
        canonicalize_archive(p_many, tmp_dir, tight)
    assert exc.value.status == 413

    p_depth = tmp_path / "depth.tar.gz"
    p_depth.write_bytes(_make_tar_gz([("a/b/c/d.py", b"1", 0o644)]))
    with pytest.raises(ServiceError) as exc:
        canonicalize_archive(p_depth, tmp_dir, tight)
    assert exc.value.status == 422

    p_bad_fmt = tmp_path / "bad.bin"
    p_bad_fmt.write_bytes(b"definitely not an archive")
    with pytest.raises(ServiceError) as exc:
        canonicalize_archive(p_bad_fmt, tmp_dir, limits)
    assert exc.value.status == 422

    # 6. Total archive member cap stops empty-directory / excluded-entry floods (Review P2 #1)
    dir_flood_members = []
    for i in range(25):
        dinfo = tarfile.TarInfo(name=f"d{i}")
        dinfo.type = tarfile.DIRTYPE
        dinfo.mode = 0o755
        dir_flood_members.append(dinfo)
    p_dir_flood = tmp_path / "dir_flood.tar.gz"
    p_dir_flood.write_bytes(
        _make_tar_gz([("app.py", b"1", 0o644)], extra_members=dir_flood_members)
    )
    with pytest.raises(ServiceError) as exc:
        canonicalize_archive(p_dir_flood, tmp_dir, tight)
    assert exc.value.status == 413

    # 7. Secret path list collection stays bounded at 20 entries even with many .env files
    many_secrets = [(f"dir{i}/.env", b"K=1\n", 0o644) for i in range(30)]
    p_many_sec = tmp_path / "many_secrets.tar.gz"
    p_many_sec.write_bytes(_make_tar_gz(many_secrets))
    with pytest.raises(ServiceError) as exc:
        canonicalize_archive(p_many_sec, tmp_dir, limits)
    assert exc.value.status == 422
    assert exc.value.code == "SECRET_FILE_DETECTED"
    assert len(exc.value.details["secret_paths"]) == 20


def test_chunked_multipart_upload_enforces_hard_cap_without_content_length(tmp_path, monkeypatch):
    """Chunked multipart upload without Content-Length is rejected with 413 before unbounded spooling."""
    app, settings = _make_app(tmp_path)
    monkeypatch.setattr(
        Settings,
        "snapshot_limits",
        lambda self: SnapshotLimits(max_compressed_bytes=4096),
    )
    with TestClient(app) as client:
        _, headers = _login(client, app, settings)
        proj = _create_local_project(client, headers, slug="chunked-cap")
        pid = proj["id"]

        boundary = "----aofTestBoundary"
        oversized = b"A" * (1024 * 1024 + 8192)
        body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="big.tar.gz"\r\n'
            "Content-Type: application/gzip\r\n\r\n"
        ).encode("utf-8") + oversized + f"\r\n--{boundary}--\r\n".encode("utf-8")

        def _chunked_body():
            step = 65536
            for pos in range(0, len(body), step):
                yield body[pos : pos + step]

        resp = client.post(
            f"{API}/projects/{pid}/snapshots/upload",
            headers=headers | {"Content-Type": f"multipart/form-data; boundary={boundary}"},
            content=_chunked_body(),
        )
        assert resp.status_code == 413, resp.text
        assert resp.json()["error"]["code"] == "TOO_LARGE"


def test_projects_create_rolls_back_db_before_git_validation(tmp_path, monkeypatch):
    """Projects.create releases DB tx before validate_repository network/DNS I/O (Review P2 #3)."""
    app, settings = _make_app(tmp_path)
    with TestClient(app) as client:
        _, headers = _login(client, app, settings)
        seen_in_tx: list[bool] = []
        orig_validate = app.state.git.validate_repository

        def _spy_validate(ctx, provider, repo):
            # Calling into a fresh session must never contend on an open SQLite write lock.
            with Session(app.state.engine) as probe_db:
                assert probe_db.scalar(select(User.id).limit(1)) is not None
            seen_in_tx.append(True)
            return orig_validate(ctx, provider, repo)

        monkeypatch.setattr(app.state.git, "validate_repository", _spy_validate)
        repo_dir = tmp_path / "repos" / "tx-check"
        repo_dir.mkdir(parents=True)
        import subprocess

        subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
        resp = client.post(
            f"{API}/projects",
            headers=headers,
            json={
                "slug": "tx-check",
                "name": "Tx Check",
                "provider": "local",
                "repository_url": str(repo_dir),
                "default_branch": "main",
            },
        )
        assert resp.status_code == 201, resp.text
        assert seen_in_tx == [True]


# ---------------------------------------------------------------------------
# 2. Upload API, Idempotency, Grants, Stack Detect, Blueprints & Authority
# ---------------------------------------------------------------------------


def test_snapshot_upload_idempotency_detect_blueprints_and_grants(tmp_path):
    app, settings = _make_app(tmp_path)
    with TestClient(app) as client:
        ws_id, headers = _login(client, app, settings)
        proj = _create_local_project(client, headers, slug="local-snap")
        pid = proj["id"]

        archive_bytes = _make_tar_gz(_sample_project_files(version="1"))

        # Multipart upload with Idempotency-Key
        r1 = client.post(
            f"{API}/projects/{pid}/snapshots/upload",
            headers=headers | {"Idempotency-Key": "snap-upload-1"},
            files={"file": ("project.tar.gz", archive_bytes, "application/gzip")},
            data={"label": "initial-capture"},
        )
        assert r1.status_code == 201, r1.text
        snap1 = r1.json()
        assert snap1["origin"] == "ARCHIVE_UPLOAD"
        assert snap1["label"] == "initial-capture"
        assert snap1["file_count"] == 9
        assert len(snap1["content_sha256"]) == 64

        # Exact Idempotency-Key replay returns same snapshot ID
        r1_dup = client.post(
            f"{API}/projects/{pid}/snapshots/upload",
            headers=headers | {"Idempotency-Key": "snap-upload-1"},
            files={"file": ("project.tar.gz", archive_bytes, "application/gzip")},
            data={"label": "initial-capture"},
        )
        assert r1_dup.status_code == 201
        assert r1_dup.json()["id"] == snap1["id"]

        # Same Idempotency-Key with different archive -> 409 conflict
        other_bytes = _make_tar_gz(_sample_project_files(version="2"))
        r1_conflict = client.post(
            f"{API}/projects/{pid}/snapshots/upload",
            headers=headers | {"Idempotency-Key": "snap-upload-1"},
            files={"file": ("project.tar.gz", other_bytes, "application/gzip")},
            data={"label": "initial-capture"},
        )
        assert r1_conflict.status_code == 409

        # Raw binary upload also works and produces identical content_sha256 when content matches
        r_raw = client.post(
            f"{API}/projects/{pid}/snapshots/upload?label=raw-upload",
            headers=headers | {"Content-Type": "application/gzip"},
            content=archive_bytes,
        )
        assert r_raw.status_code == 201, r_raw.text
        snap_raw = r_raw.json()
        assert snap_raw["content_sha256"] == snap1["content_sha256"]

        # Direct upload containing .env is hard-rejected with 422 SECRET_FILE_DETECTED
        bad_env = _make_tar_gz([("app.py", b"x=1\n", 0o644), (".env", b"API_KEY=secret\n", 0o644)])
        r_sec = client.post(
            f"{API}/projects/{pid}/snapshots/upload",
            headers=headers,
            files={"file": ("bad.tar.gz", bad_env, "application/gzip")},
        )
        assert r_sec.status_code == 422
        assert r_sec.json()["error"]["code"] == "SECRET_FILE_DETECTED"

        # List snapshots
        listed = client.get(f"{API}/projects/{pid}/snapshots", headers=headers)
        assert listed.status_code == 200
        assert listed.json()["total"] == 2

        # create_snapshot_from_staged_file works for machine/companion principals
        staged = tmp_path / "staged-hostd.tar.gz"
        staged.write_bytes(other_bytes)
        with Session(app.state.engine) as db:
            machine_id = db.scalar(
                select(User.id).where(
                    User.workspace_id == ws_id,
                    User.identity_provider == "machine",
                    User.subject == "system-reconciler",
                )
            )
            assert machine_id is not None
            comp_ctx = AccessContext(
                Principal(machine_id, ws_id, machine=True), ws_id, "operator", new_id()
            )
            snap_hostd = create_snapshot_from_staged_file(
                db,
                comp_ctx,
                app.state.artifacts,
                pid,
                staged,
                origin="HOSTD_LOCAL",
                label="from-hostd",
                metadata={"host_name": "dev-laptop"},
            )
        assert snap_hostd.origin == "HOSTD_LOCAL"
        assert snap_hostd.created_by == machine_id
        assert snap_hostd.metadata_json["host_name"] == "dev-laptop"

        # Stack detection on LOCAL_ONLY project scans snapshot statically without executing app/main.py!
        det = client.post(
            f"{API}/projects/{pid}/detect-stack",
            headers=headers,
            json={"version_no": 1, "source_snapshot_id": snap1["id"]},
        )
        assert det.status_code == 200, det.text
        det_body = det.json()
        assert det_body["commit_sha"] == snap1["content_sha256"]
        assert "Python" in det_body["effective"]["languages"]
        assert "FastAPI" in det_body["effective"]["frameworks"]
        assert "Pytest" in det_body["effective"]["test_runners"]

        # Blueprint preview & save on LOCAL_ONLY snapshot project; poll_scm_cron rejected
        bad_poll = client.post(
            f"{API}/projects/{pid}/pipeline-blueprints",
            headers=headers,
            json={
                "expected_revision": 0,
                "existing_jenkinsfile_mode": "GENERATED",
                "poll_scm_cron": "H/5 * * * *",
                "stages": [
                    {"key": "checkout", "enabled": True, "parameters": {}},
                    {"key": "unit_tests", "enabled": True, "parameters": {}},
                ],
            },
        )
        assert bad_poll.status_code == 422

        bp_res = client.post(
            f"{API}/projects/{pid}/pipeline-blueprints",
            headers=headers,
            json={
                "expected_revision": 0,
                "existing_jenkinsfile_mode": "GENERATED",
                "source_snapshot_id": snap1["id"],
                "stages": [
                    {"key": "checkout", "enabled": True, "parameters": {}},
                    {"key": "lint", "enabled": True, "parameters": {}},
                    {"key": "unit_tests", "enabled": True, "parameters": {}},
                ],
            },
        )
        assert bp_res.status_code == 201, bp_res.text
        bp = bp_res.json()
        assert "aof_snapshot_fetch.py" in bp["rendered_jenkinsfile"]
        assert "compileall" in bp["rendered_jenkinsfile"]

        # EXISTING Jenkinsfile blueprint pins both source_snapshot_id and content_sha256
        jf_bytes = b"pipeline { agent any stages { stage('test') { steps { echo 'ok' } } } }\n"
        jf_archive = _make_tar_gz([*_sample_project_files(version="jf"), ("Jenkinsfile", jf_bytes, 0o644)])
        snap_jf = client.post(
            f"{API}/projects/{pid}/snapshots/upload",
            headers=headers,
            files={"file": ("jf.tar.gz", jf_archive, "application/gzip")},
        ).json()
        bp_ex = client.post(
            f"{API}/projects/{pid}/pipeline-blueprints",
            headers=headers,
            json={
                "expected_revision": 1,
                "existing_jenkinsfile_mode": "EXISTING",
                "source_snapshot_id": snap_jf["id"],
                "stages": [
                    {"key": "checkout", "enabled": True, "parameters": {}},
                    {"key": "unit_tests", "enabled": True, "parameters": {}},
                ],
            },
        )
        assert bp_ex.status_code == 201, bp_ex.text
        assert bp_ex.json()["stage_config_json"]["source_snapshot_id"] == snap_jf["id"]

        # Tampered snapshot_id fails validate_execution_authority
        with Session(app.state.engine) as db:
            bp_row = db.get(PipelineBlueprint, bp_ex.json()["id"])
            assert bp_row is not None
            auth_in = authority_input_for(bp_row)
        with pytest.raises(ServiceError) as auth_exc:
            validate_execution_authority(
                None,
                comp_ctx,
                None,
                auth_in,
                snap_jf["content_sha256"],
                source_snapshot_id=snap1["id"],
                artifact_store=app.state.artifacts,
            )
        assert auth_exc.value.status == 422


# ---------------------------------------------------------------------------
# 3. Full E2E: Snapshot CI -> Grant Fetch/Revoke -> Eval Cache Separation ->
#    REPO_COMPOSE Release -> Lineage -> Rollback -> Diagnostics -> Deletion
# ---------------------------------------------------------------------------


class _FakeJenkinsForSnapshots:
    def __init__(self):
        self.dispatched_params: list[dict[str, str]] = []
        self.running = True
        self.result = "SUCCESS"

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/crumbIssuer/api/json" or path.endswith("/config.xml") or path == "/createItem":
            return httpx.Response(200 if request.method == "POST" else 404)
        if path.endswith("/buildWithParameters"):
            qs = parse_qs(request.content.decode("utf-8"))
            self.dispatched_params.append({k: v[0] for k, v in qs.items()})
            return httpx.Response(201, headers={"Location": "/queue/item/11/"})
        if path == "/queue/item/11/api/json":
            token = self.dispatched_params[-1]["CLIENT_RUN_TOKEN"]
            return httpx.Response(
                200,
                json={
                    "actions": [{"parameters": [{"name": "CLIENT_RUN_TOKEN", "value": token}]}],
                    "executable": {"number": 3},
                },
            )
        if path.endswith("/3/api/json"):
            token = self.dispatched_params[-1]["CLIENT_RUN_TOKEN"]
            return httpx.Response(
                200,
                json={
                    "actions": [{"parameters": [{"name": "CLIENT_RUN_TOKEN", "value": token}]}],
                    "building": self.running,
                    "result": None if self.running else self.result,
                },
            )
        if path.endswith("/wfapi/describe"):
            return httpx.Response(
                200,
                json={
                    "stages": [
                        {"name": "checkout", "status": "SUCCESS"},
                        {"name": "unit_tests", "status": "IN_PROGRESS" if self.running else "SUCCESS"},
                    ]
                },
            )
        if path.endswith("/logText/progressiveText"):
            offset = int(request.url.params.get("start", "0"))
            log = b"snapshot build ok\n"
            return httpx.Response(
                200, content=log[offset:], headers={"X-Text-Size": str(len(log))}
            )
        if path.endswith("/testReport/api/json"):
            return httpx.Response(200, json={"passCount": 2, "failCount": 0, "skipCount": 0, "suites": []})
        return httpx.Response(404)


class _FakeDeployProvider:
    def __init__(self):
        self.specs: list = []
        self.observation = DeploymentSnapshot("HEALTHY", {"ok": True}, {"ok": True})

    def start(self, ctx, spec, token):
        del ctx
        self.specs.append(spec)
        return ExecutionRef("cd-job", token, "q1", len(self.specs))

    def observe(self, ctx, ref):
        del ctx, ref
        return self.observation

    def find(self, ctx, token):
        del ctx, token
        return LookupResult("NOT_FOUND")


def test_snapshot_ci_grant_lifecycle_release_rollback_diagnostics_and_deletion(tmp_path):
    app, settings = _make_app(tmp_path)
    jenkins = _FakeJenkinsForSnapshots()
    deploy_provider = _FakeDeployProvider()

    with TestClient(app) as client:
        ws_id, headers = _login(client, app, settings)
        app.state.ci.transport = httpx.MockTransport(jenkins.handle)
        app.state.deployment_provider = deploy_provider

        assert client.put(
            f"{API}/settings/jenkins",
            headers=headers,
            json={"url": "http://127.0.0.1:18080"},
        ).status_code == 200

        proj = _create_local_project(client, headers, slug="snap-e2e")
        pid = proj["id"]

        snap1 = client.post(
            f"{API}/projects/{pid}/snapshots/upload",
            headers=headers,
            files={"file": ("v1.tar.gz", _make_tar_gz(_sample_project_files(version="1")), "application/gzip")},
            data={"label": "v1"},
        ).json()
        snap2 = client.post(
            f"{API}/projects/{pid}/snapshots/upload",
            headers=headers,
            files={"file": ("v2.tar.gz", _make_tar_gz(_sample_project_files(version="2")), "application/gzip")},
            data={"label": "v2"},
        ).json()

        bp = client.post(
            f"{API}/projects/{pid}/pipeline-blueprints",
            headers=headers,
            json={
                "expected_revision": 0,
                "existing_jenkinsfile_mode": "GENERATED",
                "stages": [
                    {"key": "checkout", "enabled": True, "parameters": {}},
                    {"key": "unit_tests", "enabled": True, "parameters": {}},
                ],
            },
        ).json()

        # Trigger Run 1 on Snapshot 1
        r1 = client.post(
            f"{API}/projects/{pid}/runs",
            headers=headers | {"Idempotency-Key": "run-snap-1"},
            json={"blueprint_id": bp["id"], "source_snapshot_id": snap1["id"]},
        )
        assert r1.status_code == 202, r1.text
        run1 = r1.json()
        assert run1["source_snapshot_id"] == snap1["id"]
        assert run1["source_kind"] == "SNAPSHOT"
        assert run1["branch"] == SNAPSHOT_BRANCH
        assert run1["commit_sha"] == snap1["content_sha256"]

        # Reconcile CREATED -> QUEUED: issues PIPELINE_RUN grant and dispatches snapshot params
        reconcile_once(app)
        assert len(jenkins.dispatched_params) == 1
        dparams = jenkins.dispatched_params[0]
        assert dparams["AOF_SOURCE_MODE"] == "SNAPSHOT"
        assert dparams["AOF_SOURCE_SNAPSHOT_ID"] == snap1["id"]
        assert dparams["AOF_WORKSPACE_ID"] == ws_id
        run_token = dparams["AOF_SNAPSHOT_FETCH_TOKEN"]
        assert len(run_token) == 64

        # Worker downloads snapshot using issued grant while run is active
        dl_ok = client.get(
            f"{API}/source-snapshots/{snap1['id']}/download",
            headers={"X-Workspace-Id": ws_id, "X-AOF-Snapshot-Token": run_token},
        )
        assert dl_ok.status_code == 200
        assert dl_ok.headers["x-aof-content-sha256"] == snap1["content_sha256"]
        assert dl_ok.headers["cache-control"] == "no-store"
        assert hashlib.sha256(dl_ok.content).hexdigest() == snap1["content_sha256"]

        # Bad token -> 403
        assert client.get(
            f"{API}/source-snapshots/{snap1['id']}/download",
            headers={"X-Workspace-Id": ws_id, "X-AOF-Snapshot-Token": "wrong-token"},
        ).status_code == 403

        # Finish Run 1 -> SUCCEEDED revokes PIPELINE_RUN grant automatically!
        jenkins.running = False
        reconcile_once(app)
        assert client.get(f"{API}/runs/{run1['id']}", headers=headers).json()["run"]["status"] == "SUCCEEDED"
        dl_revoked = client.get(
            f"{API}/source-snapshots/{snap1['id']}/download",
            headers={"X-Workspace-Id": ws_id, "X-AOF-Snapshot-Token": run_token},
        )
        assert dl_revoked.status_code == 409

        # Retry reuses exact source_snapshot_id
        retry_res = client.post(
            f"{API}/runs/{run1['id']}/retry",
            headers=headers | {"Idempotency-Key": "retry-snap-1"},
            json={},
        )
        assert retry_res.status_code == 202, retry_res.text
        assert retry_res.json()["source_snapshot_id"] == snap1["id"]
        reconcile_once(app)
        reconcile_once(app)

        # Trigger & complete Run 2 on Snapshot 2
        r2 = client.post(
            f"{API}/projects/{pid}/runs",
            headers=headers | {"Idempotency-Key": "run-snap-2"},
            json={"blueprint_id": bp["id"], "source_snapshot_id": snap2["id"]},
        )
        assert r2.status_code == 202, r2.text
        run2 = r2.json()
        reconcile_once(app)
        reconcile_once(app)
        assert client.get(f"{API}/runs/{run2['id']}", headers=headers).json()["run"]["status"] == "SUCCEEDED"

        # Diagnostics works cleanly on snapshot run
        diag = client.post(
            f"{API}/runs/{run1['id']}/diagnostics",
            headers=headers,
            json={"use_model": False},
        )
        assert diag.status_code == 201, diag.text
        diag_id = diag.json()["id"]

        # Remediation is clearly blocked on LOCAL_ONLY snapshot run
        rem = client.post(
            f"{API}/diagnostics/{diag_id}/remediations",
            headers=headers | {"Idempotency-Key": "rem-snap-1"},
            json={"source_paths": ["app/main.py"]},
        )
        assert rem.status_code == 409
        assert rem.json()["error"]["code"] == "GIT_REPOSITORY_REQUIRED"

        # Create LOCAL_COMPOSE REPO_COMPOSE environment and deploy Snapshot 1
        env = client.post(
            f"{API}/projects/{pid}/environments",
            headers=headers,
            json={
                "name": "staging",
                "require_manual_approval": False,
                "deploy_mode": "REPO_COMPOSE",
                "target_type": "LOCAL_COMPOSE",
                "compose_file": "docker-compose.yml",
                "entry_service": "api",
                "container_port": 8000,
                "probe_mode": "HTTP",
                "health_path": "/health",
                "env_vars": {"APP_SECRET": "top-secret-val"},
            },
        )
        assert env.status_code == 201, env.text
        env_id = env.json()["id"]

        rel1_res = client.post(
            f"{API}/projects/{pid}/releases",
            headers=headers | {"Idempotency-Key": "rel-snap-1"},
            json={"environment_id": env_id, "pipeline_run_id": run1["id"]},
        )
        assert rel1_res.status_code == 202, rel1_res.text
        rel1 = rel1_res.json()
        with Session(app.state.engine) as db:
            rel1_row = db.get(Release, rel1["id"])
            assert rel1_row is not None
            assert rel1_row.compose_content_sha256 is not None
            assert rel1_row.authorization_snapshot_sha256 is not None

        # Dispatch release 1 -> issues RELEASE grant & passes snapshot fields in ComposeReleaseSpec
        ctx_admin = _admin_ctx(app, ws_id)
        reconcile_release(app.state, ctx_admin, rel1["id"])
        assert len(deploy_provider.specs) == 1
        spec1 = deploy_provider.specs[0]
        assert spec1.source_mode == "SNAPSHOT"
        assert spec1.source_snapshot_id == snap1["id"]
        assert spec1.snapshot_fetch_token is not None

        # Release grant works while DEPLOYING
        rel_dl = client.get(
            f"{API}/source-snapshots/{snap1['id']}/download",
            headers={"X-Workspace-Id": ws_id, "X-AOF-Snapshot-Token": spec1.snapshot_fetch_token},
        )
        assert rel_dl.status_code == 200

        # Observe HEALTHY -> settles release & revokes RELEASE grant
        reconcile_release(app.state, ctx_admin, rel1["id"])
        assert client.get(f"{API}/releases/{rel1['id']}", headers=headers).json()["status"] == "HEALTHY"
        assert client.get(
            f"{API}/source-snapshots/{snap1['id']}/download",
            headers={"X-Workspace-Id": ws_id, "X-AOF-Snapshot-Token": spec1.snapshot_fetch_token},
        ).status_code == 409

        # Lineage exposes source_snapshot metadata alongside pipeline_run.source_snapshot_id
        lin = client.get(f"{API}/releases/{rel1['id']}/lineage", headers=headers)
        assert lin.status_code == 200, lin.text
        lin_body = lin.json()
        assert lin_body["pipeline_run"]["source_snapshot_id"] == snap1["id"]
        assert lin_body["pipeline_run"]["source_kind"] == "SNAPSHOT"
        assert lin_body["source_snapshot"]["id"] == snap1["id"]
        assert lin_body["source_snapshot"]["content_sha256"] == snap1["content_sha256"]

        # Deploy Snapshot 2 -> HEALTHY, then Rollback -> reuses Snapshot 1 with fresh RELEASE grant!
        rel2 = client.post(
            f"{API}/projects/{pid}/releases",
            headers=headers | {"Idempotency-Key": "rel-snap-2"},
            json={"environment_id": env_id, "pipeline_run_id": run2["id"]},
        ).json()
        reconcile_release(app.state, ctx_admin, rel2["id"])
        reconcile_release(app.state, ctx_admin, rel2["id"])
        assert client.get(f"{API}/releases/{rel2['id']}", headers=headers).json()["status"] == "HEALTHY"

        rb = client.post(
            f"{API}/releases/{rel2['id']}/rollback",
            headers=headers | {"Idempotency-Key": "rb-snap-1"},
            json={},
        )
        assert rb.status_code == 202, rb.text
        rb_id = rb.json()["id"]
        reconcile_release(app.state, ctx_admin, rb_id)
        rb_spec = deploy_provider.specs[-1]
        assert rb_spec.source_mode == "SNAPSHOT"
        assert rb_spec.source_snapshot_id == snap1["id"]
        assert rb_spec.snapshot_fetch_token is not None
        assert rb_spec.snapshot_fetch_token != spec1.snapshot_fetch_token
        reconcile_release(app.state, ctx_admin, rb_id)
        assert client.get(f"{API}/releases/{rb_id}", headers=headers).json()["status"] == "HEALTHY"

        # Project deletion preview & delete purges grants, snapshots, and artifacts cleanly!
        # First decommission the environment so active healthy release doesn't block deletion.
        env_cur = client.get(f"{API}/projects/{pid}/environments", headers=headers).json()["items"][0]
        decomm = client.post(
            f"{API}/environments/{env_id}/decommission",
            headers=headers,
            json={
                "version_no": env_cur["version_no"],
                "confirm_external_stopped": True,
                "reason": "cleanup",
            },
        )
        assert decomm.status_code == 200, decomm.text

        prev = client.get(f"{API}/projects/{pid}/deletion-preview", headers=headers)
        assert prev.status_code == 200, prev.text
        prev_body = prev.json()
        assert prev_body["can_delete"] is True
        assert prev_body["has_business_history"] is True
        assert prev_body["counts"]["source_snapshots"] == 2
        assert prev_body["counts"]["source_snapshot_grants"] >= 5

        proj_cur = client.get(f"{API}/projects/{pid}", headers=headers).json()
        del_res = client.request(
            "DELETE",
            f"{API}/projects/{pid}",
            headers=headers,
            json={
                "version_no": proj_cur["version_no"],
                "confirmed": True,
                "confirm_project_name": proj_cur["name"],
                "impact_digest": prev_body["impact_digest"],
            },
        )
        assert del_res.status_code == 200, del_res.text
        del_body = del_res.json()
        assert del_body["deleted"] is True
        assert del_body["deleted_counts"]["source_snapshots"] == 2
        assert del_body["deleted_counts"]["source_snapshot_grants"] >= 5
        with Session(app.state.engine) as db:
            assert db.scalar(select(SourceSnapshot).where(SourceSnapshot.project_id == pid)) is None
            assert db.scalar(select(SourceSnapshotGrant).where(SourceSnapshotGrant.project_id == pid)) is None


# ---------------------------------------------------------------------------
# 4. Grant Expiry & Fetch Limit Enforcement
# ---------------------------------------------------------------------------


def test_snapshot_grant_expiry_and_fetch_limit(tmp_path):
    app, settings = _make_app(tmp_path)
    with TestClient(app) as client:
        ws_id, headers = _login(client, app, settings)
        proj = _create_local_project(client, headers, slug="snap-limits")
        pid = proj["id"]
        snap = client.post(
            f"{API}/projects/{pid}/snapshots/upload",
            headers=headers,
            files={"file": ("v1.tar.gz", _make_tar_gz(_sample_project_files()), "application/gzip")},
        ).json()
        bp = client.post(
            f"{API}/projects/{pid}/pipeline-blueprints",
            headers=headers,
            json={
                "expected_revision": 0,
                "existing_jenkinsfile_mode": "GENERATED",
                "stages": [{"key": "checkout", "enabled": True, "parameters": {}}],
            },
        ).json()
        run = client.post(
            f"{API}/projects/{pid}/runs",
            headers=headers | {"Idempotency-Key": "run-grant-lim"},
            json={"blueprint_id": bp["id"], "source_snapshot_id": snap["id"]},
        ).json()
        ctx = _admin_ctx(app, ws_id)
        with Session(app.state.engine) as db:
            issued = issue_grant(
                db,
                ctx,
                project_id=pid,
                snapshot_id=snap["id"],
                target_kind="PIPELINE_RUN",
                target_id=run["id"],
                max_fetches=2,
            )
            token_lim = issued.token
            issued_exp = issue_grant(
                db,
                ctx,
                project_id=pid,
                snapshot_id=snap["id"],
                target_kind="PIPELINE_RUN",
                target_id=run["id"],
            )
            issued_exp.grant.expires_at = utcnow() - timedelta(seconds=5)
            token_exp = issued_exp.token
            db.commit()

        # Fetch 1 & 2 succeed; Fetch 3 hits max_fetches -> 409
        for _ in range(2):
            r = client.get(
                f"{API}/source-snapshots/{snap['id']}/download",
                headers={"X-Workspace-Id": ws_id, "X-AOF-Snapshot-Token": token_lim},
            )
            assert r.status_code == 200
        r3 = client.get(
            f"{API}/source-snapshots/{snap['id']}/download",
            headers={"X-Workspace-Id": ws_id, "X-AOF-Snapshot-Token": token_lim},
        )
        assert r3.status_code == 409
        assert r3.json()["error"]["code"] == "GRANT_FETCH_LIMIT_EXCEEDED"

        # Expired grant -> 410
        r_exp = client.get(
            f"{API}/source-snapshots/{snap['id']}/download",
            headers={"X-Workspace-Id": ws_id, "X-AOF-Snapshot-Token": token_exp},
        )
        assert r_exp.status_code == 410
        assert r_exp.json()["error"]["code"] == "GRANT_EXPIRED"


# ---------------------------------------------------------------------------
# 5. Eval Cache & Authoritative Config Domain Separation (Git vs Snapshot)
# ---------------------------------------------------------------------------


def test_eval_cache_and_attestation_domain_separation():
    common = dict(
        workspace_id="ws-1",
        project_id="proj-1",
        pipeline_run_id="run-1",
        commit_sha="a" * 64,
        dataset_version_id="ver-1",
        dataset_full_sha256="b" * 64,
        execution_mode="PLATFORM_ATTESTED",
        trial_index=1,
        total_trials=1,
    )
    h_git = compute_authoritative_config_sha256(**common)
    h_git_explicit_none = compute_authoritative_config_sha256(**common, source_snapshot_id=None)
    h_snap1 = compute_authoritative_config_sha256(**common, source_snapshot_id="snap-1")
    h_snap2 = compute_authoritative_config_sha256(**common, source_snapshot_id="snap-2")
    assert h_git == h_git_explicit_none
    assert h_snap1 != h_git
    assert h_snap1 != h_snap2

    ctx = AccessContext(Principal("u", "ws-1"), "ws-1", "admin", "c1")
    version = type("Ver", (), {"id": "ver-1", "content_sha256": "c" * 64, "approval_manifest_json": None})()
    owner = type("Owner", (), {"project_id": "proj-1", "allow_external_llm": False, "sensitivity_level": "INTERNAL"})()
    config = {"stages": [{"key": "eval", "enabled": True, "parameters": {"allow_cache": True}}]}
    stage = {"allow_cache": True, "total_trials": 1, "eval_concurrency": 1, "aggregation_policy": "strict-v1"}

    plan_git = evaluation_plan(ctx, version, owner, "a" * 64, stage, {}, config, {})
    plan_snap1 = evaluation_plan(
        ctx, version, owner, "a" * 64, stage, {}, config, {}, source_snapshot_id="snap-1"
    )
    plan_snap2 = evaluation_plan(
        ctx, version, owner, "a" * 64, stage, {}, config, {}, source_snapshot_id="snap-2"
    )
    # Identical content across Snapshot #1 and Snapshot #2 shares cache key (HIT),
    # while Git with the same 64-hex commit_sha has a distinct cache key (zero collision)!
    assert plan_snap1["cache_key_sha256"] == plan_snap2["cache_key_sha256"]
    assert plan_snap1["cache_key_sha256"] != plan_git["cache_key_sha256"]
    assert "source_kind" not in plan_git
    assert plan_snap1["source_kind"] == "SNAPSHOT"

    # source_query compiles distinct predicates for GIT vs SNAPSHOT
    q_git_sql = str(source_query(ctx, "proj-1", plan_git))
    q_snap_sql = str(source_query(ctx, "proj-1", plan_snap1))
    assert "source_snapshot_id IS NULL" in q_git_sql
    assert "source_snapshot_id IS NOT NULL" in q_snap_sql


# ---------------------------------------------------------------------------
# 6. Readiness (SNAPSHOT_SCANNED & HOST_NOT_ALLOWED), ProjectContext, & MCP
# ---------------------------------------------------------------------------


def test_readiness_snapshot_scanned_host_not_allowed_context_and_mcp(tmp_path, monkeypatch):
    app, settings = _make_app(tmp_path)
    with TestClient(app) as client:
        ws_id, headers = _login(client, app, settings)
        proj = _create_local_project(client, headers, slug="ready-snap")
        pid = proj["id"]

        snap = client.post(
            f"{API}/projects/{pid}/snapshots/upload",
            headers=headers,
            files={"file": ("v1.tar.gz", _make_tar_gz(_sample_project_files()), "application/gzip")},
            data={"label": "ready-v1"},
        ).json()

        # Readiness scans snapshot statically -> SNAPSHOT_SCANNED & unlocks /pipeline + /deployments!
        r = client.get(
            f"{API}/projects/{pid}/readiness?target=cd_local_compose&source_snapshot_id={snap['id']}",
            headers=headers,
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["repo_scan_status"] == "SNAPSHOT_SCANNED"
        assert body["source_snapshot_id"] == snap["id"]
        assert body["commit_sha"] == snap["content_sha256"]
        chks = {c["id"]: c for c in body["checks"]}
        assert chks["git_binding"]["status"] == "PASS"
        assert chks["dockerfile"]["status"] == "PASS"
        assert chks["compose_guard"]["status"] == "PASS"
        assert chks["health_probe"]["status"] == "PASS"
        assert chks["pipeline_blueprint"]["console_path"] == f"/projects/{pid}/pipeline"
        assert chks["deployment_environment"]["console_path"] == f"/projects/{pid}/deployments"
        assert "APP_SECRET" in chks["env_bundle_keys"]["details"]["missing_env_keys"]

        # ProjectContext includes latest_source_snapshot metadata (zero host paths)
        ctx_res = client.get(f"{API}/projects/{pid}/context", headers=headers)
        assert ctx_res.status_code == 200, ctx_res.text
        ident = ctx_res.json()["projection"]["identity"]
        assert ident["latest_source_snapshot"]["snapshot_id"] == snap["id"]
        assert ident["latest_source_snapshot"]["content_sha256"] == snap["content_sha256"]
        assert ident["latest_source_snapshot"]["file_count"] == snap["file_count"]

        # Sanitized ssh:// and SCP repository URLs in ProjectContext
        red = Redactor()
        assert (
            _sanitize_repository_url("generic_git", "ssh://git@gitlab.corp.internal:2222/team/app.git", red)
            == "ssh://git@gitlab.corp.internal:2222/team/app.git"
        )
        assert (
            _sanitize_repository_url("generic_git", "git@gitlab.corp.internal:team/app.git", red)
            == "ssh://git@gitlab.corp.internal/team/app.git"
        )

        # GIT_BOUND project with HOST_NOT_ALLOWED surfaces /settings?section=git
        # Create a GitHub project and simulate HOST_NOT_ALLOWED from git.branch_head
        monkeypatch.setattr(app.state.git, "validate_repository", lambda ctx, provider, repo: None)
        gproj = client.post(
            f"{API}/projects",
            headers=headers,
            json={
                "slug": "corp-gitlab",
                "name": "Corp GitLab",
                "provider": "gitlab",
                "repository_url": "https://gitlab.corp.internal/team/app.git",
                "default_branch": "main",
            },
        )
        assert gproj.status_code == 201, gproj.text
        gpid = gproj.json()["id"]

        def _deny_host(ctx, repo, branch):
            raise ServiceError(422, "HOST_NOT_ALLOWED", "Host not in workspace allowed_hosts")

        monkeypatch.setattr(app.state.git, "branch_head", _deny_host)
        r_host = client.get(f"{API}/projects/{gpid}/readiness?target=ci_only", headers=headers)
        assert r_host.status_code == 200, r_host.text
        hbody = r_host.json()
        assert hbody["repo_scan_status"] == "HOST_NOT_ALLOWED"
        hchks = {c["id"]: c for c in hbody["checks"]}
        assert hchks["git_access"]["console_path"] == "/settings?section=git"
        assert any(m["console_path"] == "/settings?section=git" for m in hbody["missing_sensitive_items"])

        # MCP tools: get_project_readiness(source_snapshot_id), trigger_pipeline_run(source_snapshot_id),
        # and capture_local_snapshot present in catalog; zero tools for settings/git or credentials.
        op_tok = client.post(
            f"{API}/agent-tokens",
            headers=headers,
            json={"name": "Snapshot Agent", "role": "operator"},
        ).json()["token"]
        mcp_r = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {op_tok}"},
            json={
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "get_project_readiness",
                    "arguments": {
                        "project_id": pid,
                        "target": "ci_only",
                        "source_snapshot_id": snap["id"],
                    },
                },
            },
        )
        assert mcp_r.status_code == 200, mcp_r.text
        assert mcp_r.json()["result"]["structuredContent"]["repo_scan_status"] == "SNAPSHOT_SCANNED"

        # Save blueprint and trigger via MCP with source_snapshot_id
        bp = client.post(
            f"{API}/projects/{pid}/pipeline-blueprints",
            headers=headers,
            json={
                "expected_revision": 0,
                "existing_jenkinsfile_mode": "GENERATED",
                "stages": [{"key": "checkout", "enabled": True, "parameters": {}}],
            },
        ).json()
        mcp_trig = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {op_tok}"},
            json={
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "trigger_pipeline_run",
                    "arguments": {
                        "project_id": pid,
                        "idempotency_key": "mcp-snap-run-1",
                        "blueprint_id": bp["id"],
                        "source_snapshot_id": snap["id"],
                    },
                },
            },
        )
        assert mcp_trig.status_code == 200, mcp_trig.text
        sc_trig = mcp_trig.json()["result"]["structuredContent"]
        assert sc_trig["source_snapshot_id"] == snap["id"]
        assert sc_trig["source_kind"] == "SNAPSHOT"


def test_canonicalizer_env_templates_public_frontend_envs_and_cap_details(tmp_path):
    tmp_dir = tmp_path / ".tmp"
    limits = SnapshotLimits()

    # 1. .env.*.example/.sample/.template + verified public frontend envs (even when env appears BEFORE package.json!)
    clean_entries = [
        (".env.prod.example", b"DB_HOST=localhost\n", 0o644),
        (".env.beta.example", b"API_PORT=8000\n", 0o644),
        (".env.staging.sample", b"MODE=staging\n", 0o644),
        (".env.ci.template", b"CI=1\n", 0o644),
        ("frontend/.env.development", b"VITE_API_BASE_URL=/api\nREACT_APP_NAME=UI\n", 0o644),
        ("frontend/.env.production", b"VITE_API_BASE_URL=/prod-api\nNEXT_PUBLIC_SITE=ok\n", 0o644),
        ("frontend/package.json", b'{"name":"ui"}\n', 0o644),
    ]
    for ext, builder in (("tar.gz", _make_tar_gz), ("zip", _make_zip)):
        p = tmp_path / f"clean.{ext}"
        p.write_bytes(builder(clean_entries))
        canon = canonicalize_archive(p, tmp_dir, limits)
        try:
            assert canon.file_count == len(clean_entries)
            with tarfile.open(canon.archive_path, "r:gz") as tf:
                names = set(tf.getnames())
            assert ".env.prod.example" in names
            assert ".env.beta.example" in names
            assert "frontend/.env.production" in names
            assert "frontend/.env.development" in names
        finally:
            canon.archive_path.unlink(missing_ok=True)

    # 2. Secret-bearing frontend env, .env.local, and non-frontend .env.production MUST be hard-rejected
    rejected_cases = [
        (
            "secret_key",
            [
                ("frontend/.env.production", b"VITE_API_KEY=sk-proj-1234567890abcdef\n", 0o644),
                ("frontend/package.json", b'{"name":"ui"}\n', 0o644),
            ],
            "frontend/.env.production",
        ),
        (
            "secret_non_public_var",
            [
                ("frontend/.env.production", b"DB_PASSWORD=supersecret\n", 0o644),
                ("frontend/package.json", b'{"name":"ui"}\n', 0o644),
            ],
            "frontend/.env.production",
        ),
        (
            "frontend_local",
            [
                ("frontend/.env.local", b"VITE_API_BASE_URL=/local\n", 0o644),
                ("frontend/package.json", b'{"name":"ui"}\n', 0o644),
            ],
            "frontend/.env.local",
        ),
        (
            "no_package_json",
            [
                ("config/.env.production", b"VITE_API_BASE_URL=/api\n", 0o644),
                ("app.py", b"x=1\n", 0o644),
            ],
            "config/.env.production",
        ),
    ]
    for label, entries, expected_bad in rejected_cases:
        p = tmp_path / f"rej_{label}.tar.gz"
        p.write_bytes(_make_tar_gz(entries))
        with pytest.raises(ServiceError) as exc_info:
            canonicalize_archive(p, tmp_dir, limits)
        assert exc_info.value.status == 422, label
        assert exc_info.value.code == "SECRET_FILE_DETECTED", label
        assert expected_bad in exc_info.value.details["secret_paths"], label

    # 3. Cap overflow reports offending path and size in message and details
    tight = SnapshotLimits(max_file_bytes=1024, max_uncompressed_bytes=2048, max_files=2)
    p_big = tmp_path / "cap_file.tar.gz"
    p_big.write_bytes(_make_tar_gz([("weights/model.bin", b"A" * 1500, 0o644)]))
    with pytest.raises(ServiceError) as exc_cap:
        canonicalize_archive(p_big, tmp_dir, tight)
    assert exc_cap.value.status == 413
    assert exc_cap.value.details["offending_path"] == "weights/model.bin"
    assert exc_cap.value.details["size_bytes"] >= 1500
    assert "weights/model.bin" in str(exc_cap.value)


def test_git_and_snapshot_scanner_prioritizes_manifests_tests_and_structural_packages(tmp_path):
    from app.adapters.detector import RuleBasedProjectDetector
    from app.adapters.git.files import MAX_FILES, Blob, scan_files
    from app.domains.projects.snapshot_archive import SnapshotSourceReader

    # Simulate a large multi-package repo where alphabetical app/ & src/ exceed MAX_FILES=64
    entries: list[tuple[str, bytes, int]] = [
        ("pyproject.toml", b'[project]\nname="large-agent"\ndependencies=["fastapi"]\n', 0o644),
        ("web/package.json", b'{"name":"web","dependencies":{"vue":"^3.4.0"}}\n', 0o644),
        (
            "api/routes/health.py",
            b'from fastapi import APIRouter\nrouter = APIRouter()\n@router.get("/health")\ndef h(): return {"ok": True}\n',
            0o644,
        ),
        ("custom_pkg/__init__.py", b"", 0o644),
        (
            "custom_pkg/app.py",
            b"from fastapi import FastAPI\napp = FastAPI()\n",
            0o644,
        ),
    ]
    for i in range(80):
        entries.append((f"app/mod_{i:03d}.py", b"x = 1\n", 0o644))
    for i in range(60):
        entries.append((f"src/svc_{i:03d}.py", b"y = 2\n", 0o644))
    for i in range(100):
        entries.append((f"tests/test_case_{i:03d}.py", b"import pytest\ndef test_ok(): assert True\n", 0o644))

    # 1. Direct Git scan_files()
    blobs = [Blob(path=name, oid=name, size=len(data)) for name, data, _ in entries]
    body_map = {name: data for name, data, _ in entries}
    git_scan = scan_files(blobs, lambda b: body_map.get(b.path))
    git_paths = {f.path for f in git_scan.files}
    assert git_scan.truncated is True
    assert len(git_scan.files) == MAX_FILES
    assert "pyproject.toml" in git_paths
    assert "web/package.json" in git_paths
    assert "api/routes/health.py" in git_paths
    assert "custom_pkg/app.py" in git_paths
    assert any(p.startswith("tests/test_case_") for p in git_paths)

    # 2. SnapshotSourceReader.scan_manifests() on canonical .tar.gz archive
    snap_path = tmp_path / "large.tar.gz"
    snap_path.write_bytes(_make_tar_gz(entries))
    with snap_path.open("rb") as fh:
        snap_scan = SnapshotSourceReader.scan_manifests(fh)
    snap_paths = {f.path for f in snap_scan.files}
    assert snap_scan.truncated is True
    assert len(snap_scan.files) == MAX_FILES
    assert snap_paths == git_paths

    # 3. RuleBasedProjectDetector detects FastAPI, Vue, and Pytest despite >240 files
    ctx = AccessContext(Principal("u1", "ws1"), "ws1", "admin", new_id())
    profile = RuleBasedProjectDetector().detect(ctx, snap_scan.files)
    assert "FastAPI" in profile.frameworks
    assert "Vue" in profile.frameworks
    assert "Pytest" in profile.test_runners
