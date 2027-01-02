# Engineering Roadmap

Each milestone exits on reproducible evidence tied to a Git revision. Only capabilities backed by recorded automated and runtime evidence in [`CHANGELOG.md`](../../CHANGELOG.md) are marked **Delivered & Verified**; all later milestones are **Planned** and must not be represented as delivered prior to verification.

> For the detailed historical delivery ledger (`v1.0 – v1.8`, `AC01–AC102`, and `ADR-0016` realignment history), see [`roadmap-archive.md`](roadmap-archive.md). For a concise walkthrough of architectural trade-offs and external real-world validation, see [`architecture-tour.md`](../architecture/architecture-tour.md) and [`fastapi-langgraph-agent-dogfooding.md`](../case-studies/fastapi-langgraph-agent-dogfooding.md).

---

## 1. Delivered Developer Edition Baseline (`v0.9.2` Pre-1.0 Baseline, `Alembic 0001–0024`)

> **Versioning Note:** Earlier internal/public Developer Edition iterations used `1.0–1.9.6` labels; in `v0.9.0`, package and release numbering stepped back to `0.x` to reflect pre-1.0 maturity honestly while broader external project dogfooding and sealed external QA remain in progress.

AgentOpsFlow delivers a complete, local-first **Developer Edition** on one modular-monolith codebase (Windows zero-port Desktop App + Docker Compose):

| Pillar | Delivered & Verified Capabilities | Key References |
| --- | --- | --- |
| **Core CI & Source Ingestion** | Local Compose (`127.0.0.1`), JWT auth, encrypted secrets, GitHub/Gitee/GitLab/Gitea/Generic HTTPS & SSH Git (Workspace SSRF allowlists, custom CA bundles, signed webhooks), zero-Git immutable `SourceSnapshot` CI/CD, static Stack Profile detection hardened against a 28-repo public OSS Agent skeleton corpus, zero-executor Jenkins + isolated `untrusted-eval` / `trusted-cd` workers. | `ADR-0001`, `ADR-0002`, `ADR-0006`, `Alembic 0020`, `v0.9.1` |
| **Unified AI Evaluation** | Immutable SHA-256 `DatasetVersion`, composable OSS `EvalProvider`s (`deterministic` zero-LLM offline default, pinned/overridable `DeepEval` & `Promptfoo`), zero-dependency Python & TypeScript Local Eval SDKs + `aof eval` CLI (`127.0.0.1` HTTP & Desktop Named Pipe push, Fail-Closed `LOCAL_SDK` / `SELF_REPORTED` provenance), vendor-neutral Failure Log Data Flywheel (OTLP JSON / OpenInference / JSONL preview, 1-click `DRAFT` regression candidate staging, `aof import-failures`, `T4/T5` observation isolation, and mandatory `ORACLE_ANCHOR_REQUIRED` human review), evidence-anchored `BinaryRubricPassRate`, refusal-aware metric routing (`registry-v4`), agent trajectory metrics, stateful multi-turn, zero-code HTTP request/response mapping (`sut_http`), & native W3C SSE (`sut_protocol` / `sut_sse`) SUT adaptation, parallel/multi-trial execution, Control Plane eval cache, and optional pure-`httpx` external Langfuse observability. | `ADR-0017`, `ADR-0019`, `ADR-0020`, `Alembic 0019`, `Alembic 0024`, `v0.9.0–v0.9.2` |
| **5-State Fail-Closed Gate & Diagnostics** | Deterministic `PASS`/`FAIL`/`WARNING`/`SKIPPED`/`ERROR` `GateEngine`, `DIRECT`/`LIMITED`/`INCOMPATIBLE` baseline comparability (`NO_BASELINE` guidance), Case-by-Case Side-by-Side Diff Workbench (`GET /projects/{id}/case-diff`, Binary Rubric flip & Tool Trajectory diff, deterministic Gate-Rule Attribution, 1-click failure-to-candidate staging), audited `GateWaiver` & durable `GateHumanReview`, offline deterministic & optional local-first / redacted-preview cloud AI root-cause diagnosis. | `ADR-0004`, `ADR-0008`, `ADR-0012` |
| **Controlled Delivery & Data Persistence** | Bidirectional commit↔Release lineage, CAS `DeploymentEnvironment` mutex (`409`), `REPO_COMPOSE` + `compose_guard.py`, `REMOTE_SSH_COMPOSE`, First-Deploy Compose Customizer, per-environment `compose_options` (`PROTECTED` `@sha256` lock), 3-layer generalized CD persistence (readiness check, fail-closed pre-deploy schema migration with SQLite WAL / `pg_dump` / `mysqldump` backups, `DataBootstrapJob`), and volume-preserving automatic `Rollback`. | `ADR-0006`, `ADR-0012`, `ADR-0018`, `Alembic 0021–0023` |
| **Optional Extensions** | Zero-port Windows Tauri 2 Desktop App (`Named Pipe` DACL + Win32 Job Object), `aof-hostd` Local Dev Workspace (Windows & WSL2 Linux, 50+ Docker dependency recognition & auto-start, venv/Conda/`uv` matching, bounded redacted logs), read-only Knowledge Connectors (`LOCAL_FILE`, `HTTP_API`, `MYSQL_VIEW`, `MILVUS_REST`) & Evaluation Playbooks, Guarded Remediation (disabled by default, durable 1-attempt cap), and scoped Anthropic MCP Server (18 tools, revocable `aof_tok_` tokens). | `ADR-0009`, `ADR-0010`, `ADR-0013`, `ADR-0014`, `v1.5–v1.9.5` |

---

## 2. Preserved External Acceptance Dependencies & Deferred High-Assurance Slices

The items below are explicitly **NOT delivered** or **BLOCKED** on external dependencies. Coding-agent work never substitutes synthetic tests for unavailable external acceptance ([ADR-0011](../decisions/0011-platform-independent-verification-and-anti-gaming.md)):

| Track / Dependency | Status | Preserved Exit Boundary & Blocking Scope |
| --- | --- | --- |
| **Platform R&D QA — Wave Q3 Blind Testing (`PQA-01–PQA-20`)** | **External Dependency / `BLOCKED`** *(Wave Q1 `10b0125` + Wave Q2 `3cfa554` passed)* | Requires sealed external Holdout / Adversarial / ≥ 3 unseen project families + independent human adjudications. **BLOCKS** high-assurance protected production Judge qualification. |
| **Platform R&D QA — Six-Variant Ablation (`V1–V6`)** | **External Dependency / `BLOCKED`** | Requires frozen model revisions, frozen target outputs, immutable manifests, and independent human adjudications across `V1–V6`. |
| **`v1.6-B` Heavy Verifier Isolation (Slices 4–5, remaining `AC54–AC76`)** | **Deferred** | Dedicated on-demand Linux Verifier Worker container topology, Control Plane Ed25519 private-key decoupling, and build-once-evaluate-same-identity `sut_artifact_sha256` pipeline wiring. Protected production Judge releases remain strictly **Fail-Closed**. |
| **`MANAGED_IMAGE` External `BUILDKIT_HOST`** | **External Environment Dependency** | Requires an external BuildKit daemon not bundled in the default `< 2 GiB` stack (`REPO_COMPOSE` remains the verified default). |
| **Semantic `EntailmentChecker`** (`citations.py`) | **Optional Candidate (Not Admitted)** | Defaults to honest verbatim-or-`UNKNOWN` behavior; admitted only if empirical evidence satisfies all 6 rules in [ADR-0008](../decisions/0008-two-level-judge-calibration-citations-and-uncertainty.md). |
| **Non-Windows Desktop & Native Linux/macOS Cold-Start** | **Deferred / Skipped** | Linux/macOS Tauri packaging and native `scripts/quickstart.sh` cold-start remain deferred; macOS `aof-hostd` companion is explicitly skipped. |

---

## 3. Planned Future Editions (`v2.0` & `v3.0` — Not Yet Implemented)

All future tiers build on the existing PostgreSQL-portable schema (`workspace_id`, composite keys, `version_no` CAS) and adapter `Protocol` seams ([Enterprise Evolution](../architecture/enterprise-evolution.md), [Deployment Editions](deployment-editions.md)):

| Edition | Target | Status | Planned Scope | Explicit Non-Goals | Exit Criteria |
| --- | --- | --- | --- | --- | --- |
| **Team Edition** | `v2.0` | **Planned** | PostgreSQL 16+ production deployment, Redis distributed locks/queues/SSE, S3/MinIO shared `ArtifactStore`, multi-user Workspace RBAC with true human separation of duties (SoD), multi-node execution/target pools, and TLS/mTLS for non-loopback companions. | Enterprise OIDC/SAML federation, KMS/Vault signing, Kubernetes ephemeral workers, SIEM. | **AC103–AC107** + populated SQLite→PostgreSQL migration drills. |
| **Enterprise Edition** | `v3.0` | **Planned** | Federated OIDC/SAML, Vault/KMS (managed evidence signing & key rotation), ephemeral per-run Kubernetes workers, HA clusters, immutable compliance export, SIEM, and Helm/ArgoCD delivery. | Divergent Enterprise-only domain codebase. | **AC108–AC111** + HA/DR & compliance drills. |
