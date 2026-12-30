"""Alembic 0020 SQLite+PG migration, SSRF/GitNetworkPolicy, GitSettings API, and schema tests."""

from __future__ import annotations

from base64 import b64encode
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
from pathlib import Path
import socket
from uuid import uuid4

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    BestAvailableEncryption,
    Encoding,
    NoEncryption,
    PrivateFormat,
)
from cryptography.x509.oid import NameOID
from pydantic import ValidationError
import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.adapters.protocols import GitCheckoutBinding, RepoRef
from app.core.config import Settings, SnapshotLimits
from app.core.context import AccessContext, Principal
from app.core.db import create_db_engine
from app.core.errors import ServiceError
from app.core.redaction import MASK, Redactor
from app.core.security_guards import (
    DENIED_PRIVATE_PORTS,
    HOST_NOT_ALLOWED,
    INVALID_ENDPOINT,
    GitEndpointError,
    GitNetworkPolicy,
    normalize_git_url,
    resolve_git_endpoint,
    validate_ca_bundle_pem,
    validate_git_allowlist_entry,
    validate_git_ssh_private_key,
    validate_ssh_known_hosts,
)
from app.domains.workspaces.governance import (
    GIT_HTTP_CREDENTIAL_KINDS,
    GIT_SSH_CREDENTIAL_KINDS,
    Governance,
    load_git_network_policy,
    redactor_for,
)
from app.models import AuditEntry, Base
from app.schemas.blueprints import BlueprintInput, BlueprintPreview
from app.schemas.governance import GitSettings
from app.schemas.local_workspace import (
    CompanionSnapshotChunkAckView,
    CompanionSnapshotCompleteRequest,
    CompanionSnapshotCompleteResponse,
)
from app.schemas.projects import (
    CaptureLocalSnapshotRequest,
    CaptureLocalSnapshotResponse,
    DetectStack,
    ProjectAttachGit,
    ProjectCreate,
    SourceSnapshotView,
)
from app.schemas.runs import RunView, TriggerRun
from test_migration_0003_eval_cache_remediation import INI, seed_0001

API = "/api/v1"


def _generate_self_signed_cert_pem(cn: str = "gitlab.corp.internal") -> str:
    key = Ed25519PrivateKey.generate()
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=30))
        .add_extension(
            x509.BasicConstraints(ca=True, path_length=None), critical=True
        )
        .sign(key, algorithm=None)
    )
    return cert.public_bytes(Encoding.PEM).decode("ascii")


def _generate_openssh_private_key(*, encrypted: bool = False) -> str:
    key = Ed25519PrivateKey.generate()
    enc = BestAvailableEncryption(b"passphrase") if encrypted else NoEncryption()
    return key.private_bytes(Encoding.PEM, PrivateFormat.OpenSSH, enc).decode("ascii")


def _sample_known_hosts_line(host: str = "gitlab.corp.internal") -> str:
    fake_blob = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00 " + b"\x42" * 32
    return f"{host} ssh-ed25519 {b64encode(fake_blob).decode('ascii')}"


def test_migration_0020_populated_sqlite_round_trip_and_pg_ddl(tmp_path: Path):
    url = f"sqlite:///{tmp_path}/populated_v20.db"
    cfg = Config(str(INI))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0001")
    engine = create_db_engine(url)
    try:
        with engine.begin() as conn:
            seed_0001(conn)
        command.upgrade(cfg, "0019")

        # Upgrade 0019 -> 0020 on populated database
        command.upgrade(cfg, "0020")
        with engine.connect() as conn:
            insp = sa.inspect(conn)
            assert MigrationContext.configure(conn).get_current_revision() == "0020"
            tables = set(insp.get_table_names())
            assert {"source_snapshots", "source_snapshot_grants"}.issubset(tables)
            ws_cols = {c["name"] for c in insp.get_columns("workspaces")}
            assert "git_settings_json" in ws_cols
            pr_cols = {c["name"] for c in insp.get_columns("pipeline_runs")}
            assert "source_snapshot_id" in pr_cols
            assert conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall() == []

        # Populate new 0020 tables, constraints, and columns
        now = datetime.now(timezone.utc).isoformat()
        exp = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        with engine.begin() as conn:
            conn.execute(
                sa.text("UPDATE workspaces SET git_settings_json = :gs WHERE id = 'ws'"),
                {"gs": json.dumps({"allowed_hosts": ["gitlab.corp.internal"]})},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO projects (id, created_at, workspace_id, version_no, slug, name, status, "
                    "provider, repository_url, default_branch, stack_overrides_json) "
                    "VALUES ('proj-gl', :now, 'ws', 1, 'proj-gl', 'GitLab Proj', 'ACTIVE', "
                    "'gitlab', 'https://gitlab.corp.internal/org/repo', 'main', '{}')"
                ),
                {"now": now},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO source_snapshots (id, created_at, workspace_id, project_id, artifact_id, "
                    "origin, content_sha256, size_bytes, file_count, label, metadata_json) "
                    "VALUES ('snap-1', :now, 'ws', 'project', NULL, 'ARCHIVE_UPLOAD', :sha, 1024, 5, 'v1', '{}')"
                ),
                {"now": now, "sha": "a" * 64},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO source_snapshot_grants (id, created_at, workspace_id, project_id, snapshot_id, "
                    "target_kind, target_id, token_sha256, status, fetch_count, max_fetches, expires_at) "
                    "VALUES ('grant-1', :now, 'ws', 'project', 'snap-1', 'PIPELINE_RUN', 'run', :tok, 'ISSUED', 0, 5, :exp)"
                ),
                {"now": now, "tok": "b" * 64, "exp": exp},
            )
            conn.execute(
                sa.text("UPDATE pipeline_runs SET source_snapshot_id = 'snap-1' WHERE id = 'run'")
            )
            conn.execute(
                sa.text(
                    "INSERT INTO development_hosts (id, created_at, workspace_id, version_no, name, os_family, status) "
                    "VALUES ('host-1', :now, 'ws', 1, 'devbox', 'LINUX', 'ONLINE')"
                ),
                {"now": now},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO development_host_commands (id, created_at, workspace_id, version_no, host_id, "
                    "command_type, target_type, target_id, client_run_token, payload_json, status, expires_at) "
                    "VALUES ('cmd-snap', :now, 'ws', 1, 'host-1', 'SNAPSHOT', 'AUTHORIZED_ROOT', 'root-1', "
                    "'tok-1', '{}', 'PENDING', :exp)"
                ),
                {"now": now, "exp": exp},
            )

        # Downgrade guards refuse while SNAPSHOT command or gitlab project exists
        with pytest.raises(RuntimeError, match="SNAPSHOT"):
            command.downgrade(cfg, "0019")
        with engine.begin() as conn:
            conn.execute(sa.text("DELETE FROM development_host_commands WHERE id = 'cmd-snap'"))
        with pytest.raises(RuntimeError, match="gitlab/gitea/generic_git"):
            command.downgrade(cfg, "0019")
        with engine.begin() as conn:
            conn.execute(sa.text("DELETE FROM projects WHERE id = 'proj-gl'"))

        # Clean downgrade 0020 -> 0019
        command.downgrade(cfg, "0019")
        with engine.connect() as conn:
            insp = sa.inspect(conn)
            assert MigrationContext.configure(conn).get_current_revision() == "0019"
            tables = set(insp.get_table_names())
            assert "source_snapshots" not in tables
            assert "source_snapshot_grants" not in tables
            assert "git_settings_json" not in {c["name"] for c in insp.get_columns("workspaces")}
            assert "source_snapshot_id" not in {c["name"] for c in insp.get_columns("pipeline_runs")}
            assert conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall() == []

        # Re-upgrade 0019 -> 0020 succeeds cleanly, then verify head matches ORM metadata
        command.upgrade(cfg, "0020")
        with engine.connect() as conn:
            assert MigrationContext.configure(conn).get_current_revision() == "0020"
            assert conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall() == []
        command.upgrade(cfg, "head")
        with engine.connect() as conn:
            assert compare_metadata(MigrationContext.configure(conn), Base.metadata) == []

        # Offline PostgreSQL DDL verification for upgrade and downgrade
        up_sql = StringIO()
        pg_cfg = Config(str(INI), output_buffer=up_sql)
        pg_cfg.set_main_option("sqlalchemy.url", "postgresql://localhost/test")
        command.upgrade(pg_cfg, "0019:0020", sql=True)
        up_ddl = up_sql.getvalue()
        assert "ADD COLUMN git_settings_json" in up_ddl
        assert "CREATE TABLE source_snapshots" in up_ddl
        assert "CREATE TABLE source_snapshot_grants" in up_ddl
        assert "ADD COLUMN source_snapshot_id VARCHAR(36)" in up_ddl
        assert "fk_pipeline_runs_source_snapshot_id" in up_ddl
        assert "ix_pipeline_runs_workspace_id_source_snapshot_id" in up_ddl
        assert "generic_git" in up_ddl
        assert "SNAPSHOT" in up_ddl
        assert up_ddl.index("CREATE TABLE source_snapshots") < up_ddl.index(
            "fk_pipeline_runs_source_snapshot_id"
        )
        assert all(
            word not in up_ddl.upper()
            for word in ("DATETIME", "PRAGMA", "AUTOINCREMENT", "_ALEMBIC_TMP")
        )

        down_sql = StringIO()
        pg_cfg.output_buffer = down_sql
        command.downgrade(pg_cfg, "0020:0019", sql=True)
        down_ddl = down_sql.getvalue()
        assert "DROP CONSTRAINT fk_pipeline_runs_source_snapshot_id" in down_ddl
        assert "DROP COLUMN source_snapshot_id" in down_ddl
        assert "DROP TABLE source_snapshot_grants" in down_ddl
        assert "DROP TABLE source_snapshots" in down_ddl
        assert "DROP COLUMN git_settings_json" in down_ddl
        assert down_ddl.index("DROP CONSTRAINT fk_pipeline_runs_source_snapshot_id") < down_ddl.index(
            "DROP TABLE source_snapshots"
        )
        assert down_ddl.index("DROP TABLE source_snapshot_grants") < down_ddl.index(
            "DROP TABLE source_snapshots"
        )
        assert all(
            word not in down_ddl.upper()
            for word in ("DATETIME", "PRAGMA", "AUTOINCREMENT", "_ALEMBIC_TMP")
        )
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://github.com/org/repo", "https://github.com/org/repo"),
        ("https://GitHub.COM:443/Org/Repo.git", "https://github.com/Org/Repo.git"),
        (
            "https://gitlab.corp.internal:8443/team/sub/repo.git",
            "https://gitlab.corp.internal:8443/team/sub/repo.git",
        ),
        ("http://gitea.corp.internal:3000/org/repo", "http://gitea.corp.internal:3000/org/repo"),
        (
            "git@gitlab.corp.internal:org/sub/repo.git",
            "ssh://git@gitlab.corp.internal/org/sub/repo.git",
        ),
        ("git@10.0.1.5:team/repo", "ssh://git@10.0.1.5/team/repo"),
        ("git@[fd00::1]:org/repo.git", "ssh://git@[fd00::1]/org/repo.git"),
        (
            "ssh://git@gitlab.corp.internal:22/org/repo",
            "ssh://git@gitlab.corp.internal/org/repo",
        ),
        (
            "ssh://git@gitlab.corp.internal:2222/org/repo.git",
            "ssh://git@gitlab.corp.internal:2222/org/repo.git",
        ),
    ],
)
def test_normalize_git_url_valid(raw: str, expected: str):
    assert normalize_git_url(raw) == expected


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "-u/evil",
        "--upload-pack=id",
        "file:///etc/passwd",
        "git://github.com/org/repo.git",
        "ext::sh -c id",
        "https://user:pass@github.com/org/repo",
        "https://token@gitlab.corp.internal/org/repo",
        "ssh://git:secret@gitlab.corp.internal/org/repo",
        "https://gitlab.corp.internal/org/../secret",
        "https://gitlab.corp.internal/org/repo?token=1",
        "https://gitlab.corp.internal/org/repo#frag",
        "https://gitlab.corp.internal",
        "https://gitlab.corp.internal/",
        "https://localhost./org/repo",
        "git@host:org//repo",
        "git@host:../escape",
        "C:\\Users\\dev\\repo",
        "https://gitlab.corp.internal/org/repo;id",
    ],
)
def test_normalize_git_url_rejects_dangerous_inputs(bad_url: str):
    with pytest.raises(GitEndpointError) as exc_info:
        normalize_git_url(bad_url)
    assert exc_info.value.code == INVALID_ENDPOINT


def test_ssrf_unconditional_denylist_overrides_allowlist(monkeypatch):
    def fake_dns(ip: str):
        return lambda host, port, *a, **kw: [(0, 0, 0, "", (ip, port))]

    # Even if an attacker could inject entries into GitNetworkPolicy directly,
    # unconditional denylist still blocks them at runtime.
    broad_policy = GitNetworkPolicy(
        allowed_hosts=("10.0.1.0/24", "gitlab.corp.internal", "gitlab.corp.internal:5432"),
        allow_insecure_http_hosts=("10.0.1.0/24", "gitlab.corp.internal"),
        blocked_endpoints=(("jenkins.corp.internal", 8080),),
    )

    denied_ips = [
        "127.0.0.1",
        "127.255.0.1",
        "::1",
        "::ffff:127.0.0.1",
        "169.254.169.254",
        "fe80::1",
        "100.100.100.200",
        "::ffff:100.100.100.200",
        "0.0.0.0",
        "0.1.2.3",
        "::",
        "224.0.0.1",
        "240.0.0.1",
        "255.255.255.255",
        "ff02::1",
    ]
    for ip in denied_ips:
        monkeypatch.setattr(socket, "getaddrinfo", fake_dns(ip))
        with pytest.raises(GitEndpointError) as exc_info:
            resolve_git_endpoint("https://gitlab.corp.internal/org/repo", broad_policy)
        assert exc_info.value.code == HOST_NOT_ALLOWED

    denied_hosts = [
        "localhost",
        "api.localhost",
        "metadata.google.internal",
        "metadata.goog",
        "backend",
        "frontend",
        "jenkins-controller",
        "jenkins-agent-untrusted",
        "jenkins-agent-trusted",
        "worker-fetch-proxy",
        "host.docker.internal",
        "gateway.docker.internal",
    ]
    monkeypatch.setattr(socket, "getaddrinfo", fake_dns("10.0.1.5"))
    for host in denied_hosts:
        with pytest.raises(GitEndpointError) as exc_info:
            resolve_git_endpoint(f"https://{host}/org/repo", broad_policy)
        assert exc_info.value.code == HOST_NOT_ALLOWED

    # Dynamic configured Jenkins host:port is blocked (literal AND resolved IP)
    with pytest.raises(GitEndpointError) as exc_info:
        resolve_git_endpoint(
            "https://jenkins.corp.internal:8080/org/repo",
            GitNetworkPolicy(
                allowed_hosts=("jenkins.corp.internal:8080",),
                blocked_endpoints=(("jenkins.corp.internal", 8080),),
            ),
        )
    assert exc_info.value.code == HOST_NOT_ALLOWED

    # Allowlisted hostname resolving to configured Jenkins IP:port must also be blocked
    monkeypatch.setattr(socket, "getaddrinfo", fake_dns("10.0.1.5"))
    with pytest.raises(GitEndpointError) as exc_info:
        resolve_git_endpoint(
            "https://gitlab.corp.internal:8080/org/repo",
            GitNetworkPolicy(
                allowed_hosts=("gitlab.corp.internal:8080",),
                blocked_endpoints=(("10.0.1.5", 8080),),
            ),
        )
    assert exc_info.value.code == HOST_NOT_ALLOWED

    # Same IP on a different non-Jenkins port remains allowed when allowlisted
    assert (
        resolve_git_endpoint(
            "https://gitlab.corp.internal:8443/org/repo",
            GitNetworkPolicy(
                allowed_hosts=("gitlab.corp.internal:8443",),
                blocked_endpoints=(("10.0.1.5", 8080),),
            ),
        )
        == "10.0.1.5"
    )

    # IPv6 Jenkins IP in blocked_endpoints also blocks allowlisted alias resolving to it
    monkeypatch.setattr(socket, "getaddrinfo", fake_dns("fd00::5"))
    with pytest.raises(GitEndpointError) as exc_info:
        resolve_git_endpoint(
            "https://gitlab.corp.internal:8080/org/repo",
            GitNetworkPolicy(
                allowed_hosts=("gitlab.corp.internal:8080",),
                blocked_endpoints=(("[fd00:0::5]", 8080),),
            ),
        )
    assert exc_info.value.code == HOST_NOT_ALLOWED

    # Reset fake DNS for port denylist loop
    monkeypatch.setattr(socket, "getaddrinfo", fake_dns("10.0.1.5"))

    # All infra & control-plane ports blocked on private targets
    for port in sorted(DENIED_PRIVATE_PORTS):
        with pytest.raises(GitEndpointError) as exc_info:
            resolve_git_endpoint(
                f"https://gitlab.corp.internal:{port}/org/repo",
                GitNetworkPolicy(allowed_hosts=(f"gitlab.corp.internal:{port}",)),
            )
        assert exc_info.value.code == HOST_NOT_ALLOWED


def test_resolve_git_endpoint_allowlist_cidr_wildcard_http_and_split_dns(monkeypatch):
    policy = GitNetworkPolicy(
        allowed_hosts=(
            "gitlab.corp.internal",
            "gitlab.corp.internal:8443",
            "*.git.corp.internal",
            "10.20.0.0/24",
            "fc00::/7",
        ),
        allow_insecure_http_hosts=("10.20.0.0/24",),
    )

    monkeypatch.setattr(
        socket, "getaddrinfo", lambda host, port, *a, **kw: [(0, 0, 0, "", ("10.1.2.3", port))]
    )
    # Exact host on default HTTPS/SSH ports and explicit 8443 allowed
    assert resolve_git_endpoint("https://gitlab.corp.internal/org/repo", policy) == "10.1.2.3"
    assert resolve_git_endpoint("git@gitlab.corp.internal:org/repo.git", policy) == "10.1.2.3"
    assert resolve_git_endpoint("https://gitlab.corp.internal:8443/org/repo", policy) == "10.1.2.3"
    # Non-default port not in allowlist rejected
    with pytest.raises(GitEndpointError) as exc:
        resolve_git_endpoint("https://gitlab.corp.internal:9443/org/repo", policy)
    assert exc.value.code == HOST_NOT_ALLOWED
    # Plaintext HTTP on host not in allow_insecure_http_hosts rejected
    with pytest.raises(GitEndpointError) as exc:
        resolve_git_endpoint("http://gitlab.corp.internal/org/repo", policy)
    assert exc.value.code == HOST_NOT_ALLOWED

    # Wildcard matches subdomain only, not bare suffix
    assert resolve_git_endpoint("https://team1.git.corp.internal/org/repo", policy) == "10.1.2.3"
    with pytest.raises(GitEndpointError):
        resolve_git_endpoint("https://git.corp.internal/org/repo", policy)

    # RFC1918 CIDR allows default ports + opted-in HTTP, blocks arbitrary port
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda host, port, *a, **kw: [(0, 0, 0, "", ("10.20.0.42", port))]
    )
    assert resolve_git_endpoint("https://any-internal.local/org/repo", policy) == "10.20.0.42"
    assert resolve_git_endpoint("http://any-internal.local/org/repo", policy) == "10.20.0.42"
    with pytest.raises(GitEndpointError):
        resolve_git_endpoint("https://any-internal.local:8443/org/repo", policy)

    # IPv6 ULA CIDR works
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda host, port, *a, **kw: [(0, 0, 0, "", ("fd12::5", port))]
    )
    assert resolve_git_endpoint("https://v6.corp.internal/org/repo", policy) == "fd12::5"

    # Public global IP works over HTTPS/SSH without allowlist, but NEVER allows plaintext HTTP
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda host, port, *a, **kw: [(0, 0, 0, "", ("93.184.216.34", port))]
    )
    assert resolve_git_endpoint("https://gitlab.com/org/repo", GitNetworkPolicy()) == "93.184.216.34"
    assert resolve_git_endpoint("git@gitlab.com:org/repo.git", GitNetworkPolicy()) == "93.184.216.34"
    with pytest.raises(GitEndpointError) as exc:
        resolve_git_endpoint(
            "http://gitlab.com/org/repo",
            GitNetworkPolicy(
                allowed_hosts=("gitlab.com",),
                allow_insecure_http_hosts=("gitlab.com",),
            ),
        )
    assert exc.value.code == HOST_NOT_ALLOWED

    # Split-DNS returning one public + one unallowlisted private IP fails closed
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [
            (0, 0, 0, "", ("93.184.216.34", port)),
            (0, 0, 0, "", ("10.99.0.1", port)),
        ],
    )
    with pytest.raises(GitEndpointError) as exc:
        resolve_git_endpoint("https://split.example.com/org/repo", policy)
    assert exc.value.code == HOST_NOT_ALLOWED

    # allow_private_networks=False overrides allowlist
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda host, port, *a, **kw: [(0, 0, 0, "", ("10.20.0.42", port))]
    )
    with pytest.raises(GitEndpointError):
        resolve_git_endpoint(
            "https://gitlab.corp.internal/org/repo",
            GitNetworkPolicy(
                allowed_hosts=("gitlab.corp.internal",), allow_private_networks=False
            ),
        )

    # Benchmark FakeIP still permitted strictly for HTTPS github/gitee when opted in
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda host, port, *a, **kw: [(0, 0, 0, "", ("198.18.0.10", port))]
    )
    assert (
        resolve_git_endpoint(
            "https://github.com/org/repo", GitNetworkPolicy(), allow_benchmark_fakeip=True
        )
        == "198.18.0.10"
    )
    with pytest.raises(GitEndpointError):
        resolve_git_endpoint(
            "https://gitlab.corp.internal/org/repo", policy, allow_benchmark_fakeip=True
        )


def test_allowlist_ca_pem_known_hosts_and_git_ssh_validators():
    # Allowlist valid
    assert validate_git_allowlist_entry("GitLab.Corp.Internal") == "gitlab.corp.internal"
    assert validate_git_allowlist_entry("10.0.1.0/24") == "10.0.1.0/24"
    assert validate_git_allowlist_entry("192.168.10.5/32") == "192.168.10.5/32"
    assert validate_git_allowlist_entry("*.corp.internal:8443") == "*.corp.internal:8443"
    assert validate_git_allowlist_entry("[fd00::1]:2222") == "[fd00::1]:2222"

    # Allowlist invalid
    for bad in (
        "*",
        "*.*",
        "*.com",
        "*.localhost",
        "localhost",
        "127.0.0.1",
        "127.0.0.0/8",
        "169.254.169.254",
        "169.254.0.0/16",
        "100.100.100.200",
        "100.100.100.200/32",
        "0.0.0.0/0",
        "8.8.8.0/24",
        "backend",
        "jenkins-agent-untrusted",
        "gitlab.corp.internal:5432",
        "gitlab.corp.internal:18000",
        "https://gitlab.corp.internal",
    ):
        with pytest.raises(ValueError):
            validate_git_allowlist_entry(bad)

    # known_hosts
    good_kh = _sample_known_hosts_line("[gitlab.corp.internal]:2222")
    assert validate_ssh_known_hosts(f"# comment\n{good_kh}\n") == f"{good_kh}\n"
    for bad_kh in (
        "",
        "   # only comment",
        "@cert-authority * ssh-ed25519 AAAA",
        "-evil ssh-ed25519 AAAA",
        "host invalid-type AAAA",
        "host ssh-ed25519 not_valid_base64!!!",
        "host ssh-ed25519 AAAA",
        f"{good_kh}\x00",
    ):
        with pytest.raises(ValueError):
            validate_ssh_known_hosts(bad_kh)

    # CA bundle PEM
    cert_pem = _generate_self_signed_cert_pem()
    normalized_ca = validate_ca_bundle_pem(f"# ignored note\n{cert_pem}")
    assert normalized_ca.startswith("-----BEGIN CERTIFICATE-----")
    assert "# ignored note" not in normalized_ca
    priv_pem = _generate_openssh_private_key()
    with pytest.raises(ValueError, match="private keys"):
        validate_ca_bundle_pem(priv_pem)
    with pytest.raises(ValueError):
        validate_ca_bundle_pem("not a cert")

    # git_ssh private key
    assert validate_git_ssh_private_key(priv_pem).startswith("-----BEGIN OPENSSH PRIVATE KEY-----")
    with pytest.raises(ValueError, match="Passphrase-protected"):
        validate_git_ssh_private_key(_generate_openssh_private_key(encrypted=True))
    with pytest.raises(ValueError):
        validate_git_ssh_private_key("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI publickey")
    with pytest.raises(ValueError):
        validate_git_ssh_private_key("glpat-plain-token")

    # GitSettings enforces allow_insecure_http_hosts subset of allowed_hosts
    with pytest.raises(ValidationError, match="allowed_hosts"):
        GitSettings(
            allowed_hosts=["gitlab.corp.internal"],
            allow_insecure_http_hosts=["gitea.corp.internal"],
        )


def test_settings_git_api_credentials_redaction_and_policy_loader(
    authenticated, tmp_path: Path
):
    app, client, headers = authenticated
    wid = app.state.bootstrap_workspace_id

    # Default GET /settings/git returns empty policy
    resp = client.get(f"{API}/settings/git", headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "allowed_hosts": [],
        "allow_insecure_http_hosts": [],
        "ssh_known_hosts": None,
        "ca_bundle_pem": None,
    }

    # Configure Jenkins endpoint first; PUT /settings/git refuses targeting it
    put_j = client.put(
        f"{API}/settings/jenkins",
        headers=headers,
        json={"url": "http://10.50.0.10:8081"},
    )
    assert put_j.status_code == 200, put_j.text
    conflict_git = client.put(
        f"{API}/settings/git",
        headers=headers,
        json={"allowed_hosts": ["10.50.0.10:8081"]},
    )
    assert conflict_git.status_code == 422

    # Save valid GitSettings
    cert_pem = _generate_self_signed_cert_pem()
    kh = _sample_known_hosts_line("gitlab.corp.internal")
    saved = client.put(
        f"{API}/settings/git",
        headers=headers,
        json={
            "allowed_hosts": ["gitlab.corp.internal", "10.20.0.0/24"],
            "allow_insecure_http_hosts": ["10.20.0.0/24"],
            "ssh_known_hosts": kh,
            "ca_bundle_pem": cert_pem,
        },
    )
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["allowed_hosts"] == ["gitlab.corp.internal", "10.20.0.0/24"]
    assert body["allow_insecure_http_hosts"] == ["10.20.0.0/24"]
    assert body["ssh_known_hosts"] == kh + "\n"
    assert body["ca_bundle_pem"].startswith("-----BEGIN CERTIFICATE-----")

    # Audit entry recorded
    with Session(app.state.engine) as db:
        entry = db.scalar(
            sa.select(AuditEntry).where(
                AuditEntry.workspace_id == wid,
                AuditEntry.operation == "PUT /settings/git",
            )
        )
        assert entry is not None
        assert entry.details_json["allowed_hosts_count"] == 2
        assert entry.details_json["has_ssh_known_hosts"] is True
        assert entry.details_json["has_ca_bundle_pem"] is True

        # load_git_network_policy includes configured Jenkins endpoint + extra CA file
        extra_ca = tmp_path / "extra-ca.pem"
        extra_ca.write_text(_generate_self_signed_cert_pem("extra-ca.corp.internal"), encoding="utf-8")
        ctx = AccessContext(Principal("u", "User"), wid, "viewer", "corr-1")
        policy = load_git_network_policy(
            db, ctx, settings=Settings(aof_extra_ca_bundle_path=extra_ca)
        )
        assert ("10.50.0.10", 8081) in policy.blocked_endpoints
        assert "gitlab.corp.internal" in policy.allowed_hosts
        assert policy.ca_bundle_pem is not None
        assert policy.ca_bundle_pem.count("BEGIN CERTIFICATE") == 2

    # Machine AgentApiToken cannot access /settings/git (rejected with 401 on REST)
    # and machine principals are also refused at the Governance boundary (403 FORBIDDEN).
    tok_resp = client.post(
        f"{API}/agent-tokens",
        headers=headers,
        json={"name": "agent", "role": "operator"},
    )
    assert tok_resp.status_code == 201
    agent_headers = {
        "Authorization": f"Bearer {tok_resp.json()['token']}",
        "X-Workspace-Id": wid,
    }
    assert client.get(f"{API}/settings/git", headers=agent_headers).status_code == 401
    assert (
        client.put(
            f"{API}/settings/git", headers=agent_headers, json={"allowed_hosts": []}
        ).status_code
        == 401
    )
    with Session(app.state.engine) as db:
        gov = Governance(db, app.state.secrets)
        machine_admin_ctx = AccessContext(
            Principal("bot", "Bot", machine=True), wid, "admin", "corr-m"
        )
        with pytest.raises(ServiceError) as exc_info:
            gov.settings(machine_admin_ctx, "git", GitSettings())
        assert exc_info.value.status == 403
        operator_ctx = AccessContext(Principal("op", "Operator"), wid, "operator", "corr-o")
        with pytest.raises(ServiceError) as op_exc:
            gov.settings(operator_ctx, "git")
        assert op_exc.value.status == 403

    # Vault credential kinds: gitlab, gitea, git_ssh validation & redaction
    assert {"git", "github", "gitee", "gitlab", "gitea"} == GIT_HTTP_CREDENTIAL_KINDS
    assert {"git_ssh"} == GIT_SSH_CREDENTIAL_KINDS
    gl_token = "glpat-SecretGitLabToken_2026"
    assert (
        client.post(
            f"{API}/credentials",
            headers=headers,
            json={"name": "gl-pat", "kind": "gitlab", "secret": gl_token},
        ).status_code
        == 201
    )
    assert (
        client.post(
            f"{API}/credentials",
            headers=headers,
            json={"name": "gl-bad", "kind": "gitlab", "secret": "has space"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"{API}/credentials",
            headers=headers,
            json={"name": "gt-bad", "kind": "gitea", "secret": "user:"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"{API}/credentials",
            headers=headers,
            json={"name": "ssh-bad", "kind": "git_ssh", "secret": "not-a-key"},
        ).status_code
        == 422
    )
    ssh_pem = _generate_openssh_private_key()
    assert (
        client.post(
            f"{API}/credentials",
            headers=headers,
            json={"name": "git-deploy-key", "kind": "git_ssh", "secret": ssh_pem},
        ).status_code
        == 201
    )

    # Redaction covers GitLab prefixes AND git_ssh key body + base64 payload
    r = Redactor()
    for tok in ("glpat-abc123_XYZ", "gldt-deploy_99", "glrt-runner-77"):
        assert tok not in r.redact(f"token={tok} ok")
        assert MASK in r.redact(f"token={tok} ok")
    ws_redactor = redactor_for(
        app.state, AccessContext(Principal("a", "Admin"), wid, "admin", "corr-2")
    )
    ssh_b64 = b64encode(ssh_pem.encode("utf-8")).decode("ascii")
    body_line = next(
        line.strip()
        for line in ssh_pem.splitlines()
        if line.strip() and not line.startswith("-----")
    )
    scrubbed = ws_redactor.redact(f"b64={ssh_b64} line={body_line} pat={gl_token}")
    assert ssh_b64 not in scrubbed
    assert body_line not in scrubbed
    assert gl_token not in scrubbed


def test_shared_schemas_protocols_and_snapshot_limits():
    limits = Settings().snapshot_limits()
    assert limits == SnapshotLimits(
        max_compressed_bytes=50 * 1024 * 1024,
        max_uncompressed_bytes=200 * 1024 * 1024,
        max_files=10_000,
        max_file_bytes=16 * 1024 * 1024,
        max_path_length=512,
        max_depth=32,
        chunk_size_bytes=4 * 1024 * 1024,
    )
    ref = RepoRef("https://gitlab.corp.internal/org/repo", "cred-1", provider="gitlab")
    assert ref.provider == "gitlab"
    binding = GitCheckoutBinding(jcred_id="aof-gitssh-1", auth_mode="SSH_KEY")
    assert binding.auth_mode == "SSH_KEY"

    # ProjectCreate & ProjectAttachGit accept new providers and normalize SCP URLs
    pc = ProjectCreate(
        slug="corp-agent",
        name="Corp Agent",
        provider="generic_git",
        repository_url="git@gitlab.corp.internal:team/agent.git",
        default_branch="main",
    )
    assert pc.repository_url == "ssh://git@gitlab.corp.internal/team/agent.git"
    pa = ProjectAttachGit(
        version_no=1,
        provider="gitlab",
        repository_url="git@gitlab.corp.internal:team/sub/agent.git",
        default_branch="main",
    )
    assert pa.repository_url == "ssh://git@gitlab.corp.internal/team/sub/agent.git"

    # Snapshot schemas & RunView source_kind
    snap_id = uuid4()
    assert DetectStack(version_no=1, source_snapshot_id=snap_id).source_snapshot_id == snap_id
    assert (
        BlueprintInput(
            existing_jenkinsfile_mode="GENERATED", stages=[], source_snapshot_id=snap_id
        ).source_snapshot_id
        == snap_id
    )
    assert (
        BlueprintPreview(
            stage_config_json={},
            template_version="1",
            rendered_jenkinsfile="",
            existing_jenkinsfile_detected=False,
            commit_sha="a" * 64,
            source_snapshot_id=str(snap_id),
        ).source_snapshot_id
        == str(snap_id)
    )
    assert (
        TriggerRun(blueprint_id=uuid4(), source_snapshot_id=snap_id).source_snapshot_id
        == snap_id
    )
    now = datetime.now(timezone.utc)
    run_snap = RunView(
        id=str(uuid4()),
        created_at=now,
        workspace_id="ws",
        project_id="proj",
        blueprint_id="bp",
        policy_id="pol",
        baseline_eval_run_id=None,
        retry_of_run_id=None,
        source_snapshot_id=str(snap_id),
        cancel_requested_at=None,
        commit_sha="a" * 64,
        branch="local-snapshot",
        parameters_json={},
        status="CREATED",
        trigger_type="MANUAL",
        external_queue_id=None,
        external_build_number=None,
        queued_at=None,
        started_at=None,
        finished_at=None,
        version_no=1,
    )
    assert run_snap.source_kind == "SNAPSHOT"
    assert run_snap.model_dump()["source_kind"] == "SNAPSHOT"

    snap_view = SourceSnapshotView(
        id=str(snap_id),
        created_at=now,
        workspace_id="ws",
        project_id="proj",
        artifact_id=str(uuid4()),
        origin="HOSTD_LOCAL",
        content_sha256="a" * 64,
        size_bytes=2048,
        file_count=12,
        label="initial",
        metadata_json={"has_jenkinsfile": False},
    )
    assert snap_view.origin == "HOSTD_LOCAL"
    assert CaptureLocalSnapshotRequest(label="snap-1").label == "snap-1"
    cap = CaptureLocalSnapshotResponse(
        command_id=str(uuid4()),
        project_id="proj",
        binding_id="bind",
        host_id="host",
        client_run_token=str(uuid4()),
        status="PENDING",
        expires_at=now,
    )
    assert cap.status == "PENDING"
    assert CompanionSnapshotChunkAckView(
        command_id="c1", chunk_index=0, received_bytes=1024, total_staged_bytes=1024
    ).received_bytes == 1024
    comp_req = CompanionSnapshotCompleteRequest(
        total_chunks=1,
        content_sha256="a" * 64,
        file_count=3,
        size_bytes=1024,
    )
    assert comp_req.dedup_reuse is False
    assert CompanionSnapshotCompleteResponse(
        snapshot_id=str(snap_id), content_sha256="a" * 64, size_bytes=1024, file_count=3
    ).deduplicated is False
