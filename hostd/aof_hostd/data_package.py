"""WAL-safe, jailed local data packager for decoupled CD Data Bootstrap (Layer 3).

Never touches `SourceSnapshot` or untrusted CI. Packages local SQLite databases
via `sqlite3.Connection.backup()` (merging WAL/SHM atomically without locking out
a running local dev app), local vector/JSON directories as jailed PAX `.tar.gz`,
or validated `.sql` / `.sql.gz` dump files.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import os
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
import tarfile
from typing import Literal

DataPayloadKind = Literal["SQLITE_DB", "DIRECTORY_ARCHIVE", "SQL_DUMP"]

DEFAULT_MAX_PACKAGE_BYTES = 256 * 1024 * 1024  # 256 MiB
_SQLITE_MAGIC = b"SQLite format 3\x00"
_FORBIDDEN_NAMES = frozenset({".env", ".env.local", "id_rsa", "id_ed25519", "id_ecdsa"})
_FORBIDDEN_EXTS = frozenset({".pem", ".key", ".p12", ".pfx", ".jks"})


@dataclass(frozen=True)
class DataPackageResult:
    payload_kind: DataPayloadKind
    relative_path: str
    payload_sha256: str
    payload_bytes: int
    file_count: int
    wal_safe_backup: bool
    output_path: str

    def to_dict(self) -> dict:
        return asdict(self)


def _is_forbidden_secret_file(name: str) -> bool:
    low = name.lower()
    if low in _FORBIDDEN_NAMES:
        return True
    if low.startswith(".env.") and not low.endswith((".example", ".sample", ".template")):
        return True
    return any(low.endswith(ext) for ext in _FORBIDDEN_EXTS)


def _jail_source(project_root: Path, relative_path: str) -> tuple[Path, str]:
    cleaned = relative_path.strip().replace("\\", "/")
    if not cleaned or cleaned.startswith("/") or "\x00" in cleaned:
        raise ValueError("UNSAFE_PATH")
    parts = PurePosixPath(cleaned).parts
    if any(p in {"..", ""} for p in parts):
        raise ValueError("UNSAFE_PATH")
    base = project_root.resolve()
    target = (base / Path(*parts)).resolve()
    if not target.is_relative_to(base):
        raise ValueError("UNSAFE_PATH")
    if not target.exists():
        raise ValueError("DATA_SOURCE_NOT_FOUND")
    if target.is_symlink():
        raise ValueError("UNSAFE_PATH")
    if target.is_file() and _is_forbidden_secret_file(target.name):
        raise ValueError("SECRET_FILE_DETECTED")
    return target, "/".join(parts)


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _package_sqlite(source: Path, output_path: Path, max_bytes: int) -> tuple[str, int]:
    if not source.is_file():
        raise ValueError("INVALID_SQLITE_FILE")
    with source.open("rb") as handle:
        header = handle.read(16)
    if header != _SQLITE_MAGIC:
        raise ValueError("INVALID_SQLITE_FILE")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.exists():
        output_path.unlink()
    src_conn = sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True, timeout=15.0)
    dst_conn = sqlite3.connect(str(output_path))
    try:
        src_conn.backup(dst_conn)
    except sqlite3.DatabaseError as exc:
        raise ValueError("INVALID_SQLITE_FILE") from exc
    finally:
        dst_conn.close()
        src_conn.close()
    sha, size = _sha256_file(output_path)
    if size > max_bytes:
        output_path.unlink(missing_ok=True)
        raise ValueError("DATA_PACKAGE_TOO_LARGE")
    return sha, size


def _package_directory(source: Path, output_path: Path, max_bytes: int) -> tuple[str, int, int]:
    if not source.is_dir():
        raise ValueError("DATA_SOURCE_NOT_FOUND")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    base = source.resolve()
    files: list[tuple[str, Path]] = []
    total_raw = 0
    for root, dirs, names in os.walk(base, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d != ".git" and not (Path(root) / d).is_symlink())
        for name in sorted(names):
            full = Path(root) / name
            if full.is_symlink() or _is_forbidden_secret_file(name):
                continue
            rel = full.relative_to(base).as_posix()
            st = full.stat()
            total_raw += st.st_size
            if total_raw > max_bytes * 4:
                raise ValueError("DATA_PACKAGE_TOO_LARGE")
            files.append((rel, full))
    if not files:
        raise ValueError("DATA_SOURCE_EMPTY")
    with tarfile.open(output_path, "w:gz", format=tarfile.PAX_FORMAT) as tar:
        for rel, full in files:
            info = tar.gettarinfo(str(full), arcname=rel)
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            with full.open("rb") as handle:
                tar.addfile(info, handle)
    sha, size = _sha256_file(output_path)
    if size > max_bytes:
        output_path.unlink(missing_ok=True)
        raise ValueError("DATA_PACKAGE_TOO_LARGE")
    return sha, size, len(files)


def _package_sql_dump(source: Path, output_path: Path, max_bytes: int) -> tuple[str, int]:
    if not source.is_file():
        raise ValueError("DATA_SOURCE_NOT_FOUND")
    low = source.name.lower()
    if not (low.endswith(".sql") or low.endswith(".sql.gz")):
        raise ValueError("INVALID_SQL_DUMP")
    if source.stat().st_size > max_bytes:
        raise ValueError("DATA_PACKAGE_TOO_LARGE")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, output_path)
    return _sha256_file(output_path)


def package_local_data(
    project_root: Path,
    relative_path: str,
    payload_kind: DataPayloadKind,
    output_path: Path,
    *,
    max_bytes: int = DEFAULT_MAX_PACKAGE_BYTES,
) -> DataPackageResult:
    """Package local operational data cleanly for Layer 3 Data Bootstrap."""
    source, norm_rel = _jail_source(project_root, relative_path)
    if payload_kind == "SQLITE_DB":
        sha, size = _package_sqlite(source, output_path, max_bytes)
        return DataPackageResult(
            payload_kind=payload_kind,
            relative_path=norm_rel,
            payload_sha256=sha,
            payload_bytes=size,
            file_count=1,
            wal_safe_backup=True,
            output_path=str(output_path),
        )
    if payload_kind == "DIRECTORY_ARCHIVE":
        sha, size, count = _package_directory(source, output_path, max_bytes)
        return DataPackageResult(
            payload_kind=payload_kind,
            relative_path=norm_rel,
            payload_sha256=sha,
            payload_bytes=size,
            file_count=count,
            wal_safe_backup=False,
            output_path=str(output_path),
        )
    if payload_kind == "SQL_DUMP":
        sha, size = _package_sql_dump(source, output_path, max_bytes)
        return DataPackageResult(
            payload_kind=payload_kind,
            relative_path=norm_rel,
            payload_sha256=sha,
            payload_bytes=size,
            file_count=1,
            wal_safe_backup=False,
            output_path=str(output_path),
        )
    raise ValueError("UNSUPPORTED_PAYLOAD_KIND")
