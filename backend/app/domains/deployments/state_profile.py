"""Pure static state-profile & persistence coverage analyzer for CD readiness (Layer 1).

Strictly read-only, deterministic, and generalized: never executes repository code,
never reads secret `.env` files, and never hardcodes project names or private paths.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import PurePosixPath
import re
from typing import Any

import yaml  # type: ignore[import-untyped]

_STATEFUL_COMPOSE_IMAGES: dict[str, tuple[str, ...]] = {
    "mysql": ("mysql", "percona"),
    "mariadb": ("mariadb",),
    "postgres": ("postgres", "postgis", "pgvector", "timescaledb"),
    "mongodb": ("mongo",),
    "redis": ("redis", "valkey", "dragonfly"),
    "qdrant": ("qdrant",),
    "milvus": ("milvus",),
    "minio": ("minio",),
    "elasticsearch": ("elasticsearch", "opensearch"),
    "clickhouse": ("clickhouse",),
}

_EMBEDDED_ENGINE_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    "sqlite": (
        re.compile(r"\bsqlite(?:3|\+aiosqlite|\+pysqlite)?\b", re.IGNORECASE),
        re.compile(r"\baiosqlite\b|\bbetter-sqlite3\b", re.IGNORECASE),
        re.compile(r"provider\s*=\s*['\"]sqlite['\"]", re.IGNORECASE),
        re.compile(r"sqlite:///|\.(?:sqlite|sqlite3)\b", re.IGNORECASE),
    ),
    "chromadb": (
        re.compile(r"\bchromadb\b|PersistentClient\s*\(", re.IGNORECASE),
    ),
    "faiss": (
        re.compile(r"\bfaiss(?:[-_](?:cpu|gpu))?\b|faiss\.(?:read_index|write_index)", re.IGNORECASE),
    ),
    "lancedb": (
        re.compile(r"\blancedb\b", re.IGNORECASE),
    ),
    "duckdb": (
        re.compile(r"\bduckdb\b|\.duckdb\b", re.IGNORECASE),
    ),
    "tinydb": (
        re.compile(r"\btinydb\b", re.IGNORECASE),
    ),
    "lmdb": (
        re.compile(r"\blmdb\b", re.IGNORECASE),
    ),
    "qdrant_local": (
        re.compile(r"QdrantClient\s*\([^)]*path\s*=", re.IGNORECASE),
    ),
}

_EXTERNAL_DRIVER_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    "mysql": (re.compile(r"\b(?:pymysql|mysqlclient|aiomysql|mysql2|mysql\+)", re.IGNORECASE),),
    "postgres": (re.compile(r"\b(?:psycopg|psycopg2|asyncpg|pg\b|postgresql\+)", re.IGNORECASE),),
    "mongodb": (re.compile(r"\b(?:pymongo|motor|mongoose|mongodb://)", re.IGNORECASE),),
    "redis": (re.compile(r"\b(?:redis|ioredis|aioredis|redis://)\b", re.IGNORECASE),),
}

_MIGRATION_FILE_HINTS: tuple[tuple[str, str], ...] = (
    ("alembic.ini", "alembic"),
    ("prisma/schema.prisma", "prisma"),
    ("drizzle.config.", "drizzle"),
    ("knexfile.", "knex"),
    ("flyway.conf", "flyway"),
)

_MIGRATION_CONTENT_PATTERNS: dict[str, re.Pattern[str]] = {
    "alembic": re.compile(r"\balembic\b", re.IGNORECASE),
    "prisma": re.compile(r"\b@prisma/client\b|\bprisma\b", re.IGNORECASE),
    "django_migrations": re.compile(r"\bdjango\b", re.IGNORECASE),
    "drizzle": re.compile(r"\bdrizzle-kit\b", re.IGNORECASE),
    "knex": re.compile(r"\bknex\b", re.IGNORECASE),
    "goose": re.compile(r"\bgoose\b", re.IGNORECASE),
}

_DEDICATED_WEIGHT_DIRS = frozenset({"weights", "loras", "gguf", "hf_cache"})
_AMBIGUOUS_ASSET_DIRS = frozenset({"models", "checkpoints", "embeddings"})
_NON_WEIGHT_TEXT_EXTS = frozenset(
    {
        ".py",
        ".pyi",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".go",
        ".rs",
        ".java",
        ".kt",
        ".rb",
        ".php",
        ".cs",
        ".sql",
        ".md",
        ".rst",
        ".txt",
        ".toml",
        ".yaml",
        ".yml",
        ".ini",
        ".cfg",
        ".html",
        ".css",
        ".scss",
        ".vue",
    }
)
_HEAVY_ASSET_EXT_RE = re.compile(
    r"\.(?:safetensors|gguf|onnx|ckpt|pt|pth|bin)\b", re.IGNORECASE
)
_HEAVY_ASSET_PATH_RE = re.compile(
    r"(?:^|[/\\'\"\s])(models|weights|checkpoints|loras|embeddings)(?:/|\\|\b)",
    re.IGNORECASE,
)

_RDBMS_ENGINES = frozenset({"mysql", "mariadb", "postgres"})


@dataclass
class ComposeVolumeSummary:
    named_volumes: list[str] = field(default_factory=list)
    host_bind_mounts: list[dict[str, str]] = field(default_factory=list)
    relative_bind_mounts: list[dict[str, str]] = field(default_factory=list)
    stateful_services: list[str] = field(default_factory=list)
    stateful_services_without_volumes: list[str] = field(default_factory=list)
    app_services_with_persistent_volumes: list[str] = field(default_factory=list)
    compose_engines: list[str] = field(default_factory=list)
    has_sql_init_mount: bool = False


@dataclass
class StateProfileReport:
    topology: str  # STATELESS | EMBEDDED_STATE | EXTERNAL_STATE | HYBRID_STATE
    embedded_engines: list[str] = field(default_factory=list)
    external_engines: list[str] = field(default_factory=list)
    migration_tools: list[str] = field(default_factory=list)
    heavy_asset_signals: list[str] = field(default_factory=list)
    cross_engine_upgrade_detected: bool = False
    cross_engine_pair: str | None = None
    embedded_state_unmounted: bool = False
    volumes: ComposeVolumeSummary = field(default_factory=ComposeVolumeSummary)
    recommended_migration_commands: list[list[str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _classify_compose_image(image_ref: str) -> str | None:
    low = image_ref.strip().lower()
    if not low:
        return None
    repo = low.split("@", 1)[0].split(":", 1)[0].rsplit("/", 1)[-1]
    for engine, tokens in _STATEFUL_COMPOSE_IMAGES.items():
        if any(repo == tok or repo.startswith(f"{tok}-") or repo.startswith(f"{tok}_") for tok in tokens):
            return engine
    return None


def _parse_volume_entry(raw: Any) -> tuple[str, str] | None:
    if isinstance(raw, str):
        parts = raw.split(":")
        if len(parts) < 2:
            return None
        return parts[0].strip(), parts[1].strip()
    if isinstance(raw, dict):
        src = str(raw.get("source") or "").strip()
        tgt = str(raw.get("target") or "").strip()
        if src and tgt:
            return src, tgt
    return None


def _classify_service_volumes(
    svc: str,
    vols: Any,
    summary: ComposeVolumeSummary,
    named_set: set[str],
) -> bool:
    if not isinstance(vols, list):
        return False
    has_persistent = False
    for entry in vols:
        parsed = _parse_volume_entry(entry)
        if not parsed:
            continue
        src, tgt = parsed
        norm_src = src.replace("\\", "/")
        if "/docker-entrypoint-initdb.d" in tgt:
            summary.has_sql_init_mount = True
        if "/" not in norm_src and norm_src not in {".", ".."} and not norm_src.startswith("~"):
            named_set.add(norm_src)
            has_persistent = True
        elif norm_src.startswith("/"):
            summary.host_bind_mounts.append({"service": svc, "source": norm_src, "target": tgt})
            has_persistent = True
        else:
            summary.relative_bind_mounts.append({"service": svc, "source": norm_src, "target": tgt})
    return has_persistent


def _inspect_compose_volumes(compose_text: str | None) -> ComposeVolumeSummary:
    summary = ComposeVolumeSummary()
    if not compose_text:
        return summary
    try:
        doc = yaml.safe_load(compose_text)
    except (yaml.YAMLError, RecursionError):
        return summary
    if not isinstance(doc, dict) or not isinstance(doc.get("services"), dict):
        return summary

    named_set: set[str] = set()
    engines_set: set[str] = set()
    if isinstance(doc.get("volumes"), dict):
        named_set.update(str(k) for k in doc["volumes"].keys())

    for svc_name, cfg in doc["services"].items():
        if not isinstance(cfg, dict):
            continue
        svc = str(svc_name)
        engine = _classify_compose_image(str(cfg.get("image") or ""))
        if engine:
            engines_set.add(engine)
            summary.stateful_services.append(svc)
        has_persistent = _classify_service_volumes(svc, cfg.get("volumes"), summary, named_set)
        if engine and not has_persistent:
            summary.stateful_services_without_volumes.append(svc)
        elif not engine and has_persistent:
            summary.app_services_with_persistent_volumes.append(svc)

    summary.named_volumes = sorted(named_set)
    summary.compose_engines = sorted(engines_set)
    summary.stateful_services.sort()
    summary.stateful_services_without_volumes.sort()
    summary.app_services_with_persistent_volumes.sort()
    return summary


def _scan_path_signals(
    low_path: str,
    parts: list[str],
    embedded: set[str],
    migrations: set[str],
    heavy_assets: set[str],
) -> None:
    if low_path.endswith((".sqlite", ".sqlite3")):
        embedded.add("sqlite")
    dir_parts = parts[:-1]
    suffix = PurePosixPath(low_path).suffix
    if any(tok in dir_parts for tok in _DEDICATED_WEIGHT_DIRS) or (
        any(tok in dir_parts for tok in _AMBIGUOUS_ASSET_DIRS)
        and suffix not in _NON_WEIGHT_TEXT_EXTS
    ):
        heavy_assets.add(f"dir:{parts[0]}")
    if _HEAVY_ASSET_EXT_RE.search(low_path):
        heavy_assets.add(f"ext:{PurePosixPath(low_path).suffix}")
    basename = low_path.rsplit("/", 1)[-1]
    for hint, tool in _MIGRATION_FILE_HINTS:
        if low_path == hint or low_path.endswith(f"/{hint}") or hint in basename:
            migrations.add(tool)
    if "alembic" in parts and "versions" in parts:
        migrations.add("alembic")
    if "migrations" in parts and (low_path.endswith(".py") or low_path.endswith(".sql")):
        migrations.add("sql_migrations" if low_path.endswith(".sql") else "django_migrations")


def _scan_content_signals(
    low_path: str,
    sample: str,
    embedded: set[str],
    external: set[str],
    migrations: set[str],
    heavy_assets: set[str],
) -> None:
    for engine, patterns in _EMBEDDED_ENGINE_PATTERNS.items():
        if any(pat.search(sample) for pat in patterns):
            embedded.add(engine)
    for engine, patterns in _EXTERNAL_DRIVER_PATTERNS.items():
        if any(pat.search(sample) for pat in patterns):
            external.add(engine)
    basename = low_path.rsplit("/", 1)[-1]
    is_manifest = low_path.endswith(
        ("pyproject.toml", "package.json", "requirements.txt", "alembic.ini", "manage.py")
    ) or "requirements" in basename
    if is_manifest:
        for tool, pat in _MIGRATION_CONTENT_PATTERNS.items():
            if pat.search(sample):
                migrations.add(tool)
    if _HEAVY_ASSET_EXT_RE.search(sample):
        heavy_assets.add("code_model_weight_ref")


def _scan_extra_text_signals(
    extra_label: str,
    extra_text: str,
    embedded: set[str],
    external: set[str],
    heavy_assets: set[str],
) -> None:
    if not extra_text:
        return
    low = extra_text.lower()
    if _HEAVY_ASSET_PATH_RE.search(extra_text) or _HEAVY_ASSET_EXT_RE.search(extra_text):
        heavy_assets.add(f"{extra_label}_model_assets")
    if "sqlite:///" in low:
        embedded.add("sqlite")
    if "mysql" in low and ("db_host" in low or "mysql+" in low):
        external.add("mysql")
    if "postgres" in low and ("database_url" in low or "postgresql" in low):
        external.add("postgres")


def _detect_engines_and_tools(
    files: Mapping[str, str],
    gitignore_text: str | None,
    dotenv_example_text: str | None,
) -> tuple[set[str], set[str], set[str], set[str]]:
    embedded: set[str] = set()
    external: set[str] = set()
    migrations: set[str] = set()
    heavy_assets: set[str] = set()

    for raw_path, content in files.items():
        low_path = raw_path.replace("\\", "/").lower()
        parts = [p.lower() for p in PurePosixPath(low_path).parts]
        _scan_path_signals(low_path, parts, embedded, migrations, heavy_assets)
        if isinstance(content, str) and content:
            _scan_content_signals(low_path, content[:32768], embedded, external, migrations, heavy_assets)

    _scan_extra_text_signals("gitignore", gitignore_text or "", embedded, external, heavy_assets)
    _scan_extra_text_signals("dotenv_example", dotenv_example_text or "", embedded, external, heavy_assets)
    return embedded, external, migrations, heavy_assets


def _recommended_commands(migration_tools: list[str]) -> list[list[str]]:
    recs: list[list[str]] = []
    mapping: dict[str, list[str]] = {
        "alembic": ["alembic", "upgrade", "head"],
        "prisma": ["npx", "prisma", "migrate", "deploy"],
        "django_migrations": ["python", "manage.py", "migrate", "--noinput"],
        "drizzle": ["npx", "drizzle-kit", "migrate"],
        "knex": ["npx", "knex", "migrate:latest"],
    }
    for tool in migration_tools:
        cmd = mapping.get(tool)
        if cmd and cmd not in recs:
            recs.append(cmd)
    return recs


def analyze_state_profile(
    files: Mapping[str, str],
    compose_text: str | None,
    *,
    gitignore_text: str | None = None,
    dotenv_example_text: str | None = None,
    persistence_policy: Mapping[str, Any] | None = None,
) -> StateProfileReport:
    """Analyze repository manifests and Compose YAML to classify CD persistence requirements."""
    vol_summary = _inspect_compose_volumes(compose_text)
    embedded, external, migrations, heavy_assets = _detect_engines_and_tools(
        files, gitignore_text, dotenv_example_text
    )
    external.update(vol_summary.compose_engines)
    if vol_summary.has_sql_init_mount:
        migrations.add("sql_init_scripts")

    embedded_list = sorted(embedded)
    external_list = sorted(external)
    migration_list = sorted(migrations)
    heavy_list = sorted(heavy_assets)

    if embedded_list and external_list:
        topology = "HYBRID_STATE"
    elif embedded_list:
        topology = "EMBEDDED_STATE"
    elif external_list:
        topology = "EXTERNAL_STATE"
    else:
        topology = "STATELESS"

    compose_rdbms = sorted(e for e in vol_summary.compose_engines if e in _RDBMS_ENGINES)
    cross_engine = bool("sqlite" in embedded and compose_rdbms)
    cross_pair = f"sqlite -> {'/'.join(compose_rdbms)}" if cross_engine else None

    declared_mounts = (
        persistence_policy.get("declared_mounts")
        if isinstance(persistence_policy, Mapping)
        else None
    )
    has_declared_mounts = isinstance(declared_mounts, list) and len(declared_mounts) > 0
    has_app_persistent = bool(vol_summary.app_services_with_persistent_volumes) or has_declared_mounts
    # Only flag unmounted embedded state when Compose exists and doesn't mount persistent storage on any app service
    # (unless all state is explicitly externalized to a Compose RDBMS without embedded vector stores).
    non_sqlite_embedded = [e for e in embedded_list if e != "sqlite"]
    embedded_unmounted = bool(
        compose_text
        and embedded_list
        and not has_app_persistent
        and (not cross_engine or bool(non_sqlite_embedded))
    )

    return StateProfileReport(
        topology=topology,
        embedded_engines=embedded_list,
        external_engines=external_list,
        migration_tools=migration_list,
        heavy_asset_signals=heavy_list,
        cross_engine_upgrade_detected=cross_engine,
        cross_engine_pair=cross_pair,
        embedded_state_unmounted=embedded_unmounted,
        volumes=vol_summary,
        recommended_migration_commands=_recommended_commands(migration_list),
    )
