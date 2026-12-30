"""Tests for Slice 4: Jenkins Git/SSH/CA & Snapshot checkout, worker fetch infra, and deploy driver."""

from __future__ import annotations

import base64
import gzip
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
import io
import json
from pathlib import Path
import re
import tarfile
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4
from xml.etree import ElementTree as ET

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import httpx
import pytest
import yaml

from app.adapters.ci import (
    DispatchRejected,
    JenkinsAdapter,
    _SECRET_PARAM_NAMES,
    inject_checkout_binding,
    isolated_checkout,
    job_xml,
)
from app.adapters.deploy import JenkinsComposeDeploymentAdapter, WORKER_DRIVER_PY
from app.adapters.deploy.compose import ComposeReleaseSpec
from app.adapters.generator import DeclarativeJenkinsfileGenerator, JenkinsBlueprintSpec
from app.adapters.protocols import GitCheckoutBinding
from app.core.context import AccessContext, Principal
from app.models import Project
from app.models.base import new_id

REPO_ROOT = Path(__file__).resolve().parents[2]
FETCH_SCRIPT = REPO_ROOT / "infrastructure" / "jenkins" / "common" / "aof_snapshot_fetch.py"


def _load_fetch_module():
    spec = importlib.util.spec_from_file_location("aof_snapshot_fetch_mod", FETCH_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_tar_gz_bytes(files: dict[str, tuple[bytes, int]]) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w") as tf:
            for name, (data, mode) in sorted(files.items()):
                info = tarfile.TarInfo(name=name)
                info.size = len(data)
                info.mode = mode
                info.mtime = 0
                tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _generate_ssh_keypair() -> tuple[str, str]:
    key = Ed25519PrivateKey.generate()
    priv = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    pub = key.public_key().public_bytes(
        encoding=serialization.Encoding.OpenSSH,
        format=serialization.PublicFormat.OpenSSH,
    ).decode("ascii")
    return priv, pub


def test_infra_configs_and_synced_agent_files():
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]

    # Backend never joins untrusted; worker-fetch-proxy bridges default/untrusted/trusted
    assert "untrusted" not in (services["backend"].get("networks") or [])
    proxy = services["worker-fetch-proxy"]
    assert proxy["read_only"] is True
    assert proxy["mem_limit"] == "32m"
    assert set(proxy["networks"]) == {"default", "untrusted", "trusted"}
    for agent_name in ("jenkins-agent-untrusted", "jenkins-agent-trusted"):
        assert (
            services[agent_name]["environment"]["AOF_CONTROL_PLANE_URL"]
            == "http://worker-fetch-proxy:8080"
        )

    nginx_conf = (REPO_ROOT / "infrastructure" / "docker" / "worker-fetch-nginx.conf").read_text(
        encoding="utf-8"
    )
    assert "/api/v1/source-snapshots/" in nginx_conf
    assert "/api/v1/eval-executions/" in nginx_conf
    assert "return 403;" in nginx_conf
    assert "$request_method != GET" in nginx_conf

    backend_df = (REPO_ROOT / "infrastructure" / "docker" / "backend.Dockerfile").read_text(
        encoding="utf-8"
    )
    assert "openssh-client" in backend_df and "ca-certificates" in backend_df

    # Tracked agent files stay strictly synced; desktop/src-tauri/ci-stack/jenkins is
    # gitignored and staged during desktop builds by desktop/sidecar/build_sidecar.ps1.
    infra_jenkins = REPO_ROOT / "infrastructure" / "jenkins"
    desktop_jenkins = REPO_ROOT / "desktop" / "src-tauri" / "ci-stack" / "jenkins"

    canonical_fetch = (infra_jenkins / "common" / "aof_snapshot_fetch.py").read_bytes()
    assert not (infra_jenkins / "agent-untrusted" / "aof_snapshot_fetch.py").exists()
    assert not (infra_jenkins / "agent-trusted" / "aof_snapshot_fetch.py").exists()

    infra_untrusted_df = (infra_jenkins / "agent-untrusted" / "Dockerfile").read_text(
        encoding="utf-8"
    )
    infra_trusted_df = (infra_jenkins / "agent-trusted" / "Dockerfile").read_text(
        encoding="utf-8"
    )
    assert "protected_eval_runner.py" not in infra_untrusted_df
    assert "aof_eval_runner.py" in infra_untrusted_df
    assert "common/aof_snapshot_fetch.py" in infra_untrusted_df
    assert "common/aof_snapshot_fetch.py" in infra_trusted_df
    assert "openssh-client" in infra_untrusted_df and "ca-certificates" in infra_untrusted_df

    sidecar_script = (REPO_ROOT / "desktop" / "sidecar" / "build_sidecar.ps1").read_text(
        encoding="utf-8"
    )
    assert "infrastructure\\jenkins" in sidecar_script
    assert "desktop\\src-tauri\\ci-stack\\jenkins" in sidecar_script

    if desktop_jenkins.exists():
        path = desktop_jenkins / "common" / "aof_snapshot_fetch.py"
        assert path.read_bytes() == canonical_fetch, f"Out-of-sync: {path}"
        desktop_untrusted_df = (desktop_jenkins / "agent-untrusted" / "Dockerfile").read_text(
            encoding="utf-8"
        )
        assert infra_untrusted_df == desktop_untrusted_df
        assert (
            infra_jenkins / "agent-untrusted" / "aof_eval_runner.py"
        ).read_bytes() == (
            desktop_jenkins / "agent-untrusted" / "aof_eval_runner.py"
        ).read_bytes()

    desktop_compose = yaml.safe_load(
        (REPO_ROOT / "desktop" / "src-tauri" / "ci-stack" / "ci-compose.yml").read_text(
            encoding="utf-8"
        )
    )
    for agent_name in ("jenkins-agent-untrusted", "jenkins-agent-trusted"):
        svc = desktop_compose["services"][agent_name]
        assert "host.docker.internal:host-gateway" in svc.get("extra_hosts", [])
        assert "AOF_CONTROL_PLANE_URL" in svc.get("environment", {})


def test_aof_snapshot_fetch_download_verify_redirect_and_extraction_guards(tmp_path: Path):
    mod = _load_fetch_module()
    ws_id = str(uuid4())
    snap_id = str(uuid4())
    token = "snap-tok-secret-12345"
    archive_bytes = _make_tar_gz_bytes(
        {
            "app.py": (b"print('ok')\n", 0o644),
            "bin/run.sh": (b"#!/bin/sh\necho hi\n", 0o4777),  # SUID + world-write must be stripped to 0755
        }
    )
    sha = hashlib.sha256(archive_bytes).hexdigest()
    seen_headers: list[dict[str, str]] = []
    mode = {"behavior": "ok"}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen_headers.append(
                {
                    "ws": self.headers.get("X-Workspace-Id", ""),
                    "tok": self.headers.get("X-AOF-Snapshot-Token", ""),
                }
            )
            if mode["behavior"] == "redirect":
                self.send_response(302)
                self.send_header("Location", "http://evil.example/steal")
                self.end_headers()
                return
            if mode["behavior"] == "oversized":
                self.send_response(200)
                self.send_header("X-AOF-Content-SHA256", sha)
                self.end_headers()
                self.wfile.write(b"A" * 4096)
                return
            self.send_response(200)
            self.send_header("X-AOF-Content-SHA256", sha)
            self.end_headers()
            self.wfile.write(archive_bytes)

        def log_message(self, *_args):
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{port}"
        dest = tmp_path / "out"
        saved = tmp_path / "saved.tar.gz"
        stats = mod.fetch_and_extract(
            control_plane_url=base_url,
            workspace_id=ws_id,
            snapshot_id=snap_id,
            fetch_token=token,
            expected_sha256=sha,
            dest=dest,
            save_archive=saved,
        )
        assert stats["file_count"] == 2
        assert (dest / "app.py").read_text(encoding="utf-8") == "print('ok')\n"
        assert (dest / "bin" / "run.sh").read_text(encoding="utf-8") == "#!/bin/sh\necho hi\n"
        assert saved.read_bytes() == archive_bytes
        assert seen_headers[-1] == {"ws": ws_id, "tok": token}

        # Redirect is strictly forbidden (token never follows redirect)
        mode["behavior"] = "redirect"
        with pytest.raises(RuntimeError, match="Redirects are forbidden"):
            mod.fetch_and_extract(
                control_plane_url=base_url,
                workspace_id=ws_id,
                snapshot_id=snap_id,
                fetch_token=token,
                expected_sha256=sha,
                dest=tmp_path / "out-redir",
            )

        # Oversized stream rejected before extraction
        mode["behavior"] = "oversized"
        with pytest.raises(RuntimeError, match="exceeds"):
            mod.fetch_and_extract(
                control_plane_url=base_url,
                workspace_id=ws_id,
                snapshot_id=snap_id,
                fetch_token=token,
                expected_sha256=sha,
                dest=tmp_path / "out-big",
                max_compressed_bytes=512,
            )

        # SHA-256 mismatch rejected before opening tar
        mode["behavior"] = "ok"
        with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
            mod.fetch_and_extract(
                control_plane_url=base_url,
                workspace_id=ws_id,
                snapshot_id=snap_id,
                fetch_token=token,
                expected_sha256="0" * 64,
                dest=tmp_path / "out-badsha",
            )
    finally:
        server.shutdown()
        server.server_close()

    # Archive extraction guards: traversal, symlink, case collision, uncompressed cap
    def _write_custom_tar(path: Path, builder) -> None:
        with tarfile.open(path, "w:gz") as tf:
            builder(tf)

    bad_trav = tmp_path / "trav.tar.gz"
    _write_custom_tar(
        bad_trav,
        lambda tf: tf.addfile(tarfile.TarInfo(name="../escape.txt"), io.BytesIO(b"x")),
    )
    with pytest.raises(RuntimeError, match="Unsafe archive path"):
        mod.extract_verified_archive(bad_trav, tmp_path / "e1")

    bad_sym = tmp_path / "sym.tar.gz"

    def _add_sym(tf):
        info = tarfile.TarInfo(name="link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tf.addfile(info)

    _write_custom_tar(bad_sym, _add_sym)
    with pytest.raises(RuntimeError, match="Forbidden archive member type"):
        mod.extract_verified_archive(bad_sym, tmp_path / "e2")

    bad_case = tmp_path / "case.tar.gz"
    bad_case.write_bytes(
        _make_tar_gz_bytes({"App.py": (b"1", 0o644), "app.py": (b"2", 0o644)})
    )
    with pytest.raises(RuntimeError, match="Case-colliding"):
        mod.extract_verified_archive(bad_case, tmp_path / "e3")

    bomb = tmp_path / "bomb.tar.gz"
    bomb.write_bytes(_make_tar_gz_bytes({"big.txt": (b"A" * 2048, 0o644)}))
    with pytest.raises(RuntimeError, match="uncompressed size limit"):
        mod.extract_verified_archive(bomb, tmp_path / "e4", max_uncompressed_bytes=1024)


def test_generator_template_and_isolated_checkout_support_private_git_and_snapshots():
    ctx = AccessContext(Principal(new_id(), new_id()), new_id(), "operator", new_id())
    gen = DeclarativeJenkinsfileGenerator()
    rendered = gen.render(
        ctx,
        JenkinsBlueprintSpec(
            stages=(
                {"key": "checkout", "enabled": True, "parameters": {"timeout_minutes": 5}},
                {"key": "lint", "enabled": True, "parameters": {"timeout_minutes": 5}},
                {
                    "key": "eval",
                    "enabled": True,
                    "parameters": {
                        "timeout_minutes": 10,
                        "dataset_version_id": str(uuid4()),
                    },
                },
            ),
            jenkinsfile_mode="GENERATED",
            template_revision="declarative-v1",
            repository_url="",
            stack={"languages": [], "frameworks": [], "package_managers": [], "test_runners": []},
            commit_sha="a" * 64,
            existing_jenkinsfile=None,
            source_snapshot_id="snap-1",
        ),
    )
    text = rendered.text
    assert "if [ -d .git ]; then git diff --check HEAD; else :; fi" in text
    assert "AOF_SOURCE_MODE" in text
    assert "AOF_SOURCE_SNAPSHOT_ID" in text
    assert "password(name: 'AOF_SNAPSHOT_FETCH_TOKEN'" in text
    assert "/opt/aof/aof_snapshot_fetch.py" in text
    assert "GIT_SSL_CAINFO" in text
    assert "GIT_SSL_NO_VERIFY" not in text
    assert "AOF_GIT_SSH_KEY_B64" in text
    assert "StrictHostKeyChecking=yes" in text
    assert "umask 077" in text
    assert "cleanWs(" in text
    # AOF_WORKSPACE_ID must not be duplicated when eval has bound_dataset
    assert text.count("name: 'AOF_WORKSPACE_ID'") == 1
    assert rendered.stage_config["source_snapshot_id"] == "snap-1"

    assert "AOF_SNAPSHOT_FETCH_TOKEN" in _SECRET_PARAM_NAMES
    xml = ET.fromstring(job_xml(text, ["CLIENT_RUN_TOKEN", "AOF_SNAPSHOT_FETCH_TOKEN"]))
    pw_names = [
        el.findtext("name")
        for el in xml.findall(".//hudson.model.PasswordParameterDefinition")
    ]
    assert "AOF_SNAPSHOT_FETCH_TOKEN" in pw_names

    # isolated_checkout accepts self-hosted HTTPS/HTTP/SSH and rejects injections
    base_script = "        AOF_REPOSITORY_URL = ''"
    for good in (
        "https://gitlab.corp.internal:8443/grp/sub/agent.git",
        "http://gitea.corp.internal:3000/team/agent",
        "ssh://git@git.corp.internal:2222/org/agent.git",
        "/mnt/demo-repos/demo",
    ):
        assert good in isolated_checkout(base_script, good)
    for bad in (
        "https://user:pass@gitlab.corp.internal/a/b",
        "ssh://git:pass@git.corp.internal/a/b",
        "https://gitlab.corp.internal/a/'evil",
        "https://gitlab.corp.internal/a/../b",
        "file:///etc/passwd",
        "ext::sh -c id",
    ):
        with pytest.raises(DispatchRejected):
            isolated_checkout(base_script, bad)

    # inject_checkout_binding handles SSH + known_hosts and HTTPS + custom CA
    ssh_injected = inject_checkout_binding(
        text,
        GitCheckoutBinding(
            jcred_id="aof-gitssh-1234",
            auth_mode="SSH_KEY",
            ssh_known_hosts="git.corp.internal ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest",
        ),
    )
    assert "writeFile file: '.aof-git-known-hosts'" in ssh_injected
    assert "string(credentialsId: 'aof-gitssh-1234', variable: 'AOF_GIT_SSH_KEY_B64')" in ssh_injected

    ca_injected = inject_checkout_binding(
        text,
        GitCheckoutBinding(
            jcred_id="aof-git-1234",
            auth_mode="HTTP_ASKPASS",
            ca_bundle_pem="-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n",
        ),
    )
    assert "writeFile file: '.aof-git-ca.pem'" in ca_injected
    assert "usernamePassword(credentialsId: 'aof-git-1234'" in ca_injected


def test_sync_git_checkout_binding_ssh_known_hosts_and_policy_enforcement(
    authenticated, monkeypatch
):
    app, client, headers = authenticated
    wid = headers["X-Workspace-Id"]
    me = client.get("/api/v1/auth/me", headers=headers).json()
    ctx = AccessContext(Principal(me["principal"]["id"], wid), wid, "admin", new_id())

    monkeypatch.setattr(
        "app.core.security_guards.socket.getaddrinfo",
        lambda host, port, *a, **k: [(0, 0, 0, "", ("10.20.30.40", port))],
    )

    ssh_pem, ssh_pub = _generate_ssh_keypair()
    ssh_cred = client.post(
        "/api/v1/credentials",
        headers=headers,
        json={"name": "corp-git-ssh", "kind": "git_ssh", "secret": ssh_pem},
    )
    assert ssh_cred.status_code == 201, ssh_cred.text
    ssh_cred_id = ssh_cred.json()["id"]

    # Configure Git allowlist WITHOUT ssh_known_hosts first -> fail-closed at sync!
    res = client.put(
        "/api/v1/settings/git",
        headers=headers,
        json={"allowed_hosts": ["git.corp.internal"]},
    )
    assert res.status_code == 200, res.text

    with app.state.sessions.begin() as db:
        proj = Project(
            workspace_id=wid,
            slug=f"ssh-proj-{uuid4().hex[:6]}",
            name="SSH Private Repo",
            provider="generic_git",
            repository_url="ssh://git@git.corp.internal/org/app.git",
            default_branch="main",
            credential_id=ssh_cred_id,
            status="ACTIVE",
            stack_overrides_json={},
        )
        db.add(proj)
        db.flush()
        pid = proj.id

    synced: list[tuple[str, str]] = []

    def mock_jenkins(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/config.xml"):
            return httpx.Response(404)
        if req.url.path == "/credentials/store/system/domain/_/createCredentials":
            xml = ET.fromstring(req.content)
            synced.append((xml.tag, xml.findtext("id") or ""))
            return httpx.Response(200)
        return httpx.Response(200)

    adapter = JenkinsAdapter(
        app.state.sessions, app.state.secrets, httpx.MockTransport(mock_jenkins), app.state.settings
    )
    with httpx.Client(base_url="http://jenkins.local/", transport=httpx.MockTransport(mock_jenkins)) as hc:
        with pytest.raises(DispatchRejected, match="ssh_known_hosts"):
            adapter.sync_git_checkout_binding(ctx, hc, pid)

        # Now configure ssh_known_hosts -> succeeds and syncs StringCredentialsImpl aof-gitssh-*
        kh = f"git.corp.internal {ssh_pub}"
        res2 = client.put(
            "/api/v1/settings/git",
            headers=headers,
            json={"allowed_hosts": ["git.corp.internal"], "ssh_known_hosts": kh},
        )
        assert res2.status_code == 200, res2.text

        binding = adapter.sync_git_checkout_binding(ctx, hc, pid)
        assert binding.auth_mode == "SSH_KEY"
        assert binding.jcred_id is not None and binding.jcred_id.startswith("aof-gitssh-")
        assert (binding.ssh_known_hosts or "").strip() == kh
        assert synced[-1][0].endswith("StringCredentialsImpl")

        # Live policy revocation: removing host from allowed_hosts immediately blocks dispatch
        res3 = client.put(
            "/api/v1/settings/git",
            headers=headers,
            json={"allowed_hosts": [], "ssh_known_hosts": kh},
        )
        assert res3.status_code == 200, res3.text
        with pytest.raises(DispatchRejected, match="HOST_NOT_ALLOWED"):
            adapter.sync_git_checkout_binding(ctx, hc, pid)


def test_worker_driver_py_snapshot_and_ssh_git_checkout(tmp_path: Path, monkeypatch):
    import sys

    from app.adapters.deploy import compose_guard as cg_mod

    monkeypatch.setitem(sys.modules, "compose_guard", cg_mod)
    ns: dict = {}
    exec(compile(WORKER_DRIVER_PY, "driver.py", "exec"), ns)

    # 1. SNAPSHOT checkout invokes aof_snapshot_fetch.py with --save-archive
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if len(cmd) >= 2 and cmd[1] == "/opt/aof/aof_snapshot_fetch.py":
            dest_idx = cmd.index("--dest") + 1
            save_idx = cmd.index("--save-archive") + 1
            dest_p = Path(cmd[dest_idx])
            dest_p.mkdir(parents=True, exist_ok=True)
            (dest_p / "docker-compose.yml").write_text("services:\n  app:\n    image: alpine\n", encoding="utf-8")
            Path(cmd[save_idx]).write_bytes(b"fake-verified-targz")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    ns["run"] = fake_run
    monkeypatch.setenv("AOF_SNAPSHOT_FETCH_TOKEN", "grant-secret-tok")
    dest = tmp_path / "rel" / ("b" * 64)
    snap_cfg = {
        "source_mode": "SNAPSHOT",
        "source_snapshot_id": str(uuid4()),
        "workspace_id": str(uuid4()),
        "commit_sha": "b" * 64,
        "deploy_mode": "REPO_COMPOSE",
        "target_type": "REMOTE_SSH_COMPOSE",
        "compose_file": "docker-compose.yml",
        "compose_project_name": "aof-target-12345678-12345678-dev",
        "container_port": 8080,
        "release_id": str(uuid4()),
        "ssh_host": "10.0.0.2",
        "ssh_port": 22,
        "ssh_user": "deploy",
        "ssh_known_hosts": "10.0.0.2 ssh-ed25519 AAAATest",
        "remote_deploy_dir": "/opt/aof",
    }
    archive_path = ns["checkout_snapshot"](snap_cfg, dest)
    assert archive_path is not None and archive_path.is_file()
    assert any("/opt/aof/aof_snapshot_fetch.py" in c for c in calls)
    assert all("grant-secret-tok" not in " ".join(c) for c in calls)

    # 2. remote_ssh_deploy in SNAPSHOT mode streams verified tar.gz over SSH without git!
    ssh_calls: list[list[str]] = []

    def fake_run_ssh(cmd, **kwargs):
        ssh_calls.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    ns["run"] = fake_run_ssh
    monkeypatch.setenv("AOF_SSH_KEY_B64", base64.b64encode(b"ssh-key-body").decode("ascii"))
    ns["remote_ssh_deploy"](snap_cfg, dest, None, snapshot_archive=archive_path)
    assert any("tar --no-same-owner --no-same-permissions -xzf -" in " ".join(c) for c in ssh_calls)
    assert not any(c and c[0] == "git" for c in ssh_calls)

    # 3. Extended script for SNAPSHOT never embeds snapshot_fetch_token in aof_spec.json
    adapter = JenkinsComposeDeploymentAdapter(MagicMock(), MagicMock())
    spec = ComposeReleaseSpec(
        release_id=str(uuid4()),
        environment_id=str(uuid4()),
        rollback_target_release_id=None,
        image_digest="c" * 64,
        image_tag="repo-compose:cccccccccccc",
        compose_project_name="aof-target-12345678-12345678-dev",
        commit_sha="c" * 64,
        deploy_mode="REPO_COMPOSE",
        target_type="LOCAL_COMPOSE",
        source_mode="SNAPSHOT",
        source_snapshot_id=str(uuid4()),
        snapshot_fetch_token="SUPER_SECRET_GRANT_TOKEN_XYZ",
    )
    script = adapter._render_extended_script(
        spec, GitCheckoutBinding(), None, None, workspace_id=str(uuid4())
    )
    assert "SUPER_SECRET_GRANT_TOKEN_XYZ" not in script
    assert "password(name: 'AOF_SNAPSHOT_FETCH_TOKEN'" in script
    m = re.search(r"writeFile file: 'aof_spec\.json', text: '([^']+)'", script)
    assert m is not None
    decoded_spec = json.loads(base64.b64decode(m.group(1)).decode("utf-8"))
    assert decoded_spec["source_mode"] == "SNAPSHOT"
    assert decoded_spec["source_snapshot_id"] == spec.source_snapshot_id
    assert "snapshot_fetch_token" not in decoded_spec


def test_e2e_capture_local_snapshot_chunked_companion_upload(authenticated, tmp_path: Path):
    """End-to-end flow: capture-local -> companion poll -> hostd 4 MiB chunked upload -> SourceSnapshot."""
    import secrets
    import sys
    import time

    hostd_root = str(REPO_ROOT / "hostd")
    if hostd_root not in sys.path:
        sys.path.insert(0, hostd_root)
    from aof_hostd.snapshot import capture_and_upload_snapshot

    app, client, headers = authenticated

    # 1. Pair host + register authorized root + bind a LOCAL_ONLY project
    pair_tok = client.post(
        "/api/v1/local-workspace/hosts/pairing-token",
        headers=headers,
        json={"name": "dev-laptop", "os_family": "WINDOWS"},
    )
    assert pair_tok.status_code == 201, pair_tok.text
    pairing_token = pair_tok.json()["pairing_token"]

    paired = client.post(
        "/api/v1/local-workspace/companion/pair",
        json={
            "pairing_token": pairing_token,
            "host_fingerprint": hashlib.sha256(b"e2e-snap-host").hexdigest(),
            "os_family": "WINDOWS",
        },
    )
    assert paired.status_code == 200, paired.text
    host_id = paired.json()["host_id"]
    key_id = paired.json()["device_key_id"]
    secret = paired.json()["device_secret"]

    def companion_headers(content_type: str = "application/json") -> dict[str, str]:
        return {
            "Authorization": f"Bearer {key_id}.{secret}",
            "X-AOF-Timestamp": str(int(time.time())),
            "X-AOF-Nonce": secrets.token_urlsafe(24),
            "Content-Type": content_type,
        }

    # Bring host ONLINE via poll
    p0 = client.post(
        "/api/v1/local-workspace/companion/poll",
        headers=companion_headers(),
        json={"observations": []},
    )
    assert p0.status_code == 200, p0.text

    root_res = client.post(
        f"/api/v1/local-workspace/hosts/{host_id}/roots",
        headers=headers,
        json={"opaque_root_key": "work-root", "display_label": "Workspace"},
    )
    assert root_res.status_code == 201, root_res.text
    root_id = root_res.json()["id"]

    bind_res = client.post(
        "/api/v1/local-workspace/bindings",
        headers=headers,
        json={
            "host_id": host_id,
            "authorized_root_id": root_id,
            "relative_path": "demo-agent",
            "slug": f"local-snap-{uuid4().hex[:6]}",
            "name": "Local Snapshot Agent",
        },
    )
    assert bind_res.status_code == 201, bind_res.text
    project_id = bind_res.json()["project_id"]

    # Create local folder with source files + .env (auto-excluded by hostd) + shebang script
    local_root = tmp_path / "host-root"
    proj_dir = local_root / "demo-agent"
    proj_dir.mkdir(parents=True)
    (proj_dir / "app.py").write_text("print('from local folder')\n", encoding="utf-8")
    (proj_dir / "start.sh").write_text("#!/bin/sh\npython3 app.py\n", encoding="utf-8")
    (proj_dir / ".env").write_text("SECRET=must-not-upload\n", encoding="utf-8")

    # 2. Queue SNAPSHOT command via POST /api/v1/projects/{id}/snapshots/capture-local
    cap = client.post(
        f"/api/v1/projects/{project_id}/snapshots/capture-local",
        headers={**headers, "Idempotency-Key": "cap-e2e-1"},
        json={"label": "e2e-local"},
    )
    assert cap.status_code == 202, cap.text
    cmd_id = cap.json()["command_id"]

    # Replay with same Idempotency-Key returns same command_id
    cap_replay = client.post(
        f"/api/v1/projects/{project_id}/snapshots/capture-local",
        headers={**headers, "Idempotency-Key": "cap-e2e-1"},
        json={"label": "e2e-local"},
    )
    assert cap_replay.status_code == 202 and cap_replay.json()["command_id"] == cmd_id

    # 3. Companion polls and claims SNAPSHOT command
    poll = client.post(
        "/api/v1/local-workspace/companion/poll",
        headers=companion_headers(),
        json={"observations": []},
    )
    assert poll.status_code == 200, poll.text
    cmds = poll.json()["commands"]
    assert len(cmds) == 1 and cmds[0]["id"] == cmd_id and cmds[0]["command_type"] == "SNAPSHOT"

    # 4. Run real hostd capture_and_upload_snapshot against FastAPI TestClient companion endpoints!
    class _TestClientAdapter:
        def upload_bytes(self, path: str, data: bytes, *, extra_headers=None, timeout=30.0):
            hdrs = companion_headers("application/octet-stream")
            if extra_headers:
                hdrs.update(extra_headers)
            resp = client.post(
                "/api/v1/local-workspace/companion" + path,
                headers=hdrs,
                content=data,
            )
            assert resp.status_code == 200, resp.text
            return resp.json()

        def request(self, path: str, body=None, *, timeout=5.0):
            resp = client.post(
                "/api/v1/local-workspace/companion" + path,
                headers=companion_headers(),
                json=body,
            )
            assert resp.status_code == 200, resp.text
            return resp.json()

    result_meta = capture_and_upload_snapshot(
        local_root,
        "demo-agent",
        command_id=cmd_id,
        client=_TestClientAdapter(),  # type: ignore[arg-type]
        label="e2e-local",
        chunk_size_bytes=256,  # force multi-chunk upload
    )
    assert result_meta["snapshot_id"]
    assert result_meta["file_count"] == 2
    assert result_meta["excluded_counts"]["secret_files"] == 1

    # 5. Report command result (tiny metadata only) & verify snapshot listed on project
    res_ack = client.post(
        f"/api/v1/local-workspace/companion/commands/{cmd_id}/result",
        headers=companion_headers(),
        json={"status": "SUCCEEDED", "result_json": result_meta},
    )
    assert res_ack.status_code == 200, res_ack.text
    assert res_ack.json()["status"] == "SUCCEEDED"

    snaps = client.get(f"/api/v1/projects/{project_id}/snapshots", headers=headers)
    assert snaps.status_code == 200, snaps.text
    items = snaps.json()["items"]
    assert len(items) == 1
    assert items[0]["id"] == result_meta["snapshot_id"]
    assert items[0]["origin"] == "HOSTD_LOCAL"
    assert items[0]["file_count"] == 2
    assert items[0]["label"] == "e2e-local"

    # 6. Regression guard: unbinding the folder mid-upload fails closed on /chunks and /complete
    binding_id = bind_res.json()["id"]
    cap2 = client.post(
        f"/api/v1/projects/{project_id}/snapshots/capture-local",
        headers=headers,
        json={"label": "unbind-mid-upload"},
    )
    assert cap2.status_code == 202, cap2.text
    cmd2_id = cap2.json()["command_id"]
    poll2 = client.post(
        "/api/v1/local-workspace/companion/poll",
        headers=companion_headers(),
        json={"observations": []},
    )
    assert poll2.status_code == 200
    assert any(c["id"] == cmd2_id for c in poll2.json()["commands"])

    del_bind = client.delete(
        f"/api/v1/local-workspace/bindings/{binding_id}",
        headers=headers,
    )
    assert del_bind.status_code == 204, del_bind.text

    chunk_after_unbind = client.post(
        f"/api/v1/local-workspace/companion/snapshots/{cmd2_id}/chunks/0",
        headers=companion_headers("application/octet-stream"),
        content=b"stale-chunk",
    )
    assert chunk_after_unbind.status_code == 409
    assert chunk_after_unbind.json()["error"]["code"] == "LOCAL_BINDING_REVOKED"

    complete_after_unbind = client.post(
        f"/api/v1/local-workspace/companion/snapshots/{cmd2_id}/complete",
        headers=companion_headers(),
        json={
            "total_chunks": 1,
            "content_sha256": "a" * 64,
            "archive_sha256": "a" * 64,
            "file_count": 1,
            "size_bytes": 11,
        },
    )
    assert complete_after_unbind.status_code == 409
    assert complete_after_unbind.json()["error"]["code"] == "LOCAL_BINDING_REVOKED"

