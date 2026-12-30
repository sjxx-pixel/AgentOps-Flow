"""Trusted-CD worker driver part 1: backups, pre-deploy migrations, and local Compose execution."""

_WORKER_DRIVER_LOCAL_PY = r'''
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


'''
