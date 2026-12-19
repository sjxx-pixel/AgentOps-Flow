# ADR 0007 — Protected evaluation execution and evidence authority

**Status:** Accepted architectural direction (`v1.4-A` Control Plane authority separation audited at `0e2d7d8`; `v1.4-B` Control Plane `EvalExecution`, Ed25519 Wire v2 ingestion, `MetricRegistry`/`derived_status`, and `eval_call_records` implemented at `fb906b9`, `Alembic 0005–0007`). **Execution-plane production topology** (Stage 1 Dedicated Linux Verifier Worker, Control-Plane Ed25519 bootstrap private-key decoupling from `main.py`/`attestation.py`, verifier-only authoritative source separation outside SUT-visible `input_json`, and production slimming of `protected_runner.py` / `protected_judge.py`) is consolidated under **`v1.6-B` (`P11-C`)** per [ADR 0016](0016-agent-workflow-architecture-and-roadmap-realignment.md); protected `PLATFORM_ATTESTED` production qualification remains strictly **`BLOCKED` / Fail-Closed** until verified live.
**Supersedes / Extends:** Extends [ADR 0002](0002-jenkins-jcasc-trust-split.md) without weakening existing `untrusted-eval` vs `trusted-cd` isolation.

## Context

In Developer `v1.0–v1.3`, `untrusted-eval` executes repository evaluation scripts alongside application source code (`app/`, `src/`), the full `.aof_dataset.jsonl` (including expected answers/tools/contexts), stage-scoped LLM API keys, and `eval_report.json` production. While this keeps `untrusted-eval` strictly isolated from `trusted-cd` and the host Docker socket, it allows untrusted or reward-hacking application code to read reference answers or self-report fabricated scores into a deterministic `GateEngine`.

## Decision

1. **Orthogonal Server-Controlled Origin & Trust (`v1.4-A`)**:
   - Every `EvalRun` records server-assigned `origin` (`LEGACY`, `MANUAL_IMPORT`, `REPOSITORY_RUNNER`, `PLATFORM_RUNNER`, `CACHE`) and orthogonal `trust_level` (`UNVERIFIED`, `SELF_REPORTED`, `OBSERVED`, `ATTESTED`).
   - Client payloads can never self-elevate `origin` or `trust_level`. Cache materialization never elevates trust above its verified source.
   - Manual imports and scheduled executions occupy separate identity spaces so manual submissions cannot overwrite or collide with scheduled runs.
2. **Execution-Plane Authority Split (`v1.4-B`, Proposed Mechanics)**:
   - Separate protected evaluation into: (a) an isolated **SUT** receiving only projected inputs (no expected answers, no Judge credentials, no signing keys), (b) a platform-controlled **Input-only Runner** & **Independent Recorder** capturing immutable request/response/tool/retrieval observations and call records, and (c) a **Protected Evaluator / Verifier** computing deterministic assertions first, invoking optional calibrated Judges, and emitting a **Wire Protocol v2** manifest attested with a local Ed25519 signature bound to a single-use server `execution_id` + challenge.
   - Keep **Wire Protocol v1** fully compatible for existing demos and exploratory/custom repository scripts, explicitly classified as `SELF_REPORTED` or `UNVERIFIED`.
   - Start Developer Edition verifiers on demand to stay within the `< 2 GiB` idle RAM budget.
3. **Backend Programmatic Derivation**:
   - Introduce a versioned `MetricRegistry` and compiled dataset applicability manifest so workers cannot manipulate metric denominators (`applicable_results` fallback removed for protected scoring) or spoof `CriticalCasePassRate` via contradictory self-reported `case.status`.
   - Recompute latency percentiles, token counts, and costs from verified `eval_call_records`; keep unavailable metrics explicitly `null`.

## Consequences

- Preserves deterministic `GateEngine` replayability by guaranteeing that protected gate inputs represent authentic, complete execution evidence.
- Preserves backward compatibility with Wire v1 demos while preventing unverified or self-reported reports from silently authorizing protected Baselines or production Releases.
