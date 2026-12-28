from dataclasses import replace
import hashlib
from io import BytesIO
import socket

import httpx
import pytest
from app.adapters.git import RoutingGitProvider
from app.adapters.protocols import RepoRef
from app.core.config import Settings
from app.core.context import AccessContext, Principal
from app.models.base import new_id
from app.core.redaction import StreamingRedactor
from app.core.security_guards import validate_outbound_url, jail_path
from app.core.errors import ServiceError
from app.core.idempotency import IdempotencyService, Acceptance


def test_redaction():
    value = "0123456789abcdef"
    for sample in (
        value,
        "ghp_0123456789abcdef",
        "github_pat_abcdef",
        "sk-abcdef",
        "Bearer xyz123",
        "https://user:pass@host",
    ):
        for i in range(len(sample) + 1):
            r = StreamingRedactor([value])
            assert r.feed(sample[:i]) + r.feed(sample[i:]) + r.flush() == "********" + (
                "host" if sample.endswith("host") else ""
            )
    r = StreamingRedactor({"credential": value})
    assert r.feed(value[:8]) + r.feed(value[8:]) + r.flush() == "********"


def test_guards(tmp_path):
    for url in [
        "file:///tmp/file",
        "gopher://127.0.0.1",
        "http://169.254.169.254",
        "http://10.0.0.2",
        "http://127.0.0.1",
    ]:
        with pytest.raises(ValueError):
            validate_outbound_url(url)
    with pytest.raises(ValueError):
        validate_outbound_url("http://169.254.169.254", True)
    assert validate_outbound_url("http://127.0.0.1", True)
    for path in ("../a", "C:/escape", "NUL.txt", "/abs", "a/b:stream"):
        with pytest.raises(ValueError):
            jail_path(tmp_path, path)


def context(wid):
    return AccessContext(Principal(new_id(), wid), wid, "admin", new_id())


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.2", "::1", "10.0.0.1", "172.16.0.1", "192.168.0.1",
        "169.254.169.254", "224.0.0.1", "ff02::1", "0.0.0.0", "::",
        "::ffff:169.254.169.254",
    ],
)
def test_fakeip_opt_in_still_blocks_unsafe_addresses(monkeypatch, address):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(0, 0, 0, "", (address, 443))])
    with pytest.raises(ValueError, match="Disallowed destination"):
        validate_outbound_url("https://github.com", allow_benchmark_fakeip=True)


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("https://github.com", True),
        ("https://api.github.com", True),
        ("https://gitee.com", True),
        ("http://github.com", False),
        ("https://github.com.example.org", False),
        ("https://198.19.255.254", False),
    ],
)
def test_benchmark_fakeip_requires_https_git_host_and_opt_in(monkeypatch, url, allowed):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(0, 0, 0, "", ("198.19.255.254", 443))])
    with pytest.raises(ValueError, match="Disallowed destination"):
        validate_outbound_url(url)
    if allowed:
        assert validate_outbound_url(url, allow_benchmark_fakeip=True) == url
    else:
        with pytest.raises(ValueError, match="Disallowed destination"):
            validate_outbound_url(url, allow_benchmark_fakeip=True)


def test_git_fakeip_setting_and_pinned_tls_hostname(monkeypatch, platform):
    app, _, _ = platform
    ctx = context(app.state.bootstrap_workspace_id)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(0, 0, 0, "", ("198.18.0.12", 443))])
    repo = RepoRef("https://github.com/example/project", None)
    monkeypatch.setenv("ALLOW_BENCHMARK_FAKEIP_GIT_HOSTS", "false")
    assert not Settings().allow_benchmark_fakeip_git_hosts
    disabled = RoutingGitProvider((), app.state.secrets, lambda ctx, identifier: None)
    with pytest.raises(ServiceError):
        disabled.validate_repository(ctx, "github", repo)

    def handle(transport, request):
        assert request.url.scheme == "https"
        assert request.url.host == "198.18.0.12"
        assert request.headers["host"] == "api.github.com"
        assert request.extensions["sni_hostname"] == "api.github.com"
        return httpx.Response(200, json={"default_branch": "main"})

    monkeypatch.setenv("ALLOW_BENCHMARK_FAKEIP_GIT_HOSTS", "true")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    enabled = RoutingGitProvider((), app.state.secrets, lambda ctx, identifier: None)
    enabled.validate_repository(ctx, "github", repo)
    enabled.test_connection(ctx, repo)


def test_artifacts(platform):
    app, _, _ = platform
    store = app.state.artifacts
    ctx = context(app.state.bootstrap_workspace_id)
    data = b"test" * 20000
    digest = hashlib.sha256(data).hexdigest()
    ref = store.put(ctx, BytesIO(data), digest)
    with store.read(ctx, ref) as stream:
        assert stream.read() == data
    with pytest.raises(ValueError):
        store.put(ctx, BytesIO(b"bad"), digest)
    with pytest.raises(FileNotFoundError):
        store.read(replace(ctx, workspace_id=new_id()), ref)
    (store.root / ctx.workspace_id / digest).write_bytes(b"tampered")
    with pytest.raises(ValueError):
        store.read(ctx, ref)


def test_idempotency(platform):
    app, _, _ = platform
    ctx = context(app.state.bootstrap_workspace_id)
    result = Acceptance(new_id(), 202, {"accepted": True})

    def run(body, callback):
        with app.state.sessions.begin() as db:
            return IdempotencyService(db).execute(
                ctx, "POST /runs", "stable", "/runs", body, {}, callback
            )

    def unexpected():
        pytest.fail("Intent ran more than once")

    with pytest.raises(ValueError):

        def fail():
            raise ValueError()

        run({}, fail)
    assert run({"a": 1, "b": 2}, lambda: result) == result
    assert run({"b": 2, "a": 1}, unexpected) == result
    with pytest.raises(ServiceError) as e:
        run({"a": 2}, unexpected)
    assert (e.value.status, e.value.code) == (409, "CONFLICT")
