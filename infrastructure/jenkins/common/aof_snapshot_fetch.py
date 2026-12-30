#!/usr/bin/env python3
"""Stdlib-only verified source snapshot fetcher & safe extractor for Jenkins agents.

Runs strictly inside Execution Plane containers (`untrusted-eval` / `trusted-cd`).
Enforces:
- No HTTP redirects (`_NoRedirectHandler`), so `X-AOF-Snapshot-Token` never leaks.
- Hard compressed download cap (50 MiB default), streamed to disk (never RAM).
- Exact SHA-256 verification before opening the archive.
- Member type allowlist (regular files & directories only; no symlinks/hardlinks/devices).
- Path jail, case-collision rejection, mode sanitization (`0644`/`0755`), and
  actual-bytes-read uncompressed/file-count caps.
"""

from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import re
import shutil
import sys
import tarfile
import tempfile
from urllib.parse import urlsplit
import urllib.error
import urllib.request

DEFAULT_MAX_COMPRESSED_BYTES = 50 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 200 * 1024 * 1024
MAX_FILES = 10_000
MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_PATH_LEN = 512
MAX_DEPTH = 32
_CHUNK_BYTES = 65536

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Forbid HTTP redirects so X-AOF-Snapshot-Token can never leak to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError(f"Redirects are forbidden for snapshot fetches (HTTP {code})")


def _validate_control_plane_url(url: str) -> str:
    raw = (url or "").strip()
    parsed = urlsplit(raw)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or any(ord(ch) <= 32 or ord(ch) == 127 for ch in raw)
    ):
        raise ValueError("Invalid control plane URL")
    return raw.rstrip("/")


def _validate_member_name(raw_name: str, *, is_dir: bool) -> str | None:
    name = raw_name
    if name.startswith("./"):
        name = name[2:]
    if is_dir:
        name = name.rstrip("/")
    if name in ("", "."):
        if is_dir and raw_name in (".", "./"):
            return None
        raise RuntimeError(f"Invalid empty archive path: {raw_name!r}")
    if (
        name.startswith("/")
        or "\\" in name
        or ":" in name
        or len(name) > MAX_PATH_LEN
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in name)
    ):
        raise RuntimeError(f"Unsafe archive path: {raw_name!r}")
    parts = name.split("/")
    if len(parts) > MAX_DEPTH or any(part in ("", ".", "..") for part in parts):
        raise RuntimeError(f"Unsafe archive path segment: {raw_name!r}")
    return "/".join(parts)


def _jailed_target(dest_root: Path, rel_path: str) -> Path:
    parts = rel_path.split("/")
    current = dest_root
    for part in parts:
        current = current / part
        if current.is_symlink():
            raise RuntimeError(f"Symlink encountered at extraction path: {rel_path!r}")
    resolved = current.resolve()
    if not resolved.is_relative_to(dest_root):
        raise RuntimeError(f"Archive path escapes destination root: {rel_path!r}")
    return current


def download_snapshot_archive(
    control_plane_url: str,
    workspace_id: str,
    snapshot_id: str,
    fetch_token: str,
    expected_sha256: str,
    *,
    tmp_dir: Path | None = None,
    max_compressed_bytes: int = DEFAULT_MAX_COMPRESSED_BYTES,
    timeout: float = 60.0,
) -> Path:
    base_url = _validate_control_plane_url(control_plane_url)
    if not _UUID_RE.fullmatch(workspace_id or ""):
        raise ValueError("Invalid workspace_id")
    if not _UUID_RE.fullmatch(snapshot_id or ""):
        raise ValueError("Invalid snapshot_id")
    if not _HEX64_RE.fullmatch(expected_sha256 or ""):
        raise ValueError("Invalid expected_sha256")
    if not fetch_token or any(ch in fetch_token for ch in ("\r", "\n", "\x00")):
        raise ValueError("Missing or invalid snapshot fetch token")
    if max_compressed_bytes <= 0:
        raise ValueError("Invalid max_compressed_bytes")

    url = f"{base_url}/api/v1/source-snapshots/{snapshot_id}/download"
    req = urllib.request.Request(
        url,
        headers={
            "X-Workspace-Id": workspace_id,
            "X-AOF-Snapshot-Token": fetch_token,
        },
        method="GET",
    )
    opener = urllib.request.build_opener(_NoRedirectHandler())
    fd, tmp_name = tempfile.mkstemp(
        prefix="aof-snapshot-",
        suffix=".tar.gz",
        dir=str(tmp_dir) if tmp_dir is not None else None,
    )
    tmp_path = Path(tmp_name)
    hasher = hashlib.sha256()
    total = 0
    try:
        with os.fdopen(fd, "wb") as out:
            try:
                with opener.open(req, timeout=timeout) as resp:
                    header_sha = (resp.headers.get("X-AOF-Content-SHA256") or "").strip().lower()
                    if header_sha and header_sha != expected_sha256:
                        raise RuntimeError("Snapshot header SHA-256 mismatch")
                    while True:
                        chunk = resp.read(_CHUNK_BYTES)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_compressed_bytes:
                            raise RuntimeError(
                                f"Snapshot archive exceeds {max_compressed_bytes} byte limit"
                            )
                        hasher.update(chunk)
                        out.write(chunk)
            except urllib.error.HTTPError as exc:
                raise RuntimeError(f"Snapshot fetch failed with HTTP {exc.code}") from None
            except urllib.error.URLError as exc:
                raise RuntimeError(f"Snapshot fetch connection failed: {exc.reason}") from None
        actual_sha = hasher.hexdigest()
        if actual_sha != expected_sha256:
            raise RuntimeError(
                f"Snapshot SHA-256 mismatch: expected {expected_sha256}, got {actual_sha}"
            )
        return tmp_path
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _extract_regular_file(
    tf: tarfile.TarFile,
    member: tarfile.TarInfo,
    target: Path,
    *,
    max_file_bytes: int,
    remaining_total: int,
) -> int:
    if member.size < 0 or member.size > max_file_bytes:
        raise RuntimeError(f"Archive member exceeds per-file limit: {member.name!r}")
    src = tf.extractfile(member)
    if src is None:
        raise RuntimeError(f"Unreadable archive member: {member.name!r}")
    target.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with src, target.open("wb") as dst:
        while True:
            chunk = src.read(_CHUNK_BYTES)
            if not chunk:
                break
            written += len(chunk)
            if written > max_file_bytes:
                raise RuntimeError(f"Archive member exceeded {max_file_bytes} bytes while reading")
            if written > remaining_total:
                raise RuntimeError("Extracted snapshot exceeds uncompressed size limit")
            dst.write(chunk)
    safe_mode = 0o755 if (member.mode & 0o111) else 0o644
    os.chmod(target, safe_mode)
    return written


def extract_verified_archive(
    archive_path: Path,
    dest: Path,
    *,
    max_files: int = MAX_FILES,
    max_file_bytes: int = MAX_FILE_BYTES,
    max_uncompressed_bytes: int = MAX_UNCOMPRESSED_BYTES,
) -> dict[str, int]:
    dest.mkdir(parents=True, exist_ok=True)
    dest_root = dest.resolve()
    seen_casefolded: set[str] = set()
    file_count = 0
    uncompressed_bytes = 0

    with tarfile.open(archive_path, mode="r:gz") as tf:
        for member in tf:
            if not (member.isfile() or member.isdir()):
                raise RuntimeError(f"Forbidden archive member type: {member.name!r}")
            rel_path = _validate_member_name(member.name, is_dir=member.isdir())
            if rel_path is None:
                continue
            folded = rel_path.casefold()
            if folded in seen_casefolded:
                raise RuntimeError(f"Case-colliding archive path: {rel_path!r}")
            seen_casefolded.add(folded)
            target = _jailed_target(dest_root, rel_path)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                os.chmod(target, 0o755)
                continue
            file_count += 1
            if file_count > max_files:
                raise RuntimeError(f"Snapshot exceeds {max_files} file limit")
            written = _extract_regular_file(
                tf,
                member,
                target,
                max_file_bytes=max_file_bytes,
                remaining_total=max_uncompressed_bytes - uncompressed_bytes,
            )
            uncompressed_bytes += written
    return {"file_count": file_count, "uncompressed_bytes": uncompressed_bytes}


def fetch_and_extract(
    *,
    control_plane_url: str,
    workspace_id: str,
    snapshot_id: str,
    fetch_token: str,
    expected_sha256: str,
    dest: Path | None,
    save_archive: Path | None = None,
    max_compressed_bytes: int = DEFAULT_MAX_COMPRESSED_BYTES,
) -> dict[str, int]:
    tmp_parent: Path | None = None
    if save_archive is not None:
        save_archive.parent.mkdir(parents=True, exist_ok=True)
        tmp_parent = save_archive.parent
    tmp_archive = download_snapshot_archive(
        control_plane_url,
        workspace_id,
        snapshot_id,
        fetch_token,
        expected_sha256,
        tmp_dir=tmp_parent,
        max_compressed_bytes=max_compressed_bytes,
    )
    try:
        stats = extract_verified_archive(tmp_archive, dest) if dest is not None else {
            "file_count": 0,
            "uncompressed_bytes": 0,
        }
        if save_archive is not None:
            os.chmod(tmp_archive, 0o600)
            shutil.move(str(tmp_archive), str(save_archive))
            tmp_archive = None  # type: ignore[assignment]
        return stats
    finally:
        if tmp_archive is not None:
            tmp_archive.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch and safely extract an AOF Source Snapshot")
    parser.add_argument(
        "--control-plane-url",
        default=os.environ.get("AOF_CONTROL_PLANE_URL", "http://worker-fetch-proxy:8080"),
    )
    parser.add_argument("--workspace-id", default=os.environ.get("AOF_WORKSPACE_ID", ""))
    parser.add_argument("--snapshot-id", default=os.environ.get("AOF_SOURCE_SNAPSHOT_ID", ""))
    parser.add_argument("--token", default=os.environ.get("AOF_SNAPSHOT_FETCH_TOKEN", ""))
    parser.add_argument("--expected-sha256", default=os.environ.get("GIT_COMMIT_SHA", ""))
    parser.add_argument("--dest", default=".")
    parser.add_argument("--save-archive", default=None)
    parser.add_argument(
        "--max-compressed-bytes",
        type=int,
        default=int(os.environ.get("AOF_SNAPSHOT_MAX_BYTES") or str(DEFAULT_MAX_COMPRESSED_BYTES)),
    )
    args = parser.parse_args(argv)
    try:
        fetch_and_extract(
            control_plane_url=args.control_plane_url,
            workspace_id=args.workspace_id,
            snapshot_id=args.snapshot_id,
            fetch_token=args.token,
            expected_sha256=args.expected_sha256,
            dest=Path(args.dest) if args.dest else None,
            save_archive=Path(args.save_archive) if args.save_archive else None,
            max_compressed_bytes=args.max_compressed_bytes,
        )
    except Exception as exc:
        print(f"[aof_snapshot_fetch] {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
