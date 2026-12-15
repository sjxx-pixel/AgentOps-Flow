"""Read immutable Git objects and publish isolated, reproducible review refs."""

import os
import re
import shutil
import stat
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from app.adapters.git import RoutingGitProvider
from app.adapters.protocols import PreparedCandidate, RepoRef, SourceFile
from app.core.context import AccessContext
from app.core.errors import ServiceError
from app.core.security_guards import jail_path
from app.domains.remediations.patch_guard import (
    ValidatedPatch,
    apply_patch,
    candidate_patch,
    validate_source_path,
)

from .files import MAX_FILE_BYTES, Blob, invalid_repository, unavailable, validate_sha
from .local import LocalGitRepository
from .remote import RemoteGitRepository


def _changed() -> ServiceError:
    return ServiceError(
        409, "SOURCE_CHANGED", "Candidate does not match the pinned source"
    )


def _git(
    root: Path,
    *args: str,
    data: bytes = b"",
    index: Path | None = None,
    date: str | None = None,
) -> bytes:
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() in {"SYSTEMROOT", "PATH", "TEMP", "TMP", "WINDIR", "COMSPEC"}
    }
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_ALLOW_PROTOCOL="file",
        GIT_ATTR_NOSYSTEM="1",
        GIT_AUTHOR_NAME="AgentOpsFlow",
        GIT_COMMITTER_NAME="AgentOpsFlow",
        GIT_AUTHOR_EMAIL="remediation@localhost",
        GIT_COMMITTER_EMAIL="remediation@localhost",
    )
    if index:
        env["GIT_INDEX_FILE"] = str(index)
    if date:
        env.update(GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "-c",
                "core.hooksPath=",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.autocrlf=false",
                "-c",
                "gc.auto=0",
                *args,
            ],
            shell=False,
            env=env,
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise unavailable() from None
    if result.returncode:
        raise _changed()
    return result.stdout


@contextmanager
def _staging(parent: Path) -> Iterator[Path]:
    path = parent / (".preparing-" + uuid4().hex)
    # Inherit the private workspace ACL on Windows, including restricted tokens.
    path.mkdir(mode=0o777 if os.name == "nt" else 0o700)

    def remove_read_only(func, name, exc):
        if os.name != "nt" or not isinstance(exc, PermissionError):
            raise exc
        os.chmod(name, stat.S_IWRITE)
        func(name)

    try:
        yield path
    finally:
        shutil.rmtree(path, onexc=remove_read_only)


def _fetch(source: LocalGitRepository, work: Path, bare: Path, base: str) -> None:
    # Expose only the pinned object through a temporary clean upload repository.
    # Never run upload-pack with a source-controlled config or hook directory.
    proxy = work / "source"
    for directory in (proxy, bare):
        directory.mkdir()
        fmt = "sha256" if len(base) == 64 else "sha1"
        _git(directory, "init", "--bare", "--template=", f"--object-format={fmt}")
    objects = (source.git_dir / "objects").as_posix()
    if "\n" in objects or "\r" in objects:
        raise invalid_repository()
    (proxy / "objects/info/alternates").write_bytes(objects.encode() + b"\n")
    _git(proxy, "update-ref", "refs/heads/base", base, "0" * len(base))
    # A local bundle avoids spawning a shell-backed upload-pack on Windows.
    bundle = work / "base.bundle"
    _git(proxy, "bundle", "create", str(bundle), "refs/heads/base")
    _git(
        bare,
        "fetch",
        "--no-tags",
        "--no-recurse-submodules",
        "--no-write-fetch-head",
        "--",
        bundle.as_posix(),
        base,
    )


def _create_ref(
    bare: Path,
    index: Path,
    base: str,
    branch: str,
    patch: ValidatedPatch,
    expected: dict[str, bytes],
) -> tuple[str, str]:
    ref = f"refs/heads/{branch}"
    _git(bare, "check-ref-format", ref)
    _git(bare, "read-tree", base, index=index)
    for flags in (("--check",), ()):
        _git(
            bare,
            "apply",
            "--cached",
            *flags,
            "--unidiff-zero",
            "--whitespace=nowarn",
            "-",
            data=patch.normalized_diff.encode(),
            index=index,
        )
    tree = _git(bare, "write-tree", index=index).decode().strip()
    raw = _git(
        bare,
        "diff-tree",
        "--raw",
        "-r",
        "-z",
        "--no-renames",
        "--no-ext-diff",
        "--no-textconv",
        base,
        tree,
        "--",
    )
    entries = raw.split(b"\0")[:-1]
    changed = set()
    for header, name in zip(entries[::2], entries[1::2], strict=True):
        old, new, _, _, status = header.split()
        if (old, new, status) != (b":100644", b"100644", b"M"):
            raise _changed()
        changed.add(name.decode())
    if changed != set(expected):
        raise _changed()
    for path, content in expected.items():
        if _git(bare, "cat-file", "blob", f"{tree}:{path}") != content:
            raise _changed()
    # Parent time and canonical metadata make retries produce the same object ID.
    date = (
        "@" + _git(bare, "show", "-s", "--format=%ct", base).decode().strip() + " +0000"
    )
    commit = (
        _git(
            bare,
            "commit-tree",
            tree,
            "-p",
            base,
            "-m",
            f"Remediation {patch.patch_sha256}",
            date=date,
        )
        .decode()
        .strip()
    )
    _git(bare, "update-ref", ref, commit, "0" * len(base))
    return tree, commit


def _remote_tree(
    repository: RemoteGitRepository, sha: str, *, expected_direct_parent: str | None = None
) -> tuple[str, dict[str, tuple[str, Blob]]]:
    # The public manifest scan discards file modes and non-manifest paths.
    commit = repository._get("/commits/" + validate_sha(sha))
    entries = {}
    try:
        if commit["sha"] != sha:
            raise _changed()
        if expected_direct_parent is not None:
            raw_parents = commit.get("parents")
            if not isinstance(raw_parents, list):
                raise _changed()
            parent_shas = [
                p.get("sha")
                for p in raw_parents
                if isinstance(p, dict) and isinstance(p.get("sha"), str)
            ]
            if parent_shas != [expected_direct_parent]:
                raise _changed()
        tree = validate_sha(commit["commit"]["tree"]["sha"])
        payload = repository._get("/git/trees/" + tree, params={"recursive": 1})
        if payload["sha"] != tree or payload.get("truncated"):
            raise _changed()
        for item in payload["tree"]:
            if item["type"] == "tree":
                continue
            path = item["path"]
            size = item.get("size")
            if path in entries or (
                size is not None and (type(size) is not int or size < 0)
            ):
                raise _changed()
            if item["mode"] == "100644" and item["type"] != "blob":
                raise _changed()
            entries[path] = (item["mode"], Blob(path, validate_sha(item["sha"]), size))
        return tree, entries
    except (KeyError, ValueError, TypeError, AttributeError):
        raise unavailable() from None


def _file(path: str, content: bytes | None) -> SourceFile:
    if content is None or len(content) > MAX_FILE_BYTES or b"\0" in content:
        raise _changed()
    try:
        content.decode()
    except UnicodeError:
        raise _changed() from None
    return SourceFile(path, content)


class RemediationGitAdapter:
    def __init__(self, git: RoutingGitProvider, remediation_repos_root: Path):
        self.git = git
        self.root = remediation_repos_root.resolve()

    def read_source_files(
        self, ctx: AccessContext, repo: RepoRef, commit_sha: str, paths: tuple[str, ...]
    ) -> tuple[SourceFile, ...]:
        validate_sha(commit_sha)
        if not 1 <= len(paths) <= 8 or len(set(paths)) != len(paths):
            raise invalid_repository()
        for path in paths:
            validate_source_path(path)
        with self.git._repository(ctx, repo) as repository:
            if isinstance(repository, LocalGitRepository):
                blobs = {b.path: b for b in repository._tree(commit_sha, *paths)}
            else:
                _, entries = _remote_tree(repository, commit_sha)
                blobs = {
                    p: blob for p, (mode, blob) in entries.items() if mode == "100644"
                }
            if not set(paths) <= blobs.keys():
                raise _changed()
            return tuple(_file(p, repository._read(blobs[p])) for p in paths)

    def prepare_local_candidate(
        self,
        ctx: AccessContext,
        repo: RepoRef,
        *,
        base_commit_sha: str,
        branch_name: str,
        patch_unified_diff: str,
        preparation_token: str,
    ) -> PreparedCandidate:
        base = validate_sha(base_commit_sha)
        patch = candidate_patch(patch_unified_diff)
        if not re.fullmatch(r"aof-remediation/[A-Za-z0-9_-]+", branch_name):
            raise invalid_repository()
        if not all(
            re.fullmatch(r"[A-Za-z0-9_-]+", x)
            for x in (ctx.workspace_id, preparation_token)
        ):
            raise invalid_repository()
        source = LocalGitRepository(
            LocalGitRepository.resolve(repo.url, self.git.roots)
        )
        try:
            target = jail_path(self.root, f"{ctx.workspace_id}/{preparation_token}")
        except ValueError:
            raise invalid_repository() from None
        if (
            target != self.root / ctx.workspace_id / preparation_token
            or target.is_relative_to(source.path)
            or source.path.is_relative_to(target)
        ):
            raise invalid_repository()
        files = self.read_source_files(ctx, repo, base, patch.touched_files)
        expected = apply_patch(patch, {f.path: f.content for f in files})
        target.parent.mkdir(parents=True, exist_ok=True)
        with _staging(target.parent) as work:
            bare = work / "candidate"
            _fetch(source, work, bare, base)
            tree, commit = _create_ref(
                bare, work / "index", base, branch_name, patch, expected
            )
            # Publish a complete repository atomically. A racing worker must
            # have published this exact ref, including the parent and patch.
            try:
                bare.rename(target)
            except OSError:
                if (
                    not target.is_dir()
                    or LocalGitRepository(target).branch_head(branch_name) != commit
                ):
                    raise _changed() from None
        return PreparedCandidate(
            branch_name, commit, str(target), tree, patch.touched_files
        )

    def verify_remote_candidate(
        self,
        ctx: AccessContext,
        repo: RepoRef,
        *,
        base_commit_sha: str,
        branch_name: str,
        commit_sha: str,
        patch_unified_diff: str,
    ) -> PreparedCandidate:
        patch = candidate_patch(patch_unified_diff)
        try:
            if self.git.branch_head(ctx, repo, branch_name) != validate_sha(commit_sha):
                raise _changed()
            with self.git._repository(ctx, repo) as repository:
                if not isinstance(repository, RemoteGitRepository):
                    raise _changed()
                _, base = _remote_tree(repository, base_commit_sha)
                tree, candidate = _remote_tree(
                    repository, commit_sha, expected_direct_parent=base_commit_sha
                )
                changed = {
                    p
                    for p in base.keys() | candidate.keys()
                    if base.get(p) != candidate.get(p)
                }
                if changed != set(patch.touched_files):
                    raise _changed()
                before, after = {}, {}
                for p in patch.touched_files:
                    if (
                        p not in base
                        or p not in candidate
                        or base[p][0] != candidate[p][0]
                        or base[p][0] != "100644"
                    ):
                        raise _changed()
                    before[p] = _file(p, repository._read(base[p][1])).content
                    after[p] = _file(p, repository._read(candidate[p][1])).content
                if apply_patch(patch, before) != after:
                    raise _changed()
        except ServiceError as exc:
            if exc.status >= 500:
                raise
            raise _changed() from None
        return PreparedCandidate(
            branch_name, commit_sha, None, tree, patch.touched_files
        )
