"""Hardened zero-checkout standard Git CLI adapter (HTTPS, allowlisted HTTP, SSH)."""

from __future__ import annotations

import base64
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import shutil
import ssl
import stat
import subprocess
import tempfile
from time import monotonic, sleep, time
from typing import Literal
from urllib.parse import urlsplit

from app.adapters.protocols import Branch, Commit, ConnectionStatus, Page, PageRequest
from app.core.errors import ServiceError, missing
from app.core.security_guards import jail_path

from .files import (
    Blob,
    JenkinsfileSnapshot,
    ManifestScan,
    MAX_FILE_BYTES,
    MAX_FILES,
    NAME_ONLY_MANIFESTS,
    TreeSnapshot,
    _is_priority_manifest,
    invalid_repository,
    is_candidate,
    normalize_relpath,
    paginate,
    parse_commit_object,
    parse_git_log,
    parse_ls_tree_blobs,
    parse_ls_tree_entries,
    scan_files,
    source_changed,
    unavailable,
    validate_branch_name,
    validate_sha,
)
from .remote import ResponseTooLarge

MAX_REPO_MIRROR_BYTES = 128 * 1024 * 1024
MAX_WORKSPACE_MIRROR_BYTES = 512 * 1024 * 1024
MAX_LS_REMOTE_BYTES = 8 * 1024 * 1024
MAX_COMMIT_FETCH_DEPTH = 500
LOCK_STALE_SECONDS = 120.0
ALLOWED_GENERIC_SCHEMES = frozenset({"https", "http", "ssh"})
_INHERITED_ENV_KEYS = frozenset(
    {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "LANG", "LC_ALL"}
)
_AUTH_ERROR_MARKERS = (
    "authentication failed",
    "could not read username",
    "could not read password",
    "repository not found",
    "permission denied",
    "host key verification failed",
    "returned error: 401",
    "returned error: 403",
    "returned error: 404",
    "access denied",
)


@dataclass(frozen=True)
class GenericGitAuth:
    mode: Literal["NONE", "HTTP_BASIC", "SSH_KEY"] = "NONE"
    username: str | None = None
    secret: str | None = field(default=None, repr=False)


def _posix_quote(arg: str) -> str:
    return "'" + arg.replace("'", "'\"'\"'") + "'"


def build_ssh_argv(
    *,
    key_path: Path,
    known_hosts_path: Path,
    host: str,
    pinned_ip: str,
) -> list[str]:
    """Construct hardened OpenSSH argv pinning destination IP while verifying host key."""
    if not host or host.startswith("-") or any(ord(c) < 33 for c in host):
        raise invalid_repository()
    if not pinned_ip or pinned_ip.startswith("-") or any(ord(c) < 33 for c in pinned_ip):
        raise invalid_repository()
    return [
        "ssh",
        "-F",
        "none",
        "-i",
        key_path.as_posix(),
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        f"UserKnownHostsFile={known_hosts_path.as_posix()}",
        "-o",
        "GlobalKnownHostsFile=none",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        f"HostName={pinned_ip}",
        "-o",
        f"HostKeyAlias={host}",
        "-o",
        "ProxyCommand=none",
        "-o",
        "PermitLocalCommand=no",
        "-o",
        "ForwardAgent=no",
        "-o",
        "ForwardX11=no",
        "-o",
        "ClearAllForwardings=yes",
        "-o",
        "ConnectTimeout=15",
    ]


def _system_ca_bundle_bytes() -> bytes:
    candidates: list[Path] = []
    default_cafile = ssl.get_default_verify_paths().cafile
    if default_cafile:
        candidates.append(Path(default_cafile))
    candidates.extend(
        [
            Path("/etc/ssl/certs/ca-certificates.crt"),
            Path("/etc/pki/tls/certs/ca-bundle.crt"),
        ]
    )
    try:
        import certifi

        candidates.append(Path(certifi.where()))
    except ImportError:
        pass
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate.read_bytes()
        except OSError:
            continue
    return b""


def prepare_ca_bundle_file(ca_bundles_dir: Path, ca_bundle_pem: str) -> Path:
    """Create or reuse a combined <system CA> + <custom PEM> bundle file."""
    cleaned = ca_bundle_pem.strip()
    if not cleaned:
        raise invalid_repository()
    system_bytes = _system_ca_bundle_bytes()
    combined = (
        (system_bytes.rstrip() + b"\n" if system_bytes.strip() else b"")
        + cleaned.encode("utf-8")
        + b"\n"
    )
    digest = hashlib.sha256(combined).hexdigest()
    ca_bundles_dir.mkdir(parents=True, exist_ok=True)
    target = jail_path(ca_bundles_dir, f"ca-{digest}.pem")
    if target.is_file() and not target.is_symlink():
        return target
    fd, tmp_name = tempfile.mkstemp(
        prefix="ca-", suffix=".tmp", dir=str(ca_bundles_dir)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(combined)
            handle.flush()
        os.replace(tmp_path, target)
    finally:
        tmp_path.unlink(missing_ok=True)
    return target


def _rmtree_safe(path: Path) -> None:
    if not path.exists():
        return

    def remove_read_only(func, name, exc):
        if os.name != "nt" or not isinstance(exc, PermissionError):
            raise exc
        os.chmod(name, stat.S_IWRITE)
        func(name)

    shutil.rmtree(path, onexc=remove_read_only)


def _dir_size_bytes(path: Path) -> int:
    total = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(Path(entry.path))
                    else:
                        total += info.st_size
        except OSError:
            continue
    return total


def _scrubbed_env(*, allow_protocol: str, no_lazy_fetch: bool = False) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() in _INHERITED_ENV_KEYS
    }
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_ATTR_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_OPTIONAL_LOCKS="0",
        GIT_ALLOW_PROTOCOL=allow_protocol,
    )
    if no_lazy_fetch:
        env["GIT_NO_LAZY_FETCH"] = "1"
    return env


def _hardened_git_config_args(*, scheme: str | None = None) -> list[str]:
    args = [
        "-c",
        "core.hooksPath=",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.symlinks=false",
        "-c",
        "core.autocrlf=false",
        "-c",
        "protocol.ext.allow=never",
        "-c",
        "protocol.file.allow=never",
        "-c",
        "http.followRedirects=false",
        "-c",
        "transfer.fsckObjects=true",
        "-c",
        "fetch.fsckObjects=true",
        "-c",
        "submodule.recurse=false",
        "-c",
        "gc.auto=0",
    ]
    if scheme == "https":
        args.extend(["-c", "http.sslVerify=true"])
    return args


def _creationflags() -> int:
    return (
        getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
    )


def _classify_remote_failure(stderr: bytes) -> ServiceError:
    text = stderr.decode("utf-8", errors="replace").lower()
    if any(marker in text for marker in _AUTH_ERROR_MARKERS):
        return invalid_repository()
    return unavailable()


class GenericGitRepository:
    """Zero-checkout hardened Git CLI repository for arbitrary standard Git servers."""

    def __init__(
        self,
        canonical_url: str,
        *,
        pinned_ip: str,
        workspace_id: str,
        mirrors_dir: Path,
        ca_bundles_dir: Path,
        auth: GenericGitAuth | None = None,
        ca_bundle_pem: str | None = None,
        ssh_known_hosts: str | None = None,
        max_repo_bytes: int = MAX_REPO_MIRROR_BYTES,
        max_workspace_bytes: int = MAX_WORKSPACE_MIRROR_BYTES,
        ls_remote_timeout: int = 15,
        fetch_timeout: int = 30,
    ):
        auth = auth or GenericGitAuth()
        parsed = urlsplit(canonical_url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname or ""
        if (
            scheme not in ALLOWED_GENERIC_SCHEMES
            or not host
            or host.startswith("-")
            or canonical_url.startswith("-")
            or not parsed.path
            or parsed.path == "/"
            or parsed.query
            or parsed.fragment
        ):
            raise invalid_repository()
        if scheme == "ssh":
            if not ssh_known_hosts or not ssh_known_hosts.strip():
                raise ServiceError(
                    422,
                    "VALIDATION_ERROR",
                    "SSH Git repositories require workspace ssh_known_hosts",
                )
            if auth.mode != "SSH_KEY" or not auth.secret:
                raise ServiceError(
                    422,
                    "VALIDATION_ERROR",
                    "SSH Git repositories require a git_ssh credential",
                )
        self.canonical_url = canonical_url
        self.scheme = scheme
        self.host = host
        self.origin = f"{scheme}://{parsed.netloc}"
        self.pinned_ip = pinned_ip
        self.workspace_id = workspace_id
        self.mirrors_dir = mirrors_dir.resolve()
        self.ca_bundles_dir = ca_bundles_dir.resolve()
        self.auth = auth
        self.ca_bundle_pem = ca_bundle_pem
        self.ssh_known_hosts = ssh_known_hosts
        self.max_repo_bytes = max_repo_bytes
        self.max_workspace_bytes = max_workspace_bytes
        self.ls_remote_timeout = ls_remote_timeout
        self.fetch_timeout = fetch_timeout
        self._repo_hash = hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()
        try:
            self._ws_dir = jail_path(self.mirrors_dir, self.workspace_id)
            self._mirror_dir = jail_path(
                self.mirrors_dir, f"{self.workspace_id}/{self._repo_hash}"
            )
            self._lock_path = jail_path(
                self.mirrors_dir, f"{self.workspace_id}/{self._repo_hash}.lock"
            )
        except ValueError:
            raise invalid_repository() from None
        self._seen_commits: list[str] = []

    @contextmanager
    def _remote_context(self) -> Iterator[tuple[dict[str, str], list[str]]]:
        env = _scrubbed_env(allow_protocol=self.scheme)
        config_args = _hardened_git_config_args(scheme=self.scheme)
        temp_dir: Path | None = None
        try:
            if self.scheme == "https" and self.ca_bundle_pem:
                ca_file = prepare_ca_bundle_file(self.ca_bundles_dir, self.ca_bundle_pem)
                config_args.extend(["-c", f"http.sslCAInfo={ca_file.as_posix()}"])
                env["GIT_SSL_CAINFO"] = ca_file.as_posix()
            if self.scheme in {"https", "http"} and self.auth.mode == "HTTP_BASIC":
                raw_basic = f"{self.auth.username or 'git'}:{self.auth.secret or ''}"
                encoded = base64.b64encode(raw_basic.encode("utf-8")).decode("ascii")
                env["GIT_CONFIG_COUNT"] = "1"
                env["GIT_CONFIG_KEY_0"] = f"http.{self.origin}/.extraHeader"
                env["GIT_CONFIG_VALUE_0"] = f"Authorization: Basic {encoded}"
            elif self.scheme == "ssh":
                temp_dir = Path(tempfile.mkdtemp(prefix="aof-git-ssh-"))
                if os.name != "nt":
                    os.chmod(temp_dir, 0o700)
                key_path = temp_dir / "id_key"
                known_hosts_path = temp_dir / "known_hosts"
                key_data = (self.auth.secret or "").replace("\r\n", "\n")
                if not key_data.endswith("\n"):
                    key_data += "\n"
                key_path.write_bytes(key_data.encode("utf-8"))
                known_hosts_path.write_bytes(
                    ((self.ssh_known_hosts or "").strip() + "\n").encode("utf-8")
                )
                if os.name != "nt":
                    os.chmod(key_path, 0o600)
                    os.chmod(known_hosts_path, 0o600)
                ssh_argv = build_ssh_argv(
                    key_path=key_path,
                    known_hosts_path=known_hosts_path,
                    host=self.host,
                    pinned_ip=self.pinned_ip,
                )
                env["GIT_SSH_COMMAND"] = " ".join(_posix_quote(a) for a in ssh_argv)
            yield env, config_args
        finally:
            if temp_dir is not None:
                _rmtree_safe(temp_dir)

    def _run_remote(
        self, *args: str, cwd: Path | None = None, timeout: int
    ) -> subprocess.CompletedProcess[bytes]:
        with self._remote_context() as (env, config_args):
            cmd = ["git"]
            if cwd is not None:
                cmd.extend(["-C", str(cwd)])
            cmd.extend(config_args)
            cmd.extend(args)
            try:
                return subprocess.run(
                    cmd,
                    shell=False,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=timeout,
                    check=False,
                    creationflags=_creationflags(),
                )
            except (OSError, subprocess.TimeoutExpired):
                raise unavailable() from None

    def _run_local(self, *args: str, absent: bool = False) -> bytes:
        env = _scrubbed_env(allow_protocol="", no_lazy_fetch=True)
        cmd = [
            "git",
            "-C",
            str(self._mirror_dir),
            *_hardened_git_config_args(),
            "-c",
            f"safe.directory={self._mirror_dir.as_posix()}",
            f"--git-dir={self._mirror_dir}",
            *args,
        ]
        try:
            result = subprocess.run(
                cmd,
                shell=False,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
                creationflags=_creationflags(),
            )
        except (OSError, subprocess.TimeoutExpired):
            raise unavailable() from None
        if result.returncode:
            raise missing() if absent else unavailable()
        return result.stdout

    @contextmanager
    def _mirror_lock(self) -> Iterator[Path]:
        self._ws_dir.mkdir(parents=True, exist_ok=True)
        deadline = monotonic() + 30.0
        while True:
            try:
                fd = os.open(
                    self._lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
                )
                os.close(fd)
                break
            except FileExistsError:
                try:
                    age = time() - self._lock_path.stat().st_mtime
                    if age > LOCK_STALE_SECONDS:
                        self._lock_path.unlink(missing_ok=True)
                        continue
                except OSError:
                    continue
                if monotonic() >= deadline:
                    raise unavailable() from None
                sleep(0.02)
        try:
            self._ensure_bare_repo()
            yield self._mirror_dir
            self._touch_mirror()
        finally:
            self._lock_path.unlink(missing_ok=True)

    def _touch_mirror(self) -> None:
        if self._mirror_dir.is_dir():
            marker = self._mirror_dir / ".aof_last_used"
            marker.write_bytes(b"")

    def _ensure_bare_repo(self) -> None:
        if (self._mirror_dir / "HEAD").is_file() and (
            self._mirror_dir / "objects"
        ).is_dir():
            if (self._mirror_dir / "commondir").exists() or (
                self._mirror_dir / "objects" / "info" / "alternates"
            ).exists():
                _rmtree_safe(self._mirror_dir)
            else:
                return
        _rmtree_safe(self._mirror_dir)
        self._mirror_dir.mkdir(parents=True, exist_ok=True)
        env = _scrubbed_env(allow_protocol="", no_lazy_fetch=True)
        try:
            res = subprocess.run(
                [
                    "git",
                    *_hardened_git_config_args(),
                    "init",
                    "--bare",
                    "--template=",
                    str(self._mirror_dir),
                ],
                shell=False,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
                creationflags=_creationflags(),
            )
        except (OSError, subprocess.TimeoutExpired):
            raise unavailable() from None
        if res.returncode:
            raise unavailable()

    def _evict_workspace_mirrors(self) -> None:
        if not self._ws_dir.is_dir():
            return
        siblings: list[tuple[float, int, Path]] = []
        total = 0
        for child in self._ws_dir.iterdir():
            if not child.is_dir():
                continue
            size = _dir_size_bytes(child)
            total += size
            if child.name == self._repo_hash:
                continue
            lock_file = self._ws_dir / f"{child.name}.lock"
            if lock_file.exists():
                continue
            marker = child / ".aof_last_used"
            try:
                mtime = (marker if marker.exists() else child).stat().st_mtime
            except OSError:
                mtime = 0.0
            siblings.append((mtime, size, child))
        if total <= self.max_workspace_bytes:
            return
        siblings.sort(key=lambda item: item[0])
        for _, size, path in siblings:
            _rmtree_safe(path)
            total -= size
            if total <= self.max_workspace_bytes:
                break

    def _enforce_quotas(self) -> None:
        if _dir_size_bytes(self._mirror_dir) > self.max_repo_bytes:
            _rmtree_safe(self._mirror_dir)
            raise ResponseTooLarge()
        self._evict_workspace_mirrors()

    def _fetch_refspecs(
        self,
        refspecs: list[str],
        *,
        depth: int | None = None,
        allow_partial: bool = True,
    ) -> bool:
        self._evict_workspace_mirrors()
        common = [
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--no-write-fetch-head",
        ]
        if depth is not None:
            common.append(f"--depth={depth}")

        if allow_partial:
            partial = self._run_remote(
                *common,
                "--filter=blob:none",
                "--",
                self.canonical_url,
                *refspecs,
                cwd=self._mirror_dir,
                timeout=self.fetch_timeout,
            )
            if partial.returncode == 0:
                self._enforce_quotas()
                return True

        fallback = self._run_remote(
            *common,
            "--",
            self.canonical_url,
            *refspecs,
            cwd=self._mirror_dir,
            timeout=self.fetch_timeout,
        )
        if fallback.returncode != 0:
            raise _classify_remote_failure(fallback.stderr)
        self._enforce_quotas()
        return False

    def _ls_remote_heads(self, branch: str | None = None) -> list[Branch]:
        args = ["ls-remote", "--heads", "--refs", "--", self.canonical_url]
        if branch is not None:
            args.append(f"refs/heads/{validate_branch_name(branch)}")
        result = self._run_remote(*args, timeout=self.ls_remote_timeout)
        if result.returncode != 0:
            raise _classify_remote_failure(result.stderr)
        if len(result.stdout) > MAX_LS_REMOTE_BYTES:
            raise ResponseTooLarge()
        branches: list[Branch] = []
        for line in result.stdout.decode("utf-8", errors="replace").splitlines():
            if not line or "\t" not in line:
                continue
            sha, ref = line.split("\t", 1)
            if ref.startswith("refs/heads/"):
                branches.append(Branch(ref.removeprefix("refs/heads/"), validate_sha(sha)))
        branches.sort(key=lambda item: item.name)
        return branches

    def test_connection(self) -> ConnectionStatus:
        self._ls_remote_heads()
        return ConnectionStatus(True)

    def branches(self, page: PageRequest) -> Page[Branch]:
        return paginate(self._ls_remote_heads(), page)

    def branch_head(self, branch: str) -> str:
        target = validate_branch_name(branch)
        for item in self._ls_remote_heads(target):
            if item.name == target:
                return item.head_sha
        raise missing()

    def commits(self, branch: str, page: PageRequest) -> Page[Commit]:
        target = validate_branch_name(branch)
        head = self.branch_head(target)
        depth = min(
            max(page.page * page.page_size + 1, 50), MAX_COMMIT_FETCH_DEPTH
        )
        with self._mirror_lock():
            self._fetch_refspecs(
                [f"+refs/heads/{target}:refs/heads/{target}"],
                depth=depth,
                allow_partial=True,
            )
            rows = self._run_local(
                "log", "--no-show-signature", "-z", "--format=%H%x00%cI%x00%s", head, "--"
            )
        return paginate(parse_git_log(rows), page)

    def _has_local_object(self, oid: str, expected_type: bytes) -> bool:
        try:
            return (
                self._run_local("cat-file", "-t", oid, absent=True).strip()
                == expected_type
            )
        except ServiceError:
            return False

    def _ensure_commit_locked(self, commit_sha: str, *, allow_partial: bool = True) -> None:
        if allow_partial and self._has_local_object(commit_sha, b"commit"):
            return
        try:
            self._fetch_refspecs([commit_sha], depth=1, allow_partial=allow_partial)
        except ServiceError:
            matching = [
                f"+refs/heads/{b.name}:refs/heads/{b.name}"
                for b in self._ls_remote_heads()
                if b.head_sha == commit_sha
            ]
            if matching:
                self._fetch_refspecs(matching[:1], depth=1, allow_partial=allow_partial)
            else:
                self._fetch_refspecs(
                    ["+refs/heads/*:refs/heads/*"],
                    depth=50,
                    allow_partial=allow_partial,
                )
        if not self._has_local_object(commit_sha, b"commit"):
            raise missing()

    def _prefetch_blobs_locked(self, commit_sha: str, blobs: list[Blob]) -> None:
        missing_oids = [
            b.oid
            for b in blobs
            if (b.size is None or b.size <= MAX_FILE_BYTES)
            and not self._has_local_object(b.oid, b"blob")
        ]
        if not missing_oids:
            return
        res = self._run_remote(
            "fetch",
            f"--filter=blob:limit={MAX_FILE_BYTES + 1}",
            "--no-tags",
            "--no-recurse-submodules",
            "--no-write-fetch-head",
            "--",
            self.canonical_url,
            *missing_oids,
            cwd=self._mirror_dir,
            timeout=self.fetch_timeout,
        )
        if res.returncode == 0:
            self._enforce_quotas()
            return
        # Server does not support filtered direct blob OID fetch; fall back to non-filtered shallow commit fetch.
        self._ensure_commit_locked(commit_sha, allow_partial=False)

    def _read_blob_locked(
        self, blob: Blob, *, fallback_commits: tuple[str, ...] = ()
    ) -> bytes | None:
        if blob.size is not None and blob.size > MAX_FILE_BYTES:
            return None
        if not self._has_local_object(blob.oid, b"blob"):
            res = self._run_remote(
                "fetch",
                f"--filter=blob:limit={MAX_FILE_BYTES + 1}",
                "--no-tags",
                "--no-recurse-submodules",
                "--no-write-fetch-head",
                "--",
                self.canonical_url,
                blob.oid,
                cwd=self._mirror_dir,
                timeout=self.fetch_timeout,
            )
            if res.returncode == 0:
                self._enforce_quotas()
                if not self._has_local_object(blob.oid, b"blob"):
                    # Excluded by server-side blob:limit -> exceeds MAX_FILE_BYTES.
                    return None
            elif fallback_commits:
                for sha in fallback_commits:
                    self._ensure_commit_locked(sha, allow_partial=False)
                    if self._has_local_object(blob.oid, b"blob"):
                        break
            else:
                raise _classify_remote_failure(res.stderr)
        if not self._has_local_object(blob.oid, b"blob"):
            return None
        size_out = self._run_local("cat-file", "-s", blob.oid, absent=True).strip()
        if size_out.isdigit() and int(size_out) > MAX_FILE_BYTES:
            return None
        data = self._run_local("cat-file", "blob", blob.oid, absent=True)
        return data if len(data) <= MAX_FILE_BYTES else None

    def read_blob(self, blob: Blob) -> bytes | None:
        if blob.size is not None and blob.size > MAX_FILE_BYTES:
            return None
        with self._mirror_lock():
            return self._read_blob_locked(
                blob, fallback_commits=tuple(reversed(self._seen_commits))
            )

    def _read(self, blob: Blob) -> bytes | None:
        return self.read_blob(blob)

    def tree_snapshot(
        self, sha: str, *, expected_direct_parent: str | None = None
    ) -> TreeSnapshot:
        commit_sha = validate_sha(sha)
        with self._mirror_lock():
            self._ensure_commit_locked(commit_sha, allow_partial=True)
            raw_commit = self._run_local("cat-file", "commit", commit_sha, absent=True)
            tree_sha, parents = parse_commit_object(raw_commit)
            if expected_direct_parent is not None and parents != [
                validate_sha(expected_direct_parent)
            ]:
                raise source_changed()
            raw_tree = self._run_local("ls-tree", "-rlz", commit_sha, "--", absent=True)
            if commit_sha not in self._seen_commits:
                self._seen_commits.append(commit_sha)
                if len(self._seen_commits) > 4:
                    self._seen_commits.pop(0)
            return TreeSnapshot(tree_sha, parse_ls_tree_entries(raw_tree))

    def scan(self, sha: str) -> ManifestScan:
        commit_sha = validate_sha(sha)
        with self._mirror_lock():
            self._ensure_commit_locked(commit_sha, allow_partial=True)
            raw_tree = self._run_local("ls-tree", "-rlz", commit_sha, "--", absent=True)
            blobs = parse_ls_tree_blobs(raw_tree)
            ordered = sorted(
                blobs,
                key=lambda item: (0 if _is_priority_manifest(item.path) else 1, item.path),
            )
            prefetch_targets = [
                b
                for b in ordered
                if is_candidate(b.path)
                and b.path.rsplit("/", 1)[-1] not in NAME_ONLY_MANIFESTS
                and (b.size is None or b.size <= MAX_FILE_BYTES)
            ][:MAX_FILES]
            self._prefetch_blobs_locked(commit_sha, prefetch_targets)
            return scan_files(
                blobs,
                lambda b: self._read_blob_locked(b, fallback_commits=(commit_sha,)),
            )

    def jenkinsfile(self, sha: str, *, read: bool) -> JenkinsfileSnapshot:
        commit_sha = validate_sha(sha)
        with self._mirror_lock():
            self._ensure_commit_locked(commit_sha, allow_partial=True)
            raw_tree = self._run_local(
                "ls-tree", "-rlz", commit_sha, "--", "Jenkinsfile", absent=True
            )
            for blob in parse_ls_tree_blobs(raw_tree):
                if blob.path == "Jenkinsfile":
                    return JenkinsfileSnapshot(
                        True,
                        self._read_blob_locked(blob, fallback_commits=(commit_sha,))
                        if read
                        else None,
                    )
            return JenkinsfileSnapshot(False)

    def read_file(self, sha: str, relpath: str) -> bytes | None:
        commit_sha = validate_sha(sha)
        normalized = normalize_relpath(relpath)
        with self._mirror_lock():
            self._ensure_commit_locked(commit_sha, allow_partial=True)
            raw_tree = self._run_local(
                "ls-tree", "-rlz", commit_sha, "--", normalized, absent=True
            )
            for blob in parse_ls_tree_blobs(raw_tree):
                if blob.path == normalized:
                    content = self._read_blob_locked(
                        blob, fallback_commits=(commit_sha,)
                    )
                    if content is None:
                        raise ServiceError(
                            422,
                            "VALIDATION_ERROR",
                            f"Repository file '{normalized}' exceeds maximum allowed size",
                        )
                    return content
            return None
