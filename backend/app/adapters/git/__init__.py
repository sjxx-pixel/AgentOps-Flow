from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
import re
from typing import Protocol
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidTag
import httpx

from app.adapters.protocols import (
    Branch,
    Commit,
    ConnectionStatus,
    GitProvider,
    Page,
    PageRequest,
    RepoRef,
    SealedSecret,
    SecretProvider,
    SourceFile,
)
from app.core.context import AccessContext
from app.core.config import Settings
from app.core.security_guards import resolve_endpoint

from .files import JenkinsfileSnapshot, ManifestScan, invalid_repository, unavailable
from .local import LocalGitRepository
from .remote import PinnedGitTransport, RemoteGitRepository

ProviderConfig = tuple[str, str, str]
PROVIDERS: dict[str, ProviderConfig] = {
    "github": ("github.com", "https://api.github.com", "Bearer"),
    "gitee": ("gitee.com", "https://gitee.com/api/v5", "token"),
}
REPOSITORY_PATH = re.compile(r"/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)")
CredentialLookup = Callable[[AccessContext, str], SealedSecret | None]


class ProjectGitProvider(GitProvider, Protocol):
    def validate_repository(self, provider: str, repo: RepoRef) -> None: ...
    def branch_head(self, ctx: AccessContext, repo: RepoRef, branch: str) -> str: ...
    def scan_manifests(
        self, ctx: AccessContext, repo: RepoRef, sha: str
    ) -> ManifestScan: ...
    def inspect_jenkinsfile(
        self, ctx: AccessContext, repo: RepoRef, sha: str, *, read: bool
    ) -> JenkinsfileSnapshot: ...
    def read_file(
        self, ctx: AccessContext, repo: RepoRef, sha: str, relpath: str
    ) -> bytes | None: ...
    def checkout_url(self, repo: RepoRef, *, local: bool) -> str: ...


class RoutingGitProvider:
    def __init__(
        self,
        roots: tuple[Path, ...],
        secrets: SecretProvider,
        lookup: CredentialLookup,
        *,
        transport: httpx.BaseTransport | None = None,
    ):
        self.roots = roots
        self.secrets = secrets
        self.lookup = lookup
        self.transport = transport
        self.allow_benchmark_fakeip = Settings().allow_benchmark_fakeip_git_hosts

    @staticmethod
    def _remote_parts(provider: str, url: str) -> tuple[str, str]:
        config = PROVIDERS.get(provider)
        match = REPOSITORY_PATH.fullmatch(urlsplit(url).path)
        if not config or not match:
            raise invalid_repository()
        owner, repository = match.groups()
        repository = repository.removesuffix(".git")
        if owner in {".", ".."} or repository in {"", ".", ".."}:
            raise invalid_repository()
        # Require the canonical authority and path, with no credentials, query or fragment.
        host, base, scheme = config
        if url not in {
            f"https://{host}/{owner}/{repository}",
            f"https://{host}/{owner}/{repository}.git",
        }:
            raise invalid_repository()
        return f"{base}/repos/{owner}/{repository}", scheme

    def validate_repository(self, provider: str, repo: RepoRef) -> None:
        if provider == "local":
            if repo.credential_id is not None:
                raise invalid_repository()
            LocalGitRepository.resolve(repo.url, self.roots)
            return
        try:
            self._remote_parts(provider, repo.url)
        except ValueError:
            raise invalid_repository() from None
        self._resolve_destination(repo.url)

    def _resolve_destination(self, url: str) -> str:
        try:
            return resolve_endpoint(
                url, allow_benchmark_fakeip=self.allow_benchmark_fakeip
            )
        except ValueError as exc:
            if str(exc) == "Unresolvable endpoint":
                raise unavailable() from None
            raise invalid_repository() from None

    def _headers(
        self, ctx: AccessContext, repo: RepoRef, scheme: str
    ) -> dict[str, str]:
        headers = {"Accept": "application/json", "User-Agent": "AgentOpsFlow/0.1"}
        if repo.credential_id is not None:
            sealed = self.lookup(ctx, repo.credential_id)
            if sealed is None:
                raise invalid_repository()
            try:
                token = (
                    self.secrets.open(ctx, repo.credential_id, sealed)
                    .get_secret_value()
                    .decode("ascii")
                )
            except (InvalidTag, ValueError):
                raise invalid_repository() from None
            if not token or any(not 33 <= ord(char) <= 126 for char in token):
                raise invalid_repository()
            api_token = token.partition(":")[2] if ":" in token else token
            if not api_token:
                raise invalid_repository()
            headers["Authorization"] = f"{scheme} {api_token}"
        return headers

    @contextmanager
    def _repository(
        self, ctx: AccessContext, repo: RepoRef
    ) -> Iterator[LocalGitRepository | RemoteGitRepository]:
        try:
            host = urlsplit(repo.url).hostname
        except ValueError:
            raise invalid_repository() from None
        for provider, (allowed_host, _, _) in PROVIDERS.items():
            if host == allowed_host:
                endpoint, scheme = self._remote_parts(provider, repo.url)
                self._resolve_destination(repo.url)
                address = self._resolve_destination(endpoint)
                transport = self.transport or PinnedGitTransport(address)
                with httpx.Client(
                    transport=transport,
                    trust_env=False,
                    follow_redirects=False,
                    timeout=10,
                ) as client:
                    yield RemoteGitRepository(
                        client, endpoint, self._headers(ctx, repo, scheme)
                    )
                return
        if repo.credential_id is not None:
            raise invalid_repository()
        yield LocalGitRepository(LocalGitRepository.resolve(repo.url, self.roots))

    def test_connection(self, ctx: AccessContext, repo: RepoRef) -> ConnectionStatus:
        with self._repository(ctx, repo) as repository:
            return repository.test_connection()

    def branches(
        self, ctx: AccessContext, repo: RepoRef, page: PageRequest
    ) -> Page[Branch]:
        with self._repository(ctx, repo) as repository:
            return repository.branches(page)

    def commits(
        self, ctx: AccessContext, repo: RepoRef, branch: str, page: PageRequest
    ) -> Page[Commit]:
        with self._repository(ctx, repo) as repository:
            return repository.commits(branch, page)

    def branch_head(self, ctx: AccessContext, repo: RepoRef, branch: str) -> str:
        with self._repository(ctx, repo) as repository:
            return repository.branch_head(branch)

    def manifests(
        self, ctx: AccessContext, repo: RepoRef, sha: str
    ) -> tuple[SourceFile, ...]:
        return self.scan_manifests(ctx, repo, sha).files

    def scan_manifests(
        self, ctx: AccessContext, repo: RepoRef, sha: str
    ) -> ManifestScan:
        with self._repository(ctx, repo) as repository:
            return repository.scan(sha)

    def inspect_jenkinsfile(
        self, ctx: AccessContext, repo: RepoRef, sha: str, *, read: bool
    ) -> JenkinsfileSnapshot:
        with self._repository(ctx, repo) as repository:
            return repository.jenkinsfile(sha, read=read)

    def read_file(
        self, ctx: AccessContext, repo: RepoRef, sha: str, relpath: str
    ) -> bytes | None:
        with self._repository(ctx, repo) as repository:
            return repository.read_file(sha, relpath)

    def checkout_url(self, repo: RepoRef, *, local: bool) -> str:
        if local:
            demo_root = Path(".local/demo-repos").resolve()
            path = LocalGitRepository.resolve(repo.url, self.roots)
            if path.is_relative_to(demo_root):
                return "/mnt/demo-repos/" + path.relative_to(demo_root).as_posix()
        return repo.url
