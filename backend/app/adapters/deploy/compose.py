"""Platform-owned Compose target specification shared by local and Jenkins workers."""

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from app.adapters.protocols import ReleaseSpec
from .compose_guard import validate_probe_path

COMPONENT = r"[a-z0-9]+(?:[._-][a-z0-9]+)*"
IMAGE = rf"(?:{COMPONENT}(?::[0-9]{{1,5}})?/)*(?:{COMPONENT})(?::[A-Za-z0-9_][A-Za-z0-9_.-]{{0,127}})?"
DIGEST = r"[0-9a-f]{64}"


@dataclass(frozen=True)
class ComposeReleaseSpec(ReleaseSpec):
    image_tag: str
    compose_project_name: str
    commit_sha: str
    deploy_mode: str = "MANAGED_IMAGE"
    target_type: str = "LOCAL_COMPOSE"
    compose_file: str = "docker-compose.yml"
    entry_service: str | None = None
    container_port: int = 8080
    probe_mode: str = "HTTP"
    health_path: str = "/health"
    ready_path: str | None = "/ready"
    project_id: str = ""
    repository_url: str = ""
    branch: str = "main"
    env_credential_id: str | None = None
    allowed_bind_prefixes: tuple[str, ...] = ()
    ssh_host: str | None = None
    ssh_port: int = 22
    ssh_user: str | None = None
    ssh_credential_id: str | None = None
    ssh_known_hosts: str | None = None
    remote_deploy_dir: str | None = None
    expected_compose_sha256: str | None = None
    no_build: bool = False
    source_mode: str = "GIT"
    source_snapshot_id: str | None = None
    snapshot_fetch_token: str | None = None
    provider: str | None = None
    pre_deploy_migration: dict | None = None


def manifest(spec: ComposeReleaseSpec) -> str:
    project = spec.compose_project_name
    port = int(spec.container_port)
    if (
        len(spec.image_tag) > 255
        or not re.fullmatch(IMAGE, spec.image_tag)
        or not re.fullmatch(DIGEST, spec.image_digest)
        or not re.fullmatch(
            r"aof-target-[a-f0-9]{8}-[a-f0-9]{8}-[a-z0-9-]{1,20}", project
        )
        or not 1 <= port <= 65535
    ):
        raise ValueError("Invalid deployment target or image reference")
    health_path = validate_probe_path(spec.health_path) or "/health"
    ready_path = validate_probe_path(spec.ready_path)
    if spec.probe_mode == "TCP":
        probe = (
            "import socket; "
            f"s = socket.create_connection(('127.0.0.1', {port}), timeout=2); "
            "s.close()"
        )
    else:
        paths = (health_path, ready_path) if ready_path else (health_path,)
        probe = (
            "from urllib.request import urlopen; "
            f"[urlopen('http://127.0.0.1:{port}' + p, timeout=2).close() "
            f"for p in {paths!r}]"
        )
    service = {
        "image": f"{spec.image_tag}@sha256:{spec.image_digest}",
        "pull_policy": "if_not_present",
        "environment": {"DEMO_DATA_DIR": "/var/lib/aof-data"},
        "volumes": ["app_data:/var/lib/aof-data"],
        "cpus": 1,
        "mem_limit": "512m",
        "pids_limit": 128,
        "security_opt": ["no-new-privileges:true"],
        "cap_drop": ["ALL"],
        "healthcheck": {
            "test": ["CMD", "python", "-c", probe],
            "interval": "2s",
            "timeout": "5s",
            "retries": 10,
        },
    }
    if spec.env_credential_id:
        service["env_file"] = [".aof.env"]
    volume_init = {
        "image": service["image"],
        "pull_policy": service["pull_policy"],
        "user": "0:0",
        "entrypoint": [
            "python",
            "-I",
            "-S",
            "-c",
            "import os; os.chmod('/var/lib/aof-data', 0o1777)",
        ],
        "volumes": service["volumes"],
        "network_mode": "none",
        "read_only": True,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "cpus": 0.25,
        "mem_limit": "64m",
        "pids_limit": 16,
        "healthcheck": {"disable": True},
    }
    service["depends_on"] = {
        "volume-init": {"condition": "service_completed_successfully"}
    }
    return json.dumps(
        {
            "services": {"app": service, "volume-init": volume_init},
            "volumes": {"app_data": {"name": project + "_app_data"}},
        }
    )


def compose_command(
    spec: ComposeReleaseSpec,
    *,
    wait: bool = True,
    recreate: bool = True,
    env_file: str | None = None,
) -> list[str]:
    return [
        "docker-compose",
        "-p",
        spec.compose_project_name,
        "-f",
        "compose.json",
        *(["--env-file", env_file] if env_file else []),
        "up",
        "-d",
        *(["--wait", "--wait-timeout", "60"] if wait else []),
        *([] if recreate else ["--no-recreate"]),
        "app",
    ]


class SubprocessComposeRunner:
    """Run on a controlled Compose v2 target with the docker-compose entry point."""

    def deploy(self, spec: ComposeReleaseSpec) -> None:
        with TemporaryDirectory() as directory:
            Path(directory, "compose.json").write_text(manifest(spec), encoding="utf8")
            subprocess.run(
                compose_command(spec),
                cwd=directory,
                shell=False,
                check=True,
                timeout=120,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
