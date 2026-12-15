"""Seed an independent, reproducible local Git repository for Order Support Agent."""

import argparse
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "examples" / "order-support-agent"
DEFAULT_TARGET = ROOT / ".local" / "demo-repos" / "order-support-agent"
ROOT_FILES = (
    ".dockerignore",
    ".gitignore",
    "Dockerfile",
    "README.md",
    "pyproject.toml",
    "requirements.txt",
)
BRANCHES = ("main", "regressed-ai", "failing-unit-test")
GIT_ENV = {
    **{
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith("GIT_")
    },
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_ATTR_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "AgentOpsFlow Demo",
    "GIT_AUTHOR_EMAIL": "demo@agentopsflow.invalid",
    "GIT_COMMITTER_NAME": "AgentOpsFlow Demo",
    "GIT_COMMITTER_EMAIL": "demo@agentopsflow.invalid",
}


def git(repo: Path, *args: str, date: str = "2026-01-01T00:00:00Z") -> str:
    env = {**GIT_ENV, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
    result = subprocess.run(
        ["git", "-c", "core.autocrlf=false", "-C", str(repo), *args],
        shell=False,
        env=env,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return result.stdout.strip()


def replace_once(path: Path, before: str, after: str) -> None:
    source = path.read_text(encoding="utf-8")
    if source.count(before) != 1:
        raise ValueError(f"Could not find a unique revision point in {path.name}")
    path.write_text(source.replace(before, after, 1), encoding="utf-8", newline="\n")


def copy_source(target: Path) -> None:
    files = [SOURCE / name for name in ROOT_FILES]
    for folder in ("app", "tests", "eval"):
        files.extend(
            file
            for file in (SOURCE / folder).rglob("*")
            if file.is_file() and file.suffix in {".py", ".jsonl", ".json"}
        )
    for file in files:
        if not file.resolve().is_relative_to(SOURCE.resolve()):
            raise ValueError("Demo source file points outside the example directory")
        destination = target / file.relative_to(SOURCE)
        destination.parent.mkdir(parents=True, exist_ok=True)
        # Normalize checkout line endings before hashing and committing.
        destination.write_text(
            file.read_text(encoding="utf-8"), encoding="utf-8", newline="\n"
        )


def refs(target: Path) -> dict[str, str]:
    return {
        branch: git(target, "rev-parse", f"refs/heads/{branch}") for branch in BRANCHES
    }


def seed(target: Path) -> dict[str, str]:
    target = target.resolve()
    if (
        target == ROOT
        or target in ROOT.parents
        or target.is_relative_to(SOURCE)
        or any(part.casefold() == ".git" for part in target.parts)
    ):
        raise ValueError(
            "Choose an independent target outside the source and Git metadata"
        )
    if target.exists() and (
        not target.is_dir()
        or not (target / ".git").is_dir()
        or (target / ".git").resolve().parent != target
    ):
        raise ValueError(
            "Target already exists and is not an independent demo repository"
        )

    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(
        prefix=".order-support-seed-", dir=target.parent
    ) as scratch:
        repo = Path(scratch) / "repository"
        repo.mkdir()
        git(
            repo, "init", "--initial-branch=main", "--object-format=sha1", "--template="
        )
        copy_source(repo)
        git(repo, "add", "--all")
        git(repo, "commit", "-m", "Seed healthy Order Support Agent")
        git(repo, "switch", "--create", "regressed-ai")
        replace_once(
            repo / "app" / "behavior.py",
            'AGENT_PROFILE = "healthy"',
            'AGENT_PROFILE = "regressed"',
        )
        git(repo, "add", "--", "app/behavior.py")
        git(
            repo,
            "commit",
            "-m",
            "Narrow retrieval and regress refund handling",
            date="2026-01-01T00:01:00Z",
        )

        git(repo, "switch", "--create", "failing-unit-test", "main")
        replace_once(
            repo / "app" / "main.py",
            "READY_HTTP_STATUS = 200",
            "READY_HTTP_STATUS = 503",
        )
        git(repo, "add", "--", "app/main.py")
        git(
            repo,
            "commit",
            "-m",
            "Break the readiness status code",
            date="2026-01-01T00:02:00Z",
        )
        git(repo, "switch", "main")
        commits = refs(repo)

        if target.exists():
            if refs(target) != commits or git(target, "status", "--porcelain"):
                raise ValueError(
                    "Target differs from this seed. Use a new target directory."
                )
        else:
            repo.rename(target)
        return commits


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", type=Path, default=DEFAULT_TARGET)
    args = parser.parse_args()
    target = args.target.resolve()
    try:
        branches = seed(target)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"Demo seed failed: {getattr(exc, 'stderr', None) or exc}\n")
    print(json.dumps({"repository": str(target), "branches": branches}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
