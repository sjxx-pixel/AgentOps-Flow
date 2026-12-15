from collections.abc import Callable, Iterable
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import PurePosixPath
import re

from app.adapters.protocols import Page, PageRequest, SourceFile, T
from app.core.errors import ServiceError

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
class ManifestScan:
    files: tuple[SourceFile, ...]
    truncated: bool


@dataclass(frozen=True)
class JenkinsfileSnapshot:
    exists: bool
    content: bytes | None = None


def invalid_repository() -> ServiceError:
    return ServiceError(422, "VALIDATION_ERROR", "Repository or Credential rejected")


def unavailable() -> ServiceError:
    return ServiceError(503, "DEPENDENCY_UNAVAILABLE", "Git provider unavailable")


def validate_sha(sha: str) -> str:
    if not re.fullmatch(SHA_PATTERN, sha):
        raise ServiceError(422, "VALIDATION_ERROR", "A full commit SHA is required")
    return sha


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
