"""Generalized infrastructure dependency catalog, manifest parser, and starter Compose renderer.

Security & architecture invariants:
- Pure, deterministic, static analysis & rendering (never executes repository code or shells).
- Zero hardcoded project names, private paths, or plaintext passwords.
- Every rendered Compose manifest is verified through `compose_guard.validate_repo_compose`.
- PROTECTED previews enforce `@sha256:[0-9a-f]{64}` digest-locked OCI image references.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import re
import tomllib
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator
import yaml  # type: ignore[import-untyped]

from app.adapters.deploy.compose_guard import (
    DIGEST_LOCKED_IMAGE_RE,
    validate_repo_compose,
    validate_service_name,
)
from app.core.errors import invalid
from app.domains.deployments.state_profile import StateProfileReport

DependencyKind = Literal[
    "postgres",
    "mysql",
    "mariadb",
    "redis",
    "mongodb",
    "minio",
    "qdrant",
    "rabbitmq",
]
DependencyProvisionMode = Literal["COMPOSE", "EXTERNAL"]
ProtectionLevel = Literal["STANDARD", "PROTECTED"]

_OCI_IMAGE_REF_RE = re.compile(
    r"^(?:[A-Za-z0-9][A-Za-z0-9.-]*(?::[0-9]{1,5})?/)?"
    r"[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)*"
    r"(?::[A-Za-z0-9_][A-Za-z0-9._-]{0,127})?"
    r"(?:@sha256:[0-9a-f]{64})?$"
)
_REQ_PKG_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9_.-]*)(?:\[([A-Za-z0-9_,.-]+)\])?")

_INFRA_IMAGE_TOKENS: dict[str, tuple[str, ...]] = {
    "postgres": ("postgres", "postgis", "pgvector", "timescaledb"),
    "mysql": ("mysql", "percona", "percona-server"),
    "mariadb": ("mariadb",),
    "redis": ("redis", "valkey", "dragonfly"),
    "mongodb": ("mongo", "mongodb"),
    "minio": ("minio",),
    "qdrant": ("qdrant",),
    "rabbitmq": ("rabbitmq",),
}
_EXTRA_INFRA_IMAGE_PREFIXES = (
    "milvus",
    "weaviate",
    "chromadb",
    "elasticsearch",
    "opensearch",
    "clickhouse",
    "kafka",
    "redpanda",
    "zookeeper",
    "etcd",
    "neo4j",
    "memcached",
    "nats",
)
_INFRA_SERVICE_NAMES = frozenset(
    {
        "postgres",
        "postgresql",
        "mysql",
        "mariadb",
        "db",
        "database",
        "redis",
        "valkey",
        "cache",
        "mongo",
        "mongodb",
        "minio",
        "qdrant",
        "rabbitmq",
        "milvus",
        "weaviate",
        "chromadb",
        "elasticsearch",
        "opensearch",
        "clickhouse",
        "kafka",
        "etcd",
        "neo4j",
    }
)

_PY_PACKAGE_TO_KIND: dict[str, DependencyKind] = {
    "psycopg": "postgres",
    "psycopg-binary": "postgres",
    "psycopg2": "postgres",
    "psycopg2-binary": "postgres",
    "asyncpg": "postgres",
    "pg8000": "postgres",
    "pgvector": "postgres",
    "pymysql": "mysql",
    "mysqlclient": "mysql",
    "aiomysql": "mysql",
    "mysql-connector-python": "mysql",
    "asyncmy": "mysql",
    "mariadb": "mariadb",
    "redis": "redis",
    "aioredis": "redis",
    "arq": "redis",
    "rq": "redis",
    "pymongo": "mongodb",
    "motor": "mongodb",
    "beanie": "mongodb",
    "mongoengine": "mongodb",
    "minio": "minio",
    "qdrant-client": "qdrant",
    "pika": "rabbitmq",
    "aio-pika": "rabbitmq",
    "kombu": "rabbitmq",
    "amqp": "rabbitmq",
}

_JS_PACKAGE_TO_KIND: dict[str, DependencyKind] = {
    "pg": "postgres",
    "postgres": "postgres",
    "pg-promise": "postgres",
    "@neondatabase/serverless": "postgres",
    "@vercel/postgres": "postgres",
    "mysql": "mysql",
    "mysql2": "mysql",
    "mariadb": "mariadb",
    "redis": "redis",
    "ioredis": "redis",
    "@redis/client": "redis",
    "bull": "redis",
    "bullmq": "redis",
    "mongodb": "mongodb",
    "mongoose": "mongodb",
    "minio": "minio",
    "@qdrant/js-client-rest": "qdrant",
    "@qdrant/qdrant-js": "qdrant",
    "amqplib": "rabbitmq",
    "amqp-connection-manager": "rabbitmq",
    "rascal": "rabbitmq",
}

_CONTENT_PATTERNS: tuple[tuple[DependencyKind, re.Pattern[str]], ...] = (
    (
        "postgres",
        re.compile(
            r"(?<![A-Za-z0-9_+])postgres(?:ql)?(?:\+[a-z0-9_]+)?://|\bPOSTGRES_(?:PASSWORD|HOST|DB|USER)\b|"
            r"provider\s*=\s*['\"]postgresql['\"]",
            re.IGNORECASE,
        ),
    ),
    (
        "mysql",
        re.compile(
            r"(?<![A-Za-z0-9_+])mysql(?:\+[a-z0-9_]+)?://|\bMYSQL_(?:PASSWORD|ROOT_PASSWORD|HOST|DATABASE)\b|"
            r"provider\s*=\s*['\"]mysql['\"]",
            re.IGNORECASE,
        ),
    ),
    (
        "mariadb",
        re.compile(
            r"(?<![A-Za-z0-9_+])mariadb(?:\+[a-z0-9_]+)?://|\bMARIADB_(?:PASSWORD|ROOT_PASSWORD|HOST|DATABASE)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "redis",
        re.compile(
            r"(?<![A-Za-z0-9_+])rediss?://|\bREDIS_(?:URL|HOST|PASSWORD)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "mongodb",
        re.compile(
            r"(?<![A-Za-z0-9_+])mongodb(?:\+srv)?://|\bMONGO(?:DB)?_(?:URI|URL|INITDB_ROOT_PASSWORD)\b|"
            r"provider\s*=\s*['\"]mongodb['\"]",
            re.IGNORECASE,
        ),
    ),
    (
        "minio",
        re.compile(
            r"\bMINIO_(?:ROOT_PASSWORD|ROOT_USER|ENDPOINT)\b|\bfrom\s+minio\s+import\b",
            re.IGNORECASE,
        ),
    ),
    (
        "qdrant",
        re.compile(
            r"\bQDRANT_(?:URL|HOST|API_KEY)\b|\bQdrantClient\s*\(",
            re.IGNORECASE,
        ),
    ),
    (
        "rabbitmq",
        re.compile(
            r"(?<![A-Za-z0-9_+])amqps?://|\b(?:AMQP_URL|RABBITMQ_DEFAULT_PASS|RABBITMQ_URL|RABBITMQ_HOST)\b",
            re.IGNORECASE,
        ),
    ),
)

_LOCAL_EVIDENCE_ALIASES: dict[str, DependencyKind] = {
    "postgres": "postgres",
    "postgresql": "postgres",
    "pg": "postgres",
    "pgvector": "postgres",
    "postgis": "postgres",
    "mysql": "mysql",
    "mariadb": "mariadb",
    "redis": "redis",
    "valkey": "redis",
    "mongodb": "mongodb",
    "mongo": "mongodb",
    "minio": "minio",
    "qdrant": "qdrant",
    "rabbitmq": "rabbitmq",
    "amqp": "rabbitmq",
}


@dataclass(frozen=True)
class CatalogDependencySpec:
    kind: DependencyKind
    label: str
    default_service_name: str
    default_image: str
    recommended_images: tuple[str, ...]
    volume_target: str
    infra_env: tuple[tuple[str, str], ...]
    healthcheck: dict[str, Any]
    compose_dotenv_lines: tuple[str, ...]
    compose_required_keys: tuple[str, ...]
    external_env_keys: tuple[str, ...]
    env_keys: tuple[str, ...]
    primary_url_key: str
    fallback_url_key: str
    compose_command: tuple[str, ...] | None = None

    def build_compose_app_env(
        self, service_name: str, url_key: str
    ) -> list[tuple[str, str]]:
        if self.kind == "postgres":
            return [
                (
                    url_key,
                    f"postgresql://${{POSTGRES_USER:-app}}:${{POSTGRES_PASSWORD}}@{service_name}:5432/${{POSTGRES_DB:-app}}",
                )
            ]
        if self.kind == "mysql":
            return [
                (
                    url_key,
                    f"mysql://${{MYSQL_USER:-app}}:${{MYSQL_PASSWORD}}@{service_name}:3306/${{MYSQL_DATABASE:-app}}",
                )
            ]
        if self.kind == "mariadb":
            return [
                (
                    url_key,
                    f"mysql://${{MARIADB_USER:-app}}:${{MARIADB_PASSWORD}}@{service_name}:3306/${{MARIADB_DATABASE:-app}}",
                )
            ]
        if self.kind == "redis":
            return [
                (
                    url_key,
                    f"redis://:${{REDIS_PASSWORD}}@{service_name}:6379/0",
                )
            ]
        if self.kind == "mongodb":
            return [
                (
                    url_key,
                    f"mongodb://${{MONGO_INITDB_ROOT_USERNAME:-root}}:${{MONGO_INITDB_ROOT_PASSWORD}}@{service_name}:27017/app?authSource=admin",
                )
            ]
        if self.kind == "minio":
            return [
                ("S3_ENDPOINT_URL", f"http://{service_name}:9000"),
                ("S3_ACCESS_KEY", "${MINIO_ROOT_USER:-minioadmin}"),
                ("S3_SECRET_KEY", "${MINIO_ROOT_PASSWORD}"),
            ]
        if self.kind == "qdrant":
            return [
                ("QDRANT_URL", f"http://{service_name}:6333"),
                ("QDRANT_API_KEY", "${QDRANT_API_KEY}"),
            ]
        return [
            (
                url_key,
                f"amqp://${{RABBITMQ_DEFAULT_USER:-app}}:${{RABBITMQ_DEFAULT_PASS}}@{service_name}:5672/",
            )
        ]


DEPENDENCY_CATALOG: tuple[CatalogDependencySpec, ...] = (
    CatalogDependencySpec(
        kind="postgres",
        label="PostgreSQL",
        default_service_name="postgres",
        default_image="postgres:16-alpine",
        recommended_images=(
            "postgres:17-alpine",
            "postgres:16-alpine",
            "postgres:15-alpine",
            "pgvector/pgvector:pg16",
        ),
        volume_target="/var/lib/postgresql/data",
        infra_env=(
            ("POSTGRES_USER", "${POSTGRES_USER:-app}"),
            ("POSTGRES_DB", "${POSTGRES_DB:-app}"),
            ("POSTGRES_PASSWORD", "${POSTGRES_PASSWORD:?required}"),
        ),
        healthcheck={
            "test": [
                "CMD-SHELL",
                "pg_isready -U $${POSTGRES_USER:-app} -d $${POSTGRES_DB:-app}",
            ],
            "interval": "5s",
            "timeout": "5s",
            "retries": 10,
        },
        compose_dotenv_lines=(
            "POSTGRES_USER=app",
            "POSTGRES_DB=app",
            "POSTGRES_PASSWORD=changeme",
        ),
        compose_required_keys=("POSTGRES_PASSWORD",),
        external_env_keys=("DATABASE_URL",),
        env_keys=("DATABASE_URL", "POSTGRES_PASSWORD"),
        primary_url_key="DATABASE_URL",
        fallback_url_key="POSTGRES_URL",
    ),
    CatalogDependencySpec(
        kind="mysql",
        label="MySQL",
        default_service_name="mysql",
        default_image="mysql:8.4",
        recommended_images=(
            "mysql:8.4",
            "mysql:8.0",
            "mysql:9.1",
            "percona/percona-server:8.0",
        ),
        volume_target="/var/lib/mysql",
        infra_env=(
            ("MYSQL_DATABASE", "${MYSQL_DATABASE:-app}"),
            ("MYSQL_USER", "${MYSQL_USER:-app}"),
            ("MYSQL_PASSWORD", "${MYSQL_PASSWORD:?required}"),
            ("MYSQL_ROOT_PASSWORD", "${MYSQL_ROOT_PASSWORD:?required}"),
        ),
        healthcheck={
            "test": ["CMD", "mysqladmin", "ping", "-h", "127.0.0.1", "--silent"],
            "interval": "5s",
            "timeout": "5s",
            "retries": 12,
        },
        compose_dotenv_lines=(
            "MYSQL_DATABASE=app",
            "MYSQL_USER=app",
            "MYSQL_PASSWORD=changeme",
            "MYSQL_ROOT_PASSWORD=changeme",
        ),
        compose_required_keys=("MYSQL_PASSWORD", "MYSQL_ROOT_PASSWORD"),
        external_env_keys=("DATABASE_URL",),
        env_keys=("DATABASE_URL", "MYSQL_PASSWORD", "MYSQL_ROOT_PASSWORD"),
        primary_url_key="DATABASE_URL",
        fallback_url_key="MYSQL_DATABASE_URL",
    ),
    CatalogDependencySpec(
        kind="mariadb",
        label="MariaDB",
        default_service_name="mariadb",
        default_image="mariadb:11.4",
        recommended_images=(
            "mariadb:11.4",
            "mariadb:11.2",
            "mariadb:10.11",
        ),
        volume_target="/var/lib/mysql",
        infra_env=(
            ("MARIADB_DATABASE", "${MARIADB_DATABASE:-app}"),
            ("MARIADB_USER", "${MARIADB_USER:-app}"),
            ("MARIADB_PASSWORD", "${MARIADB_PASSWORD:?required}"),
            ("MARIADB_ROOT_PASSWORD", "${MARIADB_ROOT_PASSWORD:?required}"),
        ),
        healthcheck={
            "test": ["CMD", "healthcheck.sh", "--connect", "--innodb_initialized"],
            "interval": "5s",
            "timeout": "5s",
            "retries": 12,
        },
        compose_dotenv_lines=(
            "MARIADB_DATABASE=app",
            "MARIADB_USER=app",
            "MARIADB_PASSWORD=changeme",
            "MARIADB_ROOT_PASSWORD=changeme",
        ),
        compose_required_keys=("MARIADB_PASSWORD", "MARIADB_ROOT_PASSWORD"),
        external_env_keys=("DATABASE_URL",),
        env_keys=("DATABASE_URL", "MARIADB_PASSWORD", "MARIADB_ROOT_PASSWORD"),
        primary_url_key="DATABASE_URL",
        fallback_url_key="MARIADB_DATABASE_URL",
    ),
    CatalogDependencySpec(
        kind="redis",
        label="Redis",
        default_service_name="redis",
        default_image="redis:7-alpine",
        recommended_images=(
            "redis:7.4-alpine",
            "redis:7-alpine",
            "redis:6.2-alpine",
            "valkey/valkey:8-alpine",
        ),
        volume_target="/data",
        infra_env=(("REDIS_PASSWORD", "${REDIS_PASSWORD:?required}"),),
        compose_command=(
            "redis-server",
            "--appendonly",
            "yes",
            "--requirepass",
            "${REDIS_PASSWORD:?required}",
        ),
        healthcheck={
            "test": [
                "CMD-SHELL",
                'REDISCLI_AUTH="$$REDIS_PASSWORD" redis-cli ping | grep -q PONG',
            ],
            "interval": "5s",
            "timeout": "3s",
            "retries": 10,
        },
        compose_dotenv_lines=("REDIS_PASSWORD=changeme",),
        compose_required_keys=("REDIS_PASSWORD",),
        external_env_keys=("REDIS_URL",),
        env_keys=("REDIS_URL", "REDIS_PASSWORD"),
        primary_url_key="REDIS_URL",
        fallback_url_key="REDIS_URL",
    ),
    CatalogDependencySpec(
        kind="mongodb",
        label="MongoDB",
        default_service_name="mongodb",
        default_image="mongo:7",
        recommended_images=(
            "mongo:8.0",
            "mongo:7",
            "mongo:6.0",
        ),
        volume_target="/data/db",
        infra_env=(
            ("MONGO_INITDB_ROOT_USERNAME", "${MONGO_INITDB_ROOT_USERNAME:-root}"),
            ("MONGO_INITDB_ROOT_PASSWORD", "${MONGO_INITDB_ROOT_PASSWORD:?required}"),
        ),
        healthcheck={
            "test": [
                "CMD",
                "mongosh",
                "--quiet",
                "--eval",
                "db.adminCommand('ping').ok",
            ],
            "interval": "10s",
            "timeout": "5s",
            "retries": 10,
        },
        compose_dotenv_lines=(
            "MONGO_INITDB_ROOT_USERNAME=root",
            "MONGO_INITDB_ROOT_PASSWORD=changeme",
        ),
        compose_required_keys=("MONGO_INITDB_ROOT_PASSWORD",),
        external_env_keys=("MONGODB_URI",),
        env_keys=("MONGODB_URI", "MONGO_INITDB_ROOT_PASSWORD"),
        primary_url_key="MONGODB_URI",
        fallback_url_key="MONGODB_URI",
    ),
    CatalogDependencySpec(
        kind="minio",
        label="MinIO",
        default_service_name="minio",
        default_image="minio/minio:RELEASE.2024-11-07T00-52-20Z",
        recommended_images=(
            "minio/minio:RELEASE.2025-02-18T16-25-55Z",
            "minio/minio:RELEASE.2024-11-07T00-52-20Z",
            "minio/minio:RELEASE.2024-06-13T22-53-53Z",
        ),
        volume_target="/data",
        infra_env=(
            ("MINIO_ROOT_USER", "${MINIO_ROOT_USER:-minioadmin}"),
            ("MINIO_ROOT_PASSWORD", "${MINIO_ROOT_PASSWORD:?required}"),
        ),
        compose_command=("server", "/data", "--console-address", ":9001"),
        healthcheck={
            "test": ["CMD", "mc", "ready", "local"],
            "interval": "5s",
            "timeout": "5s",
            "retries": 10,
        },
        compose_dotenv_lines=(
            "MINIO_ROOT_USER=minioadmin",
            "MINIO_ROOT_PASSWORD=changeme",
        ),
        compose_required_keys=("MINIO_ROOT_PASSWORD",),
        external_env_keys=("S3_ENDPOINT_URL", "S3_ACCESS_KEY", "S3_SECRET_KEY"),
        env_keys=("S3_ENDPOINT_URL", "MINIO_ROOT_USER", "MINIO_ROOT_PASSWORD"),
        primary_url_key="S3_ENDPOINT_URL",
        fallback_url_key="S3_ENDPOINT_URL",
    ),
    CatalogDependencySpec(
        kind="qdrant",
        label="Qdrant",
        default_service_name="qdrant",
        default_image="qdrant/qdrant:v1.12.4",
        recommended_images=(
            "qdrant/qdrant:v1.13.2",
            "qdrant/qdrant:v1.12.4",
            "qdrant/qdrant:v1.11.5",
        ),
        volume_target="/qdrant/storage",
        infra_env=(("QDRANT__SERVICE__API_KEY", "${QDRANT_API_KEY:?required}"),),
        healthcheck={
            "test": ["CMD-SHELL", "bash -c 'exec 3<>/dev/tcp/127.0.0.1/6333'"],
            "interval": "5s",
            "timeout": "5s",
            "retries": 10,
        },
        compose_dotenv_lines=("QDRANT_API_KEY=changeme",),
        compose_required_keys=("QDRANT_API_KEY",),
        external_env_keys=("QDRANT_URL", "QDRANT_API_KEY"),
        env_keys=("QDRANT_URL", "QDRANT_API_KEY"),
        primary_url_key="QDRANT_URL",
        fallback_url_key="QDRANT_URL",
    ),
    CatalogDependencySpec(
        kind="rabbitmq",
        label="RabbitMQ",
        default_service_name="rabbitmq",
        default_image="rabbitmq:3.13-management-alpine",
        recommended_images=(
            "rabbitmq:4.0-management-alpine",
            "rabbitmq:3.13-management-alpine",
            "rabbitmq:3.13-alpine",
        ),
        volume_target="/var/lib/rabbitmq",
        infra_env=(
            ("RABBITMQ_DEFAULT_USER", "${RABBITMQ_DEFAULT_USER:-app}"),
            ("RABBITMQ_DEFAULT_PASS", "${RABBITMQ_DEFAULT_PASS:?required}"),
        ),
        healthcheck={
            "test": ["CMD", "rabbitmq-diagnostics", "-q", "ping"],
            "interval": "10s",
            "timeout": "5s",
            "retries": 10,
        },
        compose_dotenv_lines=(
            "RABBITMQ_DEFAULT_USER=app",
            "RABBITMQ_DEFAULT_PASS=changeme",
        ),
        compose_required_keys=("RABBITMQ_DEFAULT_PASS",),
        external_env_keys=("AMQP_URL",),
        env_keys=("AMQP_URL", "RABBITMQ_DEFAULT_PASS"),
        primary_url_key="AMQP_URL",
        fallback_url_key="AMQP_URL",
    ),
)

CATALOG_BY_KIND: dict[str, CatalogDependencySpec] = {
    spec.kind: spec for spec in DEPENDENCY_CATALOG
}


class ComposeManifestServiceItem(BaseModel):
    name: str
    image: str | None = None
    has_build: bool = False
    is_infra: bool = False
    profiles: list[str] = Field(default_factory=list)
    ports: list[str] = Field(default_factory=list)


class DetectedDependencyOption(BaseModel):
    kind: DependencyKind
    label: str
    default_service_name: str
    default_image: str
    recommended_images: list[str]
    detected: bool = False
    detected_from: str | None = None
    env_keys: list[str] = Field(default_factory=list)


class ComposeManifestServicesView(BaseModel):
    compose_file: str
    exists: bool
    services: list[ComposeManifestServiceItem] = Field(default_factory=list)
    available_profiles: list[str] = Field(default_factory=list)
    detected_dependencies: list[DetectedDependencyOption] = Field(default_factory=list)


class StarterDependencySelection(BaseModel):
    kind: str = Field(min_length=1, max_length=40)
    mode: DependencyProvisionMode = "COMPOSE"
    service_name: str | None = Field(default=None, max_length=120)
    image: str | None = Field(default=None, max_length=320)


class StarterComposePreviewRequest(BaseModel):
    entry_service: str | None = Field(default=None, max_length=120)
    port: int | None = None
    protection_level: ProtectionLevel = "STANDARD"
    dependencies: list[StarterDependencySelection] = Field(
        default_factory=list, max_length=16
    )

    @field_validator("protection_level", mode="before")
    @classmethod
    def _default_protection_level(cls, value: Any) -> Any:
        return "STANDARD" if value is None else value

    @field_validator("port", mode="before")
    @classmethod
    def _reject_bool_port(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("port must be an integer between 1 and 65535")
        return value


class StarterComposePreviewView(BaseModel):
    compose_yaml: str
    dotenv_example: str
    env_bundle_required_keys: list[str] = Field(default_factory=list)


def validate_oci_image_ref(
    image_ref: str, *, require_digest_locked: bool = False
) -> str:
    """Validate an OCI image tag or digest reference without shell/YAML metacharacters."""
    cleaned = image_ref.strip()
    if (
        not cleaned
        or len(cleaned) > 320
        or ".." in cleaned
        or "//" in cleaned
        or any(ord(ch) <= 32 or ord(ch) == 127 for ch in cleaned)
        or not _OCI_IMAGE_REF_RE.fullmatch(cleaned)
    ):
        raise invalid("Invalid OCI container image reference")
    if require_digest_locked and not DIGEST_LOCKED_IMAGE_RE.fullmatch(cleaned):
        raise invalid(
            f"PROTECTED environment requires a @sha256 digest-locked image ('{cleaned}')"
        )
    return cleaned


_VAR_FALLBACK_RE = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*(?::-|-)([^{}]*)\}")
_APP_WORKER_IMAGE_SUFFIXES = (
    "-worker",
    "_worker",
    "-consumer",
    "_consumer",
    "-producer",
    "_producer",
    "-migrator",
    "_migrator",
    "-migration",
    "-api",
    "_api",
    "-web",
    "_web",
    "-frontend",
    "-backend",
    "-app",
    "_app",
    "-ui",
    "_ui",
    "-exporter",
    "-cli",
)


def _extract_bare_image_repo(image_ref: str | None) -> str:
    if not image_ref:
        return ""
    expanded = _VAR_FALLBACK_RE.sub(r"\1", image_ref).strip().lower()
    if not expanded or "${" in expanded:
        return ""
    no_digest = expanded.split("@", 1)[0]
    tail = no_digest.rsplit("/", 1)[-1].split(":", 1)[0]
    if any(tail.endswith(sfx) for sfx in _APP_WORKER_IMAGE_SUFFIXES):
        return ""
    return tail


def _classify_catalog_image(image_ref: str | None) -> DependencyKind | None:
    repo = _extract_bare_image_repo(image_ref)
    if not repo:
        return None
    for kind_str, tokens in _INFRA_IMAGE_TOKENS.items():
        if any(
            repo == tok or repo.startswith(f"{tok}-") or repo.startswith(f"{tok}_")
            for tok in tokens
        ):
            return kind_str  # type: ignore[return-value]
    return None


def _is_infra_service(name: str, image: str | None, has_build: bool) -> bool:
    if _classify_catalog_image(image) is not None:
        return True
    repo = _extract_bare_image_repo(image)
    if repo and any(
        repo == tok or repo.startswith(f"{tok}-") or repo.startswith(f"{tok}_")
        for tok in _EXTRA_INFRA_IMAGE_PREFIXES
    ):
        return True
    if has_build:
        return False
    norm_name = name.strip().lower()
    return norm_name in _INFRA_SERVICE_NAMES


def _normalize_profiles(raw_profiles: Any) -> list[str]:
    items = (
        [raw_profiles]
        if isinstance(raw_profiles, str)
        else (raw_profiles if isinstance(raw_profiles, list) else [])
    )
    out: list[str] = []
    for raw in items:
        if isinstance(raw, str):
            val = raw.strip()
            if val and val not in out:
                out.append(val)
    return out


def _format_port_entry(entry: Any) -> str | None:
    if isinstance(entry, bool):
        return None
    if isinstance(entry, (int, str)):
        val = str(entry).strip()
        return val or None
    if isinstance(entry, Mapping):
        target = entry.get("target")
        if target is None:
            return None
        published = entry.get("published")
        host_ip = str(entry.get("host_ip") or "").strip()
        protocol = str(entry.get("protocol") or "tcp").strip().lower()
        base = f"{published}:{target}" if published is not None and str(published) != "" else str(target)
        if host_ip:
            base = f"{host_ip}:{base}"
        if protocol and protocol != "tcp":
            base = f"{base}/{protocol}"
        return base
    return None


def parse_compose_manifest_services(
    compose_text: str | None,
) -> tuple[list[ComposeManifestServiceItem], list[str]]:
    """Safely parse a Compose YAML document into service metadata and available profiles."""
    if not compose_text:
        return [], []
    try:
        doc = yaml.safe_load(compose_text)
    except (yaml.YAMLError, RecursionError, ValueError):
        return [], []
    if not isinstance(doc, Mapping):
        return [], []
    raw_services = doc.get("services")
    if not isinstance(raw_services, Mapping):
        return [], []

    services: list[ComposeManifestServiceItem] = []
    available_profiles: list[str] = []
    for raw_name, raw_cfg in raw_services.items():
        name = str(raw_name).strip()
        if not name:
            continue
        cfg: Mapping[str, Any] = raw_cfg if isinstance(raw_cfg, Mapping) else {}
        raw_img = cfg.get("image")
        image = str(raw_img).strip() if isinstance(raw_img, str) and raw_img.strip() else None
        has_build = cfg.get("build") is not None
        profiles = _normalize_profiles(cfg.get("profiles"))
        for prof in profiles:
            if prof not in available_profiles:
                available_profiles.append(prof)
        raw_ports = cfg.get("ports")
        ports: list[str] = []
        if isinstance(raw_ports, list):
            for p in raw_ports:
                formatted = _format_port_entry(p)
                if formatted:
                    ports.append(formatted)
        services.append(
            ComposeManifestServiceItem(
                name=name,
                image=image,
                has_build=has_build,
                is_infra=_is_infra_service(name, image, has_build),
                profiles=profiles,
                ports=ports,
            )
        )
    return services, available_profiles


def _record_detection(
    detected_from: dict[DependencyKind, str], kind: DependencyKind, source: str
) -> None:
    if kind not in detected_from and source:
        detected_from[kind] = source


def _normalize_py_pkg(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def _record_py_spec(
    raw_spec: str, source: str, detected_from: dict[DependencyKind, str]
) -> None:
    m = _REQ_PKG_RE.match(raw_spec.strip())
    if not m:
        return
    pkg = _normalize_py_pkg(m.group(1))
    extras = {
        _normalize_py_pkg(e)
        for e in (m.group(2) or "").split(",")
        if e.strip()
    }
    if pkg in _PY_PACKAGE_TO_KIND:
        _record_detection(detected_from, _PY_PACKAGE_TO_KIND[pkg], source)
    if pkg == "celery" and "redis" in extras:
        _record_detection(detected_from, "redis", source)
    if pkg in {"databases", "sqlalchemy"}:
        if extras & {"postgresql", "postgres", "asyncpg", "psycopg", "psycopg2"}:
            _record_detection(detected_from, "postgres", source)
        if extras & {"mysql", "pymysql", "aiomysql", "asyncmy"}:
            _record_detection(detected_from, "mysql", source)
        if "mariadb" in extras:
            _record_detection(detected_from, "mariadb", source)


def _scan_requirements_text(
    path: str, content: str, detected_from: dict[DependencyKind, str]
) -> None:
    for raw_line in content.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        _record_py_spec(line, path, detected_from)


def _iter_pyproject_specs(doc: Mapping[str, Any]) -> list[str]:
    specs: list[str] = []
    proj = doc.get("project")
    if isinstance(proj, Mapping):
        deps = proj.get("dependencies")
        if isinstance(deps, list):
            specs.extend(item for item in deps if isinstance(item, str))
        opt = proj.get("optional-dependencies")
        if isinstance(opt, Mapping):
            for items in opt.values():
                if isinstance(items, list):
                    specs.extend(item for item in items if isinstance(item, str))
    dep_groups = doc.get("dependency-groups")
    if isinstance(dep_groups, Mapping):
        for items in dep_groups.values():
            if isinstance(items, list):
                specs.extend(item for item in items if isinstance(item, str))
    tool = doc.get("tool")
    poetry = tool.get("poetry") if isinstance(tool, Mapping) else None
    poetry_deps = poetry.get("dependencies") if isinstance(poetry, Mapping) else None
    if isinstance(poetry_deps, Mapping):
        specs.extend(
            pkg for pkg in poetry_deps if isinstance(pkg, str) and pkg.lower() != "python"
        )
    return specs


def _scan_pyproject_toml(
    path: str, content: str, detected_from: dict[DependencyKind, str]
) -> None:
    try:
        doc = tomllib.loads(content)
    except tomllib.TOMLDecodeError:
        return
    for spec in _iter_pyproject_specs(doc):
        _record_py_spec(spec, path, detected_from)


def _scan_package_json(
    path: str, content: str, detected_from: dict[DependencyKind, str]
) -> None:
    try:
        doc = json.loads(content)
    except ValueError:
        return
    if not isinstance(doc, Mapping):
        return
    for sec_name in ("dependencies", "peerDependencies", "optionalDependencies", "devDependencies"):
        sec = doc.get(sec_name)
        if not isinstance(sec, Mapping):
            continue
        for raw_pkg in sec:
            pkg = str(raw_pkg).strip().lower()
            if pkg in _JS_PACKAGE_TO_KIND:
                _record_detection(detected_from, _JS_PACKAGE_TO_KIND[pkg], path)


def _manifest_sort_key(path: str) -> tuple[int, str]:
    norm = path.replace("\\", "/")
    return (norm.count("/"), norm)


def _scan_manifests_and_code(
    files: Mapping[str, str], detected_from: dict[DependencyKind, str]
) -> None:
    sorted_paths = sorted(files.keys(), key=_manifest_sort_key)
    for path in sorted_paths:
        norm = path.replace("\\", "/")
        base = norm.rsplit("/", 1)[-1].lower()
        content = files[path]
        if base == "pyproject.toml":
            _scan_pyproject_toml(norm, content, detected_from)
        elif base.startswith("requirements") and base.endswith(".txt"):
            _scan_requirements_text(norm, content, detected_from)
        elif base == "package.json":
            _scan_package_json(norm, content, detected_from)

    for path in sorted_paths:
        norm = path.replace("\\", "/")
        sample = files[path][:32768]
        for kind, pattern in _CONTENT_PATTERNS:
            if kind not in detected_from and pattern.search(sample):
                _record_detection(detected_from, kind, norm)


def _resolve_alias_token(raw_token: str) -> DependencyKind | None:
    low = raw_token.strip().lower()
    if not low:
        return None
    if low in _LOCAL_EVIDENCE_ALIASES:
        return _LOCAL_EVIDENCE_ALIASES[low]
    for alias, kind in _LOCAL_EVIDENCE_ALIASES.items():
        if len(alias) >= 4 and (
            low.startswith(f"{alias}-")
            or low.startswith(f"{alias}_")
            or low.endswith(f"-{alias}")
            or low.endswith(f"_{alias}")
        ):
            return kind
    return None


def _scan_local_stack_evidence(
    evidence_items: Sequence[Mapping[str, Any]],
    detected_from: dict[DependencyKind, str],
) -> None:
    for doc in evidence_items:
        ext_deps = doc.get("external_dependencies")
        if isinstance(ext_deps, list):
            for entry in ext_deps:
                if isinstance(entry, Mapping):
                    kind = _resolve_alias_token(str(entry.get("name") or ""))
                    if kind is not None:
                        src = str(entry.get("source") or "").strip() or "local_workspace"
                        _record_detection(detected_from, kind, src)
                elif isinstance(entry, str):
                    kind = _resolve_alias_token(entry)
                    if kind is not None:
                        _record_detection(detected_from, kind, "local_workspace")
        for list_key in ("dependencies", "packages", "compose_services"):
            raw_list = doc.get(list_key)
            if isinstance(raw_list, list):
                for item in raw_list:
                    if isinstance(item, str):
                        kind = _resolve_alias_token(item)
                        if kind is not None:
                            _record_detection(detected_from, kind, "local_workspace")


def _scan_compose_dependencies(
    compose_text: str | None,
    compose_path: str | None,
    detected_from: dict[DependencyKind, str],
) -> None:
    if not compose_text:
        return
    try:
        doc = yaml.safe_load(compose_text)
    except (yaml.YAMLError, RecursionError, ValueError):
        return
    raw_services = doc.get("services") if isinstance(doc, Mapping) else None
    if not isinstance(raw_services, Mapping):
        return
    src_name = compose_path or "docker-compose.yml"
    for raw_name, cfg in raw_services.items():
        img = str(cfg.get("image") or "") if isinstance(cfg, Mapping) else ""
        kind = _classify_catalog_image(img) or _resolve_alias_token(str(raw_name))
        if kind is not None:
            _record_detection(detected_from, kind, src_name)


def _extract_state_external_engines(
    state_profile: StateProfileReport | Mapping[str, Any] | None,
) -> Sequence[Any]:
    if isinstance(state_profile, StateProfileReport):
        return state_profile.external_engines
    if isinstance(state_profile, Mapping):
        raw_ext = state_profile.get("external_engines")
        if isinstance(raw_ext, list):
            return raw_ext
    return ()


def detect_project_dependencies(
    *,
    files: Mapping[str, str] | None = None,
    compose_text: str | None = None,
    compose_path: str | None = None,
    dotenv_example_text: str | None = None,
    state_profile: StateProfileReport | Mapping[str, Any] | None = None,
    local_stack_evidence: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None = None,
) -> list[DetectedDependencyOption]:
    """Return all 8 catalog dependencies annotated with project-specific auto-detection evidence."""
    detected_from: dict[DependencyKind, str] = {}
    if files:
        _scan_manifests_and_code(files, detected_from)

    _scan_compose_dependencies(compose_text, compose_path, detected_from)

    if dotenv_example_text:
        for kind, pattern in _CONTENT_PATTERNS:
            if kind not in detected_from and pattern.search(dotenv_example_text):
                _record_detection(detected_from, kind, ".env.example")

    for eng in _extract_state_external_engines(state_profile):
        eng_kind = _resolve_alias_token(str(eng))
        if eng_kind is not None:
            _record_detection(detected_from, eng_kind, "state_profile")

    if isinstance(local_stack_evidence, Mapping):
        _scan_local_stack_evidence([local_stack_evidence], detected_from)
    elif isinstance(local_stack_evidence, Sequence):
        _scan_local_stack_evidence(
            [item for item in local_stack_evidence if isinstance(item, Mapping)],
            detected_from,
        )

    return [
        DetectedDependencyOption(
            kind=spec.kind,
            label=spec.label,
            default_service_name=spec.default_service_name,
            default_image=spec.default_image,
            recommended_images=list(spec.recommended_images),
            detected=spec.kind in detected_from,
            detected_from=detected_from.get(spec.kind),
            env_keys=list(spec.env_keys),
        )
        for spec in DEPENDENCY_CATALOG
    ]


def _volume_name_for_service(service_name: str, fallback_kind: str) -> str:
    base = re.sub(r"[^a-z0-9_]+", "_", service_name.lower()).strip("_") or fallback_kind
    candidate = f"{base}_data"
    return f"{base}_infra_data" if candidate == "app_data" else candidate


def _validate_entry_and_port(entry_service: str, port: int) -> str:
    try:
        entry = validate_service_name(entry_service)
    except ValueError as exc:
        raise invalid(str(exc)) from exc
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise invalid("port must be an integer between 1 and 65535")
    return entry


def _resolve_url_key(spec: CatalogDependencySpec, used_app_env_keys: set[str]) -> str:
    if spec.primary_url_key not in used_app_env_keys:
        return spec.primary_url_key
    return spec.fallback_url_key


def _apply_compose_dependency(
    *,
    spec: CatalogDependencySpec,
    selection: StarterDependencySelection,
    entry: str,
    require_digest: bool,
    services: dict[str, dict[str, Any]],
    volumes: dict[str, Any],
    depends_on: dict[str, dict[str, str]],
    app_env: dict[str, str],
    dotenv_lines: list[str],
    required_keys: set[str],
) -> None:
    raw_svc_name = (selection.service_name or "").strip() or spec.default_service_name
    try:
        svc_name = validate_service_name(raw_svc_name)
    except ValueError as exc:
        raise invalid(f"Invalid dependency service_name '{raw_svc_name}': {exc}") from exc
    if svc_name == entry or svc_name in services:
        raise invalid(f"Duplicate or colliding Compose service_name '{svc_name}'")

    raw_img = (selection.image or "").strip()
    if not raw_img and require_digest:
        raise invalid(
            f"PROTECTED environment requires an explicit @sha256 digest-locked image for '{spec.kind}'"
        )
    image = validate_oci_image_ref(
        raw_img or spec.default_image,
        require_digest_locked=require_digest,
    )
    vol_name = _volume_name_for_service(svc_name, spec.kind)
    svc_cfg: dict[str, Any] = {
        "image": image,
        "restart": "unless-stopped",
    }
    if spec.compose_command:
        svc_cfg["command"] = list(spec.compose_command)
    if spec.infra_env:
        svc_cfg["environment"] = dict(spec.infra_env)
    svc_cfg["volumes"] = [f"{vol_name}:{spec.volume_target}"]
    svc_cfg["healthcheck"] = dict(spec.healthcheck)

    services[svc_name] = svc_cfg
    volumes[vol_name] = None
    depends_on[svc_name] = {"condition": "service_healthy"}

    url_key = _resolve_url_key(spec, set(app_env))
    for k, v in spec.build_compose_app_env(svc_name, url_key):
        app_env[k] = v
    for line in spec.compose_dotenv_lines:
        if line not in dotenv_lines:
            dotenv_lines.append(line)
    required_keys.update(spec.compose_required_keys)


def _apply_external_dependency(
    *,
    spec: CatalogDependencySpec,
    app_env: dict[str, str],
    dotenv_lines: list[str],
    required_keys: set[str],
) -> None:
    if len(spec.external_env_keys) == 1 and spec.external_env_keys[0] == spec.primary_url_key:
        keys = [_resolve_url_key(spec, set(app_env))]
    else:
        keys = list(spec.external_env_keys)
    for key in keys:
        app_env[key] = f"${{{key}}}"
        line = f"{key}=<required>"
        if line not in dotenv_lines:
            dotenv_lines.append(line)
        required_keys.add(key)


def render_starter_compose_bundle(
    *,
    entry_service: str,
    port: int,
    protection_level: ProtectionLevel = "STANDARD",
    dependencies: Sequence[StarterDependencySelection] = (),
) -> StarterComposePreviewView:
    """Render a deterministic, compose_guard-verified Compose + .env.example bundle."""
    if protection_level not in ("STANDARD", "PROTECTED"):
        raise invalid("protection_level must be 'STANDARD' or 'PROTECTED'")
    entry = _validate_entry_and_port(entry_service, port)
    require_digest = protection_level == "PROTECTED"

    infra_services: dict[str, dict[str, Any]] = {}
    volumes: dict[str, Any] = {}
    depends_on: dict[str, dict[str, str]] = {}
    app_env: dict[str, str] = {}
    dotenv_lines: list[str] = [
        "# Declare required runtime keys (never commit real secrets)",
        "APP_ENV=staging",
    ]
    required_keys: set[str] = set()
    seen_kinds: set[str] = set()

    for sel in dependencies:
        kind_key = sel.kind.strip().lower()
        spec = CATALOG_BY_KIND.get(kind_key)
        if spec is None:
            raise invalid(f"Unsupported dependency kind '{sel.kind}'")
        if spec.kind in seen_kinds:
            raise invalid(f"Duplicate dependency kind '{spec.kind}'")
        seen_kinds.add(spec.kind)
        if sel.mode == "COMPOSE":
            _apply_compose_dependency(
                spec=spec,
                selection=sel,
                entry=entry,
                require_digest=require_digest,
                services=infra_services,
                volumes=volumes,
                depends_on=depends_on,
                app_env=app_env,
                dotenv_lines=dotenv_lines,
                required_keys=required_keys,
            )
        elif sel.mode == "EXTERNAL":
            _apply_external_dependency(
                spec=spec,
                app_env=app_env,
                dotenv_lines=dotenv_lines,
                required_keys=required_keys,
            )
        else:
            raise invalid(f"Unsupported dependency mode '{sel.mode}'")

    entry_cfg: dict[str, Any] = {}
    if require_digest:
        entry_cfg["image"] = f"{entry}:release@sha256:{'0' * 64}"
    else:
        entry_cfg["build"] = "."
    entry_cfg["restart"] = "unless-stopped"
    entry_cfg["ports"] = [f"127.0.0.1:{port}:{port}"]
    if app_env:
        entry_cfg["environment"] = app_env
    if depends_on:
        entry_cfg["depends_on"] = depends_on
    entry_cfg["volumes"] = ["app_data:/app/data"]
    volumes["app_data"] = None

    doc: dict[str, Any] = {
        "services": {**infra_services, entry: entry_cfg},
        "volumes": volumes,
    }
    raw_yaml = yaml.safe_dump(doc, sort_keys=False, default_flow_style=False, width=120)
    compose_yaml = re.sub(r"^(\s+[A-Za-z0-9_.-]+): null$", r"\1:", raw_yaml, flags=re.MULTILINE)

    try:
        validate_repo_compose(
            compose_yaml,
            entry,
            require_digest_locked=require_digest,
        )
    except ValueError as exc:
        raise invalid(f"Generated Compose failed compose_guard validation: {exc}") from exc

    dotenv_example = "\n".join(dotenv_lines) + "\n"
    return StarterComposePreviewView(
        compose_yaml=compose_yaml,
        dotenv_example=dotenv_example,
        env_bundle_required_keys=sorted(required_keys),
    )
