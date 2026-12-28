"""Safe local-folder packaging and 4 MiB chunked upload for aof-hostd SNAPSHOT commands."""

from __future__ import annotations

from dataclasses import dataclass
import gzip
import hashlib
import os
from pathlib import Path
import re
import stat
import tarfile
import tempfile
from typing import Any

from .client import Client, RequestError
from .discovery import jailed

DEFAULT_MAX_COMPRESSED_BYTES = 50 * 1024 * 1024
DEFAULT_MAX_UNCOMPRESSED_BYTES = 200 * 1024 * 1024
DEFAULT_MAX_FILES = 10_000
DEFAULT_MAX_FILE_BYTES = 16 * 1024 * 1024
DEFAULT_CHUNK_SIZE_BYTES = 4 * 1024 * 1024
MAX_PATH_LENGTH = 512
MAX_DEPTH = 32
_MAX_WARNINGS = 32
_COPY_BUF_BYTES = 65536

DEFAULT_EXCLUDED_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "build",
        ".next",
        ".nuxt",
        "target",
    }
)
_ALLOWED_ENV_TEMPLATES = frozenset({".env.example", ".env.sample", ".env.template"})
_SECRET_EXACT_NAMES = frozenset({"id_rsa", "id_ed25519"})
_SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx")
_SOFT_WARNING_NAMES = frozenset({"secrets.json", "credentials.json", "secret.json"})


@dataclass(frozen=True)
class SnapshotPackage:
    archive_path: Path
    archive_sha256: str
    size_bytes: int
    file_count: int
    uncompressed_bytes: int
    excluded_counts: dict[str, int]
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class _GitIgnoreRule:
    regex: re.Pattern[str]
    negated: bool
    dir_only: bool
    anchored: bool
    base_prefix: str


def is_secret_filename(name: str) -> bool:
    low = name.casefold()
    if low in _ALLOWED_ENV_TEMPLATES:
        return False
    if low == ".env" or low.startswith(".env."):
        return True
    if low in _SECRET_EXACT_NAMES:
        return True
    return any(low.endswith(ext) for ext in _SECRET_SUFFIXES)


def _is_reparse_or_symlink(info: os.stat_result) -> bool:
    return bool(
        stat.S_ISLNK(info.st_mode)
        or (getattr(info, "st_file_attributes", 0) & 0x0400)
    )


def _glob_to_regex(pattern: str) -> str:
    """Translate a gitignore glob pattern (no trailing slash) into an anchored regex."""
    out: list[str] = ["^"]
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\" and i + 1 < n:
            out.append(re.escape(pattern[i + 1]))
            i += 2
            continue
        if pattern[i : i + 3] == "**/":
            out.append("(?:.*/)?")
            i += 3
            continue
        if pattern[i : i + 3] == "/**":
            if i + 3 == n:
                out.append("(?:/.*)?")
                i += 3
                continue
            if pattern[i + 3] == "/":
                out.append("(?:/|/.*/)")
                i += 4
                continue
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                out.append(".*")
                i += 2
            else:
                out.append("[^/]*")
                i += 1
            continue
        if ch == "?":
            out.append("[^/]")
            i += 1
            continue
        if ch == "[":
            end = pattern.find("]", i + 1)
            if end != -1:
                body = pattern[i + 1 : end]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append(f"[{body}]")
                i = end + 1
                continue
        out.append(re.escape(ch))
        i += 1
    out.append("$")
    return "".join(out)


def _strip_unescaped_trailing_spaces(line: str) -> str:
    end = len(line)
    while end > 0 and line[end - 1] == " ":
        slashes = 0
        pos = end - 2
        while pos >= 0 and line[pos] == "\\":
            slashes += 1
            pos -= 1
        if slashes % 2 == 1:
            break
        end -= 1
    return line[:end]


def parse_gitignore_lines(lines: list[str], base_prefix: str = "") -> list[_GitIgnoreRule]:
    rules: list[_GitIgnoreRule] = []
    for raw in lines:
        line = _strip_unescaped_trailing_spaces(raw.rstrip("\r\n"))
        if not line or line.startswith("#"):
            continue
        negated = False
        if line.startswith("!"):
            negated = True
            line = line[1:]
        elif line.startswith(("\\#", "\\!")):
            line = line[1:]
        if not line:
            continue
        dir_only = line.endswith("/")
        if dir_only:
            line = line.rstrip("/")
        if not line:
            continue
        anchored = line.startswith("/") or "/" in line
        if line.startswith("/"):
            line = line[1:]
        if not line:
            continue
        try:
            compiled = re.compile(_glob_to_regex(line))
        except re.error:
            continue
        rules.append(
            _GitIgnoreRule(
                regex=compiled,
                negated=negated,
                dir_only=dir_only,
                anchored=anchored,
                base_prefix=base_prefix,
            )
        )
    return rules


def _load_gitignore(directory: Path, base_prefix: str) -> list[_GitIgnoreRule]:
    gi_path = directory / ".gitignore"
    try:
        st = os.lstat(gi_path)
    except OSError:
        return []
    if _is_reparse_or_symlink(st) or not stat.S_ISREG(st.st_mode) or st.st_size > 256 * 1024:
        return []
    try:
        text = gi_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []
    return parse_gitignore_lines(text.splitlines(), base_prefix=base_prefix)


def _is_gitignored(
    rel_posix: str, *, is_dir: bool, rules: list[_GitIgnoreRule]
) -> bool:
    ignored = False
    for rule in rules:
        if rule.dir_only and not is_dir:
            continue
        if rule.base_prefix:
            prefix = rule.base_prefix + "/"
            if not rel_posix.startswith(prefix):
                continue
            sub_path = rel_posix[len(prefix) :]
        else:
            sub_path = rel_posix
        candidate = sub_path if rule.anchored else sub_path.rsplit("/", 1)[-1]
        if rule.regex.match(candidate):
            ignored = not rule.negated
    return ignored


class _SnapshotCollector:
    def __init__(
        self,
        base_dir: Path,
        *,
        max_files: int,
        max_file_bytes: int,
        max_uncompressed_bytes: int,
    ) -> None:
        self.base_dir = base_dir
        self.base_real = Path(os.path.realpath(base_dir, strict=True))
        self.max_files = max_files
        self.max_file_bytes = max_file_bytes
        self.max_uncompressed_bytes = max_uncompressed_bytes
        self.entries: list[tuple[str, Path]] = []
        self.seen_folded: set[str] = set()
        self.total_uncompressed = 0
        self.excluded_counts: dict[str, int] = {
            "default_dirs": 0,
            "secret_files": 0,
            "gitignore": 0,
            "symlinks": 0,
        }
        self.warnings: list[str] = []

    def _record_warning(self, message: str) -> None:
        if len(self.warnings) < _MAX_WARNINGS:
            self.warnings.append(message)

    def _check_real_inside_base(self, path: Path) -> bool:
        try:
            real = Path(os.path.realpath(path, strict=True))
            return real.is_relative_to(self.base_real)
        except OSError:
            return False

    def walk(self, directory: Path, rel_prefix: str, depth: int, rules: list[_GitIgnoreRule]) -> None:
        if depth > MAX_DEPTH:
            raise ValueError("UNSAFE_PATH")
        local_rules = _load_gitignore(directory, rel_prefix)
        active_rules = [*rules, *local_rules] if local_rules else rules
        try:
            with os.scandir(directory) as scanner:
                children = sorted(scanner, key=lambda e: e.name)
        except OSError:
            return
        for entry in children:
            self._visit_entry(entry, rel_prefix, depth, active_rules)

    def _visit_entry(
        self,
        entry: os.DirEntry[str],
        rel_prefix: str,
        depth: int,
        rules: list[_GitIgnoreRule],
    ) -> None:
        name = entry.name
        if not name or "\\" in name or "/" in name or "\x00" in name or any(ord(c) < 32 for c in name):
            raise ValueError("UNSAFE_PATH")
        path = Path(entry.path)
        try:
            st = os.lstat(path)
        except OSError:
            return
        if _is_reparse_or_symlink(st):
            self.excluded_counts["symlinks"] += 1
            return
        rel_posix = f"{rel_prefix}/{name}" if rel_prefix else name
        if len(rel_posix) > MAX_PATH_LENGTH:
            raise ValueError("UNSAFE_PATH")
        if stat.S_ISDIR(st.st_mode):
            if name.casefold() in DEFAULT_EXCLUDED_DIRS:
                self.excluded_counts["default_dirs"] += 1
                return
            if _is_gitignored(rel_posix, is_dir=True, rules=rules):
                self.excluded_counts["gitignore"] += 1
                return
            if not self._check_real_inside_base(path):
                self.excluded_counts["symlinks"] += 1
                return
            self.walk(path, rel_posix, depth + 1, rules)
            return
        if not stat.S_ISREG(st.st_mode):
            self.excluded_counts["symlinks"] += 1
            return
        if is_secret_filename(name):
            self.excluded_counts["secret_files"] += 1
            return
        if _is_gitignored(rel_posix, is_dir=False, rules=rules):
            self.excluded_counts["gitignore"] += 1
            return
        self._register_file(rel_posix, name, path, st)

    def _register_file(
        self, rel_posix: str, name: str, path: Path, st: os.stat_result
    ) -> None:
        if not self._check_real_inside_base(path):
            self.excluded_counts["symlinks"] += 1
            return
        folded = rel_posix.casefold()
        if folded in self.seen_folded:
            raise ValueError("SNAPSHOT_CASE_COLLISION")
        self.seen_folded.add(folded)
        if len(self.entries) >= self.max_files:
            raise ValueError("SNAPSHOT_TOO_MANY_FILES")
        if st.st_size > self.max_file_bytes:
            raise ValueError("SNAPSHOT_FILE_TOO_LARGE")
        if self.total_uncompressed + st.st_size > self.max_uncompressed_bytes:
            raise ValueError("SNAPSHOT_UNCOMPRESSED_TOO_LARGE")
        if name.casefold() in _SOFT_WARNING_NAMES:
            self._record_warning(
                f"Included '{rel_posix}' (soft secret-like filename); verify no live secrets are stored."
            )
        self.total_uncompressed += st.st_size
        self.entries.append((rel_posix, path))


def _write_canonical_tar_gz(
    entries: list[tuple[str, Path]],
    archive_path: Path,
    *,
    max_file_bytes: int,
    max_uncompressed_bytes: int,
) -> int:
    """Write a deterministic POSIX .tar.gz streamed to disk; return actual uncompressed bytes."""
    total_written = 0
    sorted_entries = sorted(entries, key=lambda item: item[0])
    with archive_path.open("wb") as raw_out:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_out, mtime=0) as gz:
            with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tf:
                for rel_posix, file_path in sorted_entries:
                    st = os.lstat(file_path)
                    if _is_reparse_or_symlink(st) or not stat.S_ISREG(st.st_mode):
                        raise ValueError("UNSAFE_PATH")
                    with file_path.open("rb") as fh:
                        fst = os.fstat(fh.fileno())
                        size = fst.st_size
                        if size > max_file_bytes:
                            raise ValueError("SNAPSHOT_FILE_TOO_LARGE")
                        if total_written + size > max_uncompressed_bytes:
                            raise ValueError("SNAPSHOT_UNCOMPRESSED_TOO_LARGE")
                        head = fh.read(2)
                        fh.seek(0)
                        is_exec = (
                            (os.name != "nt" and bool(fst.st_mode & 0o111))
                            or head == b"#!"
                        )
                        info = tarfile.TarInfo(name=rel_posix)
                        info.size = size
                        info.mtime = 0
                        info.uid = 0
                        info.gid = 0
                        info.uname = ""
                        info.gname = ""
                        info.mode = 0o755 if is_exec else 0o644
                        tf.addfile(info, fh)
                        total_written += size
    return total_written


def _sha256_file(path: Path) -> tuple[str, int]:
    hasher = hashlib.sha256()
    total = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(_COPY_BUF_BYTES)
            if not chunk:
                break
            hasher.update(chunk)
            total += len(chunk)
    return hasher.hexdigest(), total


def package_local_directory(
    root: Path,
    relative_path: str = ".",
    *,
    max_compressed_bytes: int = DEFAULT_MAX_COMPRESSED_BYTES,
    max_uncompressed_bytes: int = DEFAULT_MAX_UNCOMPRESSED_BYTES,
    max_files: int = DEFAULT_MAX_FILES,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    temp_dir: Path | None = None,
) -> SnapshotPackage:
    """Safely walk a jailed local directory and emit a deterministic POSIX .tar.gz temp file."""
    target_dir = jailed(root, relative_path, directory=True)
    collector = _SnapshotCollector(
        target_dir,
        max_files=max_files,
        max_file_bytes=max_file_bytes,
        max_uncompressed_bytes=max_uncompressed_bytes,
    )
    collector.walk(target_dir, "", 0, [])
    if not collector.entries:
        raise ValueError("SNAPSHOT_EMPTY")

    fd, tmp_name = tempfile.mkstemp(
        prefix="aof-hostd-snap-",
        suffix=".tar.gz",
        dir=str(temp_dir) if temp_dir is not None else None,
    )
    os.close(fd)
    archive_path = Path(tmp_name)
    try:
        uncompressed = _write_canonical_tar_gz(
            collector.entries,
            archive_path,
            max_file_bytes=max_file_bytes,
            max_uncompressed_bytes=max_uncompressed_bytes,
        )
        archive_sha256, size_bytes = _sha256_file(archive_path)
        if size_bytes > max_compressed_bytes:
            raise ValueError("SNAPSHOT_ARCHIVE_TOO_LARGE")
        return SnapshotPackage(
            archive_path=archive_path,
            archive_sha256=archive_sha256,
            size_bytes=size_bytes,
            file_count=len(collector.entries),
            uncompressed_bytes=uncompressed,
            excluded_counts=collector.excluded_counts,
            warnings=tuple(collector.warnings),
        )
    except Exception:
        archive_path.unlink(missing_ok=True)
        raise


def capture_and_upload_snapshot(
    root: Path,
    relative_path: str,
    *,
    command_id: str,
    client: Client,
    label: str | None = None,
    max_compressed_bytes: int = DEFAULT_MAX_COMPRESSED_BYTES,
    max_uncompressed_bytes: int = DEFAULT_MAX_UNCOMPRESSED_BYTES,
    max_files: int = DEFAULT_MAX_FILES,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    chunk_size_bytes: int = DEFAULT_CHUNK_SIZE_BYTES,
) -> dict[str, Any]:
    """Package local folder and upload in <= 4 MiB chunks over the Companion API."""
    pack = package_local_directory(
        root,
        relative_path,
        max_compressed_bytes=max_compressed_bytes,
        max_uncompressed_bytes=max_uncompressed_bytes,
        max_files=max_files,
        max_file_bytes=max_file_bytes,
    )
    try:
        chunk_index = 0
        with pack.archive_path.open("rb") as fh:
            while True:
                chunk = fh.read(chunk_size_bytes)
                if not chunk:
                    break
                chunk_sha = hashlib.sha256(chunk).hexdigest()
                client.upload_bytes(
                    f"/snapshots/{command_id}/chunks/{chunk_index}",
                    chunk,
                    extra_headers={"X-AOF-Chunk-SHA256": chunk_sha},
                    timeout=30.0,
                )
                chunk_index += 1
        complete_body: dict[str, Any] = {
            "total_chunks": chunk_index,
            "content_sha256": pack.archive_sha256,
            "archive_sha256": pack.archive_sha256,
            "label": label,
            "file_count": pack.file_count,
            "size_bytes": pack.size_bytes,
            "excluded_counts": dict(pack.excluded_counts),
            "warnings": list(pack.warnings),
            "dedup_reuse": False,
        }
        completed = client.request(
            f"/snapshots/{command_id}/complete",
            complete_body,
            timeout=60.0,
        )
    except RequestError as exc:
        if exc.status in {401, 403}:
            raise
        if "SECRET_FILE_DETECTED" in exc.message:
            raise ValueError("SECRET_FILE_DETECTED") from None
        raise ValueError("SNAPSHOT_UPLOAD_FAILED") from None
    finally:
        pack.archive_path.unlink(missing_ok=True)

    return {
        "mode": "snapshot",
        "snapshot_id": completed["snapshot_id"],
        "content_sha256": completed["content_sha256"],
        "size_bytes": completed["size_bytes"],
        "file_count": completed["file_count"],
        "deduplicated": bool(completed.get("deduplicated", False)),
        "excluded_counts": dict(pack.excluded_counts),
        "warnings": list(completed.get("warnings") or pack.warnings),
    }
