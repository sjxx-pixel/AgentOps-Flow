"""Physical split isolation, authenticated manifest loading, and retirement (PQA-01..03).

Hardened against Pass 1 & Pass 2 audit findings (P0-01, P0-02, P1-07..P1-10, P1-N02..P1-N04, P1-20):
- Atomic UTF-8 LF writes refusing existing OR dangling symlinks/junctions on every destination.
- Full-repo isolation scan requiring an existing inspectable directory, failing closed on
  unreadable paths (strict mode), scanning PEM private-key blocks across all small files
  regardless of extension, and detecting pqa-manifest-v1 payloads regardless of filename.
- `load_authenticated_split` verifies schema_version, containment, non-links, file SHA-256s,
  exact adjudication coverage, AND declared membership sets (`project_ids`, `source_document_ids`,
  `source_document_sha256s`, `business_case_group_ids`).
- `verify_split_disjointness` additionally checks `case_key` and ALL embedded
  `authoritative_evidence` document IDs & SHA-256 hashes across splits (`P1-N02`).
- `retire_hidden_family` computes transitive document-family closure (`P1-09`), validates
  replenishment independence against remaining active cases (`P1-N04`), authenticates the
  existing public regression manifest BEFORE any disk mutation (`P0-02`), scrubs sensitive
  project context/conversation/evidence/reviewer fields on public export, and updates both
  destinations atomically via temp-file + `os.replace`.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from qa.platform_qa.models import (
    AdjudicationRecord,
    BenchmarkCase,
    RETIREMENT_LIFECYCLE_ORDER,
    RetiredFamilyRecord,
    SplitKind,
    SplitManifest,
    canonical_json,
    sha256_canonical,
    sha256_file,
    utc_now_iso,
)

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SKIP_SCAN_DIRS = frozenset(
    {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
)
_PRIVATE_KEY_RE = re.compile(rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\r\n]+[A-Za-z0-9+/=\r\n]{16,}")
_PRIVATE_KEY_HEADER_RE = re.compile(rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_MAX_MANIFEST_SCAN_BYTES = 33_554_432


def _stream_file_contains(path: Path, patterns: tuple[re.Pattern[bytes], ...]) -> set[int]:
    """Stream files of ANY size (no 256 KiB blind spot) with overlap to detect patterns (P1-07)."""
    matched: set[int] = set()
    tail = b""
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            window = tail + chunk
            for idx, pat in enumerate(patterns):
                if idx not in matched and pat.search(window):
                    matched.add(idx)
            if len(matched) == len(patterns):
                break
            tail = window[-256:]
    return matched


def _is_link_or_reparse(path: Path) -> bool:
    """Detect symlinks & junctions including DANGLING links where .exists() is False (P0-01)."""
    try:
        if os.path.islink(path):
            return True
        if hasattr(path, "is_junction") and path.is_junction():
            return True
    except OSError:
        return True
    return False


def _has_linked_component(path: Path, stop_at: Path | None = None) -> bool:
    cur = path
    stop = stop_at.resolve() if stop_at is not None else None
    visited: set[Path] = set()
    while True:
        if cur in visited:
            return True
        visited.add(cur)
        if _is_link_or_reparse(cur):
            return True
        if stop is not None:
            try:
                if cur.resolve() == stop:
                    break
            except OSError:
                return True
        if cur.parent == cur:
            break
        cur = cur.parent
    return False


def _is_within(child: Path, parent: Path) -> bool:
    child_resolved = child.resolve()
    parent_resolved = parent.resolve()
    try:
        child_resolved.relative_to(parent_resolved)
        return True
    except ValueError:
        return False


def _write_lf_text(path: Path, text: str, *, within_root: Path | None = None) -> None:
    """Atomically write deterministic UTF-8 LF bytes; refuse links/dangling links (P0-01, P1-20)."""
    if _is_link_or_reparse(path) or _is_link_or_reparse(path.parent):
        raise ValueError(f"Refusing to write through symlink/junction: {path}")
    if within_root is not None:
        if _has_linked_component(path, stop_at=within_root):
            raise ValueError(f"Destination traverses symlink/junction: {path}")
        if not _is_within(path, within_root):
            raise ValueError(f"Destination escapes root {within_root}: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    data = text.replace("\r\n", "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".aof_tmp_", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_jsonl_cases(path: Path) -> list[BenchmarkCase]:
    cases: list[BenchmarkCase] = []
    seen_keys: set[str] = set()
    if not path.exists():
        raise FileNotFoundError(f"Missing cases file: {path}")
    for line_no, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        stripped = raw.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON at {path}:{line_no}: {exc}") from exc
        case = BenchmarkCase.from_dict(obj)
        if case.case_key in seen_keys:
            raise ValueError(f"Duplicate case_key {case.case_key!r} at {path}:{line_no}")
        seen_keys.add(case.case_key)
        cases.append(case)
    return cases


def write_jsonl_cases(
    path: Path, cases: list[BenchmarkCase], *, within_root: Path | None = None
) -> str:
    seen: set[str] = set()
    for c in cases:
        if c.case_key in seen:
            raise ValueError(f"Duplicate case_key {c.case_key!r}")
        seen.add(c.case_key)
    ordered = sorted(cases, key=lambda c: c.case_key)
    payload = "\n".join(canonical_json(c.to_dict()) for c in ordered)
    if payload:
        payload += "\n"
    _write_lf_text(path, payload, within_root=within_root)
    return sha256_file(path)


def load_jsonl_adjudications(path: Path) -> dict[str, AdjudicationRecord]:
    records: dict[str, AdjudicationRecord] = {}
    if not path.exists():
        raise FileNotFoundError(f"Missing adjudications file: {path}")
    for line_no, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        stripped = raw.strip()
        if not stripped:
            continue
        obj = json.loads(stripped)
        rec = AdjudicationRecord.from_dict(obj)
        if rec.case_key in records:
            raise ValueError(
                f"Duplicate adjudication for case_key={rec.case_key!r} at line {line_no}"
            )
        records[rec.case_key] = rec
    return records


def write_jsonl_adjudications(
    path: Path, records: dict[str, AdjudicationRecord], *, within_root: Path | None = None
) -> str:
    ordered = [records[k] for k in sorted(records)]
    payload = "\n".join(canonical_json(r.to_dict()) for r in ordered)
    if payload:
        payload += "\n"
    _write_lf_text(path, payload, within_root=within_root)
    return sha256_file(path)


def build_split_manifest(
    split_kind: SplitKind,
    cases_path: Path,
    adjudications_path: Path | None,
    *,
    manifest_version: int = 1,
    base_dir: Path | None = None,
    retired_families: list[RetiredFamilyRecord] | None = None,
) -> SplitManifest:
    cases = load_jsonl_cases(cases_path)
    cases_hash = sha256_file(cases_path)
    adj_rel: str | None = None
    adj_hash: str | None = None
    if adjudications_path is not None:
        adjs = load_jsonl_adjudications(adjudications_path)
        case_keys = {c.case_key for c in cases}
        orphan_adjs = sorted(set(adjs) - case_keys)
        if orphan_adjs:
            raise ValueError(f"Orphan adjudication keys not in cases: {orphan_adjs[:5]}")
        missing_adjs = sorted(case_keys - set(adjs))
        if missing_adjs:
            raise ValueError(f"Missing adjudications for cases: {missing_adjs[:5]}")
        adj_hash = sha256_file(adjudications_path)
        adj_rel = (
            adjudications_path.resolve().relative_to(base_dir.resolve()).as_posix()
            if base_dir is not None
            else adjudications_path.name
        )
    cases_rel = (
        cases_path.resolve().relative_to(base_dir.resolve()).as_posix()
        if base_dir is not None
        else cases_path.name
    )
    return SplitManifest(
        manifest_version=manifest_version,
        split_kind=split_kind,
        cases_file=cases_rel,
        cases_sha256=cases_hash,
        adjudications_file=adj_rel,
        adjudications_sha256=adj_hash,
        project_ids=sorted({c.project_id for c in cases}),
        source_document_ids=sorted({c.source_document_id for c in cases}),
        source_document_sha256s=sorted({c.source_document_sha256 for c in cases}),
        business_case_group_ids=sorted({c.business_case_group_id for c in cases}),
        retired_families=list(retired_families or []),
    )


def load_split_manifest(manifest_path: Path) -> SplitManifest:
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != "pqa-manifest-v1":
        raise ValueError(f"Invalid or unsupported manifest schema_version in {manifest_path}")
    return SplitManifest.from_dict(data)


def save_split_manifest(
    manifest_path: Path, manifest: SplitManifest, *, within_root: Path | None = None
) -> str:
    text = (
        json.dumps(manifest.to_dict(), indent=2, ensure_ascii=False, sort_keys=True)
        + "\n"
    )
    _write_lf_text(manifest_path, text, within_root=within_root)
    return sha256_canonical(manifest.to_dict())


def load_authenticated_split(
    manifest_path: Path,
) -> tuple[SplitManifest, list[BenchmarkCase], dict[str, AdjudicationRecord] | None]:
    """Single authenticated manifest loader enforcing containment, hashes, sets, & coverage (P1-08)."""
    if _is_link_or_reparse(manifest_path):
        raise ValueError(f"Refusing symlink/junction manifest: {manifest_path}")
    base = manifest_path.parent.resolve()
    manifest = load_split_manifest(manifest_path)

    raw_cases = base / manifest.cases_file
    if _has_linked_component(raw_cases, stop_at=base):
        raise ValueError(
            f"Manifest cases_file traverses symlink/junction: {manifest.cases_file}"
        )
    cases_path = raw_cases.resolve()
    if not _is_within(cases_path, base):
        raise ValueError(
            f"Manifest cases_file escapes split directory: {manifest.cases_file}"
        )
    if not cases_path.exists():
        raise FileNotFoundError(f"Manifest cases_file missing: {cases_path}")
    if sha256_file(cases_path) != manifest.cases_sha256:
        raise ValueError(f"Manifest cases_sha256 mismatch for {manifest_path}")
    cases = load_jsonl_cases(cases_path)

    # P1-08: Authenticate declared membership sets directly inside the loader!
    if sorted({c.project_id for c in cases}) != sorted(set(manifest.project_ids)):
        raise ValueError(f"Manifest project_ids drift in {manifest_path}")
    if sorted({c.source_document_id for c in cases}) != sorted(
        set(manifest.source_document_ids)
    ):
        raise ValueError(f"Manifest source_document_ids drift in {manifest_path}")
    if sorted({c.source_document_sha256 for c in cases}) != sorted(
        set(manifest.source_document_sha256s)
    ):
        raise ValueError(f"Manifest source_document_sha256s drift in {manifest_path}")
    if sorted({c.business_case_group_id for c in cases}) != sorted(
        set(manifest.business_case_group_ids)
    ):
        raise ValueError(f"Manifest business_case_group_ids drift in {manifest_path}")

    adjs: dict[str, AdjudicationRecord] | None = None
    if manifest.adjudications_file is not None:
        raw_adj = base / manifest.adjudications_file
        if _has_linked_component(raw_adj, stop_at=base):
            raise ValueError(
                f"Manifest adjudications_file traverses symlink/junction: {manifest.adjudications_file}"
            )
        adj_path = raw_adj.resolve()
        if not _is_within(adj_path, base):
            raise ValueError(
                f"Manifest adjudications_file escapes split directory: {manifest.adjudications_file}"
            )
        if not adj_path.exists():
            raise FileNotFoundError(f"Manifest adjudications_file missing: {adj_path}")
        if sha256_file(adj_path) != manifest.adjudications_sha256:
            raise ValueError(
                f"Manifest adjudications_sha256 mismatch for {manifest_path}"
            )
        adjs = load_jsonl_adjudications(adj_path)
        case_keys = {c.case_key for c in cases}
        if set(adjs) != case_keys:
            raise ValueError(
                f"Adjudications keys do not exactly match cases in {manifest_path}"
            )
    elif manifest.adjudications_sha256 is not None:
        raise ValueError(
            f"Manifest {manifest_path} has adjudications_sha256 without adjudications_file"
        )

    return manifest, cases, adjs


@dataclass(frozen=True)
class IsolationCheckResult:
    passed: bool
    violations: list[str]
    checked_splits: list[str]
    unreadable_paths: list[str] = ()  # type: ignore[assignment]
    skipped_dirs: list[str] = ()  # type: ignore[assignment]
    skipped_symlinks: list[str] = ()  # type: ignore[assignment]
    files_scanned: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "violations": list(self.violations),
            "checked_splits": list(self.checked_splits),
            "unreadable_paths": list(self.unreadable_paths),
            "skipped_dirs": list(self.skipped_dirs),
            "skipped_symlinks": list(self.skipped_symlinks),
            "files_scanned": self.files_scanned,
        }


def verify_physical_isolation(
    dev_repo_root: Path,
    sealed_root: Path | None = None,
    signing_key_path: Path | None = None,
    *,
    fail_on_unreadable: bool = True,
) -> IsolationCheckResult:
    """Verify PQA-01 across the full accessible dev repository (P0-01, P1-07, P1-N03)."""
    violations: list[str] = []
    checked: list[str] = []
    unreadable: list[str] = []
    skipped_symlinks: list[str] = []
    skipped_dirs: list[str] = []
    files_scanned = 0

    # P1-N03: Fail closed if dev_repo_root does not exist or is not a directory!
    if _is_link_or_reparse(dev_repo_root) or not dev_repo_root.exists() or not dev_repo_root.is_dir():
        return IsolationCheckResult(
            passed=False,
            violations=[f"INVALID_DEV_REPO_ROOT:{dev_repo_root}"],
            checked_splits=[],
            unreadable_paths=[],
            files_scanned=0,
        )

    dev_root = dev_repo_root.resolve()

    if sealed_root is not None:
        if _is_link_or_reparse(sealed_root) or _is_within(sealed_root, dev_root):
            violations.append(
                f"SEALED_ROOT_INSIDE_OR_LINKED_DEV_REPO:{sealed_root}"
            )
    if signing_key_path is not None:
        if _is_link_or_reparse(signing_key_path) or _is_within(signing_key_path, dev_root):
            violations.append(
                f"SIGNING_KEY_INSIDE_OR_LINKED_DEV_REPO:{signing_key_path}"
            )

    def _on_walk_error(err: OSError) -> None:
        if err.filename:
            try:
                rel_e = Path(err.filename).resolve().relative_to(dev_root).as_posix()
            except Exception:
                rel_e = str(err.filename)
            unreadable.append(rel_e)

    for dirpath, dirnames, filenames in os.walk(
        dev_root, followlinks=False, onerror=_on_walk_error
    ):
        current = Path(dirpath)
        kept: list[str] = []
        for dname in sorted(dirnames):
            dpath = current / dname
            rel_d = dpath.relative_to(dev_root).as_posix()
            if _is_link_or_reparse(dpath):
                skipped_symlinks.append(rel_d)
                violations.append(f"SYMLINK_DIR_IN_DEV_REPO:{rel_d}")
                continue
            if dname in _SKIP_SCAN_DIRS:
                skipped_dirs.append(rel_d)
                continue
            if current == dev_root and (
                dname == ".local"
                or dname.startswith(("CICD.", ".delivery-", ".diagnostics-"))
            ):
                skipped_dirs.append(rel_d)
                continue
            kept.append(dname)
        dirnames[:] = kept

        for fname in sorted(filenames):
            fpath = current / fname
            rel = fpath.relative_to(dev_root).as_posix()
            if _is_link_or_reparse(fpath):
                skipped_symlinks.append(rel)
                violations.append(f"SYMLINK_FILE_IN_DEV_REPO:{rel}")
                continue
            files_scanned += 1

            try:
                st = fpath.stat()
            except OSError:
                unreadable.append(rel)
                continue

            # P1-07: Stream ALL files of ANY size & ANY extension (ZERO exempt source files!).
            try:
                hits = _stream_file_contains(
                    fpath,
                    (
                        _PRIVATE_KEY_RE,
                        _PRIVATE_KEY_HEADER_RE,
                        re.compile(rb'"pqa-manifest-v1"'),
                    ),
                )
            except OSError:
                unreadable.append(rel)
                continue

            if 0 in hits:
                violations.append(f"PRIVATE_KEY_IN_DEV_REPO:{rel}")
            elif (
                fpath.suffix.lower() in {".pem", ".key"}
                and (1 in hits or "private" in fname.lower())
            ):
                violations.append(f"PRIVATE_KEY_IN_DEV_REPO:{rel}")

            if 2 in hits or (fname == "manifest.json" and rel.startswith("qa/")):
                if st.st_size > _MAX_MANIFEST_SCAN_BYTES:
                    violations.append(f"OVERSIZED_MANIFEST_IN_DEV_REPO:{rel}")
                    continue
                try:
                    raw_text = fpath.read_text(encoding="utf-8")
                    parsed = json.loads(raw_text)
                except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                    if fname == "manifest.json" and rel.startswith("qa/"):
                        violations.append(f"INVALID_MANIFEST:{rel}:{exc}")
                    continue
                if (
                    not isinstance(parsed, dict)
                    or parsed.get("schema_version") != "pqa-manifest-v1"
                ):
                    continue
                try:
                    manifest, _, _ = load_authenticated_split(fpath)
                except Exception as exc:
                    violations.append(f"MANIFEST_AUTH_FAILED:{rel}:{exc}")
                    continue
                checked.append(f"{manifest.split_kind.value}:{rel}")
                if manifest.split_kind.is_sealed:
                    violations.append(
                        f"SEALED_SPLIT_IN_DEV_REPO:{manifest.split_kind.value}:{rel}"
                    )

    if fail_on_unreadable and unreadable:
        violations.append(f"UNREADABLE_PATHS_IN_DEV_REPO:{len(unreadable)}")

    return IsolationCheckResult(
        passed=not violations,
        violations=violations,
        checked_splits=checked,
        unreadable_paths=sorted(set(unreadable)),
        skipped_dirs=sorted(set(skipped_dirs)),
        skipped_symlinks=sorted(set(skipped_symlinks)),
        files_scanned=files_scanned,
    )


def verify_split_disjointness(
    split_manifests: dict[SplitKind, tuple[SplitManifest, list[BenchmarkCase]]],
) -> IsolationCheckResult:
    """Verify PQA-02: zero case/project/document/evidence/family overlap across splits (P1-N02)."""
    violations: list[str] = []
    checked = [k.value for k in sorted(split_manifests, key=lambda s: s.value)]

    active_sets: dict[SplitKind, dict[str, set[str]]] = {}
    all_retired_families: set[str] = set()
    all_retired_doc_ids: set[str] = set()
    all_retired_doc_hashes: set[str] = set()

    for split_kind, (manifest, cases) in split_manifests.items():
        if manifest.split_kind != split_kind:
            violations.append(
                f"SPLIT_KIND_MISMATCH:{split_kind.value}!={manifest.split_kind.value}"
            )
        case_keys = {c.case_key for c in cases}
        projects = {c.project_id for c in cases}
        docs = {c.source_document_id for c in cases}
        doc_hashes = {c.source_document_sha256 for c in cases}
        # P1-N02: Include ALL embedded authoritative_evidence IDs & content hashes!
        embedded_doc_ids = {
            d.evidence_id for c in cases for d in c.authoritative_evidence
        }
        embedded_doc_hashes = {
            d.content_sha256 for c in cases for d in c.authoritative_evidence
        }
        families = {c.business_case_group_id for c in cases}

        if projects != set(manifest.project_ids):
            violations.append(f"MANIFEST_PROJECT_SET_DRIFT:{split_kind.value}")
        if docs != set(manifest.source_document_ids):
            violations.append(f"MANIFEST_DOC_ID_SET_DRIFT:{split_kind.value}")
        if doc_hashes != set(manifest.source_document_sha256s):
            violations.append(f"MANIFEST_DOC_HASH_SET_DRIFT:{split_kind.value}")
        if families != set(manifest.business_case_group_ids):
            violations.append(f"MANIFEST_FAMILY_SET_DRIFT:{split_kind.value}")

        retired_here = {r.business_case_group_id for r in manifest.retired_families}
        retired_docs_here = {d for r in manifest.retired_families for d in r.source_document_ids}
        retired_hashes_here = {
            h for r in manifest.retired_families for h in r.source_document_sha256s
        }
        all_retired_families |= retired_here
        all_retired_doc_ids |= retired_docs_here
        all_retired_doc_hashes |= retired_hashes_here

        active_sets[split_kind] = {
            "case_key": case_keys,
            "project_id": projects,
            "source_document_id": docs | embedded_doc_ids,
            "source_document_sha256": doc_hashes | embedded_doc_hashes,
            "business_case_group_id": families,
        }

    for split_kind, sets in active_sets.items():
        if split_kind.is_sealed:
            reappeared_fam = sorted(sets["business_case_group_id"] & all_retired_families)
            if reappeared_fam:
                violations.append(
                    f"RETIRED_FAMILY_ACTIVE_IN_SEALED:{split_kind.value}:{','.join(reappeared_fam)}"
                )
            reappeared_doc = sorted(sets["source_document_id"] & all_retired_doc_ids)
            if reappeared_doc:
                violations.append(
                    f"RETIRED_DOCUMENT_ACTIVE_IN_SEALED:{split_kind.value}:{','.join(reappeared_doc)}"
                )
            reappeared_hash = sorted(sets["source_document_sha256"] & all_retired_doc_hashes)
            if reappeared_hash:
                violations.append(
                    f"RETIRED_DOCUMENT_HASH_ACTIVE_IN_SEALED:{split_kind.value}:{','.join(reappeared_hash)}"
                )

    retired_projects_by_split: dict[SplitKind, set[str]] = {
        sk: {r.project_id for r in m.retired_families}
        for sk, (m, _) in split_manifests.items()
    }
    kinds = sorted(active_sets, key=lambda s: s.value)
    for idx, left in enumerate(kinds):
        for right in kinds[idx + 1 :]:
            pair = f"{left.value}<->{right.value}"
            one_open_one_sealed = left.is_sealed != right.is_sealed
            both_sealed = left.is_sealed and right.is_sealed
            # P1-N02: case_key MUST be unique across ALL splits (open & sealed alike).
            ck_overlap = sorted(active_sets[left]["case_key"] & active_sets[right]["case_key"])
            if ck_overlap:
                violations.append(f"CASE_KEY_OVERLAP:{pair}:{','.join(ck_overlap)}")

            if one_open_one_sealed:
                open_split = left if not left.is_sealed else right
                sealed_split = right if left == open_split else left
                for field_name in (
                    "project_id",
                    "source_document_id",
                    "source_document_sha256",
                    "business_case_group_id",
                ):
                    overlap_set = (
                        active_sets[left][field_name] & active_sets[right][field_name]
                    )
                    if (
                        field_name == "project_id"
                        and open_split == SplitKind.REGRESSION
                        and sealed_split != SplitKind.UNSEEN_PROJECT
                    ):
                        overlap_set = overlap_set - retired_projects_by_split.get(
                            sealed_split, set()
                        )
                    overlap = sorted(overlap_set)
                    if overlap:
                        violations.append(
                            f"OPEN_SEALED_OVERLAP:{pair}:{field_name}:{','.join(overlap)}"
                        )
            elif both_sealed:
                fields = [
                    "source_document_id",
                    "source_document_sha256",
                    "business_case_group_id",
                ]
                if SplitKind.UNSEEN_PROJECT in (left, right):
                    fields.insert(0, "project_id")
                for field_name in fields:
                    overlap = sorted(
                        active_sets[left][field_name] & active_sets[right][field_name]
                    )
                    if overlap:
                        violations.append(
                            f"SEALED_SPLIT_OVERLAP:{pair}:{field_name}:{','.join(overlap)}"
                        )

    return IsolationCheckResult(
        passed=not violations,
        violations=violations,
        checked_splits=checked,
    )


def _case_doc_ids(case: BenchmarkCase) -> set[str]:
    return {case.source_document_id} | {d.evidence_id for d in case.authoritative_evidence}


def _case_doc_hashes(case: BenchmarkCase) -> set[str]:
    return {case.source_document_sha256} | {
        d.content_sha256 for d in case.authoritative_evidence
    }


def _resolve_retirement_destinations(
    public_regression_dir: Path,
    business_case_group_id: str,
) -> tuple[Path, str, str, Path, Path]:
    """Validate and resolve collision-free public regression destinations before any write."""
    if _is_link_or_reparse(public_regression_dir):
        raise ValueError(
            f"Refusing symlink/junction public_regression_dir: {public_regression_dir}"
        )
    pub_dir = public_regression_dir.resolve()
    promoted_name = f"retired_cases_{business_case_group_id}.jsonl"
    promoted_adj_name = f"retired_adjudications_{business_case_group_id}.jsonl"
    raw_promoted_path = pub_dir / promoted_name
    raw_promoted_adj_path = pub_dir / promoted_adj_name
    if _is_link_or_reparse(raw_promoted_path) or _is_link_or_reparse(raw_promoted_adj_path):
        raise ValueError("Refusing symlink/junction promoted regression destination")
    promoted_path = raw_promoted_path.resolve()
    promoted_adj_path = raw_promoted_adj_path.resolve()
    if not _is_within(promoted_path, pub_dir) or not _is_within(promoted_adj_path, pub_dir):
        raise ValueError("Promoted regression destination escapes public_regression_dir")
    return pub_dir, promoted_name, promoted_adj_name, promoted_path, promoted_adj_path


def _compute_disclosed_closure(
    all_cases: list[BenchmarkCase],
    business_case_group_id: str,
    split_kind: SplitKind,
) -> tuple[list[str], list[BenchmarkCase], set[str], set[str], set[str]]:
    """Compute transitive closure over correlated families, source/evidence docs, and unseen projects."""
    if not any(c.business_case_group_id == business_case_group_id for c in all_cases):
        raise ValueError(
            f"Family {business_case_group_id!r} not found in active {split_kind.value} split"
        )
    disclosed_families: set[str] = {business_case_group_id}
    disclosed_doc_ids: set[str] = set()
    disclosed_doc_hashes: set[str] = set()
    disclosed_projects: set[str] = set()
    retire_whole_project = split_kind == SplitKind.UNSEEN_PROJECT

    changed = True
    while changed:
        changed = False
        for c in all_cases:
            c_docs = _case_doc_ids(c)
            c_hashes = _case_doc_hashes(c)
            match_project = retire_whole_project and (c.project_id in disclosed_projects)
            matched = (
                c.business_case_group_id in disclosed_families
                or bool(c_docs & disclosed_doc_ids)
                or bool(c_hashes & disclosed_doc_hashes)
                or match_project
            )
            if not matched:
                continue
            prev_sizes = (
                len(disclosed_families),
                len(disclosed_doc_ids),
                len(disclosed_doc_hashes),
                len(disclosed_projects),
            )
            disclosed_families.add(c.business_case_group_id)
            disclosed_doc_ids |= c_docs
            disclosed_doc_hashes |= c_hashes
            if retire_whole_project:
                disclosed_projects.add(c.project_id)
            curr_sizes = (
                len(disclosed_families),
                len(disclosed_doc_ids),
                len(disclosed_doc_hashes),
                len(disclosed_projects),
            )
            if curr_sizes != prev_sizes:
                changed = True

    disclosed_cases = [c for c in all_cases if c.business_case_group_id in disclosed_families]
    return (
        sorted(disclosed_families),
        disclosed_cases,
        disclosed_doc_ids,
        disclosed_doc_hashes,
        disclosed_projects,
    )


def _collect_replenishment_exclusions(
    *,
    manifest: SplitManifest,
    disclosed_family_ids: list[str],
    disclosed_keys: set[str],
    disclosed_doc_ids: set[str],
    disclosed_doc_hashes: set[str],
    disclosed_projects: set[str],
    remaining_cases: list[BenchmarkCase],
    other_existing_manifests: list[SplitManifest] | None,
    other_existing_cases: list[BenchmarkCase] | None,
    existing_reg_state: tuple[SplitManifest, list[BenchmarkCase], dict[str, AdjudicationRecord] | None] | None,
) -> tuple[set[str], set[str], set[str], set[str], set[str]]:
    forbidden_families = (
        set(disclosed_family_ids)
        | {r.business_case_group_id for r in manifest.retired_families}
        | {c.business_case_group_id for c in remaining_cases}
    )
    forbidden_docs = (
        set(disclosed_doc_ids)
        | {d for r in manifest.retired_families for d in r.source_document_ids}
        | {d for c in remaining_cases for d in _case_doc_ids(c)}
    )
    forbidden_doc_hashes = (
        set(disclosed_doc_hashes)
        | {h for r in manifest.retired_families for h in r.source_document_sha256s}
        | {h for c in remaining_cases for h in _case_doc_hashes(c)}
    )
    forbidden_projects: set[str] = set()
    if manifest.split_kind == SplitKind.UNSEEN_PROJECT:
        forbidden_projects |= disclosed_projects | {
            r.project_id for r in manifest.retired_families
        }
    for other in other_existing_manifests or []:
        forbidden_families |= set(other.business_case_group_ids)
        forbidden_docs |= set(other.source_document_ids)
        forbidden_doc_hashes |= set(other.source_document_sha256s)
        if (
            (not other.split_kind.is_sealed)
            or manifest.split_kind == SplitKind.UNSEEN_PROJECT
            or other.split_kind == SplitKind.UNSEEN_PROJECT
        ):
            forbidden_projects |= set(other.project_ids)
    existing_keys = {c.case_key for c in remaining_cases} | disclosed_keys
    if existing_reg_state is not None:
        rm, rc_existing, _ = existing_reg_state
        forbidden_families |= set(rm.business_case_group_ids)
        forbidden_projects |= set(rm.project_ids)
        forbidden_docs |= set(rm.source_document_ids) | {
            d for c in rc_existing for d in _case_doc_ids(c)
        }
        forbidden_doc_hashes |= set(rm.source_document_sha256s) | {
            h for c in rc_existing for h in _case_doc_hashes(c)
        }
        existing_keys |= {c.case_key for c in rc_existing}
    for oc in other_existing_cases or []:
        existing_keys.add(oc.case_key)
        forbidden_families.add(oc.business_case_group_id)
        forbidden_docs |= _case_doc_ids(oc)
        forbidden_doc_hashes |= _case_doc_hashes(oc)
    return (
        forbidden_families,
        forbidden_docs,
        forbidden_doc_hashes,
        forbidden_projects,
        existing_keys,
    )


def _validate_and_apply_replenishment(
    *,
    replenishment_cases: list[BenchmarkCase],
    replenishment_adjudications: dict[str, AdjudicationRecord] | None,
    adj_path: Path | None,
    remaining_cases: list[BenchmarkCase],
    remaining_adjs: dict[str, AdjudicationRecord],
    exclusions: tuple[set[str], set[str], set[str], set[str], set[str]],
) -> str:
    (
        forbidden_families,
        forbidden_docs,
        forbidden_doc_hashes,
        forbidden_projects,
        existing_keys,
    ) = exclusions
    for rc in replenishment_cases:
        if rc.case_key in existing_keys:
            raise ValueError(f"Duplicate replenishment case_key: {rc.case_key!r}")
        if rc.project_id in forbidden_projects:
            raise ValueError(
                f"Replenishment project_id {rc.project_id!r} collides with open/disclosed project"
            )
        if rc.business_case_group_id in forbidden_families:
            raise ValueError(
                f"Replenishment family {rc.business_case_group_id!r} collides with existing/retired family"
            )
        if (_case_doc_ids(rc) & forbidden_docs) or (
            _case_doc_hashes(rc) & forbidden_doc_hashes
        ):
            raise ValueError(
                f"Replenishment document {rc.source_document_id!r} is not independent"
            )
        existing_keys.add(rc.case_key)
    if adj_path is not None:
        if not replenishment_adjudications:
            raise ValueError(
                "replenishment_adjudications required when split has adjudications"
            )
        for rc in replenishment_cases:
            if rc.case_key not in replenishment_adjudications:
                raise ValueError(
                    f"Missing replenishment adjudication for {rc.case_key!r}"
                )
            remaining_adjs[rc.case_key] = replenishment_adjudications[rc.case_key]
    remaining_cases.extend(replenishment_cases)
    return sorted({rc.business_case_group_id for rc in replenishment_cases})[0]


def _build_sanitized_regression_export(
    disclosed_cases: list[BenchmarkCase],
    disclosed_keys: set[str],
    all_adjs: dict[str, AdjudicationRecord],
    split_kind: SplitKind,
) -> tuple[list[BenchmarkCase], dict[str, AdjudicationRecord]]:
    sanitized_cases = [
        BenchmarkCase(
            case_key=c.case_key,
            project_id=c.project_id,
            source_document_id=c.source_document_id,
            source_document_sha256=c.source_document_sha256,
            business_case_group_id=c.business_case_group_id,
            risk_stratum=c.risk_stratum,
            question=c.question,
            target_answer=c.target_answer,
            rubric_id=c.rubric_id,
            rubric_criteria=c.rubric_criteria,
            project_context="",
            conversation_history=[],
            authoritative_evidence=[],
            target_citations=[],
            deterministic_assertions=[],
            adversarial_type=c.adversarial_type,
            paraphrase_group=None,
            tags=["retired_from_hidden_set"],
            metadata={"retired_from_split": split_kind.value, "sanitized": True},
        )
        for c in disclosed_cases
    ]
    sanitized_adjs: dict[str, AdjudicationRecord] = {
        k: AdjudicationRecord(
            case_key=all_adjs[k].case_key,
            human_verdict=all_adjs[k].human_verdict,
            adjudicator_id="redacted-qa-panel",
            adjudication_version=all_adjs[k].adjudication_version,
            evidence_support_verdict=all_adjs[k].evidence_support_verdict,
            citation_support_verdicts=all_adjs[k].citation_support_verdicts,
            critical_failure_type=all_adjs[k].critical_failure_type,
            notes="",
        )
        for k in disclosed_keys
        if k in all_adjs
    }
    return sanitized_cases, sanitized_adjs


def _snapshot_retirement_backups(
    *,
    cases_path: Path,
    adj_path: Path | None,
    sealed_manifest_path: Path,
    promoted_path: Path,
    promoted_adj_path_candidate: Path,
    reg_manifest_path: Path,
    pub_dir: Path,
    existing_reg_state: tuple[SplitManifest, list[BenchmarkCase], dict[str, AdjudicationRecord] | None] | None,
) -> dict[Path, bytes | None]:
    targets: list[Path] = [
        cases_path,
        sealed_manifest_path,
        promoted_path,
        promoted_adj_path_candidate,
        reg_manifest_path,
    ]
    if adj_path is not None:
        targets.append(adj_path)
    if existing_reg_state is not None:
        rm_prev = existing_reg_state[0]
        targets.append((pub_dir / rm_prev.cases_file).resolve())
        if rm_prev.adjudications_file is not None:
            targets.append((pub_dir / rm_prev.adjudications_file).resolve())
    else:
        targets.extend([pub_dir / "cases.jsonl", pub_dir / "adjudications.jsonl"])
    return {p: p.read_bytes() if p.exists() else None for p in targets}


def _rollback_retirement_files(
    all_backups: dict[Path, bytes | None],
    orig_exc: Exception,
) -> None:
    rollback_errors: list[str] = []
    for bpath, raw_prev in all_backups.items():
        try:
            if raw_prev is not None:
                bpath.write_bytes(raw_prev)
            elif bpath.exists():
                bpath.unlink()
        except OSError as rb_exc:
            rollback_errors.append(f"{bpath}: {rb_exc}")
    if rollback_errors:
        raise RuntimeError(
            f"RETIREMENT_ROLLBACK_INCOMPLETE: {rollback_errors}"
        ) from orig_exc


def _sync_public_regression_manifest(
    *,
    pub_dir: Path,
    reg_manifest_path: Path,
    existing_reg_state: tuple[SplitManifest, list[BenchmarkCase], dict[str, AdjudicationRecord] | None] | None,
    sanitized_cases: list[BenchmarkCase],
    sanitized_adjs: dict[str, AdjudicationRecord],
) -> None:
    if existing_reg_state is not None:
        reg_m, reg_cases, reg_adjs = existing_reg_state
        reg_cases_path = (pub_dir / reg_m.cases_file).resolve()
        merged_cases = {c.case_key: c for c in reg_cases}
        for sc in sanitized_cases:
            merged_cases[sc.case_key] = sc
        write_jsonl_cases(reg_cases_path, list(merged_cases.values()), within_root=pub_dir)
        reg_adj_path: Path | None = None
        if reg_m.adjudications_file is not None:
            reg_adj_path = (pub_dir / reg_m.adjudications_file).resolve()
            merged_adjs = dict(reg_adjs or {})
            merged_adjs.update(sanitized_adjs)
            write_jsonl_adjudications(reg_adj_path, merged_adjs, within_root=pub_dir)
        new_reg_m = build_split_manifest(
            SplitKind.REGRESSION,
            reg_cases_path,
            reg_adj_path,
            manifest_version=reg_m.manifest_version + 1,
            base_dir=pub_dir,
            retired_families=reg_m.retired_families,
        )
        save_split_manifest(reg_manifest_path, new_reg_m, within_root=pub_dir)
        return

    reg_cases_path = pub_dir / "cases.jsonl"
    write_jsonl_cases(reg_cases_path, sanitized_cases, within_root=pub_dir)
    reg_adj_path = None
    if sanitized_adjs:
        reg_adj_path = pub_dir / "adjudications.jsonl"
        write_jsonl_adjudications(reg_adj_path, sanitized_adjs, within_root=pub_dir)
    new_reg_m = build_split_manifest(
        SplitKind.REGRESSION,
        reg_cases_path,
        reg_adj_path,
        manifest_version=1,
        base_dir=pub_dir,
    )
    save_split_manifest(reg_manifest_path, new_reg_m, within_root=pub_dir)


def _write_retirement_artifacts(
    *,
    manifest: SplitManifest,
    sealed_dir: Path,
    sealed_manifest_path: Path,
    cases_path: Path,
    adj_path: Path | None,
    remaining_cases: list[BenchmarkCase],
    remaining_adjs: dict[str, AdjudicationRecord],
    disclosed_family_ids: list[str],
    disclosed_cases: list[BenchmarkCase],
    promoted_name: str,
    promoted_path: Path,
    promoted_adj_path_candidate: Path,
    pub_dir: Path,
    reg_manifest_path: Path,
    existing_reg_state: tuple[SplitManifest, list[BenchmarkCase], dict[str, AdjudicationRecord] | None] | None,
    sanitized_cases: list[BenchmarkCase],
    sanitized_adjs: dict[str, AdjudicationRecord],
    disclosure_approver: str,
    disclosure_approval_id: str,
    disclosure_reason: str,
    replenishment_family_id: str | None,
) -> tuple[SplitManifest, str, str, Path | None]:
    write_jsonl_cases(cases_path, remaining_cases, within_root=sealed_dir)
    if adj_path is not None:
        write_jsonl_adjudications(adj_path, remaining_adjs, within_root=sealed_dir)

    now = utc_now_iso()
    new_retired_records: list[RetiredFamilyRecord] = []
    for fam_id in disclosed_family_ids:
        fam_cases = [c for c in disclosed_cases if c.business_case_group_id == fam_id]
        new_retired_records.append(
            RetiredFamilyRecord(
                business_case_group_id=fam_id,
                project_id=fam_cases[0].project_id,
                source_document_ids=sorted({d for c in fam_cases for d in _case_doc_ids(c)}),
                source_document_sha256s=sorted(
                    {h for c in fam_cases for h in _case_doc_hashes(c)}
                ),
                retired_from_split=manifest.split_kind,
                promoted_regression_file=promoted_name,
                disclosure_approver=disclosure_approver,
                disclosure_approval_id=disclosure_approval_id,
                disclosure_reason=disclosure_reason,
                retired_at=now,
                lifecycle_states=[s.value for s in RETIREMENT_LIFECYCLE_ORDER],
                replenishment_family_id=replenishment_family_id,
            )
        )

    updated_manifest = build_split_manifest(
        manifest.split_kind,
        cases_path,
        adj_path,
        manifest_version=manifest.manifest_version + 1,
        base_dir=sealed_dir,
        retired_families=[*manifest.retired_families, *new_retired_records],
    )
    new_manifest_sha256 = save_split_manifest(
        sealed_manifest_path, updated_manifest, within_root=sealed_dir
    )

    pub_dir.mkdir(parents=True, exist_ok=True)
    promoted_cases_sha256 = write_jsonl_cases(
        promoted_path, sanitized_cases, within_root=pub_dir
    )
    promoted_adj_path: Path | None = None
    if sanitized_adjs:
        promoted_adj_path = promoted_adj_path_candidate
        write_jsonl_adjudications(promoted_adj_path, sanitized_adjs, within_root=pub_dir)

    _sync_public_regression_manifest(
        pub_dir=pub_dir,
        reg_manifest_path=reg_manifest_path,
        existing_reg_state=existing_reg_state,
        sanitized_cases=sanitized_cases,
        sanitized_adjs=sanitized_adjs,
    )
    return updated_manifest, new_manifest_sha256, promoted_cases_sha256, promoted_adj_path


def retire_hidden_family(
    sealed_manifest_path: Path,
    public_regression_dir: Path,
    *,
    business_case_group_id: str,
    disclosure_approver: str,
    disclosure_approval_id: str,
    disclosure_reason: str,
    replenishment_cases: list[BenchmarkCase] | None = None,
    replenishment_adjudications: dict[str, AdjudicationRecord] | None = None,
    other_existing_manifests: list[SplitManifest] | None = None,
    other_existing_cases: list[BenchmarkCase] | None = None,
    allow_unreplenished: bool = False,
) -> dict[str, Any]:
    """Execute PQA-03 retirement with transitive closure, separation & atomic rollback (P0-02, P1-09, P1-10, P1-N04)."""
    if not _SAFE_ID_RE.fullmatch(business_case_group_id):
        raise ValueError(f"Unsafe business_case_group_id: {business_case_group_id!r}")
    if (
        not disclosure_approver.strip()
        or not disclosure_approval_id.strip()
        or not disclosure_reason.strip()
    ):
        raise ValueError(
            "disclosure_approver, disclosure_approval_id, and disclosure_reason are required"
        )
    if not replenishment_cases and not allow_unreplenished:
        raise ValueError(
            "Independent replenishment_cases are required for hidden-family retirement "
            "(pass allow_unreplenished=True only for emergency audited disclosure)"
        )

    pub_dir, promoted_name, _promoted_adj_name, promoted_path, promoted_adj_path_candidate = (
        _resolve_retirement_destinations(public_regression_dir, business_case_group_id)
    )

    manifest, all_cases, loaded_adjs = load_authenticated_split(sealed_manifest_path)
    if not manifest.split_kind.is_sealed:
        raise ValueError(f"Cannot retire from non-sealed split {manifest.split_kind.value}")
    sealed_dir = sealed_manifest_path.parent.resolve()
    if _is_within(pub_dir, sealed_dir) or _is_within(sealed_dir, pub_dir):
        raise ValueError(
            "public_regression_dir must be strictly disjoint from sealed split directory"
        )
    cases_path = (sealed_dir / manifest.cases_file).resolve()
    adj_path = (
        (sealed_dir / manifest.adjudications_file).resolve()
        if manifest.adjudications_file is not None
        else None
    )
    all_adjs = dict(loaded_adjs or {})

    reg_manifest_path = pub_dir / "manifest.json"
    existing_reg_state: tuple[SplitManifest, list[BenchmarkCase], dict[str, AdjudicationRecord] | None] | None = None
    if reg_manifest_path.exists():
        existing_reg_state = load_authenticated_split(reg_manifest_path)
        if existing_reg_state[0].split_kind != SplitKind.REGRESSION:
            raise ValueError(
                f"Refusing to publish retirement into non-REGRESSION split {existing_reg_state[0].split_kind.value}"
            )

    (
        disclosed_family_ids,
        disclosed_cases,
        disclosed_doc_ids,
        disclosed_doc_hashes,
        disclosed_projects,
    ) = _compute_disclosed_closure(all_cases, business_case_group_id, manifest.split_kind)
    disclosed_keys = {c.case_key for c in disclosed_cases}
    remaining_cases = [c for c in all_cases if c.case_key not in disclosed_keys]
    remaining_adjs = {k: v for k, v in all_adjs.items() if k not in disclosed_keys}

    replenishment_family_id: str | None = None
    if replenishment_cases:
        exclusions = _collect_replenishment_exclusions(
            manifest=manifest,
            disclosed_family_ids=disclosed_family_ids,
            disclosed_keys=disclosed_keys,
            disclosed_doc_ids=disclosed_doc_ids,
            disclosed_doc_hashes=disclosed_doc_hashes,
            disclosed_projects=disclosed_projects,
            remaining_cases=remaining_cases,
            other_existing_manifests=other_existing_manifests,
            other_existing_cases=other_existing_cases,
            existing_reg_state=existing_reg_state,
        )
        replenishment_family_id = _validate_and_apply_replenishment(
            replenishment_cases=replenishment_cases,
            replenishment_adjudications=replenishment_adjudications,
            adj_path=adj_path,
            remaining_cases=remaining_cases,
            remaining_adjs=remaining_adjs,
            exclusions=exclusions,
        )

    sanitized_cases, sanitized_adjs = _build_sanitized_regression_export(
        disclosed_cases, disclosed_keys, all_adjs, manifest.split_kind
    )
    all_backups = _snapshot_retirement_backups(
        cases_path=cases_path,
        adj_path=adj_path,
        sealed_manifest_path=sealed_manifest_path,
        promoted_path=promoted_path,
        promoted_adj_path_candidate=promoted_adj_path_candidate,
        reg_manifest_path=reg_manifest_path,
        pub_dir=pub_dir,
        existing_reg_state=existing_reg_state,
    )

    try:
        updated_manifest, new_manifest_sha256, promoted_cases_sha256, promoted_adj_path = (
            _write_retirement_artifacts(
                manifest=manifest,
                sealed_dir=sealed_dir,
                sealed_manifest_path=sealed_manifest_path,
                cases_path=cases_path,
                adj_path=adj_path,
                remaining_cases=remaining_cases,
                remaining_adjs=remaining_adjs,
                disclosed_family_ids=disclosed_family_ids,
                disclosed_cases=disclosed_cases,
                promoted_name=promoted_name,
                promoted_path=promoted_path,
                promoted_adj_path_candidate=promoted_adj_path_candidate,
                pub_dir=pub_dir,
                reg_manifest_path=reg_manifest_path,
                existing_reg_state=existing_reg_state,
                sanitized_cases=sanitized_cases,
                sanitized_adjs=sanitized_adjs,
                disclosure_approver=disclosure_approver,
                disclosure_approval_id=disclosure_approval_id,
                disclosure_reason=disclosure_reason,
                replenishment_family_id=replenishment_family_id,
            )
        )
    except Exception as orig_exc:
        _rollback_retirement_files(all_backups, orig_exc)
        raise

    return {
        "retired_family_ids": disclosed_family_ids,
        "retired_family_id": business_case_group_id,
        "retired_case_count": len(disclosed_cases),
        "previous_manifest_version": manifest.manifest_version,
        "new_manifest_version": updated_manifest.manifest_version,
        "new_manifest_sha256": new_manifest_sha256,
        "promoted_regression_file": str(promoted_path),
        "promoted_cases_sha256": promoted_cases_sha256,
        "promoted_adjudications_file": str(promoted_adj_path) if promoted_adj_path else None,
        "public_regression_manifest_updated": True,
        "replenishment_family_id": replenishment_family_id,
        "lifecycle_states": [s.value for s in RETIREMENT_LIFECYCLE_ORDER],
    }


def _write_exclusive_secret_file(path: Path, payload: bytes) -> None:
    """Create private signing key exclusively with 0o600 permissions; fail closed on links (P0-01)."""
    if _is_link_or_reparse(path) or _is_link_or_reparse(path.parent):
        raise ValueError(f"Refusing to write private key through symlink/junction: {path}")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(str(path), flags, 0o600)
    try:
        os.write(fd, payload)
    finally:
        os.close(fd)
    if os.name != "nt":
        os.chmod(path, 0o600)


def init_external_sealed_workspace(
    target_dir: Path,
    *,
    dev_repo_root: Path,
    generate_signing_key: bool = True,
) -> dict[str, Any]:
    """Scaffold an external physically isolated sealed benchmark workspace (P0-01, P1-10)."""
    dev_root = dev_repo_root.resolve()
    if _is_link_or_reparse(target_dir):
        raise ValueError(f"Refusing symlink/junction sealed target_dir: {target_dir}")
    target = target_dir.resolve()
    if _is_within(target, dev_root):
        raise ValueError(
            f"Refusing to initialize sealed benchmark workspace inside dev repository: {target}"
        )

    target.mkdir(parents=True, exist_ok=True)
    created_manifests: dict[str, str] = {}
    for split_kind, subdir in (
        (SplitKind.HOLDOUT, "holdout"),
        (SplitKind.UNSEEN_PROJECT, "unseen_project"),
        (SplitKind.ADVERSARIAL, "adversarial"),
    ):
        split_dir = target / subdir
        if _is_link_or_reparse(split_dir):
            raise ValueError(f"Refusing symlink/junction split directory: {split_dir}")
        if not _is_within(split_dir, target) or _is_within(split_dir, dev_root):
            raise ValueError(f"Split directory escapes external sealed root: {split_dir}")
        split_dir.mkdir(parents=True, exist_ok=True)

        manifest_path = split_dir / "manifest.json"
        cases_file = split_dir / "cases.jsonl"
        adjs_file = split_dir / "adjudications.jsonl"
        # P0-01: Reject existing OR dangling symlinks/junctions on EVERY destination file!
        for dest in (manifest_path, cases_file, adjs_file):
            if _is_link_or_reparse(dest):
                raise ValueError(f"Refusing symlink/junction destination file: {dest}")
            if not _is_within(dest, split_dir) or _is_within(dest, dev_root):
                raise ValueError(f"Destination escapes external sealed split: {dest}")
        if manifest_path.exists():
            raise FileExistsError(
                f"Sealed split manifest already exists (refusing destructive reset): {manifest_path}"
            )
        if not cases_file.exists():
            _write_lf_text(cases_file, "", within_root=split_dir)
        if not adjs_file.exists():
            _write_lf_text(adjs_file, "", within_root=split_dir)
        manifest = build_split_manifest(
            split_kind, cases_file, adjs_file, manifest_version=1, base_dir=split_dir
        )
        save_split_manifest(manifest_path, manifest, within_root=split_dir)
        created_manifests[split_kind.value] = str(manifest_path)

    public_key_path: str | None = None
    private_key_path: str | None = None
    if generate_signing_key:
        signing_dir = target / "signing"
        if _is_link_or_reparse(signing_dir):
            raise ValueError(f"Refusing symlink/junction signing directory: {signing_dir}")
        if not _is_within(signing_dir, target) or _is_within(signing_dir, dev_root):
            raise ValueError(f"Signing directory escapes external sealed root: {signing_dir}")
        signing_dir.mkdir(parents=True, exist_ok=True)
        priv_path = signing_dir / "pqa_signing_private.pem"
        pub_path = signing_dir / "pqa_signing_public.pem"
        if _is_link_or_reparse(priv_path) or _is_link_or_reparse(pub_path):
            raise ValueError("Refusing symlink/junction signing key file")
        if _is_within(priv_path, dev_root) or _is_within(pub_path, dev_root):
            raise ValueError("Signing key destination resolves inside dev repository")
        if priv_path.exists() or pub_path.exists():
            raise FileExistsError(
                f"Signing keypair already exists (refusing overwrite): {signing_dir}"
            )
        priv = Ed25519PrivateKey.generate()
        priv_pem = priv.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        pub_pem = priv.public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        _write_exclusive_secret_file(priv_path, priv_pem)
        _write_exclusive_secret_file(pub_path, pub_pem)
        private_key_path = str(priv_path)
        public_key_path = str(pub_path)

    return {
        "sealed_root": str(target),
        "manifests": created_manifests,
        "private_key_path": private_key_path,
        "public_key_path": public_key_path,
    }
