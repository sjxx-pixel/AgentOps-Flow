# Enterprise evolution

Phase 0 defines contracts on one codebase. The v1 foundations below are Developer edition design commitments. Mark a capability **Implemented** only after recording real automated or runtime verification for the named edition, configuration and acceptance checks in [CHANGELOG.md](../../CHANGELOG.md) and the [roadmap](../product/roadmap.md). A provider interface alone establishes no operational capability.

## Multi-Workspace to true multi-tenancy

- **Current Implementation Status** — Not Yet Verified
- **Existing Architectural Foundation in v1** — Workspace ownership, Access Context, composite lookup indexes and role checks on each domain operation.
- **Subsequent Extension Mechanism** — Add Workspace provisioning, membership lifecycle, quotas, PostgreSQL RLS and per-Workspace network and worker policies.
- **Potential Technical Risks** — Background identities, shared caches and pooled database connections can leak ownership across requests.
- **Data Migration Required?** — Yes. Backfill membership and isolation policy from verified Workspace ownership. Reject orphaned records before enforcing policy.
- **Breaking Changes?** — Existing clients with implicit selection must explicitly select a Workspace when a Principal has several memberships.
- **Verification & Acceptance Criteria** — Exercise equal-role Principals across every resource, stream, artifact and worker network. Verify isolation after database connection reuse.

## SQLite to PostgreSQL HA

- **Current Implementation Status** — Not Yet Verified
- **Existing Architectural Foundation in v1** — SQLAlchemy 2.x, named constraints, UTC timestamps, fixed-point metrics, standard JSON, Alembic and versioned aggregates.
- **Subsequent Extension Mechanism** — Select a PostgreSQL engine and managed HA topology through deployment configuration. Keep domain transactions portable.
- **Potential Technical Risks** — Timezone normalization, numeric rounding, lock behavior and failover during commit can change outcomes.
- **Data Migration Required?** — Yes. Quiesce writes, export a consistent snapshot, migrate schema, import in dependency order and verify counts, ownership, checksums and sequence state before cutover.
- **Breaking Changes?** — None at the domain API. Operators must provision a database endpoint and backup policy.
- **Verification & Acceptance Criteria** — Run migrations and concurrency suites on both engines. Restore backup, fail over during dispatch and confirm one command identity and consistent state.

## In-process reconciler to distributed queue

- **Current Implementation Status** — Not Yet Verified
- **Existing Architectural Foundation in v1** — Durable command intent, client_run_token, idempotency uniqueness and version-checked transitions permit replay after process loss.
- **Subsequent Extension Mechanism** — Publish committed work through a transactional outbox to a Redis-backed distributed queue. Workers claim by Workspace and re-read durable state.
- **Potential Technical Risks** — Duplicate delivery, lost acknowledgements and stale owners can duplicate external side effects.
- **Data Migration Required?** — No. Seed pending work from durable non-terminal records and switch claim ownership after draining the local reconciler.
- **Breaking Changes?** — None at command or status APIs.
- **Verification & Acceptance Criteria** — Kill workers before dispatch and after external acceptance. Replay duplicate messages and confirm one effective action and no lost intent.

## Single Jenkins to multi-node and Kubernetes dynamic workers

- **Current Implementation Status** — Not Yet Verified
- **Existing Architectural Foundation in v1** — CIEngine owns queue/build translation. Separate untrusted-eval and trusted-cd identities and immutable execution tokens define trust.
- **Subsequent Extension Mechanism** — Add pool selection, controller identity and ephemeral Kubernetes worker provisioning behind CIEngine.
- **Potential Technical Risks** — Build numbers collide across controllers. Ephemeral workers can lose logs or inherit excess permissions.
- **Data Migration Required?** — Yes. Associate historical external execution references with their original controller before enabling additional controllers.
- **Breaking Changes?** — None for Pipeline Run IDs. External references must include controller identity.
- **Verification & Acceptance Criteria** — Run jobs on two pools with identical build numbers, evict an agent, recover logs and demonstrate that untrusted jobs cannot target CD workers.

## LocalFs to S3 ArtifactStore

- **Current Implementation Status** — Not Yet Verified
- **Existing Architectural Foundation in v1** — ArtifactStore resolves Workspace-owned logical artifact references independently of local paths.
- **Subsequent Extension Mechanism** — Introduce an S3 adapter with scoped object keys, authenticated downloads and lifecycle policy.
- **Potential Technical Risks** — Partial uploads, stale signed URLs or incorrect object policies can expose or lose artifacts.
- **Data Migration Required?** — Yes. Copy by logical ID, verify size and checksum, enable fallback reads during cutover and retire old storage after verification.
- **Breaking Changes?** — None for logical artifact IDs. Direct filesystem consumers must use ArtifactStore.
- **Verification & Acceptance Criteria** — Download historical and new artifacts, interrupt and resume copying, verify hashes and deny cross-Workspace reads.

## LocalEncrypted to Vault/KMS SecretProvider

- **Current Implementation Status** — Not Yet Verified
- **Existing Architectural Foundation in v1** — SecretProvider resolves opaque Workspace Credential references and keeps plaintext out of DTOs.
- **Subsequent Extension Mechanism** — Add secret version and key resolution behind SecretProvider. Bind provider access to the operation's Workspace.
- **Potential Technical Risks** — Rotation races, provider outages and broad service identities can expose credentials or interrupt active executions.
- **Data Migration Required?** — Yes. Re-encrypt or import into the new provider under restricted access. Verify reference resolution before disabling old keys.
- **Breaking Changes?** — None for Credential IDs or masked API responses.
- **Verification & Acceptance Criteria** — Exercise rotation during active use, provider outage, access denial and recovery. Scan persisted logs and responses for canaries.

## LocalJwt to OIDC/SAML and granular RBAC

- **Current Implementation Status** — Not Yet Verified
- **Existing Architectural Foundation in v1** — IdentityProvider maps a Principal to Access Context. Domain methods enforce permissions independently of authentication transport.
- **Subsequent Extension Mechanism** — Map immutable issuer/subject identifiers and validated federation assertions to local Principals, memberships and scoped permissions.
- **Potential Technical Risks** — Subject collisions, stale group membership and incorrect claim trust can elevate privileges.
- **Data Migration Required?** — Yes. Link existing Principals and audit identities under administrator review. Validate role mappings before enabling federated login.
- **Breaking Changes?** — Federated users acquire and refresh sessions via a new login flow.
- **Verification & Acceptance Criteria** — Test issuer and audience rejection, group revocation, equal names across issuers and denial of unauthorized Gate Waivers.

## Structured logs to OpenTelemetry/Prometheus/SIEM

- **Current Implementation Status** — Not Yet Verified
- **Existing Architectural Foundation in v1** — Correlation IDs, redacted structured events, immutable Audit Entries and ObservabilityProvider separate event production from export.
- **Subsequent Extension Mechanism** — Add trace propagation, bounded-cardinality metrics and buffered SIEM export behind ObservabilityProvider.
- **Potential Technical Risks** — High-cardinality labels, redaction gaps and exporter backpressure can leak data or stall command processing.
- **Data Migration Required?** — No. Start exporting new events at cutover and retain existing Audit Entries under their retention policy.
- **Breaking Changes?** — None for application APIs.
- **Verification & Acceptance Criteria** — Trace a Pipeline Run across dispatch and reconciliation. Saturate and disconnect exporters, verify commands progress and exported payloads remain redacted.

## Parallel/statistical AI evaluation and caching

- **Current Implementation Status** — **Developer v1.3 Single-Node Implemented & Unit/Audit Verified** (`AC38–AC40`, case-level `ThreadPoolExecutor`, `strict-v1` multi-trial aggregation, Control Plane safe cache; see [CHANGELOG.md](../../CHANGELOG.md)); **`v1.4-A` Audited (`0e2d7d8`) & `v1.4-B` Control-Plane Foundations Implemented (`fb906b9`, `Alembic 0004–0007`) with Stage 1 Verifier Worker & External QA Deferred/Blocked**; **Knowledge Snapshot & Cache v2 Knowledge Invalidation Planned (`v1.6`, [ADR-0009](../decisions/0009-external-knowledge-connectors-and-governed-test-generation.md), [ADR-0016](../decisions/0016-agent-workflow-architecture-and-roadmap-realignment.md))**; **Distributed Multi-Node Team Evaluation Not Yet Verified (`v2.0`)**.
- **Existing Architectural Foundation in v1** — EvalProvider, immutable Dataset Version hashes, per-case Case Results, evaluator configuration, Control Plane evaluation cache, and deterministic Gate Decisions define replay inputs.
- **Subsequent Extension Mechanism** — `v1.4-A/B` hardens execution authority, adds independent observation/attestation, `MetricRegistry`, and Project-level Judge Calibration; `v1.6` completes Cache Key v2 knowledge invalidation (binding `reference_knowledge_sha256`, `runtime_knowledge_sha256`, and `retrieval_config_sha256`); `v2.0` scales execution partitioning and caching across distributed workers and Redis within Workspace and egress boundaries.
- **Potential Technical Risks** — Nondeterministic models, stale cache keys (e.g., external knowledge/retrieval drift), partial samples, and uncalibrated Judges can make Baseline deltas misleading.
- **Data Migration Required?** — Yes (`Alembic 0003–0007` completed through `v1.4-B` Control Plane; `Alembic 0008+` planned for `v1.5–v1.7`). Leave unknown historic fields conservatively tagged (`LEGACY`/`UNVERIFIED`) and restrict Comparability.
- **Breaking Changes?** — None for existing records. New statistical/calibration policies require explicit selection and versioning.
- **Verification & Acceptance Criteria** — Developer `v1.3` verified serial/parallel equivalence, invalidation, cross-Workspace isolation, and missing-trial `ERROR` (`AC38–AC40`); `v1.4-A` audited `AC46–AC53`; `v1.4-B` full qualification (`AC54–AC76`, `PQA-01–PQA-20`) remains gated on Stage 1 Verifier Worker & Wave Q3; `v1.6` adds `AC77–AC94`; `v2.0` adds distributed replica verification (`AC103–AC107`).

## Single-host / SSH Compose (`REPO_COMPOSE`) to Multi-host Pools and Kubernetes/Helm (`Enterprise`)

- **Current Implementation Status** — **`MANAGED_IMAGE` Verified in Developer v1.0** (`AC15–AC18`); **`REPO_COMPOSE` + `REMOTE_SSH_COMPOSE` Verified Live in Developer v1.1** (`Phase 6`, `AC21–AC27`, [ADR-0006](../decisions/0006-repo-compose-ssh-delivery-and-webhooks.md)); **`v1.4-A` Protected Delivery & Immutable Snapshots Audited (`0e2d7d8`, [ADR-0012](../decisions/0012-protected-delivery-and-executable-provenance.md)); `v1.4-B` `sut_artifact_sha256` End-to-End Binding Deferred with Stage 1 Verifier Worker**; **Team Multi-Host Pools & Enterprise Kubernetes/Helm Not Yet Verified (`v2.0–v3.0`)**.
- **Existing Architectural Foundation in v1** — `DeploymentProvider` (`start / find / observe`), versioned `DeploymentEnvironment` CAS mutex, gate re-verification, `SecretProvider`-sealed `.env` & SSH credentials, and bidirectional `Release` lineage decouple domain release governance from container runtime details.
- **Subsequent Extension Mechanism** — Team Edition adds host-pool scheduling and shared S3 release bundle caching behind `DeploymentProvider`; Enterprise Edition adds a `KubernetesHelmDeploymentAdapter` (or ArgoCD sync adapter) mapping `entry_service` probes and encrypted secret bundles to Kubernetes ReadinessProbes and KMS-backed ExternalSecrets without modifying `domains/deployments/`.
- **Potential Technical Risks** — Drift between repository Compose manifests and cluster Helm charts, host bind-mount dependencies when migrating stateful local AI models to shared cluster storage, and SSH key lifecycle management across multiple hosts.
- **Data Migration Required?** — No breaking migration; `target_type` and `deploy_mode` discriminate `LOCAL_COMPOSE`, `REMOTE_SSH_COMPOSE`, and future `KUBERNETES_HELM` targets on the same `deployment_environments` table.
- **Breaking Changes?** — None for existing `MANAGED_IMAGE` or `REPO_COMPOSE` environments.
- **Verification & Acceptance Criteria** — Verify multi-container `REPO_COMPOSE` and `REMOTE_SSH_COMPOSE` deployment, external `entry_service` probe (`nginx`/non-Python compatible), encrypted `.env` redaction, host model/storage bind-mount preservation, and commit-snapshot Rollback (`AC21–AC26`).
