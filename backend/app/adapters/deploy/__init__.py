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


_CUTOVER_ENGINE_SRC = r"""
import json as _ce_json
import os as _ce_os
import re as _ce_re
import subprocess as _ce_sp
import sys as _ce_sys
import time as _ce_time
from pathlib import Path as _ce_Path

_CE_SAFE_SVC_RE = _ce_re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,119}$")
_CE_KV_SECRET_RE = _ce_re.compile(
    r"(?i)\b(PGPASSWORD|MYSQL_PWD|PASSWORD|PASSWD|SECRET|TOKEN|API_KEY)=([^\s'\"&]+)"
)
_CE_DSN_SECRET_RE = _ce_re.compile(r"://([^:/\s]+):([^@\s]+)@")

_PG_DUMP_SH = (
    'set -eu; '
    'u="${POSTGRES_USER:-postgres}"; '
    'd="${POSTGRES_DB:-$u}"; '
    'if [ -n "${POSTGRES_PASSWORD_FILE:-}" ] && [ -f "$POSTGRES_PASSWORD_FILE" ]; then '
    'export PGPASSWORD="$(cat "$POSTGRES_PASSWORD_FILE")"; '
    'elif [ -n "${POSTGRES_PASSWORD:-}" ]; then '
    'export PGPASSWORD="$POSTGRES_PASSWORD"; '
    'fi; '
    'exec pg_dump -U "$u" -d "$d" --no-owner --no-acl'
)

_MYSQL_DUMP_SH = (
    'set -eu; '
    'if command -v mariadb-dump >/dev/null 2>&1; then bin=mariadb-dump; else bin=mysqldump; fi; '
    'db="${MYSQL_DATABASE:-${MARIADB_DATABASE:-}}"; '
    'if [ -n "${MYSQL_ROOT_PASSWORD_FILE:-}" ] && [ -f "$MYSQL_ROOT_PASSWORD_FILE" ]; then '
    'u="root"; export MYSQL_PWD="$(cat "$MYSQL_ROOT_PASSWORD_FILE")"; '
    'elif [ -n "${MARIADB_ROOT_PASSWORD_FILE:-}" ] && [ -f "$MARIADB_ROOT_PASSWORD_FILE" ]; then '
    'u="root"; export MYSQL_PWD="$(cat "$MARIADB_ROOT_PASSWORD_FILE")"; '
    'elif [ -n "${MYSQL_ROOT_PASSWORD:-}" ]; then '
    'u="root"; export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"; '
    'elif [ -n "${MARIADB_ROOT_PASSWORD:-}" ]; then '
    'u="root"; export MYSQL_PWD="$MARIADB_ROOT_PASSWORD"; '
    'else '
    'u="${MYSQL_USER:-${MARIADB_USER:-root}}"; '
    'if [ -n "${MYSQL_PASSWORD_FILE:-}" ] && [ -f "$MYSQL_PASSWORD_FILE" ]; then '
    'export MYSQL_PWD="$(cat "$MYSQL_PASSWORD_FILE")"; '
    'elif [ -n "${MARIADB_PASSWORD_FILE:-}" ] && [ -f "$MARIADB_PASSWORD_FILE" ]; then '
    'export MYSQL_PWD="$(cat "$MARIADB_PASSWORD_FILE")"; '
    'else '
    'export MYSQL_PWD="${MYSQL_PASSWORD:-${MARIADB_PASSWORD:-}}"; '
    'fi; '
    'fi; '
    'if [ -n "$db" ]; then exec "$bin" --single-transaction -u "$u" "$db"; '
    'else exec "$bin" --single-transaction --all-databases -u "$u"; fi'
)


def _extract_dotenv_secrets(dotenv_bytes: bytes) -> list[str]:
    text = dotenv_bytes.decode("utf-8", errors="ignore")
    found: set[str] = set()
    skip_keys = {"AOF_COMMIT_SHA", "AOF_RELEASE_ID", "AOF_CONTAINER_PORT"}
    for line in text.splitlines():
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        if key in skip_keys:
            continue
        val = v.strip()
        if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
            val = (
                val[1:-1]
                .replace('\\"', '"')
                .replace("\\$", "$")
                .replace("\\n", "\n")
                .replace("\\\\", "\\")
            )
        if len(val) >= 6 and any(
            tok in key.upper()
            for tok in ("PASS", "SECRET", "TOKEN", "KEY", "DSN", "URL", "AUTH", "PWD")
        ):
            found.add(val)
        for m in _CE_DSN_SECRET_RE.finditer(val):
            if len(m.group(2)) >= 4:
                found.add(m.group(2))
    return sorted(found, key=len, reverse=True)


def _redact_error_tail(text: str, secrets: list[str] | tuple[str, ...] = ()) -> str:
    cleaned = text or ""
    for sec in secrets:
        if sec:
            cleaned = cleaned.replace(sec, "********")
    cleaned = _CE_KV_SECRET_RE.sub(r"\1=********", cleaned)
    cleaned = _CE_DSN_SECRET_RE.sub(r"://\1:********@", cleaned)
    return cleaned.strip()[-400:]


def _compose_base_argv(
    compose_bin: list[str],
    project: str,
    compose_file: str,
    *,
    has_override: bool = False,
    profiles: list[str] | tuple[str, ...] = (),
) -> list[str]:
    argv = [*compose_bin, "-p", project, "-f", compose_file]
    if has_override:
        argv.extend(["-f", ".aof-override.yml"])
    for prof in profiles:
        argv.extend(["--profile", prof])
    argv.extend(["--env-file", ".aof.env"])
    return argv


def _is_compose_service_running(project: str, service: str) -> bool:
    ps = _ce_sp.run(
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
    if ps.returncode != 0:
        return False
    cids = [line.strip() for line in ps.stdout.splitlines() if line.strip()]
    if not cids:
        return False
    insp = _ce_sp.run(["docker", "inspect", cids[0]], text=True, capture_output=True)
    if insp.returncode != 0:
        return False
    try:
        info = _ce_json.loads(insp.stdout)[0]
    except (ValueError, IndexError, TypeError):
        return False
    state = (info.get("State") or {}) if isinstance(info, dict) else {}
    return bool(state.get("Running")) and not bool(state.get("Restarting"))


def _inspect_service_readiness(project: str, svc: str) -> tuple[bool, str]:
    ps = _ce_sp.run(
        [
            "docker",
            "ps",
            "-a",
            "-q",
            "--filter",
            f"label=com.docker.compose.project={project}",
            "--filter",
            f"label=com.docker.compose.service={svc}",
        ],
        text=True,
        capture_output=True,
    )
    cids = (
        [line.strip() for line in ps.stdout.splitlines() if line.strip()]
        if ps.returncode == 0
        else []
    )
    if not cids:
        return False, "container_not_found"
    insp = _ce_sp.run(["docker", "inspect", cids[0]], text=True, capture_output=True)
    if insp.returncode != 0:
        return False, "inspect_failed"
    try:
        info = _ce_json.loads(insp.stdout)[0]
    except (ValueError, IndexError, TypeError):
        return False, "inspect_malformed"
    state = (info.get("State") or {}) if isinstance(info, dict) else {}
    status = str(state.get("Status") or "").lower()
    running = bool(state.get("Running"))
    restarting = bool(state.get("Restarting"))
    exit_code = state.get("ExitCode")
    if status in ("exited", "dead") or (
        not running and status not in ("created", "") and not restarting
    ):
        raise RuntimeError(
            f"Infrastructure service '{svc}' exited before migration "
            f"(status={status or 'stopped'}, exit_code={exit_code})"
        )
    health = state.get("Health")
    if isinstance(health, dict) and health.get("Status"):
        h_status = str(health["Status"]).lower()
        if h_status == "healthy" and running and not restarting:
            return True, "healthy"
        return False, f"health={h_status}"
    if running and not restarting:
        return True, "running"
    return False, f"status={status or 'starting'}, restarting={restarting}"


def _wait_for_infra_services(project: str, infra_services: list[str]) -> None:
    if not infra_services:
        return
    timeout_s = max(
        0.1, float(_ce_os.environ.get("AOF_INFRA_WAIT_TIMEOUT_SECONDS", "45"))
    )
    poll_s = max(
        0.02, float(_ce_os.environ.get("AOF_INFRA_POLL_INTERVAL_SECONDS", "1.0"))
    )
    deadline = _ce_time.monotonic() + timeout_s
    while True:
        pending: dict[str, str] = {}
        for svc in infra_services:
            ready, reason = _inspect_service_readiness(project, svc)
            if not ready:
                pending[svc] = reason
        if not pending:
            return
        now = _ce_time.monotonic()
        if now >= deadline:
            details = ", ".join(f"{k} ({v})" for k, v in pending.items())
            raise RuntimeError(
                f"Infrastructure service(s) failed readiness check within {timeout_s:g}s: {details}"
            )
        _ce_time.sleep(min(poll_s, max(0.01, deadline - now)))


def _run_rdbms_dump(
    compose_base: list[str],
    btype: str,
    bpath: str,
    ts: int,
    backup_dir: _ce_Path,
    compose_dir: _ce_Path,
    secrets: list[str],
) -> tuple[str | None, int, str]:
    if not _CE_SAFE_SVC_RE.fullmatch(bpath):
        raise RuntimeError(f"Invalid DB service name for {btype}: '{bpath}'")
    backup_dir.mkdir(parents=True, exist_ok=True)
    try:
        _ce_os.chmod(backup_dir, 0o700)
    except OSError:
        pass
    sql_path = backup_dir / f"{btype}-{bpath}-{ts}.sql"
    dump_sh = _PG_DUMP_SH if btype == "POSTGRES_DUMP" else _MYSQL_DUMP_SH
    fd = _ce_os.open(
        str(sql_path), _ce_os.O_WRONLY | _ce_os.O_CREAT | _ce_os.O_TRUNC, 0o600
    )
    with _ce_os.fdopen(fd, "wb") as out_fh:
        proc = _ce_sp.run(
            [*compose_base, "exec", "-T", bpath, "sh", "-c", dump_sh],
            cwd=compose_dir,
            stdout=out_fh,
            stderr=_ce_sp.PIPE,
        )
    try:
        _ce_os.chmod(sql_path, 0o600)
    except OSError:
        pass
    if proc.returncode != 0:
        sql_path.unlink(missing_ok=True)
        err_text = (proc.stderr or b"").decode("utf-8", errors="replace")
        return None, proc.returncode, _redact_error_tail(err_text, secrets)
    return f"{btype.lower()}:{sql_path}", 0, ""


def _orchestrate_pre_deploy_migration(
    *,
    mig: dict | None,
    project: str,
    deploy_mode: str,
    compose_base: list[str],
    compose_dir: _ce_Path,
    backup_dir: _ce_Path,
    infra_services: list[str],
    no_build_infra: bool,
    skip_mig_build: bool,
    secrets: list[str],
    runner,
    result_writer,
) -> dict | None:
    if not isinstance(mig, dict) or not mig.get("enabled"):
        return None
    started = _ce_time.monotonic()
    service = str(mig["service"])
    argv = [str(x) for x in (mig.get("command") or [])]
    timeout_s = max(10, min(600, int(mig.get("timeout_seconds") or 120)))
    do_backup = bool(
        mig.get("backup_before_run")
        and mig.get("backup_target_type")
        and mig.get("backup_target_type") != "NONE"
    )
    btype = str(mig.get("backup_target_type") or "NONE") if do_backup else "NONE"
    bpath = str(mig.get("backup_target_path") or "").strip() if do_backup else ""

    db_was_running_prior = False
    if btype in ("POSTGRES_DUMP", "MYSQL_DUMP"):
        if not _CE_SAFE_SVC_RE.fullmatch(bpath):
            raise RuntimeError(f"Invalid backup DB service name '{bpath}'")
        db_was_running_prior = _is_compose_service_running(project, bpath)

    if deploy_mode == "REPO_COMPOSE" and infra_services:
        infra_up = [
            *compose_base,
            "up",
            "-d",
            *(["--no-build"] if no_build_infra else []),
            *infra_services,
        ]
        runner(infra_up, cwd=compose_dir)
        _wait_for_infra_services(project, infra_services)

    if deploy_mode == "REPO_COMPOSE" and not skip_mig_build:
        runner([*compose_base, "build", service], cwd=compose_dir)

    backup_ref = None
    if do_backup:
        backup_dir.mkdir(parents=True, exist_ok=True)
        ts = int(_ce_time.time())
        if btype == "SQLITE_PATH":
            bak_file = f"{bpath}.aof-bak-{ts}"
            py_bak = (
                "import os, sqlite3, sys; "
                "src, dst = sys.argv[1], sys.argv[2]; "
                "os.path.exists(src) or sys.exit(0); "
                "s = sqlite3.connect(src); d = sqlite3.connect(dst); "
                "s.backup(d); d.close(); s.close()"
            )
            runner(
                [
                    *compose_base,
                    "run",
                    "--rm",
                    "--no-deps",
                    "-T",
                    service,
                    "python3",
                    "-c",
                    py_bak,
                    bpath,
                    bak_file,
                ],
                cwd=compose_dir,
            )
            backup_ref = f"sqlite-wal-backup:{bak_file}"
        elif btype == "VOLUME_DIR":
            bak_tar = f"{bpath.rstrip('/')}.aof-bak-{ts}.tar.gz"
            runner(
                [
                    *compose_base,
                    "run",
                    "--rm",
                    "--no-deps",
                    "-T",
                    service,
                    "tar",
                    "-czf",
                    bak_tar,
                    "-C",
                    bpath,
                    ".",
                ],
                cwd=compose_dir,
            )
            backup_ref = f"volume-tar:{bak_tar}"
        elif btype in ("POSTGRES_DUMP", "MYSQL_DUMP"):
            if not db_was_running_prior:
                backup_ref = f"initial-empty-skip:{btype.lower()}:{bpath}:{ts}"
            else:
                backup_ref, dump_rc, dump_err = _run_rdbms_dump(
                    compose_base, btype, bpath, ts, backup_dir, compose_dir, secrets
                )
                if dump_rc != 0:
                    elapsed_ms = int((_ce_time.monotonic() - started) * 1000)
                    fail_summary = {
                        "status": "FAILED",
                        "command_sha256": mig.get("command_sha256"),
                        "duration_ms": elapsed_ms,
                        "backup_ref": None,
                        "exit_code": dump_rc,
                    }
                    result_writer(fail_summary)
                    raise RuntimeError(
                        f"Pre-migration {btype} backup for '{bpath}' failed "
                        f"(exit {dump_rc}); cutover aborted: {dump_err}"
                    )

    res = _ce_sp.run(
        [*compose_base, "run", "--rm", "--no-deps", "-T", service, *argv],
        cwd=compose_dir,
        text=True,
        capture_output=True,
        timeout=timeout_s,
    )
    elapsed_ms = int((_ce_time.monotonic() - started) * 1000)
    summary = {
        "status": "SUCCEEDED" if res.returncode == 0 else "FAILED",
        "command_sha256": mig.get("command_sha256"),
        "duration_ms": elapsed_ms,
        "backup_ref": backup_ref,
        "exit_code": res.returncode,
    }
    result_writer(summary)
    if res.returncode != 0:
        combined = f"{res.stderr or ''}\n{res.stdout or ''}"
        err = _redact_error_tail(combined, secrets)
        raise RuntimeError(
            f"Pre-deploy migration failed (exit {res.returncode}); cutover aborted: {err}"
        )
    return summary


def _resolve_remote_compose_bin() -> list[str]:
    probe = _ce_sp.run(["docker", "compose", "version"], capture_output=True)
    if probe.returncode == 0:
        return ["docker", "compose"]
    return ["docker-compose"]


def _execute_remote_cutover(payload: dict) -> None:
    rdir = _ce_Path(payload["rdir"])
    env_file = rdir / ".aof.env"
    ovr_file = rdir / ".aof-override.yml"
    try:
        compose_bin = _resolve_remote_compose_bin()
        compose_base = _compose_base_argv(
            compose_bin,
            payload["project"],
            payload["compose_file"],
            has_override=bool(payload.get("has_override")),
            profiles=payload.get("compose_profiles") or [],
        )

        def _remote_runner(cmd, **kwargs):
            return _ce_sp.run(cmd, check=True, **kwargs)

        def _remote_writer(summary: dict) -> None:
            _ce_sys.stdout.write("AOF_MIGRATION_RESULT:" + _ce_json.dumps(summary) + "\n")
            _ce_sys.stdout.flush()

        _orchestrate_pre_deploy_migration(
            mig=payload.get("pre_deploy_migration"),
            project=payload["project"],
            deploy_mode=payload["deploy_mode"],
            compose_base=compose_base,
            compose_dir=rdir,
            backup_dir=_ce_Path(payload["backup_dir"]),
            infra_services=payload.get("infra_services") or [],
            no_build_infra=bool(payload.get("no_build_up")),
            skip_mig_build=True,
            secrets=payload.get("secrets") or [],
            runner=_remote_runner,
            result_writer=_remote_writer,
        )
        if payload["deploy_mode"] == "REPO_COMPOSE":
            up_cmd = [*compose_base, "up", "-d"]
            if payload.get("no_build_up"):
                up_cmd.append("--no-build")
            up_cmd.append("--remove-orphans")
            up_cmd.extend(payload.get("selected_services") or [])
        else:
            up_cmd = [*compose_base, "up", "-d", "app"]
        _remote_runner(up_cmd, cwd=rdir)
    finally:
        env_file.unlink(missing_ok=True)
        ovr_file.unlink(missing_ok=True)
"""

exec(_CUTOVER_ENGINE_SRC, globals())


def _parse_compose_options(cfg: dict) -> tuple[list[str], list[str], dict[str, str]]:
    if cfg.get("deploy_mode") != "REPO_COMPOSE":
        return [], [], {}
    raw = cfg.get("compose_options")
    if not isinstance(raw, dict):
        return [], [], {}
    selected: list[str] = []
    for item in raw.get("selected_services") or []:
        svc = compose_guard.validate_service_name(str(item))
        if svc not in selected:
            selected.append(svc)
    profiles: list[str] = []
    for item in raw.get("compose_profiles") or []:
        prof = compose_guard.validate_compose_profile(str(item))
        if prof not in profiles:
            profiles.append(prof)
    overrides: dict[str, str] = {}
    require_digest = bool(cfg.get("no_build"))
    for k, v in (raw.get("image_overrides") or {}).items():
        svc = compose_guard.validate_service_name(str(k))
        overrides[svc] = compose_guard.validate_image_override_ref(
            str(v), require_digest=require_digest
        )
    return selected, profiles, dict(sorted(overrides.items()))


def _migration_backup_db_service(mig: object) -> str | None:
    if not isinstance(mig, dict) or not mig.get("enabled") or not mig.get("backup_before_run"):
        return None
    btype = str(mig.get("backup_target_type") or "NONE")
    bpath = str(mig.get("backup_target_path") or "").strip()
    if btype in ("POSTGRES_DUMP", "MYSQL_DUMP") and bpath:
        return compose_guard.validate_service_name(bpath)
    return None


def _select_remote_build_services(
    compose_doc: dict,
    selected_services: list[str],
    compose_profiles: list[str],
    mig: object,
    no_build: bool,
) -> list[str]:
    if no_build:
        return []
    services_map = (compose_doc.get("services") or {}) if isinstance(compose_doc, dict) else {}
    mig_svc = (
        str(mig["service"])
        if isinstance(mig, dict) and mig.get("enabled") and mig.get("service")
        else None
    )
    active_profiles = set(compose_profiles)
    selected_set = set(selected_services)
    build_list: list[str] = []
    for svc_name, svc_cfg in services_map.items():
        sname = str(svc_name)
        if not isinstance(svc_cfg, dict) or not svc_cfg.get("build"):
            continue
        if selected_set:
            if sname not in selected_set and sname != mig_svc:
                continue
        else:
            raw_profs = svc_cfg.get("profiles")
            svc_profs = (
                {raw_profs.strip()}
                if isinstance(raw_profs, str) and raw_profs.strip()
                else (
                    {str(p).strip() for p in raw_profs if str(p).strip()}
                    if isinstance(raw_profs, list)
                    else set()
                )
            )
            if svc_profs and not (svc_profs & active_profiles) and sname != mig_svc:
                continue
        build_list.append(sname)
    return build_list


def _capture_remote_migration_result(raw_out: object) -> None:
    text = (
        raw_out.decode("utf-8", errors="replace")
        if isinstance(raw_out, bytes)
        else str(raw_out or "")
    )
    for line in text.splitlines():
        if line.startswith("AOF_MIGRATION_RESULT:"):
            Path("migration_result.json").write_text(
                line.removeprefix("AOF_MIGRATION_RESULT:").strip(),
                encoding="utf-8",
            )


def _stage_remote_repo_source(
    cfg: dict,
    ssh_cmd: list[str],
    rdir: str,
    cfile: str,
    snapshot_dir: Path,
    snapshot_archive: Path | None,
) -> bytes:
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
    return committed_compose


def _prebuild_and_stream_remote_images(
    *,
    project: str,
    cfile: str,
    snapshot_dir: Path,
    dotenv_bytes: bytes,
    override_yaml: str | None,
    compose_profiles: list[str],
    build_services: list[str],
    ssh_cmd: list[str],
) -> list[str]:
    if not build_services:
        return []
    built_images: list[str] = []
    local_env = snapshot_dir / ".aof.env"
    local_ovr = snapshot_dir / ".aof-override.yml"
    write_secret_file(local_env, dotenv_bytes)
    if override_yaml is not None:
        write_secret_file(local_ovr, override_yaml.encode("utf-8"))
    local_base = _compose_base_argv(
        ["docker-compose"],
        project,
        cfile,
        has_override=(override_yaml is not None),
        profiles=compose_profiles,
    )
    try:
        run([*local_base, "build", *build_services], cwd=snapshot_dir)
        cfg_out = run(
            [*local_base, "config", "--format", "json"],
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
        local_env.unlink(missing_ok=True)
        local_ovr.unlink(missing_ok=True)

    save_proc = subprocess.Popen(["docker", "save", *built_images], stdout=subprocess.PIPE)
    assert save_proc.stdout is not None
    gzip_proc = subprocess.Popen(
        ["gzip", "-1"], stdin=save_proc.stdout, stdout=subprocess.PIPE
    )
    save_proc.stdout.close()
    assert gzip_proc.stdout is not None
    run([*ssh_cmd, "gunzip | docker load"], stdin=gzip_proc.stdout)
    gzip_proc.stdout.close()
    if save_proc.wait() != 0 or gzip_proc.wait() != 0:
        raise RuntimeError("Streaming built images over SSH failed")
    return built_images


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
        secrets = _extract_dotenv_secrets(dotenv_bytes)
        selected_services, compose_profiles, image_overrides = _parse_compose_options(cfg)
        override_yaml: str | None = None
        infra_services: list[str] = []
        built_images: list[str] = []
        run([*ssh_cmd, f"mkdir -p -m 0700 '{rdir}'"])
        if cfg["deploy_mode"] == "MANAGED_IMAGE":
            assert managed_json is not None
            run([*ssh_cmd, f"cat > '{rdir}/compose.json'"], input=managed_json.encode("utf-8"))
        else:
            assert snapshot_dir is not None
            committed_compose = _stage_remote_repo_source(
                cfg, ssh_cmd, rdir, cfile, snapshot_dir, snapshot_archive
            )
            effective_yaml, override_yaml = compose_guard.prepare_overridden_compose(
                committed_compose.decode("utf-8"),
                image_overrides,
                require_digest=bool(cfg.get("no_build")),
            )
            parsed_raw = compose_guard.yaml.safe_load(effective_yaml)
            raw_services = (parsed_raw.get("services") or {}) if isinstance(parsed_raw, dict) else {}
            entry_for_guard = cfg.get("entry_service") or next(iter(raw_services), "")
            compose_doc = (
                compose_guard.validate_repo_compose(
                    effective_yaml,
                    str(entry_for_guard),
                    cfg.get("allowed_bind_prefixes") or (),
                    require_digest_locked=bool(cfg.get("no_build")),
                )
                if entry_for_guard
                else (parsed_raw if isinstance(parsed_raw, dict) else {})
            )
            mig = cfg.get("pre_deploy_migration")
            if isinstance(mig, dict) and mig.get("enabled") and mig.get("service"):
                infra_services = compose_guard.resolve_infra_bootstrap_services(
                    compose_doc,
                    cfg.get("entry_service"),
                    str(mig["service"]),
                    selected_services=selected_services,
                    compose_profiles=compose_profiles,
                    backup_db_service=_migration_backup_db_service(mig),
                )
            build_services = _select_remote_build_services(
                compose_doc,
                selected_services,
                compose_profiles,
                mig,
                bool(cfg.get("no_build")),
            )
            built_images = _prebuild_and_stream_remote_images(
                project=project,
                cfile=cfile,
                snapshot_dir=snapshot_dir,
                dotenv_bytes=dotenv_bytes,
                override_yaml=override_yaml,
                compose_profiles=compose_profiles,
                build_services=build_services,
                ssh_cmd=ssh_cmd,
            )

        run(
            [*ssh_cmd, f"umask 077 && cat > '{rdir}/.aof.env'"],
            input=dotenv_bytes,
        )
        if override_yaml is not None:
            run(
                [*ssh_cmd, f"umask 077 && cat > '{rdir}/.aof-override.yml'"],
                input=override_yaml.encode("utf-8"),
            )
        remote_payload = {
            "rdir": rdir,
            "backup_dir": f'{cfg["remote_deploy_dir"]}/.aof-backups',
            "project": project,
            "compose_file": cfile,
            "deploy_mode": cfg["deploy_mode"],
            "has_override": override_yaml is not None,
            "compose_profiles": compose_profiles,
            "selected_services": selected_services,
            "infra_services": infra_services,
            "no_build_up": bool(built_images or cfg.get("no_build")),
            "pre_deploy_migration": cfg.get("pre_deploy_migration"),
            "secrets": secrets,
        }
        remote_script = (
            _CUTOVER_ENGINE_SRC
            + "\n_execute_remote_cutover(_ce_json.loads("
            + repr(json.dumps(remote_payload))
            + "))\n"
        )
        remote_failed = False
        try:
            remote_res = run(
                [*ssh_cmd, "python3", "-"],
                input=remote_script.encode("utf-8"),
                capture_output=True,
            )
            _capture_remote_migration_result(getattr(remote_res, "stdout", ""))
        except subprocess.CalledProcessError as exc:
            remote_failed = True
            _capture_remote_migration_result(exc.stdout)
            err_raw = (
                exc.stderr.decode("utf-8", errors="replace")
                if isinstance(exc.stderr, bytes)
                else str(exc.stderr or "")
            )
            raise RuntimeError(
                f"Remote SSH deploy failed (exit {exc.returncode}): "
                f"{_redact_error_tail(err_raw, secrets)}"
            ) from exc
        except Exception:
            remote_failed = True
            raise
        finally:
            if remote_failed:
                cleanup_py = (
                    "from pathlib import Path\n"
                    f"r = Path({rdir!r})\n"
                    "(r / '.aof.env').unlink(missing_ok=True)\n"
                    "(r / '.aof-override.yml').unlink(missing_ok=True)\n"
                )
                subprocess.run(
                    [*ssh_cmd, "python3", "-"],
                    input=cleanup_py.encode("utf-8"),
                    capture_output=True,
                )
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


def _run_pre_deploy_migration_local(
    cfg: dict,
    compose_dir: Path,
    compose_file_arg: str,
    *,
    compose_base: list[str] | None = None,
    infra_services: list[str] | None = None,
    secrets: list[str] | None = None,
) -> dict | None:
    project = cfg["compose_project_name"]
    base = compose_base or _compose_base_argv(
        ["docker-compose"], project, compose_file_arg
    )
    backup_root = Path(os.environ.get("AOF_BACKUP_ROOT", "/tmp/aof-backups"))
    return _orchestrate_pre_deploy_migration(
        mig=cfg.get("pre_deploy_migration"),
        project=project,
        deploy_mode=cfg["deploy_mode"],
        compose_base=base,
        compose_dir=compose_dir,
        backup_dir=backup_root / project,
        infra_services=infra_services or [],
        no_build_infra=bool(cfg.get("no_build")),
        skip_mig_build=bool(cfg.get("no_build")),
        secrets=secrets or [],
        runner=run,
        result_writer=lambda summary: Path("migration_result.json").write_text(
            json.dumps(summary), encoding="utf-8"
        ),
    )


def _deploy_local_repo_compose(
    cfg: dict,
    snapshot_dir: Path,
    compose_doc: dict,
    override_yaml: str | None,
    selected_services: list[str],
    compose_profiles: list[str],
) -> None:
    project = cfg["compose_project_name"]
    dotenv_bytes = build_dotenv_bytes(cfg)
    secrets = _extract_dotenv_secrets(dotenv_bytes)
    env_path = snapshot_dir / ".aof.env"
    ovr_path = snapshot_dir / ".aof-override.yml"
    write_secret_file(env_path, dotenv_bytes)
    if override_yaml is not None:
        write_secret_file(ovr_path, override_yaml.encode("utf-8"))
    compose_base = _compose_base_argv(
        ["docker-compose"],
        project,
        cfg["compose_file"],
        has_override=(override_yaml is not None),
        profiles=compose_profiles,
    )
    mig = cfg.get("pre_deploy_migration")
    infra_services: list[str] = []
    if isinstance(mig, dict) and mig.get("enabled") and mig.get("service"):
        infra_services = compose_guard.resolve_infra_bootstrap_services(
            compose_doc,
            cfg.get("entry_service"),
            str(mig["service"]),
            selected_services=selected_services,
            compose_profiles=compose_profiles,
            backup_db_service=_migration_backup_db_service(mig),
        )
    try:
        _run_pre_deploy_migration_local(
            cfg,
            snapshot_dir,
            cfg["compose_file"],
            compose_base=compose_base,
            infra_services=infra_services,
            secrets=secrets,
        )
        build_opt = "--no-build" if cfg.get("no_build") else "--build"
        run(
            [
                *compose_base,
                "up",
                "-d",
                build_opt,
                "--remove-orphans",
                *selected_services,
            ],
            cwd=snapshot_dir,
        )
    finally:
        env_path.unlink(missing_ok=True)
        ovr_path.unlink(missing_ok=True)


def main() -> None:
    action = sys.argv[1]
    cfg = json.loads(Path("aof_spec.json").read_text(encoding="utf-8"))
    project = cfg["compose_project_name"]
    configured_staging = os.environ.get("AOF_RELEASE_STAGING_DIR", "").strip()
    staging_root = Path(configured_staging) if configured_staging else Path("/tmp/aof-releases")
    snapshot_dir = staging_root / project / cfg["commit_sha"]
    managed_json = (
        Path("compose.json").read_text(encoding="utf-8")
        if cfg["deploy_mode"] == "MANAGED_IMAGE"
        else None
    )
    snapshot_archive: Path | None = None
    selected_services, compose_profiles, image_overrides = _parse_compose_options(cfg)
    override_yaml: str | None = None
    compose_doc: dict = {}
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
            compose_text = compose_bytes.decode("utf-8")
            effective_yaml, override_yaml = compose_guard.prepare_overridden_compose(
                compose_text,
                image_overrides,
                require_digest=bool(cfg.get("no_build")),
            )
            compose_doc = compose_guard.validate_repo_compose(
                effective_yaml,
                cfg["entry_service"],
                cfg["allowed_bind_prefixes"],
                require_digest_locked=bool(cfg.get("no_build")),
            )
            if cfg["target_type"] == "LOCAL_COMPOSE":
                rel_binds = compose_guard.find_relative_bind_mounts(effective_yaml)
                if rel_binds and not configured_staging:
                    sample = ", ".join(
                        f"{item['service']}:{item['source']}" for item in rel_binds[:5]
                    )
                    raise RuntimeError(
                        "LOCAL_COMPOSE deployment cannot mount relative host bind path(s) "
                        f"({sample}) in Docker-out-of-Docker without shared host staging. "
                        "Configure AOF_RELEASE_STAGING_DIR mounted at an identical path on host "
                        "and trusted-cd-1, bake files via Dockerfile COPY / named volumes, or "
                        "deploy with REMOTE_SSH_COMPOSE."
                    )
        if action == "deploy":
            if cfg["target_type"] == "REMOTE_SSH_COMPOSE":
                remote_ssh_deploy(cfg, snapshot_dir, managed_json, snapshot_archive=snapshot_archive)
            elif cfg["deploy_mode"] == "REPO_COMPOSE":
                _deploy_local_repo_compose(
                    cfg,
                    snapshot_dir,
                    compose_doc,
                    override_yaml,
                    selected_services,
                    compose_profiles,
                )
            else:
                dotenv_bytes = build_dotenv_bytes(cfg)
                secrets = _extract_dotenv_secrets(dotenv_bytes)
                env_path = Path(".aof.env")
                write_secret_file(env_path, dotenv_bytes)
                try:
                    _run_pre_deploy_migration_local(
                        cfg, Path("."), "compose.json", secrets=secrets
                    )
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
                    env_path.unlink(missing_ok=True)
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
            "pre_deploy_migration": spec.pre_deploy_migration,
            "compose_options": spec.compose_options,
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
                archiveArtifacts artifacts: 'marker.txt,migration_result.json', allowEmptyArchive: true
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
            and not spec.pre_deploy_migration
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
