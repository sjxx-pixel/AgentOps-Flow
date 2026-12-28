import base64
import inspect
import json
from uuid import UUID
from xml.etree import ElementTree as ET

from sqlalchemy import select

from app.adapters.ci import (
    CIUnavailable,
    DispatchRejected,
    JenkinsAdapter,
    UnknownOutcome,
    bounded,
    credential_xml,
    job_xml,
)
from app.adapters.protocols import (
    DeploymentSnapshot,
    ExecutionRef,
    GitCheckoutBinding,
    ReleaseSpec,
    SealedSecret,
)
from app.models import Credential, Release
from . import compose_guard
from .compose import (
    ComposeReleaseSpec,
    SubprocessComposeRunner,
    compose_command,
    manifest,
)
from .compose_guard import format_dotenv

__all__ = [
    "ComposeReleaseSpec",
    "JenkinsComposeDeploymentAdapter",
    "SubprocessComposeRunner",
]

WORKER_DRIVER_PY = r'''
import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.request import urlopen

import compose_guard


def run(cmd, **kwargs):
    return subprocess.run(cmd, check=True, **kwargs)


def _clean_directory(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    for child in dest.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


def _write_combined_ca(pem: str, tmp_dir: Path) -> Path:
    ca_path = tmp_dir / "ca-bundle.crt"
    sys_ca = Path("/etc/ssl/certs/ca-certificates.crt")
    prefix = sys_ca.read_bytes() if sys_ca.is_file() else b""
    combined = prefix + (b"\n" if prefix and not prefix.endswith(b"\n") else b"") + pem.encode("utf-8")
    write_secret_file(ca_path, combined)
    return ca_path


def checkout_snapshot(cfg: dict, dest: Path) -> Path | None:
    sha = cfg["commit_sha"]
    if cfg.get("source_mode") == "SNAPSHOT":
        snapshot_id = cfg.get("source_snapshot_id") or ""
        workspace_id = cfg.get("workspace_id") or ""
        if not snapshot_id or not workspace_id or not os.environ.get("AOF_SNAPSHOT_FETCH_TOKEN"):
            raise RuntimeError("Missing snapshot fetch parameters or token")
        _clean_directory(dest)
        archive_path = dest.parent / f"{sha}.tar.gz"
        run(
            [
                "python3",
                "/opt/aof/aof_snapshot_fetch.py",
                "--workspace-id",
                workspace_id,
                "--snapshot-id",
                snapshot_id,
                "--expected-sha256",
                sha,
                "--dest",
                str(dest),
                "--save-archive",
                str(archive_path),
            ]
        )
        return archive_path

    branch = cfg["branch"]
    repo_url = cfg["repository_url"]
    if (dest / ".git").is_dir():
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=dest, text=True, capture_output=True
        )
        if head.returncode == 0 and head.stdout.strip() == sha:
            run(["git", "-c", "core.hooksPath=/dev/null", "reset", "--hard", sha], cwd=dest)
            run(["git", "-c", "core.hooksPath=/dev/null", "clean", "-fdx"], cwd=dest)
            return None
    _clean_directory(dest)
    obj_fmt = "sha256" if len(sha) == 64 else "sha1"
    run(["git", "init", f"--object-format={obj_fmt}"], cwd=dest)
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.pop("GIT_ASKPASS", None)
    env.pop("GIT_SSL_CAINFO", None)
    env.pop("GIT_SSH_COMMAND", None)
    tmp_dir = Path(tempfile.mkdtemp(prefix="aof-git-"))
    os.chmod(tmp_dir, 0o700)
    hardened_flags = [
        "-c", "core.hooksPath=/dev/null",
        "-c", "core.symlinks=false",
        "-c", "protocol.ext.allow=never",
        "-c", "transfer.fsckObjects=true",
        "-c", "fetch.fsckObjects=true",
    ]
    try:
        if repo_url.startswith(("file:///mnt/demo-repos/", "/mnt/demo-repos/")):
            local_repo = os.path.realpath(repo_url.removeprefix("file://"))
            if not local_repo.startswith("/mnt/demo-repos/"):
                raise RuntimeError("Repository outside /mnt/demo-repos jail")
            run(
                [
                    "git",
                    "-c",
                    f"safe.directory={local_repo}",
                    *hardened_flags,
                    "fetch",
                    "--no-tags",
                    "--",
                    local_repo,
                    f"refs/heads/{branch}",
                ],
                cwd=dest,
                env=env,
            )
        elif repo_url.startswith(("https://", "http://")):
            proto = "https" if repo_url.startswith("https://") else "http"
            env["GIT_ALLOW_PROTOCOL"] = proto
            git_ca_pem = cfg.get("git_ca_bundle_pem")
            if git_ca_pem:
                env["GIT_SSL_CAINFO"] = str(_write_combined_ca(git_ca_pem, tmp_dir))
            git_pass = os.environ.get("AOF_GIT_PASS", "")
            git_user = os.environ.get("AOF_GIT_USER", "oauth2")
            if git_pass:
                askpass_path = tmp_dir / "askpass"
                write_secret_file(
                    askpass_path,
                    (
                        "#!/bin/sh\n"
                        'case "$1" in\n'
                        '  *Username*|*username*) printf "%s\\n" "$AOF_GIT_USER" ;;\n'
                        '  *) printf "%s\\n" "$AOF_GIT_PASS" ;;\n'
                        "esac\n"
                    ).encode("utf-8"),
                )
                os.chmod(askpass_path, 0o700)
                env["GIT_ASKPASS"] = str(askpass_path)
                env["AOF_GIT_USER"] = git_user
                env["AOF_GIT_PASS"] = git_pass
            run(
                [
                    "git",
                    *hardened_flags,
                    "-c",
                    "http.followRedirects=false",
                    "fetch",
                    "--no-tags",
                    "--",
                    repo_url,
                    f"refs/heads/{branch}",
                ],
                cwd=dest,
                env=env,
            )
        elif repo_url.startswith("ssh://"):
            known_hosts = cfg.get("git_ssh_known_hosts") or ""
            key_b64 = os.environ.get("AOF_GIT_SSH_KEY_B64", "")
            if not known_hosts.strip() or not key_b64:
                raise RuntimeError("Missing Git SSH key or known_hosts")
            key_bytes = base64.b64decode(key_b64)
            if not key_bytes.endswith(b"\n"):
                key_bytes += b"\n"
            key_file = tmp_dir / "id_key"
            kh_file = tmp_dir / "known_hosts"
            write_secret_file(key_file, key_bytes)
            write_secret_file(kh_file, known_hosts.encode("utf-8"))
            env["GIT_ALLOW_PROTOCOL"] = "ssh"
            env["GIT_SSH_COMMAND"] = (
                f"ssh -i '{key_file}' -o BatchMode=yes -o StrictHostKeyChecking=yes "
                f"-o UserKnownHostsFile='{kh_file}' -o IdentitiesOnly=yes "
                "-o ForwardAgent=no -o PermitLocalCommand=no -o ProxyCommand=none "
                "-o ConnectTimeout=15"
            )
            run(
                [
                    "git",
                    *hardened_flags,
                    "fetch",
                    "--no-tags",
                    "--",
                    repo_url,
                    f"refs/heads/{branch}",
                ],
                cwd=dest,
                env=env,
            )
        else:
            raise RuntimeError("Unsupported repository URL")
        run(["git", "-c", "core.hooksPath=/dev/null", "merge-base", "--is-ancestor", sha, "FETCH_HEAD"], cwd=dest)
        run(["git", "-c", "core.hooksPath=/dev/null", "-c", "core.symlinks=false", "checkout", "--detach", sha], cwd=dest)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    return None


def build_dotenv_bytes(cfg: dict) -> bytes:
    b64 = os.environ.get("AOF_ENV_B64", "")
    user_dotenv = base64.b64decode(b64).decode("utf-8") if b64 else ""
    meta = (
        f'AOF_COMMIT_SHA="{cfg["commit_sha"]}"\n'
        f'AOF_RELEASE_ID="{cfg["release_id"]}"\n'
        f'AOF_CONTAINER_PORT="{cfg["container_port"]}"\n'
    )
    return (meta + user_dotenv).encode("utf-8")


def write_secret_file(path: Path, data: bytes) -> None:
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


def ssh_context(cfg: dict):
    key_b64 = os.environ.get("AOF_SSH_KEY_B64", "")
    if not key_b64:
        raise RuntimeError("Missing SSH private key credential")
    key_bytes = base64.b64decode(key_b64)
    if not key_bytes.endswith(b"\n"):
        key_bytes += b"\n"
    tmp_dir = Path(tempfile.mkdtemp(prefix="aof-ssh-"))
    os.chmod(tmp_dir, 0o700)
    key_file = tmp_dir / "id_key"
    kh_file = tmp_dir / "known_hosts"
    write_secret_file(key_file, key_bytes)
    write_secret_file(kh_file, cfg["ssh_known_hosts"].encode("utf-8"))
    base_cmd = [
        "ssh",
        "-i",
        str(key_file),
        "-p",
        str(cfg["ssh_port"]),
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        f"UserKnownHostsFile={kh_file}",
        "-o",
        "ConnectTimeout=15",
        f'{cfg["ssh_user"]}@{cfg["ssh_host"]}',
    ]
    return tmp_dir, base_cmd


def probe_http_or_tcp(host: str, port: int, mode: str, health_path: str, ready_path: str | None) -> str:
    if mode == "TCP":
        with socket.create_connection((host, port), timeout=3):
            return ""
    marker = ""
    with urlopen(f"http://{host}:{port}{health_path}", timeout=3) as resp:
        if not (200 <= resp.status < 300):
            raise RuntimeError(f"Health status {resp.status}")
        marker = resp.headers.get("X-Demo-Data-Marker", "")
    if ready_path:
        with urlopen(f"http://{host}:{port}{ready_path}", timeout=3) as resp:
            if not (200 <= resp.status < 300):
                raise RuntimeError(f"Ready status {resp.status}")
    return marker


def local_external_probe(project: str, compose_path: Path, service: str, cfg: dict) -> str:
    self_img_proc = subprocess.run(
        ["docker", "inspect", "-f", "{{.Config.Image}}", socket.gethostname()],
        text=True,
        capture_output=True,
    )
    probe_img = (
        self_img_proc.stdout.strip()
        if self_img_proc.returncode == 0 and self_img_proc.stdout.strip()
        else "python:3.12-slim"
    )
    port = int(cfg["container_port"])
    mode = cfg["probe_mode"]
    hp = cfg["health_path"]
    rp = cfg["ready_path"]
    inline_py = (
        "import socket, sys\n"
        "from urllib.request import urlopen\n"
        f"port, mode, hp, rp = {port}, {mode!r}, {hp!r}, {rp!r}\n"
        "if mode == 'TCP':\n"
        "    s = socket.create_connection(('127.0.0.1', port), timeout=3); s.close(); print('')\n"
        "else:\n"
        "    r = urlopen(f'http://127.0.0.1:{port}{hp}', timeout=3)\n"
        "    assert 200 <= r.status < 300\n"
        "    m = r.headers.get('X-Demo-Data-Marker', '')\n"
        "    r.close()\n"
        "    if rp:\n"
        "        r2 = urlopen(f'http://127.0.0.1:{port}{rp}', timeout=3)\n"
        "        assert 200 <= r2.status < 300\n"
        "        r2.close()\n"
        "    print(m)\n"
    )
    last_err = "container not ready"
    for _ in range(30):
        ps = subprocess.run(
            [
                "docker",
                "ps",
                "-q",
                "--filter",
                f"label=com.docker.compose.project={project}",
                "--filter",
                f"label=com.docker.compose.service={service}",
            ],
            text=True,
            capture_output=True,
        )
        cids = [line.strip() for line in ps.stdout.splitlines() if line.strip()]
        if cids:
            cid = cids[0]
            running = subprocess.run(
                ["docker", "inspect", "-f", "{{.State.Running}}", cid],
                text=True,
                capture_output=True,
            )
            if running.returncode == 0 and running.stdout.strip() == "true":
                res = subprocess.run(
                    [
                        "docker",
                        "run",
                        "--rm",
                        "--network",
                        f"container:{cid}",
                        "--cap-drop",
                        "ALL",
                        "--security-opt",
                        "no-new-privileges:true",
                        "--entrypoint",
                        "python3",
                        probe_img,
                        "-c",
                        inline_py,
                    ],
                    text=True,
                    capture_output=True,
                )
                if res.returncode == 0:
                    return res.stdout.strip()
                last_err = res.stderr.strip() or res.stdout.strip()
        time.sleep(2)
    raise RuntimeError(f"Entry service '{service}' failed probe: {last_err}")


def remote_ssh_deploy(
    cfg: dict,
    snapshot_dir: Path | None,
    managed_json: str | None,
    snapshot_archive: Path | None = None,
) -> None:
    tmp_dir, ssh_cmd = ssh_context(cfg)
    try:
        rdir = f'{cfg["remote_deploy_dir"]}/releases/{cfg["commit_sha"]}'
        project = cfg["compose_project_name"]
        cfile = "compose.json" if cfg["deploy_mode"] == "MANAGED_IMAGE" else cfg["compose_file"]
        dotenv_bytes = build_dotenv_bytes(cfg)
        built_images: list[str] = []
        run([*ssh_cmd, f"mkdir -p -m 0700 '{rdir}'"])
        if cfg["deploy_mode"] == "MANAGED_IMAGE":
            assert managed_json is not None
            run([*ssh_cmd, f"cat > '{rdir}/compose.json'"], input=managed_json.encode("utf-8"))
        else:
            assert snapshot_dir is not None
            if cfg.get("source_mode") == "SNAPSHOT":
                if snapshot_archive is None or not snapshot_archive.is_file():
                    raise RuntimeError("Verified snapshot archive missing for remote SSH deploy")
                with snapshot_archive.open("rb") as arch_fh:
                    run(
                        [
                            *ssh_cmd,
                            f"tar --no-same-owner --no-same-permissions -xzf - -C '{rdir}'",
                        ],
                        stdin=arch_fh,
                    )
                cpath = (snapshot_dir / cfile).resolve()
                if not cpath.is_relative_to(snapshot_dir.resolve()) or not cpath.is_file():
                    raise RuntimeError(f"Compose file '{cfile}' not found in source snapshot")
                committed_compose = cpath.read_bytes()
            else:
                tar_proc = subprocess.Popen(
                    ["git", "archive", "--format=tar", cfg["commit_sha"]],
                    cwd=snapshot_dir,
                    stdout=subprocess.PIPE,
                )
                assert tar_proc.stdout is not None
                run([*ssh_cmd, f"tar -xf - -C '{rdir}'"], stdin=tar_proc.stdout)
                if tar_proc.wait() != 0:
                    raise RuntimeError("git archive failed")

                committed_compose = subprocess.check_output(
                    ["git", "show", f'{cfg["commit_sha"]}:{cfile}'], cwd=snapshot_dir
                )
            if cfg.get("expected_compose_sha256"):
                import hashlib as _hl
                if _hl.sha256(committed_compose).hexdigest() != cfg["expected_compose_sha256"]:
                    raise RuntimeError("Committed Compose file digest mismatch")
            compose_doc = compose_guard.yaml.safe_load(
                committed_compose.decode("utf-8")
            )
            services_map = (compose_doc.get("services") or {}) if isinstance(compose_doc, dict) else {}
            build_services = [
                str(svc_name)
                for svc_name, svc_cfg in services_map.items()
                if isinstance(svc_cfg, dict) and svc_cfg.get("build")
            ]
            if build_services:
                local_env = snapshot_dir / ".aof.env"
                write_secret_file(local_env, dotenv_bytes)
                try:
                    run(
                        [
                            "docker-compose",
                            "-p",
                            project,
                            "-f",
                            cfile,
                            "--env-file",
                            ".aof.env",
                            "build",
                            *build_services,
                        ],
                        cwd=snapshot_dir,
                    )
                    cfg_out = run(
                        [
                            "docker-compose",
                            "-p",
                            project,
                            "-f",
                            cfile,
                            "--env-file",
                            ".aof.env",
                            "config",
                            "--format",
                            "json",
                        ],
                        cwd=snapshot_dir,
                        text=True,
                        capture_output=True,
                    )
                    resolved = (json.loads(cfg_out.stdout).get("services") or {})
                    for sname in build_services:
                        img = str((resolved.get(sname) or {}).get("image") or f"{project}-{sname}")
                        if img not in built_images:
                            built_images.append(img)
                finally:
                    if local_env.exists():
                        local_env.unlink()

                save_proc = subprocess.Popen(
                    ["docker", "save", *built_images],
                    stdout=subprocess.PIPE,
                )
                assert save_proc.stdout is not None
                gzip_proc = subprocess.Popen(
                    ["gzip", "-1"],
                    stdin=save_proc.stdout,
                    stdout=subprocess.PIPE,
                )
                save_proc.stdout.close()
                assert gzip_proc.stdout is not None
                run([*ssh_cmd, "gunzip | docker load"], stdin=gzip_proc.stdout)
                gzip_proc.stdout.close()
                if save_proc.wait() != 0 or gzip_proc.wait() != 0:
                    raise RuntimeError("Streaming built images over SSH failed")

        run(
            [*ssh_cmd, f"umask 077 && cat > '{rdir}/.aof.env'"],
            input=dotenv_bytes,
        )
        if cfg["deploy_mode"] == "REPO_COMPOSE":
            build_flag = "--no-build" if (built_images or cfg.get("no_build")) else ""
            up_flags = (
                f"-p '{project}' -f '{cfile}' --env-file .aof.env up -d {build_flag} --remove-orphans"
            ).strip()
        else:
            up_flags = f"-p '{project}' -f compose.json --env-file .aof.env up -d app"
        remote_sh = (
            f"set -e; cd '{rdir}'; "
            "trap 'rm -f .aof.env' EXIT; "
            f"if docker compose version >/dev/null 2>&1; then docker compose {up_flags}; "
            f"else docker-compose {up_flags}; fi"
        )
        run([*ssh_cmd, remote_sh])
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def remote_ssh_probe(cfg: dict) -> str:
    tmp_dir, ssh_cmd = ssh_context(cfg)
    try:
        rdir = f'{cfg["remote_deploy_dir"]}/releases/{cfg["commit_sha"]}'
        project = cfg["compose_project_name"]
        service = "app" if cfg["deploy_mode"] == "MANAGED_IMAGE" else cfg["entry_service"]
        port = int(cfg["container_port"])
        mode = cfg["probe_mode"]
        hp = cfg["health_path"]
        rp = cfg["ready_path"]
        remote_py = f"""python3 - <<'PYEOF'
import json, socket, subprocess, sys, time
from urllib.error import HTTPError
from urllib.request import urlopen

project, service = {project!r}, {service!r}
port, mode, hp, rp = {port}, {mode!r}, {hp!r}, {rp!r}

inline_netns_py = (
    "import socket\\n"
    "from urllib.request import urlopen\\n"
    f"port, mode, hp, rp = {{port}}, {{mode!r}}, {{hp!r}}, {{rp!r}}\\n"
    "if mode == 'TCP':\\n"
    "    s = socket.create_connection(('127.0.0.1', port), timeout=3); s.close(); print('')\\n"
    "else:\\n"
    "    r = urlopen(f'http://127.0.0.1:{{port}}{{hp}}', timeout=3)\\n"
    "    assert 200 <= r.status < 300\\n"
    "    m = r.headers.get('X-Demo-Data-Marker', '')\\n"
    "    r.close()\\n"
    "    if rp:\\n"
    "        r2 = urlopen(f'http://127.0.0.1:{{port}}{{rp}}', timeout=3)\\n"
    "        assert 200 <= r2.status < 300\\n"
    "        r2.close()\\n"
    "    print(m)\\n"
)

last_err = "container not running"
for _ in range(30):
    ps = subprocess.run(
        [
            "docker",
            "ps",
            "-q",
            "--filter",
            f"label=com.docker.compose.project={{project}}",
            "--filter",
            f"label=com.docker.compose.service={{service}}",
        ],
        text=True,
        capture_output=True,
    )
    cids = [x.strip() for x in ps.stdout.splitlines() if x.strip()]
    if cids:
        cid = cids[0]
        insp = subprocess.run(["docker", "inspect", cid], text=True, capture_output=True)
        if insp.returncode == 0:
            info = json.loads(insp.stdout)[0]
            if info.get("State", {{}}).get("Running"):
                targets = []
                ports_map = info.get("NetworkSettings", {{}}).get("Ports") or {{}}
                for bindings in (ports_map.get(f"{{port}}/tcp") or []):
                    if bindings.get("HostPort"):
                        targets.append(("127.0.0.1", int(bindings["HostPort"])))
                nets = info.get("NetworkSettings", {{}}).get("Networks") or {{}}
                for net in nets.values():
                    if net.get("IPAddress"):
                        targets.append((net["IPAddress"], port))
                got_http_err = False
                for host_ip, target_port in targets:
                    try:
                        if mode == "TCP":
                            s = socket.create_connection((host_ip, target_port), timeout=5)
                            s.close()
                            print("")
                            sys.exit(0)
                        r = urlopen(f"http://{{host_ip}}:{{target_port}}{{hp}}", timeout=5)
                        if 200 <= r.status < 300:
                            m = r.headers.get("X-Demo-Data-Marker", "")
                            r.close()
                            if rp:
                                r2 = urlopen(f"http://{{host_ip}}:{{target_port}}{{rp}}", timeout=5)
                                if not (200 <= r2.status < 300):
                                    raise RuntimeError(f"ready {{r2.status}}")
                                r2.close()
                            print(m)
                            sys.exit(0)
                    except HTTPError as he:
                        last_err = f"HTTP {{he.code}}"
                        got_http_err = True
                        break
                    except Exception as exc:
                        last_err = str(exc)
                if not got_http_err:
                    res = subprocess.run(
                        [
                            "docker", "run", "--rm",
                            "--network", f"container:{{cid}}",
                            "--cap-drop", "ALL",
                            "--security-opt", "no-new-privileges:true",
                            "--entrypoint", "python3",
                            "python:3.12-slim", "-c", inline_netns_py,
                        ],
                        text=True,
                        capture_output=True,
                    )
                    if res.returncode == 0:
                        print(res.stdout.strip())
                        sys.exit(0)
                    last_err = res.stderr.strip() or res.stdout.strip() or last_err
    time.sleep(2)
sys.stderr.write(f"Remote probe failed: {{last_err}}\\n")
sys.exit(1)
PYEOF"""
        res = run(
            [*ssh_cmd, f"cd '{rdir}' && {remote_py}"],
            text=True,
            capture_output=True,
        )
        return res.stdout.strip()
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def main() -> None:
    action = sys.argv[1]
    cfg = json.loads(Path("aof_spec.json").read_text(encoding="utf-8"))
    project = cfg["compose_project_name"]
    snapshot_dir = Path("/tmp/aof-releases") / project / cfg["commit_sha"]
    managed_json = (
        Path("compose.json").read_text(encoding="utf-8")
        if cfg["deploy_mode"] == "MANAGED_IMAGE"
        else None
    )
    snapshot_archive: Path | None = None
    try:
        if action == "deploy" and cfg["deploy_mode"] == "REPO_COMPOSE":
            snapshot_archive = checkout_snapshot(cfg, snapshot_dir)
            compose_path = (snapshot_dir / cfg["compose_file"]).resolve()
            if not compose_path.is_relative_to(snapshot_dir.resolve()) or not compose_path.is_file():
                raise RuntimeError(f"Compose file '{cfg['compose_file']}' not found at commit")
            compose_bytes = compose_path.read_bytes()
            if cfg.get("expected_compose_sha256"):
                import hashlib as _hl
                if _hl.sha256(compose_bytes).hexdigest() != cfg["expected_compose_sha256"]:
                    raise RuntimeError("Compose file digest does not match authorized release snapshot")
            compose_guard.validate_repo_compose(
                compose_bytes.decode("utf-8"),
                cfg["entry_service"],
                cfg["allowed_bind_prefixes"],
                require_digest_locked=bool(cfg.get("no_build")),
            )
        if action == "deploy":
            if cfg["target_type"] == "REMOTE_SSH_COMPOSE":
                remote_ssh_deploy(cfg, snapshot_dir, managed_json, snapshot_archive=snapshot_archive)
            elif cfg["deploy_mode"] == "REPO_COMPOSE":
                env_path = snapshot_dir / ".aof.env"
                write_secret_file(env_path, build_dotenv_bytes(cfg))
                try:
                    build_opt = "--no-build" if cfg.get("no_build") else "--build"
                    run(
                        [
                            "docker-compose",
                            "-p",
                            project,
                            "-f",
                            cfg["compose_file"],
                            "--env-file",
                            ".aof.env",
                            "up",
                            "-d",
                            build_opt,
                            "--remove-orphans",
                        ],
                        cwd=snapshot_dir,
                    )
                finally:
                    if env_path.exists():
                        env_path.unlink()
            else:
                env_path = Path(".aof.env")
                write_secret_file(env_path, build_dotenv_bytes(cfg))
                try:
                    run(
                        [
                            "docker-compose",
                            "-p",
                            project,
                            "-f",
                            "compose.json",
                            "--env-file",
                            ".aof.env",
                            "up",
                            "-d",
                            "app",
                        ]
                    )
                finally:
                    if env_path.exists():
                        env_path.unlink()
        elif action == "verify":
            if cfg["target_type"] == "REMOTE_SSH_COMPOSE":
                marker = remote_ssh_probe(cfg)
            elif cfg["deploy_mode"] == "REPO_COMPOSE":
                marker = local_external_probe(
                    project, snapshot_dir / cfg["compose_file"], cfg["entry_service"], cfg
                )
            else:
                marker = local_external_probe(project, Path("compose.json").resolve(), "app", cfg)
            Path("marker.txt").write_text(marker + "\n", encoding="utf-8")
    finally:
        if snapshot_archive is not None and snapshot_archive.exists():
            snapshot_archive.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
'''


class JenkinsComposeDeploymentAdapter(JenkinsAdapter):
    """Each immutable release gets a platform-generated job on the trusted target."""

    def _expected_controller(self, ctx, token: str) -> str | None:
        with self.sessions() as db:
            return db.scalar(
                select(Release.controller_identity_sha256).where(
                    Release.workspace_id == ctx.workspace_id,
                    Release.client_run_token == token,
                )
            )

    def _binding(self, ctx, token):
        with self.sessions() as db:
            identifier = db.scalar(
                select(Release.id).where(
                    Release.workspace_id == ctx.workspace_id,
                    Release.client_run_token == token,
                )
            )
        if not identifier:
            raise CIUnavailable("Unknown deployment token")
        return f"aof-cd-{UUID(identifier).hex}", ""

    def _sync_secret_b64(
        self,
        ctx,
        client,
        cred_id: str | None,
        expected_kind: str,
        prefix: str,
        transform=None,
    ) -> str | None:
        if not cred_id:
            return None
        with self.sessions() as db:
            row = db.execute(
                select(Credential.ciphertext, Credential.key_version).where(
                    Credential.workspace_id == ctx.workspace_id,
                    Credential.id == cred_id,
                    Credential.kind == expected_kind,
                )
            ).one_or_none()
            if not row:
                raise DispatchRejected(f"Deployment {expected_kind} credential unavailable")
            raw_bytes = self.secrets.open(ctx, cred_id, SealedSecret(*row)).get_secret_value()
        if transform is not None:
            raw_bytes = transform(raw_bytes)
        b64_payload = base64.b64encode(raw_bytes).decode("ascii")
        jcred_id = f"aof-{prefix}-{UUID(ctx.workspace_id).hex[:8]}-{UUID(cred_id).hex[:12]}"
        xml = credential_xml(
            jcred_id,
            "aof",
            b64_payload,
            f"AgentOpsFlow {expected_kind} secret for deployment",
        )
        cfg_path = f"credentials/store/system/domain/_/credential/{jcred_id}/config.xml"
        existing = client.get(cfg_path)
        if existing.status_code == 404:
            client.post(
                "credentials/store/system/domain/_/createCredentials",
                content=xml,
                headers={"Content-Type": "application/xml"},
            ).raise_for_status()
        else:
            existing.raise_for_status()
            client.post(
                cfg_path, content=xml, headers={"Content-Type": "application/xml"}
            ).raise_for_status()
        return jcred_id

    def _render_standard_managed_script(self, spec: ComposeReleaseSpec) -> str:
        encoded = base64.b64encode(manifest(spec).encode()).decode()
        deploy_command = " ".join(compose_command(spec, wait=False))
        verify_command = " ".join(compose_command(spec, recreate=False))
        port = int(spec.container_port)
        hp = spec.health_path or "/health"
        marker_cmd = (
            f'docker compose -p {spec.compose_project_name} -f compose.json exec -T app '
            f'python -c "from urllib.request import urlopen; '
            f"r=urlopen('http://127.0.0.1:{port}{hp}',timeout=2); "
            f'print(r.headers.get(\'X-Demo-Data-Marker\',\'\'))" > marker.txt || true'
            if spec.probe_mode == "HTTP"
            else ": > marker.txt"
        )
        return f"""pipeline {{
    agent {{ label 'trusted-cd' }}
    options {{
        skipDefaultCheckout()
        timeout(time: 5, unit: 'MINUTES')
    }}
    parameters {{
        string(name: 'CLIENT_RUN_TOKEN', defaultValue: '', trim: true)
    }}
    stages {{
        stage('deploy') {{
            steps {{
                deleteDir()
                writeFile file: 'compose.json', text: '{encoded}', encoding: 'Base64'
                sh '{deploy_command}'
            }}
        }}
        stage('verify-health') {{
            steps {{
                sh '{verify_command}'
                sh '''{marker_cmd}'''
                archiveArtifacts artifacts: 'marker.txt', allowEmptyArchive: true
            }}
        }}
    }}
    post {{
        always {{
            cleanWs(deleteDirs: true, disableDeferredWipeout: true)
        }}
    }}
}}"""

    def _render_extended_script(
        self,
        spec: ComposeReleaseSpec,
        git_binding: GitCheckoutBinding,
        env_jcred: str | None,
        ssh_jcred: str | None,
        *,
        workspace_id: str,
    ) -> str:
        guard_b64 = base64.b64encode(
            inspect.getsource(compose_guard).encode("utf-8")
        ).decode("ascii")
        driver_b64 = base64.b64encode(WORKER_DRIVER_PY.encode("utf-8")).decode("ascii")
        cfg_payload = {
            "release_id": spec.release_id,
            "workspace_id": workspace_id,
            "compose_project_name": spec.compose_project_name,
            "commit_sha": spec.commit_sha,
            "deploy_mode": spec.deploy_mode,
            "target_type": spec.target_type,
            "compose_file": spec.compose_file,
            "entry_service": spec.entry_service,
            "container_port": int(spec.container_port),
            "probe_mode": spec.probe_mode,
            "health_path": spec.health_path,
            "ready_path": spec.ready_path,
            "source_mode": spec.source_mode,
            "source_snapshot_id": spec.source_snapshot_id,
            "repository_url": spec.repository_url,
            "branch": spec.branch,
            "git_auth_mode": git_binding.auth_mode,
            "git_ssh_known_hosts": git_binding.ssh_known_hosts,
            "git_ca_bundle_pem": git_binding.ca_bundle_pem,
            "allowed_bind_prefixes": list(spec.allowed_bind_prefixes),
            "ssh_host": spec.ssh_host,
            "ssh_port": int(spec.ssh_port),
            "ssh_user": spec.ssh_user,
            "ssh_known_hosts": spec.ssh_known_hosts,
            "remote_deploy_dir": spec.remote_deploy_dir,
            "expected_compose_sha256": spec.expected_compose_sha256,
            "no_build": bool(spec.no_build),
        }
        spec_b64 = base64.b64encode(
            json.dumps(cfg_payload).encode("utf-8")
        ).decode("ascii")
        managed_write = ""
        if spec.deploy_mode == "MANAGED_IMAGE":
            m_b64 = base64.b64encode(manifest(spec).encode("utf-8")).decode("ascii")
            managed_write = (
                f"writeFile file: 'compose.json', text: '{m_b64}', encoding: 'Base64'\n                "
            )
        bindings: list[str] = []
        if git_binding.auth_mode == "HTTP_ASKPASS" and git_binding.jcred_id:
            bindings.append(
                f"usernamePassword(credentialsId: '{git_binding.jcred_id}', usernameVariable: 'AOF_GIT_USER', passwordVariable: 'AOF_GIT_PASS')"
            )
        elif git_binding.auth_mode == "SSH_KEY" and git_binding.jcred_id:
            bindings.append(
                f"string(credentialsId: '{git_binding.jcred_id}', variable: 'AOF_GIT_SSH_KEY_B64')"
            )
        if env_jcred:
            bindings.append(
                f"usernamePassword(credentialsId: '{env_jcred}', usernameVariable: 'AOF_ENV_U', passwordVariable: 'AOF_ENV_B64')"
            )
        if ssh_jcred:
            bindings.append(
                f"usernamePassword(credentialsId: '{ssh_jcred}', usernameVariable: 'AOF_SSH_U', passwordVariable: 'AOF_SSH_KEY_B64')"
            )
        deploy_step = "sh 'python3 driver.py deploy'"
        verify_step = "sh 'python3 driver.py verify'"
        if bindings:
            joined = ", ".join(bindings)
            deploy_step = f"withCredentials([{joined}]) {{\n                    {deploy_step}\n                }}"
        if ssh_jcred:
            ssh_only = f"usernamePassword(credentialsId: '{ssh_jcred}', usernameVariable: 'AOF_SSH_U', passwordVariable: 'AOF_SSH_KEY_B64')"
            verify_step = f"withCredentials([{ssh_only}]) {{\n                    {verify_step}\n                }}"
        extra_params = (
            "\n        password(name: 'AOF_SNAPSHOT_FETCH_TOKEN', defaultValue: '', description: 'One-time source snapshot fetch token')"
            if spec.source_mode == "SNAPSHOT"
            else ""
        )
        return f"""pipeline {{
    agent {{ label 'trusted-cd' }}
    options {{
        skipDefaultCheckout()
        timeout(time: 30, unit: 'MINUTES')
    }}
    parameters {{
        string(name: 'CLIENT_RUN_TOKEN', defaultValue: '', trim: true){extra_params}
    }}
    stages {{
        stage('deploy') {{
            steps {{
                deleteDir()
                writeFile file: 'compose_guard.py', text: '{guard_b64}', encoding: 'Base64'
                writeFile file: 'driver.py', text: '{driver_b64}', encoding: 'Base64'
                writeFile file: 'aof_spec.json', text: '{spec_b64}', encoding: 'Base64'
                {managed_write}{deploy_step}
            }}
        }}
        stage('verify-health') {{
            steps {{
                {verify_step}
                archiveArtifacts artifacts: 'marker.txt', allowEmptyArchive: true
            }}
        }}
    }}
    post {{
        always {{
            cleanWs(deleteDirs: true, disableDeferredWipeout: true)
        }}
    }}
}}"""

    def _prepare_extended_script(
        self, ctx, client, spec: ComposeReleaseSpec
    ) -> tuple[str, list[str], dict[str, str]]:
        if spec.deploy_mode == "REPO_COMPOSE" and spec.source_mode == "SNAPSHOT":
            if not spec.source_snapshot_id or not spec.snapshot_fetch_token:
                raise DispatchRejected("Snapshot deployment missing snapshot grant token")
            git_binding = GitCheckoutBinding()
        elif spec.deploy_mode == "REPO_COMPOSE" and spec.project_id:
            git_binding = self.sync_git_checkout_binding(ctx, client, spec.project_id)
        else:
            git_binding = GitCheckoutBinding()

        def _parse_env_bundle(raw: bytes) -> bytes:
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("env_bundle must be a JSON object")
            return format_dotenv(parsed).encode("utf-8")

        env_jcred = self._sync_secret_b64(
            ctx,
            client,
            spec.env_credential_id,
            "env_bundle",
            "env",
            transform=_parse_env_bundle,
        )
        ssh_jcred = (
            self._sync_secret_b64(
                ctx, client, spec.ssh_credential_id, "ssh", "ssh"
            )
            if spec.target_type == "REMOTE_SSH_COMPOSE"
            else None
        )
        script = self._render_extended_script(
            spec,
            git_binding,
            env_jcred,
            ssh_jcred,
            workspace_id=ctx.workspace_id,
        )
        param_names = ["CLIENT_RUN_TOKEN"]
        extra_build_params: dict[str, str] = {}
        if spec.source_mode == "SNAPSHOT":
            assert spec.snapshot_fetch_token is not None
            param_names.append("AOF_SNAPSHOT_FETCH_TOKEN")
            extra_build_params["AOF_SNAPSHOT_FETCH_TOKEN"] = spec.snapshot_fetch_token
        return script, param_names, extra_build_params

    def start(self, ctx, spec: ReleaseSpec, client_run_token: str) -> ExecutionRef:
        if not isinstance(spec, ComposeReleaseSpec):
            raise DispatchRejected("Incomplete target specification")
        job, _ = self._binding(ctx, client_run_token)
        use_standard = (
            spec.deploy_mode == "MANAGED_IMAGE"
            and spec.target_type == "LOCAL_COMPOSE"
            and not spec.env_credential_id
        )
        submitting = False
        expected_ctrl = self._expected_controller(ctx, client_run_token)
        try:
            with self._client(
                ctx,
                mutate=True,
                expected_controller=expected_ctrl,
                require_controller=True,
            ) as client:
                agent = client.get("computer/trusted-cd-1/api/json")
                if agent.status_code == 200 and agent.json().get("offline") is True:
                    raise DispatchRejected(
                        "Trusted CD agent is offline; enable Compose profile cd"
                    )
                if use_standard:
                    script = self._render_standard_managed_script(spec)
                    param_names = ["CLIENT_RUN_TOKEN"]
                    build_params = {"CLIENT_RUN_TOKEN": client_run_token}
                else:
                    script, param_names, extra_build_params = (
                        self._prepare_extended_script(ctx, client, spec)
                    )
                    build_params = {
                        "CLIENT_RUN_TOKEN": client_run_token,
                        **extra_build_params,
                    }
                xml = ET.fromstring(job_xml(script, param_names))
                node = xml.find("assignedNode")
                assert node is not None
                node.text = "trusted-cd"
                config = client.get(f"job/{job}/config.xml")
                if config.status_code == 404:
                    client.post(
                        "createItem",
                        params={"name": job},
                        content=ET.tostring(xml),
                        headers={"Content-Type": "application/xml"},
                    ).raise_for_status()
                else:
                    config.raise_for_status()
                    raise DispatchRejected("Deployment job already exists")
                submitting = True
                response = client.post(
                    f"job/{job}/buildWithParameters",
                    data=build_params,
                )
                if 400 <= response.status_code < 500:
                    raise DispatchRejected("Deployment rejected")
                response.raise_for_status()
                queue = (
                    response.headers.get("Location", "").rstrip("/").rsplit("/", 1)[-1]
                )
                if not queue.isdecimal():
                    raise UnknownOutcome("Queue acknowledgement unavailable")
                ctrl = getattr(client, "_aof_controller_identity", None)
                return ExecutionRef(job, client_run_token, queue, None, controller_identity_sha256=ctrl)
        except DispatchRejected:
            raise
        except CIUnavailable as exc:
            if submitting:
                raise UnknownOutcome(
                    "Deployment submission requires reconciliation"
                ) from exc
            raise DispatchRejected("Deployment job provisioning failed") from exc
        except (ValueError, TypeError, KeyError, AttributeError, UnicodeDecodeError) as exc:
            if submitting:
                raise UnknownOutcome(
                    "Deployment submission requires reconciliation"
                ) from exc
            raise DispatchRejected("Invalid deployment credential or configuration") from exc

    def observe(self, ctx, ref):
        observation = super().observe(ctx, ref)
        if observation.status in {"QUEUED", "RUNNING"}:
            if any(
                s["stage_key"] == "deploy" and s["status"] == "SUCCEEDED"
                for s in observation.stages
            ):
                return DeploymentSnapshot("VERIFYING_HEALTH", None, None)
            return DeploymentSnapshot(observation.status, None, None)
        if observation.status == "ABORTED" and observation.ref.build_number is None:
            return DeploymentSnapshot("FAILED", None, None)
        verified = observation.status == "SUCCESS" and any(
            s["stage_key"] == "verify-health" and s["status"] == "SUCCEEDED"
            for s in observation.stages
        )
        health: dict[str, object] = {"passed": verified}
        if verified:
            job, _ = self._binding(ctx, ref.client_run_token)
            build = observation.ref
            expected_ctrl = build.controller_identity_sha256 or self._expected_controller(ctx, ref.client_run_token)
            path = f"job/{job}/{build.build_number}/artifact/marker.txt"
            with self._client(ctx, expected_controller=expected_ctrl, require_controller=True) as client, client.stream("GET", path) as response:
                if response.status_code != 404:
                    health["data_marker"] = (
                        bounded(response, 1024)
                        .decode("utf8", errors="replace")
                        .strip()
                    )
        return DeploymentSnapshot(
            "HEALTHY" if verified else "DEGRADED",
            {"passed": verified},
            health,
        )
