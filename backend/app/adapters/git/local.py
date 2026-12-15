from datetime import datetime
import os
from pathlib import Path
import subprocess
from urllib.parse import urlsplit
from urllib.request import url2pathname

from app.adapters.protocols import Branch, Commit, ConnectionStatus, Page, PageRequest
from app.core.errors import missing

from .files import (
    Blob,
    JenkinsfileSnapshot,
    ManifestScan,
    invalid_repository,
    paginate,
    scan_files,
    unavailable,
    validate_sha,
    MAX_FILE_BYTES,
)


class LocalGitRepository:
    def __init__(self, path: Path):
        self.path = path
        self.git_dir = path / ".git" if (path / ".git").exists() else path
        try:
            if (
                self.git_dir.resolve() != self.git_dir
                or not self.git_dir.is_dir()
                or not (self.git_dir / "HEAD").is_file()
                or not (self.git_dir / "objects").is_dir()
                or any(
                    not (self.git_dir / name).resolve().is_relative_to(self.git_dir)
                    for name in (
                        "HEAD",
                        "config",
                        "objects",
                        "objects/info",
                        "objects/pack",
                        "refs",
                        "packed-refs",
                    )
                )
                or (self.git_dir / "commondir").exists()
                or (self.git_dir / "objects" / "info" / "alternates").exists()
            ):
                raise invalid_repository()
        except (OSError, RuntimeError, ValueError):
            raise invalid_repository() from None

    @staticmethod
    def resolve(url: str, roots: tuple[Path, ...]) -> Path:
        try:
            if not url or any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
                raise ValueError
            if url.startswith("file:"):
                parsed = urlsplit(url)
                if (
                    parsed.netloc
                    or parsed.query
                    or parsed.fragment
                    or not url.startswith("file:///")
                ):
                    raise ValueError
                url = url2pathname(parsed.path)
            if (
                "://" in url
                or url.startswith(("//", "\\\\"))
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in url)
                or ":" in url[2:]
                or (":" in url and url[1:2] != ":")
            ):
                raise ValueError
            path = Path(url).resolve()
            if not any(path.is_relative_to(root.resolve()) for root in roots):
                raise ValueError
            return path
        except (OSError, RuntimeError, ValueError):
            raise invalid_repository() from None

    def _git(self, *args: str, absent: bool = False) -> bytes:
        # Inherit no Git environment that could redirect object or repository access.
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.upper().startswith("GIT_")
        }
        env.update(
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_NO_LAZY_FETCH="1",
            GIT_NO_REPLACE_OBJECTS="1",
            GIT_OPTIONAL_LOCKS="0",
            GIT_TERMINAL_PROMPT="0",
            GIT_ALLOW_PROTOCOL="",
        )
        try:
            result = subprocess.run(
                [
                    "git",
                    "-C",
                    str(self.path),
                    "-c",
                    "core.fsmonitor=false",
                    "-c",
                    f"safe.directory={self.path.as_posix()}",
                    f"--git-dir={self.git_dir}",
                    *args,
                ],
                shell=False,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise unavailable() from None
        if result.returncode:
            raise missing() if absent else invalid_repository()
        return result.stdout

    def test_connection(self) -> ConnectionStatus:
        self._git("for-each-ref", "--count=1", "refs/heads/")
        return ConnectionStatus(True)

    def branches(self, page: PageRequest) -> Page[Branch]:
        rows = self._git(
            "for-each-ref",
            "--sort=refname",
            "--format=%(refname:strip=2)%00%(objectname)",
            "refs/heads/",
        )
        branches = [
            Branch(*line.split("\0", 1))
            for line in rows.decode(errors="replace").split("\n")
            if line
        ]
        return paginate(branches, page)

    def branch_head(self, branch: str) -> str:
        return (
            self._git(
                "show-ref",
                "--verify",
                "--hash",
                "--",
                f"refs/heads/{branch}",
                absent=True,
            )
            .decode()
            .strip()
        )

    def commits(self, branch: str, page: PageRequest) -> Page[Commit]:
        head = self.branch_head(branch)
        rows = self._git(
            "log", "--no-show-signature", "-z", "--format=%H%x00%cI%x00%s", head, "--"
        )
        fields = rows.decode(errors="replace").split("\0")
        commits = [
            Commit(sha, subject, datetime.fromisoformat(date))
            for sha, date, subject in zip(
                fields[0::3], fields[1::3], fields[2::3], strict=False
            )
        ]
        commits.sort(key=lambda item: (-item.time.timestamp(), item.sha))
        return paginate(commits, page)

    def _tree(self, sha: str, *path: str) -> list[Blob]:
        commit = validate_sha(sha)
        if self._git("cat-file", "-t", commit, absent=True).strip() != b"commit":
            raise missing()
        result = self._git("ls-tree", "-rlz", commit, "--", *path, absent=True)
        blobs = []
        for entry in result.split(b"\0"):
            if not entry:
                continue
            header, filename = entry.split(b"\t", 1)
            mode, kind, oid, size = header.split()
            if mode in {b"100644", b"100755"} and kind == b"blob":
                blobs.append(
                    Blob(filename.decode(errors="replace"), oid.decode(), int(size))
                )
        return blobs

    def _read(self, blob: Blob) -> bytes | None:
        if blob.size is None or blob.size > MAX_FILE_BYTES:
            return None
        return self._git("cat-file", "blob", blob.oid)

    def scan(self, sha: str) -> ManifestScan:
        return scan_files(self._tree(sha), self._read)

    def jenkinsfile(self, sha: str, *, read: bool) -> JenkinsfileSnapshot:
        for blob in self._tree(sha, "Jenkinsfile"):
            if blob.path == "Jenkinsfile":
                return JenkinsfileSnapshot(True, self._read(blob) if read else None)
        return JenkinsfileSnapshot(False)

    def read_file(self, sha: str, relpath: str) -> bytes | None:
        normalized = relpath
        while normalized.startswith("./"):
            normalized = normalized[2:]
        normalized = normalized.lstrip("/")
        for blob in self._tree(sha, normalized):
            if blob.path == normalized:
                content = self._read(blob)
                if content is None:
                    from app.core.errors import ServiceError

                    raise ServiceError(
                        422,
                        "VALIDATION_ERROR",
                        f"Repository file '{normalized}' exceeds maximum allowed size",
                    )
                return content
        return None
