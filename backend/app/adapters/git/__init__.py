from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
import re
from typing import Protocol
from urllib.parse import quote, urlsplit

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
from app.core.config import Settings
from app.core.context import AccessContext
from app.core.errors import ServiceError
from app.core.security_guards import (
    HOST_NOT_ALLOWED,
    UNRESOLVABLE_ENDPOINT,
    GitEndpointError,
    GitNetworkPolicy,
    normalize_git_url,
    resolve_git_endpoint,
    validate_git_ssh_private_key,
)

from .files import (
    GitRepository,
    JenkinsfileSnapshot,
    ManifestScan,
    host_not_allowed,
    invalid_repository,
    unavailable,
)
from .generic import GenericGitAuth, GenericGitRepository
from .local import LocalGitRepository
from .remote import (
    GitLabGitRepository,
    PinnedGitTransport,
    RemoteGitRepository,
    build_ssl_context,
)

ProviderConfig = tuple[str, str, str]
PROVIDERS: dict[str, ProviderConfig] = {
    "github": ("github.com", "https://api.github.com", "Bearer"),
    "gitee": ("gitee.com", "https://gitee.com/api/v5", "token"),
}
REPOSITORY_PATH = re.compile(r"/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)")
_PATH_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
CredentialLookup = Callable[[AccessContext, str], SealedSecret | None]
PolicyLookup = Callable[[AccessContext], GitNetworkPolicy]


class ProjectGitProvider(GitProvider, Protocol):
    def validate_repository(
        self, ctx: AccessContext, provider: str, repo: RepoRef
    ) -> None: ...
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
        policy_lookup: PolicyLookup | None = None,
        transport: httpx.BaseTransport | None = None,
        mirrors_dir: Path | None = None,
        ca_bundles_dir: Path | None = None,
    ):
        settings = Settings()
        self.roots = roots
        self.secrets = secrets
        self.lookup = lookup
        self.policy_lookup = policy_lookup
        self.transport = transport
        self.allow_benchmark_fakeip = settings.allow_benchmark_fakeip_git_hosts
        self.allow_private_networks = settings.git_allow_private_networks
        self.extra_ca_bundle_path = settings.aof_extra_ca_bundle_path
        self.mirrors_dir = mirrors_dir or settings.git_mirrors_dir
        self.ca_bundles_dir = ca_bundles_dir or settings.git_ca_bundles_dir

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

    @staticmethod
    def _self_hosted_segments(url: str) -> tuple[str, str, str, list[str]]:
        try:
            canonical = normalize_git_url(url)
        except GitEndpointError:
            raise invalid_repository() from None
        parsed = urlsplit(canonical)
        if parsed.scheme not in {"https", "http"}:
            raise invalid_repository()
        segments = parsed.path.lstrip("/").split("/")
        if len(segments) < 2 or any(
            seg in {"", ".", ".."} or _PATH_SEGMENT_RE.fullmatch(seg) is None
            for seg in segments
        ):
            raise invalid_repository()
        repo_name = segments[-1].removesuffix(".git")
        if repo_name in {"", ".", ".."}:
            raise invalid_repository()
        return canonical, parsed.scheme, parsed.netloc, [*segments[:-1], repo_name]

    @classmethod
    def _gitea_parts(cls, url: str) -> tuple[str, str]:
        canonical, scheme, netloc, parts = cls._self_hosted_segments(url)
        owner, repo_name = parts[-2], parts[-1]
        prefix_parts = parts[:-2]
        prefix = ("/" + "/".join(prefix_parts)) if prefix_parts else ""
        return canonical, f"{scheme}://{netloc}{prefix}/api/v1/repos/{owner}/{repo_name}"

    @classmethod
    def _gitlab_parts(cls, url: str) -> tuple[str, str]:
        canonical, scheme, netloc, parts = cls._self_hosted_segments(url)
        encoded = quote("/".join(parts), safe="")
        return canonical, f"{scheme}://{netloc}/api/v4/projects/{encoded}"

    def _policy(self, ctx: AccessContext) -> GitNetworkPolicy:
        if self.policy_lookup is not None:
            return self.policy_lookup(ctx)
        ca_pem: str | None = None
        if self.extra_ca_bundle_path and self.extra_ca_bundle_path.is_file():
            try:
                ca_pem = self.extra_ca_bundle_path.read_text(encoding="utf-8")
            except OSError:
                ca_pem = None
        return GitNetworkPolicy(
            allow_private_networks=self.allow_private_networks,
            ca_bundle_pem=ca_pem,
        )

    def _effective_provider(self, repo: RepoRef) -> str:
        if repo.provider is not None:
            return repo.provider
        try:
            host = urlsplit(repo.url).hostname
        except ValueError:
            raise invalid_repository() from None
        for provider, (allowed_host, _, _) in PROVIDERS.items():
            if host == allowed_host:
                return provider
        return "local"

    def _resolve_destination(
        self, url: str, policy: GitNetworkPolicy | None = None
    ) -> str:
        try:
            return resolve_git_endpoint(
                url,
                policy=policy,
                allow_benchmark_fakeip=self.allow_benchmark_fakeip,
            )
        except GitEndpointError as exc:
            if exc.code == UNRESOLVABLE_ENDPOINT:
                raise unavailable() from None
            if exc.code == HOST_NOT_ALLOWED:
                raise host_not_allowed(str(exc)) from None
            raise invalid_repository() from None
        except ValueError as exc:
            if str(exc) == "Unresolvable endpoint":
                raise unavailable() from None
            raise invalid_repository() from None

    def _resolve_for_provider(
        self, url: str, provider: str, policy: GitNetworkPolicy
    ) -> str:
        # Preserve single-arg _resolve_destination calls for legacy unit-test monkeypatches
        # when no workspace policy_lookup is wired and the target is public GitHub/Gitee.
        if self.policy_lookup is None and provider in PROVIDERS:
            return self._resolve_destination(url)
        return self._resolve_destination(url, policy)

    def validate_repository(
        self, ctx: AccessContext, provider: str, repo: RepoRef
    ) -> None:
        if provider == "local":
            if repo.credential_id is not None:
                raise invalid_repository()
            LocalGitRepository.resolve(repo.url, self.roots)
            return
        policy = self._policy(ctx)
        if provider in PROVIDERS:
            try:
                self._remote_parts(provider, repo.url)
            except ValueError:
                raise invalid_repository() from None
            self._resolve_for_provider(repo.url, provider, policy)
            return
        if provider == "gitea":
            canonical, _ = self._gitea_parts(repo.url)
            self._resolve_for_provider(canonical, provider, policy)
            return
        if provider == "gitlab":
            canonical, _ = self._gitlab_parts(repo.url)
            self._resolve_for_provider(canonical, provider, policy)
            return
        if provider == "generic_git":
            try:
                canonical = normalize_git_url(repo.url)
            except GitEndpointError:
                raise invalid_repository() from None
            parsed = urlsplit(canonical)
            if parsed.scheme == "ssh":
                if not policy.ssh_known_hosts or not policy.ssh_known_hosts.strip():
                    raise ServiceError(
                        422,
                        "VALIDATION_ERROR",
                        "SSH Git repositories require workspace ssh_known_hosts",
                    )
                if repo.credential_id is None:
                    raise ServiceError(
                        422,
                        "VALIDATION_ERROR",
                        "SSH Git repositories require a git_ssh credential",
                    )
            self._resolve_for_provider(canonical, provider, policy)
            return
        raise invalid_repository()

    def _open_secret_bytes(self, ctx: AccessContext, credential_id: str) -> bytes:
        sealed = self.lookup(ctx, credential_id)
        if sealed is None:
            raise invalid_repository()
        try:
            return self.secrets.open(ctx, credential_id, sealed).get_secret_value()
        except (InvalidTag, ValueError):
            raise invalid_repository() from None

    def _open_ascii_token(self, ctx: AccessContext, credential_id: str) -> str:
        try:
            token = self._open_secret_bytes(ctx, credential_id).decode("ascii")
        except UnicodeDecodeError:
            raise invalid_repository() from None
        if not token or any(not 33 <= ord(char) <= 126 for char in token):
            raise invalid_repository()
        return token

    def _headers(
        self, ctx: AccessContext, repo: RepoRef, scheme: str
    ) -> dict[str, str]:
        headers = {"Accept": "application/json", "User-Agent": "AgentOpsFlow/0.1"}
        if repo.credential_id is not None:
            token = self._open_ascii_token(ctx, repo.credential_id)
            api_token = token.partition(":")[2] if ":" in token else token
            if not api_token:
                raise invalid_repository()
            headers["Authorization"] = f"{scheme} {api_token}"
        return headers

    def _gitlab_headers(self, ctx: AccessContext, repo: RepoRef) -> dict[str, str]:
        headers = {"Accept": "application/json", "User-Agent": "AgentOpsFlow/0.1"}
        if repo.credential_id is not None:
            token = self._open_ascii_token(ctx, repo.credential_id)
            if ":" in token:
                prefix, _, secret_part = token.partition(":")
                if not secret_part:
                    raise invalid_repository()
                if prefix.lower() in {"bearer", "oauth2"}:
                    headers["Authorization"] = f"Bearer {secret_part}"
                else:
                    headers["PRIVATE-TOKEN"] = secret_part
            else:
                headers["PRIVATE-TOKEN"] = token
        return headers

    def _generic_auth(
        self, ctx: AccessContext, repo: RepoRef, scheme: str
    ) -> GenericGitAuth:
        if scheme == "ssh":
            if repo.credential_id is None:
                raise ServiceError(
                    422,
                    "VALIDATION_ERROR",
                    "SSH Git repositories require a git_ssh credential",
                )
            try:
                raw_key = self._open_secret_bytes(ctx, repo.credential_id).decode(
                    "utf-8"
                )
                validated = validate_git_ssh_private_key(raw_key)
            except (UnicodeDecodeError, ValueError):
                raise invalid_repository() from None
            return GenericGitAuth(mode="SSH_KEY", secret=validated)
        if repo.credential_id is None:
            return GenericGitAuth(mode="NONE")
        token = self._open_ascii_token(ctx, repo.credential_id)
        if ":" in token:
            username, _, secret_part = token.partition(":")
            if not username or not secret_part:
                raise invalid_repository()
            return GenericGitAuth(
                mode="HTTP_BASIC", username=username, secret=secret_part
            )
        return GenericGitAuth(mode="HTTP_BASIC", username="git", secret=token)

    def _build_http_transport(
        self, address: str, policy: GitNetworkPolicy
    ) -> httpx.BaseTransport:
        if self.transport is not None:
            return self.transport
        verify = build_ssl_context(policy.ca_bundle_pem)
        return PinnedGitTransport(address, verify=verify)

    @contextmanager
    def _http_client(
        self, address: str, policy: GitNetworkPolicy
    ) -> Iterator[httpx.Client]:
        transport = self._build_http_transport(address, policy)
        with httpx.Client(
            transport=transport,
            trust_env=False,
            follow_redirects=False,
            timeout=10,
        ) as client:
            yield client

    @contextmanager
    def _repository(
        self, ctx: AccessContext, repo: RepoRef
    ) -> Iterator[GitRepository]:
        provider = self._effective_provider(repo)
        if provider == "local":
            if repo.credential_id is not None:
                raise invalid_repository()
            yield LocalGitRepository(LocalGitRepository.resolve(repo.url, self.roots))
            return

        policy = self._policy(ctx)
        if provider in PROVIDERS:
            endpoint, scheme = self._remote_parts(provider, repo.url)
            self._resolve_for_provider(repo.url, provider, policy)
            address = self._resolve_for_provider(endpoint, provider, policy)
            with self._http_client(address, policy) as client:
                yield RemoteGitRepository(
                    client, endpoint, self._headers(ctx, repo, scheme)
                )
            return

        if provider == "gitea":
            canonical, endpoint = self._gitea_parts(repo.url)
            address = self._resolve_for_provider(canonical, provider, policy)
            with self._http_client(address, policy) as client:
                yield RemoteGitRepository(
                    client,
                    endpoint,
                    self._headers(ctx, repo, "token"),
                    dialect="gitea",
                )
            return

        if provider == "gitlab":
            canonical, endpoint = self._gitlab_parts(repo.url)
            address = self._resolve_for_provider(canonical, provider, policy)
            with self._http_client(address, policy) as client:
                yield GitLabGitRepository(
                    client, endpoint, self._gitlab_headers(ctx, repo)
                )
            return

        if provider == "generic_git":
            try:
                canonical = normalize_git_url(repo.url)
            except GitEndpointError:
                raise invalid_repository() from None
            scheme = urlsplit(canonical).scheme
            address = self._resolve_for_provider(canonical, provider, policy)
            auth = self._generic_auth(ctx, repo, scheme)
            yield GenericGitRepository(
                canonical,
                pinned_ip=address,
                workspace_id=ctx.workspace_id,
                mirrors_dir=self.mirrors_dir,
                ca_bundles_dir=self.ca_bundles_dir,
                auth=auth,
                ca_bundle_pem=policy.ca_bundle_pem,
                ssh_known_hosts=policy.ssh_known_hosts,
            )
            return

        raise invalid_repository()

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
        try:
            return normalize_git_url(repo.url)
        except GitEndpointError:
            raise invalid_repository() from None
