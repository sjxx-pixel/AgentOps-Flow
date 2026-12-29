"""Read-only LOCAL_FILE knowledge connector enforcing workspace-scoped CONTROL_PLANE_ROOT vs HOST_COMPANION_ROOT boundaries."""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from time import monotonic
from typing import Any

from pydantic import SecretBytes

from app.adapters.protocols import (
    KnowledgeConnectionTestResult,
    KnowledgeItemData,
    KnowledgeReadBudget,
    KnowledgeReadResult,
)
from app.core.context import AccessContext
from app.core.errors import ServiceError

SKIP_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        "dist",
        "build",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
    }
)
MAX_SCANNED_ENTRIES = 2000


def _assert_safe_entry(path: Path, *, expect_dir: bool) -> os.stat_result:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        raise ServiceError(
            404, "KNOWLEDGE_PATH_NOT_FOUND", "Target knowledge path does not exist"
        ) from None
    except NotADirectoryError:
        raise ServiceError(422, "INVALID_PATH", "Target path is not a directory") from None
    except PermissionError:
        raise ServiceError(
            422, "UNSAFE_PATH", "Permission denied accessing target knowledge path"
        ) from None
    is_reparse = bool(getattr(info, "st_file_attributes", 0) & 0x0400)
    if stat.S_ISLNK(info.st_mode) or is_reparse:
        raise ServiceError(422, "UNSAFE_PATH", "Symlinks and junctions are forbidden")
    if expect_dir and not stat.S_ISDIR(info.st_mode):
        raise ServiceError(422, "INVALID_PATH", "Target path is not a directory")
    if not expect_dir and not stat.S_ISREG(info.st_mode):
        raise ServiceError(422, "INVALID_PATH", "Target path is not a regular file")
    return info


def _safe_relative_parts(relative: str) -> tuple[str, ...]:
    cleaned = relative.strip()
    if cleaned in {"", "."}:
        return ()
    if (
        cleaned.startswith("/")
        or any(ch in cleaned for ch in "\\:\x00")
        or any(ord(ch) < 32 for ch in cleaned)
    ):
        raise ServiceError(422, "UNSAFE_PATH", "Invalid relative path")
    parts = PurePosixPath(cleaned).parts
    for part in parts:
        if part in {"", ".", ".."} or part.endswith((" ", ".")):
            raise ServiceError(422, "UNSAFE_PATH", "Path traversal is forbidden")
    return parts


def _jailed_resolve(root: Path, relative: str, *, expect_dir: bool) -> Path:
    try:
        base = Path(os.path.realpath(root, strict=True))
    except FileNotFoundError:
        raise ServiceError(
            404, "KNOWLEDGE_PATH_NOT_FOUND", "Target knowledge root does not exist"
        ) from None
    except NotADirectoryError:
        raise ServiceError(422, "INVALID_PATH", "Target path is not a directory") from None
    except PermissionError:
        raise ServiceError(
            422, "UNSAFE_PATH", "Permission denied accessing target knowledge root"
        ) from None
    _assert_safe_entry(base, expect_dir=True)
    current = base
    parts = _safe_relative_parts(relative)
    for idx, part in enumerate(parts):
        current = current / part
        is_last = idx == len(parts) - 1
        _assert_safe_entry(current, expect_dir=(expect_dir or not is_last))
        try:
            resolved = Path(os.path.realpath(current, strict=True))
        except FileNotFoundError:
            raise ServiceError(
                404, "KNOWLEDGE_PATH_NOT_FOUND", "Target knowledge path does not exist"
            ) from None
        except PermissionError:
            raise ServiceError(
                422, "UNSAFE_PATH", "Permission denied accessing target knowledge path"
            ) from None
        if not resolved.is_relative_to(base):
            raise ServiceError(422, "UNSAFE_PATH", "Path escapes authorized root")
    return current


def _read_bounded_file(file_path: Path, max_item_bytes: int) -> tuple[bytes, bool]:
    """Read strictly at most max_item_bytes without lookahead over-read (F-10)."""
    with file_path.open("rb") as fh:
        file_size = os.fstat(fh.fileno()).st_size
        chunk = fh.read(max_item_bytes)
    return chunk, file_size > len(chunk)


def _trim_trailing_utf8(data: bytes) -> bytes:
    """Drop an incomplete trailing UTF-8 multibyte sequence caused by byte truncation."""
    n = len(data)
    if n == 0:
        return data
    i = n - 1
    while i >= max(0, n - 4) and (data[i] & 0xC0) == 0x80:
        i -= 1
    if i < 0:
        return data
    lead = data[i]
    if lead < 0x80:
        expected = 1
    elif 0xC2 <= lead <= 0xDF:
        expected = 2
    elif 0xE0 <= lead <= 0xEF:
        expected = 3
    elif 0xF0 <= lead <= 0xF4:
        expected = 4
    else:
        return data
    return data[:i] if (n - i) < expected else data


def _truncate_utf8_text(text: str, max_utf8_bytes: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_utf8_bytes:
        return text, False
    if max_utf8_bytes <= 0:
        return "", True
    trimmed = _trim_trailing_utf8(encoded[:max_utf8_bytes])
    return trimmed.decode("utf-8", errors="strict"), True


def _decode_gb18030(raw: bytes, *, was_truncated: bool) -> tuple[str, bool] | None:
    try:
        return raw.decode("gb18030", errors="strict"), False
    except UnicodeDecodeError:
        if not was_truncated:
            return None
    for trim in (1, 2, 3):
        if len(raw) <= trim:
            break
        try:
            return raw[:-trim].decode("gb18030", errors="strict"), True
        except UnicodeDecodeError:
            continue
    return None


def _decode_bounded_text(
    raw: bytes, *, was_truncated: bool, max_utf8_bytes: int
) -> tuple[str, str, bool]:
    """Decode UTF-8 (stripping BOM) or Windows GBK/CP936/GB18030 on valid char boundaries."""
    has_bom = raw.startswith(b"\xef\xbb\xbf")
    utf8_candidate = _trim_trailing_utf8(raw) if was_truncated else raw
    encoding = "utf-8-sig" if has_bom else "utf-8"
    text_truncated = was_truncated
    try:
        text = utf8_candidate.decode(encoding, errors="strict")
    except UnicodeDecodeError:
        gb_res = None if has_bom else _decode_gb18030(raw, was_truncated=was_truncated)
        if gb_res is not None:
            text, gb_trimmed = gb_res
            encoding = "gb18030"
            text_truncated = text_truncated or gb_trimmed
        else:
            text = utf8_candidate.decode("utf-8-sig", errors="replace")
            encoding = "utf-8-replace"
    text, cap_trimmed = _truncate_utf8_text(text, max_utf8_bytes)
    return text, encoding, (text_truncated or cap_trimmed)


def _scan_dir_bounded(
    cur_dir: Path, remaining_budget: int
) -> tuple[list[os.DirEntry[str]], bool]:
    entries: list[os.DirEntry[str]] = []
    truncated = False
    try:
        with os.scandir(cur_dir) as it:
            for entry in it:
                if len(entries) >= remaining_budget:
                    truncated = True
                    break
                entries.append(entry)
    except OSError:
        return [], False
    entries.sort(key=lambda e: e.name.lower())
    return entries, truncated


def _resolve_explicit_ids(
    target: Path,
    base: Path,
    requested_ids: list[str],
    allowed_extensions: set[str],
    deadline: float,
) -> tuple[list[tuple[str, Path]], int | None, bool, int]:
    candidates: list[tuple[str, Path]] = []
    for rel_id in requested_ids:
        if monotonic() > deadline:
            return candidates, None, True, len(candidates)
        try:
            file_path = _jailed_resolve(target, rel_id, expect_dir=False)
        except (ServiceError, OSError):
            continue
        if file_path.suffix.lower() not in allowed_extensions:
            continue
        candidates.append((file_path.relative_to(base).as_posix(), file_path))
    return candidates, len(candidates), False, len(requested_ids)


def _collect_control_plane_candidates(
    target: Path,
    base: Path,
    *,
    allowed_extensions: set[str],
    max_depth: int,
    requested_ids: list[str] | None,
    deadline: float,
) -> tuple[list[tuple[str, Path]], int | None, bool, int]:
    if requested_ids:
        return _resolve_explicit_ids(target, base, requested_ids, allowed_extensions, deadline)

    candidates: list[tuple[str, Path]] = []

    truncated = False
    scanned = 0
    stack: list[tuple[Path, int]] = [(target, 0)]
    while stack and not truncated:
        if monotonic() > deadline:
            truncated = True
            break
        cur_dir, depth = stack.pop()
        entries, dir_trunc = _scan_dir_bounded(cur_dir, MAX_SCANNED_ENTRIES - scanned)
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
                if entry.name.casefold() in SKIP_DIRS or entry.name.startswith("."):
                    continue
                if depth < max_depth:
                    subdirs.append((path, depth + 1))
                else:
                    truncated = True
            elif stat.S_ISREG(info.st_mode) and path.suffix.lower() in allowed_extensions:
                candidates.append((path.relative_to(base).as_posix(), path))
        stack.extend(reversed(subdirs))
    return candidates, (None if truncated else len(candidates)), truncated, scanned


def _read_control_plane_files(
    root: Path,
    *,
    root_label: str,
    relative_path: str,
    allowed_extensions: set[str],
    max_depth: int,
    retrieval_config: dict[str, Any],
    budget: KnowledgeReadBudget,
    workspace_isolated: bool,
) -> KnowledgeReadResult:
    deadline = monotonic() + budget.timeout_seconds
    target = _jailed_resolve(root, relative_path, expect_dir=True)
    base = Path(os.path.realpath(root, strict=True))
    query = str(retrieval_config.get("query") or "").strip().lower()
    raw_ids = retrieval_config.get("item_ids")
    requested_ids = [str(x) for x in raw_ids] if isinstance(raw_ids, list) else None
    offset = int(retrieval_config.get("offset") or 0)

    candidates, observed_total, truncated, scanned = _collect_control_plane_candidates(
        target,
        base,
        allowed_extensions=allowed_extensions,
        max_depth=max_depth,
        requested_ids=requested_ids,
        deadline=deadline,
    )

    items: list[KnowledgeItemData] = []
    read_bytes_spent = 0
    total_bytes = 0
    version_hasher = hashlib.sha256()
    matched_index = 0

    for rel_posix, file_path in candidates:
        if (
            monotonic() > deadline
            or len(items) >= budget.max_items
            or read_bytes_spent >= budget.max_bytes
            or total_bytes >= budget.max_bytes
        ):
            truncated = True
            break
        remaining_bytes = min(
            budget.max_item_bytes,
            budget.max_bytes - read_bytes_spent,
            budget.max_bytes - total_bytes,
        )
        if remaining_bytes <= 0:
            truncated = True
            break
        try:
            st = _assert_safe_entry(file_path, expect_dir=False)
            raw_bytes, item_truncated = _read_bounded_file(file_path, remaining_bytes)
        except (ServiceError, OSError):
            continue
        # Account for actual disk bytes read BEFORE filtering/skipping (F-10).
        read_bytes_spent += len(raw_bytes)
        if b"\x00" in raw_bytes[:1024]:
            continue
        utf8_budget = min(budget.max_item_bytes, budget.max_bytes - total_bytes)
        text, detected_encoding, item_truncated = _decode_bounded_text(
            raw_bytes, was_truncated=item_truncated, max_utf8_bytes=utf8_budget
        )
        if not text and raw_bytes:
            truncated = True
            break
        if query and query not in rel_posix.lower() and query not in text.lower():
            continue
        if matched_index < offset:
            matched_index += 1
            continue
        matched_index += 1
        byte_len = len(text.encode("utf-8"))
        if total_bytes + byte_len > budget.max_bytes:
            truncated = True
            break
        if item_truncated:
            truncated = True
        total_bytes += byte_len
        version_hasher.update(f"{rel_posix}:{st.st_size}:{int(st.st_mtime)}".encode())
        items.append(
            KnowledgeItemData(
                external_id=rel_posix,
                title=file_path.name,
                locator=f"control-plane://{root_label}/{rel_posix}",
                content_text=text,
                metadata={
                    "extension": file_path.suffix.lower(),
                    "original_size_bytes": st.st_size,
                    "truncated": item_truncated,
                    "encoding": detected_encoding,
                },
            )
        )

    coverage: str = (
        "SAMPLED"
        if (truncated or offset > 0 or bool(query) or bool(requested_ids))
        else "COMPLETE"
    )
    if truncated and observed_total is None:
        coverage = "UNKNOWN"

    return KnowledgeReadResult(
        items=tuple(items),
        version_strength="OBSERVED_HASH",
        coverage_status=coverage,  # type: ignore[arg-type]
        observed_total_items=observed_total,
        truncated=truncated,
        source_version_label=f"cp-fs:{version_hasher.hexdigest()[:16]}",
        provenance={
            "file_boundary_kind": "CONTROL_PLANE_ROOT",
            "root_name": root_label,
            "workspace_isolated": workspace_isolated,
            "relative_path": relative_path,
            "scanned_entries": scanned,
        },
    )


HostCompanionFileReader = Callable[
    [AccessContext, dict[str, Any], dict[str, Any], KnowledgeReadBudget, bool],
    dict[str, Any],
]


class LocalFileKnowledgeConnector:
    kind = "LOCAL_FILE"
    supported_capabilities = frozenset(
        {"TEST_CONNECTION", "READ_ITEMS", "SEARCH", "RESOLVE_IDS", "DETECT_VERSION"}
    )

    def __init__(
        self,
        control_plane_roots: tuple[Path, ...],
        *,
        shared_control_plane_roots: tuple[Path, ...] = (),
        host_companion_reader: HostCompanionFileReader | None = None,
    ):
        self.control_plane_roots = control_plane_roots
        self.shared_control_plane_roots = shared_control_plane_roots
        self.host_companion_reader = host_companion_reader

    @staticmethod
    def _resolve_workspace_subdir(root_dir: Path, workspace_id: str) -> Path:
        try:
            return _jailed_resolve(root_dir, workspace_id, expect_dir=True)
        except FileNotFoundError:
            raise ServiceError(
                404,
                "KNOWLEDGE_ROOT_NOT_FOUND",
                "Workspace directory does not exist under control-plane knowledge root",
            ) from None
        except ServiceError as exc:
            if exc.code == "KNOWLEDGE_PATH_NOT_FOUND":
                raise ServiceError(
                    404,
                    "KNOWLEDGE_ROOT_NOT_FOUND",
                    "Workspace directory does not exist under control-plane knowledge root",
                ) from None
            raise

    def _resolve_control_plane_root(
        self, ctx: AccessContext, config: dict[str, Any]
    ) -> tuple[Path, str, bool]:
        """Resolve workspace-scoped root (<root>/<workspace_id>) unless explicitly shared (F-09)."""
        root_name = config.get("root_name")
        ws_roots = [Path(r).resolve() for r in self.control_plane_roots]
        shared_roots = [Path(r).resolve() for r in self.shared_control_plane_roots]

        if not ws_roots and not shared_roots:
            raise ServiceError(
                422,
                "CONTROL_PLANE_ROOT_NOT_CONFIGURED",
                "No control-plane local knowledge roots are configured",
            )

        if root_name:
            for candidate in ws_roots:
                if candidate.name == root_name:
                    ws_dir = self._resolve_workspace_subdir(candidate, ctx.workspace_id)
                    return ws_dir, candidate.name, True
            for candidate in shared_roots:
                if candidate.name == root_name:
                    if not candidate.exists():
                        raise ServiceError(404, "KNOWLEDGE_ROOT_NOT_FOUND", "Shared root not found")
                    return candidate, candidate.name, False
            raise ServiceError(
                422,
                "KNOWLEDGE_ROOT_NOT_ALLOWED",
                f"Control-plane knowledge root '{root_name}' is not in the configured allowlist",
            )

        if ws_roots:
            chosen = ws_roots[0]
            if not chosen.exists():
                raise ServiceError(404, "KNOWLEDGE_ROOT_NOT_FOUND", "Configured control-plane root does not exist")
            ws_dir = self._resolve_workspace_subdir(chosen, ctx.workspace_id)
            return ws_dir, chosen.name, True

        chosen_shared = shared_roots[0]
        if not chosen_shared.exists():
            raise ServiceError(404, "KNOWLEDGE_ROOT_NOT_FOUND", "Shared control-plane root does not exist")
        return chosen_shared, chosen_shared.name, False

    def _run_host_companion(
        self,
        ctx: AccessContext,
        config: dict[str, Any],
        retrieval_config: dict[str, Any],
        budget: KnowledgeReadBudget,
        test_only: bool,
    ) -> dict[str, Any]:
        if self.host_companion_reader is None:
            raise ServiceError(
                503,
                "HOST_COMPANION_UNAVAILABLE",
                "Host Companion knowledge file reader is not configured on this server",
            )
        return self.host_companion_reader(ctx, config, retrieval_config, budget, test_only)

    def test_connection(
        self,
        ctx: AccessContext,
        config: dict[str, Any],
        secret: SecretBytes | None,
        budget: KnowledgeReadBudget,
    ) -> KnowledgeConnectionTestResult:
        del secret
        cfg = dict(config)
        boundary = str(cfg.get("file_boundary_kind") or "CONTROL_PLANE_ROOT")
        if boundary == "HOST_COMPANION_ROOT":
            res = self._run_host_companion(ctx, cfg, {"limit": 1, "offset": 0}, budget, True)
            return KnowledgeConnectionTestResult(
                ok=True,
                version_strength="OBSERVED_HASH",
                source_version_label=res.get("source_version_label"),
                observed_total_items=res.get("observed_total_items"),
                detail="Verified read-only access via paired v1.5 Host Companion authorized root",
                provenance={
                    "file_boundary_kind": "HOST_COMPANION_ROOT",
                    "host_id": str(cfg.get("host_id")),
                    "authorized_root_id": str(cfg.get("authorized_root_id")),
                    "relative_path": cfg.get("relative_path", "."),
                },
            )

        root, root_label, ws_isolated = self._resolve_control_plane_root(ctx, cfg)
        rel = str(cfg.get("relative_path") or ".")
        _jailed_resolve(root, rel, expect_dir=True)
        return KnowledgeConnectionTestResult(
            ok=True,
            version_strength="OBSERVED_HASH",
            source_version_label=f"cp-root:{root_label}",
            observed_total_items=None,
            detail="Verified jailed read-only control-plane knowledge directory",
            provenance={
                "file_boundary_kind": "CONTROL_PLANE_ROOT",
                "root_name": root_label,
                "workspace_isolated": ws_isolated,
                "relative_path": rel,
            },
        )

    def read_snapshot(
        self,
        ctx: AccessContext,
        config: dict[str, Any],
        secret: SecretBytes | None,
        retrieval_config: dict[str, Any],
        budget: KnowledgeReadBudget,
    ) -> KnowledgeReadResult:
        del secret
        cfg = dict(config)
        rc = dict(retrieval_config)
        boundary = str(cfg.get("file_boundary_kind") or "CONTROL_PLANE_ROOT")
        if boundary == "HOST_COMPANION_ROOT":
            res = self._run_host_companion(ctx, cfg, rc, budget, False)
            items = tuple(
                KnowledgeItemData(
                    external_id=str(it["external_id"]),
                    title=it.get("title"),
                    locator=str(it["locator"]),
                    content_text=str(it["content_text"]),
                    metadata=dict(it.get("metadata") or {}),
                )
                for it in res.get("items", [])
            )
            return KnowledgeReadResult(
                items=items,
                version_strength="OBSERVED_HASH",
                coverage_status=res.get("coverage_status", "UNKNOWN"),
                observed_total_items=res.get("observed_total_items"),
                truncated=bool(res.get("truncated", False)),
                source_version_label=res.get("source_version_label"),
                provenance={
                    "file_boundary_kind": "HOST_COMPANION_ROOT",
                    "host_id": str(cfg.get("host_id")),
                    "authorized_root_id": str(cfg.get("authorized_root_id")),
                    "relative_path": cfg.get("relative_path", "."),
                },
            )

        root, root_label, ws_isolated = self._resolve_control_plane_root(ctx, cfg)
        sub = str(rc.get("path") or cfg.get("relative_path") or ".")
        if rc.get("path") and str(cfg.get("relative_path") or ".") != ".":
            base_rel = str(cfg.get("relative_path")).strip("/")
            extra = str(rc["path"]).strip("/")
            sub = f"{base_rel}/{extra}" if extra and extra != "." else base_rel
        exts = {str(e).lower() for e in (cfg.get("allowed_extensions") or [".md", ".txt"])}
        max_depth = int(cfg.get("max_depth", 3))
        return _read_control_plane_files(
            root,
            root_label=root_label,
            relative_path=sub,
            allowed_extensions=exts,
            max_depth=max_depth,
            retrieval_config=rc,
            budget=budget,
            workspace_isolated=ws_isolated,
        )
