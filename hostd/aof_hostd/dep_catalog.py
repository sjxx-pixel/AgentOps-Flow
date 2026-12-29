"""Comprehensive zero-dependency infrastructure & middleware catalog for hostd.

Covers 50+ middleware engines across relational/distributed SQL, cache/KV, document/graph
NoSQL, AI vector DBs & local LLM runtimes, search/analytics/TSDB, messaging/streaming/
workflow engines, object storage & cloud emulators, auth/secrets/BaaS, observability
collectors, headless browser/document sidecars, dev admin UIs, and gateway proxies.
"""

from __future__ import annotations

from dataclasses import dataclass
import re

_VAR_DEFAULT_RE = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*(?::-|-)([^{}]*)\}")
_WORKER_OR_APP_SUFFIXES = (
    "-worker",
    "_worker",
    "-consumer",
    "_consumer",
    "-producer",
    "_producer",
    "-migrator",
    "_migrator",
    "-migration",
    "_migration",
    "-migrations",
    "-seed",
    "-seeder",
    "-api",
    "_api",
    "-web",
    "_web",
    "-frontend",
    "-backend",
    "-app",
    "_app",
    "-exporter",
    "_exporter",
    "-cli",
    "_cli",
    "-client",
    "-sdk",
    "-agent",
    "-sync",
    "-cron",
    "-job",
)

APP_CONFLICT_PROCS = frozenset(
    {
        "python",
        "python3",
        "pythonw",
        "uvicorn",
        "gunicorn",
        "hypercorn",
        "daphne",
        "celery",
        "node",
        "deno",
        "bun",
        "tsx",
        "vite",
        "code",
        "chrome",
        "msedge",
        "firefox",
        "nginx",
        "caddy",
        "httpd",
        "apache2",
    }
)

DOCKER_FORWARDER_PROCS = frozenset(
    {
        "com.docker.backend",
        "vpnkit",
        "docker-proxy",
        "rootlesskit",
        "gvproxy",
    }
)


@dataclass(frozen=True)
class EngineSpec:
    kind: str
    label: str
    discovery_name: str
    default_port: int
    target_ports: tuple[int, ...]
    exact_repos: tuple[str, ...]
    bare_repos: tuple[str, ...]
    volume_prefixes: tuple[str, ...] = ()
    native_processes: tuple[str, ...] = ()
    compatible_kinds: tuple[str, ...] = ()


ENGINE_CATALOG: tuple[EngineSpec, ...] = (
    # 1. Relational & Distributed SQL
    EngineSpec(
        kind="postgres",
        label="PostgreSQL",
        discovery_name="postgresql",
        default_port=5432,
        target_ports=(5432,),
        exact_repos=(
            "postgres",
            "pgvector/pgvector",
            "ankane/pgvector",
            "postgis/postgis",
            "timescale/timescaledb",
            "timescale/timescaledb-ha",
            "bitnami/postgresql",
            "citusdata/citus",
            "supabase/postgres",
            "paradedb/paradedb",
            "groonga/pgroonga",
        ),
        bare_repos=("postgres", "postgresql", "pgvector", "postgis", "timescaledb"),
        volume_prefixes=("/var/lib/postgresql", "/bitnami/postgresql"),
        native_processes=("postgres", "pg_ctl"),
    ),
    EngineSpec(
        kind="mysql",
        label="MySQL",
        discovery_name="mysql",
        default_port=3306,
        target_ports=(3306, 33060),
        exact_repos=(
            "mysql",
            "mysql/mysql-server",
            "percona",
            "percona/percona-server",
            "bitnami/mysql",
        ),
        bare_repos=("mysql", "percona", "percona-server"),
        volume_prefixes=("/var/lib/mysql", "/bitnami/mysql"),
        native_processes=("mysqld",),
        compatible_kinds=("mariadb",),
    ),
    EngineSpec(
        kind="mariadb",
        label="MariaDB",
        discovery_name="mariadb",
        default_port=3306,
        target_ports=(3306,),
        exact_repos=("mariadb", "bitnami/mariadb", "linuxserver/mariadb"),
        bare_repos=("mariadb",),
        volume_prefixes=("/var/lib/mysql", "/bitnami/mariadb"),
        native_processes=("mariadbd", "mysqld"),
        compatible_kinds=("mysql",),
    ),
    EngineSpec(
        kind="mssql",
        label="SQL Server",
        discovery_name="mssql",
        default_port=1433,
        target_ports=(1433,),
        exact_repos=(
            "mcr.microsoft.com/mssql/server",
            "mcr.microsoft.com/azure-sql-edge",
            "mssql/server",
            "azure-sql-edge",
        ),
        bare_repos=("azure-sql-edge",),
        volume_prefixes=("/var/opt/mssql",),
        native_processes=("sqlservr",),
    ),
    EngineSpec(
        kind="oracle",
        label="Oracle DB",
        discovery_name="oracle",
        default_port=1521,
        target_ports=(1521,),
        exact_repos=(
            "gvenzl/oracle-xe",
            "gvenzl/oracle-free",
            "container-registry.oracle.com/database/free",
            "container-registry.oracle.com/database/express",
        ),
        bare_repos=("oracle-xe", "oracle-free"),
        volume_prefixes=("/opt/oracle/oradata",),
        native_processes=("oracle", "tnslsnr"),
    ),
    EngineSpec(
        kind="cockroachdb",
        label="CockroachDB",
        discovery_name="cockroachdb",
        default_port=26257,
        target_ports=(26257,),
        exact_repos=("cockroachdb/cockroach",),
        bare_repos=("cockroach",),
        volume_prefixes=("/cockroach/cockroach-data",),
        native_processes=("cockroach",),
    ),
    EngineSpec(
        kind="tidb",
        label="TiDB",
        discovery_name="tidb",
        default_port=4000,
        target_ports=(4000,),
        exact_repos=("pingcap/tidb",),
        bare_repos=("tidb",),
        native_processes=("tidb-server",),
    ),
    EngineSpec(
        kind="oceanbase",
        label="OceanBase",
        discovery_name="oceanbase",
        default_port=2881,
        target_ports=(2881,),
        exact_repos=("oceanbase/oceanbase-ce", "oceanbase/oceanbase"),
        bare_repos=("oceanbase-ce", "oceanbase"),
        native_processes=("observer",),
    ),
    EngineSpec(
        kind="db_pooler",
        label="PgBouncer / ProxySQL",
        discovery_name="pgbouncer",
        default_port=6432,
        target_ports=(5432, 6432, 6033),
        exact_repos=(
            "edoburu/pgbouncer",
            "bitnami/pgbouncer",
            "pgbouncer/pgbouncer",
            "proxysql/proxysql",
        ),
        bare_repos=("pgbouncer", "proxysql"),
        native_processes=("pgbouncer", "proxysql"),
    ),
    # 2. In-Memory Cache, KV & Coordination
    EngineSpec(
        kind="redis",
        label="Redis / Valkey",
        discovery_name="redis",
        default_port=6379,
        target_ports=(6379,),
        exact_repos=(
            "redis",
            "redis/redis-stack",
            "redis/redis-stack-server",
            "redislabs/redismod",
            "bitnami/redis",
            "bitnami/redis-cluster",
            "valkey",
            "valkey/valkey",
            "bitnami/valkey",
            "dragonfly",
            "dragonflydb/dragonfly",
            "docker.dragonflydb.io/dragonflydb/dragonfly",
            "eqalpha/keydb",
        ),
        bare_repos=("redis", "redis-stack", "redis-stack-server", "valkey", "dragonfly", "keydb"),
        volume_prefixes=("/bitnami/redis",),
        native_processes=("redis-server", "valkey-server", "memurai", "dragonfly", "keydb-server"),
    ),
    EngineSpec(
        kind="memcached",
        label="Memcached",
        discovery_name="memcached",
        default_port=11211,
        target_ports=(11211,),
        exact_repos=("memcached", "bitnami/memcached"),
        bare_repos=("memcached",),
        native_processes=("memcached",),
    ),
    EngineSpec(
        kind="etcd",
        label="etcd",
        discovery_name="etcd",
        default_port=2379,
        target_ports=(2379,),
        exact_repos=(
            "etcd",
            "quay.io/coreos/etcd",
            "coreos/etcd",
            "bitnami/etcd",
            "gcr.io/etcd-development/etcd",
        ),
        bare_repos=("etcd",),
        volume_prefixes=("/etcd-data", "/bitnami/etcd"),
        native_processes=("etcd",),
    ),
    EngineSpec(
        kind="consul",
        label="Consul",
        discovery_name="consul",
        default_port=8500,
        target_ports=(8500,),
        exact_repos=("consul", "hashicorp/consul", "bitnami/consul"),
        bare_repos=("consul",),
        volume_prefixes=("/consul/data",),
        native_processes=("consul",),
    ),
    EngineSpec(
        kind="zookeeper",
        label="ZooKeeper",
        discovery_name="zookeeper",
        default_port=2181,
        target_ports=(2181,),
        exact_repos=("zookeeper", "bitnami/zookeeper", "confluentinc/cp-zookeeper"),
        bare_repos=("zookeeper", "cp-zookeeper"),
        volume_prefixes=("/bitnami/zookeeper",),
        native_processes=("java",),
    ),
    # 3. Document, Wide-Column & Graph NoSQL
    EngineSpec(
        kind="mongodb",
        label="MongoDB",
        discovery_name="mongodb",
        default_port=27017,
        target_ports=(27017,),
        exact_repos=(
            "mongo",
            "mongodb/mongodb-community-server",
            "mongodb/mongodb-enterprise-server",
            "bitnami/mongodb",
            "percona/percona-server-mongodb",
            "ferretdb/ferretdb",
        ),
        bare_repos=("mongo", "mongodb", "mongodb-community-server", "ferretdb"),
        volume_prefixes=("/data/db", "/bitnami/mongodb"),
        native_processes=("mongod", "ferretdb"),
    ),
    EngineSpec(
        kind="cassandra",
        label="Cassandra / ScyllaDB",
        discovery_name="cassandra",
        default_port=9042,
        target_ports=(9042,),
        exact_repos=("cassandra", "bitnami/cassandra", "scylladb/scylla"),
        bare_repos=("cassandra", "scylla"),
        volume_prefixes=("/var/lib/cassandra", "/var/lib/scylla"),
        native_processes=("java", "scylla"),
    ),
    EngineSpec(
        kind="couchdb",
        label="CouchDB",
        discovery_name="couchdb",
        default_port=5984,
        target_ports=(5984, 8091),
        exact_repos=("couchdb", "bitnami/couchdb", "couchbase", "couchbase/server"),
        bare_repos=("couchdb", "couchbase"),
        volume_prefixes=("/opt/couchdb/data",),
        native_processes=("beam.smp", "erl"),
    ),
    EngineSpec(
        kind="neo4j",
        label="Neo4j / Memgraph",
        discovery_name="neo4j",
        default_port=7687,
        target_ports=(7687, 7474),
        exact_repos=("neo4j", "memgraph/memgraph", "memgraph/memgraph-platform"),
        bare_repos=("neo4j", "memgraph", "memgraph-platform"),
        volume_prefixes=("/var/lib/neo4j", "/var/lib/memgraph"),
        native_processes=("java", "memgraph"),
    ),
    EngineSpec(
        kind="nebula",
        label="NebulaGraph",
        discovery_name="nebula",
        default_port=9669,
        target_ports=(9669,),
        exact_repos=("vesoft/nebula-graphd", "vesoft/nebula-metad", "vesoft/nebula-storaged"),
        bare_repos=("nebula-graphd", "nebula-metad", "nebula-storaged"),
        native_processes=("nebula-graphd",),
    ),
    EngineSpec(
        kind="arangodb",
        label="ArangoDB",
        discovery_name="arangodb",
        default_port=8529,
        target_ports=(8529,),
        exact_repos=("arangodb", "arangodb/arangodb"),
        bare_repos=("arangodb",),
        volume_prefixes=("/var/lib/arangodb3",),
        native_processes=("arangod",),
    ),
    EngineSpec(
        kind="surrealdb",
        label="SurrealDB",
        discovery_name="surrealdb",
        default_port=8000,
        target_ports=(8000,),
        exact_repos=("surrealdb/surrealdb",),
        bare_repos=("surrealdb",),
        native_processes=("surreal",),
    ),
    EngineSpec(
        kind="dgraph",
        label="Dgraph",
        discovery_name="dgraph",
        default_port=9080,
        target_ports=(9080,),
        exact_repos=("dgraph/standalone", "dgraph/dgraph"),
        bare_repos=("dgraph",),
        native_processes=("dgraph",),
    ),
    # 4. AI Vector Databases, Search & Local LLM Runtimes
    EngineSpec(
        kind="qdrant",
        label="Qdrant",
        discovery_name="qdrant",
        default_port=6333,
        target_ports=(6333, 6334),
        exact_repos=("qdrant/qdrant",),
        bare_repos=("qdrant",),
        volume_prefixes=("/qdrant/storage",),
        native_processes=("qdrant",),
    ),
    EngineSpec(
        kind="milvus",
        label="Milvus",
        discovery_name="milvus",
        default_port=19530,
        target_ports=(19530,),
        exact_repos=("milvusdb/milvus",),
        bare_repos=("milvus",),
        volume_prefixes=("/var/lib/milvus",),
        native_processes=("milvus",),
    ),
    EngineSpec(
        kind="weaviate",
        label="Weaviate",
        discovery_name="weaviate",
        default_port=8080,
        target_ports=(8080, 50051),
        exact_repos=(
            "semitechnologies/weaviate",
            "cr.weaviate.io/semitechnologies/weaviate",
        ),
        bare_repos=("weaviate",),
        volume_prefixes=("/var/lib/weaviate",),
        native_processes=("weaviate",),
    ),
    EngineSpec(
        kind="chromadb",
        label="ChromaDB",
        discovery_name="chromadb",
        default_port=8000,
        target_ports=(8000,),
        exact_repos=("chromadb/chroma", "ghcr.io/chroma-core/chroma", "chroma-core/chroma"),
        bare_repos=("chroma", "chromadb"),
        volume_prefixes=("/chroma/chroma",),
        native_processes=("chroma",),
    ),
    EngineSpec(
        kind="meilisearch",
        label="Meilisearch",
        discovery_name="meilisearch",
        default_port=7700,
        target_ports=(7700,),
        exact_repos=("getmeili/meilisearch",),
        bare_repos=("meilisearch",),
        volume_prefixes=("/meili_data",),
        native_processes=("meilisearch",),
    ),
    EngineSpec(
        kind="typesense",
        label="Typesense",
        discovery_name="typesense",
        default_port=8108,
        target_ports=(8108,),
        exact_repos=("typesense/typesense",),
        bare_repos=("typesense",),
        native_processes=("typesense-server",),
    ),
    EngineSpec(
        kind="vespa",
        label="Vespa",
        discovery_name="vespa",
        default_port=19071,
        target_ports=(19071, 8080),
        exact_repos=("vespaengine/vespa",),
        bare_repos=("vespa",),
    ),
    EngineSpec(
        kind="ollama",
        label="Ollama",
        discovery_name="ollama",
        default_port=11434,
        target_ports=(11434,),
        exact_repos=("ollama/ollama",),
        bare_repos=("ollama",),
        volume_prefixes=("/root/.ollama",),
        native_processes=("ollama", "ollama_llama_server"),
    ),
    EngineSpec(
        kind="llm_runtime",
        label="Local Model Server",
        discovery_name="llm_runtime",
        default_port=8080,
        target_ports=(8000, 8080),
        exact_repos=(
            "vllm/vllm-openai",
            "localai/localai",
            "ghcr.io/ggerganov/llama.cpp",
            "ghcr.io/huggingface/text-embeddings-inference",
            "ghcr.io/huggingface/text-generation-inference",
            "huggingface/text-embeddings-inference",
            "huggingface/text-generation-inference",
        ),
        bare_repos=("vllm-openai", "localai", "text-embeddings-inference", "text-generation-inference"),
        native_processes=("llama-server",),
    ),
    # 5. Search, Analytics & Time-Series
    EngineSpec(
        kind="elasticsearch",
        label="Elasticsearch",
        discovery_name="elasticsearch",
        default_port=9200,
        target_ports=(9200, 9300),
        exact_repos=(
            "elasticsearch",
            "docker.elastic.co/elasticsearch/elasticsearch",
            "bitnami/elasticsearch",
        ),
        bare_repos=("elasticsearch",),
        volume_prefixes=("/usr/share/elasticsearch/data", "/bitnami/elasticsearch"),
        native_processes=("java",),
        compatible_kinds=("opensearch",),
    ),
    EngineSpec(
        kind="opensearch",
        label="OpenSearch",
        discovery_name="opensearch",
        default_port=9200,
        target_ports=(9200, 9300),
        exact_repos=("opensearchproject/opensearch", "bitnami/opensearch"),
        bare_repos=("opensearch",),
        volume_prefixes=("/usr/share/opensearch/data",),
        native_processes=("java",),
        compatible_kinds=("elasticsearch",),
    ),
    EngineSpec(
        kind="clickhouse",
        label="ClickHouse",
        discovery_name="clickhouse",
        default_port=8123,
        target_ports=(8123, 9000),
        exact_repos=(
            "clickhouse/clickhouse-server",
            "clickhouse",
            "yandex/clickhouse-server",
            "bitnami/clickhouse",
        ),
        bare_repos=("clickhouse", "clickhouse-server"),
        volume_prefixes=("/var/lib/clickhouse",),
        native_processes=("clickhouse-server", "clickhouse"),
    ),
    EngineSpec(
        kind="influxdb",
        label="InfluxDB / TSDB",
        discovery_name="influxdb",
        default_port=8086,
        target_ports=(8086, 8428, 6030),
        exact_repos=(
            "influxdb",
            "victoriametrics/victoria-metrics",
            "questdb/questdb",
            "tdengine/tdengine",
        ),
        bare_repos=("influxdb", "victoria-metrics", "questdb", "tdengine"),
        volume_prefixes=("/var/lib/influxdb2", "/var/lib/influxdb"),
        native_processes=("influxd", "victoria-metrics-prod", "taosd"),
    ),
    EngineSpec(
        kind="doris",
        label="Doris / StarRocks",
        discovery_name="doris",
        default_port=9030,
        target_ports=(9030, 8030),
        exact_repos=("apache/doris", "starrocks/allin1-ubuntu"),
        bare_repos=("doris",),
    ),
    # 6. Messaging, Event Streaming & Workflow Orchestration
    EngineSpec(
        kind="rabbitmq",
        label="RabbitMQ",
        discovery_name="rabbitmq",
        default_port=5672,
        target_ports=(5672, 15672),
        exact_repos=("rabbitmq", "bitnami/rabbitmq"),
        bare_repos=("rabbitmq",),
        volume_prefixes=("/var/lib/rabbitmq", "/bitnami/rabbitmq"),
        native_processes=("beam.smp", "erl"),
    ),
    EngineSpec(
        kind="kafka",
        label="Kafka / Redpanda",
        discovery_name="kafka",
        default_port=9092,
        target_ports=(9092, 19092, 29092),
        exact_repos=(
            "apache/kafka",
            "apache/kafka-native",
            "bitnami/kafka",
            "confluentinc/cp-kafka",
            "confluentinc/kafka",
            "wurstmeister/kafka",
            "redpandadata/redpanda",
            "vectorized/redpanda",
        ),
        bare_repos=("kafka", "kafka-native", "cp-kafka", "redpanda"),
        volume_prefixes=("/var/lib/kafka", "/var/lib/redpanda", "/bitnami/kafka"),
        native_processes=("java", "redpanda"),
    ),
    EngineSpec(
        kind="pulsar",
        label="Apache Pulsar",
        discovery_name="pulsar",
        default_port=6650,
        target_ports=(6650,),
        exact_repos=("apachepulsar/pulsar", "apachepulsar/pulsar-all"),
        bare_repos=("pulsar", "pulsar-all"),
        native_processes=("java",),
    ),
    EngineSpec(
        kind="rocketmq",
        label="RocketMQ",
        discovery_name="rocketmq",
        default_port=9876,
        target_ports=(9876, 10911),
        exact_repos=("apache/rocketmq",),
        bare_repos=("rocketmq",),
        native_processes=("java",),
    ),
    EngineSpec(
        kind="activemq",
        label="ActiveMQ",
        discovery_name="activemq",
        default_port=61616,
        target_ports=(61616, 5672),
        exact_repos=("apache/activemq-artemis", "apache/activemq-classic", "rmohr/activemq"),
        bare_repos=("activemq", "activemq-artemis", "activemq-classic"),
        native_processes=("java",),
    ),
    EngineSpec(
        kind="nats",
        label="NATS",
        discovery_name="nats",
        default_port=4222,
        target_ports=(4222, 8222),
        exact_repos=("nats", "bitnami/nats"),
        bare_repos=("nats",),
        native_processes=("nats-server",),
    ),
    EngineSpec(
        kind="mqtt",
        label="MQTT Broker",
        discovery_name="mqtt",
        default_port=1883,
        target_ports=(1883, 8883),
        exact_repos=("eclipse-mosquitto", "emqx/emqx", "emqx", "vernemq/vernemq"),
        bare_repos=("eclipse-mosquitto", "mosquitto", "emqx", "vernemq"),
        native_processes=("mosquitto", "beam.smp"),
    ),
    EngineSpec(
        kind="temporal",
        label="Temporal",
        discovery_name="temporal",
        default_port=7233,
        target_ports=(7233,),
        exact_repos=("temporalio/auto-setup", "temporalio/server"),
        bare_repos=("temporal",),
        native_processes=("temporal", "temporal-server"),
    ),
    # 7. Object Storage & Cloud Service Emulators
    EngineSpec(
        kind="minio",
        label="MinIO / Object Storage",
        discovery_name="minio",
        default_port=9000,
        target_ports=(9000, 9001, 8333),
        exact_repos=(
            "minio/minio",
            "bitnami/minio",
            "quay.io/minio/minio",
            "rustfs/rustfs",
            "chrislusf/seaweedfs",
        ),
        bare_repos=("minio", "rustfs", "seaweedfs"),
        volume_prefixes=("/bitnami/minio",),
        native_processes=("minio", "rustfs", "weed"),
    ),
    EngineSpec(
        kind="localstack",
        label="LocalStack",
        discovery_name="localstack",
        default_port=4566,
        target_ports=(4566,),
        exact_repos=("localstack/localstack", "localstack/localstack-pro"),
        bare_repos=("localstack", "localstack-pro"),
    ),
    EngineSpec(
        kind="azurite",
        label="Azurite",
        discovery_name="azurite",
        default_port=10000,
        target_ports=(10000, 10001, 10002),
        exact_repos=("mcr.microsoft.com/azure-storage/azurite", "azure-storage/azurite"),
        bare_repos=("azurite",),
        native_processes=("azurite",),
    ),
    EngineSpec(
        kind="dynamodb",
        label="DynamoDB Local",
        discovery_name="dynamodb",
        default_port=8000,
        target_ports=(8000,),
        exact_repos=("amazon/dynamodb-local",),
        bare_repos=("dynamodb-local",),
        native_processes=("java",),
    ),
    # 8. Identity, Secrets, BaaS & Local Mail Catchers
    EngineSpec(
        kind="keycloak",
        label="Keycloak / IAM",
        discovery_name="keycloak",
        default_port=8080,
        target_ports=(8080,),
        exact_repos=(
            "quay.io/keycloak/keycloak",
            "keycloak/keycloak",
            "casbin/casdoor",
            "oryd/hydra",
            "oryd/kratos",
        ),
        bare_repos=("keycloak", "casdoor"),
    ),
    EngineSpec(
        kind="vault",
        label="Vault / OpenBao",
        discovery_name="vault",
        default_port=8200,
        target_ports=(8200,),
        exact_repos=("hashicorp/vault", "vault", "openbao/openbao"),
        bare_repos=("vault", "openbao"),
        native_processes=("vault", "bao"),
    ),
    EngineSpec(
        kind="baas",
        label="BaaS / GraphQL Engine",
        discovery_name="baas",
        default_port=8080,
        target_ports=(3000, 8080),
        exact_repos=(
            "postgrest/postgrest",
            "hasura/graphql-engine",
            "supabase/gotrue",
            "supabase/storage-api",
            "supabase/realtime",
        ),
        bare_repos=("postgrest", "graphql-engine"),
    ),
    EngineSpec(
        kind="smtp_mock",
        label="Mailpit / MailHog",
        discovery_name="smtp_mock",
        default_port=1025,
        target_ports=(1025, 8025),
        exact_repos=("axllent/mailpit", "mailhog/mailhog", "maildev/maildev", "rnwood/smtp4dev"),
        bare_repos=("mailpit", "mailhog", "maildev", "smtp4dev"),
        native_processes=("mailpit", "mailhog"),
    ),
    # 9. Observability & Telemetry Collectors
    EngineSpec(
        kind="otel",
        label="OpenTelemetry Collector",
        discovery_name="otel",
        default_port=4317,
        target_ports=(4317, 4318),
        exact_repos=("otel/opentelemetry-collector", "otel/opentelemetry-collector-contrib"),
        bare_repos=("opentelemetry-collector", "opentelemetry-collector-contrib"),
        native_processes=("otelcol", "otelcol-contrib"),
    ),
    EngineSpec(
        kind="jaeger",
        label="Jaeger / Zipkin",
        discovery_name="jaeger",
        default_port=16686,
        target_ports=(16686, 4317, 9411),
        exact_repos=("jaegertracing/all-in-one", "jaegertracing/jaeger", "openzipkin/zipkin"),
        bare_repos=("jaeger", "zipkin"),
        native_processes=("jaeger", "jaeger-all-in-one"),
    ),
    EngineSpec(
        kind="prometheus",
        label="Prometheus / Loki / Tempo",
        discovery_name="prometheus",
        default_port=9090,
        target_ports=(9090, 3100, 3200),
        exact_repos=("prom/prometheus", "grafana/loki", "grafana/tempo"),
        bare_repos=("prometheus", "loki", "tempo"),
        native_processes=("prometheus", "loki", "tempo"),
    ),
    # 10. Headless Browser, Sandbox & Document Sidecars
    EngineSpec(
        kind="browser",
        label="Headless Browser / Selenium",
        discovery_name="browserless",
        default_port=4444,
        target_ports=(3000, 4444),
        exact_repos=(
            "browserless/chrome",
            "ghcr.io/browserless/chromium",
            "browserless/chromium",
            "selenium/standalone-chrome",
            "selenium/standalone-chromium",
            "selenium/standalone-firefox",
            "selenium/hub",
        ),
        bare_repos=("standalone-chrome", "standalone-chromium", "standalone-firefox"),
    ),
    EngineSpec(
        kind="doc_engine",
        label="Document Engine",
        discovery_name="gotenberg",
        default_port=3000,
        target_ports=(3000, 9998),
        exact_repos=(
            "gotenberg/gotenberg",
            "apache/tika",
            "unstructured-io/unstructured-api",
            "downloads.unstructured.io/unstructured-io/unstructured-api",
        ),
        bare_repos=("gotenberg", "tika", "unstructured-api"),
    ),
)

DEV_TOOL_REPOS = frozenset(
    {
        "dpage/pgadmin4",
        "pgadmin4",
        "phpmyadmin",
        "phpmyadmin/phpmyadmin",
        "adminer",
        "mongo-express",
        "redis/redisinsight",
        "redislabs/redisinsight",
        "redisinsight",
        "rediscommander/redis-commander",
        "redis-commander",
        "temporalio/ui",
        "temporal-ui",
        "provectuslabs/kafka-ui",
        "kafka-ui",
        "redpandadata/console",
        "obsidiandynamics/kafdrop",
        "kafdrop",
        "kibana",
        "docker.elastic.co/kibana/kibana",
        "opensearchproject/opensearch-dashboards",
        "opensearch-dashboards",
        "grafana/grafana",
        "grafana/grafana-oss",
        "grafana",
        "zilliz/attu",
        "attu",
        "swaggerapi/swagger-ui",
        "swagger-ui",
        "redocly/redoc",
    }
)

GATEWAY_REPOS = frozenset(
    {
        "nginx",
        "nginxinc/nginx-unprivileged",
        "openresty/openresty",
        "openresty",
        "caddy",
        "traefik",
        "envoyproxy/envoy",
        "envoy",
        "haproxy",
    }
)

ENGINE_BY_KIND: dict[str, EngineSpec] = {spec.kind: spec for spec in ENGINE_CATALOG}
_EXACT_REPO_TO_ENGINE: dict[str, EngineSpec] = {}
_BARE_REPO_TO_ENGINE: dict[str, EngineSpec] = {}
_HINT_ALIAS_TO_ENGINE: dict[str, EngineSpec] = {}

for _spec in ENGINE_CATALOG:
    _HINT_ALIAS_TO_ENGINE[_spec.kind] = _spec
    _HINT_ALIAS_TO_ENGINE[_spec.discovery_name] = _spec
    for _r in _spec.exact_repos:
        _EXACT_REPO_TO_ENGINE[_r] = _spec
    for _b in _spec.bare_repos:
        _BARE_REPO_TO_ENGINE[_b] = _spec
        _HINT_ALIAS_TO_ENGINE[_b] = _spec

_HINT_ALIAS_TO_ENGINE.update(
    {
        "pg": ENGINE_BY_KIND["postgres"],
        "mongo": ENGINE_BY_KIND["mongodb"],
        "amqp": ENGINE_BY_KIND["rabbitmq"],
        "redpanda": ENGINE_BY_KIND["kafka"],
        "scylla": ENGINE_BY_KIND["cassandra"],
        "scylladb": ENGINE_BY_KIND["cassandra"],
        "memgraph": ENGINE_BY_KIND["neo4j"],
        "s3": ENGINE_BY_KIND["minio"],
        "mosquitto": ENGINE_BY_KIND["mqtt"],
        "emqx": ENGINE_BY_KIND["mqtt"],
        "zipkin": ENGINE_BY_KIND["jaeger"],
        "opentelemetry": ENGINE_BY_KIND["otel"],
        "selenium": ENGINE_BY_KIND["browser"],
        "browserless": ENGINE_BY_KIND["browser"],
        "tika": ENGINE_BY_KIND["doc_engine"],
    }
)

PYTHON_INFRA_PACKAGES: dict[str, str] = {
    "psycopg": "postgresql",
    "psycopg-binary": "postgresql",
    "psycopg2": "postgresql",
    "psycopg2-binary": "postgresql",
    "asyncpg": "postgresql",
    "pg8000": "postgresql",
    "pgvector": "postgresql",
    "pymysql": "mysql",
    "mysqlclient": "mysql",
    "aiomysql": "mysql",
    "mysql-connector-python": "mysql",
    "asyncmy": "mysql",
    "mariadb": "mariadb",
    "pymssql": "mssql",
    "pyodbc": "mssql",
    "oracledb": "oracle",
    "cx-oracle": "oracle",
    "redis": "redis",
    "aioredis": "redis",
    "valkey": "redis",
    "arq": "redis",
    "rq": "redis",
    "pymemcache": "memcached",
    "python-memcached": "memcached",
    "etcd3": "etcd",
    "python-consul": "consul",
    "kazoo": "zookeeper",
    "pymongo": "mongodb",
    "motor": "mongodb",
    "beanie": "mongodb",
    "mongoengine": "mongodb",
    "cassandra-driver": "cassandra",
    "couchdb": "couchdb",
    "neo4j": "neo4j",
    "nebula3-python": "nebula",
    "python-arango": "arangodb",
    "surrealdb": "surrealdb",
    "pydgraph": "dgraph",
    "qdrant-client": "qdrant",
    "pymilvus": "milvus",
    "weaviate-client": "weaviate",
    "chromadb": "chromadb",
    "meilisearch": "meilisearch",
    "typesense": "typesense",
    "pyvespa": "vespa",
    "ollama": "ollama",
    "elasticsearch": "elasticsearch",
    "opensearch-py": "opensearch",
    "clickhouse-connect": "clickhouse",
    "clickhouse-driver": "clickhouse",
    "influxdb-client": "influxdb",
    "pika": "rabbitmq",
    "aio-pika": "rabbitmq",
    "kombu": "rabbitmq",
    "celery": "celery",
    "kafka-python": "kafka",
    "confluent-kafka": "kafka",
    "aiokafka": "kafka",
    "pulsar-client": "pulsar",
    "rocketmq-client-python": "rocketmq",
    "nats-py": "nats",
    "paho-mqtt": "mqtt",
    "aiomqtt": "mqtt",
    "temporalio": "temporal",
    "minio": "minio",
    "hvac": "vault",
    "python-keycloak": "keycloak",
    "selenium": "selenium",
}

JS_INFRA_PACKAGES: dict[str, str] = {
    "pg": "postgresql",
    "postgres": "postgresql",
    "pg-promise": "postgresql",
    "mysql": "mysql",
    "mysql2": "mysql",
    "mariadb": "mariadb",
    "mssql": "mssql",
    "tedious": "mssql",
    "oracledb": "oracle",
    "redis": "redis",
    "ioredis": "redis",
    "@redis/client": "redis",
    "valkey": "redis",
    "bull": "redis",
    "bullmq": "redis",
    "memcached": "memcached",
    "memjs": "memcached",
    "etcd3": "etcd",
    "consul": "consul",
    "mongodb": "mongodb",
    "mongoose": "mongodb",
    "cassandra-driver": "cassandra",
    "nano": "couchdb",
    "neo4j-driver": "neo4j",
    "arangojs": "arangodb",
    "surrealdb": "surrealdb",
    "surrealdb.js": "surrealdb",
    "@qdrant/js-client-rest": "qdrant",
    "@qdrant/qdrant-js": "qdrant",
    "@zilliz/milvus2-sdk-node": "milvus",
    "weaviate-client": "weaviate",
    "weaviate-ts-client": "weaviate",
    "chromadb": "chromadb",
    "meilisearch": "meilisearch",
    "typesense": "typesense",
    "ollama": "ollama",
    "@elastic/elasticsearch": "elasticsearch",
    "@opensearch-project/opensearch": "opensearch",
    "@clickhouse/client": "clickhouse",
    "@influxdata/influxdb-client": "influxdb",
    "amqplib": "rabbitmq",
    "amqp-connection-manager": "rabbitmq",
    "kafkajs": "kafka",
    "@confluentinc/kafka-javascript": "kafka",
    "pulsar-client": "pulsar",
    "nats": "nats",
    "mqtt": "mqtt",
    "@temporalio/client": "temporal",
    "@temporalio/worker": "temporal",
    "minio": "minio",
    "@azure/storage-blob": "azurite",
    "node-vault": "vault",
}


def expand_compose_var_defaults(value: str) -> str:
    """Statically expand `${VAR:-default}` and `${VAR-default}` without reading `.env` secrets."""
    cur = value
    for _ in range(3):
        nxt = _VAR_DEFAULT_RE.sub(r"\1", cur)
        if nxt == cur:
            break
        cur = nxt
    return cur


def normalize_oci_repo(image_ref: str | None) -> tuple[str, str, str]:
    """Return `(full_repo, org_repo, bare_repo)` in lowercase without digest or tag."""
    if not image_ref:
        return "", "", ""
    expanded = expand_compose_var_defaults(image_ref).strip().lower()
    if not expanded or "${" in expanded:
        return "", "", ""
    no_digest = expanded.split("@", 1)[0]
    last_slash = no_digest.rfind("/")
    if last_slash >= 0:
        prefix = no_digest[:last_slash]
        tail = no_digest[last_slash + 1 :].split(":", 1)[0]
        full_repo = f"{prefix}/{tail}" if tail else ""
    else:
        full_repo = no_digest.split(":", 1)[0]
    if not full_repo:
        return "", "", ""
    parts = [p for p in full_repo.split("/") if p]
    if len(parts) >= 2 and ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost"):
        unqualified = parts[1:]
    else:
        unqualified = parts
    if len(unqualified) == 2 and unqualified[0] == "library":
        unqualified = [unqualified[1]]
    org_repo = "/".join(unqualified[-2:]) if len(unqualified) >= 2 else unqualified[0]
    bare_repo = unqualified[-1]
    return full_repo, org_repo, bare_repo


def classify_oci_image(image_ref: str | None) -> tuple[str | None, EngineSpec | None]:
    """Classify an OCI image ref into `('INFRA'|'DEV_TOOL'|'GATEWAY'|None, EngineSpec|None)`."""
    full_repo, org_repo, bare_repo = normalize_oci_repo(image_ref)
    if not full_repo:
        return None, None
    if any(bare_repo.endswith(sfx) for sfx in _WORKER_OR_APP_SUFFIXES):
        return None, None
    if full_repo in GATEWAY_REPOS or org_repo in GATEWAY_REPOS or bare_repo in GATEWAY_REPOS:
        return "GATEWAY", None
    if full_repo in DEV_TOOL_REPOS or org_repo in DEV_TOOL_REPOS or bare_repo in DEV_TOOL_REPOS:
        return "DEV_TOOL", None
    spec = _EXACT_REPO_TO_ENGINE.get(full_repo) or _EXACT_REPO_TO_ENGINE.get(org_repo)
    if spec is not None:
        return "INFRA", spec
    # Official single-segment image (e.g. `redis`, `docker.io/library/postgres`) or private mirror of official bare name
    if "/" not in org_repo and bare_repo in _BARE_REPO_TO_ENGINE:
        return "INFRA", _BARE_REPO_TO_ENGINE[bare_repo]
    if bare_repo in _BARE_REPO_TO_ENGINE:
        return "INFRA", _BARE_REPO_TO_ENGINE[bare_repo]
    return None, None


def match_port_and_volume_signature(
    target_ports: tuple[int, ...], volume_targets: tuple[str, ...]
) -> EngineSpec | None:
    """Identify corporate/private-registry middleware containers by canonical port + data volume."""
    if not target_ports or not volume_targets:
        return None
    port_set = set(target_ports)
    norm_vols = tuple(v.rstrip("/") for v in volume_targets if v)
    for spec in ENGINE_CATALOG:
        if not spec.volume_prefixes or not (port_set & set(spec.target_ports)):
            continue
        if any(
            v == pref or v.startswith(pref + "/")
            for v in norm_vols
            for pref in spec.volume_prefixes
        ):
            return spec
    return None


def resolve_hint_to_engine(name: str) -> EngineSpec | None:
    """Map a discovery hint name or Compose service alias to an `EngineSpec` without substring traps."""
    low = name.strip().lower()
    if not low or any(low.endswith(sfx) for sfx in _WORKER_OR_APP_SUFFIXES):
        return None
    if low in _HINT_ALIAS_TO_ENGINE:
        return _HINT_ALIAS_TO_ENGINE[low]
    tokens = [tok for tok in re.split(r"[-_]+", low) if tok]
    if any(f"-{tok}" in _WORKER_OR_APP_SUFFIXES for tok in tokens):
        return None
    for tok in tokens:
        if len(tok) >= 4 and tok in _HINT_ALIAS_TO_ENGINE:
            return _HINT_ALIAS_TO_ENGINE[tok]
    return None


def classify_external_port_owner(
    engine: EngineSpec | None,
    port: int,
    proc_name: str | None,
    container_image: str | None,
    expected_image: str | None = None,
) -> str:
    """Return `'SATISFIED_EXTERNAL'` when a compatible engine owns `port`, else `'PORT_CONFLICT'`."""
    if container_image:
        role, c_spec = classify_oci_image(container_image)
        if engine is not None and c_spec is not None:
            if c_spec.kind == engine.kind or c_spec.kind in engine.compatible_kinds:
                return "SATISFIED_EXTERNAL"
            return "PORT_CONFLICT"
        if expected_image:
            _, exp_org, exp_bare = normalize_oci_repo(expected_image)
            _, act_org, act_bare = normalize_oci_repo(container_image)
            if exp_bare and (exp_org == act_org or exp_bare == act_bare):
                return "SATISFIED_EXTERNAL"
        if role == "INFRA" and engine is None:
            return "SATISFIED_EXTERNAL"
        return "PORT_CONFLICT"

    proc_base = (proc_name or "").strip().lower().removesuffix(".exe")
    if proc_base in APP_CONFLICT_PROCS:
        return "PORT_CONFLICT"
    if engine is not None:
        if proc_base and proc_base in engine.native_processes:
            return "SATISFIED_EXTERNAL"
        if port in engine.target_ports and proc_base in {"", "wslrelay", "system"}:
            return "SATISFIED_EXTERNAL"
    return "PORT_CONFLICT"
