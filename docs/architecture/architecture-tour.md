# Architecture & Engineering Trade-Offs Tour (3-Minute Guide)

**English** · [简体中文](architecture-tour.zh-CN.md)

This guide highlights the five sharpest architectural trade-offs behind AgentOpsFlow and points directly to the source files and automated checks that enforce them. For complete specifications, see [System Design](system-design.md), [Security Boundaries](security-boundaries.md), the [20 ADRs](../decisions/), and the **[Reproducible Third-Party OSS LangGraph Agent Case Study](../case-studies/fastapi-langgraph-agent-dogfooding.md)**.

---

## 1. Modular Monolith + AST-Enforced Domain Boundaries Without Celery ([`ADR-0001`](../decisions/0001-modular-monolith-without-celery.md))

AgentOpsFlow's Developer Edition deliberately runs as **one FastAPI Control Plane process** with a composition-root periodic reconciler ([`backend/app/reconciliation.py`](../../backend/app/reconciliation.py)) and zero Redis, Celery, or microservice RPC dependencies. Durable intent, `Idempotency-Key` records, environment mutex locks, and `client_run_token` values live in SQL so process restarts only delay polling without losing or double-triggering builds or deployments.

- **Deep domain modules, zero pass-through layers:** Business invariants and state machines live directly in `backend/app/domains/<domain>/` beside SQLAlchemy queries and injected `Protocol` seams (`backend/app/adapters/`). There are no shallow `repositories/`, `services/`, DTO mappers, or in-memory event buses.
- **AST-enforced architectural boundaries:** [`backend/tests/test_domain_boundaries.py`](../../backend/tests/test_domain_boundaries.py) parses every module under `app/domains/` and `app/core/` using Python's stdlib `ast` to enforce:
  - Strictly acyclic domain dependencies (`audit` / `workspaces` / `projects` ← `evaluations` ← `quality_gates` ← `deployments` ← `pipelines`);
  - Zero disallowed cross-domain imports (`LEGACY_DISALLOWED_IMPORTS == frozenset()`);
  - Zero private (`_`-prefixed) cross-domain imports (`LEGACY_PRIVATE_IMPORTS == frozenset()`);
  - Single write ownership per ORM aggregate (`AGGREGATE_OWNERS`), with all audit writes routed through `audit.append`;
  - Zero domain business policy leaking into `app/core/`.
- **Strict complexity & file-size ceilings:** [`backend/pyproject.toml`](../../backend/pyproject.toml) enforces Ruff `C901 <= 15` across **100% of `backend/app/` and `backend/tests/` with zero per-file exemptions**, and [`scripts/check_code_health.py`](../../scripts/check_code_health.py) enforces `<= 1,500 lines` and `<= 90 KiB` across **100% of production `.py`, `.ts`, `.vue`, and `.rs` files** with zero duplicate worker scripts.

---

## 2. Control Plane vs. Execution Plane Isolation & 5-State Fail-Closed Gates ([`ADR-0002`](../decisions/0002-jenkins-jcasc-trust-split.md), [`ADR-0004`](../decisions/0004-deterministic-five-state-quality-gate.md), [`ADR-0012`](../decisions/0012-protected-delivery-and-executable-provenance.md))

- **No untrusted execution in the API process:** FastAPI manages auth, encrypted credentials, immutable snapshots, gate verdicts, and audit trails. All repository checkouts, unit tests, AI evaluations, Docker builds, and deployments run on isolated execution workers (`untrusted-eval` with no Docker socket vs. `trusted-cd`), while the Jenkins controller runs zero executors.
- **Deterministic 5-state `GateEngine`:** Release pass/fail authority is never delegated to free-form LLM text. [`backend/app/domains/quality_gates/engine.py`](../../backend/app/domains/quality_gates/engine.py) is pure, side-effect-free, and distinguishes `PASS`, `FAIL`, `WARNING`, `SKIPPED`, and `ERROR`. Missing evaluation reports, crashed evaluators, empty datasets, engine/dataset hash drift, or denied egress fail closed as `ERROR` (non-waivable) and block protected releases.
- **Live cross-boundary re-verification without open DB locks:** Gate evaluation, human approval, and pre-dispatch reconciliation re-verify live database state, immutable authorization snapshots (`authorization_snapshot_sha256`), and artifact/Compose digests in short transactions before and after external I/O so network calls never hold database locks.

---

## 3. Proactive Simplification Over Feature Accretion ([`ADR-0017`](../decisions/0017-unified-oss-eval-engines-and-observability.md))

During `v1.4–v1.6`, AgentOpsFlow prototyped an internal universal LLM judge and bespoke `JudgeCalibration` table. In [`ADR-0017`](../decisions/0017-unified-oss-eval-engines-and-observability.md) (`Alembic 0019`), we **deliberately retired and deleted** those custom judge/calibration modules (`universal_llm_judge.py`, `protected_judge.py`, `protected_runner.py`, and `judge_calibrations`) to focus strictly on what the platform uniquely owns: **protocol, baseline comparability, deterministic gates, and end-to-end lineage**:

- **Composable OSS evaluation engines with disjoint metric ownership:** Built-in zero-LLM `deterministic` structured assertions (`$aof_assertions`) and flexible agent trajectory metrics (`ToolSelectionAccuracy`, `ToolArgumentAccuracy`, `TrajectoryEfficiency`, `ToolRecoveryRate`, including `allow_extra_tools` for ReAct supplemental lookups) compose cleanly with pinned or `X.Y.Z`-overridable **DeepEval** and **Promptfoo** engines; [`metric_registry.py`](../../backend/app/domains/evaluations/metric_registry.py) enforces disjoint per-engine metric ownership.
- **Native W3C SSE SUT adaptation (`sut_protocol` / `sut_sse`):** Bounded, wall-clock-deadline `text/event-stream` evaluation directly inside [`aof_eval_runner.py`](../../infrastructure/jenkins/agent-untrusted/aof_eval_runner.py) with real `ttft_ms`, token, latency, cost, and `AOF_EVAL_CONCURRENCY` parallel case throughput—no external streaming bridge required.
- **Zero-container optional observability & vendor-neutral failure flywheel ([`ADR-0020`](../decisions/0020-vendor-neutral-failure-trace-flywheel.md)):** Built-in [`trace_import.py`](../../backend/app/adapters/observability/trace_import.py) and [`failure_flywheel.py`](../../backend/app/domains/evaluations/failure_flywheel.py) normalize OTLP JSON (`ExportTraceServiceRequest`), OpenInference spans, and JSONL failure logs directly into `DRAFT` `EvaluationCandidate` rows with zero ClickHouse/Kafka/Langfuse infrastructure, storing online outputs strictly as `T4/T5` Observation Evidence and blocking blind approval (`422 ORACLE_ANCHOR_REQUIRED`) until human Oracle anchoring. External Langfuse trace linking stays pure `httpx` and disabled by default.
- **Fast local inner loop with hard trust isolation ([`ADR-0019`](../decisions/0019-local-eval-sdk-and-self-reported-inner-loop.md)):** Zero-dependency Python (`sdk/python`) and TypeScript (`sdk/typescript`) Eval SDKs push Wire v1 results via `POST /api/v1/projects/{id}/local-eval-runs` for immediate Case-by-Case Side-by-Side Diff inspection ([`case_diff.py`](../../backend/app/domains/quality_gates/case_diff.py)), while server-assigned `origin = "LOCAL_SDK"` / `trust_level = "SELF_REPORTED"` unconditionally blocks protected Baseline pinning, CI cache attachment, and Release authorization.

---

## 4. Zero-Port Desktop Security Boundary: Named Pipe + DACL + Win32 Job Objects ([`ADR-0006`](../decisions/0006-repo-compose-ssh-delivery-and-webhooks.md), [`ADR-0013`](../decisions/0013-local-dev-workspace-runtime-boundary.md), [`ADR-0014`](../decisions/0014-scoped-agent-integration-boundary.md))

- **Zero-port Desktop IPC:** The Windows Tauri 2 app talks to its local sidecar over a Named Pipe (`\\.\pipe\agentopsflow-<uid_hash>`) created in [`backend/app/desktop_ipc.py`](../../backend/app/desktop_ipc.py) with `PIPE_REJECT_REMOTE_CLIENTS` and an owner-only SDDL DACL (`D:(A;;GA;;;OW)`), binding **zero default TCP ports** and eliminating localhost browser CSRF / DNS-rebinding exposure.
- **Race-free Win32 Job Object process trees:** [`hostd/aof_hostd/process_win32.py`](../../hostd/aof_hostd/process_win32.py) spawns managed local services with `shell=False` and `CREATE_SUSPENDED`, assigns the process handle to a Win32 Job Object configured with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, and only then calls `ResumeThread`—guaranteeing zero orphan child or grandchild processes even across crashes.
- **Defense-in-depth across execution surfaces:** [`compose_guard.py`](../../backend/app/adapters/deploy/compose_guard.py) blocks `privileged`, host namespaces/devices, and path-escaping bind mounts while enforcing `@sha256` digest locks on `PROTECTED` environments; `StreamingRedactor` scrubs active and rotated secrets across logs, SSE streams, and diagnostics; workspace-scoped MCP tokens (`aof_tok_`) carry zero gate-waiver or protected-release approval authority.

---

## 5. Multi-Layer Anti-Gaming Discipline, Minimum Necessary Defense & Portable SQL ([`ADR-0003`](../decisions/0003-workspace-scoped-portable-persistence.md), [`ADR-0011`](../decisions/0011-platform-independent-verification-and-anti-gaming.md), [`ADR-0015`](../decisions/0015-risk-tiered-audit-convergence-and-code-health.md))

- **Five-layer anti-gaming evaluation discipline (`ADR-0011`):** Strictly separates (1) deterministic evidence authenticity, (2) structured factual/business assertions, (3) evidence-anchored semantic rubrics / OSS semantic providers / human review, (4) versioned project configuration, and (5) explicit `UNKNOWN` emission under insufficient capability/evidence while preserving Fail-Closed gates. Generic `EvalProvider` and `EvalReportIngestor` code never embeds benchmark case IDs, project-specific rules, or keyword/regex score-inflation heuristics.
- **Minimum Necessary Defense & honest verification states (`ADR-0015`):** Explicitly separates task stopping, feature completion, engineering acceptance, production release eligibility, and external blind QA. Every defensive addition must pass a 6-criterion admission gate rather than stacking speculative shims; Developer Edition (`v0.9.2` pre-1.0 baseline) is verified while Team/Enterprise editions remain explicitly **Planned**, and external blind QA (`Wave Q3`) stays honestly marked `BLOCKED` on unavailable external sealed corpora.
- **PostgreSQL-portable from day one (`ADR-0003`):** Every core table carries a non-null `workspace_id`, composite `(workspace_id, id)` index, UTC `DateTime(timezone=True)`, exact `Numeric(12, 6)` for scores/thresholds/costs (never `Float`), and `version_no` optimistic concurrency CAS. Public CI verifies Alembic `0001 → 0024` upgrade → downgrade → upgrade and ORM `compare_metadata` parity on **both SQLite and a live PostgreSQL 16 container** on every push.

---

## Where to Inspect First (2-Minute Code Reading Map)

| Area | File | What to Check |
| --- | --- | --- |
| **Architectural & Size Guards** | [`backend/tests/test_domain_boundaries.py`](../../backend/tests/test_domain_boundaries.py)<br>[`scripts/check_code_health.py`](../../scripts/check_code_health.py) | AST checks for acyclic domain imports & single aggregate write ownership; CI `<= 1,500 lines` / `<= 90 KiB` & zero-duplicate-script guard |
| **Deterministic 5-State Gate** | [`backend/app/domains/quality_gates/engine.py`](../../backend/app/domains/quality_gates/engine.py) | Pure `PASS`/`FAIL`/`WARNING`/`SKIPPED`/`ERROR` policy evaluation and `DIRECT`/`LIMITED`/`INCOMPATIBLE` comparability |
| **Zero-Port IPC & Job Objects** | [`backend/app/desktop_ipc.py`](../../backend/app/desktop_ipc.py)<br>[`hostd/aof_hostd/process_win32.py`](../../hostd/aof_hostd/process_win32.py) | `PIPE_REJECT_REMOTE_CLIENTS` + `D:(A;;GA;;;OW)` DACL; `CREATE_SUSPENDED` + `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` |
| **Compose & Delivery Guard** | [`backend/app/adapters/deploy/compose_guard.py`](../../backend/app/adapters/deploy/compose_guard.py) | Non-privileged Compose validation, bind-mount jailing, and `PROTECTED` `@sha256` digest lock |
| **Worker SSE & Multi-Engine Runner** | [`infrastructure/jenkins/agent-untrusted/aof_eval_runner.py`](../../infrastructure/jenkins/agent-untrusted/aof_eval_runner.py) | JSON/W3C SSE SUTs, multi-turn loops, `AOF_EVAL_CONCURRENCY` parallel execution, and composite `Deterministic`/`DeepEval`/`Promptfoo` reports |
| **Local Eval SDK & Failure Flywheel** | [`backend/app/domains/evaluations/local_sdk.py`](../../backend/app/domains/evaluations/local_sdk.py)<br>[`backend/app/adapters/observability/trace_import.py`](../../backend/app/adapters/observability/trace_import.py)<br>[`backend/app/domains/evaluations/failure_flywheel.py`](../../backend/app/domains/evaluations/failure_flywheel.py) | Server-assigned `LOCAL_SDK` / `SELF_REPORTED` guards (`ADR-0019`); zero-dependency OTLP/OpenInference/JSONL normalization, `T4/T5` isolation, and `ORACLE_ANCHOR_REQUIRED` (`ADR-0020`) |
| **Case-by-Case Diff & Attribution** | [`backend/app/domains/quality_gates/case_diff.py`](../../backend/app/domains/quality_gates/case_diff.py) | Paginated case-by-case matrix, exact 6-decimal `DIRECT` deltas, Binary Rubric & trajectory diffs, and deterministic Gate-Rule Attribution |
| **Real-World Third-Party OSS Case Study** | [`docs/case-studies/fastapi-langgraph-agent-dogfooding.md`](../case-studies/fastapi-langgraph-agent-dogfooding.md) | End-to-end onboarding of a 2,784-star FastAPI + LangGraph repo, catching regressions where `pytest` passes 12/12, and volume-preserving Compose rollback |
