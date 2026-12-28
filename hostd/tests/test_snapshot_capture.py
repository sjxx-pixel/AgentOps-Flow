"""Tests for aof-hostd safe local-folder snapshot packaging and chunked upload."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import hashlib
import os
from pathlib import Path
import tarfile
from types import SimpleNamespace

import pytest

from aof_hostd.agent import HostAgent
from aof_hostd.config import Config
from aof_hostd.discovery import directory_identity
from aof_hostd.snapshot import (
    capture_and_upload_snapshot,
    is_secret_filename,
    package_local_directory,
)


def _create_sample_project(project_dir: Path) -> None:
    project_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / "app.py").write_text("print('hello')\n", encoding="utf-8")
    (project_dir / "run.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    (project_dir / ".env.example").write_text("API_KEY=\n", encoding="utf-8")
    (project_dir / ".env.sample").write_text("PORT=8000\n", encoding="utf-8")
    (project_dir / ".env.template").write_text("MODE=dev\n", encoding="utf-8")
    (project_dir / "secrets.json").write_text('{"note": "placeholder"}\n', encoding="utf-8")

    # Non-overridable secret files
    (project_dir / ".env").write_text("API_KEY=real-secret\n", encoding="utf-8")
    (project_dir / ".env.production").write_text("DB_PASS=prod\n", encoding="utf-8")
    (project_dir / "tls.pem").write_text("-----BEGIN PRIVATE KEY-----\n", encoding="utf-8")
    (project_dir / "tls.key").write_text("secret\n", encoding="utf-8")
    (project_dir / "cert.p12").write_bytes(b"p12")
    (project_dir / "cert.pfx").write_bytes(b"pfx")
    (project_dir / "id_rsa").write_text("ssh-key\n", encoding="utf-8")
    (project_dir / "id_ed25519").write_text("ssh-key\n", encoding="utf-8")

    # Non-overridable default excluded directories
    for dirname in (".git", ".venv", "venv", "node_modules", "__pycache__", "dist", "build"):
        d = project_dir / dirname
        d.mkdir(parents=True, exist_ok=True)
        (d / "ignored.txt").write_text("skip\n", encoding="utf-8")

    # .gitignore with negations attempting to re-include secrets (must NOT override!)
    (project_dir / ".gitignore").write_text(
        "# ignore logs and tmp\n"
        "*.log\n"
        "!important.log\n"
        "/root_only.txt\n"
        "cache_dir/\n"
        "!.env\n"
        "!.git/\n",
        encoding="utf-8",
    )
    (project_dir / "debug.log").write_text("log\n", encoding="utf-8")
    (project_dir / "important.log").write_text("keep\n", encoding="utf-8")
    (project_dir / "root_only.txt").write_text("skip-root\n", encoding="utf-8")
    (project_dir / "cache_dir").mkdir()
    (project_dir / "cache_dir" / "item.bin").write_bytes(b"cached")

    sub = project_dir / "sub"
    sub.mkdir()
    (sub / "root_only.txt").write_text("keep-nested\n", encoding="utf-8")
    (sub / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
    (sub / "scratch.tmp").write_text("skip-nested\n", encoding="utf-8")
    (sub / "mod.py").write_text("x = 1\n", encoding="utf-8")


def test_secret_filename_classifier():
    for secret in (
        ".env",
        ".env.local",
        ".env.prod",
        ".ENV.Staging",
        "cert.pem",
        "server.KEY",
        "store.p12",
        "store.pfx",
        "id_rsa",
        "id_ed25519",
    ):
        assert is_secret_filename(secret) is True
    for safe in (".env.example", ".env.sample", ".env.template", "app.py", "id_rsa.pub"):
        assert is_secret_filename(safe) is False


def test_package_local_directory_deterministic_excludes_and_modes(tmp_path: Path):
    root = tmp_path / "workspace"
    project = root / "my-agent"
    _create_sample_project(project)

    pack1 = package_local_directory(root, "my-agent")
    pack2 = package_local_directory(root, "my-agent")
    try:
        assert pack1.archive_sha256 == pack2.archive_sha256
        assert pack1.size_bytes == pack2.size_bytes
        assert pack1.excluded_counts["secret_files"] == 8
        assert pack1.excluded_counts["default_dirs"] == 7
        assert pack1.excluded_counts["gitignore"] >= 4
        assert any("secrets.json" in w for w in pack1.warnings)

        with tarfile.open(pack1.archive_path, "r:gz") as tf:
            members = tf.getmembers()
            names = [m.name for m in members]
            assert names == sorted(names)
            assert "app.py" in names
            assert "run.sh" in names
            assert ".env.example" in names
            assert ".env.sample" in names
            assert ".env.template" in names
            assert "important.log" in names
            assert "sub/root_only.txt" in names
            assert "sub/mod.py" in names
            assert "secrets.json" in names

            # Forbidden files and gitignored files must never appear
            for forbidden in (
                ".env",
                ".env.production",
                "tls.pem",
                "tls.key",
                "cert.p12",
                "cert.pfx",
                "id_rsa",
                "id_ed25519",
                "debug.log",
                "root_only.txt",
                "sub/scratch.tmp",
                ".git/ignored.txt",
                "node_modules/ignored.txt",
                ".venv/ignored.txt",
            ):
                assert forbidden not in names

            by_name = {m.name: m for m in members}
            assert by_name["run.sh"].mode == 0o755
            assert by_name["app.py"].mode == 0o644
            for m in members:
                assert m.mtime == 0
                assert m.uid == 0 and m.gid == 0
    finally:
        pack1.archive_path.unlink(missing_ok=True)
        pack2.archive_path.unlink(missing_ok=True)


def test_package_skips_reparse_points_and_enforces_limits(tmp_path: Path, monkeypatch):
    root = tmp_path / "root"
    proj = root / "proj"
    proj.mkdir(parents=True)
    (proj / "keep.py").write_text("ok = True\n", encoding="utf-8")
    junction_like = proj / "fake_junction"
    junction_like.mkdir()
    (junction_like / "secret.txt").write_text("should-skip\n", encoding="utf-8")

    real_lstat = os.lstat

    def _fake_lstat(path, *args, **kwargs):
        st = real_lstat(path, *args, **kwargs)
        if Path(path).name == "fake_junction":
            return SimpleNamespace(
                st_mode=st.st_mode,
                st_size=st.st_size,
                st_file_attributes=0x0400,
            )
        return st

    monkeypatch.setattr(os, "lstat", _fake_lstat)
    pack = package_local_directory(root, "proj")
    try:
        assert pack.excluded_counts["symlinks"] == 1
        with tarfile.open(pack.archive_path, "r:gz") as tf:
            names = tf.getnames()
            assert names == ["keep.py"]
    finally:
        pack.archive_path.unlink(missing_ok=True)

    # Restore real lstat before testing limits
    monkeypatch.undo()
    (proj / "big.bin").write_bytes(b"X" * 2048)
    with pytest.raises(ValueError, match="SNAPSHOT_FILE_TOO_LARGE"):
        package_local_directory(root, "proj", max_file_bytes=1024)
    with pytest.raises(ValueError, match="SNAPSHOT_TOO_MANY_FILES"):
        package_local_directory(root, "proj", max_files=1)
    with pytest.raises(ValueError, match="UNSAFE_PATH"):
        package_local_directory(root, "../escape")

    empty = root / "empty"
    empty.mkdir()
    with pytest.raises(ValueError, match="SNAPSHOT_EMPTY"):
        package_local_directory(root, "empty")


def test_chunked_upload_and_host_agent_snapshot_command(tmp_path: Path):
    root = tmp_path / "code"
    proj = root / "agent-app"
    proj.mkdir(parents=True)
    # Create > 2 KiB compressed content so chunk_size_bytes=512 produces multiple chunks
    (proj / "main.py").write_bytes(os.urandom(3000))
    (proj / "entry.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")

    uploaded_chunks: dict[int, bytes] = {}
    complete_calls: list[dict] = []

    class FakeClient:
        def upload_bytes(self, path: str, data: bytes, *, extra_headers=None, timeout=30.0):
            assert path.startswith("/snapshots/cmd-1/chunks/")
            idx = int(path.rsplit("/", 1)[-1])
            assert extra_headers and extra_headers["X-AOF-Chunk-SHA256"] == hashlib.sha256(data).hexdigest()
            uploaded_chunks[idx] = data
            return {
                "command_id": "cmd-1",
                "chunk_index": idx,
                "received_bytes": len(data),
                "total_staged_bytes": sum(len(v) for v in uploaded_chunks.values()),
            }

        def request(self, path: str, body=None, *, timeout=5.0):
            if path == "/snapshots/cmd-1/complete":
                assert body is not None
                complete_calls.append(body)
                return {
                    "snapshot_id": "snap-123",
                    "content_sha256": body["content_sha256"],
                    "size_bytes": body["size_bytes"],
                    "file_count": body["file_count"],
                    "deduplicated": False,
                    "warnings": body["warnings"],
                }
            raise AssertionError(f"Unexpected path: {path}")

    res = capture_and_upload_snapshot(
        root,
        "agent-app",
        command_id="cmd-1",
        client=FakeClient(),  # type: ignore[arg-type]
        label="local-capture",
        chunk_size_bytes=512,
    )
    assert len(uploaded_chunks) >= 2
    assert len(complete_calls) == 1
    reassembled = b"".join(uploaded_chunks[i] for i in range(len(uploaded_chunks)))
    assert hashlib.sha256(reassembled).hexdigest() == complete_calls[0]["archive_sha256"]
    assert res["snapshot_id"] == "snap-123"
    assert res["file_count"] == 2
    assert "archive_path" not in res

    # Verify HostAgent._command handles SNAPSHOT + TOCTOU expected_directory_self check
    cfg = Config(tmp_path / "state")
    cfg.data.update(
        host_id="host-1",
        workspace_id="ws-1",
        control_plane_url="http://127.0.0.1:18000",
        device_key_id="dk-1",
        device_secret="sec-1",
    )
    cfg.data["roots"]["root-1"] = str(root)
    cfg.save(preserve_disk_roots=False)
    key_id, secret = cfg.directory_identity_key()
    expected_self = directory_identity(
        root, "agent-app", workspace_id="ws-1", key_id=key_id, secret=secret
    )["self"]

    delivered: list[tuple[str, dict]] = []

    class AgentFakeClient(FakeClient):
        def request(self, path: str, body=None, *, timeout=5.0):
            if path.startswith("/commands/") and path.endswith("/result"):
                delivered.append((path, body))
                return {"status": "SUCCEEDED"}
            return super().request(path, body, timeout=timeout)

    class DummyProcess:
        def inspect(self, _ident):
            return "EXITED"

        def check_port_available(self, _addr, _port):
            return True

    agent = HostAgent(cfg, manager=DummyProcess(), client=AgentFakeClient())  # type: ignore[arg-type]
    expires = (datetime.now(UTC) + timedelta(seconds=60)).isoformat()

    # Wrong expected_directory_self must fail with DIRECTORY_IDENTITY_MISMATCH
    agent._command(
        {
            "id": "cmd-bad",
            "host_id": "host-1",
            "command_type": "SNAPSHOT",
            "target_id": "root-uuid",
            "client_run_token": "tok-bad",
            "expires_at": expires,
            "payload_json": {
                "opaque_root_key": "root-1",
                "relative_path": "agent-app",
                "expected_directory_self": "0" * 64,
            },
        }
    )
    assert delivered[-1][1]["status"] == "FAILED"
    assert delivered[-1][1]["error_code"] == "DIRECTORY_IDENTITY_MISMATCH"

    # Correct expected_directory_self succeeds with tiny metadata result_json
    uploaded_chunks.clear()
    complete_calls.clear()
    agent._command(
        {
            "id": "cmd-1",
            "host_id": "host-1",
            "command_type": "SNAPSHOT",
            "target_id": "root-uuid",
            "client_run_token": "tok-ok",
            "expires_at": expires,
            "payload_json": {
                "opaque_root_key": "root-1",
                "relative_path": "agent-app",
                "expected_directory_self": expected_self,
                "label": "before-ci",
                "chunk_size_bytes": 1024,
            },
        }
    )
    assert delivered[-1][1]["status"] == "SUCCEEDED"
    assert delivered[-1][1]["result_json"]["snapshot_id"] == "snap-123"
    assert delivered[-1][1]["result_json"]["mode"] == "snapshot"
