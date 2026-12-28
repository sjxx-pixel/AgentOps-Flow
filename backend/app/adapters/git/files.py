from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from fnmatch import fnmatchcase
import hashlib
from pathlib import PurePosixPath
import re
from typing import Protocol

from app.adapters.protocols import (
    Branch,
    Commit,
    ConnectionStatus,
    Page,
    PageRequest,
    SourceFile,
    T,
)
from app.core.errors import ServiceError, missing

MAX_FILE_BYTES = 256 * 1024
MAX_FILES = 64
SHA_PATTERN = r"[0-9a-f]{40}(?:[0-9a-f]{24})?"
MANIFESTS = (
    "pyproject.toml",
    "requirements*.txt",
    "Pipfile",
    "poetry.lock",
    "uv.lock",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "Dockerfile*",
    "docker-compose*.y*ml",
    "compose*.y*ml",
    "Jenkinsfile",
    "pytest.ini",
    "vitest.config.*",
    "vite.config.*",
)
NAME_ONLY_MANIFESTS = frozenset(
    {"package-lock.json", "pnpm-lock.yaml", "yarn.lock", "poetry.lock", "uv.lock"}
)
SOURCE_DIRS = {"app", "src", "tests", "eval"}
SOURCE_SUFFIXES = {".py", ".ts", ".tsx", ".js", ".jsx", ".json", ".jsonl"}
IGNORED_DIRS = {"node_modules", "vendor", "__pycache__", "dist", "build"}


@dataclass(frozen=True)
class Blob:
    path: str
    oid: str
    size: int | None


@dataclass(frozen=True)
class TreeSnapshot:
    tree_sha: str
    entries: dict[str, tuple[str, Blob]]


@dataclass(frozen=True)
class ManifestScan:
    files: tuple[SourceFile, ...]
    truncated: bool


@dataclass(frozen=True)
class JenkinsfileSnapshot:
    exists: bool
    content: bytes | None = None


class GitRepository(Protocol):
    def test_connection(self) -> ConnectionStatus: ...
    def branches(self, page: PageRequest) -> Page[Branch]: ...
    def branch_head(self, branch: str) -> str: ...
    def commits(self, branch: str, page: PageRequest) -> Page[Commit]: ...
    def scan(self, sha: str) -> ManifestScan: ...
    def jenkinsfile(self, sha: str, *, read: bool) -> JenkinsfileSnapshot: ...
    def read_file(self, sha: str, relpath: str) -> bytes | None: ...
    def read_blob(self, blob: Blob) -> bytes | None: ...
    def tree_snapshot(
        self, sha: str, *, expected_direct_parent: str | None = None
    ) -> TreeSnapshot: ...


def invalid_repository() -> ServiceError:
    return ServiceError(422, "VALIDATION_ERROR", "Repository or Credential rejected")


def unavailable() -> ServiceError:
    return ServiceError(503, "DEPENDENCY_UNAVAILABLE", "Git provider unavailable")


def source_changed() -> ServiceError:
    return ServiceError(
        409, "SOURCE_CHANGED", "Candidate does not match the pinned source"
    )


def host_not_allowed(
    message: str = "Git host is not allowed by workspace network policy",
) -> ServiceError:
    return ServiceError(422, "HOST_NOT_ALLOWED", message)


def validate_sha(sha: str) -> str:
    if not re.fullmatch(SHA_PATTERN, sha):
        raise ServiceError(422, "VALIDATION_ERROR", "A full commit SHA is required")
    return sha


def validate_branch_name(branch: str) -> str:
    if (
        not branch
        or any(ord(ch) < 33 or ord(ch) == 127 for ch in branch)
        or branch in {".", ".."}
        or branch.startswith("-")
        or ".." in branch
        or "\\" in branch
    ):
        raise missing()
    return branch


def normalize_relpath(relpath: str) -> str:
    normalized = relpath
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized.lstrip("/")


def canonical_tree_digest(entries: dict[str, tuple[str, Blob]]) -> str:
    hasher = hashlib.sha256()
    for path in sorted(entries):
        mode, blob = entries[path]
        hasher.update(f"{mode} {blob.oid}\t{path}\0".encode("utf-8"))
    return hasher.hexdigest()


def parse_commit_object(raw: bytes) -> tuple[str, list[str]]:
    """Parse tree SHA and exact parent SHAs from raw `git cat-file commit` output."""
    header_bytes = raw.split(b"\n\n", 1)[0]
    tree_sha: str | None = None
    parents: list[str] = []
    for line in header_bytes.decode("utf-8", errors="replace").splitlines():
        if line.startswith("tree "):
            tree_sha = validate_sha(line[5:].strip())
        elif line.startswith("parent "):
            parents.append(validate_sha(line[7:].strip()))
    if tree_sha is None:
        raise unavailable()
    return tree_sha, parents


def parse_ls_tree_blobs(raw: bytes) -> list[Blob]:
    blobs: list[Blob] = []
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        header, filename = entry.split(b"\t", 1)
        mode, kind, oid, size_b = header.split()
        if mode in {b"100644", b"100755"} and kind == b"blob":
            size = int(size_b) if size_b.isdigit() else None
            blobs.append(Blob(filename.decode(errors="replace"), oid.decode(), size))
    return blobs


def parse_ls_tree_entries(raw: bytes) -> dict[str, tuple[str, Blob]]:
    entries: dict[str, tuple[str, Blob]] = {}
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        header, filename = entry.split(b"\t", 1)
        mode_b, kind_b, oid_b, size_b = header.split()
        if kind_b == b"tree":
            continue
        mode = mode_b.decode()
        path = filename.decode(errors="replace")
        oid = validate_sha(oid_b.decode())
        size = int(size_b) if size_b.isdigit() else None
        if path in entries:
            raise source_changed()
        if mode == "100644" and kind_b != b"blob":
            raise source_changed()
        entries[path] = (mode, Blob(path, oid, size))
    return entries


def parse_git_log(raw: bytes) -> list[Commit]:
    fields = raw.decode(errors="replace").split("\0")
    commits = [
        Commit(validate_sha(sha), subject, datetime.fromisoformat(date))
        for sha, date, subject in zip(
            fields[0::3], fields[1::3], fields[2::3], strict=False
        )
        if sha
    ]
    commits.sort(key=lambda item: (-item.time.timestamp(), item.sha))
    return commits


def paginate(items: list[T], page: PageRequest) -> Page[T]:
    start = (page.page - 1) * page.page_size
    return Page(
        tuple(items[start : start + page.page_size]),
        len(items),
        page.page,
        page.page_size,
    )


def is_candidate(path: str) -> bool:
    if path == ".python-version":
        return True
    parts = path.split("/")
    if any(
        not part or part.startswith(".") or part in IGNORED_DIRS or "\\" in part
        for part in parts
    ):
        return False
    if len(parts) <= 3 and any(
        fnmatchcase(parts[-1], pattern) for pattern in MANIFESTS
    ):
        return True
    suffix = PurePosixPath(path).suffix
    if len(parts) == 1:
        return suffix in SOURCE_SUFFIXES - {".json"}
    return (
        len(parts) <= 8
        and bool(SOURCE_DIRS.intersection(parts[:-1]))
        and suffix in SOURCE_SUFFIXES
    )


def _is_priority_manifest(path: str) -> bool:
    if path == ".python-version":
        return True
    parts = path.split("/")
    return len(parts) <= 3 and any(
        fnmatchcase(parts[-1], pattern) for pattern in MANIFESTS
    )


def scan_files(
    blobs: Iterable[Blob], read: Callable[[Blob], bytes | None], truncated: bool = False
) -> ManifestScan:
    files: list[SourceFile] = []
    reads = 0
    ordered = sorted(
        blobs,
        key=lambda item: (0 if _is_priority_manifest(item.path) else 1, item.path),
    )
    for blob in ordered:
        if not is_candidate(blob.path):
            continue
        name = PurePosixPath(blob.path).name
        if name in NAME_ONLY_MANIFESTS:
            if reads == MAX_FILES:
                truncated = True
                break
            reads += 1
            files.append(SourceFile(blob.path, b""))
            continue
        if blob.size is not None and blob.size > MAX_FILE_BYTES:
            truncated = True
            continue
        if reads == MAX_FILES:
            truncated = True
            break
        content = read(blob)
        reads += 1
        if content is None or len(content) > MAX_FILE_BYTES:
            truncated = True
            continue
        files.append(SourceFile(blob.path, content))
    files.sort(key=lambda item: item.path)
    return ManifestScan(tuple(files), truncated)
