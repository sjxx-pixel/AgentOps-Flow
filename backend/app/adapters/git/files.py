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
    "Pipfile.lock",
    "poetry.lock",
    "uv.lock",
    "pdm.lock",
    "setup.py",
    "setup.cfg",
    "environment.y*ml",
    "conda.y*ml",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "pnpm-workspace.yaml",
    "yarn.lock",
    "bun.lock",
    "bun.lockb",
    "turbo.json",
    "nx.json",
    "lerna.json",
    "Dockerfile*",
    "*.dockerfile",
    "docker-compose*.y*ml",
    "compose*.y*ml",
    "Jenkinsfile",
    "pytest.ini",
    "tox.ini",
    "vitest.config.*",
    "jest.config.*",
    "playwright.config.*",
    "vite.config.*",
)
NAME_ONLY_MANIFESTS = frozenset(
    {
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "bun.lock",
        "bun.lockb",
        "poetry.lock",
        "uv.lock",
        "pdm.lock",
        "Pipfile.lock",
    }
)
SOURCE_DIRS = {
    "app",
    "apps",
    "api",
    "src",
    "backend",
    "server",
    "services",
    "packages",
    "agents",
    "libs",
    "modules",
    "workers",
    "routers",
    "routes",
    "web",
    "frontend",
    "client",
    "ui",
    "tests",
    "test",
    "eval",
    "deploy",
    "docker",
    "containers",
    "cmd",
    "pkg",
}
SOURCE_SUFFIXES = {".py", ".ts", ".tsx", ".js", ".jsx", ".json", ".jsonl"}
IGNORED_DIRS = {
    "node_modules",
    "vendor",
    "__pycache__",
    "dist",
    "build",
    ".git",
    ".venv",
    "venv",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".next",
    ".nuxt",
}
_STRUCTURAL_DIR_MARKERS = frozenset(
    {
        "__init__.py",
        "__main__.py",
        "package.json",
        "pyproject.toml",
        "requirements.txt",
        "conftest.py",
        "pytest.ini",
        "main.py",
        "app.py",
        "server.py",
        "api.py",
        "wsgi.py",
        "asgi.py",
    }
)
_HIGH_SIGNAL_FILENAMES = frozenset(
    {
        "main.py",
        "app.py",
        "server.py",
        "api.py",
        "wsgi.py",
        "asgi.py",
        "__main__.py",
        "health.py",
        "healthz.py",
        "status.py",
        "system.py",
        "conftest.py",
        "index.ts",
        "index.js",
        "server.ts",
        "server.js",
        "app.ts",
        "app.js",
        "main.ts",
        "main.js",
    }
)
_TEST_DIR_NAMES = frozenset({"tests", "test", "__tests__"})
_TEST_REPRESENTATIVE_CAP = 6
_EVAL_REPRESENTATIVE_CAP = 4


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


def _has_invalid_segment(parts: list[str]) -> bool:
    return any(
        not part or part.startswith(".") or part in IGNORED_DIRS or "\\" in part
        for part in parts
    )


def discover_source_dirs(blobs: Iterable[Blob]) -> set[str]:
    """Structurally discover package/app/test directories from repository tree markers."""
    discovered: set[str] = set()
    for blob in blobs:
        parts = blob.path.split("/")
        if len(parts) < 2 or _has_invalid_segment(parts):
            continue
        name = parts[-1]
        if len(parts) == 2 and name in _STRUCTURAL_DIR_MARKERS:
            discovered.add(parts[0])
        elif len(parts) == 3 and name in _STRUCTURAL_DIR_MARKERS:
            discovered.add(parts[0])
            discovered.add(f"{parts[0]}/{parts[1]}")
    return discovered


def _matches_manifest(filename: str) -> bool:
    low = filename.lower()
    return any(
        fnmatchcase(filename, pattern) or fnmatchcase(low, pattern.lower())
        for pattern in MANIFESTS
    )


def is_candidate(
    path: str, extra_source_dirs: set[str] | frozenset[str] | None = None
) -> bool:
    if path == ".python-version":
        return True
    parts = path.split("/")
    if _has_invalid_segment(parts):
        return False
    if len(parts) <= 4 and _matches_manifest(parts[-1]):
        return True
    suffix = PurePosixPath(path).suffix
    if len(parts) == 1:
        return suffix in SOURCE_SUFFIXES - {".json"}
    if len(parts) > 8 or suffix not in SOURCE_SUFFIXES:
        return False
    if SOURCE_DIRS.intersection(parts[:-1]):
        return True
    if not extra_source_dirs:
        return False
    if extra_source_dirs.intersection(parts[:-1]):
        return True
    return len(parts) >= 3 and f"{parts[0]}/{parts[1]}" in extra_source_dirs


def _is_priority_manifest(path: str) -> bool:
    if path == ".python-version":
        return True
    parts = path.split("/")
    return len(parts) <= 4 and _matches_manifest(parts[-1])


def _is_test_source(path: str) -> bool:
    parts = path.split("/")
    name = parts[-1].lower()
    if _TEST_DIR_NAMES.intersection(parts[:-1]):
        return True
    return (
        name.startswith("test_")
        or name.endswith("_test.py")
        or ".test." in name
        or ".spec." in name
    )


def _is_high_signal_source(path: str) -> bool:
    parts = path.split("/")
    if len(parts) == 1:
        return PurePosixPath(path).suffix in {".py", ".ts", ".tsx", ".js", ".jsx"}
    return len(parts) <= 4 and parts[-1].lower() in _HIGH_SIGNAL_FILENAMES


def _interleave_by_top_dir(blobs: list[Blob]) -> list[Blob]:
    """Round-robin across top-level directories (shallowest first) to prevent early truncation."""
    buckets: dict[str, list[Blob]] = {}
    for blob in blobs:
        top = blob.path.split("/", 1)[0]
        buckets.setdefault(top, []).append(blob)
    for items in buckets.values():
        items.sort(key=lambda b: (b.path.count("/"), b.path))
    ordered_keys = sorted(buckets)
    result: list[Blob] = []
    idx = 0
    while True:
        added = False
        for key in ordered_keys:
            group = buckets[key]
            if idx < len(group):
                result.append(group[idx])
                added = True
        if not added:
            break
        idx += 1
    return result


def order_scan_candidates(blobs: Iterable[Blob]) -> list[Blob]:
    """Order candidate blobs by manifest/entrypoint/test priority + round-robin package coverage."""
    blob_list = list(blobs)
    extra_dirs = discover_source_dirs(blob_list)
    candidates = [b for b in blob_list if is_candidate(b.path, extra_dirs)]

    tier0: list[Blob] = []
    tier1: list[Blob] = []
    test_pool: list[Blob] = []
    eval_pool: list[Blob] = []
    general_pool: list[Blob] = []
    for blob in candidates:
        parts = blob.path.split("/")
        if _is_priority_manifest(blob.path):
            tier0.append(blob)
        elif _is_high_signal_source(blob.path):
            tier1.append(blob)
        elif _is_test_source(blob.path):
            test_pool.append(blob)
        elif "eval" in parts[:-1]:
            eval_pool.append(blob)
        else:
            general_pool.append(blob)

    tier0.sort(key=lambda b: (b.path.count("/"), b.path))
    tier1.sort(key=lambda b: (b.path.count("/"), b.path))
    test_pool.sort(key=lambda b: (b.path.count("/"), b.path))
    eval_pool.sort(key=lambda b: (b.path.count("/"), b.path))

    tier2_tests = test_pool[:_TEST_REPRESENTATIVE_CAP]
    tier2_eval = eval_pool[:_EVAL_REPRESENTATIVE_CAP]
    remainder = [
        *general_pool,
        *test_pool[_TEST_REPRESENTATIVE_CAP:],
        *eval_pool[_EVAL_REPRESENTATIVE_CAP:],
    ]
    return [*tier0, *tier1, *tier2_tests, *tier2_eval, *_interleave_by_top_dir(remainder)]


def scan_files(
    blobs: Iterable[Blob], read: Callable[[Blob], bytes | None], truncated: bool = False
) -> ManifestScan:
    files: list[SourceFile] = []
    reads = 0
    for blob in order_scan_candidates(blobs):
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
