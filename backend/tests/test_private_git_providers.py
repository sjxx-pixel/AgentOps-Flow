"""Tests for self-hosted GitLab, Gitea/Forgejo, generic_git HTTPS/SSH, custom CA, webhooks, and remediation."""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shlex
import socket
import ssl
import subprocess
import threading
from typing import Any
from uuid import uuid4

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
from cryptography.x509.oid import NameOID
import httpx
import pytest
from pydantic import SecretBytes

from app.adapters.git import RoutingGitProvider
from app.adapters.git.files import MAX_FILE_BYTES
from app.adapters.git.generic import (
    GenericGitAuth,
    GenericGitRepository,
    build_ssh_argv,
    prepare_ca_bundle_file,
)
from app.adapters.git.remediation import RemediationGitAdapter
from app.adapters.git.remote import (
    PinnedGitTransport,
    build_ssl_context,
)
from app.adapters.protocols import PageRequest, RepoRef
from app.adapters.secrets import LocalEncryptedSecretAdapter
from app.core.context import AccessContext, Principal
from app.core.errors import ServiceError
from app.core.security_guards import GitNetworkPolicy

API = "/api/v1"
SOURCE = "app/main.py"
BEFORE = b"value = 1\n"
AFTER = b"value = 2\n"


def _patch_diff() -> str:
    return (
        f"diff --git a/{SOURCE} b/{SOURCE}\n"
        f"--- a/{SOURCE}\n"
        f"+++ b/{SOURCE}\n"
        "@@ -1,1 +1,1 @@\n"
        "-value = 1\n"
        "+value = 2\n"
    )


def _ctx(workspace_id: str = "ws-private-git") -> AccessContext:
    return AccessContext(
        Principal("u-admin", workspace_id), workspace_id, "admin", str(uuid4())
    )


def _git_cmd(
    repo: Path,
    *args: str,
    input_bytes: bytes | None = None,
    date: str | None = None,
) -> bytes:
    env = os.environ | {
        "GIT_AUTHOR_NAME": "Tests",
        "GIT_AUTHOR_EMAIL": "tests@localhost",
        "GIT_COMMITTER_NAME": "Tests",
        "GIT_COMMITTER_EMAIL": "tests@localhost",
    }
    if date is not None:
        env["GIT_AUTHOR_DATE"] = date
        env["GIT_COMMITTER_DATE"] = date
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "core.autocrlf=false", *args],
        shell=False,
        env=env,
        input=input_bytes,
        capture_output=True,
        check=True,
    ).stdout


def _generate_self_signed_ca_and_server_cert(
    dns_name: str,
) -> tuple[str, bytes, bytes]:
    """Generate a self-signed Root CA PEM and leaf cert+key PEM with SAN for dns_name."""
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "AOF Test Root CA")])
    now = datetime.now(timezone.utc)
    ca_pub = ca_key.public_key()
    ca_ski = x509.SubjectKeyIdentifier.from_public_key(ca_pub)
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_pub)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(ca_ski, critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ca_ski),
            critical=False,
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )

    srv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    srv_pub = srv_key.public_key()
    srv_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, dns_name)])
    srv_cert = (
        x509.CertificateBuilder()
        .subject_name(srv_name)
        .issuer_name(ca_name)
        .public_key(srv_pub)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(srv_pub), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ca_ski),
            critical=False,
        )
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(dns_name)]), critical=False
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=True,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )

    ca_pem = ca_cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
    srv_cert_pem = srv_cert.public_bytes(serialization.Encoding.PEM)
    srv_key_pem = srv_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    return ca_pem, srv_cert_pem, srv_key_pem


def _generate_ed25519_ssh_key_pem() -> str:
    key = ed25519.Ed25519PrivateKey.generate()
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.OpenSSH,
        serialization.NoEncryption(),
    ).decode("ascii")


def _find_git_http_backend() -> Path:
    exec_path = Path(
        subprocess.run(
            ["git", "--exec-path"],
            shell=False,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    )
    for name in ("git-http-backend.exe", "git-http-backend"):
        candidate = exec_path / name
        if candidate.is_file():
            return candidate
    pytest.skip("git-http-backend not available in this environment")


def _build_bare_http_repo(
    tmp_path: Path,
    name: str = "demo.git",
    *,
    allow_filter: bool = True,
    allow_any_sha1: bool = True,
) -> tuple[Path, str, str]:
    """Create a real bare Git repo with two commits (base -> head touching app/main.py)."""
    work = tmp_path / f"work-{name}"
    work.mkdir(parents=True)
    _git_cmd(work, "init", "-b", "main", "--quiet")
    (work / "app").mkdir()
    (work / "pyproject.toml").write_bytes(
        b'[project]\nname = "agent"\ndependencies = ["fastapi"]\n'
    )
    (work / "Jenkinsfile").write_bytes(b"pipeline { agent any }\n")
    (work / SOURCE).write_bytes(BEFORE)
    (work / "app" / "huge.py").write_bytes(b"#" + b"x" * MAX_FILE_BYTES)
    _git_cmd(work, "add", ".")
    _git_cmd(work, "commit", "-m", "base commit", "--quiet", date="2026-12-20T10:00:00Z")
    base_sha = _git_cmd(work, "rev-parse", "HEAD").decode().strip()

    (work / SOURCE).write_bytes(AFTER)
    _git_cmd(work, "add", SOURCE)
    _git_cmd(work, "commit", "-m", "fix value", "--quiet", date="2026-12-20T10:01:00Z")
    head_sha = _git_cmd(work, "rev-parse", "HEAD").decode().strip()
    _git_cmd(work, "branch", "feature/fix", head_sha)

    bare = tmp_path / "srv-root" / name
    bare.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", "--bare", "--quiet", str(work), str(bare)],
        shell=False,
        check=True,
    )
    _git_cmd(bare, "config", "http.receivepack", "false")
    _git_cmd(
        bare, "config", "uploadpack.allowFilter", "true" if allow_filter else "false"
    )
    _git_cmd(
        bare,
        "config",
        "uploadpack.allowAnySHA1InWant",
        "true" if allow_any_sha1 else "false",
    )
    _git_cmd(
        bare,
        "config",
        "uploadpack.allowReachableSHA1InWant",
        "true" if allow_any_sha1 else "false",
    )
    return bare.parent, base_sha, head_sha


class _GitHttpServer:
    """Real local HTTP server delegating to `git-http-backend` for GenericGitRepository tests."""

    def __init__(
        self,
        project_root: Path,
        *,
        expected_auth: str | None = None,
    ):
        self.project_root = project_root
        self.expected_auth = expected_auth
        self.seen_auth_headers: list[str | None] = []
        self.backend = _find_git_http_backend()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _handle_cgi(self) -> None:
                auth_header = self.headers.get("Authorization")
                outer.seen_auth_headers.append(auth_header)
                if outer.expected_auth and auth_header != outer.expected_auth:
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Basic realm="git"')
                    self.end_headers()
                    return
                path_info, _, query = self.path.partition("?")
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length > 0 else b""
                env = os.environ.copy()
                env.update(
                    {
                        "GIT_PROJECT_ROOT": str(outer.project_root),
                        "GIT_HTTP_EXPORT_ALL": "1",
                        "PATH_INFO": path_info,
                        "QUERY_STRING": query,
                        "REQUEST_METHOD": self.command,
                        "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                        "CONTENT_LENGTH": str(len(body)),
                        "REMOTE_ADDR": "127.0.0.1",
                    }
                )
                if "Git-Protocol" in self.headers:
                    env["HTTP_GIT_PROTOCOL"] = self.headers["Git-Protocol"]
                proc = subprocess.run(
                    [str(outer.backend)],
                    shell=False,
                    input=body,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=env,
                    timeout=20,
                    check=False,
                )
                raw = proc.stdout
                sep = b"\r\n\r\n" if b"\r\n\r\n" in raw else b"\n\n"
                head_raw, _, payload = raw.partition(sep)
                status = 200
                resp_headers: list[tuple[str, str]] = []
                for line in head_raw.decode("iso-8859-1").splitlines():
                    if ":" not in line:
                        continue
                    k, v = line.split(":", 1)
                    k, v = k.strip(), v.strip()
                    if k.lower() == "status":
                        status = int(v.split()[0])
                    else:
                        resp_headers.append((k, v))
                self.send_response(status)
                for k, v in resp_headers:
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self) -> None:
                self._handle_cgi()

            def do_POST(self) -> None:
                self._handle_cgi()

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _GitHttpServer:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def test_gitlab_subgroups_auth_variants_and_remediation_verify(tmp_path, monkeypatch):
    ctx = _ctx()
    secrets = LocalEncryptedSecretAdapter(b"k" * 32)
    cred_plain = "cred-gl-plain"
    cred_bearer = "cred-gl-bearer"
    sealed_map = {
        cred_plain: secrets.seal(ctx, cred_plain, SecretBytes(b"glpat-SecretToken001")),
        cred_bearer: secrets.seal(
            ctx, cred_bearer, SecretBytes(b"oauth2:glpat-OAuthToken002")
        ),
    }
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [(0, 0, 0, "", ("10.20.30.40", port))],
    )

    base_sha = "1" * 40
    head_sha = "2" * 40
    wrong_sha = "3" * 40
    blob_before = "a" * 40
    blob_after = "b" * 40
    blob_req = "c" * 40
    blob_jf = "d" * 40
    seen_headers: list[dict[str, str]] = []
    seen_raw_paths: list[str] = []
    extra_head_entries: list[dict[str, Any]] = []
    head_parents: list[str] = [base_sha]
    encoded_proj = "org%2Fplatform%2Fsub%2Fagent"

    def handle(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        raw_path = request.url.raw_path.decode("ascii")
        seen_raw_paths.append(raw_path)
        assert f"/api/v4/projects/{encoded_proj}" in raw_path
        suffix = raw_path.split(f"/api/v4/projects/{encoded_proj}", 1)[1].split("?", 1)[0]
        if suffix == "":
            return httpx.Response(200, json={"id": 42, "default_branch": "main"})
        if suffix == "/repository/branches":
            page = request.url.params.get("page", "1")
            if page == "1":
                return httpx.Response(
                    200,
                    json=[{"name": "main", "commit": {"id": head_sha}}],
                    headers={"X-Next-Page": "2"},
                )
            return httpx.Response(
                200,
                json=[{"name": "release/v1", "commit": {"id": base_sha}}],
                headers={"X-Next-Page": ""},
            )
        if suffix == "/repository/branches/main":
            return httpx.Response(200, json={"name": "main", "commit": {"id": head_sha}})
        if suffix == "/repository/branches/aof-remediation%2Ffix1":
            return httpx.Response(
                200, json={"name": "aof-remediation/fix1", "commit": {"id": head_sha}}
            )
        if suffix == "/repository/commits":
            assert request.url.params.get("ref_name") == head_sha
            return httpx.Response(
                200,
                json=[
                    {
                        "id": head_sha,
                        "title": "Fix agent",
                        "committed_date": "2026-12-20T10:00:00+00:00",
                    }
                ],
                headers={"X-Total": "17", "X-Next-Page": ""},
            )
        if suffix == f"/repository/commits/{base_sha}":
            return httpx.Response(200, json={"id": base_sha, "parent_ids": []})
        if suffix == f"/repository/commits/{head_sha}":
            return httpx.Response(
                200, json={"id": head_sha, "parent_ids": list(head_parents)}
            )
        if suffix == "/repository/tree":
            ref = request.url.params.get("ref")
            recursive = request.url.params.get("recursive") == "true"
            if not recursive:
                return httpx.Response(
                    200,
                    json=[
                        {
                            "id": blob_jf,
                            "type": "blob",
                            "path": "Jenkinsfile",
                            "mode": "100644",
                        }
                    ],
                    headers={"X-Next-Page": ""},
                )
            main_oid = blob_before if ref == base_sha else blob_after
            rows = [
                {
                    "id": main_oid,
                    "type": "blob",
                    "path": SOURCE,
                    "mode": "100644",
                },
                {
                    "id": blob_req,
                    "type": "blob",
                    "path": "requirements.txt",
                    "mode": "100644",
                },
                {
                    "id": "e" * 40,
                    "type": "blob",
                    "path": "app/symlink.py",
                    "mode": "120000",
                },
            ]
            if ref == head_sha:
                rows.extend(extra_head_entries)
            return httpx.Response(200, json=rows, headers={"X-Next-Page": ""})
        if suffix.startswith("/repository/blobs/"):
            oid = suffix.rsplit("/", 1)[1]
            data = {
                blob_before: BEFORE,
                blob_after: AFTER,
                blob_req: b"fastapi\n",
                blob_jf: b"pipeline { agent any }\n",
            }[oid]
            return httpx.Response(
                200,
                json={
                    "sha": oid,
                    "size": len(data),
                    "encoding": "base64",
                    "content": base64.b64encode(data).decode(),
                },
            )
        raise AssertionError(f"Unexpected GitLab request: {raw_path}")

    # 1. Unlisted internal host fails closed with 422 HOST_NOT_ALLOWED.
    blocked_provider = RoutingGitProvider(
        (),
        secrets,
        lambda c, cid: sealed_map.get(cid),
        policy_lookup=lambda c: GitNetworkPolicy(allowed_hosts=()),
        transport=httpx.MockTransport(handle),
    )
    repo_plain = RepoRef(
        "https://gitlab.corp.internal:8443/org/platform/sub/agent.git",
        cred_plain,
        provider="gitlab",
    )
    with pytest.raises(ServiceError) as exc:
        blocked_provider.validate_repository(ctx, "gitlab", repo_plain)
    assert exc.value.status == 422 and exc.value.code == "HOST_NOT_ALLOWED"

    # 2. Allowlisted host:port succeeds with PRIVATE-TOKEN and Bearer variants.
    policy = GitNetworkPolicy(allowed_hosts=("gitlab.corp.internal:8443",))
    provider = RoutingGitProvider(
        (),
        secrets,
        lambda c, cid: sealed_map.get(cid),
        policy_lookup=lambda c: policy,
        transport=httpx.MockTransport(handle),
    )
    provider.validate_repository(ctx, "gitlab", repo_plain)
    assert provider.test_connection(ctx, repo_plain).connected is True
    assert seen_headers[-1].get("private-token") == "glpat-SecretToken001"
    assert "authorization" not in seen_headers[-1]

    repo_bearer = RepoRef(repo_plain.url, cred_bearer, provider="gitlab")
    assert provider.test_connection(ctx, repo_bearer).connected is True
    assert seen_headers[-1].get("authorization") == "Bearer glpat-OAuthToken002"
    assert "private-token" not in seen_headers[-1]

    branches = provider.branches(ctx, repo_plain, PageRequest(1, 10))
    assert [b.name for b in branches.items] == ["main", "release/v1"]
    commits = provider.commits(ctx, repo_plain, "main", PageRequest(1, 10))
    assert commits.total == 17 and commits.items[0].sha == head_sha
    scan = provider.scan_manifests(ctx, repo_plain, head_sha)
    assert [f.path for f in scan.files] == [SOURCE, "requirements.txt"]
    jf = provider.inspect_jenkinsfile(ctx, repo_plain, head_sha, read=True)
    assert jf.exists and jf.content == b"pipeline { agent any }\n"
    assert provider.read_file(ctx, repo_plain, head_sha, SOURCE) == AFTER

    # 3. Remediation verify_remote_candidate works on GitLab and rejects bad parents / extra edits.
    rem = RemediationGitAdapter(provider, tmp_path / "rem")
    verified = rem.verify_remote_candidate(
        ctx,
        repo_plain,
        base_commit_sha=base_sha,
        branch_name="aof-remediation/fix1",
        commit_sha=head_sha,
        patch_unified_diff=_patch_diff(),
    )
    assert verified.commit_sha == head_sha and len(verified.tree_sha) == 64

    head_parents[:] = [wrong_sha]
    with pytest.raises(ServiceError) as bad_parent:
        rem.verify_remote_candidate(
            ctx,
            repo_plain,
            base_commit_sha=base_sha,
            branch_name="aof-remediation/fix1",
            commit_sha=head_sha,
            patch_unified_diff=_patch_diff(),
        )
    assert bad_parent.value.code == "SOURCE_CHANGED"

    head_parents[:] = [base_sha]
    extra_head_entries.append(
        {"id": "f" * 40, "type": "blob", "path": "tests/extra.py", "mode": "100644"}
    )
    with pytest.raises(ServiceError) as extra_edit:
        rem.verify_remote_candidate(
            ctx,
            repo_plain,
            base_commit_sha=base_sha,
            branch_name="aof-remediation/fix1",
            commit_sha=head_sha,
            patch_unified_diff=_patch_diff(),
        )
    assert extra_edit.value.code == "SOURCE_CHANGED"


def test_gitea_subpath_dialect_and_remediation_verify(tmp_path, monkeypatch):
    ctx = _ctx()
    secrets = LocalEncryptedSecretAdapter(b"g" * 32)
    cred_id = "cred-gitea"
    sealed = secrets.seal(ctx, cred_id, SecretBytes(b"gitea-api-token-999"))
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [(0, 0, 0, "", ("192.168.50.10", port))],
    )

    base_sha = "1" * 40
    head_sha = "2" * 40
    tree_base = "3" * 40
    tree_head = "4" * 40
    blob_before = "a" * 40
    blob_after = "b" * 40
    seen_params: list[dict[str, str]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == "token gitea-api-token-999"
        path = request.url.path
        assert path.startswith("/gitea/api/v1/repos/team/demo")
        suffix = path.removeprefix("/gitea/api/v1/repos/team/demo")
        seen_params.append(dict(request.url.params))
        if suffix == "":
            return httpx.Response(200, json={"name": "demo", "default_branch": "main"})
        if suffix == "/branches":
            assert "limit" in request.url.params and "per_page" not in request.url.params
            return httpx.Response(
                200, json=[{"name": "main", "commit": {"id": head_sha}}]
            )
        if suffix in {"/branches/main", "/branches/fix"}:
            return httpx.Response(
                200, json={"name": "main", "commit": {"id": head_sha}}
            )
        if suffix == "/commits":
            assert "limit" in request.url.params and "per_page" not in request.url.params
            return httpx.Response(
                200,
                json=[
                    {
                        "sha": head_sha,
                        "commit": {
                            "message": "gitea fix\n\nbody",
                            "committer": {"date": "2026-12-20T12:00:00Z"},
                        },
                    }
                ],
                headers={"X-Total-Count": "23"},
            )
        if suffix == f"/git/commits/{base_sha}":
            return httpx.Response(
                200,
                json={"sha": base_sha, "tree": {"sha": tree_base}, "parents": []},
            )
        if suffix == f"/git/commits/{head_sha}":
            return httpx.Response(
                200,
                json={
                    "sha": head_sha,
                    "tree": {"sha": tree_head},
                    "parents": [{"sha": base_sha}],
                },
            )
        if suffix in {f"/git/trees/{base_sha}", f"/git/trees/{tree_base}"}:
            return httpx.Response(
                200,
                json={
                    "sha": tree_base,
                    "tree": [
                        {
                            "path": SOURCE,
                            "mode": "100644",
                            "type": "blob",
                            "sha": blob_before,
                            "size": len(BEFORE),
                        }
                    ],
                },
            )
        if suffix in {f"/git/trees/{head_sha}", f"/git/trees/{tree_head}"}:
            return httpx.Response(
                200,
                json={
                    "sha": tree_head,
                    "tree": [
                        {
                            "path": SOURCE,
                            "mode": "100644",
                            "type": "blob",
                            "sha": blob_after,
                            "size": len(AFTER),
                        }
                    ],
                },
            )
        if suffix == f"/git/blobs/{blob_before}":
            return httpx.Response(
                200,
                json={
                    "encoding": "base64",
                    "size": len(BEFORE),
                    "content": base64.b64encode(BEFORE).decode(),
                },
            )
        if suffix == f"/git/blobs/{blob_after}":
            return httpx.Response(
                200,
                json={
                    "encoding": "base64",
                    "size": len(AFTER),
                    "content": base64.b64encode(AFTER).decode(),
                },
            )
        raise AssertionError(f"Unexpected Gitea request: {path}")

    policy = GitNetworkPolicy(
        allowed_hosts=("git.corp.internal",),
        allow_insecure_http_hosts=("git.corp.internal",),
    )
    provider = RoutingGitProvider(
        (),
        secrets,
        lambda c, cid: sealed if cid == cred_id else None,
        policy_lookup=lambda c: policy,
        transport=httpx.MockTransport(handle),
    )
    repo = RepoRef(
        "http://git.corp.internal/gitea/team/demo.git", cred_id, provider="gitea"
    )
    provider.validate_repository(ctx, "gitea", repo)
    assert provider.test_connection(ctx, repo).connected is True
    assert provider.branches(ctx, repo, PageRequest(1, 10)).items[0].head_sha == head_sha
    commits = provider.commits(ctx, repo, "main", PageRequest(1, 10))
    assert commits.total == 23 and commits.items[0].subject == "gitea fix"
    assert provider.read_file(ctx, repo, head_sha, SOURCE) == AFTER

    rem = RemediationGitAdapter(provider, tmp_path / "gitea-rem")
    verified = rem.verify_remote_candidate(
        ctx,
        repo,
        base_commit_sha=base_sha,
        branch_name="fix",
        commit_sha=head_sha,
        patch_unified_diff=_patch_diff(),
    )
    assert verified.tree_sha == tree_head and verified.commit_sha == head_sha


def test_custom_ca_ssl_context_with_pinned_git_transport_live_tls(tmp_path):
    """Real loopback TLS server proving PinnedGitTransport verifies SNI+cert against custom CA."""
    dns_name = "gitlab.corp.internal"
    ca_pem, srv_cert_pem, srv_key_pem = _generate_self_signed_ca_and_server_cert(
        dns_name
    )
    cert_file = tmp_path / "srv.crt"
    key_file = tmp_path / "srv.key"
    cert_file.write_bytes(srv_cert_pem)
    key_file.write_bytes(srv_key_pem)

    class JsonHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            body = json.dumps({"ok": True, "host": self.headers.get("Host")}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), JsonHandler)
    tls_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls_ctx.load_cert_chain(certfile=str(cert_file), keyfile=str(key_file))
    server.socket = tls_ctx.wrap_socket(server.socket, server_side=True)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"https://{dns_name}:{port}/api/v4/projects/org%2Frepo"
        # Default system CA MUST reject the self-signed internal CA (never verify=False!).
        with httpx.Client(
            transport=PinnedGitTransport("127.0.0.1", verify=True),
            trust_env=False,
            timeout=5,
        ) as untrusted:
            with pytest.raises(httpx.ConnectError):
                untrusted.get(url)

        # Custom CA SSLContext verifies cert + SAN hostname while connecting to pinned IP!
        custom_ssl = build_ssl_context(ca_pem)
        assert isinstance(custom_ssl, ssl.SSLContext)
        with httpx.Client(
            transport=PinnedGitTransport("127.0.0.1", verify=custom_ssl),
            trust_env=False,
            timeout=5,
        ) as trusted:
            resp = trusted.get(url)
            assert resp.status_code == 200
            assert resp.json() == {"ok": True, "host": f"{dns_name}:{port}"}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize(
    ("allow_filter", "allow_any_sha1"),
    [(True, True), (False, False)],
    ids=["partial-clone-blob-none", "fallback-non-filtered"],
)
def test_generic_git_real_http_backend_and_remediation(
    tmp_path, monkeypatch, allow_filter: bool, allow_any_sha1: bool
):
    """Real git CLI against local git-http-backend proving ls-remote, bare mirror, partial clone + fallback, auth, hardened flags, and remediation."""
    srv_root, base_sha, head_sha = _build_bare_http_repo(
        tmp_path,
        allow_filter=allow_filter,
        allow_any_sha1=allow_any_sha1,
    )
    expected_basic = "Basic " + base64.b64encode(b"alice:pat-secret-42").decode("ascii")
    recorded_runs: list[tuple[list[str], dict[str, str], bool]] = []
    real_run = subprocess.run

    def spy_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd and cmd[0] == "git":
            recorded_runs.append(
                (list(cmd), dict(kwargs.get("env") or {}), bool(kwargs.get("shell", False)))
            )
        return real_run(cmd, *args, **kwargs)

    # Inject poisoned host env vars to prove GenericGitRepository scrubs them.
    monkeypatch.setenv("GIT_EXTERNAL_DIFF", "evil-diff")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/evil.sock")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9999")

    with _GitHttpServer(srv_root, expected_auth=expected_basic) as server:
        url = f"http://127.0.0.1:{server.port}/demo.git"
        ctx = _ctx()
        secrets = LocalEncryptedSecretAdapter(b"z" * 32)
        cred_id = "cred-basic"
        sealed = secrets.seal(ctx, cred_id, SecretBytes(b"alice:pat-secret-42"))
        provider = RoutingGitProvider(
            (),
            secrets,
            lambda c, cid: sealed if cid == cred_id else None,
            mirrors_dir=tmp_path / "mirrors",
            ca_bundles_dir=tmp_path / "ca-bundles",
        )
        # Bypass SSRF loopback block ONLY in this local-server test.
        monkeypatch.setattr(provider, "_resolve_for_provider", lambda u, p, pol: "127.0.0.1")
        monkeypatch.setattr("app.adapters.git.generic.subprocess.run", spy_run)

        repo = RepoRef(url, cred_id, provider="generic_git")
        assert provider.test_connection(ctx, repo).connected is True
        branches = provider.branches(ctx, repo, PageRequest(1, 10))
        assert [b.name for b in branches.items] == ["feature/fix", "main"]
        assert provider.branch_head(ctx, repo, "main") == head_sha

        commits = provider.commits(ctx, repo, "main", PageRequest(1, 10))
        assert [c.sha for c in commits.items] == [head_sha, base_sha]

        scan = provider.scan_manifests(ctx, repo, head_sha)
        assert scan.truncated is True  # huge.py exceeds MAX_FILE_BYTES
        paths = [f.path for f in scan.files]
        assert SOURCE in paths and "pyproject.toml" in paths and "app/huge.py" not in paths

        jf = provider.inspect_jenkinsfile(ctx, repo, head_sha, read=True)
        assert jf.exists and jf.content == b"pipeline { agent any }\n"
        assert provider.read_file(ctx, repo, head_sha, SOURCE) == AFTER

        # Verify RemediationGitAdapter.verify_remote_candidate works for generic_git!
        rem = RemediationGitAdapter(provider, tmp_path / "rem-generic")
        verified = rem.verify_remote_candidate(
            ctx,
            repo,
            base_commit_sha=base_sha,
            branch_name="feature/fix",
            commit_sha=head_sha,
            patch_unified_diff=_patch_diff(),
        )
        assert verified.commit_sha == head_sha

        # Verify hardened CLI flags, scrubbed env, zero secret leakage in argv or .git/config.
        remote_calls = [
            (cmd, env, shell)
            for cmd, env, shell in recorded_runs
            if "ls-remote" in cmd or "fetch" in cmd
        ]
        assert remote_calls
        for cmd, env, shell in remote_calls:
            assert shell is False
            assert "pat-secret-42" not in " ".join(cmd)
            assert env.get("GIT_CONFIG_NOSYSTEM") == "1"
            assert env.get("GIT_CONFIG_GLOBAL") == os.devnull
            assert env.get("GIT_ATTR_NOSYSTEM") == "1"
            assert env.get("GIT_TERMINAL_PROMPT") == "0"
            assert env.get("GIT_NO_REPLACE_OBJECTS") == "1"
            assert env.get("GIT_ALLOW_PROTOCOL") == "http"
            assert "GIT_EXTERNAL_DIFF" not in env
            assert "SSH_AUTH_SOCK" not in env
            assert "HTTP_PROXY" not in env
            for required_cfg in (
                "core.hooksPath=",
                "protocol.ext.allow=never",
                "protocol.file.allow=never",
                "http.followRedirects=false",
                "transfer.fsckObjects=true",
                "fetch.fsckObjects=true",
                "submodule.recurse=false",
                "core.symlinks=false",
            ):
                assert required_cfg in cmd
        assert expected_basic in server.seen_auth_headers


def test_generic_git_rejects_option_injection_and_disallowed_protocols(tmp_path):
    ctx = _ctx()
    secrets = LocalEncryptedSecretAdapter(b"r" * 32)
    provider = RoutingGitProvider(
        (),
        secrets,
        lambda c, cid: None,
        policy_lookup=lambda c: GitNetworkPolicy(allowed_hosts=("git.corp.internal",)),
        mirrors_dir=tmp_path / "mirrors",
        ca_bundles_dir=tmp_path / "ca",
    )
    bad_urls = [
        "--upload-pack=sh -c id",
        "file:///etc/passwd",
        "ext::sh -c id",
        "git://git.corp.internal/org/repo.git",
        "https://user:pass@git.corp.internal/org/repo.git",
        "https://git.corp.internal/org/repo.git?x=1",
        "https://git.corp.internal/org/../secret.git",
    ]
    for bad in bad_urls:
        with pytest.raises(ServiceError) as exc:
            provider.validate_repository(ctx, "generic_git", RepoRef(bad, None, provider="generic_git"))
        assert exc.value.status == 422

    # Direct GenericGitRepository rejects file:// or leading '-' URLs too.
    with pytest.raises(ServiceError):
        GenericGitRepository(
            "file:///tmp/repo",
            pinned_ip="10.0.0.5",
            workspace_id="ws-1",
            mirrors_dir=tmp_path / "m",
            ca_bundles_dir=tmp_path / "c",
        )


def test_generic_git_ssh_normalization_ip_pinning_and_fail_closed(tmp_path, monkeypatch):
    ctx = _ctx()
    secrets = LocalEncryptedSecretAdapter(b"s" * 32)
    ssh_cred_id = "cred-git-ssh"
    ssh_pem = _generate_ed25519_ssh_key_pem()
    sealed_ssh = secrets.seal(ctx, ssh_cred_id, SecretBytes(ssh_pem.encode("utf-8")))
    known_hosts = (
        "git.corp.internal ssh-ed25519 "
        "AAAAC3NzaC1lZDI1NTE5AAAAITestHostKeyFingerprint1234567890"
    )
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [(0, 0, 0, "", ("10.1.2.3", port))],
    )

    scp_repo = RepoRef(
        "git@git.corp.internal:team/private-agent.git",
        ssh_cred_id,
        provider="generic_git",
    )
    # 1. Fail closed when ssh_known_hosts is missing.
    no_kh_provider = RoutingGitProvider(
        (),
        secrets,
        lambda c, cid: sealed_ssh if cid == ssh_cred_id else None,
        policy_lookup=lambda c: GitNetworkPolicy(allowed_hosts=("git.corp.internal",)),
        mirrors_dir=tmp_path / "mirrors",
        ca_bundles_dir=tmp_path / "ca",
    )
    with pytest.raises(ServiceError) as exc_kh:
        no_kh_provider.validate_repository(ctx, "generic_git", scp_repo)
    assert exc_kh.value.status == 422 and "ssh_known_hosts" in str(exc_kh.value)

    # 2. Fail closed when git_ssh credential is missing.
    kh_provider = RoutingGitProvider(
        (),
        secrets,
        lambda c, cid: sealed_ssh if cid == ssh_cred_id else None,
        policy_lookup=lambda c: GitNetworkPolicy(
            allowed_hosts=("git.corp.internal",),
            ssh_known_hosts=known_hosts,
        ),
        mirrors_dir=tmp_path / "mirrors",
        ca_bundles_dir=tmp_path / "ca",
    )
    with pytest.raises(ServiceError) as exc_cred:
        kh_provider.validate_repository(
            ctx,
            "generic_git",
            RepoRef(scp_repo.url, None, provider="generic_git"),
        )
    assert exc_cred.value.status == 422 and "git_ssh" in str(exc_cred.value)

    # 3. SCP normalizes to canonical ssh:// URL in checkout_url().
    assert (
        kh_provider.checkout_url(scp_repo, local=False)
        == "ssh://git@git.corp.internal/team/private-agent.git"
    )
    kh_provider.validate_repository(ctx, "generic_git", scp_repo)

    # 4. Verify exact SSH IP pinning argv and temp key directory cleanup.
    captured: list[tuple[list[str], dict[str, str], Path]] = []

    def fake_run(cmd, *args, **kwargs):
        env = kwargs["env"]
        ssh_tokens = shlex.split(env["GIT_SSH_COMMAND"])
        key_idx = ssh_tokens.index("-i") + 1
        key_path = Path(ssh_tokens[key_idx])
        assert key_path.is_file()
        captured.append((list(cmd), dict(env), key_path.parent))
        return subprocess.CompletedProcess(
            cmd, 0, stdout=(("a" * 40) + "\trefs/heads/main\n").encode(), stderr=b""
        )

    monkeypatch.setattr("app.adapters.git.generic.subprocess.run", fake_run)
    status = kh_provider.test_connection(ctx, scp_repo)
    assert status.connected is True
    assert len(captured) == 1
    cmd, env, key_dir = captured[0]
    assert not key_dir.exists()  # Ephemeral SSH key dir wiped immediately in finally
    assert env["GIT_ALLOW_PROTOCOL"] == "ssh"
    assert "ssh://git@git.corp.internal/team/private-agent.git" in cmd
    ssh_tokens = shlex.split(env["GIT_SSH_COMMAND"])
    assert ssh_tokens[0] == "ssh"
    for opt in (
        "BatchMode=yes",
        "StrictHostKeyChecking=yes",
        "GlobalKnownHostsFile=none",
        "IdentitiesOnly=yes",
        "HostName=10.1.2.3",
        "HostKeyAlias=git.corp.internal",
        "ProxyCommand=none",
        "PermitLocalCommand=no",
        "ForwardAgent=no",
        "ForwardX11=no",
        "ClearAllForwardings=yes",
    ):
        assert opt in ssh_tokens

    # Direct build_ssh_argv rejects option-like host or IP.
    with pytest.raises(ServiceError):
        build_ssh_argv(
            key_path=tmp_path / "k",
            known_hosts_path=tmp_path / "kh",
            host="-oProxyCommand=evil",
            pinned_ip="10.1.2.3",
        )


def test_generic_git_ca_bundle_and_mirror_quotas(tmp_path, monkeypatch):
    ca_pem, _, _ = _generate_self_signed_ca_and_server_cert("git.corp.internal")
    ca_dir = tmp_path / "ca-bundles"
    bundle_path = prepare_ca_bundle_file(ca_dir, ca_pem)
    assert bundle_path.is_file()
    assert ca_pem.strip() in bundle_path.read_text(encoding="utf-8")
    # Second call reuses the exact cached bundle file.
    assert prepare_ca_bundle_file(ca_dir, ca_pem) == bundle_path

    # Quota + LRU workspace eviction test on real local HTTP git server.
    srv_root, _, head_sha = _build_bare_http_repo(tmp_path, "quota.git")
    mirrors = tmp_path / "mirrors"
    ws_dir = mirrors / "ws-quota"
    old_sibling = ws_dir / ("0" * 64)
    old_sibling.mkdir(parents=True)
    (old_sibling / "blob.bin").write_bytes(b"x" * 20_000)
    (old_sibling / ".aof_last_used").write_bytes(b"")
    os.utime(old_sibling / ".aof_last_used", (1000, 1000))

    with _GitHttpServer(srv_root) as server:
        url = f"http://127.0.0.1:{server.port}/quota.git"
        # Tight repo cap triggers cleanup + 503 ResponseTooLarge.
        too_small = GenericGitRepository(
            url,
            pinned_ip="127.0.0.1",
            workspace_id="ws-quota",
            mirrors_dir=mirrors,
            ca_bundles_dir=ca_dir,
            auth=GenericGitAuth(),
            max_repo_bytes=1024,
            max_workspace_bytes=100_000,
        )
        with pytest.raises(ServiceError) as exc:
            too_small.commits("main", PageRequest(1, 10))
        assert exc.value.status == 503 and exc.value.code == "DEPENDENCY_UNAVAILABLE"
        assert not too_small._mirror_dir.exists()

        # Generous repo cap + tight workspace cap evicts the stale sibling mirror!
        evicting = GenericGitRepository(
            url,
            pinned_ip="127.0.0.1",
            workspace_id="ws-quota",
            mirrors_dir=mirrors,
            ca_bundles_dir=ca_dir,
            auth=GenericGitAuth(),
            max_repo_bytes=10 * 1024 * 1024,
            max_workspace_bytes=15_000,
        )
        commits = evicting.commits("main", PageRequest(1, 10))
        assert commits.items[0].sha == head_sha
        assert not old_sibling.exists()


def test_gitlab_f18_and_gitea_hmac_webhooks_end_to_end(authenticated, monkeypatch):
    """End-to-end FastAPI webhook routes for GitLab (X-Gitlab-Token + F18 live branch_head) and Gitea (HMAC-SHA256)."""
    app, client, headers = authenticated
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [(0, 0, 0, "", ("10.30.40.50", port))],
    )

    # Configure workspace Git allowlist for self-hosted GitLab & Gitea.
    put_git = client.put(
        f"{API}/settings/git",
        headers=headers,
        json={"allowed_hosts": ["gitlab.corp.internal", "gitea.corp.internal"]},
    )
    assert put_git.status_code == 200, put_git.text

    hook_secret = "PrivateGitWebhookSecret_2026!"
    hook_cred = client.post(
        f"{API}/credentials",
        headers=headers,
        json={"name": "wh-secret", "kind": "webhook", "secret": hook_secret},
    ).json()
    gl_cred = client.post(
        f"{API}/credentials",
        headers=headers,
        json={"name": "gl-pat", "kind": "gitlab", "secret": "glpat-WebhookTestToken"},
    ).json()
    gt_cred = client.post(
        f"{API}/credentials",
        headers=headers,
        json={"name": "gt-pat", "kind": "gitea", "secret": "gitea-webhook-token"},
    ).json()

    live_head = "a" * 40
    forged_sha = "b" * 40
    mr_head = "c" * 40
    current_head = [live_head]

    def mock_git(request: httpx.Request) -> httpx.Response:
        raw_path = request.url.raw_path.decode("ascii").split("?", 1)[0]
        if "/api/v4/projects/" in raw_path:
            if raw_path.endswith("/repository/branches/main"):
                return httpx.Response(
                    200, json={"name": "main", "commit": {"id": current_head[0]}}
                )
            if "/repository/commits/" in raw_path:
                sha = raw_path.rsplit("/", 1)[1]
                return httpx.Response(200, json={"id": sha, "parent_ids": []})
            if raw_path.endswith("/repository/tree"):
                return httpx.Response(200, json=[], headers={"X-Next-Page": ""})
        if "/api/v1/repos/" in raw_path:
            if raw_path.endswith("/branches/main"):
                return httpx.Response(
                    200, json={"name": "main", "commit": {"id": current_head[0]}}
                )
            if "/git/commits/" in raw_path:
                sha = raw_path.rsplit("/", 1)[1]
                return httpx.Response(
                    200, json={"sha": sha, "tree": {"sha": sha}, "parents": []}
                )
            if "/git/trees/" in raw_path:
                sha = raw_path.rsplit("/", 1)[1]
                return httpx.Response(
                    200, json={"sha": sha, "tree": [], "truncated": False}
                )
        return httpx.Response(200, json={"default_branch": "main"})

    app.state.git.transport = httpx.MockTransport(mock_git)

    # Create GitLab project + blueprint + webhook config.
    gl_proj = client.post(
        f"{API}/projects",
        headers=headers,
        json={
            "slug": "self-hosted-gitlab",
            "name": "Self Hosted GitLab",
            "provider": "gitlab",
            "repository_url": "https://gitlab.corp.internal/org/sub/agent.git",
            "default_branch": "main",
            "credential_id": gl_cred["id"],
        },
    )
    assert gl_proj.status_code == 201, gl_proj.text
    gl_pid = gl_proj.json()["id"]
    gl_bp = client.post(
        f"{API}/projects/{gl_pid}/pipeline-blueprints",
        headers=headers,
        json={
            "expected_revision": 0,
            "existing_jenkinsfile_mode": "GENERATED",
            "branch": "main",
            "stages": [{"key": "checkout", "enabled": True, "parameters": {}}],
        },
    )
    assert gl_bp.status_code == 201, gl_bp.text
    assert (
        client.patch(
            f"{API}/projects/{gl_pid}",
            headers=headers,
            json={
                "version_no": gl_proj.json()["version_no"],
                "webhook_credential_id": hook_cred["id"],
                "webhook_branch_filter": "main",
                "webhook_blueprint_id": gl_bp.json()["id"],
            },
        ).status_code
        == 200
    )

    # 1. GitLab invalid token -> 401.
    gl_push = json.dumps({"ref": "refs/heads/main", "after": live_head}).encode()
    assert (
        client.post(
            f"{API}/webhooks/gitlab/{gl_pid}",
            content=gl_push,
            headers={"X-Gitlab-Event": "Push Hook", "X-Gitlab-Token": "wrong"},
        ).status_code
        == 401
    )

    # 2. GitLab F18: forged commit SHA != live branch_head -> 422!
    gl_forged = json.dumps({"ref": "refs/heads/main", "after": forged_sha}).encode()
    res_f18 = client.post(
        f"{API}/webhooks/gitlab/{gl_pid}",
        content=gl_forged,
        headers={
            "X-Gitlab-Event": "Push Hook",
            "X-Gitlab-Token": hook_secret,
            "X-Gitlab-Event-UUID": "gl-ev-forged-1",
        },
    )
    assert res_f18.status_code == 422

    # 3. GitLab valid Push Hook matching live branch_head -> 202 + replay + F17 conflict on mutation!
    res_ok = client.post(
        f"{API}/webhooks/gitlab/{gl_pid}",
        content=gl_push,
        headers={
            "X-Gitlab-Event": "Push Hook",
            "X-Gitlab-Token": hook_secret,
            "X-Gitlab-Event-UUID": "gl-ev-1",
        },
    )
    assert res_ok.status_code == 202 and res_ok.json()["triggered"] is True
    run_id = res_ok.json()["run_id"]

    res_replay = client.post(
        f"{API}/webhooks/gitlab/{gl_pid}",
        content=gl_push,
        headers={
            "X-Gitlab-Event": "Push Hook",
            "X-Gitlab-Token": hook_secret,
            "X-Gitlab-Event-UUID": "gl-ev-1",
        },
    )
    assert (
        res_replay.status_code == 202
        and res_replay.json()["run_id"] == run_id
        and res_replay.json()["replayed"] is True
    )
    res_mutated = client.post(
        f"{API}/webhooks/gitlab/{gl_pid}",
        content=gl_forged,
        headers={
            "X-Gitlab-Event": "Push Hook",
            "X-Gitlab-Token": hook_secret,
            "X-Gitlab-Event-UUID": "gl-ev-1",
        },
    )
    assert res_mutated.status_code == 409

    # 4. GitLab merged Merge Request Hook (matching live branch_head) -> 202; unmerged -> ignored.
    current_head[0] = mr_head
    gl_mr_open = json.dumps(
        {
            "object_kind": "merge_request",
            "object_attributes": {
                "action": "open",
                "state": "opened",
                "target_branch": "main",
                "last_commit": {"id": mr_head},
            },
        }
    ).encode()
    res_unmerged = client.post(
        f"{API}/webhooks/gitlab/{gl_pid}",
        content=gl_mr_open,
        headers={
            "X-Gitlab-Event": "Merge Request Hook",
            "X-Gitlab-Token": hook_secret,
            "X-Gitlab-Event-UUID": "gl-mr-open",
        },
    )
    assert res_unmerged.status_code == 200 and res_unmerged.json()["triggered"] is False

    gl_mr_merged = json.dumps(
        {
            "object_kind": "merge_request",
            "object_attributes": {
                "action": "merge",
                "state": "merged",
                "target_branch": "main",
                "merge_commit_sha": mr_head,
            },
        }
    ).encode()
    res_mr = client.post(
        f"{API}/webhooks/gitlab/{gl_pid}",
        content=gl_mr_merged,
        headers={
            "X-Gitlab-Event": "Merge Request Hook",
            "X-Gitlab-Token": hook_secret,
            "X-Gitlab-Event-UUID": "gl-mr-merged-1",
        },
    )
    assert res_mr.status_code == 202 and res_mr.json()["run"]["commit_sha"] == mr_head

    # Create Gitea project + blueprint + webhook config.
    gt_proj = client.post(
        f"{API}/projects",
        headers=headers,
        json={
            "slug": "self-hosted-gitea",
            "name": "Self Hosted Gitea",
            "provider": "gitea",
            "repository_url": "https://gitea.corp.internal/org/agent.git",
            "default_branch": "main",
            "credential_id": gt_cred["id"],
        },
    )
    assert gt_proj.status_code == 201, gt_proj.text
    gt_pid = gt_proj.json()["id"]
    gt_bp = client.post(
        f"{API}/projects/{gt_pid}/pipeline-blueprints",
        headers=headers,
        json={
            "expected_revision": 0,
            "existing_jenkinsfile_mode": "GENERATED",
            "branch": "main",
            "stages": [{"key": "checkout", "enabled": True, "parameters": {}}],
        },
    )
    assert gt_bp.status_code == 201, gt_bp.text
    assert (
        client.patch(
            f"{API}/projects/{gt_pid}",
            headers=headers,
            json={
                "version_no": gt_proj.json()["version_no"],
                "webhook_credential_id": hook_cred["id"],
                "webhook_branch_filter": "main",
                "webhook_blueprint_id": gt_bp.json()["id"],
            },
        ).status_code
        == 200
    )

    # 5. Gitea X-Gitea-Signature HMAC-SHA256 verification + push + merged PR + ping.
    gt_push = json.dumps({"ref": "refs/heads/main", "after": live_head}).encode()
    gt_sig = hmac.new(hook_secret.encode(), gt_push, hashlib.sha256).hexdigest()
    assert (
        client.post(
            f"{API}/webhooks/gitea/{gt_pid}",
            content=gt_push,
            headers={
                "X-Gitea-Event": "push",
                "X-Gitea-Delivery": "gt-1",
                "X-Gitea-Signature": "0" * 64,
            },
        ).status_code
        == 401
    )
    gt_ok = client.post(
        f"{API}/webhooks/gitea/{gt_pid}",
        content=gt_push,
        headers={
            "X-Gitea-Event": "push",
            "X-Gitea-Delivery": "gt-1",
            "X-Gitea-Signature": gt_sig,
        },
    )
    assert gt_ok.status_code == 202 and gt_ok.json()["triggered"] is True

    gt_pr = json.dumps(
        {
            "action": "closed",
            "pull_request": {
                "merged": True,
                "merged_commit_id": mr_head,
                "base": {"ref": "main"},
            },
        }
    ).encode()
    gt_hub_sig = (
        "sha256=" + hmac.new(hook_secret.encode(), gt_pr, hashlib.sha256).hexdigest()
    )
    gt_pr_ok = client.post(
        f"{API}/webhooks/gitea/{gt_pid}",
        content=gt_pr,
        headers={
            "X-Gitea-Event": "pull_request",
            "X-Gitea-Delivery": "gt-pr-1",
            "X-Hub-Signature-256": gt_hub_sig,
        },
    )
    assert (
        gt_pr_ok.status_code == 202
        and gt_pr_ok.json()["run"]["commit_sha"] == mr_head
    )

    gt_ping = json.dumps({"zen": "ok"}).encode()
    gt_ping_sig = hmac.new(hook_secret.encode(), gt_ping, hashlib.sha256).hexdigest()
    ping_res = client.post(
        f"{API}/webhooks/gitea/{gt_pid}",
        content=gt_ping,
        headers={
            "X-Gitea-Event": "ping",
            "X-Gitea-Delivery": "gt-ping-1",
            "X-Gitea-Signature": gt_ping_sig,
        },
    )
    assert ping_res.status_code == 200 and ping_res.json()["reason"] == "pong"
