"""Strict subset of Git's text diff format shared by generation and verification."""

import re
from dataclasses import dataclass
from hashlib import sha256

from app.core.errors import ServiceError
from app.core.redaction import MASK, Redactor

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
        "rubric",
        "rubrics",
    }
)
_PREFIXES = ("jenkinsfile", "docker-compose", "dockerfile", ".env", "requirements")
_HEADER = re.compile(r"diff --git a/(\S+) b/\1")
_INDEX = re.compile(r"index [a-f0-9]{4,64}\.\.[a-f0-9]{4,64}(?: 100644)?")
_HUNK = re.compile(
    r"@@ -([0-9]{1,9})(?:,([0-9]{1,9}))? \+([0-9]{1,9})(?:,([0-9]{1,9}))? @@(?: .*)?"
)


@dataclass(frozen=True)
class ValidatedPatch:
    normalized_diff: str
    patch_sha256: str
    touched_files: tuple[str, ...]
    changed_lines: int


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
    tokens = {tok for tok in re.split(r"[^a-z0-9]+", camel_split) if tok}
    return bool(tokens & _DENIED_STEM_TOKENS)


def validate_source_path(path: str) -> str:
    parts = path.split("/")
    if (
        len(parts) < 2
        or parts[0] not in {"app", "src", "prompts", "contexts"}
        or parts[-1].rpartition(".")[2] not in _EXTENSIONS
        or "." not in parts[-1]
        or any(
            not re.fullmatch(r"[\w.+-]+", part)
            or part.endswith(".")
            or _is_protected_asset_segment(part)
            for part in parts
        )
    ):
        raise ServiceError(422, "VALIDATION_ERROR", "Source path is not permitted")
    return path


def _invalid() -> ServiceError:
    return ServiceError(422, "PATCH_REJECTED", "Invalid or unauthorized unified diff")


def _range(start: str, length: str | None) -> tuple[int, int]:
    count = int(length) if length is not None else 1
    return int(start) - int(count > 0), count


def _parse(text: str) -> tuple[dict[str, list[Hunk]], int]:
    lines = text.removesuffix("\n").split("\n")
    files: dict[str, list[Hunk]] = {}
    changed = i = 0
    while i < len(lines):
        header = _HEADER.fullmatch(lines[i])
        if not header or len(files) >= 8:
            raise _invalid()
        path = validate_source_path(header[1])
        if path in files:
            raise _invalid()
        i += 1
        if i < len(lines) and _INDEX.fullmatch(lines[i]):
            i += 1
        if lines[i : i + 2] != [f"--- a/{path}", f"+++ b/{path}"]:
            raise _invalid()
        i += 2
        hunks = files[path] = []
        old_end = new_end = 0
        old_eof = new_eof = False
        while i < len(lines) and (match := _HUNK.fullmatch(lines[i])):
            start, old = _range(match[1], match[2])
            target, new = _range(match[3], match[4])
            if (
                old_eof
                or new_eof
                or start < old_end
                or start - old_end != target - new_end
            ):
                raise _invalid()
            i += 1
            before: list[str] = []
            after: list[str] = []
            while i < len(lines) and lines[i].startswith((" ", "-", "+")):
                kind, value = lines[i][0], lines[i][1:] + "\n"
                i += 1
                if i < len(lines) and lines[i] == r"\ No newline at end of file":
                    value = value[:-1]
                    i += 1
                if kind != "+":
                    if old_eof:
                        raise _invalid()
                    old_eof = not value.endswith("\n")
                    before.append(value)
                if kind != "-":
                    if new_eof:
                        raise _invalid()
                    new_eof = not value.endswith("\n")
                    after.append(value)
                if kind != " ":
                    changed += 1
            if (
                len(before) != old
                or len(after) != new
                or before == after
                or changed > 400
            ):
                raise _invalid()
            hunks.append(Hunk(start, tuple(before), tuple(after)))
            old_end, new_end = start + old, target + new
        if not hunks:
            raise _invalid()
    return files, changed


def candidate_patch(diff_text: str, redactor: Redactor | None = None) -> ValidatedPatch:
    """Validate Git syntax and the fixed source allowlist, even on adapter calls."""
    try:
        if len(diff_text.encode("utf-8")) > 32768 or "\0" in diff_text:
            raise _invalid()
    except UnicodeError:
        raise _invalid() from None
    text = diff_text.replace("\r\n", "\n")
    if not text.endswith("\n"):
        text += "\n"
    if "\r" in text or len(text.encode()) > 32768:
        raise _invalid()
    scrub = (redactor or Redactor()).redact
    # The HTTP model adapter already masks detected credentials.
    if MASK in text or scrub(diff_text) != diff_text or scrub(text) != text:
        raise ServiceError(422, "SECRET_DETECTED", "Patch contains sensitive data")
    files, changed = _parse(text)
    if not files:
        raise _invalid()
    return ValidatedPatch(
        text, sha256(text.encode()).hexdigest(), tuple(files), changed
    )


def validate_unified_diff(
    diff_text: str, *, allowed_source_paths: set[str], redactor: Redactor | None = None
) -> ValidatedPatch:
    patch = candidate_patch(diff_text, redactor)
    if not set(patch.touched_files) <= allowed_source_paths:
        raise _invalid()
    return patch


def apply_patch(patch: ValidatedPatch, sources: dict[str, bytes]) -> dict[str, bytes]:
    """Apply at the exact recorded offsets, with no whitespace or context fuzz."""
    result = {}
    files, _ = _parse(patch.normalized_diff)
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
