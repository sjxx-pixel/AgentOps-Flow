"""Tests for WAL-safe, jailed Layer 3 local data packaging in hostd."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import tarfile

import pytest

from aof_hostd.data_package import package_local_data


def test_package_sqlite_wal_safe_captures_uncheckpointed_wal_rows(tmp_path: Path):
    proj = tmp_path / "proj"
    db_dir = proj / "data"
    db_dir.mkdir(parents=True)
    db_path = db_dir / "app.sqlite3"

    # Open in WAL mode and keep connection open with uncheckpointed rows
    live = sqlite3.connect(str(db_path))
    live.execute("PRAGMA journal_mode=WAL")
    live.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
    live.execute("INSERT INTO items VALUES (1, 'alpha')")
    live.execute("INSERT INTO items VALUES (2, '中文记录')")
    live.commit()

    out_path = tmp_path / "staging" / "packaged.sqlite3"
    try:
        res = package_local_data(proj, "data/app.sqlite3", "SQLITE_DB", out_path)
    finally:
        live.close()

    assert res.wal_safe_backup is True
    assert res.payload_bytes > 0
    assert len(res.payload_sha256) == 64

    verify = sqlite3.connect(str(out_path))
    rows = verify.execute("SELECT id, name FROM items ORDER BY id").fetchall()
    verify.close()
    assert rows == [(1, "alpha"), (2, "中文记录")]


def test_package_directory_skips_secrets_and_rejects_traversal(tmp_path: Path):
    proj = tmp_path / "proj"
    vec_dir = proj / "vector_store"
    vec_dir.mkdir(parents=True)
    (vec_dir / "index.json").write_text('{"docs": 3}', encoding="utf-8")
    (vec_dir / ".env").write_text("SECRET=should-never-enter", encoding="utf-8")
    (vec_dir / "private.key").write_text("PRIVATE KEY", encoding="utf-8")

    out_tar = tmp_path / "staging" / "vec.tar.gz"
    res = package_local_data(proj, "vector_store", "DIRECTORY_ARCHIVE", out_tar)
    assert res.file_count == 1
    with tarfile.open(out_tar, "r:gz") as tar:
        names = tar.getnames()
    assert names == ["index.json"]

    with pytest.raises(ValueError, match="UNSAFE_PATH"):
        package_local_data(proj, "../outside", "DIRECTORY_ARCHIVE", out_tar)

    (proj / ".env").write_text("API_KEY=123", encoding="utf-8")
    with pytest.raises(ValueError, match="SECRET_FILE_DETECTED"):
        package_local_data(proj, ".env", "SQL_DUMP", tmp_path / "out.sql")
