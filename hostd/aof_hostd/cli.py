import argparse
import json
import os
import sys
from getpass import getpass
from pathlib import Path

from .agent import HostAgent
from .client import Client
from .config import ROOT_KEY, Config, loopback
from .discovery import authorized


def main():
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
    args = parser.parse_args()
    config = Config(args.state_dir)
    if args.action == "status" or (args.action == "root" and args.operation == "list"):
        return dispatch(parser, args, config)
    # One writer per state directory. A second poller cannot prove absence
    # while the first poller is launching a process or persisting ownership.
    if os.name != "nt":
        raise NotImplementedError("Non-Windows companion is P10-D")
    import msvcrt

    config.directory.mkdir(parents=True, exist_ok=True)
    with (config.directory / "hostd.lock").open("a+b") as lock:
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            parser.error("State directory in use by another companion")
        locked = Config(config.directory)
        if not locked.path.exists():
            locked.save()
        dispatch(parser, args, locked)


def dispatch(parser, args, config):
    data = config.data
    if args.action == "pair":
        if data["active_runtimes"]:
            parser.error("Stop tracked runtimes before pairing")
        data["control_plane_url"] = loopback(args.url)
        reply = Client(config).request(
            "/pair",
            dict(
                pairing_token=args.token or getpass("Pairing token "),
                host_fingerprint=data["host_fingerprint"],
                os_family="WINDOWS",
            ),
        )
        if data["host_id"] and data["workspace_id"] != reply["workspace_id"]:
            data["roots"].clear()
        for field in ("host_id", "workspace_id", "device_key_id", "device_secret"):
            data[field] = reply[field]
        config.save()
        print(data["host_id"])
    elif args.action == "root":
        roots = data["roots"]
        if args.operation == "list":
            print(json.dumps(roots))
            return
        if not ROOT_KEY.fullmatch(args.key):
            parser.error("Invalid opaque root key")
        if args.operation == "add":
            if args.key in roots:
                parser.error("Root already exists")
            new_path = authorized(args.path.absolute())
            new_real = Path(os.path.normcase(os.path.realpath(new_path, strict=True)))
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
            roots[args.key] = str(new_path)
        else:
            roots.pop(args.key, None)
        config.save()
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
                    "roots": list(data["roots"]),
                    "active_runtimes": list(data["active_runtimes"]),
                }
            )
        )
