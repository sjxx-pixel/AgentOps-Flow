# Architecture & Engineering Trade-Offs Tour (3-Minute Guide)

This guide highlights the structural choices behind AgentOpsFlow and points directly to the files and automated checks that enforce them. For complete specifications, see [System Design](system-design.md), [Security Boundaries](security-boundaries.md), and the [ADRs](../decisions/).

---

## 1. Modular Monolith Without Celery (`ADR-0001`)

AgentOpsFlow's Developer Edition runs as **one FastAPI Control Plane process** with an in-process periodic reconciler (`backend/app/reconciliation.py`) and zero Redis/Celery dependencies. Durable intent, idempotency keys, locks, and run tokens live in SQL so process restarts delay polling without losing or double-triggering work.

- **Deep domain modules, zero pass-through layers:** Business invariants live directly in `backend/app/domains/<domain>/` beside SQLAlchemy queries and injected `Protocol` seams (`backend/app/adapters/`). There are no shallow `repositories/`, `services/`, or CQRS wrapper layers.
- **AST-enforced architectural boundaries:** [`backend/tests/test_domain_boundaries.py`](../../backend/tests/test_domain_boundaries.py) parses every module under `app/domains/` and `app/core/` using Python's stdlib `ast` to enforce:
  - Strictly acyclic domain dependencies (`audit` / `workspaces` / `projects` ← `evaluations` ← `quality_gates` ← `deployments` ← `pipelines`);
  - Zero disallowed cross-domain imports (`LEGACY_DISALLOWED_IMPORTS == frozenset()`);
  - Zero private (`_`-prefixed) cross-domain imports (`LEGACY_PRIVATE_IMPORTS == frozenset()`);
  - Single write ownership per ORM aggregate (`AGGREGATE_OWNERS`);
  - Zero business policy leaking into `app/core/`.
- **Strict complexity ceiling:** [`backend/pyproject.toml`](../../backend/pyproject.toml) enforces Ruff `C901 <= 15` across **100% of `backend/app/` and `backend/tests/` with zero per-file exemptions**.

---

## 2. Control Plane vs. Execution Plane Isolation & Fail-Closed Gates (`ADR-0002`, `ADR-0004`, `ADR-0012`)

- **No untrusted execution in the API process:** FastAPI manages auth, encrypted credentials, immutable snapshots, gate verdicts, and audit trails. All repository checkouts, unit tests, AI evaluations, Docker builds, and deployments run in isolated execution workers (`untrusted-eval` vs. `trusted-cd`), while the Jenkins controller runs zero executors.
- **Deterministic 5-state `GateEngine`:** Release pass/fail authority is never delegated to free-form LLM text. `GateEngine` is pure, policy-driven, and distinguishes `PASS`, `FAIL`, `WARNING`, `SKIPPED`, and `ERROR`. Missing evaluation reports, crashed evaluators, schema/version drift, or denied egress fail closed as `ERROR` and block protected releases.
- **Live cross-boundary re-verification:** Gate evaluation, human approval, and pre-dispatch reconciliation re-verify live database state, immutable authorization snapshots (`authorization_snapshot_sha256`), and artifact/Compose digests outside open DB transactions so external I/O never holds database locks.

---

## 3. Proactive Simplification Over Feature Accretion (`ADR-0017`)

During `v1.4–v1.6`, AgentOpsFlow prototyped an internal universal LLM judge and bespoke `JudgeCalibration` workflow. In [`ADR-0017`](../decisions/0017-unified-oss-eval-engines-and-observability.md) (`Alembic 0019`), we **deliberately retired** those custom judge/calibration modules (`universal_llm_judge.py`, `protected_judge.py`, `protected_runner.py`, and the `judge_calibrations` table) to keep the platform focused on what it uniquely owns:

- **Composable OSS evaluation engines:** Built-in zero-LLM `deterministic` assertions and agent trajectory metrics (`ToolSelectionAccuracy`, `ToolArgumentAccuracy`, `TrajectoryEfficiency`, `ToolRecoveryRate`), plus pinned/overridable **DeepEval** and **Promptfoo** engines with disjoint per-engine metric attribution.
- **Native W3C SSE SUT adaptation (`sut_protocol` / `sut_sse`):** Bounded, wall-clock-deadline `text/event-stream` evaluation directly in the worker runner (`infrastructure/jenkins/agent-untrusted/aof_eval_runner.py`) with real `ttft_ms`, token, latency, and cost telemetry—no external streaming bridge required.
- **Zero-container optional observability:** External Langfuse integration uses pure `httpx`, is disabled by default, and adds zero default containers.

---

## 4. Local-First Security Boundaries & Zero-Port Desktop IPC (`ADR-0006`, `ADR-0013`, `ADR-0014`, `ADR-0018`)

- **Private code stays local:** Full CI/CD, evaluation, and deployment run either against internal/self-hosted Git servers (with workspace SSRF host allowlists, custom CA bundles, and dedicated SSH keys) or **immutable local source snapshots** (auto-excluding `.env`, keys, and build caches).
- **Zero-port Desktop shell:** The Windows Tauri 2 app talks to its local sidecar over a Named Pipe secured with `PIPE_REJECT_REMOTE_CLIENTS` and an owner-only DACL (`backend/app/desktop_ipc.py`), binds zero default TCP ports, and guarantees zero orphan child processes via Win32 Job Objects (`KILL_ON_JOB_CLOSE`).
- **Defense-in-depth across high-risk surfaces:**
  - `compose_guard.py` blocks `privileged`, host namespaces/devices, path-escaping bind mounts, and enforces `@sha256` digest locks on `PROTECTED` environments;
  - `aof-hostd` executes only confirmed `shell=False` launch profiles and cleans full process trees;
  - `StreamingRedactor` scrubs active and rotated secrets from logs, SSE streams, and diagnostics;
  - Inbound MCP tokens (`aof_tok_`) are workspace-scoped, revocable, and carry zero waiver or protected-release approval authority.

---

## 5. Portable Persistence & Honest Verification Boundaries (`ADR-0003`, `ADR-0011`, `ADR-0015`)

- **PostgreSQL-portable from day one:** Every core table carries a non-null `workspace_id`, composite `(workspace_id, id)` index, UTC `DateTime(timezone=True)`, exact `Numeric(12, 6)` for scores/thresholds/costs (never `Float`), and `version_no` optimistic concurrency CAS. Alembic `0001 → 0023` is verified in public CI on **both SQLite and a live PostgreSQL 16 service container** (upgrade → downgrade → upgrade + ORM `compare_metadata` drift check).
- **Honest edition & acceptance boundaries:** Developer Edition (`v1.9.6`) is implemented and verified; `v2.0` Team Edition and `v3.0` Enterprise Edition remain explicitly **Planned** ([Deployment Editions](../product/deployment-editions.md)). High-assurance external blind QA (`Wave Q3`, `V1–V6` ablation) remains explicitly marked `BLOCKED` on unavailable external sealed corpora rather than faked with synthetic tests ([ADR-0011](../decisions/0011-platform-independent-verification-and-anti-gaming.md)).

---

## Where to Inspect First (2-Minute Code Reading Map)

| Area | File | What to Check |
| --- | --- | --- |
| **Architectural Guards** | [`backend/tests/test_domain_boundaries.py`](../../backend/tests/test_domain_boundaries.py) | AST checks for acyclic domain imports, zero private cross-domain calls, and single aggregate write ownership |
| **Deterministic 5-State Gate** | [`backend/app/domains/quality_gates/engine.py`](../../backend/app/domains/quality_gates/engine.py) | Pure, deterministic `PASS`/`FAIL`/`WARNING`/`SKIPPED`/`ERROR` policy evaluation |
| **Compose & Delivery Guard** | [`backend/app/adapters/deploy/compose_guard.py`](../../backend/app/adapters/deploy/compose_guard.py) | Non-privileged Compose validation, bind-mount jailing, and `PROTECTED` `@sha256` lock |
| **Worker SSE & Multi-Engine Runner** | [`infrastructure/jenkins/agent-untrusted/aof_eval_runner.py`](../../infrastructure/jenkins/agent-untrusted/aof_eval_runner.py) | Zero-dependency stdlib worker runner supporting JSON/SSE SUTs, trajectory metrics, and composite reports |
| **Public CI Verification** | [`.github/workflows/ci.yml`](../../.github/workflows/ci.yml) | Backend SQLite suite + Ruff (`C901 <= 15`), live PostgreSQL 16 migration drill, `order-support-agent` regression demo, live SSE SUT + Gate contract check, and frontend typecheck/Vitest/build |
