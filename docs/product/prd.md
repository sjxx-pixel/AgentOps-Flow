# AgentOpsFlow — Lightweight AI-Native DevOps Platform

AgentOpsFlow brings traditional tests, trustworthy Agent evaluation, deterministic quality gating, and controlled delivery into one local-first workflow. It is open source under Apache-2.0, follows **LLM-Optional, Deterministic-First, Evidence-Driven** principles with zero mandatory paid cloud or LLM dependencies, and preserves one domain codebase across `Developer`, `Team`, and `Enterprise` editions.

> **Verification honesty rule:** Only criteria backed by recorded evidence in [`docs/development/progress.md`](../development/progress.md) (`AC01–AC45`) are delivered and verified. All `v1.4–v3.0` product criteria (`AC46–AC111`) and internal platform QA criteria (`PQA-01–PQA-20`) are **Planned / Not Yet Verified** until real test and runtime evidence is recorded.

## Users and decisions

| User | Decision the product must support |
|---|---|
| Solo AI developer | Can I reproduce the failing Eval Case on my machine and ship the fix without buying a service or configuring an external LLM? |
| Small AI engineering team | Can a reviewer verify that evaluation evidence is genuine, see whether this commit regressed a critical capability, and know why delivery was blocked? |
| Private-deployment team | Can we keep sensitive Eval Cases and external business knowledge inside our network, govern LLM Judge reliability by risk tier, and reconstruct exactly what reached staging/production? |

## Architectural boundaries & capability classification

To prevent duplicate subsystems and keep responsibilities unambiguous:

1. **Construction Target A — Platform Internal R&D QA** (not a customer-facing dashboard): Proves AgentOpsFlow's own `universal_llm_judge.py`, deterministic assertions, citation verifiers, and `GateEngine` are reliable and generalize across unseen projects without hardcoding or benchmark gaming. Governed by `AGENTS.md` §9 and [`docs/testing/platform-qa-verification-contract.md`](../testing/platform-qa-verification-contract.md) (`PQA-01–PQA-20`).
2. **Construction Target B — User-Facing Core Product Capabilities**: Workspace governance, Git & static `StackProfile`, Jenkins CI/logs/JUnit, immutable `DatasetVersion` & user holdout sets, isolated execution & verifiable evidence chain, deterministic assertion registry, deterministic 5-state `GateEngine`, versioned risk-graded Judge calibration policies (applied only when rules use LLM judgment), controlled delivery & volume-preserving `Rollback`, offline `DiagnosticReport`, read-only `KnowledgeConnector` snapshots (`T1–T5`), `v1.6 Local Dev Workspace`, and `v1.7` scoped dev operation interfaces.
3. **Optional AI Enhancement Capabilities** (100% disableable without degrading core CI/CD, deterministic gating, or delivery): Semantic LLM Judge (subject to Project-level Calibration for protected gates), native 10-probe candidate test generation (human approval mandatory), optional isolated `uv` Ragas/DeepEval synthesis workers, `FAST`/`DEEP` diagnostic enrichment, guarded remediation patch proposals, structured SQL `Agent Memory` projections, and `v1.7` external coding agent integration.
4. **Long-Term Enterprise Evolution (`v2.0 Team` / `v3.0 Enterprise`)**: PostgreSQL HA, Redis coordination, S3/MinIO artifacts, multi-user RBAC & true separation of duties, OIDC/SAML, Vault/KMS signing, ephemeral Kubernetes workers, SIEM, and Helm/ArgoCD—preserved behind adapter `Protocol` seams without bloating Developer Edition (`< 2 GiB` idle RAM, zero forced vector DB or Redis).

## Core user journey

1. Create a `Project` inside the active `Workspace`. Connect GitHub, Gitee, or a local Git repository and select a revision.
2. Inspect rule-based `StackProfile` evidence, override if needed, and preview and confirm the `PipelineBlueprint`. Surface any existing Jenkinsfile before choosing how to run it.
3. Trigger a `PipelineRun` for the selected Git commit. Inspect live redacted logs and JUnit reports for each `StageExecution`.
4. Run deterministic or hybrid Agent evaluation over an immutable `DatasetVersion`, inspect the `EvalRun`, `CaseResult`, and verifiable evidence chain, and apply the deterministic five-state `QualityGatePolicy`.
5. On authorization, deploy a verified image digest (`MANAGED_IMAGE`) or validated commit-pinned Compose stack (`REPO_COMPOSE`) into a mutex-protected `DeploymentEnvironment`. Run smoke/health probes and initiate automatic volume-preserving `Rollback` on failure.

---

## Verified acceptance criteria (`v1.0–v1.3`, `AC01–AC45`)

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
| AC37 | Execute live multi-agent 3-layer evaluation on an external multi-agent companion repository, catch genuine semantic defects invisible to unit tests, verify fixes, and pin a passing `Baseline` without touching production targets. |

### Developer v1.3 Statistical Evaluation, Safe Cache & Guarded Remediation (`Phase 8`, `AC38–AC45`)

| ID | Exercise and required observation |
|---|---|
| AC38–AC40 | Execute case-level bounded parallel evaluation (`eval_concurrency 1..16`) and `strict-v1` multi-trial statistical aggregation (`total_trials 1..5`) with single half-even `Decimal` rounding, trial-aware `LIMITED` comparability, and Control Plane evaluation cache skipping only `stage('eval')` with zero credentials/dataset sent on HIT and strict Workspace/egress/parameter/model isolation. |
| AC41–AC43 | Route diagnostics (`FAST`/`DEEP`/`OFFLINE`) with recursive Baseline + cache egress enforcement; govern `RemediationProposal` lifecycle (`patch_guard.py`, isolated bare-repo `aof-remediation/<id>` verification, strict `409 VERIFICATION_ONLY` zero-deployment/zero-waiver/zero-Baseline exclusions across all seams). |
| AC44–AC45 | Deliver incremental UX & transparent cost/trial/cache/remediation views while preserving the custom frontend visual shell byte-for-byte. |

---

## Planned acceptance criteria (`v1.4–v3.0`, Not Yet Verified)

> All criteria below are **planned future targets**. Do not promote any item to Verified until recorded in [`docs/development/progress.md`](../development/progress.md).

### Phase 9A · `v1.4-A` Control Plane Security & Execution Authority Hardening (`AC46–AC53`)

| ID | Planned exercise and required observation |
|---|---|
| AC46 | Every newly created/imported `EvalRun` receives a server-controlled `origin` (`LEGACY`, `MANUAL_IMPORT`, `REPOSITORY_RUNNER`, `PLATFORM_RUNNER`, `CACHE`) and orthogonal `trust_level` (`UNVERIFIED`, `SELF_REPORTED`, `OBSERVED`, `ATTESTED`); client attempts to escalate authority are rejected. |
| AC47 | Concurrent manual import and scheduled report archival for the same logical evaluator binding cannot substitute evidence, corrupt the scheduled `GateDecision`, or strand reconciliation. |
| AC48 | Protected `Baseline` selection rejects `MANUAL_IMPORT`, `REMEDIATION`, `UNVERIFIED` legacy evidence, invalid cache sources, and unverifiable provenance. |
| AC49 | Manual, retry, webhook, and scheduled trigger paths share `validate_execution_authority()`. A repository-supplied `EXISTING` Jenkinsfile can never authorize a protected `Release`. |
| AC50 | Protected `QualityGatePolicy` revisions reject enabled empty rules. Protected delivery rejects disabled or `SKIPPED` gates unless the environment explicitly permits a non-evaluation workflow (`allow_skipped_gate=true` & `require_evaluation=false`). |
| AC51 | An OCI manifest whose SHA-256 content bytes differ from the requested digest is rejected regardless of JSON annotations (`org.opencontainers.image.digest`). Stored Artifact hash, bytes, and storage reference remain consistent. |
| AC52 | Changing an approved automation branch, Blueprint, target environment, or release authorization snapshot before dispatch blocks unauthorized automatic or delayed delivery; identical webhook replay checks canonical payload digest before returning idempotently. |
| AC53 | Permanent malformed or oversized evaluation reports settle into deterministic terminal error classification rather than infrastructure retry loops (`CIUnavailable`); Jenkins reconciliation binds to the run's persisted controller identity and unified run constructor. |

### Phase 9B · `v1.4-B` Trustworthy Evaluation Foundation (`AC54–AC76`)

| ID | Planned exercise and required observation |
|---|---|
| AC54–AC59 | Platform-isolated Input-only Runner + Protected Recorder/Verifier (canary tests prove SUT cannot read answers, Judge credentials, or signing keys); single-use Challenge + Wire v2 Ed25519 manifest attestation; per-case & per-trial raw evidence Artifacts; backend `MetricRegistry` & `derived_status` rejecting contradictory Worker statuses and Worker-manipulated denominators; backend latency/token/cost recomputation from `eval_call_records`. |
| AC60–AC62 | **LLM-Optional Guarantee:** A deterministic evaluator + dataset completes CI, evaluation, gate, delivery, and rollback with zero Judge profile, zero calibration lookup, and zero external Judge traffic—including when the SUT itself invokes a target LLM. Multi-trial runs retain all raw observations without inflating independent calibration sample size. |
| AC63–AC65 | Shared cross-protocol Judge conformance (fixing Gemini thought-part/multipart extraction and strict duplicate-key decoding); independent verification of the **Citation Verification Triplet** (**Citation Existence**, **Citation Integrity** over exact UTF-8 byte spans, and **Citation Conclusion Support**, proving a byte-exact quote supporting the opposite conclusion passes Existence/Integrity while failing Conclusion Support). |
| AC66–AC73 | Versioned 3-preset Project-level Judge Calibration (`DEV_EXPLORATORY`, `STANDARD_PRODUCTION` [Agreement ≥ 0.90, overall FPR 95% upper ≤ 0.05, critical FPR 95% upper ≤ 0.01, 100% 3-part citation verification], `HIGH_RISK_PRODUCTION` [Agreement ≥ 0.95, overall FPR upper ≤ 0.02, critical FPR upper ≤ 0.005 + mandatory deterministic hard gates & human review], plus enterprise customization); exact Clopper-Pearson bounds (`58/59` and `298/299` boundaries) and `INSUFFICIENT_EVIDENCE`; case-family independence; 6-tuple fingerprint binding & automatic invalidation; exploratory use of uncalibrated Judge without protected release authority; durable review queue inside `GATE_EVALUATING` with non-waivable timeout `ERROR`. |
| AC74–AC76 | Executable artifact digest binding (`sut_artifact_sha256`) rejecting post-eval image/manifest drift; dual-mode Remediation verification (`REGRESSION_REPLAY` + `CURRENT_POLICY_VERIFICATION`, direct-parent verification, zero hidden-answer leakage); populated SQLite/PG migration fidelity, Wire v1/`AC01–AC45` regression compatibility, and offline verification. |

### Phase 10 · `v1.5` External Knowledge Connectors & Governed Test Generation (`AC77–AC94`)

| ID | Planned exercise and required observation |
|---|---|
| AC77–AC85 | Zero-vector-DB/zero-Redis local knowledge snapshot evaluation; 12-capability `KnowledgeConnector` negotiation rejecting unsupported operations before dispatch; read-only bounded integration & boundary tests for all 4 MVP connectors (**Local Files**, **Generic HTTP API**, **Milvus REST**, **MySQL Read-Only Views**); snapshot manifests, drift detection → `ERROR`, and Cache v2 invalidation/`BYPASS` on knowledge/retrieval changes. |
| AC86–AC94 | `T1–T5` authority contradiction test (`T1=24m` vs `T3/T4/T5=12m` → conditional faithfulness `PASS`, authoritative correctness `FAIL`) and honest `Runtime Groundedness Only` badges; native 10-probe generator producing 11-group provenance candidates; mandatory human approval enforced across generation, import, bulk submit, diagnostic suggestions, failure promotion, and agent APIs; transitive egress interlock across all AI consumers; role-scoped SQL `ProjectContextReader` projections; optional isolated `uv` Ragas/DeepEval workers after ADR-0005 audit; `< 2 GiB` idle RAM and frontend shell preservation. |

### Phases 11–14 · `v1.6`–`v3.0` Scope Boundaries (`AC95–AC111`)

| Milestone | IDs | Planned high-level acceptance boundary |
|---|---|---|
| **`v1.6` Local Dev Workspace** | `AC95–AC98` | Static local discovery reusing `StackProfile`; execution-side `DevelopmentRuntimeProvider` start/stop (zero FastAPI subprocesses); port-lease exclusion & PID-reuse protection; token-based restart reconciliation; strict separation from `Release`. |
| **`v1.7` Agent Integration** | `AC99–AC102` | Typed, scoped operation catalog over existing domain commands; idempotent & audited mutations; hard prohibition against hidden-answer reads, self-approval, gate/rule edits, waivers, or production releases; full platform operation with agent integration disabled. |
| **`v2.0` Team Edition** | `AC103–AC107` | Populated SQLite→PostgreSQL migration fidelity; multi-replica idempotency & SSE recovery; multi-user Workspace RBAC & true human separation of duties; S3/MinIO shared `ArtifactStore`; multi-node execution & mutex safety. |
| **`v3.0` Enterprise Edition** | `AC108–AC111` | Federated OIDC/SAML; Vault/KMS signing & key rotation; ephemeral Kubernetes execution workers; HA recovery, compliance export, retention enforcement, SIEM, and cluster rollout drills. |
