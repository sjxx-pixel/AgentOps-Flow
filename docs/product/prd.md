# AgentOpsFlow — Lightweight AI-Native DevOps Platform

AgentOpsFlow brings traditional tests, trustworthy Agent evaluation, deterministic quality gating, and controlled delivery into one local-first workflow. It is open source under Apache-2.0, follows **LLM-Optional, Deterministic-First, Evidence-Driven** principles with zero mandatory paid cloud or LLM dependencies, and preserves one domain codebase across `Developer`, `Team`, and `Enterprise` editions.

> **Verification honesty rule:** Only criteria backed by recorded evidence in [CHANGELOG.md](../../CHANGELOG.md) and the [roadmap](roadmap.md) are delivered and verified: **`AC01–AC45`** (`v1.0–v1.3`, live/audit verified) and **`AC46–AC53`** (`v1.4-A`, independently audited `Verdict: PASS` at `0e2d7d8`). For **`v1.4-B`** (`AC54–AC76`), Control-Plane foundations (`Alembic 0005–0007`) and open-source preview `v1.4.0-preview.1` (`6e56dac`) are implemented, while remaining execution-plane engineering (`Stage 1` Dedicated Linux Verifier Worker, Ed25519 private-key decoupling, `sut_artifact_sha256` binding, verifier slimming) is consolidated under **`v1.6-B` (`P11-C`)** and full high-assurance production qualification remains **`BLOCKED`** on **`v1.6-B` + external `Wave Q3 (PQA-01–PQA-20)` + `V1–V6` ablation**. All **`v1.5–v3.0`** criteria (**`AC95–AC98`** for `v1.5`, **`AC77–AC94`** for `v1.6-A`, remaining **`AC54–AC76`** live runtime exercises for `v1.6-B`, **`AC99–AC111`** for `v1.7–v3.0`, realigned by [ADR-0016](../decisions/0016-agent-workflow-architecture-and-roadmap-realignment.md)) are **Planned / Not Yet Verified**.

## Users and decisions

| User | Decision the product must support |
|---|---|
| Solo AI developer | Can I reproduce the failing Eval Case on my machine and ship the fix without buying a service or configuring an external LLM? |
| Small AI engineering team | Can a reviewer verify that evaluation evidence is genuine, see whether this commit regressed a critical capability, and know why delivery was blocked? |
| Private-deployment team | Can we keep sensitive Eval Cases and external business knowledge inside our network, govern LLM Judge reliability by risk tier, and reconstruct exactly what reached staging/production? |

## Architectural boundaries & capability classification

To prevent duplicate subsystems and keep responsibilities unambiguous:

1. **Construction Target A — Platform Internal R&D QA** (not a customer-facing dashboard): Proves AgentOpsFlow's own deterministic assertions, citation verifiers, `EvalProvider` adapters, and `GateEngine` are reliable and generalize across unseen projects without hardcoding or benchmark gaming. Governed by `AGENTS.md` §9 and [ADR-0011](../decisions/0011-platform-independent-verification-and-anti-gaming.md) (`PQA-01–PQA-20`).
2. **Construction Target B — User-Facing Core Product Capabilities**: Workspace governance, Git & static `StackProfile`, Jenkins CI/logs/JUnit, immutable `DatasetVersion` & user holdout sets, isolated execution & verifiable evidence chain, deterministic assertion registry, deterministic 5-state `GateEngine`, versioned risk-graded Judge calibration policies (applied only when rules use LLM judgment), controlled delivery & volume-preserving `Rollback`, offline `DiagnosticReport`, **`v1.5` Local Dev Workspace & minimal `ProjectContext`**, **`v1.6` read-only `KnowledgeConnector` snapshots (`T1–T5`)**, and **`v1.7` scoped dev operation interfaces**.
3. **Optional AI Enhancement Capabilities** (100% disableable without degrading core CI/CD, deterministic gating, or delivery — supporting **Pure Deterministic**, **Standard LLM Judge**, and **Agent-Enhanced** operating modes per [ADR-0016](../decisions/0016-agent-workflow-architecture-and-roadmap-realignment.md)): Semantic LLM Judge (single-pass per planned assessment identity, subject to Project-level Calibration for protected gates), `v1.6` **Test Agent** native 10-probe candidate test generation (human approval mandatory before execution freeze) & optional isolated `uv` Ragas/DeepEval synthesis workers, `FAST`/`DEEP` diagnostic enrichment, `v1.6` structured SQL `ProjectContextReader` / `Agent Memory` projections, and `v1.7` optional **Repair Agent** (disabled by default, single authorized attempt) & sandboxed external coding agent adapters.
4. **Long-Term Enterprise Evolution (`v2.0 Team` / `v3.0 Enterprise`)**: PostgreSQL HA, Redis coordination, S3/MinIO artifacts, multi-user RBAC & true separation of duties, OIDC/SAML, Vault/KMS signing, ephemeral Kubernetes workers, SIEM, and Helm/ArgoCD—preserved behind adapter `Protocol` seams without bloating Developer Edition (`< 2 GiB` idle RAM, zero forced vector DB or Redis).

## Core user journey

1. Create a `Project` inside the active `Workspace`. Connect GitHub, Gitee, or a local Git repository and select a revision.
2. Inspect rule-based `StackProfile` evidence, override if needed, and preview and confirm the `PipelineBlueprint`. Surface any existing Jenkinsfile before choosing how to run it.
3. Trigger a `PipelineRun` for the selected Git commit. Inspect live redacted logs and JUnit reports for each `StageExecution`.
4. Run deterministic or hybrid Agent evaluation over an immutable `DatasetVersion`, inspect the `EvalRun`, `CaseResult`, and verifiable evidence chain, and apply the deterministic five-state `QualityGatePolicy`.
5. On authorization, deploy a verified image digest (`MANAGED_IMAGE`) or validated commit-pinned Compose stack (`REPO_COMPOSE`) into a mutex-protected `DeploymentEnvironment`. Run smoke/health probes and initiate automatic volume-preserving `Rollback` on failure.

---

## Verified & audited acceptance criteria (`v1.0–v1.4-A`, `AC01–AC53`)

### Developer v1.0 Foundation (`Phases 1–5`, `AC01–AC20`)

| ID | Exercise and required observation |
|---|---|
| AC01 | Start the default Compose profile from a clean install. All management ports bind to `127.0.0.1`, protected endpoints reject anonymous requests, and the idle profile measures under `2 GiB` using the edition protocol. |
| AC02 | Register GitHub, Gitee, and jailed local Git Projects. Each resolves the selected commit. A Principal using another Workspace cannot read the Project or its Credential. |
| AC03 | Detect Python and JS manifests in bounded fixtures. Oversized files (`>256 KiB`) and files beyond the `64`-file cap are skipped without executing code. A user override survives reload. |
| AC04 | Preview and confirm a Pipeline Blueprint for repositories with and without a Jenkinsfile. Show the existing definition, keep its bytes intact, and record the selected version. A repository Jenkinsfile cannot authorize a protected Release. |
| AC05 | Send the same trigger twice. Observe one Pipeline Run and external execution per Workspace, operation, and `Idempotency-Key`. After a lost trigger response, reconcile by `client_run_token` before redispatch. |
| AC06 | Trace checkout, lint, Pytest, and Vitest to isolated Jenkins agents. Controller executors equal zero. Duplicate and late callbacks leave completed Stage Executions and the terminal Pipeline Run intact. |
| AC07 | Follow a real failing test live, reconnect the SSE reader, and open its JUnit report. Match the failure to its Stage Execution. A seeded Credential value appears in neither stored logs nor streamed output. |
| AC08 | Edit an Eval Case and create a new Dataset Version. Its hash changes, and replay of the prior Dataset Version still selects the original content. |
| AC09 | Evaluate the official demo Agent and an independent HTTP Agent through the same `EvalProvider` result contract. Inspect the commit-bound Eval Run and one Case Result per executed Eval Case. Unavailable prompt version, cost, and commit metadata are `null`. |
| AC10 | Run deterministic evaluation with no LLM configured. With `allow_external_llm=false`, observe zero external LLM requests during evaluation and diagnostics. A required unavailable judge yields `ERROR`. |
| AC11 | Replay identical policy revisions and inputs. Obtain identical rule outcomes and Gate Decisions. Exercise `PASS` for satisfied rules, `FAIL` for a blocking breach, `WARNING` for advisory findings, and `SKIPPED` for an explicitly inapplicable evaluation. |
| AC12 | Independently remove a required report, crash the evaluator, supply zero cases, omit a required metric, and disconnect a required model. Each yields `ERROR`. Both `ERROR` and `FAIL` prevent protected Stage Execution dispatch without an applicable Gate Waiver. `ERROR` requires corrected evidence in a new Pipeline Run. |
| AC13 | An authorized Principal records a Gate Waiver for `FAIL` or a policy-blocking `WARNING` with actor, reason, and timestamp. Preserve the original Gate Decision and Audit Entry. Reject unauthorized waivers and attempts to waive `ERROR`. |
| AC14 | Compare a candidate to a Baseline with matching Dataset Version hash and evaluator configuration. `DIRECT` permits deltas. Change either input and expose `LIMITED` or `INCOMPATIBLE` with a reason, suppressing unsupported deltas. |
| AC15 | Start at a staging Release and navigate to its commit, Pipeline Run, Gate Decision, Eval Run, Dataset Version, and Case Results. Trace the same records forward from the commit. |
| AC16 | After a permitting Gate Decision, verify the staging image tag resolves to the built commit's image digest and that the Release uses that digest in its isolated Deployment Environment. |
| AC17 | Race two delivery commands, including Release against Rollback. Exactly one holds the Deployment Environment mutex. The competing command receives `409 Conflict`. Replaying an accepted idempotency key causes no second deployment. |
| AC18 | Fail smoke or health checks after a healthy Release. Verify automatic Rollback restores its image, passes health checks, and retains a marker in the persistent volume. With no healthy predecessor, record the failed Release and explicit recovery requirement. |
| AC19 | Supply a failure log and diff containing misleading instructions and a test secret. The Diagnostic Report cites scrubbed evidence, distinguishes hypotheses, proposes a fix and regression case, and initiates no commands or state changes. |
| AC20 | From a fresh installation with local dependencies staged, complete the official demo from local Git through a verified Release with external networking disabled and no paid account. Restart and reopen the same reports and release history. |

### Developer v1.1 Real-World Onboarding & Delivery (`Phase 6`, `AC21–AC27`)

| ID | Exercise and required observation |
|---|---|
| AC21 | Detect `container_port`, `compose_files`, and `compose_services` statically from `Dockerfile` (`EXPOSE`) and `docker-compose.yml` (`ports`/`expose`), falling back to `8080`; allow user override and propagate to environment health checks. |
| AC22 | Configure custom `health_path`, optional `ready_path` (omitted/null skips `/ready`), and `HTTP` vs `TCP` probe mode; verify external execution-plane probing succeeds against an `entry_service` image lacking Python (such as `nginx:alpine`). |
| AC23 | Deploy a multi-container `REPO_COMPOSE` project (`compose_file` + `entry_service`), enforcing static Compose security guards (`privileged`, `docker.sock`, unauthorized host paths rejected); fail a subsequent release's entry-service health probe and verify automatic commit-snapshot Rollback restores the prior revision while preserving named and allowlisted host volumes. |
| AC24 | Perform Jenkins `checkout` against an authenticated private GitHub/Gitee HTTPS repository using ephemeral `GIT_ASKPASS` injection; verify no PAT bytes persist in the workspace, `.git/config`, or redacted console logs. |
| AC25 | Seal per-environment `.env` secret variables via `SecretProvider` (`kind="env_bundle"`), verify API responses expose only variable keys and `********` masks, scrub values from build/deploy/diagnostic logs, inject via `0600` `--env-file`, and preserve admin-allowlisted host model/storage bind mounts across redeploys. |
| AC26 | Deploy and roll back a `REMOTE_SSH_COMPOSE` environment over SSH (`StrictHostKeyChecking=yes` with pinned `ssh_known_hosts` and sealed `ssh` key) through `trusted-cd`, and trigger `WEBHOOK` Pipeline Runs from signed Gitee/GitHub Push & PR-merge events while rejecting forged signatures (`401`/`403`) and deduplicating replayed delivery IDs. |
| AC27 | Switch the Web Console between Simplified Chinese (`zh-CN`) and English (`en-US`) on Login and authenticated views; verify persisted locale preference, Element Plus component localization, and complete label coverage across all Phase 1–6 workflows. |

### Developer v1.2 Multi-Python Sandbox, Multi-Vendor LLM & Deep Evaluation (`Phase 7`, `AC28–AC37`)

| ID | Exercise and required observation |
|---|---|
| AC28 | Pre-stage `uv`/`uvx` in `untrusted-eval-1` with persistent Python cache volume and auto-detect `.python-version`/`requires-python`; verify live closed-loop Webhook → Gate Block → unhealthy auto-rollback with volume preservation. |
| AC29–AC32 | Support backward-compatible multi-vendor `ModelProfile` across `openai_compatible`, `anthropic_messages`, and `gemini_generate_content` with independent Target/Judge binding, stage-scoped Jenkins `withCredentials`, reserved `AOF_*` parameters, 3-gate nested egress enforcement, `is_local_endpoint` spoof rejection, and scheduled `mode="live"` offline-downgrade rejection (`ISS-012`). |
| AC33–AC36 | Support subset-applicable metric denominators, `ABSOLUTE` & `RELATIVE` `BASELINE_DELTA` rules (zero-baseline → `ERROR`), 4-probe anti-overfitting `examples/grounded-qa-agent` demo, and explicit bilingual `未评估 · 发布已阻断` / `Not Evaluated · Release Blocked` UI on `ERROR`. |
| AC37 | Execute live multi-agent 3-layer evaluation on a multi-agent companion repository, catch genuine semantic defects invisible to unit tests, verify fixes, and pin a passing `Baseline` without touching production targets. |

### Developer v1.3 Statistical Evaluation, Safe Cache & Guarded Remediation (`Phase 8`, `AC38–AC45`)

| ID | Exercise and required observation |
|---|---|
| AC38–AC40 | Execute case-level bounded parallel evaluation (`eval_concurrency 1..16`) and `strict-v1` multi-trial statistical aggregation (`total_trials 1..5`) with single half-even `Decimal` rounding, trial-aware `LIMITED` comparability, and Control Plane evaluation cache skipping only `stage('eval')` with zero credentials/dataset sent on HIT and strict Workspace/egress/parameter/model isolation. |
| AC41–AC43 | Route diagnostics (`FAST`/`DEEP`/`OFFLINE`) with recursive Baseline + cache egress enforcement; govern `RemediationProposal` lifecycle (`patch_guard.py`, isolated bare-repo `aof-remediation/<id>` verification, strict `409 VERIFICATION_ONLY` zero-deployment/zero-waiver/zero-Baseline exclusions across all seams). |
| AC44–AC45 | Deliver incremental UX & transparent cost/trial/cache/remediation views while preserving the custom frontend visual shell byte-for-byte. |

### Developer v1.4-A Control Plane Security & Execution Authority Hardening (`Phase 9A`, `AC46–AC53` — Independently Audited `0e2d7d8`)

| ID | Audited exercise and required observation |
|---|---|
| AC46 | Every newly created/imported `EvalRun` receives a server-controlled `origin` (`LEGACY`, `MANUAL_IMPORT`, `REPOSITORY_RUNNER`, `PLATFORM_RUNNER`, `CACHE`) and orthogonal `trust_level` (`UNVERIFIED`, `SELF_REPORTED`, `OBSERVED`, `ATTESTED`); client attempts to escalate authority are rejected. |
| AC47 | Concurrent manual import and scheduled report archival for the same logical evaluator binding cannot substitute evidence, corrupt the scheduled `GateDecision`, or strand reconciliation. |
| AC48 | Protected `Baseline` selection rejects `MANUAL_IMPORT`, `REMEDIATION`, `UNVERIFIED` legacy evidence, invalid cache sources, and unverifiable provenance. |
| AC49 | Manual, retry, webhook, and scheduled trigger paths share `validate_execution_authority()`. A repository-supplied `EXISTING` Jenkinsfile can never authorize a protected `Release`. |
| AC50 | Protected `QualityGatePolicy` revisions reject enabled empty rules. Protected delivery rejects disabled or `SKIPPED` gates unless the environment explicitly permits a non-evaluation workflow (`allow_skipped_gate=true` & `require_evaluation=false`). |
| AC51 | An OCI manifest whose SHA-256 content bytes differ from the requested digest is rejected regardless of JSON annotations (`org.opencontainers.image.digest`). Stored Artifact hash, bytes, and storage reference remain consistent. |
| AC52 | Changing an approved automation branch, Blueprint, target environment, or release authorization snapshot before dispatch blocks unauthorized automatic or delayed delivery; identical webhook replay checks canonical payload digest before returning idempotently. |
| AC53 | Permanent malformed or oversized evaluation reports settle into deterministic terminal error classification rather than infrastructure retry loops (`CIUnavailable`); Jenkins reconciliation binds to the run's persisted controller identity and unified run constructor. |

---

## Partially implemented & planned acceptance criteria (`v1.4-B–v3.0`, Production Qualification / Future Milestones Not Yet Verified)

> All items below remain **Not Yet Verified for Production Qualification** or **Planned Future Targets** until recorded in [CHANGELOG.md](../../CHANGELOG.md) and the [roadmap](roadmap.md). Acceptance IDs remain permanently bound to capabilities across the [ADR-0016](../decisions/0016-agent-workflow-architecture-and-roadmap-realignment.md) roadmap realignment (`v1.5 = AC95–AC98`, `v1.6 = AC77–AC94`).

### Phase 9B / Consolidated `v1.6-B` (`P11-C`) · Trustworthy Evaluation Foundation (`AC54–AC76` — Control Plane Implemented at `fb906b9`; Execution-Plane Completion Owned by `v1.6-B`; High-Assurance Production Qualification `BLOCKED` on `v1.6-B` + External `Wave Q3` & `V1–V6`)

| ID | Planned / remaining exercise and required observation |
|---|---|
| AC54–AC59 | Platform-isolated Input-only Runner + Dedicated Linux Verifier Worker (canary tests prove SUT cannot read answers, Judge credentials, verifier-only authoritative sources, or signing keys; Control Plane bootstrap never generates or opens the Ed25519 private signing key); single-use Challenge + Wire v2 Ed25519 manifest attestation; per-case & per-trial raw evidence Artifacts; backend `MetricRegistry` & `derived_status` rejecting contradictory Worker statuses and Worker-manipulated denominators; backend latency/token/cost recomputation from `eval_call_records`. *(Control Plane ingestion/registry/Wire v2 accepted at `fb906b9`; remaining dedicated Linux Verifier Worker, signing decoupling, & slimmed `protected_runner.py`/`protected_judge.py` live exercises are owned once in **`v1.6-B / P11-C`**.)* |
| AC60–AC62 | **LLM-Optional Guarantee:** A deterministic evaluator + dataset completes CI, evaluation, gate, delivery, and rollback with zero Judge profile, zero calibration lookup, and zero external Judge traffic—including when the SUT itself invokes a target LLM. Multi-trial runs retain all raw observations without inflating independent calibration sample size. |
| AC63–AC65 | Shared cross-protocol Judge conformance (fixing Gemini thought-part/multipart extraction and strict duplicate-key decoding); independent verification of the **Citation Verification Triplet** (**Citation Existence**, **Citation Integrity** over exact UTF-8 byte spans, and **Citation Conclusion Support**, proving a byte-exact quote supporting the opposite conclusion passes Existence/Integrity while failing Conclusion Support; optional semantic `EntailmentChecker` admitted only per `ADR-0008` rules). |
| AC66–AC73 | Versioned 3-preset Project-level Judge Calibration (`DEV_EXPLORATORY`, `STANDARD_PRODUCTION` [Agreement ≥ 0.90, overall FPR 95% upper ≤ 0.05, critical FPR 95% upper ≤ 0.01, 100% 3-part citation verification], `HIGH_RISK_PRODUCTION` [Agreement ≥ 0.95, overall FPR upper ≤ 0.02, critical FPR upper ≤ 0.005 + mandatory deterministic hard gates & human review], plus enterprise customization); exact Clopper-Pearson bounds (`58/59` and `298/299` boundaries) and `INSUFFICIENT_EVIDENCE`; case-family independence; 6-tuple fingerprint binding & automatic invalidation; exploratory use of uncalibrated Judge without protected release authority; durable review queue inside `GATE_EVALUATING` with non-waivable timeout `ERROR`. |
| AC74–AC76 | Executable artifact digest binding (`sut_artifact_sha256` under a demonstrable build-once, evaluate-by-immutable-identity, release-the-same-identity contract, owned in **`v1.6-B / P11-C`**) rejecting post-eval image/manifest drift; dual-mode Remediation verification (`REGRESSION_REPLAY` + `CURRENT_POLICY_VERIFICATION`, direct-parent verification, zero hidden-answer leakage); populated SQLite/PG migration fidelity, Wire v1/`AC01–AC45` regression compatibility, and offline verification. |

### Phase 10 · New `v1.5` Local Dev Workspace & Minimal Unified Project Context (`AC95–AC98` — Promoted from former `v1.6`)

| ID | Planned exercise and required observation |
|---|---|
| AC95 | **Authorized Bounded Discovery & Shared Identity (`AC95.1–AC95.2`):** Register a revocable `AuthorizedRoot` via the opt-in outbound native companion (`aof-hostd`); verify bounded static discovery (`<= 64` files, `<= 256 KiB`/file, depth/entry caps, symlink/junction rejection, zero code execution during discovery) recognizes Python/JS/TS single- and multi-service candidates; register as a Git-optional `LOCAL_ONLY` `Project` preserving unified `project_id`, and attach a Git repository later without changing `project_id` or overwriting commit-pinned `StackProfile`. |
| AC96 | **Confirmed Execution-Side Runtime Control (`AC96.1–AC96.2`):** Require explicit human confirmation of typed `DevelopmentService` launch profiles (`shell=False`, no arbitrary shell API); execute start/stop/restart strictly through `DevelopmentRuntimeProvider` on the host companion with zero project subprocesses inside FastAPI (Windows-native verified first; Linux/macOS certified separately). |
| AC97 | **Port Lease Exclusion, Process Ownership & Trust Isolation (`AC97.1–AC97.2`):** Enforce physical host-scoped `PortLease` exclusion across `(host_id, bind_address, port, protocol)` including across Workspaces; verify OS process ownership (`host_id + token + PID + start_time + JobObject/PGID`) guards against PID reuse and never terminates unrelated host processes on port conflicts; verify companion holds zero DB/Jenkins/CD credentials and Control Plane holds zero host bind-mounts or `docker.sock`. |
| AC98 | **Reconciliation, Redacted Logs, Minimal `ProjectContext` & Separation from `Release` (`AC98.1–AC98.2`):** Reconcile lost responses and restarts via `client_run_token` without holding the global reconciliation lock over I/O; stream bounded redacted stdout/stderr SSE logs and loopback TCP/HTTP health probes; return minimal role-scoped read-only `ProjectContext` (`schema_version=1`, fail-closed egress, zero secrets/absolute paths); verify a `DevelopmentRuntime` can never authorize a `Release`, and measure Developer total idle RAM `< 2 GiB` including the enabled companion (`<= 64 MiB`). |

### Phase 11 · New `v1.6-A` External Knowledge Connectors, Evaluation Playbooks & Governed Test Agent (`AC77–AC94` — Independently Deliverable from `v1.6-B`)

| ID | Planned exercise and required observation |
|---|---|
| AC77–AC86 | **External Knowledge & Authority Tiers (`P11-A`):** Zero-vector-DB/zero-Redis local knowledge snapshot evaluation; 5 business-used `KnowledgeConnector` capabilities (`TEST_CONNECTION`, `READ_ITEMS`, `SEARCH`, `RESOLVE_IDS`, `DETECT_VERSION` — converged from 12 draft entries per [ADR-0009](../decisions/0009-external-knowledge-connectors-and-governed-test-generation.md) 2026-12-17 amendment with mandatory domain hashing/egress/metadata invariants and `DISCOVER_SOURCES` deferred) rejecting unsupported operations and invalid combinations before dispatch; read-only bounded integration & boundary tests for all 4 MVP connectors (**Local Files**, **Generic HTTP API**, **Milvus REST**, **MySQL Read-Only Views**); snapshot manifests (`T1–T5`), drift detection → `ERROR`, Cache Key v2 invalidation/`BYPASS` on knowledge/retrieval changes (`reference_knowledge_sha256`, `runtime_knowledge_sha256`, `retrieval_config_sha256`); and **`AC86`** `T1–T5` authority contradiction test (`T1=24m` vs `T3/T4/T5=12m` → conditional faithfulness `PASS`, authoritative correctness `FAIL`) with honest `Runtime Groundedness Only` badges. |
| AC87–AC94 | **Evaluation Playbooks, Governed Test Agent & Transitive Egress (`P11-B`):** Source-attributed, versioned static **Evaluation Playbooks** (`AC87.1`: manifest `version_sha256`, Andrew Ng / Anthropic / ISTQB attribution, zero mandatory RAG/fine-tuning/new domain/expert sub-agents); conditional 10-probe `Test Agent` via unified `CandidateGenerator` over `adapters/llm` 3-protocol transport producing 11-group provenance `EvaluationCandidate`s (`AC88.1`: deterministic-first safe grader selection with zero arbitrary generated code execution; `AC88.2`: anti-circularity tests proving SUT README/prompts/answers never become authoritative expectations); mandatory content-hash-bound human approval enforced in `evaluations/datasets.py:publish()` across generation, import, bulk submit, diagnostic suggestions, failure promotion, and agent APIs strictly before execution freeze; full SQL-first `ProjectContextReader` (`project_context_notes` + role projections) + transitive egress interlock across all AI consumers; optional isolated `uv` Ragas/DeepEval workers after `ADR-0005` audit; independent 5-metric Playbook ROI benchmark (`AC94.1`: `M1–M5` blinded comparison vs generic baseline before promoting Playbooks beyond experimental); `< 2 GiB` idle RAM and frontend shell preservation. |

*(Phase 11B / **`v1.6-B` (`P11-C`)** owns the remaining execution-plane and live runtime exercises for **`AC54–AC76`** listed above.)*

### Phases 12–14 · `v1.7`–`v3.0` Scope Boundaries (`AC99–AC111`)

| Milestone | IDs | Planned high-level acceptance boundary |
|---|---|---|
| **`v1.7` Scoped Agent Integration & Hardened Remediation** | `AC99–AC102` | Hardened guarded remediation (`RT-02` allowlisted source roots & `SOURCE_CHANGED`, `RT-05` unified patch size/format contract & redacted `PATCH_REJECTED` diagnostics, zero legacy private imports); durable single-repair attempt ledger (`(workspace_id, source_pipeline_run_id)`) & separate `REMEDIATION` verification run; typed inbound scoped operation catalog (all 9 `ADR-0014` contract properties) + optional outbound sandboxed Coding Agent CLI adapters (disposable environment, zero host/home/credential/deployment access); hard prohibition against hidden-answer reads, self-approval, gate/dataset edits, waivers, or production releases; full platform operation with agents and Repair Agent disabled. |
| **`v2.0` Team Edition** | `AC103–AC107` | Populated SQLite→PostgreSQL migration fidelity; multi-replica idempotency & SSE recovery; multi-user Workspace RBAC & true human separation of duties; S3/MinIO shared `ArtifactStore`; multi-node execution, mutex safety, and TLS/mTLS remote companion transport. |
| **`v3.0` Enterprise Edition** | `AC108–AC111` | Federated OIDC/SAML; Vault/KMS signing & key rotation; ephemeral Kubernetes execution workers; HA recovery, compliance export, retention enforcement, SIEM, and cluster rollout drills. |
