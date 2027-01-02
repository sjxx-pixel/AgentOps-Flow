#!/usr/bin/env python3
"""Repository-wide structural code-health guard enforced in CI.

Checks two hard invariants with zero exemptions:
1. No production source file (`.py`, `.ts`, `.vue`, `.rs`) exceeds MAX_PRODUCTION_LINES
   (1,500 lines) or MAX_PRODUCTION_BYTES (90 KiB).
2. No duplicated worker scripts (`>= 512 bytes`) or duplicated `aof_*.py` basenames exist
   under `infrastructure/jenkins/`.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
SOURCE_SUFFIXES = (".py", ".ts", ".vue", ".rs")
MAX_PRODUCTION_LINES = 1500
MAX_PRODUCTION_BYTES = 90 * 1024


def _is_excluded_non_production(rel_posix: str) -> bool:
    if (
        "/tests/" in f"/{rel_posix}"
        or "/__tests__/" in f"/{rel_posix}"
        or rel_posix.endswith((".test.ts", ".spec.ts", "_tests.rs"))
    ):
        return True
    if rel_posix.startswith("backend/migrations/versions/"):
        return True
    return False


def _tracked_files() -> list[str]:
    out = subprocess.check_output(
        ["git", "ls-files"], cwd=ROOT, text=True, encoding="utf-8"
    )
    tracked = set(out.splitlines())
    for extra_root in (
        "backend/app",
        "hostd/aof_hostd",
        "infrastructure",
        "frontend/src",
        "desktop/src-tauri/src",
        "sdk",
        "scripts",
    ):
        base = ROOT / extra_root
        if not base.exists():
            continue
        for path in base.rglob("*"):
            if path.is_file() and "__pycache__" not in path.parts:
                tracked.add(path.relative_to(ROOT).as_posix())
    return sorted(tracked)


def check_production_file_budgets(files: list[str]) -> list[str]:
    violations: list[str] = []
    for rel in files:
        if not rel.endswith(SOURCE_SUFFIXES) or _is_excluded_non_production(rel):
            continue
        path = ROOT / rel
        if not path.is_file():
            continue
        raw = path.read_bytes()
        line_count = raw.count(b"\n") + (1 if raw and not raw.endswith(b"\n") else 0)
        byte_count = len(raw)
        if line_count > MAX_PRODUCTION_LINES or byte_count > MAX_PRODUCTION_BYTES:
            violations.append(
                f"{rel}: {line_count} lines (max {MAX_PRODUCTION_LINES}), "
                f"{byte_count / 1024:.1f} KiB (max {MAX_PRODUCTION_BYTES // 1024} KiB)"
            )
    return violations


def check_jenkins_script_duplication(files: list[str]) -> list[str]:
    violations: list[str] = []
    by_hash: dict[str, list[str]] = {}
    by_aof_name: dict[str, list[str]] = {}
    for rel in files:
        if not rel.startswith("infrastructure/jenkins/") or not rel.endswith((".py", ".sh")):
            continue
        path = ROOT / rel
        if not path.is_file():
            continue
        raw = path.read_bytes()
        if len(raw) >= 512:
            digest = hashlib.sha256(raw).hexdigest()
            by_hash.setdefault(digest, []).append(rel)
        name = path.name
        if name.startswith("aof_") and name != "__init__.py":
            by_aof_name.setdefault(name, []).append(rel)

    for digest, paths in sorted(by_hash.items()):
        if len(paths) > 1:
            violations.append(f"Duplicate worker script content ({digest[:12]}): {paths}")
    for name, paths in sorted(by_aof_name.items()):
        if len(paths) > 1:
            violations.append(f"Duplicate worker script basename {name!r}: {paths}")
    return violations


def main() -> int:
    files = _tracked_files()
    violations = [
        *check_production_file_budgets(files),
        *check_jenkins_script_duplication(files),
    ]
    if violations:
        print("CODE HEALTH CHECK FAILED:", file=sys.stderr)
        for item in violations:
            print(f"  - {item}", file=sys.stderr)
        return 1
    print(
        f"Code health check passed (all production source files <= {MAX_PRODUCTION_LINES} lines "
        f"& <= {MAX_PRODUCTION_BYTES // 1024} KiB; 0 duplicate worker scripts)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
