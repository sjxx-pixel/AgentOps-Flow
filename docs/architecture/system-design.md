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
  pipelines/    Pipeline Blueprint revisions, PipelineRun state machine & orchestration, CI dispatch/reconciliation, logs and webhooks
  evaluations/  immutable Dataset Versions, EvalExecution attestation, unified report ingestion, metric registry & derived status, citation 3-state outcome, calibration statistics and Baseline self-validity
  quality_gates/ compiled Gate Policy, policy-level eligibility, deterministic GateEngine, Gate Decisions, Gate Waivers and Gate Human Reviews
  deployments/  Deployment Environment mutex, Release/Rollback lifecycle, live delivery re-verification and delivery-specific automation/release authority
  diagnostics/  verified facts, hypotheses and evidence references
  remediations/ bounded patch guard, proposals and verification replay orchestration
app/adapters/
  git/  ci/  eval/  deploy/  secrets/  artifacts/  identity/
  observability/  detector/  generator/  llm/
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
