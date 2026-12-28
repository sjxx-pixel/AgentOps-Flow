import argparse
import json
import os
import sys
from getpass import getpass
from pathlib import Path

from .agent import HostAgent, default_process_manager
from .client import Client
from .config import ROOT_KEY, Config, detect_os_family, loopback
from .discovery import authorized
from .process import ManagedProcessIdentity, ProcessManager


def _acquire_writer_lock(lock_file) -> None:
    lock_file.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
        return
    if sys.platform.startswith("linux"):
        import fcntl

        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return
    raise NotImplementedError("Host companion is supported on Windows and Linux")


def _prune_dead_runtimes(
    config: Config, manager: ProcessManager | None = None
) -> None:
    """Remove tracked active_runtimes whose OS processes are no longer alive."""
    active = config.data.get("active_runtimes")
    if not isinstance(active, dict) or not active:
        return
    proc_mgr = manager or default_process_manager()
    stale_ids: list[str] = []
    for runtime_id, row in list(active.items()):
        if not isinstance(row, dict) or row.get("terminal_confirmed"):
            stale_ids.append(runtime_id)
            continue
        pid = row.get("pid")
        started_at = row.get("process_started_at")
        job_name = row.get("job_name")
        if not (
            isinstance(pid, int)
            and pid > 0
            and isinstance(started_at, str)
            and started_at
            and isinstance(job_name, str)
            and job_name
        ):
            stale_ids.append(runtime_id)
            continue
        try:
            status = proc_mgr.inspect(
                ManagedProcessIdentity(pid, started_at, job_name)
            )
        except OSError:
            status = "UNKNOWN"
        if status != "RUNNING":
            stale_ids.append(runtime_id)
    if stale_ids:
        for runtime_id in stale_ids:
            active.pop(runtime_id, None)
        config.save()


def _warn_overlapping_roots(roots: dict[str, str], new_real: Path) -> None:
    for existing_key, existing_raw in roots.items():
        try:
            ex_real = Path(
                os.path.normcase(os.path.realpath(existing_raw, strict=True))
            )
        except OSError:
            continue
        if (
            new_real == ex_real
            or new_real.is_relative_to(ex_real)
            or ex_real.is_relative_to(new_real)
        ):
            print(
                f"Warning: directory overlaps existing authorized root '{existing_key}'. "
                "Overlapping project bindings across roots will be blocked.",
                file=sys.stderr,
            )


def _dispatch_root(parser, args, config: Config) -> None:
    if args.operation == "list":
        print(json.dumps(config.data["roots"]))
        return
    if not ROOT_KEY.fullmatch(args.key):
        parser.error("Invalid opaque root key")
    new_path: Path | None = None
    new_real: Path | None = None
    if args.operation == "add":
        new_path = authorized(args.path.absolute())
        new_real = Path(os.path.normcase(os.path.realpath(new_path, strict=True)))

    def _apply(roots: dict[str, str]) -> None:
        if args.operation == "add":
            if args.key in roots:
                parser.error("Root already exists")
            assert new_path is not None and new_real is not None
            _warn_overlapping_roots(roots, new_real)
            roots[args.key] = str(new_path)
        else:
            roots.pop(args.key, None)

    try:
        config.mutate_roots(_apply)
    except TimeoutError:
        parser.error("State file busy; retry shortly")


def main(argv: list[str] | None = None):
    parser = argparse.ArgumentParser(
        prog="aof-hostd", description="Only run trusted local developer projects."
    )
    parser.add_argument("--state-dir")
    commands = parser.add_subparsers(dest="action", required=True)
    pair = commands.add_parser("pair")
    pair.add_argument("--url", default="http://127.0.0.1:18000")
    pair.add_argument("--token")
    root = commands.add_parser("root").add_subparsers(dest="operation", required=True)
    add = root.add_parser("add")
    add.add_argument("key")
    add.add_argument("path", type=Path)
    root.add_parser("remove").add_argument("key")
    root.add_parser("list")
    run = commands.add_parser("run")
    run.add_argument("--once", action="store_true")
    run.add_argument("--poll-interval", type=float, default=1.0)
    commands.add_parser("status")
    args = parser.parse_args(argv)
    config = Config(args.state_dir)
    if args.action in {"status", "root"}:
        return dispatch(parser, args, config)
    # One writer per state directory for pair/run. A second poller cannot prove
    # absence while the first poller is launching a process or persisting ownership.
    config.directory.mkdir(parents=True, exist_ok=True)
    with (config.directory / "hostd.lock").open("a+b") as lock:
        try:
            _acquire_writer_lock(lock)
        except OSError:
            parser.error("State directory in use by another companion")
        locked = Config(config.directory)
        if not locked.path.exists():
            locked.save()
        dispatch(parser, args, locked)


def dispatch(parser, args, config):
    data = config.data
    if args.action == "pair":
        _prune_dead_runtimes(config)
        if data["active_runtimes"]:
            parser.error("Stop tracked runtimes before pairing")
        data["control_plane_url"] = loopback(args.url)
        reply = Client(config).request(
            "/pair",
            dict(
                pairing_token=args.token or getpass("Pairing token "),
                host_fingerprint=data["host_fingerprint"],
                os_family=detect_os_family(),
            ),
        )
        roots_cleared = False
        if data["host_id"] and (
            data["host_id"] != reply["host_id"]
            or data["workspace_id"] != reply["workspace_id"]
        ):
            data["roots"].clear()
            roots_cleared = True
        for field in ("host_id", "workspace_id", "device_key_id", "device_secret"):
            data[field] = reply[field]
        config.save(preserve_disk_roots=not roots_cleared)
        print(data["host_id"])
    elif args.action == "root":
        _dispatch_root(parser, args, config)
    elif args.action == "run":
        agent = HostAgent(config)
        if args.once:
            agent.run_once()
        else:
            agent.run_forever(args.poll_interval)
    else:
        print(
            json.dumps(
                {
                    **{
                        k: data[k]
                        for k in (
                            "control_plane_url",
                            "workspace_id",
                            "host_id",
                            "host_fingerprint",
                        )
                    },
                    "os_family": detect_os_family(),
                    "roots": list(data["roots"]),
                    "active_runtimes": list(data["active_runtimes"]),
                }
            )
        )
