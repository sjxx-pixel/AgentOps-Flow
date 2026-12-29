"""Streamed deterministic POSIX `.tar.gz` canonicalizer and static snapshot reader.

Security invariants (AGENTS.md §4, §8):
- Never holds uploaded or uncompressed archives in RAM (`BytesIO`); all temporary staging
  lives under `artifacts_dir/.tmp/` and is deterministically cleaned up.
- Enforces hard caps on compressed bytes, actual uncompressed bytes read (never trusting
  tar/zip headers), file count, per-file size, path length, and directory depth.
- Rejects zip-slip (`..`), absolute paths, drive letters, control characters, symlinks,
  hardlinks, FIFOs/devices, and case-folded path collisions.
- Hard-rejects (`422 SECRET_FILE_DETECTED`) `.env`/`.env.*` (except `.env.example`,
  `.env.sample`, `.env.template`) and private key files (`*.pem`, `*.key`, `*.p12`,
  `*.pfx`, `id_rsa`, `id_ed25519`).
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from fnmatch import fnmatchcase
import gzip
import hashlib
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import tarfile
import tempfile
from typing import IO, BinaryIO
import zipfile

from app.adapters.git.files import (
    MANIFESTS,
    MAX_FILE_BYTES,
    MAX_FILES,
    NAME_ONLY_MANIFESTS,
    Blob,
    JenkinsfileSnapshot,
    ManifestScan,
    is_candidate,
    order_scan_candidates,
    scan_files,
)
from app.core.config import SnapshotLimits
from app.core.errors import ServiceError

_CHUNK_BYTES = 64 * 1024
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_ALLOWED_ENV_TEMPLATE_SUFFIXES = (".example", ".sample", ".template")
_PUBLIC_FRONTEND_ENV_NAMES = frozenset(
    {".env.production", ".env.development", ".env.staging", ".env.test", ".env.preview"}
)
_PUBLIC_FRONTEND_VAR_PREFIXES = (
    "VITE_",
    "NEXT_PUBLIC_",
    "NUXT_PUBLIC_",
    "REACT_APP_",
    "VUE_APP_",
    "PUBLIC_",
    "EXPO_PUBLIC_",
    "ASTRO_PUBLIC_",
    "SVELTE_PUBLIC_",
    "GATSBY_",
)
_SECRET_ENV_KEY_TOKENS = frozenset(
    {
        "SECRET",
        "PASSWORD",
        "PASSWD",
        "PWD",
        "PASS",
        "TOKEN",
        "PRIVATE",
        "CREDENTIAL",
        "CREDENTIALS",
        "BEARER",
        "JWT",
        "SIGNING",
        "APIKEY",
        "KEY",
        "CERT",
        "PEM",
        "SSH",
        "COOKIE",
        "SESSION",
        "MASTER",
        "ENCRYPTION",
    }
)
_SECRET_ENV_KEY_SUBSTRINGS = (
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "TOKEN",
    "PRIVATE",
    "CREDENTIAL",
    "APIKEY",
)
_ENV_ASSIGN_RE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")
_SECRET_ENV_VALUE_RE = re.compile(
    r"(?:-----BEGIN\s+|(?:^|[\s'\"=])(?:sk-|sk_live_|sk_test_|pk_live_|ghp_|gho_|ghu_|ghs_|ghr_|"
    r"github_pat_|glpat-|xox[bpa]-|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{20,}|Bearer\s+|"
    r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})|://[^/\s:@]+:[^/\s:@]+@)",
    re.IGNORECASE,
)
_MAX_PUBLIC_ENV_BYTES = 64 * 1024
_FORBIDDEN_KEY_SUFFIXES = (".pem", ".key", ".p12", ".pfx")
_FORBIDDEN_KEY_NAMES = frozenset({"id_rsa", "id_ed25519"})
_SOFT_WARNING_NAMES = frozenset(
    {"secrets.json", "secret.json", "credentials.json", ".npmrc", ".pypirc"}
)


@dataclass(frozen=True)
class CanonicalizedArchive:
    archive_path: Path
    content_sha256: str
    size_bytes: int
    file_count: int
    has_jenkinsfile: bool
    warnings: tuple[str, ...]
    excluded_counts: dict[str, int]


@dataclass(frozen=True)
class _StagedFile:
    path: str
    mode: int
    blob_path: Path
    size: int


class _HashingWriter:
    """Bounded file writer computing SHA-256 on the fly without extra passes."""

    def __init__(self, handle: BinaryIO, max_bytes: int):
        self._handle = handle
        self._max_bytes = max_bytes
        self._digest = hashlib.sha256()
        self.bytes_written = 0

    def write(self, data: bytes | bytearray | memoryview) -> int:
        raw = bytes(data)
        if self.bytes_written + len(raw) > self._max_bytes:
            raise ServiceError(
                413,
                "TOO_LARGE",
                f"Canonical snapshot archive exceeds {self._max_bytes} bytes limit",
            )
        self._handle.write(raw)
        self._digest.update(raw)
        self.bytes_written += len(raw)
        return len(raw)

    def flush(self) -> None:
        self._handle.flush()

    def hexdigest(self) -> str:
        return self._digest.hexdigest()


def ensure_tmp_dir(artifacts_root: Path) -> Path:
    tmp_dir = artifacts_root / ".tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    return tmp_dir


def stream_bytes_to_temp_file(
    chunks: Iterable[bytes],
    tmp_dir: Path,
    max_bytes: int,
) -> tuple[Path, int, str]:
    """Stream arbitrary upload chunks to a disk temp file under `tmp_dir` with hard byte cap."""
    tmp_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    total = 0
    fd, raw_name = tempfile.mkstemp(prefix="snap-upload-", suffix=".bin", dir=tmp_dir)
    path = Path(raw_name)
    try:
        with open(fd, "wb") as out:
            for chunk in chunks:
                if not chunk:
                    continue
                if total + len(chunk) > max_bytes:
                    raise ServiceError(
                        413,
                        "TOO_LARGE",
                        f"Uploaded archive exceeds {max_bytes} bytes compressed limit",
                    )
                out.write(chunk)
                digest.update(chunk)
                total += len(chunk)
        if total == 0:
            raise ServiceError(422, "VALIDATION_ERROR", "Uploaded archive is empty")
        return path, total, digest.hexdigest()
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def is_secret_filename(name: str) -> bool:
    lower = name.lower()
    if lower.startswith(".env.") and lower.endswith(_ALLOWED_ENV_TEMPLATE_SUFFIXES):
        return False
    if lower == ".env" or lower.startswith(".env."):
        return True
    if lower in _FORBIDDEN_KEY_NAMES:
        return True
    return lower.endswith(_FORBIDDEN_KEY_SUFFIXES)


def is_public_frontend_env_filename(name: str) -> bool:
    return name.lower() in _PUBLIC_FRONTEND_ENV_NAMES


def is_safe_public_frontend_env_content(raw: bytes) -> bool:
    """Return True iff every assignment is a non-secret public frontend build variable."""
    if len(raw) > _MAX_PUBLIC_ENV_BYTES or b"\x00" in raw:
        return False
    try:
        text = raw.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError:
        return False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _ENV_ASSIGN_RE.match(line)
        if not match:
            return False
        key_upper = match.group(1).upper()
        if not key_upper.startswith(_PUBLIC_FRONTEND_VAR_PREFIXES):
            return False
        tokens = set(key_upper.split("_"))
        if tokens & _SECRET_ENV_KEY_TOKENS:
            return False
        if any(sub in key_upper for sub in _SECRET_ENV_KEY_SUBSTRINGS):
            return False
        val = match.group(2).split(" #", 1)[0].strip().strip("'\"")
        if val and _SECRET_ENV_VALUE_RE.search(val):
            return False
    return True


def _normalize_archive_path(
    raw_name: str,
    *,
    is_dir: bool,
    from_zip: bool,
    limits: SnapshotLimits,
) -> str | None:
    if "\x00" in raw_name or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_name):
        raise ServiceError(
            422, "VALIDATION_ERROR", "Archive path contains illegal control characters"
        )
    if _DRIVE_PREFIX_RE.match(raw_name):
        raise ServiceError(
            422, "VALIDATION_ERROR", "Archive path must not include a Windows drive letter"
        )
    if not from_zip and "\\" in raw_name:
        raise ServiceError(
            422, "VALIDATION_ERROR", "Tar archive path must use POSIX '/' separators"
        )
    cleaned = raw_name.replace("\\", "/") if from_zip else raw_name
    if cleaned.startswith("/"):
        raise ServiceError(
            422, "VALIDATION_ERROR", "Archive path must be relative, not absolute"
        )
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if is_dir:
        cleaned = cleaned.rstrip("/")
    if cleaned in ("", "."):
        if is_dir:
            return None
        raise ServiceError(422, "VALIDATION_ERROR", "Archive contains empty file path")
    if cleaned.endswith("/"):
        raise ServiceError(422, "VALIDATION_ERROR", "Archive contains malformed file path")
    if len(cleaned) > limits.max_path_length:
        raise ServiceError(
            422,
            "VALIDATION_ERROR",
            f"Archive path exceeds maximum length of {limits.max_path_length} characters",
        )
    parts = cleaned.split("/")
    if len(parts) > limits.max_depth:
        raise ServiceError(
            422,
            "VALIDATION_ERROR",
            f"Archive directory depth exceeds maximum of {limits.max_depth}",
        )
    for part in parts:
        if part in ("", ".", ".."):
            raise ServiceError(
                422,
                "VALIDATION_ERROR",
                "Archive path contains forbidden traversal or empty segment",
            )
    return "/".join(parts)


def _detect_archive_format(source_path: Path) -> str:
    with source_path.open("rb") as fh:
        magic = fh.read(4)
    if len(magic) >= 2 and magic[:2] == b"\x1f\x8b":
        return "tar.gz"
    if len(magic) >= 4 and magic[:4] in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
        return "zip"
    raise ServiceError(
        422,
        "VALIDATION_ERROR",
        "Unsupported archive format; upload a valid .tar.gz or .zip archive",
    )


def _copy_bounded_stream(
    src: IO[bytes],
    dest_path: Path,
    *,
    norm_path: str,
    limits: SnapshotLimits,
    total_uncompressed: int,
) -> tuple[int, bool]:
    """Copy one entry stream to disk counting actual bytes read; returns (size, has_shebang)."""
    written = 0
    first_two = b""
    with dest_path.open("wb") as out:
        while True:
            chunk = src.read(_CHUNK_BYTES)
            if not chunk:
                break
            if len(first_two) < 2:
                first_two += chunk[: 2 - len(first_two)]
            written += len(chunk)
            if written > limits.max_file_bytes:
                raise ServiceError(
                    413,
                    "TOO_LARGE",
                    f"Archive entry '{norm_path}' exceeds {limits.max_file_bytes} bytes per-file limit ({written} bytes read)",
                    details={
                        "offending_path": norm_path,
                        "size_bytes": written,
                        "limit_bytes": limits.max_file_bytes,
                    },
                )
            if total_uncompressed + written > limits.max_uncompressed_bytes:
                raise ServiceError(
                    413,
                    "TOO_LARGE",
                    f"Archive exceeds {limits.max_uncompressed_bytes} bytes uncompressed limit at '{norm_path}' ({written} bytes; total {total_uncompressed + written} bytes)",
                    details={
                        "offending_path": norm_path,
                        "size_bytes": written,
                        "total_bytes": total_uncompressed + written,
                        "limit_bytes": limits.max_uncompressed_bytes,
                    },
                )
            out.write(chunk)
    return written, first_two == b"#!"


class _StageCollector:
    """Validate normalized paths, detect collisions/secrets, and track staged blobs."""

    def __init__(self, staging_dir: Path, limits: SnapshotLimits, *, strict_secret_reject: bool):
        self.staging_dir = staging_dir
        self.limits = limits
        self.strict_secret_reject = strict_secret_reject
        self.max_total_members = max(limits.max_files * 4, 16)
        self.total_members = 0
        self.files: list[_StagedFile] = []
        self.seen_files_fold: dict[str, str] = {}
        self.seen_dirs_fold: dict[str, str] = {}
        self.secret_paths: list[str] = []
        self.pending_public_env_paths: list[tuple[str, str]] = []
        self.warnings: list[str] = []
        self.excluded_counts: dict[str, int] = {}
        self.total_uncompressed = 0

    def _record_secret(self, norm_path: str) -> None:
        if self.strict_secret_reject:
            if len(self.secret_paths) < 20:
                self.secret_paths.append(norm_path)
            return
        self.excluded_counts["secret_files"] = (
            self.excluded_counts.get("secret_files", 0) + 1
        )

    def _stage_public_frontend_env(
        self, norm_path: str, parts: list[str], src: IO[bytes], *, executable_hint: bool
    ) -> None:
        blob_path = self.staging_dir / f"env-{len(self.files):06d}.blob"
        size, has_shebang = _copy_bounded_stream(
            src,
            blob_path,
            norm_path=norm_path,
            limits=self.limits,
            total_uncompressed=self.total_uncompressed,
        )
        if size > _MAX_PUBLIC_ENV_BYTES:
            blob_path.unlink(missing_ok=True)
            self._record_secret(norm_path)
            return
        raw = blob_path.read_bytes()
        if not is_safe_public_frontend_env_content(raw):
            blob_path.unlink(missing_ok=True)
            self._record_secret(norm_path)
            return
        self.total_uncompressed += size
        mode = 0o755 if (executable_hint or has_shebang) else 0o644
        self.files.append(_StagedFile(norm_path, mode, blob_path, size))
        parent_dir = "/".join(parts[:-1])
        self.pending_public_env_paths.append((norm_path, parent_dir))

    def finalize_public_env_files(self) -> None:
        """Keep tentative public frontend env files only when sibling package.json exists."""
        if not self.pending_public_env_paths:
            return
        rejected: set[str] = set()
        for norm_path, parent_dir in self.pending_public_env_paths:
            pkg_rel = "package.json" if not parent_dir else f"{parent_dir}/package.json"
            if pkg_rel.casefold() not in self.seen_files_fold:
                rejected.add(norm_path)
                self._record_secret(norm_path)
        if not rejected:
            return
        kept: list[_StagedFile] = []
        for staged in self.files:
            if staged.path in rejected:
                staged.blob_path.unlink(missing_ok=True)
                self.total_uncompressed = max(0, self.total_uncompressed - staged.size)
            else:
                kept.append(staged)
        self.files = kept

    def count_member(self) -> None:
        self.total_members += 1
        if self.total_members > self.max_total_members:
            raise ServiceError(
                413,
                "TOO_LARGE",
                f"Archive exceeds maximum total member limit of {self.max_total_members}",
            )

    def _register_dir_chain(self, parts: list[str]) -> None:
        for idx in range(1, len(parts) + 1):
            sub = "/".join(parts[:idx])
            folded = sub.casefold()
            if folded in self.seen_files_fold:
                raise ServiceError(
                    422,
                    "VALIDATION_ERROR",
                    f"Archive path collision between file and directory: '{sub}'",
                )
            existing = self.seen_dirs_fold.get(folded)
            if existing is not None and existing != sub:
                raise ServiceError(
                    422,
                    "VALIDATION_ERROR",
                    f"Case-colliding directory paths in archive: '{existing}' vs '{sub}'",
                )
            self.seen_dirs_fold[folded] = sub

    def add_directory(self, norm_path: str) -> None:
        parts = norm_path.split("/")
        if ".git" in parts:
            self.excluded_counts["git_dir"] = self.excluded_counts.get("git_dir", 0) + 1
            return
        self._register_dir_chain(parts)

    def add_file(self, norm_path: str, src: IO[bytes], *, executable_hint: bool) -> None:
        parts = norm_path.split("/")
        if ".git" in parts:
            self.excluded_counts["git_dir"] = self.excluded_counts.get("git_dir", 0) + 1
            return
        if len(self.files) >= self.limits.max_files:
            raise ServiceError(
                413,
                "TOO_LARGE",
                f"Archive exceeds maximum limit of {self.limits.max_files} files at '{norm_path}'",
                details={
                    "offending_path": norm_path,
                    "file_count": len(self.files) + 1,
                    "max_files": self.limits.max_files,
                },
            )
        if len(parts) > 1:
            self._register_dir_chain(parts[:-1])
        folded = norm_path.casefold()
        if folded in self.seen_dirs_fold:
            raise ServiceError(
                422,
                "VALIDATION_ERROR",
                f"Archive path collision between file and directory: '{norm_path}'",
            )
        existing = self.seen_files_fold.get(folded)
        if existing is not None:
            raise ServiceError(
                422,
                "VALIDATION_ERROR",
                f"Duplicate or case-colliding path in archive: '{existing}' vs '{norm_path}'",
            )
        self.seen_files_fold[folded] = norm_path

        basename = parts[-1]
        if is_secret_filename(basename):
            if is_public_frontend_env_filename(basename):
                self._stage_public_frontend_env(
                    norm_path, parts, src, executable_hint=executable_hint
                )
                return
            self._record_secret(norm_path)
            return
        if basename.lower() in _SOFT_WARNING_NAMES and len(self.warnings) < 20:
            self.warnings.append(
                f"Potentially sensitive file included: {norm_path}"
            )

        blob_path = self.staging_dir / f"{len(self.files):06d}.blob"
        size, has_shebang = _copy_bounded_stream(
            src,
            blob_path,
            norm_path=norm_path,
            limits=self.limits,
            total_uncompressed=self.total_uncompressed,
        )
        self.total_uncompressed += size
        mode = 0o755 if (executable_hint or has_shebang) else 0o644
        self.files.append(_StagedFile(norm_path, mode, blob_path, size))


def _stage_tar_gz(source_path: Path, collector: _StageCollector) -> None:
    try:
        with tarfile.open(source_path, mode="r:gz") as tar:
            for member in tar:
                collector.count_member()
                if member.isdir():
                    norm = _normalize_archive_path(
                        member.name, is_dir=True, from_zip=False, limits=collector.limits
                    )
                    if norm is not None:
                        collector.add_directory(norm)
                    continue
                if not member.isfile():
                    raise ServiceError(
                        422,
                        "VALIDATION_ERROR",
                        "Archive contains forbidden entry type (symlinks, hardlinks, and device files are rejected)",
                    )
                norm = _normalize_archive_path(
                    member.name, is_dir=False, from_zip=False, limits=collector.limits
                )
                assert norm is not None
                extracted = tar.extractfile(member)
                if extracted is None:
                    raise ServiceError(
                        422, "VALIDATION_ERROR", f"Unable to read tar member '{norm}'"
                    )
                with extracted:
                    collector.add_file(
                        norm, extracted, executable_hint=bool(member.mode & 0o111)
                    )
    except ServiceError:
        raise
    except (tarfile.TarError, gzip.BadGzipFile, EOFError, OSError, ValueError) as exc:
        raise ServiceError(
            422, "VALIDATION_ERROR", f"Invalid or corrupted .tar.gz archive: {exc}"
        ) from None


def _stage_zip(source_path: Path, collector: _StageCollector) -> None:
    try:
        with zipfile.ZipFile(source_path, mode="r") as zf:
            for info in zf.infolist():
                collector.count_member()
                unix_type = (info.external_attr >> 16) & 0o170000
                if unix_type not in (0, stat.S_IFREG, stat.S_IFDIR):
                    raise ServiceError(
                        422,
                        "VALIDATION_ERROR",
                        "Archive contains forbidden entry type (symlinks and special files are rejected)",
                    )
                is_dir = info.is_dir() or unix_type == stat.S_IFDIR
                norm = _normalize_archive_path(
                    info.filename, is_dir=is_dir, from_zip=True, limits=collector.limits
                )
                if norm is None:
                    continue
                if is_dir:
                    collector.add_directory(norm)
                    continue
                unix_perm = (info.external_attr >> 16) & 0o777
                with zf.open(info, mode="r") as member_stream:
                    collector.add_file(
                        norm,
                        member_stream,
                        executable_hint=bool(unix_perm & 0o111),
                    )
    except ServiceError:
        raise
    except (zipfile.BadZipFile, zipfile.LargeZipFile, EOFError, OSError, ValueError, RuntimeError) as exc:
        raise ServiceError(
            422, "VALIDATION_ERROR", f"Invalid or corrupted .zip archive: {exc}"
        ) from None


def _write_canonical_tar_gz(
    files: list[_StagedFile],
    out_path: Path,
    limits: SnapshotLimits,
) -> tuple[str, int]:
    ordered_files = sorted(files, key=lambda item: item.path.encode("utf-8"))
    dirs: set[str] = set()
    for entry in ordered_files:
        parts = entry.path.split("/")
        for idx in range(1, len(parts)):
            dirs.add("/".join(parts[:idx]))
    ordered_dirs = sorted(dirs, key=lambda item: item.encode("utf-8"))

    with out_path.open("wb") as raw_out:
        writer = _HashingWriter(raw_out, limits.max_compressed_bytes)
        with gzip.GzipFile(
            filename="", mode="wb", compresslevel=6, mtime=0, fileobj=writer
        ) as gz:
            with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
                for directory in ordered_dirs:
                    dinfo = tarfile.TarInfo(name=directory)
                    dinfo.type = tarfile.DIRTYPE
                    dinfo.mode = 0o755
                    dinfo.mtime = 0
                    dinfo.uid = 0
                    dinfo.gid = 0
                    dinfo.uname = ""
                    dinfo.gname = ""
                    dinfo.size = 0
                    tar.addfile(dinfo)
                for entry in ordered_files:
                    finfo = tarfile.TarInfo(name=entry.path)
                    finfo.type = tarfile.REGTYPE
                    finfo.mode = entry.mode
                    finfo.mtime = 0
                    finfo.uid = 0
                    finfo.gid = 0
                    finfo.uname = ""
                    finfo.gname = ""
                    finfo.size = entry.size
                    with entry.blob_path.open("rb") as blob_fh:
                        tar.addfile(finfo, blob_fh)
        writer.flush()
    return writer.hexdigest(), writer.bytes_written


def canonicalize_archive(
    source_path: Path,
    tmp_dir: Path,
    limits: SnapshotLimits,
    *,
    strict_secret_reject: bool = True,
) -> CanonicalizedArchive:
    """Validate and canonicalize a `.tar.gz` or `.zip` archive into a deterministic POSIX `.tar.gz`.

    The returned `CanonicalizedArchive.archive_path` resides in `tmp_dir`; the caller is
    responsible for unlinking it after publishing to `ArtifactStore`.
    """
    tmp_dir.mkdir(parents=True, exist_ok=True)
    src_size = source_path.stat().st_size
    if src_size > limits.max_compressed_bytes:
        raise ServiceError(
            413,
            "TOO_LARGE",
            f"Archive exceeds {limits.max_compressed_bytes} bytes compressed limit ({src_size} bytes)",
            details={
                "offending_path": source_path.name,
                "size_bytes": src_size,
                "limit_bytes": limits.max_compressed_bytes,
            },
        )
    fmt = _detect_archive_format(source_path)
    staging_dir = Path(tempfile.mkdtemp(prefix="snap-stage-", dir=tmp_dir))
    fd, out_name = tempfile.mkstemp(prefix="snap-canon-", suffix=".tar.gz", dir=tmp_dir)
    import os

    os.close(fd)
    out_path = Path(out_name)
    try:
        collector = _StageCollector(
            staging_dir, limits, strict_secret_reject=strict_secret_reject
        )
        if fmt == "tar.gz":
            _stage_tar_gz(source_path, collector)
        else:
            _stage_zip(source_path, collector)
        collector.finalize_public_env_files()
        if collector.secret_paths:
            raise ServiceError(
                422,
                "SECRET_FILE_DETECTED",
                "Archive contains forbidden secret or private key files; remove them and use encrypted env_bundle credentials",
                details={"secret_paths": collector.secret_paths[:20]},
            )
        if not collector.files:
            raise ServiceError(
                422, "VALIDATION_ERROR", "Archive must contain at least one regular file"
            )
        digest, compressed_size = _write_canonical_tar_gz(
            collector.files, out_path, limits
        )
        has_jenkinsfile = any(item.path == "Jenkinsfile" for item in collector.files)
        return CanonicalizedArchive(
            archive_path=out_path,
            content_sha256=digest,
            size_bytes=compressed_size,
            file_count=len(collector.files),
            has_jenkinsfile=has_jenkinsfile,
            warnings=tuple(collector.warnings),
            excluded_counts=dict(collector.excluded_counts),
        )
    except BaseException:
        out_path.unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)


def _is_priority_manifest_path(path: str) -> bool:
    if path == ".python-version":
        return True
    parts = path.split("/")
    return len(parts) <= 3 and any(
        fnmatchcase(parts[-1], pattern) for pattern in MANIFESTS
    )


def _select_paths_to_extract(blobs: list[Blob]) -> set[str]:
    """Return the exact <= MAX_FILES candidate paths needed by scan_files()."""
    selected: set[str] = set()
    reads = 0
    for blob in order_scan_candidates(blobs):
        name = PurePosixPath(blob.path).name
        if name in NAME_ONLY_MANIFESTS:
            if reads == MAX_FILES:
                break
            reads += 1
            continue
        if blob.size is not None and blob.size > MAX_FILE_BYTES:
            continue
        if reads == MAX_FILES:
            break
        reads += 1
        selected.add(blob.path)
    return selected


def _extract_selected_tar_members(
    stream: BinaryIO,
    wanted_cands: set[str],
    extra_paths: set[str],
    *,
    max_bytes: int,
) -> tuple[dict[str, bytes], dict[str, bytes]]:
    cand_buf: dict[str, bytes] = {}
    extras: dict[str, bytes] = {}
    limit = max(MAX_FILE_BYTES, max_bytes)
    with tarfile.open(fileobj=stream, mode="r:gz") as tar:
        for member in tar:
            if not member.isfile():
                continue
            path = member.name
            want_cand = path in wanted_cands and member.size <= MAX_FILE_BYTES
            want_extra = path in extra_paths and member.size <= max_bytes
            if not (want_cand or want_extra):
                continue
            fh = tar.extractfile(member)
            if fh is None:
                continue
            with fh:
                data = fh.read(limit + 1)
            if want_cand and len(data) <= MAX_FILE_BYTES:
                cand_buf[path] = data
            if want_extra and len(data) <= max_bytes:
                extras[path] = data
    return cand_buf, extras


def _read_tar_manifest_bundle_streaming(
    stream: BinaryIO,
    extra_paths: set[str],
    *,
    max_bytes: int,
) -> tuple[ManifestScan, dict[str, bytes]]:
    blobs: list[Blob] = []
    priority_buf: dict[str, bytes] = {}
    other_buf: dict[str, bytes] = {}
    extras: dict[str, bytes] = {}
    limit = max(MAX_FILE_BYTES, max_bytes)
    with tarfile.open(fileobj=stream, mode="r:gz") as tar:
        for member in tar:
            if not member.isfile():
                continue
            path = member.name
            blobs.append(Blob(path=path, oid=path, size=member.size))
            need_extra = path in extra_paths and member.size <= max_bytes
            need_cand = (
                is_candidate(path)
                and PurePosixPath(path).name not in NAME_ONLY_MANIFESTS
                and member.size <= MAX_FILE_BYTES
            )
            target = priority_buf if (need_cand and _is_priority_manifest_path(path)) else other_buf
            want_cand = need_cand and len(target) < MAX_FILES
            if not (need_extra or want_cand):
                continue
            fh = tar.extractfile(member)
            if fh is None:
                continue
            with fh:
                data = fh.read(limit + 1)
            if want_cand and len(data) <= MAX_FILE_BYTES:
                target[path] = data
            if need_extra and len(data) <= max_bytes:
                extras[path] = data
    scan = scan_files(
        blobs,
        lambda blob: priority_buf.get(blob.path, other_buf.get(blob.path)),
    )
    return scan, extras


def _read_tar_manifest_bundle(
    stream: BinaryIO,
    extra_paths: set[str],
    *,
    max_bytes: int = MAX_FILE_BYTES,
) -> tuple[ManifestScan, dict[str, bytes]]:
    """Bounded static manifest scan + optional extra reads with priority candidate selection."""
    if not stream.seekable():
        return _read_tar_manifest_bundle_streaming(stream, extra_paths, max_bytes=max_bytes)

    start_pos = stream.tell()
    blobs: list[Blob] = []
    with tarfile.open(fileobj=stream, mode="r:gz") as tar:
        for member in tar:
            if member.isfile():
                blobs.append(Blob(path=member.name, oid=member.name, size=member.size))
    wanted_cands = _select_paths_to_extract(blobs)
    cand_buf: dict[str, bytes] = {}
    extras: dict[str, bytes] = {}
    if wanted_cands or extra_paths:
        stream.seek(start_pos)
        cand_buf, extras = _extract_selected_tar_members(
            stream, wanted_cands, extra_paths, max_bytes=max_bytes
        )
    return scan_files(blobs, lambda blob: cand_buf.get(blob.path)), extras


class SnapshotSourceReader:
    """Bounded, zero-execution static reader over canonical `.tar.gz` Source Snapshots."""

    @staticmethod
    def scan_manifests(stream: BinaryIO) -> ManifestScan:
        scan, _ = _read_tar_manifest_bundle(stream, set())
        return scan

    @staticmethod
    def read_file(
        stream: BinaryIO, relpath: str, *, max_bytes: int = MAX_FILE_BYTES
    ) -> bytes | None:
        normalized = relpath.strip()
        while normalized.startswith("./"):
            normalized = normalized[2:]
        if (
            not normalized
            or normalized.startswith("/")
            or "\\" in normalized
            or ".." in normalized.split("/")
        ):
            raise ServiceError(422, "VALIDATION_ERROR", "Invalid snapshot file path")
        with tarfile.open(fileobj=stream, mode="r:gz") as tar:
            for member in tar:
                if member.isfile() and member.name == normalized:
                    if member.size > max_bytes:
                        raise ServiceError(
                            422,
                            "VALIDATION_ERROR",
                            f"Snapshot file '{normalized}' exceeds {max_bytes} byte limit",
                        )
                    fh = tar.extractfile(member)
                    if fh is None:
                        return None
                    with fh:
                        data = fh.read(max_bytes + 1)
                    if len(data) > max_bytes:
                        raise ServiceError(
                            422,
                            "VALIDATION_ERROR",
                            f"Snapshot file '{normalized}' exceeds {max_bytes} byte limit",
                        )
                    return data
        return None

    @staticmethod
    def inspect_jenkinsfile(stream: BinaryIO, *, read: bool) -> JenkinsfileSnapshot:
        with tarfile.open(fileobj=stream, mode="r:gz") as tar:
            for member in tar:
                if member.isfile() and member.name == "Jenkinsfile":
                    if not read:
                        return JenkinsfileSnapshot(exists=True, content=None)
                    if member.size > MAX_FILE_BYTES:
                        raise ServiceError(
                            422,
                            "VALIDATION_ERROR",
                            "Snapshot Jenkinsfile exceeds size limit",
                        )
                    fh = tar.extractfile(member)
                    if fh is None:
                        return JenkinsfileSnapshot(exists=True, content=None)
                    with fh:
                        data = fh.read(MAX_FILE_BYTES + 1)
                    if len(data) > MAX_FILE_BYTES:
                        raise ServiceError(
                            422,
                            "VALIDATION_ERROR",
                            "Snapshot Jenkinsfile exceeds size limit",
                        )
                    return JenkinsfileSnapshot(exists=True, content=data)
        return JenkinsfileSnapshot(exists=False, content=None)

    @staticmethod
    def scan_readiness_bundle(
        stream: BinaryIO,
        extra_paths: set[str],
        *,
        max_bytes: int = MAX_FILE_BYTES,
    ) -> tuple[ManifestScan, dict[str, bytes]]:
        """Manifest scan plus bounded extra file reads for project readiness."""
        return _read_tar_manifest_bundle(stream, extra_paths, max_bytes=max_bytes)


def iter_stream_chunks(stream: BinaryIO, chunk_size: int = _CHUNK_BYTES) -> Iterator[bytes]:
    """Yield bounded chunks from a binary stream and always close it in `finally`."""
    try:
        while True:
            chunk = stream.read(chunk_size)
            if not chunk:
                break
            yield chunk
    finally:
        stream.close()
