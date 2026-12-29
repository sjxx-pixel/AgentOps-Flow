"""Specification tests for hostd 4-layer Compose dependency classification and 3-state Docker control."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from aof_hostd.agent import HostAgent
from aof_hostd.compose_deps import (
    inspect_project_dependencies,
    start_project_dependencies,
    stop_project_dependencies,
)
from aof_hostd.config import Config as HostdConfig
from aof_hostd.project_discovery import inspect_project


COMPLEX_COMPOSE_YAML = """\
services:
  postgres: &pg_anchor
    image: ${KJ_POSTGRES_IMAGE:-pgvector/pgvector:pg15}
    ports:
      - "${PG_PORT:-5432}:5432"
    volumes:
      - pg_data:/var/lib/postgresql/data

  redis:
    image: redis/redis-stack-server:7.2.0-v10
    ports:
      - "6379:6379"

  qdrant:
    image: qdrant/qdrant:v1.11.0
    ports:
      - "6333:6333"

  ollama:
    image: ollama/ollama:latest
    ports:
      - "11434:11434"

  redpanda:
    image: redpandadata/redpanda:v24.1.1
    ports:
      - "9092:9092"

  minio:
    image: minio/minio:RELEASE.2025-01-01T00-00-00Z
    ports:
      - "9000:9000"

  otel-collector:
    image: otel/opentelemetry-collector-contrib:0.108.0
    ports:
      - "4317:4317"

  browserless:
    image: browserless/chrome:latest
    ports:
      - "3002:3000"

  localstack:
    image: localstack/localstack:3.6
    ports:
      - "4566:4566"

  corp-bus:
    image: registry.corp.internal/platform/event-fabric:v2
    ports:
      - "7788:7788"

  corp-pg-mirror:
    image: registry.corp.internal/base/storage-engine:16
    ports:
      - "5433:5432"
    volumes:
      - corp_pg:/var/lib/postgresql/data

  temporal:
    image: temporalio/auto-setup:1.25
    profiles: ["temporal", "full"]
    ports:
      - "7233:7233"

  temporal-ui:
    image: temporalio/ui:2.31.2
    profiles: ["temporal", "full"]
    ports:
      - "8088:8080"

  pgadmin:
    image: dpage/pgadmin4:8
    ports:
      - "5050:80"

  grafana:
    image: grafana/grafana-oss:11.1.0
    ports:
      - "3001:3000"

  sandbox:
    build: ./sandbox
    ports:
      - "8090:8090"

  feedback:
    image: ghcr.io/acme/feedback-service:1.4.0
    ports:
      - "8091:8091"

  redis-worker:
    image: ghcr.io/acme/redis-worker:1.0.0
    depends_on:
      - redis

  db-migrate:
    image: ghcr.io/acme/migrator:1.0.0
    restart: "no"
    command: ["alembic", "upgrade", "head"]
    depends_on:
      - postgres

  backend:
    build:
      context: ./backend
    ports:
      - "8000:8000"
    depends_on:
      postgres:
        condition: service_healthy
      redis:
        condition: service_started
      corp-bus:
        condition: service_started

  api-mirror:
    image: ghcr.io/acme/api-prebuilt:latest
    ports:
      - "8000:8000"

  nginx:
    image: nginx:1.27-alpine
    ports:
      - "80:80"
    depends_on:
      - backend

volumes:
  pg_data:
  corp_pg:
"""


class FakeDockerEnv:
    def __init__(
        self,
        *,
        docker_status: str = "READY",
        compose_ps: list[dict] | None = None,
        global_ps: list[dict] | None = None,
        occupied_ports: dict[int, tuple[int | None, str | None]] | None = None,
    ) -> None:
        self.docker_status = docker_status
        self.compose_ps = list(compose_ps or [])
        self.global_ps = list(global_ps or [])
        self.occupied_ports = dict(occupied_ports or {})
        self.calls: list[list[str]] = []

    def runner(self, argv: list[str], cwd: Path, timeout: float) -> tuple[int, str, str]:
        self.calls.append(list(argv))
        if argv[1:2] == ["info"]:
            if self.docker_status == "NOT_INSTALLED":
                raise FileNotFoundError("docker not found")
            if self.docker_status == "DAEMON_STOPPED":
                return 1, "", "Cannot connect to the Docker daemon"
            return 0, '"27.3.1"\n', ""
        if argv[1:2] == ["ps"]:
            lines = "\n".join(json.dumps(item) for item in self.global_ps)
            return 0, lines, ""
        if argv[1:2] == ["compose"]:
            if "ps" in argv:
                return 0, json.dumps(self.compose_ps), ""
            if "up" in argv:
                idx = argv.index("-d")
                started = argv[idx + 1 :]
                existing = {row["Service"] for row in self.compose_ps}
                for svc in started:
                    if svc not in existing:
                        self.compose_ps.append(
                            {"Service": svc, "State": "running", "Health": "healthy"}
                        )
                return 0, "", ""
            if "stop" in argv:
                idx = argv.index("stop")
                stopped = set(argv[idx + 1 :])
                for row in self.compose_ps:
                    if row["Service"] in stopped:
                        row["State"] = "exited"
                return 0, "", ""
        return 1, "", "unexpected command"

    def check_port_available(self, bind_address: str, port: int) -> bool:
        return port not in self.occupied_ports

    def inspect_port_owner(self, bind_address: str, port: int) -> tuple[int | None, str | None]:
        return self.occupied_ports.get(port, (None, None))


def test_four_layer_classification_broad_catalog_and_anti_false_positive(tmp_path: Path):
    (tmp_path / "docker-compose.yml").write_text(COMPLEX_COMPOSE_YAML, encoding="utf-8")
    fake = FakeDockerEnv(docker_status="DAEMON_STOPPED")

    res = inspect_project_dependencies(
        tmp_path,
        ".",
        local_service_ports=[8000, 5173],
        check_port_available=fake.check_port_available,
        inspect_port_owner=fake.inspect_port_owner,
        runner=fake.runner,
    )

    assert res["has_compose"] is True
    assert res["compose_file"] == "docker-compose.yml"
    by_name = {svc["name"]: svc for svc in res["services"]}

    # Broad positive INFRA coverage (including ${VAR:-default}, port+volume signature, and app depends_on topology)
    expected_default_infra = {
        "postgres",
        "redis",
        "qdrant",
        "ollama",
        "redpanda",
        "minio",
        "otel-collector",
        "browserless",
        "localstack",
        "corp-bus",
        "corp-pg-mirror",
    }
    for name in expected_default_infra:
        assert by_name[name]["role"] == "INFRA", f"{name} should be INFRA"
        assert by_name[name]["default_selected"] is True, f"{name} should default_selected=True"
        assert by_name[name]["selected"] is True

    assert by_name["postgres"]["engine_kind"] == "postgres"
    assert by_name["postgres"]["host_ports"] == [5432]
    assert by_name["corp-pg-mirror"]["engine_kind"] == "postgres"
    assert by_name["corp-bus"]["reason_code"] == "APP_DEPENDS_ON_TARGET"

    # Profile-gated INFRA is recognized as INFRA, but opt-in by default until user selects it
    assert by_name["temporal"]["role"] == "INFRA"
    assert by_name["temporal"]["profiles"] == ["temporal", "full"]
    assert by_name["temporal"]["default_selected"] is False

    # Dev companion UIs are DEV_TOOL and unchecked by default
    for ui_svc in ("temporal-ui", "pgadmin", "grafana"):
        assert by_name[ui_svc]["role"] == "DEV_TOOL"
        assert by_name[ui_svc]["default_selected"] is False

    # Anti-false-positive traps: NEVER selected as INFRA
    assert by_name["sandbox"]["role"] == "APP"
    assert by_name["sandbox"]["default_selected"] is False
    assert by_name["feedback"]["role"] != "INFRA"
    assert by_name["feedback"]["default_selected"] is False
    assert by_name["redis-worker"]["role"] != "INFRA"
    assert by_name["redis-worker"]["default_selected"] is False
    assert by_name["db-migrate"]["role"] == "INIT_JOB"
    assert by_name["db-migrate"]["default_selected"] is False
    assert by_name["backend"]["role"] == "APP"
    assert by_name["api-mirror"]["role"] == "APP"
    assert by_name["api-mirror"]["reason_code"] == "CONFLICTS_LOCAL_SERVICE_PORT"
    assert by_name["nginx"]["role"] == "GATEWAY"
    assert by_name["nginx"]["default_selected"] is False


def test_three_state_reconciliation_skips_running_and_external_and_starts_missing(tmp_path: Path):
    (tmp_path / "docker-compose.yml").write_text(
        """\
services:
  redis:
    image: redis:7-alpine
    ports: ["6379:6379"]
  mysql:
    image: mysql:8.0
    ports: ["3306:3306"]
  qdrant:
    image: qdrant/qdrant:v1.11.0
    ports: ["6333:6333"]
  temporal:
    image: temporalio/auto-setup:1.25
    profiles: ["temporal"]
    ports: ["7233:7233"]
  internal-cache:
    image: valkey/valkey:8-alpine
    expose: ["6379"]
""",
        encoding="utf-8",
    )
    # redis is already running in THIS compose; mysql is satisfied externally by native mysqld.exe on 3306
    fake = FakeDockerEnv(
        docker_status="READY",
        compose_ps=[{"Service": "redis", "State": "running", "Health": "healthy"}],
        occupied_ports={
            6379: (1200, "com.docker.backend.exe"),
            3306: (4412, "mysqld.exe"),
        },
    )

    inspected = inspect_project_dependencies(
        tmp_path,
        ".",
        selected_services=["redis", "mysql", "qdrant", "temporal", "internal-cache"],
        check_port_available=fake.check_port_available,
        inspect_port_owner=fake.inspect_port_owner,
        runner=fake.runner,
    )
    by_name = {s["name"]: s for s in inspected["services"]}
    assert by_name["redis"]["runtime_status"] == "RUNNING_COMPOSE"
    assert by_name["mysql"]["runtime_status"] == "SATISFIED_EXTERNAL"
    assert by_name["qdrant"]["runtime_status"] == "STOPPED"
    assert by_name["internal-cache"]["warning_code"] == "NO_HOST_PORT_PUBLISHED"

    started = start_project_dependencies(
        tmp_path,
        ".",
        services=["redis", "mysql", "qdrant", "temporal"],
        check_port_available=fake.check_port_available,
        inspect_port_owner=fake.inspect_port_owner,
        runner=fake.runner,
    )
    assert started["already_running_services"] == ["redis"]
    assert started["skipped_external_services"] == ["mysql"]
    assert started["started_services"] == ["qdrant", "temporal"]

    up_calls = [c for c in fake.calls if "up" in c]
    assert len(up_calls) == 1
    assert up_calls[0] == [
        "docker",
        "compose",
        "-f",
        "docker-compose.yml",
        "--profile",
        "temporal",
        "up",
        "-d",
        "qdrant",
        "temporal",
    ]

    # Stop only stops RUNNING_COMPOSE services, never down -v and never touches external mysql
    stopped = stop_project_dependencies(
        tmp_path,
        ".",
        services=["redis", "mysql", "qdrant", "temporal"],
        check_port_available=fake.check_port_available,
        inspect_port_owner=fake.inspect_port_owner,
        runner=fake.runner,
    )
    assert set(stopped["stopped_services"]) == {"redis", "qdrant", "temporal"}
    stop_calls = [c for c in fake.calls if "stop" in c]
    assert len(stop_calls) == 1
    assert "mysql" not in stop_calls[0]
    assert "down" not in stop_calls[0]


def test_daemon_stopped_still_succeeds_when_all_selected_satisfied_externally(tmp_path: Path):
    (tmp_path / "docker-compose.yml").write_text(
        """\
services:
  redis:
    image: redis:7-alpine
    ports: ["6379:6379"]
  postgres:
    image: postgres:16-alpine
    ports: ["5432:5432"]
""",
        encoding="utf-8",
    )
    fake = FakeDockerEnv(
        docker_status="DAEMON_STOPPED",
        occupied_ports={
            6379: (2100, "redis-server.exe"),
            5432: (3300, None),  # Windows elevated system service where image name is hidden
        },
    )

    started = start_project_dependencies(
        tmp_path,
        ".",
        check_port_available=fake.check_port_available,
        inspect_port_owner=fake.inspect_port_owner,
        runner=fake.runner,
    )
    assert started["started_services"] == []
    assert started["skipped_external_services"] == ["redis", "postgres"]
    assert started["inspection"]["summary"]["all_selected_ready"] is True


def test_unrelated_port_conflict_blocks_start_before_docker_compose_up(tmp_path: Path):
    (tmp_path / "docker-compose.yml").write_text(
        """\
services:
  redis:
    image: redis:7-alpine
    ports: ["6379:6379"]
""",
        encoding="utf-8",
    )
    fake = FakeDockerEnv(
        docker_status="READY",
        occupied_ports={6379: (9988, "python.exe")},
    )

    with pytest.raises(ValueError, match="DEPENDENCY_PORT_CONFLICT"):
        start_project_dependencies(
            tmp_path,
            ".",
            check_port_available=fake.check_port_available,
            inspect_port_owner=fake.inspect_port_owner,
            runner=fake.runner,
        )
    assert not any("up" in c for c in fake.calls)


def test_composeless_project_broad_manifest_detection_and_external_port_probe(tmp_path: Path):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\ndependencies = ["fastapi", "asyncpg>=0.29", "ollama>=0.3"]\n',
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "name": "web",
                "dependencies": {
                    "ioredis": "^5.4.1",
                    "@qdrant/js-client-rest": "^1.11.0",
                    "kafkajs": "^2.2.4",
                },
                "scripts": {"dev": "vite"},
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "main.py").write_text(
        "from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8"
    )

    proj = inspect_project(tmp_path, ".")
    ext_names = {d["name"] for d in proj["external_dependencies"]}
    assert {"postgresql", "ollama", "redis", "qdrant", "kafka"} <= ext_names

    fake = FakeDockerEnv(
        docker_status="READY",
        global_ps=[
            {
                "Names": "global-redis",
                "Image": "redis:7-alpine",
                "Ports": "0.0.0.0:6379->6379/tcp",
            },
            {
                "Names": "global-qdrant",
                "Image": "qdrant/qdrant:v1.11.0",
                "Ports": "0.0.0.0:6333-6334->6333-6334/tcp",
            },
        ],
        occupied_ports={
            6379: (1200, "com.docker.backend.exe"),
            6333: (1200, "com.docker.backend.exe"),
            11434: (5500, "ollama.exe"),
        },
    )
    res = inspect_project_dependencies(
        tmp_path,
        ".",
        external_hints=proj["external_dependencies"],
        check_port_available=fake.check_port_available,
        inspect_port_owner=fake.inspect_port_owner,
        runner=fake.runner,
    )
    assert res["has_compose"] is False
    code_by_engine = {item["engine_kind"]: item for item in res["code_dependencies"]}
    assert code_by_engine["redis"]["runtime_status"] == "SATISFIED_EXTERNAL"
    assert code_by_engine["qdrant"]["runtime_status"] == "SATISFIED_EXTERNAL"
    assert code_by_engine["ollama"]["runtime_status"] == "SATISFIED_EXTERNAL"
    assert code_by_engine["postgres"]["runtime_status"] == "NOT_RUNNING"
    assert code_by_engine["kafka"]["runtime_status"] == "NOT_RUNNING"
    # Zero files created in user project directory
    assert not (tmp_path / "docker-compose.yml").exists()


def test_portless_infra_services_inject_ephemeral_loopback_override_outside_repo(tmp_path: Path):
    """Compose INFRA services without `ports:` (e.g. full-container manifests) auto-bind 127.0.0.1 loopback ports."""
    (tmp_path / "docker-compose.yml").write_text(
        """\
services:
  mysql:
    image: mysql:8.0
  redis:
    image: redis:7-alpine
  backend:
    build: ./backend
""",
        encoding="utf-8",
    )
    captured_overrides: list[str] = []
    override_paths: list[Path] = []
    fake = FakeDockerEnv(docker_status="READY")
    orig_runner = fake.runner

    def spy_runner(argv: list[str], cwd: Path, timeout: float) -> tuple[int, str, str]:
        if "up" in argv and argv.count("-f") == 2:
            second_f = argv[argv.index("-f", argv.index("-f") + 1) + 1]
            p = Path(second_f)
            override_paths.append(p)
            captured_overrides.append(p.read_text(encoding="utf-8"))
        return orig_runner(argv, cwd, timeout)

    res = start_project_dependencies(
        tmp_path,
        ".",
        check_port_available=fake.check_port_available,
        inspect_port_owner=fake.inspect_port_owner,
        runner=spy_runner,
    )
    assert res["started_services"] == ["mysql", "redis"]
    assert len(captured_overrides) == 1
    assert '127.0.0.1:3306:3306' in captured_overrides[0]
    assert '127.0.0.1:6379:6379' in captured_overrides[0]
    # Ephemeral override lives outside project root and is unlinked immediately in finally
    assert override_paths[0].parent != tmp_path
    assert not override_paths[0].exists()
    assert list(tmp_path.iterdir()) == [tmp_path / "docker-compose.yml"]


def test_wildcard_compose_files_pgbouncer_attu_and_agent_error_code_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Wildcard `docker-compose.scale.yml` is discovered and `HostAgent._command` preserves Docker error codes."""
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n  redis:\n    image: redis:7-alpine\n    ports: ['6379:6379']\n",
        encoding="utf-8",
    )
    (tmp_path / "docker-compose.scale.yml").write_text(
        "services:\n  pgbouncer:\n    image: edoburu/pgbouncer:v1.23.1-p0\n  attu:\n    image: zilliz/attu:latest\n",
        encoding="utf-8",
    )
    fake = FakeDockerEnv(docker_status="DAEMON_STOPPED")
    res = inspect_project_dependencies(
        tmp_path,
        ".",
        compose_file="docker-compose.scale.yml",
        check_port_available=fake.check_port_available,
        inspect_port_owner=fake.inspect_port_owner,
        runner=fake.runner,
    )
    assert res["available_compose_files"] == ["docker-compose.yml", "docker-compose.scale.yml"]
    by_name = {s["name"]: s for s in res["services"]}
    assert by_name["pgbouncer"]["role"] == "INFRA"
    assert by_name["pgbouncer"]["engine_kind"] == "db_pooler"
    assert by_name["attu"]["role"] == "DEV_TOOL"

    # Verify HostAgent._command preserves DOCKER_DAEMON_UNAVAILABLE rather than scrubbing to COMMAND_FAILED
    import aof_hostd.compose_deps as cd_mod

    monkeypatch.setattr(cd_mod, "default_docker_runner", fake.runner)
    delivered: list[tuple[str, dict]] = []

    class DummyClient:
        def request(self, path: str, payload: dict | None = None):
            delivered.append((path, payload or {}))
            return {}

    cfg = HostdConfig(tmp_path / "state.json")
    cfg.data.update(
        host_id="h-1",
        workspace_id="ws-1",
        roots={"root-k": str(tmp_path)},
        active_runtimes={},
    )
    agent = HostAgent(cfg, client=DummyClient())  # type: ignore[arg-type]
    agent._command(
        {
            "id": "cmd-1",
            "host_id": "h-1",
            "command_type": "COMPOSE_DEPS",
            "target_type": "AUTHORIZED_ROOT",
            "target_id": "r-1",
            "client_run_token": "tok-1",
            "expires_at": "2099-01-01T00:00:00+00:00",
            "payload_json": {
                "opaque_root_key": "root-k",
                "relative_path": ".",
                "action": "START",
            },
        }
    )
    assert len(delivered) == 1
    assert delivered[0][1] == {"status": "FAILED", "error_code": "DOCKER_DAEMON_UNAVAILABLE"}
