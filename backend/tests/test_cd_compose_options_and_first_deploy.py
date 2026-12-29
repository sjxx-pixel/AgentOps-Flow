"""Verification suite for v1.9.4 per-environment compose_options, first-deploy infra ordering (Gap 1),
and real POSTGRES_DUMP / MYSQL_DUMP pre-migration backups (Gap 2).
"""

from __future__ import annotations

import base64
import inspect
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tarfile
from typing import Any
from uuid import uuid4

from alembic import command
from alembic.config import Config
import pytest

from app.adapters.deploy import JenkinsComposeDeploymentAdapter, WORKER_DRIVER_PY, compose_guard
from app.adapters.deploy.compose import ComposeReleaseSpec
from app.adapters.deploy.compose_guard import (
    prepare_overridden_compose,
    resolve_infra_bootstrap_services,
    validate_repo_compose,
)
from app.adapters.deploy.provenance import canonical_compose_options
from app.adapters.protocols import DeploymentSnapshot, ExecutionRef, GitCheckoutBinding, LookupResult
from app.core.context import AccessContext, Principal
from app.domains.deployments import releases
from app.models.base import new_id
from app.reconciliation import reconcile_once
from app.schemas.deployments import ComposeDeploymentOptions
import test_phase2_eval_and_gates as phase2  # type: ignore[import-not-found]
import test_phase3_delivery_and_rollback as phase3  # type: ignore[import-not-found]

pytest_plugins = ["test_pipeline_runs_and_jenkins", "test_phase3_delivery_and_rollback"]
api = phase2.api
delivery = phase3.delivery
API = "/api/v1"

DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
DIGEST_C = "c" * 64


def _commit_local_repo(repo: Path, message: str = "init") -> str:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "ci@example.com"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "CI"], cwd=repo, check=True, capture_output=True
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", message], cwd=repo, check=True, capture_output=True
    )
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True
    ).strip()


def _install_fake_binary(bin_dir: Path, name: str, script_body: str) -> Path:
    """Create a real PATH-resolvable executable (shell=False) on both POSIX and Windows."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        target = bin_dir / name
        target.write_text(f"#!{sys.executable}\n{script_body}", encoding="utf-8")
        target.chmod(0o755)
        return target
    src_dir = bin_dir / "_src"
    src_dir.mkdir(exist_ok=True)
    src_file = src_dir / name
    src_file.write_text(f"#!python\n{script_body}", encoding="utf-8")
    from pip._vendor.distlib.scripts import ScriptMaker

    maker: Any = ScriptMaker(str(src_dir), str(bin_dir))
    maker.executable = sys.executable
    made = maker.make(name)
    return Path(made[0])


def _install_fake_docker_toolchain(bin_dir: Path) -> None:
    """Install fake `docker`, `docker-compose`, and `ssh` binaries driven by FAKE_DOCKER_STATE_FILE."""
    docker_body = """
import json
import os
import sys
from pathlib import Path

state_path = Path(os.environ["FAKE_DOCKER_STATE_FILE"])
state = json.loads(state_path.read_text(encoding="utf-8"))
args = sys.argv[1:]
state.setdefault("calls", []).append({"bin": "docker", "argv": args, "cwd": os.getcwd()})

if args[:2] == ["compose", "version"]:
    state_path.write_text(json.dumps(state), encoding="utf-8")
    sys.exit(int(state.get("docker_compose_plugin_rc", 1)))

if args and args[0] == "ps":
    include_all = "-a" in args
    svc = ""
    for item in args:
        if item.startswith("label=com.docker.compose.service="):
            svc = item.split("=", 2)[2]
    containers = state.get("containers", {})
    cinfo = containers.get(svc)
    state_path.write_text(json.dumps(state), encoding="utf-8")
    if cinfo and (include_all or cinfo.get("running", False)):
        print(cinfo["id"])
    sys.exit(0)

if args and args[0] == "inspect":
    cid = args[-1]
    containers = state.get("containers", {})
    found = None
    found_svc = None
    for sname, cinfo in containers.items():
        if cinfo.get("id") == cid:
            found = cinfo
            found_svc = sname
            break
    if not found:
        state_path.write_text(json.dumps(state), encoding="utf-8")
        sys.exit(1)
    seq = found.get("inspect_sequence") or []
    if seq:
        step = seq.pop(0)
        found.update(step)
    payload = {
        "Id": cid,
        "State": {
            "Status": found.get("status", "running" if found.get("running") else "exited"),
            "Running": bool(found.get("running", True)),
            "Restarting": bool(found.get("restarting", False)),
            "ExitCode": int(found.get("exit_code", 0)),
        },
    }
    if found.get("health") is not None:
        payload["State"]["Health"] = {"Status": found["health"]}
    state_path.write_text(json.dumps(state), encoding="utf-8")
    print(json.dumps([payload]))
    sys.exit(0)

state_path.write_text(json.dumps(state), encoding="utf-8")
sys.exit(0)
"""

    compose_body = """
import json
import os
import sys
from pathlib import Path

state_path = Path(os.environ["FAKE_DOCKER_STATE_FILE"])
state = json.loads(state_path.read_text(encoding="utf-8"))
args = sys.argv[1:]
cwd = Path(os.getcwd())

override_content = None
if (cwd / ".aof-override.yml").is_file():
    override_content = (cwd / ".aof-override.yml").read_text(encoding="utf-8")
env_exists = (cwd / ".aof.env").is_file()

state.setdefault("calls", []).append(
    {
        "bin": "docker-compose",
        "argv": args,
        "cwd": str(cwd),
        "env_exists": env_exists,
        "override_content": override_content,
    }
)

sub_idx = None
i = 0
while i < len(args):
    tok = args[i]
    if tok in ("-p", "-f", "--profile", "--env-file"):
        i += 2
        continue
    sub_idx = i
    break

sub = args[sub_idx] if sub_idx is not None else ""
sub_args = args[sub_idx + 1 :] if sub_idx is not None else []

if sub == "up":
    svcs = [a for a in sub_args if not a.startswith("-")]
    on_up = state.get("on_up_containers", {})
    target_svcs = svcs if svcs else list(on_up.keys())
    containers = state.setdefault("containers", {})
    for sname in target_svcs:
        tmpl = dict(on_up.get(sname) or {"running": True, "status": "running"})
        tmpl.setdefault("id", f"cid-{sname}")
        containers[sname] = tmpl
    if state.get("fail_on_up"):
        state_path.write_text(json.dumps(state), encoding="utf-8")
        sys.stderr.write("simulated compose up failure\\n")
        sys.exit(1)

elif sub == "config":
    state_path.write_text(json.dumps(state), encoding="utf-8")
    sys.stdout.write(json.dumps({"services": {}}))
    sys.exit(0)

elif sub == "exec":
    # exec -T <db_service> sh -c <script>
    non_flags = [a for a in sub_args if a != "-T"]
    db_svc = non_flags[0] if non_flags else "db"
    dump_cfg = (state.get("dumps") or {}).get(db_svc) or {}
    rc = int(dump_cfg.get("rc", 0))
    state_path.write_text(json.dumps(state), encoding="utf-8")
    if rc != 0:
        sys.stderr.write(str(dump_cfg.get("stderr", "dump error")) + "\\n")
        sys.exit(rc)
    sql = str(dump_cfg.get("sql", f"-- DUMP FROM {db_svc}\\nCREATE TABLE demo (id INT);\\n"))
    sys.stdout.write(sql)
    sys.stdout.flush()
    sys.exit(0)

elif sub == "run":
    # Check that required infra services are already healthy/running before migration runs!
    for req_svc in state.get("require_healthy_before_migration", []):
        cinfo = (state.get("containers") or {}).get(req_svc)
        if not cinfo or not cinfo.get("running"):
            state_path.write_text(json.dumps(state), encoding="utf-8")
            sys.stderr.write(f"infra service {req_svc} was NOT started before migration!\\n")
            sys.exit(42)
        if cinfo.get("health") is not None and cinfo.get("health") != "healthy":
            state_path.write_text(json.dumps(state), encoding="utf-8")
            sys.stderr.write(f"infra service {req_svc} was NOT healthy before migration!\\n")
            sys.exit(43)
    mig_rc = int(state.get("migration_rc", 0))
    state_path.write_text(json.dumps(state), encoding="utf-8")
    if mig_rc != 0:
        sys.stderr.write(str(state.get("migration_stderr", "migration failed")) + "\\n")
        sys.exit(mig_rc)
    sys.stdout.write("migration applied\\n")
    sys.exit(0)

state_path.write_text(json.dumps(state), encoding="utf-8")
sys.exit(0)
"""

    ssh_body = """
import json
import os
import re
import subprocess
import sys
import tarfile
from pathlib import Path

state_path = Path(os.environ["FAKE_DOCKER_STATE_FILE"])
remote_root = Path(os.environ["FAKE_SSH_REMOTE_ROOT"])
args = sys.argv[1:]

# Strip ssh options: -i val, -p val, -o val, user@host
idx = 0
while idx < len(args):
    if args[idx] in ("-i", "-p", "-o"):
        idx += 2
    else:
        break
# Real OpenSSH concatenates trailing remote command args with spaces before invoking remote /bin/sh -c
remote_cmd = args[idx + 1 :] if idx + 1 < len(args) else []
cmd_str = " ".join(remote_cmd)

state = json.loads(state_path.read_text(encoding="utf-8"))
state.setdefault("ssh_calls", []).append(cmd_str)
state_path.write_text(json.dumps(state), encoding="utf-8")

def map_rpath(posix_p: str) -> Path:
    rel = posix_p.lstrip("/")
    return remote_root / rel

m_mkdir = re.search(r"^mkdir -p -m 0700 '([^']+)'$", cmd_str)
if m_mkdir:
    map_rpath(m_mkdir.group(1)).mkdir(parents=True, exist_ok=True)
    sys.exit(0)
m_tar = re.search(r"^tar --no-same-owner --no-same-permissions -xzf - -C '([^']+)'$", cmd_str)
if m_tar:
    dest = map_rpath(m_tar.group(1))
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r:gz") as tf:
        tf.extractall(dest)
    sys.exit(0)
if cmd_str == "gunzip | docker load":
    sys.stdin.buffer.read()
    sys.exit(0)
m_cat = re.search(r"cat > '([^']+)'$", cmd_str)
if m_cat:
    target = map_rpath(m_cat.group(1))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(sys.stdin.buffer.read())
    sys.exit(0)

if cmd_str == "python3 -":
    src = sys.stdin.buffer.read().decode("utf-8")
    # Simulate SSH mid-flight drop before remote Python finally runs when requested,
    # so ONLY the driver's outer fallback `finally: if remote_failed:` SSH cleanup executes!
    cur_state = json.loads(state_path.read_text(encoding="utf-8"))
    if cur_state.get("drop_first_remote_cutover") and "_execute_remote_cutover" in src:
        cur_state["drop_first_remote_cutover"] = False
        state_path.write_text(json.dumps(cur_state), encoding="utf-8")
        sys.stderr.write("ssh connection dropped mid-cutover\\n")
        sys.exit(255)
    # Rewrite remote POSIX paths in JSON payload / script to local fake remote_root paths
    src = src.replace(
        json.dumps("/opt/aof/remote"),
        json.dumps(remote_root.joinpath("opt", "aof", "remote").as_posix()),
    )
    src = src.replace("/opt/aof/remote/", remote_root.joinpath("opt", "aof", "remote").as_posix() + "/")
    proc = subprocess.run([sys.executable, "-c", src], capture_output=True)
    sys.stdout.buffer.write(proc.stdout)
    sys.stderr.buffer.write(proc.stderr)
    sys.exit(proc.returncode)

if cmd_str.startswith("python3 -c "):
    # Mirror real OpenSSH /bin/sh -c behavior: unquoted multi-token python3 -c fails syntax/execution!
    sys.stderr.write(f"OpenSSH sh -c rejected unquoted python3 -c: {cmd_str}\\n")
    sys.exit(2)

sys.exit(0)
"""
    gzip_body = """
import gzip
import sys

sys.stdout.buffer.write(gzip.compress(sys.stdin.buffer.read()))
"""
    _install_fake_binary(bin_dir, "docker", docker_body)
    _install_fake_binary(bin_dir, "docker-compose", compose_body)
    _install_fake_binary(bin_dir, "ssh", ssh_body)
    _install_fake_binary(bin_dir, "gzip", gzip_body)


def test_alembic_0021_0022_upgrade_downgrade_roundtrip(tmp_path: Path):
    """Alembic 0021 -> 0022 -> 0021 -> 0022 round-trip on a populated SQLite database."""
    db_file = tmp_path / "alembic_0022.db"
    cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file}")

    command.upgrade(cfg, "0021")
    wid = str(uuid4())
    pid = str(uuid4())
    envid = str(uuid4())
    now = "2026-12-29T00:00:00+00:00"

    conn = sqlite3.connect(db_file)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(
            "INSERT INTO workspaces (id, slug, name, jenkins_settings_json, model_settings_json, created_at) "
            "VALUES (?, 'default', 'Default', '{}', '{}', ?)",
            (wid, now),
        )
        conn.execute(
            "INSERT INTO projects (id, workspace_id, slug, name, status, stack_overrides_json, version_no, created_at) "
            "VALUES (?, ?, 'svc-app', 'Service App', 'ACTIVE', '{}', 1, ?)",
            (pid, wid, now),
        )
        conn.execute(
            "INSERT INTO deployment_environments "
            "(id, workspace_id, project_id, name, deploy_mode, target_type, compose_file, entry_service, "
            "compose_project_name, require_manual_approval, version_no, created_at) "
            "VALUES (?, ?, ?, 'staging', 'REPO_COMPOSE', 'LOCAL_COMPOSE', 'docker-compose.yml', 'backend', "
            "'aof-target-11111111-22222222-staging', 0, 1, ?)",
            (envid, wid, pid, now),
        )
        conn.commit()
    finally:
        conn.close()

    # 0021 -> 0022
    command.upgrade(cfg, "0022")
    sample_opts = json.dumps(
        {
            "selected_services": ["postgres", "backend"],
            "compose_profiles": ["full"],
            "image_overrides": {"postgres": "postgres:16.4-alpine"},
        }
    )
    conn = sqlite3.connect(db_file)
    try:
        cols = {
            row[1]
            for row in conn.execute("PRAGMA table_info(deployment_environments)").fetchall()
        }
        assert "compose_options_json" in cols
        cur = conn.execute(
            "SELECT compose_options_json FROM deployment_environments WHERE id = ?",
            (envid,),
        ).fetchone()
        assert cur == (None,)
        conn.execute(
            "UPDATE deployment_environments SET compose_options_json = ? WHERE id = ?",
            (sample_opts, envid),
        )
        conn.commit()
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        conn.close()

    # 0022 -> 0021
    command.downgrade(cfg, "0021")
    conn = sqlite3.connect(db_file)
    try:
        cols_after_down = {
            row[1]
            for row in conn.execute("PRAGMA table_info(deployment_environments)").fetchall()
        }
        assert "compose_options_json" not in cols_after_down
        still_there = conn.execute(
            "SELECT name, entry_service FROM deployment_environments WHERE id = ?",
            (envid,),
        ).fetchone()
        assert still_there == ("staging", "backend")
    finally:
        conn.close()

    # 0021 -> 0022 again
    command.upgrade(cfg, "0022")
    conn = sqlite3.connect(db_file)
    try:
        cols_reup = {
            row[1]
            for row in conn.execute("PRAGMA table_info(deployment_environments)").fetchall()
        }
        assert "compose_options_json" in cols_reup
    finally:
        conn.close()


def test_compose_options_validation_protected_digests_and_patch_upgrade(authenticated):
    """Validate ComposeDeploymentOptions rules across POST and PATCH (including STANDARD -> PROTECTED upgrade)."""
    _, client, headers = authenticated
    proj = client.post(
        f"{API}/projects",
        headers=headers,
        json={"slug": f"opts-{uuid4().hex[:6]}", "name": "Compose Options Project"},
    ).json()
    pid = proj["id"]

    # Unit-level deduplication & key sorting
    opts = ComposeDeploymentOptions(
        selected_services=["postgres", "backend", "postgres"],
        compose_profiles=["full", "observability", "full"],
        image_overrides={
            "redis": "redis:7.4-alpine",
            "postgres": "postgres:16.4-alpine",
        },
    )
    assert opts.selected_services == ["postgres", "backend"]
    assert opts.compose_profiles == ["full", "observability"]
    assert list(opts.image_overrides.keys()) == ["postgres", "redis"]

    # Reject shell injection in service names, profiles, or image_overrides
    for bad_payload in (
        {"selected_services": ["backend;rm -rf /"]},
        {"compose_profiles": ["full$(whoami)"]},
        {"image_overrides": {"postgres": "postgres:16-alpine; touch /tmp/pwn"}},
        {"image_overrides": {"postgres": "postgres:16-alpine\nprivileged: true"}},
        {"image_overrides": {f"svc{i}": "alpine:3.20" for i in range(33)}},
    ):
        with pytest.raises(ValueError):
            ComposeDeploymentOptions.model_validate(bad_payload)

    # 1. POST REPO_COMPOSE with non-empty selected_services excluding entry_service -> 422
    missing_entry = client.post(
        f"{API}/projects/{pid}/environments",
        headers=headers,
        json={
            "name": "staging",
            "require_manual_approval": False,
            "protection_level": "STANDARD",
            "deploy_mode": "REPO_COMPOSE",
            "entry_service": "backend",
            "compose_options": {
                "selected_services": ["postgres", "redis"],
                "compose_profiles": ["full"],
                "image_overrides": {"postgres": "postgres:16.4-alpine"},
            },
        },
    )
    assert missing_entry.status_code == 422, missing_entry.text

    # 2. POST STANDARD REPO_COMPOSE including entry_service + tag image_overrides -> 201
    std_res = client.post(
        f"{API}/projects/{pid}/environments",
        headers=headers,
        json={
            "name": "staging",
            "require_manual_approval": False,
            "protection_level": "STANDARD",
            "deploy_mode": "REPO_COMPOSE",
            "entry_service": "backend",
            "compose_options": {
                "selected_services": ["redis", "backend"],
                "compose_profiles": ["full"],
                "image_overrides": {"redis": "redis:7.4-alpine"},
            },
        },
    )
    assert std_res.status_code == 201, std_res.text
    std_env = std_res.json()
    assert std_env["compose_options"] == {
        "selected_services": ["redis", "backend"],
        "compose_profiles": ["full"],
        "image_overrides": {"redis": "redis:7.4-alpine"},
    }

    # 3. PATCH entry_service to a service excluded from existing selected_services -> 422
    bad_entry_patch = client.patch(
        f"{API}/environments/{std_env['id']}",
        headers=headers,
        json={"version_no": std_env["version_no"], "entry_service": "api-gateway"},
    )
    assert bad_entry_patch.status_code == 422, bad_entry_patch.text

    # 4. PATCH upgrading STANDARD -> PROTECTED while mutable tag override remains -> 422!
    bad_upgrade = client.patch(
        f"{API}/environments/{std_env['id']}",
        headers=headers,
        json={"version_no": std_env["version_no"], "protection_level": "PROTECTED"},
    )
    assert bad_upgrade.status_code == 422, bad_upgrade.text

    # 5. PATCH upgrading STANDARD -> PROTECTED WITH @sha256 digest-locked override -> 200!
    pinned_redis = f"redis:7.4-alpine@sha256:{DIGEST_A}"
    good_upgrade = client.patch(
        f"{API}/environments/{std_env['id']}",
        headers=headers,
        json={
            "version_no": std_env["version_no"],
            "protection_level": "PROTECTED",
            "compose_options": {
                "selected_services": ["redis", "backend"],
                "compose_profiles": ["full"],
                "image_overrides": {"redis": pinned_redis},
            },
        },
    )
    assert good_upgrade.status_code == 200, good_upgrade.text
    assert good_upgrade.json()["protection_level"] == "PROTECTED"
    assert good_upgrade.json()["compose_options"]["image_overrides"] == {
        "redis": pinned_redis
    }

    # 6. PATCH an already-PROTECTED environment with non-digest image_overrides -> 422
    bad_prot_patch = client.patch(
        f"{API}/environments/{std_env['id']}",
        headers=headers,
        json={
            "version_no": good_upgrade.json()["version_no"],
            "compose_options": {
                "selected_services": ["redis", "backend"],
                "compose_profiles": [],
                "image_overrides": {"redis": "redis:7.4-alpine"},
            },
        },
    )
    assert bad_prot_patch.status_code == 422

    # 7. POST directly to PROTECTED environment ("production") enforces @sha256 on image_overrides
    bad_prod = client.post(
        f"{API}/projects/{pid}/environments",
        headers=headers,
        json={
            "name": "production",
            "require_manual_approval": True,
            "deploy_mode": "REPO_COMPOSE",
            "entry_service": "backend",
            "compose_options": {
                "selected_services": ["backend"],
                "compose_profiles": [],
                "image_overrides": {"postgres": "postgres:16.4-alpine"},
            },
        },
    )
    assert bad_prod.status_code == 422

    good_prod = client.post(
        f"{API}/projects/{pid}/environments",
        headers=headers,
        json={
            "name": "production",
            "require_manual_approval": True,
            "deploy_mode": "REPO_COMPOSE",
            "entry_service": "backend",
            "compose_options": {
                "selected_services": ["postgres", "backend"],
                "compose_profiles": [],
                "image_overrides": {"postgres": f"postgres:16.4-alpine@sha256:{DIGEST_B}"},
            },
        },
    )
    assert good_prod.status_code == 201, good_prod.text


def test_compose_options_provenance_hashes_drift_and_release_spec(
    api, delivery, tmp_path: Path
):
    """compose_options is bound in environment_config_sha256 & authorization_snapshot_sha256 and passed into ReleaseSpec & aof_spec.json."""
    app, request, run, _, _, _ = api
    root, _, post, _, _ = delivery
    wid = app.state.bootstrap_workspace_id
    ctx = AccessContext(Principal("tester", wid), wid, "admin", new_id())

    # Prepare a local git repo with a base docker-compose.yml (mutable tag on postgres, digest on backend)
    repo = tmp_path / "prov-repo"
    repo.mkdir()
    (repo / "docker-compose.yml").write_text(
        "services:\n"
        "  postgres:\n"
        "    image: postgres:16-alpine\n"
        "  backend:\n"
        f"    image: ghcr.io/demo/backend:1.9.4@sha256:{DIGEST_C}\n",
        encoding="utf-8",
    )
    sha = _commit_local_repo(repo, "compose stack")
    app.state.git.roots += (repo.parent,)

    # Point project & succeeded pipeline run to this repo/commit
    from app.models import DeploymentEnvironment, PipelineRun, Project, Release

    with app.state.sessions.begin() as db:
        proj_row = db.get(Project, run["project_id"])
        assert proj_row is not None
        proj_row.provider = "local"
        proj_row.repository_url = str(repo)
        proj_row.default_branch = "main"
        run_row = db.get(PipelineRun, run["id"])
        assert run_row is not None
        run_row.commit_sha = sha

    # Protected REPO_COMPOSE environment uses image_overrides to digest-pin postgres!
    pinned_pg = f"postgres:16.4-alpine@sha256:{DIGEST_A}"
    env_created = request(
        "POST",
        root + "/environments",
        201,
        json={
            "name": "prod-compose",
            "require_manual_approval": True,
            "protection_level": "PROTECTED",
            "deploy_mode": "REPO_COMPOSE",
            "entry_service": "backend",
            "compose_options": {
                "selected_services": ["postgres", "backend"],
                "compose_profiles": ["full"],
                "image_overrides": {"postgres": pinned_pg},
            },
        },
    ).json()

    with app.state.sessions() as db:
        env_orm = db.get(DeploymentEnvironment, env_created["id"])
        assert env_orm is not None
        sha_initial = releases.environment_config_digest(env_orm, db=db, ctx=ctx)

    # Create PENDING_APPROVAL release -> succeeds because image_overrides pins postgres to @sha256!
    rel1 = post(
        root + "/releases",
        {"environment_id": env_created["id"], "pipeline_run_id": run["id"]},
    )
    assert rel1["status"] == "PENDING_APPROVAL"
    with app.state.sessions() as db:
        rel1_orm = db.get(Release, rel1["id"])
        assert rel1_orm is not None
        assert rel1_orm.environment_config_sha256 == sha_initial
        auth_sha_initial = rel1_orm.authorization_snapshot_sha256
        assert auth_sha_initial is not None

    # Patch compose_options -> changes BOTH environment_config_sha256 and authorization_snapshot_sha256,
    # causing pending approval on rel1 to fail closed with 409 AUTHORIZATION_DRIFT!
    patched = request(
        "PATCH",
        f"/environments/{env_created['id']}",
        200,
        json={
            "version_no": env_created["version_no"] + 1,
            "compose_options": {
                "selected_services": ["backend"],
                "compose_profiles": ["full", "gpu"],
                "image_overrides": {"postgres": f"postgres:16.4-alpine@sha256:{DIGEST_B}"},
            },
        },
    ).json()

    with app.state.sessions() as db:
        env_orm2 = db.get(DeploymentEnvironment, env_created["id"])
        assert env_orm2 is not None
        sha_updated = releases.environment_config_digest(env_orm2, db=db, ctx=ctx)
        assert sha_updated != sha_initial

    drift_resp = post(
        f"/releases/{rel1['id']}/approve",
        {"version_no": rel1["version_no"]},
        409,
    )
    assert drift_resp["error"]["code"] == "AUTHORIZATION_DRIFT"
    post(
        f"/releases/{rel1['id']}/cancel",
        {"version_no": rel1["version_no"], "reason": "compose_options changed"},
        200,
    )

    # Create & approve a fresh release and verify reconciler passes compose_options on ReleaseSpec
    captured_specs: list[ComposeReleaseSpec] = []

    class CapturingProvider:
        def start(self, ctx, spec, token):
            captured_specs.append(spec)
            return ExecutionRef("target", token, "1", 1)

        def find(self, ctx, token):
            return LookupResult("FOUND", ExecutionRef("target", token, "1", 1))

        def observe(self, ctx, ref):
            return DeploymentSnapshot("HEALTHY", {"passed": True}, {"passed": True})

    app.state.deployment_provider = CapturingProvider()
    rel2 = post(
        root + "/releases",
        {"environment_id": env_created["id"], "pipeline_run_id": run["id"]},
    )
    with app.state.sessions() as db:
        rel2_orm = db.get(Release, rel2["id"])
        assert rel2_orm is not None
        assert rel2_orm.authorization_snapshot_sha256 != auth_sha_initial

    post(f"/releases/{rel2['id']}/approve", {"version_no": rel2["version_no"]})
    for _ in range(3):
        reconcile_once(app)

    assert len(captured_specs) == 1
    spec = captured_specs[0]
    assert spec.compose_options == patched["compose_options"]
    assert canonical_compose_options(spec.compose_options) == patched["compose_options"]

    # Also verify JenkinsComposeDeploymentAdapter embeds compose_options into aof_spec.json
    from unittest.mock import MagicMock

    adapter = JenkinsComposeDeploymentAdapter(MagicMock(), MagicMock())
    rendered = adapter._render_extended_script(
        spec, GitCheckoutBinding(), None, None, workspace_id=wid
    )
    match = re.search(r"writeFile file: 'aof_spec\.json', text: '([^']+)'", rendered)
    assert match is not None
    aof_spec = json.loads(base64.b64decode(match.group(1)).decode("utf-8"))
    assert aof_spec["compose_options"] == patched["compose_options"]


def _stage_driver_workspace(
    tmp_path: Path,
    compose_yaml: str,
    spec_overrides: dict,
) -> tuple[Path, Path, Path, dict]:
    """Create an isolated worker dir with driver.py, compose_guard.py, fake binaries, and a snapshot archive."""
    bin_dir = tmp_path / "bin"
    _install_fake_docker_toolchain(bin_dir)

    work_dir = tmp_path / "worker"
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "compose_guard.py").write_text(
        inspect.getsource(compose_guard), encoding="utf-8"
    )
    stub_block = """
if os.environ.get("AOF_TEST_STUB_CHECKOUT") == "1":
    def _prepopulated_checkout(cfg, dest):
        dest.mkdir(parents=True, exist_ok=True)
        src_compose = Path(os.environ["AOF_TEST_SOURCE_COMPOSE"])
        (dest / cfg["compose_file"]).write_bytes(src_compose.read_bytes())
        arch = os.environ.get("AOF_TEST_SNAPSHOT_ARCHIVE")
        if arch:
            ap = dest.parent / f"{cfg['commit_sha']}.tar.gz"
            ap.write_bytes(Path(arch).read_bytes())
            return ap
        return None
    checkout_snapshot = _prepopulated_checkout

if __name__ == "__main__":
    main()
"""
    driver_src = WORKER_DRIVER_PY.replace(
        'if __name__ == "__main__":\n    main()',
        stub_block,
    )
    (work_dir / "driver.py").write_text(driver_src, encoding="utf-8")

    src_compose = tmp_path / "source-docker-compose.yml"
    src_compose.write_text(compose_yaml, encoding="utf-8")

    arch_path = tmp_path / "snapshot.tar.gz"
    cfile_name = str(spec_overrides.get("compose_file") or "docker-compose.yml")
    with tarfile.open(arch_path, "w:gz") as tf:
        tf.add(src_compose, arcname=cfile_name)

    sha = "d" * 64
    base_spec = {
        "release_id": new_id(),
        "workspace_id": new_id(),
        "compose_project_name": "aof-target-11111111-22222222-staging",
        "commit_sha": sha,
        "deploy_mode": "REPO_COMPOSE",
        "target_type": "LOCAL_COMPOSE",
        "compose_file": "docker-compose.yml",
        "entry_service": "backend",
        "container_port": 8000,
        "probe_mode": "HTTP",
        "health_path": "/health",
        "ready_path": None,
        "source_mode": "SNAPSHOT",
        "source_snapshot_id": new_id(),
        "repository_url": "",
        "branch": "snapshot",
        "git_auth_mode": "NONE",
        "git_ssh_known_hosts": None,
        "git_ca_bundle_pem": None,
        "allowed_bind_prefixes": [],
        "ssh_host": "203.0.113.25",
        "ssh_port": 22,
        "ssh_user": "deploy",
        "ssh_known_hosts": "203.0.113.25 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest",
        "remote_deploy_dir": "/opt/aof/remote",
        "expected_compose_sha256": None,
        "no_build": False,
        "pre_deploy_migration": None,
        "compose_options": None,
    }
    base_spec.update(spec_overrides)
    (work_dir / "aof_spec.json").write_text(json.dumps(base_spec), encoding="utf-8")

    state_file = tmp_path / "fake_docker_state.json"
    staging_dir = tmp_path / "staging"
    backup_root = tmp_path / "backups"
    remote_root = tmp_path / "remote_host"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "FAKE_DOCKER_STATE_FILE": str(state_file),
        "FAKE_SSH_REMOTE_ROOT": str(remote_root),
        "AOF_RELEASE_STAGING_DIR": str(staging_dir),
        "AOF_BACKUP_ROOT": str(backup_root),
        "AOF_TEST_STUB_CHECKOUT": "1",
        "AOF_TEST_SOURCE_COMPOSE": str(src_compose),
        "AOF_TEST_SNAPSHOT_ARCHIVE": str(arch_path),
        "AOF_INFRA_POLL_INTERVAL_SECONDS": "0.03",
        "AOF_INFRA_WAIT_TIMEOUT_SECONDS": "2.0",
        "AOF_SSH_KEY_B64": base64.b64encode(b"fake-ssh-private-key").decode("ascii"),
    }
    return work_dir, state_file, staging_dir, env


def test_driver_compose_options_override_profiles_selected_services_and_cleanup(
    tmp_path: Path,
):
    """(a) .aof-override.yml + --profile + selected_services argv generation & finally cleanup (success & failure)."""
    compose_yaml = """
services:
  postgres:
    image: postgres:15-alpine
  redis:
    image: redis:7.2-alpine
    profiles: ["full"]
  backend:
    image: demo/backend:1.0
"""
    # Unit verify minimal override YAML & guard rejection of unknown service
    with pytest.raises(ValueError, match="not found in Compose services"):
        prepare_overridden_compose(compose_yaml, {"nonexistent": "redis:7.4-alpine"})
    _, ovr_text = prepare_overridden_compose(
        compose_yaml, {"redis": "redis:7.4-alpine"}
    )
    assert ovr_text is not None
    assert compose_guard.yaml.safe_load(ovr_text) == {
        "services": {"redis": {"image": "redis:7.4-alpine"}}
    }

    work_dir, state_file, staging_dir, env = _stage_driver_workspace(
        tmp_path,
        compose_yaml,
        {
            "compose_options": {
                "selected_services": ["redis", "backend"],
                "compose_profiles": ["full"],
                "image_overrides": {"redis": "redis:7.4-alpine"},
            }
        },
    )
    state_file.write_text(json.dumps({"containers": {}}), encoding="utf-8")

    res = subprocess.run(
        [sys.executable, "driver.py", "deploy"],
        cwd=work_dir,
        env=env,
        text=True,
        capture_output=True,
    )
    assert res.returncode == 0, res.stderr + res.stdout

    state = json.loads(state_file.read_text(encoding="utf-8"))
    dc_calls = [c for c in state["calls"] if c["bin"] == "docker-compose"]
    assert len(dc_calls) == 1
    up_call = dc_calls[0]
    assert up_call["argv"] == [
        "-p",
        "aof-target-11111111-22222222-staging",
        "-f",
        "docker-compose.yml",
        "-f",
        ".aof-override.yml",
        "--profile",
        "full",
        "--env-file",
        ".aof.env",
        "up",
        "-d",
        "--build",
        "--remove-orphans",
        "redis",
        "backend",
    ]
    assert up_call["env_exists"] is True
    assert compose_guard.yaml.safe_load(up_call["override_content"]) == {
        "services": {"redis": {"image": "redis:7.4-alpine"}}
    }

    # Verify BOTH .aof.env and .aof-override.yml were deleted in finally!
    snap_dir = (
        staging_dir / "aof-target-11111111-22222222-staging" / ("d" * 64)
    )
    assert not (snap_dir / ".aof.env").exists()
    assert not (snap_dir / ".aof-override.yml").exists()

    # Verify cleanup STILL runs in finally when docker-compose up fails!
    state_file.write_text(
        json.dumps({"containers": {}, "fail_on_up": True}), encoding="utf-8"
    )
    res_fail = subprocess.run(
        [sys.executable, "driver.py", "deploy"],
        cwd=work_dir,
        env=env,
        text=True,
        capture_output=True,
    )
    assert res_fail.returncode != 0
    assert not (snap_dir / ".aof.env").exists()
    assert not (snap_dir / ".aof-override.yml").exists()


@pytest.mark.parametrize("target_type", ["LOCAL_COMPOSE", "REMOTE_SSH_COMPOSE"])
def test_gap1_first_deploy_infra_bootstrap_and_fail_closed_polling(
    tmp_path: Path, target_type: str
):
    """(b) Infra DB/cache services start & pass readiness poll BEFORE pre_deploy_migration runs (LOCAL & SSH)."""
    compose_yaml = """
services:
  postgres:
    image: postgres:16-alpine
  redis:
    image: redis:7-alpine
  optional-qdrant:
    image: qdrant/qdrant:v1.12.0
    profiles: ["vectors"]
  worker:
    build: .
  backend:
    build: .
    depends_on:
      postgres:
        condition: service_healthy
      redis:
        condition: service_started
"""
    parsed = validate_repo_compose(compose_yaml, "backend")
    assert resolve_infra_bootstrap_services(parsed, "backend", "backend") == [
        "postgres",
        "redis",
    ]
    assert resolve_infra_bootstrap_services(
        parsed, "backend", "backend", compose_profiles=["vectors"]
    ) == ["postgres", "redis", "optional-qdrant"]
    assert resolve_infra_bootstrap_services(
        parsed, "backend", "backend", selected_services=["redis", "backend"]
    ) == ["redis"]

    mig_spec = {
        "enabled": True,
        "service": "backend",
        "command": ["alembic", "upgrade", "head"],
        "timeout_seconds": 60,
        "backup_before_run": True,
        "backup_target_type": "POSTGRES_DUMP",
        "backup_target_path": "postgres",
        "command_sha256": "1" * 64,
    }
    sub_tmp = tmp_path / target_type
    work_dir, state_file, staging_dir, env = _stage_driver_workspace(
        sub_tmp,
        compose_yaml,
        {
            "target_type": target_type,
            "pre_deploy_migration": mig_spec,
        },
    )

    # 1. Brand-new first deploy: no containers exist initially; postgres transitions starting -> healthy,
    #    redis has no healthcheck (running=True). Migration asserts both are healthy/running when run executes!
    state_file.write_text(
        json.dumps(
            {
                "containers": {},
                "on_up_containers": {
                    "postgres": {
                        "id": "cid-postgres",
                        "running": True,
                        "status": "running",
                        "health": "starting",
                        "inspect_sequence": [
                            {"health": "starting"},
                            {"health": "healthy"},
                        ],
                    },
                    "redis": {
                        "id": "cid-redis",
                        "running": True,
                        "status": "running",
                        "health": None,
                    },
                },
                "require_healthy_before_migration": ["postgres", "redis"],
            }
        ),
        encoding="utf-8",
    )

    res = subprocess.run(
        [sys.executable, "driver.py", "deploy"],
        cwd=work_dir,
        env=env,
        text=True,
        capture_output=True,
    )
    assert res.returncode == 0, res.stderr + res.stdout

    state = json.loads(state_file.read_text(encoding="utf-8"))
    dc_calls = [c["argv"] for c in state["calls"] if c["bin"] == "docker-compose"]
    # Order MUST be: (1) up -d postgres redis -> (2) [build backend on local] -> (3) run --rm --no-deps -T backend alembic upgrade head -> (4) full up -d --remove-orphans
    up_infra_idx = next(
        i for i, a in enumerate(dc_calls) if "up" in a and a[-2:] == ["postgres", "redis"]
    )
    mig_run_idx = next(
        i for i, a in enumerate(dc_calls) if "run" in a and a[-3:] == ["alembic", "upgrade", "head"]
    )
    full_up_idx = next(
        i for i, a in enumerate(dc_calls) if "up" in a and "--remove-orphans" in a
    )
    assert up_infra_idx < mig_run_idx < full_up_idx, dc_calls

    # First deploy skipped pg_dump cleanly because postgres was absent prior to infra bootstrap!
    mig_result = json.loads((work_dir / "migration_result.json").read_text(encoding="utf-8"))
    assert mig_result["status"] == "SUCCEEDED"
    assert str(mig_result["backup_ref"]).startswith("initial-empty-skip:postgres_dump:postgres:")

    # Verify remote/local secret & override cleanup
    if target_type == "REMOTE_SSH_COMPOSE":
        rdir = sub_tmp / "remote_host" / "opt" / "aof" / "remote" / "releases" / ("d" * 64)
        assert not (rdir / ".aof.env").exists()
        assert not (rdir / ".aof-override.yml").exists()

    # 2. Fail-closed check: if infra container stays unhealthy past timeout (or exits), migration & full cutover NEVER run!
    env_fast_timeout = {**env, "AOF_INFRA_WAIT_TIMEOUT_SECONDS": "0.15"}
    state_file.write_text(
        json.dumps(
            {
                "containers": {},
                "on_up_containers": {
                    "postgres": {
                        "id": "cid-postgres",
                        "running": True,
                        "status": "running",
                        "health": "unhealthy",
                    },
                    "redis": {
                        "id": "cid-redis",
                        "running": True,
                        "status": "running",
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    res_unhealthy = subprocess.run(
        [sys.executable, "driver.py", "deploy"],
        cwd=work_dir,
        env=env_fast_timeout,
        text=True,
        capture_output=True,
    )
    assert res_unhealthy.returncode != 0
    state_unhealthy = json.loads(state_file.read_text(encoding="utf-8"))
    dc_unhealthy = [c["argv"] for c in state_unhealthy["calls"] if c["bin"] == "docker-compose"]
    assert not any("run" in a for a in dc_unhealthy)
    assert not any("--remove-orphans" in a for a in dc_unhealthy)


@pytest.mark.parametrize(
    ("target_type", "btype", "db_service", "db_image"),
    [
        ("LOCAL_COMPOSE", "POSTGRES_DUMP", "postgres", "postgres:16-alpine"),
        ("REMOTE_SSH_COMPOSE", "POSTGRES_DUMP", "postgres", "postgres:16-alpine"),
        ("LOCAL_COMPOSE", "MYSQL_DUMP", "mysql", "mysql:8.4"),
        ("REMOTE_SSH_COMPOSE", "MYSQL_DUMP", "mysql", "mariadb:11.4"),
    ],
)
def test_gap2_real_postgres_and_mysql_dumps_update_vs_fail_closed_redaction(
    tmp_path: Path,
    target_type: str,
    btype: str,
    db_service: str,
    db_image: str,
):
    """(c) Real POSTGRES_DUMP & MYSQL_DUMP write .sql backups on update deploy without CLI password leak, and fail closed with redaction on dump failure."""
    compose_yaml = (
        "services:\n"
        f"  {db_service}:\n"
        f"    image: {db_image}\n"
        "  backend:\n"
        "    image: demo/backend:1.9.4\n"
    )
    db_secret = "UltraSecretDbPassword_998877!"
    dotenv_raw = f'POSTGRES_PASSWORD="{db_secret}"\nMYSQL_ROOT_PASSWORD="{db_secret}"\n'
    mig_spec = {
        "enabled": True,
        "service": "backend",
        "command": ["python", "scripts/migrate.py"],
        "timeout_seconds": 60,
        "backup_before_run": True,
        "backup_target_type": btype,
        "backup_target_path": db_service,
        "command_sha256": "2" * 64,
    }
    case_dir = tmp_path / f"{target_type}_{btype}"
    work_dir, state_file, _, env = _stage_driver_workspace(
        case_dir,
        compose_yaml,
        {
            "target_type": target_type,
            "pre_deploy_migration": mig_spec,
            "compose_options": {
                "selected_services": [db_service, "backend"],
                "compose_profiles": [],
                "image_overrides": {db_service: db_image},
            },
        },
    )
    env["AOF_ENV_B64"] = base64.b64encode(dotenv_raw.encode("utf-8")).decode("ascii")

    # 1. Update deployment: DB container WAS already running & healthy BEFORE this release!
    expected_sql = f"-- {btype} backup payload for {db_service}\nINSERT INTO items VALUES (1);\n"
    state_file.write_text(
        json.dumps(
            {
                "containers": {
                    db_service: {
                        "id": f"cid-{db_service}",
                        "running": True,
                        "status": "running",
                        "health": "healthy",
                    }
                },
                "on_up_containers": {
                    db_service: {
                        "id": f"cid-{db_service}",
                        "running": True,
                        "status": "running",
                        "health": "healthy",
                    }
                },
                "dumps": {db_service: {"rc": 0, "sql": expected_sql}},
            }
        ),
        encoding="utf-8",
    )

    res = subprocess.run(
        [sys.executable, "driver.py", "deploy"],
        cwd=work_dir,
        env=env,
        text=True,
        capture_output=True,
    )
    assert res.returncode == 0, res.stderr + res.stdout

    state = json.loads(state_file.read_text(encoding="utf-8"))
    # Verify host CLI argv NEVER contained DB password, PGPASSWORD=<val>, or MYSQL_PWD=<val>
    all_argvs = [" ".join(c["argv"]) for c in state["calls"]]
    assert all(db_secret not in line for line in all_argvs)

    exec_calls = [
        c["argv"]
        for c in state["calls"]
        if c["bin"] == "docker-compose" and "exec" in c["argv"]
    ]
    assert len(exec_calls) == 1
    assert "-f" in exec_calls[0] and ".aof-override.yml" in exec_calls[0]
    assert ["exec", "-T", db_service, "sh", "-c"] == exec_calls[0][-6:-1]

    mig_result = json.loads((work_dir / "migration_result.json").read_text(encoding="utf-8"))
    assert mig_result["status"] == "SUCCEEDED"
    backup_ref = str(mig_result["backup_ref"])
    assert backup_ref.startswith(f"{btype.lower()}:")

    if target_type == "LOCAL_COMPOSE":
        bdir = case_dir / "backups" / "aof-target-11111111-22222222-staging"
    else:
        bdir = case_dir / "remote_host" / "opt" / "aof" / "remote" / ".aof-backups"
    sql_files = list(bdir.glob(f"{btype}-{db_service}-*.sql"))
    assert len(sql_files) == 1
    assert sql_files[0].read_text(encoding="utf-8") == expected_sql

    # 2. Fail-closed on non-zero dump exit: abort BEFORE migration & cutover, remove corrupt partial .sql, and redact secrets!
    sql_files[0].unlink()
    (work_dir / "migration_result.json").unlink()
    state_file.write_text(
        json.dumps(
            {
                "containers": {
                    db_service: {
                        "id": f"cid-{db_service}",
                        "running": True,
                        "status": "running",
                        "health": "healthy",
                    }
                },
                "on_up_containers": {
                    db_service: {
                        "id": f"cid-{db_service}",
                        "running": True,
                        "status": "running",
                        "health": "healthy",
                    }
                },
                "dumps": {
                    db_service: {
                        "rc": 2,
                        "stderr": f"FATAL: auth failed for password={db_secret} dsn=postgresql://app:{db_secret}@db/main",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    res_fail = subprocess.run(
        [sys.executable, "driver.py", "deploy"],
        cwd=work_dir,
        env=env,
        text=True,
        capture_output=True,
    )
    assert res_fail.returncode != 0
    combined_err = res_fail.stderr + res_fail.stdout
    assert db_secret not in combined_err
    assert "********" in combined_err

    # Partial .sql file removed, migration (`run`) and application cutover (`--remove-orphans`) never executed!
    assert list(bdir.glob("*.sql")) == []
    fail_mig = json.loads((work_dir / "migration_result.json").read_text(encoding="utf-8"))
    assert fail_mig["status"] == "FAILED"
    assert fail_mig["exit_code"] == 2

    state_fail = json.loads(state_file.read_text(encoding="utf-8"))
    dc_fail = [c["argv"] for c in state_fail["calls"] if c["bin"] == "docker-compose"]
    assert not any("run" in a for a in dc_fail)
    assert not any("--remove-orphans" in a for a in dc_fail)

    if target_type == "REMOTE_SSH_COMPOSE":
        rdir = case_dir / "remote_host" / "opt" / "aof" / "remote" / "releases" / ("d" * 64)
        assert not (rdir / ".aof.env").exists()
        assert not (rdir / ".aof-override.yml").exists()

        # 3. Also test SSH drop mid-cutover: driver's outer fallback `finally: if remote_failed:`
        #    pipes cleanup over `python3 -` stdin (OpenSSH-safe) and removes remote .aof.env & .aof-override.yml!
        state_file.write_text(
            json.dumps({"containers": {}, "drop_first_remote_cutover": True}),
            encoding="utf-8",
        )
        res_drop = subprocess.run(
            [sys.executable, "driver.py", "deploy"],
            cwd=work_dir,
            env=env,
            text=True,
            capture_output=True,
        )
        assert res_drop.returncode != 0
        assert not (rdir / ".aof.env").exists()
        assert not (rdir / ".aof-override.yml").exists()
        drop_state = json.loads(state_file.read_text(encoding="utf-8"))
        assert drop_state["ssh_calls"][-1] == "python3 -"


def test_release_create_in_tx_revalidates_compose_image_overrides_against_toctou(
    api, delivery, tmp_path: Path, monkeypatch
):
    """In-transaction execute() in releases.create re-validates cached compose_bytes against live env.compose_options_json."""
    from app.core.errors import ServiceError
    from app.models import DeploymentEnvironment, PipelineRun, Project
    from app.schemas.deployments import ReleaseCreate

    app, request, run, _, _, _ = api
    root, _, _, _, _ = delivery
    wid = app.state.bootstrap_workspace_id
    ctx = AccessContext(Principal("tester", wid), wid, "admin", new_id())

    repo = tmp_path / "toctou-repo"
    repo.mkdir()
    (repo / "docker-compose.yml").write_text(
        "services:\n"
        "  postgres:\n"
        f"    image: postgres:16.4-alpine@sha256:{DIGEST_A}\n"
        "  backend:\n"
        f"    image: ghcr.io/demo/backend:1.9.4@sha256:{DIGEST_C}\n",
        encoding="utf-8",
    )
    sha = _commit_local_repo(repo, "digest compose")
    app.state.git.roots += (repo.parent,)

    with app.state.sessions.begin() as db:
        proj_row = db.get(Project, run["project_id"])
        assert proj_row is not None
        proj_row.provider = "local"
        proj_row.repository_url = str(repo)
        proj_row.default_branch = "main"
        run_row = db.get(PipelineRun, run["id"])
        assert run_row is not None
        run_row.commit_sha = sha

    env_created = request(
        "POST",
        root + "/environments",
        201,
        json={
            "name": "toctou-prod",
            "require_manual_approval": True,
            "protection_level": "PROTECTED",
            "deploy_mode": "REPO_COMPOSE",
            "entry_service": "backend",
            "compose_options": {
                "selected_services": ["postgres", "backend"],
                "compose_profiles": [],
                "image_overrides": {"postgres": f"postgres:16.4-alpine@sha256:{DIGEST_B}"},
            },
        },
    ).json()

    orig_read_file = app.state.git.read_file

    def mutating_read_file(*args, **kwargs):
        raw = orig_read_file(*args, **kwargs)
        # Simulate concurrent environment PATCH committed right after pre-read external Git I/O!
        with app.state.sessions.begin() as race_db:
            env_race = race_db.get(DeploymentEnvironment, env_created["id"])
            assert env_race is not None
            env_race.compose_options_json = {
                "selected_services": ["postgres", "backend"],
                "compose_profiles": [],
                "image_overrides": {"nonexistent-svc": f"redis:7.4-alpine@sha256:{DIGEST_B}"},
            }
        return raw

    monkeypatch.setattr(app.state.git, "read_file", mutating_read_file)

    with app.state.sessions() as db:
        with pytest.raises(ServiceError) as exc_info:
            releases.create(
                db,
                ctx,
                run["project_id"],
                ReleaseCreate(
                    environment_id=env_created["id"],
                    pipeline_run_id=run["id"],
                ),
                str(uuid4()),
                app.state.build_manifests,
                git=app.state.git,
            )
        assert exc_info.value.status == 422
        assert "nonexistent-svc" in str(exc_info.value)
