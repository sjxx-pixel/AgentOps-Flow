"""Directory ownership normalization, trusted identity extraction, and overlap checks."""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.context import AccessContext
from app.core.db import scoped
from app.core.errors import ServiceError
from app.models import (
    AuthorizedRoot,
    DevelopmentHost,
    DevelopmentHostCommand,
    LocalProjectBinding,
    Project,
    Workspace,
)
from app.schemas import local_workspace as schemas

HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
KEY_ID_RE = re.compile(r"^[0-9a-f]{8,64}$")
PathRelation = Literal["EXACT", "INSIDE_BOUND_PARENT", "CONTAINS_BOUND_CHILD"]
CASE_INSENSITIVE_OS = frozenset({"WINDOWS", "WSL2"})


def normalize_relative_path(value: str) -> str:
    """Lexical checks only. The host must also reject symlinks and junctions."""
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 512
        or value.startswith("/")
        or any(char in value for char in ("\\", ":", "\0"))
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
        or any(part != "." and part.endswith((" ", ".")) for part in value.split("/"))
    ):
        raise ServiceError(
            422, "INVALID_RELATIVE_PATH", "Expected a safe relative path"
        )
    parts = PurePosixPath(value).parts
    if ".." in parts:
        raise ServiceError(
            422, "INVALID_RELATIVE_PATH", "Expected a safe relative path"
        )
    return PurePosixPath(value).as_posix()


def _path_segments(relative_path: str, *, case_insensitive: bool) -> tuple[str, ...]:
    norm = normalize_relative_path(relative_path)
    if norm == ".":
        return ()
    parts = PurePosixPath(norm).parts
    if case_insensitive:
        return tuple(part.casefold() for part in parts)
    return parts


def lexical_path_relation(
    candidate_rel: str,
    existing_rel: str,
    *,
    case_insensitive: bool,
) -> PathRelation | None:
    """Return exact or parent/child relationship between two normalized relative paths."""
    cand = _path_segments(candidate_rel, case_insensitive=case_insensitive)
    exist = _path_segments(existing_rel, case_insensitive=case_insensitive)
    if cand == exist:
        return "EXACT"
    if len(exist) < len(cand) and cand[: len(exist)] == exist:
        return "INSIDE_BOUND_PARENT"
    if len(cand) < len(exist) and exist[: len(cand)] == cand:
        return "CONTAINS_BOUND_CHILD"
    return None


ALLOWED_IDENTITY_KEYS = frozenset({"version", "key_id", "self", "ancestors"})


def is_valid_directory_identity(raw: Any) -> bool:
    """Validate opaque host-generated HMAC directory identity shape (zero extra/path fields)."""
    if not isinstance(raw, dict) or set(raw.keys()) != ALLOWED_IDENTITY_KEYS:
        return False
    if raw.get("version") != 1:
        return False
    key_id = raw.get("key_id")
    self_tok = raw.get("self")
    ancestors = raw.get("ancestors")
    if (
        not isinstance(key_id, str)
        or not KEY_ID_RE.fullmatch(key_id)
        or not isinstance(self_tok, str)
        or not HEX64_RE.fullmatch(self_tok)
        or not isinstance(ancestors, list)
        or len(ancestors) > 64
    ):
        return False
    return all(isinstance(a, str) and bool(HEX64_RE.fullmatch(a)) for a in ancestors)


def canonicalize_directory_identity(raw: Any) -> dict[str, Any] | None:
    """Return a clean 4-field canonical directory identity dict, or None if invalid."""
    if not is_valid_directory_identity(raw):
        return None
    return {
        "version": 1,
        "key_id": str(raw["key_id"]),
        "self": str(raw["self"]),
        "ancestors": [str(a) for a in raw["ancestors"]],
    }


def _strip_or_canonicalize_identity(node: dict[str, Any]) -> None:
    if "directory_identity" not in node:
        return
    clean = canonicalize_directory_identity(node["directory_identity"])
    if clean is None:
        node.pop("directory_identity", None)
    else:
        node["directory_identity"] = clean


def sanitize_discovery_result_identities(result_json: Any) -> Any:
    """Canonicalize or strip directory_identity objects inside a DISCOVER result payload."""
    if not isinstance(result_json, dict):
        return result_json
    cleaned = dict(result_json)
    _strip_or_canonicalize_identity(cleaned)
    mode = cleaned.get("mode")
    if mode == "browse" and isinstance(cleaned.get("entries"), list):
        entries = []
        for entry in cleaned["entries"]:
            if isinstance(entry, dict):
                copy = dict(entry)
                _strip_or_canonicalize_identity(copy)
                entries.append(copy)
            else:
                entries.append(entry)
        cleaned["entries"] = entries
    elif mode == "inspect" and isinstance(cleaned.get("project"), dict):
        proj = dict(cleaned["project"])
        _strip_or_canonicalize_identity(proj)
        cleaned["project"] = proj
    elif mode == "projects" and isinstance(cleaned.get("projects"), list):
        projects = []
        for proj in cleaned["projects"]:
            if isinstance(proj, dict):
                copy = dict(proj)
                _strip_or_canonicalize_identity(copy)
                projects.append(copy)
            else:
                projects.append(proj)
        cleaned["projects"] = projects
    return cleaned


def identity_relation(
    candidate: dict[str, Any] | None,
    existing: dict[str, Any] | None,
) -> PathRelation | None:
    """Compare two opaque HMAC directory identities across roots on the same physical host."""
    if (
        candidate is None
        or existing is None
        or not is_valid_directory_identity(candidate)
        or not is_valid_directory_identity(existing)
    ):
        return None
    if candidate["key_id"] != existing["key_id"]:
        return None
    if candidate["self"] == existing["self"]:
        return "EXACT"
    if existing["self"] in candidate["ancestors"]:
        return "INSIDE_BOUND_PARENT"
    if candidate["self"] in existing["ancestors"]:
        return "CONTAINS_BOUND_CHILD"
    return None


def collect_identities_from_result(
    result_json: Any, *, case_insensitive: bool = False
) -> dict[str, dict[str, Any]]:
    """Extract validated relative_path -> directory_identity map from a DISCOVER result."""
    if not isinstance(result_json, dict):
        return {}
    found: dict[str, dict[str, Any]] = {}

    def _record(rel_raw: Any, ident: Any) -> None:
        canonical = canonicalize_directory_identity(ident)
        if not isinstance(rel_raw, str) or canonical is None:
            return
        try:
            norm = normalize_relative_path(rel_raw)
        except ServiceError:
            return
        key = norm.casefold() if case_insensitive else norm
        found[key] = canonical

    mode = result_json.get("mode")
    if mode == "browse":
        _record(result_json.get("relative_path"), result_json.get("directory_identity"))
        for entry in result_json.get("entries") or []:
            if isinstance(entry, dict):
                _record(entry.get("relative_path"), entry.get("directory_identity"))
    elif mode == "inspect":
        proj = result_json.get("project")
        if isinstance(proj, dict):
            _record(proj.get("relative_path"), proj.get("directory_identity"))
    elif mode == "projects":
        for proj in result_json.get("projects") or []:
            if isinstance(proj, dict):
                _record(proj.get("relative_path"), proj.get("directory_identity"))
    return found


def extract_trusted_directory_identity(
    db: Session,
    ctx: AccessContext,
    command_id: str | None,
    *,
    host: DevelopmentHost,
    root: AuthorizedRoot,
    relative_path: str,
) -> dict[str, Any] | None:
    """Retrieve a verified directory identity from an authenticated SUCCEEDED DISCOVER command."""
    if not command_id:
        return None
    cmd = db.scalar(
        scoped(ctx, DevelopmentHostCommand).where(
            DevelopmentHostCommand.id == command_id,
            DevelopmentHostCommand.host_id == host.id,
            DevelopmentHostCommand.command_type == "DISCOVER",
            DevelopmentHostCommand.target_type == "AUTHORIZED_ROOT",
            DevelopmentHostCommand.target_id == root.id,
            DevelopmentHostCommand.status == "SUCCEEDED",
        )
    )
    if cmd is None or not isinstance(cmd.result_json, dict):
        return None
    case_insensitive = host.os_family in CASE_INSENSITIVE_OS
    mapping = collect_identities_from_result(
        cmd.result_json, case_insensitive=case_insensitive
    )
    norm = normalize_relative_path(relative_path)
    key = norm.casefold() if case_insensitive else norm
    return mapping.get(key)


def backfill_null_binding_identities(
    db: Session,
    ctx: AccessContext,
    host: DevelopmentHost,
    root_id: str,
    result_json: Any,
) -> None:
    """Opportunistically attest legacy bindings that still have NULL directory_identity_json.

    Refuses to persist incomparable key_ids or overlapping identities across peers on the
    same physical host so legacy backfills never corrupt cross-root ownership comparability.
    """
    case_insensitive = host.os_family in CASE_INSENSITIVE_OS
    mapping = collect_identities_from_result(
        result_json, case_insensitive=case_insensitive
    )
    if not mapping:
        return
    lock_workspace_for_binding(db, ctx)
    all_existing = _load_host_bindings_with_projects(db, ctx, host)
    existing_key_ids: set[str] = {
        str(peer.directory_identity_json["key_id"])
        for peer, _ in all_existing
        if isinstance(peer.directory_identity_json, dict)
        and is_valid_directory_identity(peer.directory_identity_json)
    }
    rows = list(
        db.scalars(
            scoped(ctx, LocalProjectBinding)
            .where(
                LocalProjectBinding.host_id == host.id,
                LocalProjectBinding.authorized_root_id == root_id,
                LocalProjectBinding.directory_identity_json.is_(None),
            )
            .with_for_update()
        )
    )
    for row in rows:
        try:
            norm = normalize_relative_path(row.relative_path)
        except ServiceError:
            continue
        key = norm.casefold() if case_insensitive else norm
        ident = canonicalize_directory_identity(mapping.get(key))
        if ident is None:
            continue
        if existing_key_ids and ident["key_id"] not in existing_key_ids:
            continue
        conflicts_with_peer = any(
            peer.id != row.id
            and identity_relation(ident, peer.directory_identity_json) is not None
            for peer, _ in all_existing
        )
        if not conflicts_with_peer:
            row.directory_identity_json = ident
            existing_key_ids.add(str(ident["key_id"]))


def _physical_host_ids(
    db: Session, ctx: AccessContext, host: DevelopmentHost
) -> list[str]:
    if not host.host_fingerprint:
        return [host.id]
    rows = list(
        db.scalars(
            scoped(ctx, DevelopmentHost)
            .with_only_columns(DevelopmentHost.id)
            .where(DevelopmentHost.host_fingerprint == host.host_fingerprint)
        )
    )
    return rows if host.id in rows else [host.id, *rows]


def _load_host_bindings_with_projects(
    db: Session, ctx: AccessContext, host: DevelopmentHost
) -> list[tuple[LocalProjectBinding, Project]]:
    host_ids = _physical_host_ids(db, ctx, host)
    query = (
        select(LocalProjectBinding, Project)
        .join(
            Project,
            (Project.workspace_id == LocalProjectBinding.workspace_id)
            & (Project.id == LocalProjectBinding.project_id),
        )
        .where(
            LocalProjectBinding.workspace_id == ctx.workspace_id,
            LocalProjectBinding.host_id.in_(host_ids),
        )
        .order_by(LocalProjectBinding.created_at, LocalProjectBinding.id)
    )
    return [(binding, project) for binding, project in db.execute(query).all()]


def _relation_against_binding(
    candidate_root_id: str,
    candidate_rel: str,
    candidate_ident: dict[str, Any] | None,
    existing: LocalProjectBinding,
    *,
    case_insensitive: bool,
) -> PathRelation | None:
    if existing.authorized_root_id == candidate_root_id:
        lex = lexical_path_relation(
            candidate_rel, existing.relative_path, case_insensitive=case_insensitive
        )
        if lex is not None:
            return lex
    return identity_relation(candidate_ident, existing.directory_identity_json)


def evaluate_directory_statuses(
    db: Session,
    ctx: AccessContext,
    host: DevelopmentHost,
    root: AuthorizedRoot,
    candidates: list[tuple[str, dict[str, Any] | None]],
) -> dict[str, schemas.DirectoryPathStatusView]:
    """Read-only ownership classification for UI badges in Browse & Batch Discovery."""
    case_insensitive = host.os_family in CASE_INSENSITIVE_OS
    existing_pairs = _load_host_bindings_with_projects(db, ctx, host)
    statuses: dict[str, schemas.DirectoryPathStatusView] = {}
    for raw_rel, ident in candidates:
        rel = normalize_relative_path(raw_rel)
        conflicts: list[schemas.DirectoryConflictItem] = []
        for binding, proj in existing_pairs:
            relation = _relation_against_binding(
                root.id, rel, ident, binding, case_insensitive=case_insensitive
            )
            if relation is not None:
                conflicts.append(
                    schemas.DirectoryConflictItem(
                        binding_id=binding.id,
                        project_id=proj.id,
                        project_name=proj.name,
                        project_status=proj.status,
                        authorized_root_id=binding.authorized_root_id,
                        relative_path=binding.relative_path,
                        relation=relation,
                    )
                )
        exact = next((c for c in conflicts if c.relation == "EXACT"), None)
        if exact is not None:
            status_val: Literal[
                "UNBOUND",
                "BOUND_ACTIVE",
                "BOUND_ARCHIVED",
                "CONTAINS_BOUND_CHILD",
                "INSIDE_BOUND_PARENT",
            ] = (
                "BOUND_ARCHIVED"
                if exact.project_status == "ARCHIVED"
                else "BOUND_ACTIVE"
            )
        elif any(c.relation == "INSIDE_BOUND_PARENT" for c in conflicts):
            status_val = "INSIDE_BOUND_PARENT"
        elif any(c.relation == "CONTAINS_BOUND_CHILD" for c in conflicts):
            status_val = "CONTAINS_BOUND_CHILD"
        else:
            status_val = "UNBOUND"
        statuses[rel] = schemas.DirectoryPathStatusView(
            relative_path=rel,
            status=status_val,
            conflicts=conflicts,
        )
    return statuses


def lock_workspace_for_binding(db: Session, ctx: AccessContext) -> None:
    """Serialize cross-root binding ownership checks on both SQLite and PostgreSQL."""
    db.scalar(
        select(Workspace.id)
        .where(Workspace.id == ctx.workspace_id)
        .with_for_update()
    )


def _check_intra_batch_conflicts(
    candidates: list[tuple[str, dict[str, Any] | None]],
    *,
    case_insensitive: bool,
) -> None:
    for idx, (rel_a, ident_a) in enumerate(candidates):
        for rel_b, ident_b in candidates[idx + 1 :]:
            relation = lexical_path_relation(
                rel_a, rel_b, case_insensitive=case_insensitive
            ) or identity_relation(ident_a, ident_b)
            if relation == "EXACT":
                raise ServiceError(
                    409,
                    "DIRECTORY_ALREADY_BOUND",
                    f"Duplicate directory '{rel_b}' in registration batch",
                    details={"relative_path": rel_b, "relation": "EXACT"},
                )
            if relation in {"INSIDE_BOUND_PARENT", "CONTAINS_BOUND_CHILD"}:
                raise ServiceError(
                    409,
                    "DIRECTORY_OVERLAP_CONFLICT",
                    f"Overlapping directories '{rel_a}' and '{rel_b}' in registration batch",
                    details={
                        "relative_path": rel_b,
                        "conflicting_path": rel_a,
                        "relation": relation,
                    },
                )


def _assert_cross_root_identities_comparable(
    existing_pairs: list[tuple[LocalProjectBinding, Project]],
    root_id: str,
    normalized: list[tuple[str, dict[str, Any] | None]],
) -> None:
    """Fail closed when cross-root physical ownership cannot be cryptographically compared."""
    cross_root = [
        (b, p) for b, p in existing_pairs if b.authorized_root_id != root_id
    ]
    if not cross_root:
        return
    for rel, ident in normalized:
        if not is_valid_directory_identity(ident) or ident is None:
            raise ServiceError(
                409,
                "DIRECTORY_IDENTITY_REQUIRED",
                f"Authenticated host discovery identity is required for '{rel}' to verify non-overlap with bindings on other authorized roots; re-run discovery and retry.",
                details={
                    "relative_path": rel,
                    "reason": "CANDIDATE_IDENTITY_MISSING",
                },
            )
        for existing_binding, existing_proj in cross_root:
            existing_ident = existing_binding.directory_identity_json
            if (
                existing_ident is None
                or not is_valid_directory_identity(existing_ident)
                or existing_ident["key_id"] != ident["key_id"]
            ):
                raise ServiceError(
                    409,
                    "DIRECTORY_IDENTITY_REQUIRED",
                    f"Existing project '{existing_proj.name}' on another authorized root lacks a comparable directory identity; re-run host discovery on its root first.",
                    details={
                        "relative_path": rel,
                        "reason": "EXISTING_IDENTITY_UNVERIFIED",
                        "conflicting_project_id": existing_proj.id,
                        "conflicting_project_name": existing_proj.name,
                        "conflicting_authorized_root_id": existing_binding.authorized_root_id,
                    },
                )


def assert_no_directory_conflicts(
    db: Session,
    ctx: AccessContext,
    host: DevelopmentHost,
    root: AuthorizedRoot,
    candidates: list[tuple[str, dict[str, Any] | None]],
) -> None:
    """Enforce exact-duplicate and ancestor/descendant ownership invariants under write lock."""
    lock_workspace_for_binding(db, ctx)
    case_insensitive = host.os_family in CASE_INSENSITIVE_OS
    normalized = [
        (normalize_relative_path(r), canonicalize_directory_identity(ident))
        for r, ident in candidates
    ]
    _check_intra_batch_conflicts(normalized, case_insensitive=case_insensitive)
    existing_pairs = _load_host_bindings_with_projects(db, ctx, host)
    _assert_cross_root_identities_comparable(existing_pairs, root.id, normalized)
    statuses = evaluate_directory_statuses(db, ctx, host, root, normalized)
    for rel, _ in normalized:
        view = statuses[rel]
        if not view.conflicts:
            continue
        exact = [c for c in view.conflicts if c.relation == "EXACT"]
        if exact:
            first = exact[0]
            state_hint = "archived" if first.project_status == "ARCHIVED" else "active"
            raise ServiceError(
                409,
                "DIRECTORY_ALREADY_BOUND",
                f"Directory '{rel}' is already bound to {state_hint} project '{first.project_name}'",
                details={
                    "relative_path": rel,
                    "conflicts": [c.model_dump(mode="json") for c in exact],
                },
            )
        first = view.conflicts[0]
        msg = (
            f"Directory '{rel}' is inside already-bound project '{first.project_name}'"
            if first.relation == "INSIDE_BOUND_PARENT"
            else f"Directory '{rel}' contains already-bound project '{first.project_name}'"
        )
        raise ServiceError(
            409,
            "DIRECTORY_OVERLAP_CONFLICT",
            msg,
            details={
                "relative_path": rel,
                "conflicts": [c.model_dump(mode="json") for c in view.conflicts],
            },
        )
