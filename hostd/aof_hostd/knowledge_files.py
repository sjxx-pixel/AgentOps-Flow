"""Bounded, read-only knowledge file reader for aof-hostd (v1.6-A).

Reuses discovery.jailed symlink/junction rejection, enforces pre-buffer bounded reads,
and never exposes raw host absolute paths in returned locators or provenance.
"""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path
from typing import Any

from .discovery import MAX_ENTRIES, SKIP, _check, jailed

MAX_ITEM_BYTES_CAP = 64 * 1024
MAX_TOTAL_BYTES_CAP = 2 * 1024 * 1024
MAX_ITEMS_CAP = 200


def _read_bounded_file(file_path: Path, max_bytes: int) -> tuple[bytes, bool]:
    """Read strictly at most max_bytes without lookahead over-read (F-10)."""
    with file_path.open("rb") as fh:
        file_size = os.fstat(fh.fileno()).st_size
        chunk = fh.read(max_bytes)
    return chunk, file_size > len(chunk)


def _scan_dir_bounded(
    cur_dir: Path, remaining: int
) -> tuple[list[os.DirEntry[str]], bool]:
    entries: list[os.DirEntry[str]] = []
    truncated = False
    try:
        with os.scandir(cur_dir) as it:
            for entry in it:
                if len(entries) >= remaining:
                    truncated = True
                    break
                entries.append(entry)
    except OSError:
        return [], False
    entries.sort(key=lambda e: e.name.lower())
    return entries, truncated


def _collect_candidates(
    target: Path,
    base: Path,
    *,
    exts: set[str],
    depth_cap: int,
    items_cap: int,
    item_ids: list[str] | None,
) -> tuple[list[tuple[str, Path]], int | None, bool]:
    candidates: list[tuple[str, Path]] = []
    if item_ids:
        for rel_id in item_ids[:items_cap]:
            try:
                file_path = jailed(target, str(rel_id), directory=False)
            except (ValueError, OSError):
                continue
            if file_path.suffix.lower() not in exts:
                continue
            candidates.append((file_path.relative_to(base).as_posix(), file_path))
        return candidates, len(candidates), False

    truncated = False
    scanned = 0
    stack: list[tuple[Path, int]] = [(target, 0)]
    while stack and not truncated:
        cur_dir, depth = stack.pop()
        entries, dir_trunc = _scan_dir_bounded(cur_dir, MAX_ENTRIES - scanned)
        if dir_trunc:
            truncated = True
        subdirs: list[tuple[Path, int]] = []
        for entry in entries:
            scanned += 1
            path = Path(entry.path)
            try:
                info = os.lstat(path)
            except OSError:
                continue
            if stat.S_ISLNK(info.st_mode) or (
                getattr(info, "st_file_attributes", 0) & 0x0400
            ):
                continue
            if stat.S_ISDIR(info.st_mode):
                if entry.name in SKIP or entry.name.startswith("."):
                    continue
                if depth < depth_cap:
                    subdirs.append((path, depth + 1))
                else:
                    truncated = True
            elif stat.S_ISREG(info.st_mode) and path.suffix.lower() in exts:
                candidates.append((path.relative_to(base).as_posix(), path))
        stack.extend(reversed(subdirs))
    return candidates, (None if truncated else len(candidates)), truncated


def read_knowledge_files(
    root: Path,
    opaque_root_key: str,
    *,
    relative_path: str = ".",
    allowed_extensions: list[str] | tuple[str, ...] = (".md", ".txt", ".json"),
    max_depth: int = 3,
    query: str | None = None,
    item_ids: list[str] | None = None,
    offset: int = 0,
    max_items: int = 50,
    max_bytes: int = 512 * 1024,
    max_item_bytes: int = 32 * 1024,
    test_only: bool = False,
) -> dict[str, Any]:
    target = jailed(root, relative_path, directory=True)
    base = Path(os.path.realpath(root, strict=True))
    exts = {str(e).lower() for e in allowed_extensions}
    depth_cap = max(0, min(int(max_depth), 4))
    items_cap = max(1, min(int(max_items), MAX_ITEMS_CAP))
    bytes_cap = max(1024, min(int(max_bytes), MAX_TOTAL_BYTES_CAP))
    per_item_cap = max(512, min(int(max_item_bytes), MAX_ITEM_BYTES_CAP))

    if test_only:
        return {
            "mode": "knowledge_read",
            "ok": True,
            "items": [],
            "coverage_status": "UNKNOWN",
            "observed_total_items": None,
            "truncated": False,
            "source_version_label": f"host-root:{opaque_root_key}",
        }

    candidates, observed_total, truncated = _collect_candidates(
        target,
        base,
        exts=exts,
        depth_cap=depth_cap,
        items_cap=items_cap,
        item_ids=item_ids,
    )

    query_norm = (query or "").strip().lower()
    items: list[dict[str, Any]] = []
    read_bytes_spent = 0
    total_bytes = 0
    ver_hash = hashlib.sha256()
    matched = 0

    for rel_posix, file_path in candidates:
        if len(items) >= items_cap or read_bytes_spent >= bytes_cap or total_bytes >= bytes_cap:
            truncated = True
            break
        remaining = min(per_item_cap, bytes_cap - read_bytes_spent, bytes_cap - total_bytes)
        if remaining <= 0:
            truncated = True
            break
        try:
            st = _check(file_path, False)
            raw, item_trunc = _read_bounded_file(file_path, remaining)
        except (ValueError, OSError):
            continue
        # Account for actual disk bytes read BEFORE filtering/skipping (F-10).
        read_bytes_spent += len(raw)
        if b"\x00" in raw[:1024]:
            continue
        text = raw.decode("utf-8", errors="replace")
        if query_norm and query_norm not in rel_posix.lower() and query_norm not in text.lower():
            continue
        if matched < offset:
            matched += 1
            continue
        matched += 1
        blen = len(text.encode("utf-8"))
        if total_bytes + blen > bytes_cap:
            truncated = True
            break
        if item_trunc:
            truncated = True
        total_bytes += blen
        ver_hash.update(f"{rel_posix}:{st.st_size}:{int(st.st_mtime)}".encode())
        items.append(
            {
                "external_id": rel_posix,
                "title": file_path.name,
                "locator": f"host-root://{opaque_root_key}/{rel_posix}",
                "content_text": text,
                "metadata": {
                    "extension": file_path.suffix.lower(),
                    "original_size_bytes": st.st_size,
                    "truncated": item_trunc,
                },
            }
        )

    coverage = (
        "SAMPLED" if (truncated or offset > 0 or bool(query_norm) or bool(item_ids)) else "COMPLETE"
    )
    if truncated and observed_total is None:
        coverage = "UNKNOWN"

    return {
        "mode": "knowledge_read",
        "ok": True,
        "items": items,
        "coverage_status": coverage,
        "observed_total_items": observed_total,
        "truncated": truncated,
        "source_version_label": f"host-fs:{ver_hash.hexdigest()[:16]}",
    }
