# AgentOpsFlow system design

## Deployment topology

The Developer edition design pairs a modular monolith Control Plane with an isolated Execution Plane. FastAPI owns authorization, configuration, transitions, Quality Gate Policy, Audit Entries and report aggregation. SQLAlchemy 2.x maps domain state to SQLite in WAL mode on a persistent local volume. Alembic owns schema changes. Vue 3, TypeScript and Element Plus implement the browser UI. ECharts consumes typed comparison and reporting data from the API.

```mermaid
flowchart LR
  UI["Vue 3 browser UI"] --> API["FastAPI (Control Plane)"]
  API --> DB["SQLAlchemy 2.x (SQLite in Developer edition)"]
  API --> Store["Workspace Artifact Store"]
  API --> Git["Git provider metadata API"]
  API --> J["Jenkins LTS Controller (JCasC)"]
  A["Isolated inbound Build/Eval Agents"] -->|outbound agent connection| J
  A -->|checkout| Git
  A -->|publish reports| J
  J --> D["Trusted isolated deployment agent"]
  D --> T["Target staging demo"]
```

| Service | Default published binding | .env override (host port) |
|---|---|---|
| Frontend | 127.0.0.1:15173 | FRONTEND_PORT |
| Backend API | 127.0.0.1:18000 | BACKEND_PORT |
| Jenkins Controller | 127.0.0.1:18080 | JENKINS_PORT |
| Target staging demo | 127.0.0.1:19000 | STAGING_PORT |

Set host binding with `BIND_HOST` (default `127.0.0.1`). Compose service-to-service calls use private service names. The host ports avoid common collisions on 5173 and 8080. Standardize Python containers on `python:3.12-slim` for binary wheel compatibility independent of host Python. Keep pure-Python backend code compatible with Python 3.12+. Jenkins LTS uses its own controller runtime. JCasC configures authentication, zero controller executors, agent labels and trusted job definitions. Bootstrap one Workspace and a one-time administrator secret at installation. Resolve its actual Workspace ID through verified membership. Inbound agents connect over the private network.

Run one API process and one in-process periodic reconciliation loop in Developer edition. Persist command intent, tokens, locks and observed progress in SQL so process loss delays polling without losing work. Developer edition has no Redis or Celery dependency. Checkout, lint, unit/integration tests, Agent Eval, image builds, deployment, smoke tests and health verification run on execution targets. Keep untrusted build workers isolated from deployment workers, the host Docker socket, controller credentials and Control Plane persistence. Pass only stage-scoped credentials to trusted steps. User-controlled Jenkinsfiles require the same isolation and cannot authorize a protected Release.

## Code ownership

Under `backend/` the package layout is:

```text
app/core/       generic technical primitives only (config, AccessContext, DB scoping, composition root, normalized errors, idempotency, redaction, crypto/stats) — no domain business policy
app/models/     portable SQLAlchemy mappings and named constraints (write ownership strictly per owning domain)
app/schemas/    Pydantic request, response and boundary value types
app/api/        HTTP, SSE and authentication dependencies
app/domains/
  workspaces/   membership, role checks, Credentials and Workspace settings
  audit/        append and query immutable Audit Entries (sole write path via audit.append)
  projects/     Git references, detection and confirmed Stack Profiles
  pipelines/    Pipeline Blueprint revisions, PipelineRun state machine & orchestration, local SDK run coordination (`local_eval.py`), CI dispatch/reconciliation, logs and webhooks
  evaluations/  immutable Dataset Versions, EvalExecution attestation, unified report ingestion, local SDK submission (`local_sdk.py`), vendor-neutral failure log preview & staging (`failure_flywheel.py`), metric registry & derived status, citation 3-state outcome, and Baseline self-validity
  quality_gates/ compiled Gate Policy, policy-level eligibility, deterministic GateEngine, case-by-case diff & gate attribution (`case_diff.py`), Gate Decisions, Gate Waivers and Gate Human Reviews
  deployments/  Deployment Environment mutex, Release/Rollback lifecycle, live delivery re-verification and delivery-specific automation/release authority
  diagnostics/  verified facts, hypotheses and evidence references
  remediations/ bounded patch guard, proposals and verification replay orchestration
app/adapters/
  git/  ci/  eval/  deploy/  secrets/  artifacts/  identity/
  observability/ (Langfuse pure-httpx adapter + OTLP/OpenInference/JSONL `trace_import.py`)  detector/  generator/  llm/
sdk/
  python/       zero-dependency `aof-eval-sdk` + `aof eval` / `aof import-failures` CLI
  typescript/   zero-dependency `@agentopsflow/eval-sdk` + `aof-eval` CLI
```

Each domain exposes typed operations taking `ctx: AccessContext` first and owns invariants, SQLAlchemy Session use and injected Protocols. API handlers validate transport input, resolve Access Context, call one operation and serialize its result. Keeping queries next to their invariants avoids shallow `repositories/` and `modules/` pass-throughs. Cross-domain imports stay strictly acyclic (`audit` / `workspaces` / `projects` <- `evaluations` <- `quality_gates` <- `deployments` <- `pipelines`), forbid cross-domain private (`_`) calls, and preserve single aggregate write ownership across shared short DB transactions (with live re-verification preserved across trust boundaries). The periodic reconciliation tick (`reconcile_once`) belongs at the application composition root so each domain reconciler owns only its own aggregates. Wire concrete implementations in the composition root only for active features. Domains consume typed values and normalized failures. Jenkins XML, Docker flags, SQLite pragmas, DeepEval internals and vendor SDK types stay behind adapters.

## Adapter contracts

The following synchronous Python interfaces describe bounded calls. The API schedules blocking I/O outside its async event loop. Each method either returns its declared result or raises a normalized adapter error. `ctx` carries Principal, verified Workspace, role and correlation ID. Value objects are immutable, Workspace-bound where they reference resources. `JsonObject` is a string-keyed object of JSON values. `str` identifiers reference persisted IDs unless described as external references.

```python
class GitProvider(Protocol):
    def test_connection(self, ctx: AccessContext, repo: RepoRef) -> ConnectionStatus: ...
    def branches(self, ctx: AccessContext, repo: RepoRef, page: PageRequest) -> Page[Branch]: ...
    def commits(self, ctx: AccessContext, repo: RepoRef, branch: str, page: PageRequest) -> Page[Commit]: ...
    def manifests(self, ctx: AccessContext, repo: RepoRef, sha: str) -> tuple[SourceFile, ...]: ...

class CIEngine(Protocol):
    def dispatch(self, ctx: AccessContext, spec: ExecutionSpec, client_run_token: str) -> ExecutionRef: ...
    def find(self, ctx: AccessContext, client_run_token: str) -> LookupResult: ...
    def observe(self, ctx: AccessContext, ref: ExecutionRef) -> ExecutionSnapshot: ...
    def cancel(self, ctx: AccessContext, ref: ExecutionRef) -> None: ...
    def logs(self, ctx: AccessContext, ref: ExecutionRef, offset: int) -> LogPage: ...
    def report(self, ctx: AccessContext, ref: ExecutionRef, name: str) -> BinaryIO: ...

class EvalProvider(Protocol):
    def import_report(self, ctx: AccessContext, source: BinaryIO, binding: EvalBinding) -> EvalReport: ...

class DeploymentProvider(Protocol):
    def start(self, ctx: AccessContext, spec: ReleaseSpec, client_run_token: str) -> ExecutionRef: ...
    def find(self, ctx: AccessContext, client_run_token: str) -> LookupResult: ...
    def observe(self, ctx: AccessContext, ref: ExecutionRef) -> DeploymentSnapshot: ...

class SecretProvider(Protocol):
    def seal(self, ctx: AccessContext, credential_id: str, value: SecretBytes) -> SealedSecret: ...
    def open(self, ctx: AccessContext, credential_id: str, sealed: SealedSecret) -> SecretBytes: ...

class ArtifactStore(Protocol):
    def put(self, ctx: AccessContext, content: BinaryIO, sha256: str) -> ArtifactRef: ...
    def read(self, ctx: AccessContext, ref: ArtifactRef) -> BinaryIO: ...

class IdentityProvider(Protocol):
    def login(self, workspace_id: str, proof: LoginProof) -> TokenGrant: ...
    def verify(self, bearer: SecretBytes) -> Principal: ...

class ObservabilityProvider(Protocol):
    def emit(self, ctx: AccessContext, event: RedactedEvent) -> None: ...

class ProjectDetector(Protocol):
    def detect(self, ctx: AccessContext, files: tuple[SourceFile, ...]) -> StackProfile: ...

class PipelineGenerator(Protocol):
    def render(self, ctx: AccessContext, spec: BlueprintSpec) -> RenderedBlueprint: ...

class LLMProvider(Protocol):
    def diagnose(self, ctx: AccessContext, evidence: DiagnosticInput, policy: EgressPolicy) -> DiagnosticSuggestions: ...
```

`RepoRef` contains a validated provider URL and optional Credential ID. Branch and Commit records contain name/head SHA and SHA/subject/time respectively. SourceFile contains a jailed relative path and bounded bytes. ExecutionSpec pins Project, commit, Pipeline Blueprint revision and stage parameters. ExecutionRef contains controller identity, token, queue ID and nullable build number. LookupResult distinguishes found, definitively absent and unknown. ExecutionSnapshot contains observed status, Stage Executions and timings. LogPage contains bytes and the next provider cursor. Report names are selected from a server allowlist. EvalBinding fixes Pipeline Run, Dataset Version and trial. EvalReport has the exact [wire contract](data-model.md#evaluation-result-wire-contract).

ReleaseSpec pins Release ID, environment, healthy Rollback target when applicable, and immutable image identity. DeploymentSnapshot adds smoke and health evidence to execution status. SealedSecret contains ciphertext and key version. ArtifactRef contains Workspace, content digest, byte size and opaque storage key. TokenGrant contains a short-lived bearer and expiry. RedactedEvent contains event ID, name, timestamp and allowlisted attributes. StackProfile returns languages, frameworks, package managers, test runners, container manifests and per-finding path evidence. BlueprintSpec contains validated stages and Jenkinsfile mode. RenderedBlueprint contains stage config and rendered text. DiagnosticInput separates verified facts from quoted untrusted evidence. EgressPolicy records destination class and effective dataset permissions. DiagnosticSuggestions contains hypotheses, recommended fixes and suggested cases only.

| Protocol | Responsibility, idempotency and security boundary | Normalized errors | Developer design | Future Team/Enterprise seam |
|---|---|---|---|---|
| GitProvider | Read metadata and bounded manifests at pinned SHA. Repeatable reads at that SHA. Validate URL, DNS and redirect destinations against approved hosts/networks. Scope Credential to repository. | Denied, Missing, Invalid, Unavailable | GitHub/Gitee HTTP APIs and bounded reads from an operator-registered local Git mirror for offline use | managed code host |
| CIEngine | Submit trusted job, poll queue/build and read report/log pages. Reconcile token across queue and build history. Cancel is repeatable. Restrict job, artifact paths and credential scope. | Denied, Missing, Conflict, Invalid, Unavailable, UnknownOutcome | Jenkins LTS HTTP | other CI engine |
| EvalProvider | Parse bounded streams without loading evaluator code. Check binding, hashes and complete Case Result set. Re-import same report by digest. | Invalid, Conflict, Denied | unified JSON/JSONL importer for deterministic, DeepEval and custom agent output | managed evaluation service importer |
| DeploymentProvider | Submit trusted worker operation, reconcile token, verify health. Pin image and environment. Keep data volumes on Rollback. | Denied, Conflict, Invalid, Unavailable, UnknownOutcome | Jenkins-backed Docker Compose deployment | cluster rollout controller |
| SecretProvider | Encrypt/decrypt in trusted memory with authenticated Workspace and Credential ID. Fresh nonce per seal. Persist a single result per Credential revision. Keep master key outside database. | Denied, Invalid, Unavailable | LocalEncryptedSecretAdapter with protected installation key | KMS or vault |
| ArtifactStore | Verify hash while streaming, publish atomically by Workspace and digest. Reject traversal and symlink escapes. Authorize every read. | Invalid, Denied, Missing, Unavailable | LocalFsArtifactStore on jailed local volume | object storage |
| IdentityProvider | Verify password hash, issue expiring grant, validate bearer and expiry on each use. Login may issue a fresh token. Resolve membership separately for each request. | Denied, Unavailable | LocalJwtIdentityAdapter with salted password hashes | OIDC/SSO |
| ObservabilityProvider | Correlate redacted telemetry. Consumers deduplicate repeated event IDs. Bound attribute size. Audit Entries persist transactionally independent of telemetry. | Invalid, Unavailable | local structured logs | OpenTelemetry exporter |
| ProjectDetector | Pure inspection in stable path order. At most 64 manifest/source files, each ≤ 256 KiB. Enforce bounds before download/decode, skip symlinks and record truncation. Never import source. | Invalid | rule-based detector | additional language rules |
| PipelineGenerator | Deterministic rendering from validated stages, typed parameters and pinned template revision. Quote literals, allowlist steps and prevent repository input from enabling protected jobs. | Invalid, Denied | versioned Jenkinsfile templates | other engine templates |
| LLMProvider | Optional advisory diagnosis. Redact and delimit untrusted logs, code and diffs. Enforce egress before sending. Cache successful responses by input/config digest per Workspace. No automatic retry of ambiguous paid calls. | Denied, Invalid, Unavailable, UnknownOutcome | optional configured model endpoint | managed model gateway |

Denied covers authentication, authorization and egress refusal. Missing identifies an absent referenced resource. Invalid covers malformed, oversized or unverifiable input. Conflict identifies inconsistent duplicate operations. Unavailable indicates dependency failure. UnknownOutcome means a side effect might already have occurred. Adapter errors carry safe classifications and correlation IDs. Never serialize provider responses or secret bytes into errors.

## Dispatch and protection

The composition root binds the local JWT identity, encrypted secret store, filesystem artifact store and Jenkins adapters for the Developer profile. Team and Enterprise entries in the matrix are extension points. The [execution model](execution-model.md) defines transition guards and Jenkins observations. The [security boundaries](security-boundaries.md) govern calls crossing trust zones.

For example, `POST /projects/{id}/runs` resolves Access Context in the API. The pipelines domain verifies the Project, Pipeline Blueprint revision and current policy in that Workspace and commits a CREATED Pipeline Run with its idempotency record. The reconciler uses a scoped machine Access Context to win the versioned TRIGGERING transition, commits, and calls CIEngine.dispatch. A correlated acknowledgement advances the run to QUEUED in a new transaction. UnknownOutcome starts token lookup. The original HTTP acceptance remains replayable through either outcome.

1. Authenticate, authorize the Workspace operation, validate references, reserve the idempotency key and create the intent, client_run_token and Audit Entry in one short transaction. For Release and Rollback, claim the Deployment Environment atomically with the decision to start execution. A Release awaiting manual approval claims it on approval.
2. Commit before external I/O. Submit or reconcile using the persisted token, then open a new scoped transaction, apply the legal transition with optimistic concurrency and commit. Poll outstanding intents after restart. An ambiguous submission stays pending while lookup is unknown. Redispatch requires proof of absence and exclusive dispatch ownership. A provider unable to prove absence requires operator reconciliation.
3. Workers return test artifacts and evaluation reports. Validate size, binding, dataset egress and evidence before import. Deterministic paths work without an LLM. External evaluation requires explicit dataset permission and a configured model. Enforce this on the execution worker through network isolation and controlled credentials as well as at scheduling time.
4. The pure GateEngine evaluates a fixed policy and immutable evidence. Persist its five-state decision before allowing a protected stage. FAIL and ERROR block. A permitted human Gate Waiver can override FAIL or WARNING and leaves the decision immutable. A policy may also block WARNING. Only trusted deployment workers in the opt-in cd profile can access target credentials. Finalize health, advance the healthy pointer and release the mutex in a short owner-checked transaction.

---

## Long-term target architecture & DDD strategic design (`v1.5–v1.7`, Planned — [ADR-0016](../decisions/0016-agent-workflow-architecture-and-roadmap-realignment.md))

> **Boundary note:** Sections above document the delivered `v1.0–v1.4.0-preview.1` architecture (`9` domains, `fb906b9` / `6e56dac`). This section defines the planned `v1.5–v1.7` target architecture and DDD Context Map. **Do not pre-create empty domain modules, placeholder adapters, or schema tables** until the corresponding milestone is authorized for implementation.

### Target deployment topology (Docker Control Plane + Optional Outbound Native Companion)

```mermaid
flowchart TB
  UI["Vue 3 Console (Existing Workbench)"]

  subgraph Docker["Docker Compose (Primary Platform Topology)"]
    API["FastAPI Control Plane\n(11 Modular Domains + Composition Root)"]
    DB[("SQLite WAL / PostgreSQL")]
    Store["Workspace Artifact Store"]
    J["Jenkins LTS Controller\n(0 Executors · JCasC)"]
    CI["Untrusted CI / Eval Worker\n(SUT · no docker.sock)"]
    VER["Dedicated Linux Verifier Worker\n(v1.6-B On-Demand · Verifier-Only Ed25519 Key)"]
    CD["Trusted CD Worker\n(opt-in cd profile)"]
  end

  subgraph Native["Native Developer Host (v1.5 Opt-In · 0 Extra Containers)"]
    HOST["Optional aof-hostd Companion\n(<= 64 MiB RSS · Paired Device Identity)"]
    ROOT["User-Authorized Project Roots\n(Bounded Discovery Only)"]
    SVC["Confirmed Development Services\n(Typed Profiles · shell=False · PortLease)"]
  end

  subgraph External["External / Isolated Integrations (v1.6–v1.7 Opt-In)"]
    KNOW["Read-Only Knowledge Sources\n(Files / HTTP / Milvus REST / MySQL Views)"]
    CLI["Sandboxed External Coding CLI\n(Disposable Copy · Patch Output Only)"]
  end

  UI --> API
  API --> DB
  API --> Store
  API --> J
  J --> CI
  J --> CD
  API -.->|"v1.6-B EvalExecution challenge & verifier-only refs"| VER
  VER -.->|"Independent SUT observation & signed Wire v2"| API
  HOST -->|"Authenticated outbound polling / observations\n(published 127.0.0.1 loopback API)"| API
  HOST --> ROOT
  HOST --> SVC
  API -.->|"v1.6-A KnowledgeConnector (read-only)"| KNOW
  API -.->|"v1.7 Sandboxed Remediation Adapter"| CLI
```

**Host ↔ Docker Architecture Selection ([ADR-0013](../decisions/0013-local-dev-workspace-runtime-boundary.md)):**
- **Rejected:** Mounting arbitrary host paths or `/var/run/docker.sock` into the backend container (breaks Windows/macOS Docker VM boundaries and violates Control Plane isolation).
- **Avoided as default:** Mandatory inbound host daemon (forces `host.docker.internal` / Linux `host-gateway` / firewall configuration on every install).
- **Retained for platform dev only:** Native `scripts/launch_platform.py --local` mode (lacks full Jenkins/container isolation parity).
- **Recommended (`v1.5`):** Keep Docker Compose as the primary topology and introduce an **opt-in outbound native companion (`aof-hostd`)** that connects outbound to the Control Plane's published `127.0.0.1` API—working uniformly on Windows, macOS, and Linux with zero container-to-host networking hacks, zero backend host mounts, and zero extra containers. Ship Windows-native (`Win32 Job Objects` + `GetProcessTimes`) first; certify Linux (`cgroup v2`/PGID) and macOS (POSIX PGID) separately on real runtime evidence.

### Current vs. target DDD Context Map & acyclic domain DAG

The delivered baseline (`backend/tests/test_domain_boundaries.py`, Stage 3–4 accepted at `fb906b9`) contains **9 domains** (`audit`, `workspaces`, `projects`, `evaluations`, `quality_gates`, `deployments`, `pipelines`, `diagnostics`, `remediations`). The target architecture adds **only 2 domains progressively** (`local_workspace` in `v1.5`, `knowledge` in `v1.6`) for **11 bounded contexts total** (`36` permitted directed edges, **0 cycles**, **0 cross-domain reconciler imports**, **0 new private cross-domain imports**):

```mermaid
flowchart BT
  subgraph Existing["Existing 9 Domains (Delivered Baseline)"]
    A["audit"]
    W["workspaces"]
    P["projects"]
    E["evaluations\n(+ v1.6 EvaluationCandidate)"]
    Q["quality_gates"]
    D["deployments"]
    PI["pipelines"]
    DI["diagnostics"]
    R["remediations"]
  end

  subgraph Planned["Progressive Additions (2 Domains Only)"]
    L["local_workspace\n(v1.5 Planned)"]
    K["knowledge\n(v1.6 Planned)"]
  end

  subgraph AppBoundary["Application Composition Boundary (Read / Tick Only)"]
    REC["app/reconciliation.py\n(Existing + v1.5 local runtime sweep)"]
    CTX["app/project_context.py\n(v1.5 minimal -> v1.6 full ProjectContextReader)"]
  end

  W --> A
  P --> W
  L --> P
  K --> P
  E --> K
  E --> P
  Q --> E
  D --> Q
  PI --> D
  DI --> PI
  R --> DI
  R --> E
  R --> Q
```

*(Diagram shows primary spine for readability; exact target allowlist mirrors `ALLOWED_DOMAIN_DEPS` below.)*

**Explicitly rejected domain splits (Anti-Over-Engineering):**
- **`test_assets` and `playbooks` stay out of separate domains:** `EvaluationCandidate` approval and `evaluations/datasets.py:publish()` enforce one indivisible ground-truth publication invariant across generation, import, failure promotion, and agent APIs; **Evaluation Playbooks** are immutable, source-attributed static assets (`templates/evaluations/playbooks/` + optional Workspace-approved Artifact Store digests — zero new DB domain, zero RAG, zero fine-tuning, zero dynamic plugin loader).
- **`agent_memory` is not a separate domain:** SQL-first contextual notes (`project_context_notes` in `projects`) + read-only cross-domain composition in `backend/app/project_context.py` (mirroring `backend/app/reconciliation.py` so `projects` never acquires upward imports).
- **No `supervisor`, `test_agent`, `judge_agent`, `repair_agent`, or `expert_agent` domains:** Agents are **workflow execution roles**, never Bounded Contexts.

### Target domain responsibility, aggregate write ownership & dependency matrix

| Domain | Stage | Aggregate Write Ownership | Public Capabilities | Permitted Domain Dependencies (`ALLOWED_DOMAIN_DEPS`) |
|---|---|---|---|---|
| `audit` | Existing | `AuditEntry` | `append()` | *(none)* |
| `workspaces` | Existing | `Workspace`, `User`, `WorkspaceMembership`, `Credential`, Workspace settings | `membership.resolve()`, `Governance`, credential access | `audit` |
| `projects` | Existing (+ `v1.5` optional Git / `v1.6` notes) | `Project`, optional Git binding (`LOCAL_ONLY`/`GIT_BOUND`), commit-pinned `StackProfile` & overrides, reviewed `project_context_notes` (`v1.6`) | `Projects.create/get/patch/detect`, `load_project`, audited Git attachment (`v1.5`) | `audit`, `workspaces` |
| `local_workspace` | **Planned `v1.5`** | `DevelopmentHost`, `AuthorizedRoot`, `LocalProjectBinding`, `DevelopmentService`, `DevelopmentRuntime`, `PortLease` | Pair host, register/revoke root, discover, bind, confirm service, start/stop/restart, observe, reconcile | `audit`, `workspaces`, `projects` |
| `knowledge` | **Planned `v1.6`** | `KnowledgeSource`, `KnowledgeSnapshot`, scope & cumulative read-budget records | Negotiate 12 capabilities, acquire immutable snapshot (`T1–T5`), verify freshness, authorize evidence refs | `audit`, `workspaces`, `projects` |
| `evaluations` | Existing (+ `v1.6` candidates & knowledge bindings) | `EvalDataset`, `EvalDatasetVersion`, `EvalCase`, `EvaluationCandidate` (`v1.6`), `EvalExecution`, `EvalRun`, `EvalCaseResult`, `EvalCallRecord`, `JudgeCalibration` | Publish/approve datasets, ingest evidence, derive metrics, verify citations, validate Baselines & calibration | `audit`, `workspaces`, `projects`, `knowledge` *(added in `v1.6`)* |
| `quality_gates` | Existing | `QualityGatePolicy`, `QualityGateDecision`, `GateWaiver`, `GateHumanReview` | Compile policy, evaluate 5-state gate, adjudicate reviews, verify policy eligibility | `audit`, `projects`, `evaluations` |
| `deployments` | Existing | `DeploymentEnvironment`, `Release`, rollback lifecycle | Acquire/renew/fence CAS mutex, create/approve/recover Release, recheck delivery authority | `audit`, `workspaces`, `projects`, `evaluations`, `quality_gates` |
| `pipelines` | Existing (+ `v1.6` frozen test-plan inputs) | `PipelineBlueprint`, `PipelineRun`, `StageExecution`, redacted log journal | Preview, confirm, trigger, cancel, observe, advance, create `REMEDIATION` verification runs | `audit`, `workspaces`, `projects`, `evaluations`, `quality_gates`, `deployments` |
| `diagnostics` | Existing (+ `v1.6` transitive egress) | `DiagnosticReport` & human feedback | Collect authorized evidence, classify failures, produce structured suggestions | `audit`, `projects`, `pipelines` |
| `remediations` | Existing (+ `v1.7` `RT-02`/`RT-05` & attempt budget) | `RemediationProposal`, patch validation/approval, verification linkage, automated single-attempt ledger (`v1.7`) | Propose, validate via `patch_guard`, verify, observe, approve/reject/cancel | `audit`, `projects`, `evaluations`, `quality_gates`, `pipelines`, `diagnostics` |

**Hard exclusion invariants:** `projects` never imports `local_workspace`; `knowledge` never imports `evaluations`; `evaluations` never imports `quality_gates`; `pipelines` never imports `remediations`; domain reconcilers never import each other; `app/core/` never imports `app/domains/`; the sole legacy private import (`remediations/proposals.py -> diagnostics._model_settings`) is scheduled for removal in `v1.7` without expanding `LEGACY_PRIVATE_IMPORTS`.

### Existing capability reuse & agent role mapping matrix

| Existing Capability / Proposed Seam | Classification | Architectural Treatment |
|---|---|---|
| `domains/projects/__init__.py` | Enhance incrementally (`v1.5`) | Nullable collective Git binding (`LOCAL_ONLY`/`GIT_BOUND`), audited Git attach, capability guards |
| `adapters/detector/__init__.py` & `adapters/git/files.py` | Enhance incrementally (`v1.5`) | Reuse pure manifest detection; add multi-service relative-root candidate grouping & host traversal caps |
| `adapters/llm/__init__.py` | Enhance incrementally (`v1.6-A`–`v1.7`) | Reuse 3-protocol transports & redaction; expose one typed `CandidateGenerator` protocol (`v1.6-A`) and align `RT-05` 32 KiB patch contract (`v1.7`) |
| `evaluations/metric_registry.py`, `citations.py` | **Reuse as-is** *(optional `EntailmentChecker` candidate)* | Preserve authoritative applicability, `derived_status`, resource recomputation, and honest 3-state citations (`EntailmentChecker` protocol remains optional behind 6 empirical admission rules) |
| `evaluations/datasets.py`, `runs.py`, `dispatch.py`, `calibrations.py`, `executions.py` | Enhance incrementally (`v1.6-A`–`v1.6-B`) | `v1.6-A`: `EvaluationCandidate` approval choke point in `datasets.py:publish()`, `T1–T5` knowledge refs, Cache v2 knowledge keys; `v1.6-B`: async Verifier Worker completion/expiry & verifier-only oracle separation |
| `adapters/eval/protected_runner.py` (1,314 LOC) & `protected_judge.py` (392 LOC) | Slim & wire into production (`v1.6-B / P11-C`) | Preserve essential `ObservedBundle`, `IndependentRecorder`, `ProtectedVerifier`, signed Wire v2, & SDK-composing `ProtectedJudgeEvaluator` (preserving strict protected trial reduction); retire Win32 ctypes & unnecessary shims from Linux Verifier Worker packaging |
| `quality_gates/engine.py`, `policy.py`, `reviews.py` | **Reuse as-is** | Preserve deterministic 5-state `GateEngine`, `CompiledGatePolicy`, and durable human review |
| `templates/evaluations/universal_llm_judge.py` | **Reuse as-is** | Preserve existing Judge contract, semantic metrics, and pre-configured `strict-v1` trials (already reused by `protected_judge.py`) |
| `templates/evaluations/playbooks/` (`v1.6-A`) | **New static assets** | Immutable, source-attributed **Evaluation Playbooks** (`manifest.json`, `instructions.md`, `examples.json`, `version_sha256`) — zero DB domain or dynamic plugin loader |
| `domains/diagnostics/` | Enhance incrementally (`v1.6-A`–`v1.7`) | Sole owner of downstream causal failure attribution, hypotheses & suggested cases (kept outside `evaluations` to prevent cycles); expand transitive egress & feed role-filtered evidence to Repair |
| `domains/remediations/` | Enhance incrementally (`v1.7 / P12-A/B`) | Close `RT-02`, `RT-05`, remove legacy `_model_settings` import, add durable 1-attempt ledger & outbound sandboxed CLI adapter |
| `domains/pipelines/` & `app/reconciliation.py` | Enhance incrementally (`v1.5`–`v1.7`) | Register non-blocking `local_workspace` sweep (`v1.5`), freeze approved Playbook/test plans (`v1.6-A`), async Verifier Worker & build-once-evaluate-same-identity (`v1.6-B`), keep `REMEDIATION` isolated (`v1.7`) |
| `DevelopmentRuntimeProvider` + `aof-hostd` (`v1.5`) | **New addition** | Host-side execution seam in `adapters/protocols.py` (`discover/inspect/start/find/observe/stop/logs`) |
| `KnowledgeConnector` + `domains/knowledge/` (`v1.6-A`) | **New addition** | 12-capability read-only external knowledge access & `KnowledgeSnapshot` (`T1–T5`) |
| `app/project_context.py` (`ProjectContextReader`) | **New addition** (`v1.5` minimal → `v1.6-A` full) | Application-boundary read-only role projection composer returning `(projection, provenance, effective_egress)` |
| Scoped Agent Operation Catalog (`v1.7`) | **New addition** | Thin typed inbound catalog over existing domains declaring all 9 `ADR-0014` contract attributes |

**Workflow Roles ↔ Domains Mapping (Zero Duplicate Contexts):**
- **Deterministic Supervisor** (`0` LLM required): `pipelines` + `quality_gates` + `deployments` + `app/reconciliation.py` (`CIEngine`, `DeploymentProvider`).
- **Test Agent** (`v1.5` context → `v1.6-A` Playbooks & governed generation): `projects` + `local_workspace` (read-only) + `knowledge` + `evaluations` + `pipelines` (`ProjectDetector`, `KnowledgeConnector`, static `Evaluation Playbooks`, `CandidateGenerator`, Jenkins).
- **Judge Agent** (single-pass semantic assessment; scoring strictly separate from Diagnostics attribution): `evaluations` (`EvalProvider`, `universal_llm_judge.py`, `v1.6-B` `ProtectedJudgeEvaluator` inside Dedicated Linux Verifier Worker). Downstream causal hypotheses remain in `diagnostics`.
- **Repair Agent** (optional, disabled by default, max `1` authorized attempt): `diagnostics` + `remediations` + `pipelines` (`RemediationLLMProvider`, `RemediationGitProvider`, optional `v1.7` sandboxed CLI adapter).
