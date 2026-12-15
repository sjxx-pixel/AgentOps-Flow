# Deployment editions

Developer Edition is the only edition that must be delivered and verified for v1. Team and Enterprise are documented evolution paths. All three use one domain codebase, with the same Access Context, Pipeline Run lifecycle, Gate Decision semantics, and Release history.

**Verification status.** Developer Edition `v1.0–v1.3` (`AC01–AC45`, including `< 2 GiB` idle memory measurements for `v1.0–v1.2`) has recorded verification evidence in [`docs/development/progress.md`](../development/progress.md) (with clean Docker Compose `v1.3` rebuild pending local Docker Desktop startup). Planned Developer milestones (`v1.4–v1.7`), Team Edition (`v2.0`), and Enterprise Edition (`v3.0`) remain **Not Yet Verified** until real automated and runtime evidence is recorded. All future Developer milestones (`v1.4–v1.7`) preserve the `< 2 GiB` idle RAM budget, zero mandatory vector DB or Redis, and offline deterministic operation.

| Boundary | Developer Edition · v1 delivery | Team Edition · documented evolution | Enterprise Edition · documented evolution |
|---|---|---|---|
| Control Plane | Single-machine Docker Compose. Bind management listeners to 127.0.0.1. Authenticate protected endpoints. | Replicated API behind authenticated team ingress. | HA Control Plane with failover, quotas per Workspace, and capacity isolation. |
| State and coordination | SQLite in WAL mode, short transactions, durable deployment mutex, single-replica SSE. | PostgreSQL 16+ for durable state. Redis for distributed locks and multi-replica SSE pub/sub. | HA PostgreSQL and Redis with recovery drills and bounded resource use. |
| Execution Plane | One Jenkins Controller with numExecutors=0 and isolated container agents. The default untrusted-eval pool runs CI, ephemeral-ASKPASS private Git checkout, and evaluation without a host Docker socket. The opt-in cd profile enables the trusted-cd pool for platform-owned delivery jobs (`MANAGED_IMAGE` & validated multi-container `REPO_COMPOSE`), external `entry_service` health checks, and single-target `REMOTE_SSH_COMPOSE` deployments. | Multi-node remote execution agents and managed multi-host SSH/Compose target pools with separate capacity and credentials. | Distributed workers provisioned dynamically on Kubernetes with Kubernetes/Helm/ArgoCD cluster rollout controllers and per-Workspace quotas. |
| Identity and ownership | LocalJwtIdentityAdapter authenticates the Principal. Bootstrap one default Workspace and resolve its actual workspace_id into every Access Context. | Multi-user Workspace RBAC with explicit membership and role checks. | Federated OIDC/SAML via IdentityProvider and centrally managed role mappings. |
| Secrets | LocalEncryptedSecretAdapter stores encrypted Credential values. APIs return masked references. | Shared SecretProvider accessible to authorized replicas. | Vault/KMS integration through SecretProvider with managed rotation. |
| Artifacts | LocalFsArtifactStore jails artifact paths. Persist reports and references across restarts. | S3/MinIO ArtifactStore shared by workers and replicas. | Object storage with retention controls and Workspace-scoped access. |
| Audit and telemetry | Persist immutable Audit Entries with Principal, Workspace, and correlation identifier. | Aggregate events across replicas under the same identifiers. | Immutable SIEM audit export and OpenTelemetry through ObservabilityProvider. |

## Developer release evidence

- Record the revision, OS, Compose and image versions, host memory, service list, and published ports. Bootstrap from empty volumes, authenticate without shared default credentials, then restart with the original volumes.
- After startup settles and with no active Pipeline Run or Release, sample all default profile containers together once a minute for five minutes. Record the maximum sum of Docker-reported memory usage. Pass below **2 GiB**. Include every always-on service and idle agent. Record host/VM overhead separately. Build and evaluation peaks are separate capacity measurements.
- Run a local Git Project through the official demo with dependencies pre-staged and external networking disabled. Retain JUnit, Case Results, the Gate Decision, Release digest, health outcome, and a Rollback record. Exercise the ownership boundary with two distinct Workspace IDs in integration tests.
- Attach results for the applicable [PRD acceptance criteria](prd.md) (`AC01–AC45` verified through `v1.3`; `AC46–AC111` & `PQA-01–PQA-20` planned for `v1.4–v3.0`) to the tested release revision. A topology diagram or a configured adapter alone cannot establish runtime behavior.

## Evolvable via adapter seams

Keep Workspace ownership in every core table using a non-null foreign key and composite Workspace lookup index. Derive scope from the Access Context on every domain call. Keep edition selection in deployment configuration and adapter wiring. A storage migration must preserve identifiers and the links from Dataset Version through Release.

Use portable SQLAlchemy types, named constraints, version counters on mutable aggregates, and Alembic migrations. Commit before external I/O and reconcile the result in a new transaction. CIEngine and DeploymentProvider preserve idempotency and token lookup as workers become distributed. Test lock ownership across lease expiry and worker failure before enabling Team deployments.

Promoting a future profile requires a tested composition of these seams. Team verification must demonstrate cross-replica lock exclusion, SSE recovery, RBAC isolation, and artifact access after failover. Enterprise verification adds federation, secret rotation, quota enforcement, immutable export, and Control Plane recovery. Neither profile is part of the v1 release gate.
