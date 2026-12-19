# ADR 0013 — Local Dev Workspace runtime execution boundary (`v1.5`)

**Status:** Proposed (promoted from `v1.6` to **`v1.5`** by [ADR 0016](0016-agent-workflow-architecture-and-roadmap-realignment.md) on `2026-12-15`, retaining stable acceptance IDs **`AC95–AC98`**; detailed schema and API contracts ready for `v1.5` implementation design, zero business code modified yet).
**Respects:** [ADR 0001](0001-modular-monolith-without-celery.md), [ADR 0010](0010-project-context-structured-memory-and-transitive-egress.md), [ADR 0016](0016-agent-workflow-architecture-and-roadmap-realignment.md), `AGENTS.md` §4 (Control Plane vs. Execution Plane).

## Context

Developers want AgentOpsFlow (`v1.5 Local Dev Workspace`) to discover local projects under user-authorized directories, recognize multi-service/monorepo frontend/backend topologies, manage Project ↔ Service ↔ Process ↔ Port ownership, provide one-click start/stop/restart with live redacted logs and health status, and expose a minimal structured `Project Context` for future agents.

Spawning user project processes directly inside the Dockerized FastAPI Control Plane—or mounting arbitrary host directories and `/var/run/docker.sock` into the backend container—would violate `AGENTS.md` §4, break across Windows/macOS Docker VM boundaries, and expose Control Plane secrets (`master.key`, SQLite DB, encrypted Credentials) to untrusted repository code.

## Decision

### 1. Host ↔ Docker Topology: Docker Control Plane + Optional Outbound Native Companion (`aof-hostd`)

Evaluate four deployment architectures:

| Option | Windows / WSL2 | macOS | Linux | Security & Isolation | Startup UX | Decision |
| --- | --- | --- | --- | --- | --- | --- |
| **A. Backend host bind mounts + `docker.sock`** | Broken native process ownership; Windows/Linux path mismatch | Docker VM filesystem boundary | Container workloads only | Unacceptable: broad host FS & root-equivalent Docker authority | Simple initially | **Rejected** |
| **B. Mandatory host daemon accepting inbound container calls** | Requires `host.docker.internal` + host firewall holes | Desktop/OrbStack networking quirks | Requires `host-gateway` / socket mount | Adds an inbound privileged host listener | Mandatory pairing even when unused | **Avoid as default** |
| **C. Native Control Plane (`launch_platform.py --local`) as primary distribution** | Native paths work | Native paths work | Native paths work | Weakens container isolation; creates second distribution matrix with Jenkins | Extra Python/Node/Jenkins troubleshooting | **Keep for dev-only mode** |
| **D. Docker Control Plane + Optional Outbound Native Companion (`aof-hostd`)** | Companion connects outbound to published `127.0.0.1` API | Companion connects outbound to published `127.0.0.1` API | Companion connects outbound to published `127.0.0.1` API (zero `host-gateway` dependency) | Strongest isolation: Control Plane has zero host mounts/`docker.sock`; companion has zero DB/Jenkins/CD credentials | Existing quickstart unchanged; opt-in companion enablement | **Recommended** |

- **Outbound Companion-Initiated Protocol:** The optional native companion (`aof-hostd`) initiates authenticated outbound polling/observation requests to the Control Plane's published `127.0.0.1` API endpoint. It requires **zero container-to-host inbound connections**, **zero host firewall changes**, and **zero additional Docker containers**.
- **Trust Zone Separation (Fifth Trust Zone):**
  - **Docker Control Plane:** Owns discovery authorization, `DevelopmentHost` / `AuthorizedRoot` / `LocalProjectBinding` / `DevelopmentService` / `DevelopmentRuntime` / `PortLease` state, command intent (`client_run_token` + `Idempotency-Key`), `AccessContext`, and `AuditEntry`. Never spawns project processes or accesses raw host paths.
  - **Native Host Companion (`aof-hostd`, opt-in):** Paired via one-time human-approved pairing token into a revocable Workspace-scoped device credential (HMAC/bearer-authenticated with replay protection on loopback `127.0.0.1`; TLS/mTLS required if ever exposed beyond loopback in Team `v2.0`). Stores absolute authorized root paths natively and exposes opaque `root_id` + scoped relative paths to the Control Plane; independently enforces operation allowlists, root bounds, approved runtime revisions, and command expiry. Holds **zero** access to SQLite DB, general Credentials, Jenkins credentials, deployment secrets, or protected evaluation signing keys.
  - **Jenkins Untrusted CI/Eval & Trusted CD Workers:** Completely independent from native local dev runtimes.
- **OS Rollout Honesty:** Ship and live-verify **Windows-native** (`Win32 Job Objects` + retained process handle + PID + creation timestamp via `GetProcessTimes`) first; treat **WSL2** as a distinct host identity; advertise **Linux** (delegated user cgroup v2 or POSIX PGID) and **macOS** (POSIX session/PGID) support only after recorded live runtime acceptance on those platforms.
- **Memory Budget:** Companion target `<= 64 MiB` idle native RAM; `0` mandatory extra containers; Developer Edition total idle RAM (4 default containers + enabled companion) remains **`< 2 GiB`** under the 5-sample measurement protocol in `docs/product/deployment-editions.md`.

### 2. Bounded Context (`local_workspace`) & Shared Git-Optional `Project` Identity

- Create a dedicated **`local_workspace`** domain in `v1.5` (depending only on `audit`, `workspaces`, `projects`; `projects` never imports `local_workspace`), plus an execution-side **`DevelopmentRuntimeProvider`** `Protocol` in `backend/app/adapters/protocols.py` (`discover`, `inspect`, `start`, `find`, `observe`, `stop`, `logs`) and a non-blocking local runtime sweep registered in composition-root `backend/app/reconciliation.py`.
- **Shared `Project` Identity (Zero Duplicate Registries):** Retain the existing `projects` table and `project_id`. Make `provider`, `repository_url`, and `default_branch` **collectively nullable** (enforced by an all-or-nothing CHECK constraint in `Alembic 0008+`) so locally discovered projects register as `LOCAL_ONLY` without inventing fake Git URLs, while preserving `provider="local"` strictly for jailed local Git repositories. Provide an explicit audited **Attach Git Repository** operation that upgrades a `LOCAL_ONLY` project to `GIT_BOUND` while keeping the same `project_id`. Keep dirty local working-directory discovery evidence on `LocalProjectBinding`—never overwrite a commit-pinned `StackProfile`.

### 3. Strict Operational, Discovery & Code-Execution Invariants

- **Authorized Roots Only & Bounded Discovery:** Never scan whole disks or unapproved directories. Enforce `64` files / `256 KiB` per file plus explicit host traversal caps (default depth `<= 4`, entries `<= 2,000`, execution deadline), skipping caches/build dirs/symlinks/junctions/reparse points and never importing or executing repository code during discovery.
- **Separate Inspection Consent from Execution Consent:** Authorizing a directory grants bounded static discovery only. Starting any `DevelopmentService` requires explicit human confirmation of a **typed launch profile** (executable, relative working directory, argument schema, host port, health probe)—**never arbitrary shell execution** (`shell=False`, no generic terminal/shell API; repository-defined package scripts such as `npm run` are deferred unless separately governed because they invoke a shell internally). Native local execution runs under the developer's OS user and is explicitly documented as **trusted local developer projects only** (untrusted code belongs in isolated Jenkins workers).
- **Ownership, Port Leases & Separation from `Release`:**
  - A `DevelopmentRuntime` is **never** a `Release` and grants zero staging/production deployment authority.
  - Enforce physical host-scoped `PortLease` exclusion across `(host_id, bind_address, port, protocol)` (preventing cross-Workspace host port collisions) and verify OS process ownership (`host_id + runtime_token + PID + start_time + JobObject/PGID`) before stopping—never kill unrelated host processes on port conflicts.
  - Reconcile lost responses via `client_run_token` lookup without holding the global reconciliation lock across network waits.

### 4. MVP Closed Loop vs. Post-MVP Enhancements

- **`v1.5` MVP Closed Loop:** Companion pairing + revocable `AuthorizedRoot`; bounded Python/JS/TS discovery returning multi-service candidates; `LOCAL_ONLY` / `GIT_BOUND` unified `Project` registration; user-confirmed `DevelopmentService` typed launch profiles (direct ASGI/Node entrypoints); one-click start/stop/restart with `PortLease` conflict detection; loopback TCP/HTTP health status; minimal read-only `ProjectContextReader` (`schema_version=1`, stack + confirmed services + provenance digest + fail-closed egress, zero Agent Memory tables); incremental UI integrated into existing `Projects`, `ProjectDetail`, and `Settings` pages. *(Local runtime stdout/stderr log collection, host-side capture, and SSE log transport are explicitly **disabled and deferred** under `P10-B` Option C to preserve Fifth Trust Zone zero-credential-on-host isolation without exposing unredacted local files or blocking lifecycle; `DevelopmentRuntimeProvider.logs()` returns `501 LOCAL_LOGS_DISABLED` and child stdio is redirected to `os.devnull`. Official Jenkins CI/CD `Journal` remains unchanged and authoritative.)*
- **Explicitly Deferred to `v1.5.x` / Post-MVP:** Continuous filesystem watchers, whole-machine indexing, automatic dependency-graph/monorepo startup orchestration, automatic runtime/toolchain installation, governed package-script execution (`npm run` / custom task runners), transparent reverse proxying/port rewriting, and managing unrelated host processes.

## Consequences

- Delivers high-frequency daily local project management while preserving `AGENTS.md` §4 Control Plane vs. Execution Plane isolation, existing Docker quickstart UX, and `< 2 GiB` Developer Edition idle RAM.
- Establishes unified `Project` identity and minimal `ProjectContextReader` ready for `v1.6` knowledge/test-generation and `v1.7` scoped agent integration without creating premature empty modules.
