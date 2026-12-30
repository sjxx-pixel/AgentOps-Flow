"""Trusted-CD worker driver part 2: remote SSH staging, health polling, rollback, and CLI main."""

_WORKER_DRIVER_REMOTE_PY = r'''def _resolve_remote_compose_bin() -> list[str]:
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
                    compose_relpath=cfg.get("compose_file"),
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
                compose_relpath=cfg.get("compose_file"),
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
