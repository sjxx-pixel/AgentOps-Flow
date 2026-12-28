"""Strict subset of Git's text diff format shared by generation, adapters, and verification."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from hashlib import sha256
import re

from app.adapters.protocols import PATCH_DIFF_CONTRACT
from app.core.errors import ServiceError
from app.core.redaction import MASK, Redactor

MAX_PATCH_BYTES = PATCH_DIFF_CONTRACT.max_bytes
MAX_PATCH_FILES = PATCH_DIFF_CONTRACT.max_files
MAX_PATCH_CHANGED_LINES = PATCH_DIFF_CONTRACT.max_changed_lines
DEFAULT_ALLOWED_SOURCE_ROOTS: tuple[str, ...] = ("app", "contexts", "prompts", "src")
MAX_ALLOWED_SOURCE_ROOTS = 16
MAX_SOURCE_ROOT_DEPTH = 6

_EXTENSIONS = {
    "py",
    "ts",
    "tsx",
    "vue",
    "js",
    "jsx",
    "md",
    "txt",
    "json",
    "yaml",
    "yml",
    "j2",
}
_DENIED = {
    ".git",
    ".github",
    "benchmark",
    "benchmarks",
    "calibration",
    "calibrations",
    "dataset",
    "datasets",
    "eval",
    "evals",
    "evaluation",
    "evaluations",
    "evaluator",
    "evaluators",
    "judge",
    "judges",
    "playbook",
    "playbooks",
    "quality_gates",
    "quality_gate_policy",
    "quality_gate_policies",
    "rubric",
    "rubrics",
    "qa",
    "test",
    "tests",
    "infrastructure",
    "migrations",
    "package.json",
    "package-lock.json",
    "pyproject.toml",
}
_DENIED_STEM_TOKENS = frozenset(
    {
        "benchmark",
        "benchmarks",
        "calibration",
        "calibrations",
        "dataset",
        "datasets",
        "eval",
        "evals",
        "evaluation",
        "evaluations",
        "evaluator",
        "evaluators",
        "judge",
        "judges",
        "playbook",
        "playbooks",
        "rubric",
        "rubrics",
    }
)
_DENIED_COMPOUND_SUBSTRINGS = ("quality_gate", "gate_policy")
_PREFIXES = ("jenkinsfile", "docker-compose", "dockerfile", ".env", "requirements")
_DISALLOWED_DIFF_PREFIXES = (
    "GIT binary patch",
    "Binary files ",
    "rename from ",
    "rename to ",
    "copy from ",
    "copy to ",
    "old mode ",
    "new mode ",
    "deleted file mode ",
    "new file mode ",
    "similarity index ",
    "dissimilarity index ",
    "--- /dev/null",
    "+++ /dev/null",
    "```",
)
_SEGMENT_RE = re.compile(r"[\w.+-]+")
_HEADER = re.compile(r"diff --git a/(\S+) b/\1")
_INDEX = re.compile(r"index [a-f0-9]{4,64}\.\.[a-f0-9]{4,64}(?: 100644)?")
_DISALLOWED_INDEX_MODE = re.compile(
    r"index [a-f0-9]{4,64}\.\.[a-f0-9]{4,64} (?!100644$)\d{6}"
)
_HUNK = re.compile(
    r"@@ -([0-9]{1,9})(?:,([0-9]{1,9}))? \+([0-9]{1,9})(?:,([0-9]{1,9}))? @@(?: .*)?"
)


@dataclass(frozen=True)
class ValidatedPatch:
    normalized_diff: str
    patch_sha256: str
    touched_files: tuple[str, ...]
    changed_lines: int
    allowed_roots: tuple[str, ...] = DEFAULT_ALLOWED_SOURCE_ROOTS


@dataclass(frozen=True)
class Hunk:
    offset: int
    before: tuple[str, ...]
    after: tuple[str, ...]


def _is_protected_asset_segment(part: str) -> bool:
    folded = part.casefold()
    if (
        folded in _DENIED
        or folded.startswith(_PREFIXES)
        or folded.endswith((".key", ".pem"))
    ):
        return True
    stem_raw = part.rpartition(".")[0] if "." in part else part
    acronym_split = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", stem_raw)
    camel_split = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", acronym_split).casefold()
    if any(marker in camel_split for marker in _DENIED_COMPOUND_SUBSTRINGS):
        return True
    tokens = {tok for tok in re.split(r"[^a-z0-9]+", camel_split) if tok}
    return bool(tokens & _DENIED_STEM_TOKENS)


def is_protected_asset_path(path: str) -> bool:
    """Return True if any segment of a relative path belongs to frozen/protected assets."""
    normalized = path.replace("\\", "/")
    parts = [segment for segment in normalized.split("/") if segment]
    if not parts:
        return True
    return any(_is_protected_asset_segment(part) for part in parts)


def _validate_root_entry(root: object) -> str:
    if not isinstance(root, str) or not root or root != root.strip() or len(root) > 128:
        raise ServiceError(422, "VALIDATION_ERROR", "Invalid remediation source root")
    if root.startswith("/") or root.endswith("/") or "\\" in root or ":" in root or "\0" in root:
        raise ServiceError(422, "VALIDATION_ERROR", "Invalid remediation source root")
    parts = root.split("/")
    if not 1 <= len(parts) <= MAX_SOURCE_ROOT_DEPTH:
        raise ServiceError(422, "VALIDATION_ERROR", "Remediation source root depth invalid")
    for part in parts:
        if (
            not _SEGMENT_RE.fullmatch(part)
            or part.startswith(".")
            or part.endswith(".")
            or _is_protected_asset_segment(part)
        ):
            raise ServiceError(
                422, "VALIDATION_ERROR", "Remediation source root is not permitted"
            )
    return root


def normalize_allowed_source_roots(roots: Iterable[str] | None) -> list[str] | None:
    """Validate and deduplicate project-configurable remediation source roots."""
    if roots is None:
        return None
    normalized: list[str] = []
    seen: set[str] = set()
    for item in roots:
        clean = _validate_root_entry(item)
        if clean not in seen:
            seen.add(clean)
            normalized.append(clean)
    if not 1 <= len(normalized) <= MAX_ALLOWED_SOURCE_ROOTS:
        raise ServiceError(
            422,
            "VALIDATION_ERROR",
            f"Configure between 1 and {MAX_ALLOWED_SOURCE_ROOTS} remediation source roots",
        )
    return normalized


def resolve_allowed_source_roots(roots: Iterable[str] | None = None) -> tuple[str, ...]:
    """Return effective allowlisted source roots, falling back safely when unset."""
    normalized = normalize_allowed_source_roots(roots)
    return DEFAULT_ALLOWED_SOURCE_ROOTS if normalized is None else tuple(normalized)


def _matches_allowed_root(parts: list[str], allowed_roots: tuple[str, ...]) -> bool:
    for root in allowed_roots:
        root_parts = root.split("/")
        if len(parts) > len(root_parts) and parts[: len(root_parts)] == root_parts:
            return True
    return False


def validate_source_path(
    path: str, *, allowed_roots: Iterable[str] | None = None
) -> str:
    roots = resolve_allowed_source_roots(allowed_roots)
    parts = path.split("/")
    if (
        len(parts) < 2
        or not _matches_allowed_root(parts, roots)
        or "." not in parts[-1]
        or parts[-1].rpartition(".")[2] not in _EXTENSIONS
        or any(
            not _SEGMENT_RE.fullmatch(part)
            or part.endswith(".")
            or _is_protected_asset_segment(part)
            for part in parts
        )
    ):
        raise ServiceError(
            422,
            "VALIDATION_ERROR",
            "Source path is not permitted",
            details={"category": "UNAUTHORIZED_PATH"},
        )
    return path


def source_path_missing(paths: Iterable[str]) -> ServiceError:
    """Distinct missing-path error separate from SOURCE_CHANGED drift errors (RT-02)."""
    missing_paths = sorted(set(paths))
    return ServiceError(
        404,
        "SOURCE_PATH_MISSING",
        "Requested source path does not exist at the pinned commit",
        details={"missing_paths": missing_paths},
    )


def _rejected(category: str, message: str, **details: object) -> ServiceError:
    return ServiceError(
        422,
        "PATCH_REJECTED",
        message,
        details={"category": category, **details},
    )


def _check_disallowed_line(line: str, line_number: int) -> None:
    if line.startswith(_DISALLOWED_DIFF_PREFIXES) or _DISALLOWED_INDEX_MODE.fullmatch(line):
        raise _rejected(
            "DISALLOWED_DIFF_FEATURE",
            "Diff uses a disallowed feature (binary, rename, copy, mode, creation, deletion, or fence)",
            line_number=line_number,
        )


def _range(start: str, length: str | None) -> tuple[int, int]:
    count = int(length) if length is not None else 1
    return int(start) - int(count > 0), count


def _parse_hunk_body(
    lines: list[str],
    index: int,
    old_count: int,
    new_count: int,
    changed: int,
    old_eof: bool,
    new_eof: bool,
) -> tuple[int, list[str], list[str], int, bool, bool]:
    before: list[str] = []
    after: list[str] = []
    while index < len(lines) and lines[index].startswith((" ", "-", "+")):
        kind, value = lines[index][0], lines[index][1:] + "\n"
        index += 1
        if index < len(lines) and lines[index] == r"\ No newline at end of file":
            value = value[:-1]
            index += 1
        if kind != "+":
            if old_eof:
                raise _rejected("INVALID_DIFF_SYNTAX", "Lines after EOF marker", line_number=index)
            old_eof = not value.endswith("\n")
            before.append(value)
        if kind != "-":
            if new_eof:
                raise _rejected("INVALID_DIFF_SYNTAX", "Lines after EOF marker", line_number=index)
            new_eof = not value.endswith("\n")
            after.append(value)
        if kind != " ":
            changed += 1
    if changed > MAX_PATCH_CHANGED_LINES:
        raise _rejected(
            "TOO_MANY_CHANGED_LINES",
            f"Patch exceeds {MAX_PATCH_CHANGED_LINES} changed lines",
            changed_lines=changed,
        )
    if len(before) != old_count or len(after) != new_count or before == after:
        raise _rejected("INVALID_DIFF_SYNTAX", "Hunk line counts or contents are invalid", line_number=index)
    return index, before, after, changed, old_eof, new_eof


def _parse_file_section(
    lines: list[str],
    index: int,
    files: dict[str, list[Hunk]],
    changed: int,
    allowed_roots: tuple[str, ...],
) -> tuple[int, int]:
    _check_disallowed_line(lines[index], index + 1)
    header = _HEADER.fullmatch(lines[index])
    if not header:
        raise _rejected("INVALID_DIFF_SYNTAX", "Expected strict `diff --git a/<path> b/<path>` header", line_number=index + 1)
    if len(files) >= MAX_PATCH_FILES:
        raise _rejected("TOO_MANY_FILES", f"Patch touches more than {MAX_PATCH_FILES} files", file_count=len(files) + 1)
    path = validate_source_path(header[1], allowed_roots=allowed_roots)
    if path in files:
        raise _rejected("DUPLICATE_FILE_HEADER", "Duplicate diff header for the same file", line_number=index + 1)
    index += 1
    if index < len(lines):
        _check_disallowed_line(lines[index], index + 1)
    if index < len(lines) and _INDEX.fullmatch(lines[index]):
        index += 1
    for probe in range(index, min(index + 2, len(lines))):
        _check_disallowed_line(lines[probe], probe + 1)
    if lines[index : index + 2] != [f"--- a/{path}", f"+++ b/{path}"]:
        raise _rejected("INVALID_DIFF_SYNTAX", "Invalid or mismatched file diff headers", line_number=index + 1)
    index += 2
    hunks = files[path] = []
    old_end = new_end = 0
    old_eof = new_eof = False
    while index < len(lines) and (match := _HUNK.fullmatch(lines[index])):
        start, old = _range(match[1], match[2])
        target, new = _range(match[3], match[4])
        if old_eof or new_eof or start < old_end or start - old_end != target - new_end:
            raise _rejected("INVALID_DIFF_SYNTAX", "Overlapping or inconsistent hunk offsets", line_number=index + 1)
        index += 1
        index, before, after, changed, old_eof, new_eof = _parse_hunk_body(
            lines, index, old, new, changed, old_eof, new_eof
        )
        hunks.append(Hunk(start, tuple(before), tuple(after)))
        old_end, new_end = start + old, target + new
    if not hunks:
        if index < len(lines):
            _check_disallowed_line(lines[index], index + 1)
        raise _rejected("INVALID_DIFF_SYNTAX", "File diff contains no valid hunks", line_number=index + 1)
    return index, changed


def _parse(
    text: str, *, allowed_roots: tuple[str, ...] = DEFAULT_ALLOWED_SOURCE_ROOTS
) -> tuple[dict[str, list[Hunk]], int]:
    stripped = text.removesuffix("\n")
    if not stripped:
        raise _rejected("EMPTY_PATCH", "Patch diff is empty")
    lines = stripped.split("\n")
    files: dict[str, list[Hunk]] = {}
    changed = index = 0
    while index < len(lines):
        index, changed = _parse_file_section(lines, index, files, changed, allowed_roots)
    return files, changed


def candidate_patch(
    diff_text: str,
    redactor: Redactor | None = None,
    *,
    allowed_roots: Iterable[str] | None = None,
) -> ValidatedPatch:
    """Validate Git syntax and allowlisted source roots under the single 32 KiB contract."""
    roots = resolve_allowed_source_roots(allowed_roots)
    try:
        raw_bytes = diff_text.encode("utf-8")
    except UnicodeError:
        raise _rejected("NULL_BYTE_OR_ENCODING", "Patch is not valid UTF-8") from None
    if "\0" in diff_text:
        raise _rejected("NULL_BYTE_OR_ENCODING", "Patch contains a null byte")
    if len(raw_bytes) > MAX_PATCH_BYTES:
        raise _rejected(
            "OVERSIZED_DIFF",
            f"Patch exceeds {MAX_PATCH_BYTES} UTF-8 bytes",
            diff_bytes=len(raw_bytes),
        )
    text = diff_text.replace("\r\n", "\n")
    if not text.strip():
        raise _rejected("EMPTY_PATCH", "Patch diff is empty")
    if not text.endswith("\n"):
        text += "\n"
    if "\r" in text:
        raise _rejected("NULL_BYTE_OR_ENCODING", "Patch contains stray carriage return")
    norm_bytes = text.encode("utf-8")
    if len(norm_bytes) > MAX_PATCH_BYTES:
        raise _rejected(
            "OVERSIZED_DIFF",
            f"Normalized patch exceeds {MAX_PATCH_BYTES} UTF-8 bytes",
            diff_bytes=len(norm_bytes),
        )
    scrub = (redactor or Redactor()).redact
    if MASK in text or scrub(diff_text) != diff_text or scrub(text) != text:
        raise ServiceError(
            422,
            "SECRET_DETECTED",
            "Patch contains sensitive data",
            details={"category": "SECRET_DETECTED"},
        )
    files, changed = _parse(text, allowed_roots=roots)
    if not files:
        raise _rejected("EMPTY_PATCH", "Patch modifies no files")
    return ValidatedPatch(
        text,
        sha256(norm_bytes).hexdigest(),
        tuple(files),
        changed,
        allowed_roots=roots,
    )


def validate_unified_diff(
    diff_text: str,
    *,
    allowed_source_paths: set[str],
    redactor: Redactor | None = None,
    allowed_roots: Iterable[str] | None = None,
) -> ValidatedPatch:
    patch = candidate_patch(diff_text, redactor, allowed_roots=allowed_roots)
    if not set(patch.touched_files) <= allowed_source_paths:
        raise _rejected(
            "UNAUTHORIZED_PATH",
            "Patch touches a source path outside the approved proposal scope",
        )
    return patch


def apply_patch(
    patch: ValidatedPatch,
    sources: dict[str, bytes],
    *,
    allowed_roots: Iterable[str] | None = None,
) -> dict[str, bytes]:
    """Apply at the exact recorded offsets, with no whitespace or context fuzz."""
    roots = resolve_allowed_source_roots(
        patch.allowed_roots if allowed_roots is None else allowed_roots
    )
    result: dict[str, bytes] = {}
    files, _ = _parse(patch.normalized_diff, allowed_roots=roots)
    missing_paths = [path for path in files if path not in sources]
    if missing_paths:
        raise source_path_missing(missing_paths)
    for path, hunks in files.items():
        source = sources[path].decode()
        lines = source.split("\n")
        original = [line + "\n" for line in lines[:-1]]
        if lines[-1]:
            original.append(lines[-1])
        output: list[str] = []
        pos = 0
        for hunk in hunks:
            end = hunk.offset + len(hunk.before)
            if end > len(original) or tuple(original[hunk.offset : end]) != hunk.before:
                raise ServiceError(
                    409, "SOURCE_CHANGED", "Patch does not match the base"
                )
            output.extend(original[pos : hunk.offset])
            output.extend(hunk.after)
            pos = end
        output.extend(original[pos:])
        result[path] = "".join(output).encode()
    return result
