# ADR 0018 — Generalized 3-Layer CD Data Persistence, Pre-Deploy Migration, and Decoupled Data Bootstrap

**Status:** Accepted (`v1.9.4`, Route A).
**Extends:** [ADR 0002](0002-jenkins-jcasc-trust-split.md), [ADR 0003](0003-workspace-scoped-portable-persistence.md), [ADR 0006](0006-repo-compose-ssh-delivery-and-webhooks.md), [ADR 0012](0012-protected-delivery-and-executable-provenance.md).

## Context

Real-world AI and full-stack projects span stateless apps, containerized RDBMS + Compose stacks, embedded SQLite/Chroma/FAISS stores, and multi-GB local model/weight assets. Preserving Docker named volumes on `docker compose up -d` is insufficient on its own:
1. Operators have no pre-deploy visibility into unmounted embedded state, heavy read-only assets excluded from `SourceSnapshot`, or local-to-production database engine differences (e.g., SQLite locally vs MySQL/PostgreSQL in Compose).
2. Schema migrations lack a fail-closed, pre-cutover execution seam with optional atomic pre-migration backup.
3. Initial data seeding cannot safely travel through Git, `SourceSnapshot`, or `jenkins-agent-untrusted` (which executes untrusted repository code and enforces strict archive caps).

## Decision

Introduce a strictly generalized, zero-hardcoding **3-Layer CD Data Persistence & Migration** architecture owned by `backend/app/domains/deployments/` and `backend/app/adapters/deploy/`:

1. **Layer 1 — Read-Only State Profile Detection (`state_profile.py` + `ProjectReadiness`)**:
   - Structurally detect embedded file state (SQLite, Chroma, FAISS, LanceDB, DuckDB, local JSON stores), containerized RDBMS/cache engines, schema migration tooling (`alembic`, `prisma`, Django migrations, `drizzle`, `knex`, `flyway`, `goose`, SQL init scripts), heavy read-only assets, and Compose volume coverage.
   - Explicitly distinguish **Same-Engine Persistence** from **Cross-Engine Upgrade**; never attempt automatic SQL dialect conversion.
2. **Layer 2 — `DeploymentEnvironment` Persistence Policy & Fail-Closed Pre-Cutover Migration**:
   - Store typed `persistence_policy_json` on `DeploymentEnvironment` (`declared_mounts` + admin-configured `pre_deploy_migration`) and `migration_result_json` on `Release`, hashed into `environment_config_sha256` and `authorization_snapshot_sha256`.
   - Enforce strict `argv` list execution (`shell=False`), rejecting shell launchers (`sh -c` / `bash -c`) and shell metacharacters. UI provides an explicit hint recommending encapsulating multi-step migration logic into a versioned repository script (e.g. `python scripts/migrate.py`).
   - Execute optional atomic backup (WAL-safe `sqlite3.Connection.backup()` for SQLite, compressed archive for directories, native dump for MySQL/PostgreSQL) and migration **before** replacing the live `entry_service` container; fail closed on any non-zero exit or timeout.
   - Preserve volumes on rollback and never auto-run destructive downgrades; surface a schema-compatibility warning when rolling back across different migration digests.
3. **Layer 3 — Decoupled One-Time Data Bootstrap / Seed Import (`DataBootstrapJob`)**:
   - Transfer operational seed data (`SQLITE_DB`, `DIRECTORY_ARCHIVE`, `SQL_DUMP`) strictly outside `SourceSnapshot` and `jenkins-agent-untrusted`, via `aof-hostd` (using WAL-safe `sqlite3.Connection.backup()` / jailed PAX `.tar.gz`) or direct admin upload into the `trusted-cd` / `REMOTE_SSH_COMPOSE` plane under the `DeploymentEnvironment` mutex lock.
   - Default mode is **`IF_EMPTY`** (fail with `409 TARGET_NOT_EMPTY` if target already holds data).
   - Override mode **`BACKUP_AND_REPLACE`** is strictly restricted to human `admin` sessions with explicit environment-name confirmation, audit reason, and mandatory pre-replace atomic backup. Ephemeral staging bundles are deleted in `finally`.

## Consequences

- Zero project-specific hardcoding; works uniformly across stateless, SQLite/RAG, heavy-asset AI, and RDBMS Compose stacks.
- Maintains strict Control Plane vs Execution Plane trust separation and PostgreSQL-portable Alembic migrations (`render_as_batch=True`).
