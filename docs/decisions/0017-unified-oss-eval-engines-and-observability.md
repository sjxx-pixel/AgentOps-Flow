# ADR 0017 — Unified OSS Evaluation Engines, Retirement of Self-Built Judge/Calibration, and Optional External Observability

**Status:** Accepted  
**Amends:** [ADR 0007](0007-protected-evaluation-execution-and-evidence-authority.md), [ADR 0008](0008-two-level-judge-calibration-citations-and-uncertainty.md), [ADR 0011](0011-platform-independent-verification-and-anti-gaming.md), [ADR 0016](0016-agent-workflow-architecture-and-roadmap-realignment.md)  
**Preserves unchanged:** [ADR 0001](0001-modular-monolith-without-celery.md), [ADR 0002](0002-jenkins-jcasc-trust-split.md), [ADR 0003](0003-workspace-scoped-portable-persistence.md), [ADR 0004](0004-deterministic-five-state-quality-gate.md), [ADR 0005](0005-apache2-license-and-dependency-policy.md), [ADR 0012](0012-protected-delivery-and-executable-provenance.md), [ADR 0013](0013-local-dev-workspace-runtime-boundary.md), [ADR 0014](0014-scoped-agent-integration-boundary.md), [ADR 0015](0015-risk-tiered-audit-convergence-and-code-health.md)

## Context

Code-grounded audits of the evaluation stack surfaced four structural problems:

1. **Unwired Self-Built Judge & Runner Stack (~3,900+ LOC):** `templates/evaluations/universal_llm_judge.py`, `backend/app/adapters/eval/protected_judge.py`, `backend/app/adapters/eval/protected_runner.py`, and starter templates (`run_custom_eval_template.py`, `deepeval_runner.py`) had zero production callers while duplicating LLM transport and bespoke grading logic already maintained by permissive open-source evaluation frameworks.
2. **Bespoke Calibration Deadlock Against OSS Engines:** `evaluations/calibrations.py` and the `judge_calibrations` table enforced a bespoke 6-tuple Clopper-Pearson gate ceremony tied to `aof_judge_config` fingerprints emitted only by the unwired `ProtectedJudgeEvaluator`. Under default `STANDARD_PRODUCTION` policies, any semantic metric emitted by DeepEval or Promptfoo failed closed with `JUDGE_CALIBRATION_MISSING`.
3. **Single-Engine Pipeline Bottleneck:** `stages[eval].parameters` lacked a typed composable engine contract or version-override mechanism, forcing users into a binary `deterministic` vs `live` switch or ad-hoc repo scripts.
4. **Missing Optional Observability Integration:** `StructuredLogObservabilityAdapter` was hardcoded with no workspace observability configuration, no safe trace links on `EvalCaseResult`, and no governed way to stage failed production traces (e.g., from an external Langfuse instance) as human-reviewed `EvaluationCandidate` drafts.

## Decision

### 1. Unified Composable `EvalProvider` Contract (Control Plane Plans & Normalizes; Untrusted Worker Executes)

- Preserve strict Control Plane vs. Execution Plane isolation ([ADR 0002](0002-jenkins-jcasc-trust-split.md), `AGENTS.md` §4): FastAPI never executes DeepEval, Promptfoo, or SUT code.
- Define one typed `EvalStageConfig` / `EvalEngineConfig` schema (`provider ∈ {"deterministic", "deepeval", "promptfoo"}`, `enabled`, strict `X.Y.Z` `version` override or `null` for worker-pinned default, disjoint `metrics`, and provider `config`).
- Execute all enabled engines sequentially inside the untrusted Jenkins worker (`/opt/aof/aof_eval_runner.py`) and emit **one composite `eval_report.json`** ingested into **one `EvalRun`** per `(pipeline_run_id, dataset_version_id)`, preserving Wire v1 single-engine report compatibility for custom demo scripts.
- Persist resolved engine metadata on `eval_runs.engines_json` (list of `{provider, version, version_source, status, config_sha256, failure_reason?}`) and `eval_runs.engine_versions_json` (`dict[provider, semver]`).
- Enforce single-owner metric mapping (`METRIC_REGISTRY_VERSION = "registry-v3"`):
  - `deterministic` (zero-LLM offline default): `ExactMatch`, `IntentAccuracy`, `TaskCompletionRate`, `MRR`, `Recall@k`, `ToolSelectionAccuracy`, `ToolArgumentAccuracy`, `ToolSequenceMatch`, `SafetyPass`, `SourceAttributionAccuracy`, `CriticalCasePassRate`, `StructuredAssertionPass`, `AuthoritativeCorrectness`.
  - `deepeval` (Apache-2.0, requires LLM): `Faithfulness`, `AnswerRelevancy`, `ContextPrecision`, `ContextRecall`, `ContextualPrecision`, `ContextualRecall`, `ContextualRelevancy`, `ToolCorrectness`, `MultiTurnConsistency`, `AuthoritativeSemanticCorrectness`.
  - `promptfoo` (MIT, red-team & blackbox assertions): `PromptInjectionPassRate`, `PiiLeakagePassRate`, `JailbreakPassRate`, `RedTeamPassRate`.
- Enforce **Fail-Closed** ingestion via `EvalReportIngestor` with canonical error codes: `MISSING_ENGINE_REPORT`, `ENGINE_SCHEMA_MISMATCH`, `ENGINE_VERSION_MISMATCH`, `METRIC_OWNERSHIP_CONFLICT`, and `EGRESS_DENIED`.

### 2. Dual-Track Engine Versioning & Baseline Comparability

- **Pinned Default:** `infrastructure/jenkins/agent-untrusted/Dockerfile` bakes pinned versions of `deepeval` (Apache-2.0) and `promptfoo` (MIT) compliant with [ADR 0005](0005-apache2-license-and-dependency-policy.md).
- **Optional Strict Override:** When a user specifies `version: "X.Y.Z"` (validated strictly against `^\d+\.\d+\.\d+$`), the worker invokes `uv run --with deepeval==X.Y.Z` or `npx --yes promptfoo@X.Y.Z` via list arguments (`shell=False`) and records `version_source = "user_override"`.
- **Comparability & Cache Invalidation:** `GateEngine.comparability()` compares `engine_versions_json` alongside `eval_config_hash` and dataset `content_hash`; any engine version drift classifies comparability as `LIMITED`, causing `BASELINE_DELTA` rules to fail closed (`ERROR: INCOMPATIBLE_BASELINE`). `compute_cache_key()` includes `engines_plan_sha256` so engine or version changes automatically invalidate cached runs.

### 3. Retirement of Self-Built Judge & Bespoke Calibration Ceremony

- Delete `templates/evaluations/universal_llm_judge.py`, `templates/evaluations/run_custom_eval_template.py`, `templates/evaluations/deepeval_runner.py`, `backend/app/adapters/eval/protected_judge.py`, `backend/app/adapters/eval/protected_runner.py`, `backend/app/adapters/eval/deepeval.py`, and `backend/app/domains/evaluations/calibrations.py`.
- Drop the `judge_calibrations` table and `eval_runs.judge_calibration_id` via portable Alembic migration `0019` (with full SQLite + PostgreSQL upgrade and downgrade support).
- Remove dead calibration routes, call-record API routes, and the duplicate direct `promote-failures` route (retaining `stage-from-failure` -> human-approved `EvaluationCandidate` -> `publish-approved`).
- Preserve core trustworthy-evaluation controls:
  - 5-state deterministic `GateEngine` (`PASS`, `FAIL`, `WARNING`, `SKIPPED`, `ERROR`), Fail-Closed on missing/malformed/egress-denied/mismatched engine reports.
  - Risk-tier governance: `DEV_EXPLORATORY` blocked on protected environments; `HIGH_RISK_PRODUCTION` requires a deterministic hard gate (`TEST` or `deterministic`-owned `EVAL` `BLOCK` rule) plus mandatory durable `GateHumanReview`.
  - Pure deterministic UTF-8 span verification (`evaluations/citations.py`) and `$aof_assertions` / Playbook / Test Agent candidate governance.
  - Platform QA anti-gaming redlines (`AGENTS.md` §9) and executable `A0–A4` ablation verification.

### 4. Optional External `ObservabilityProvider` (Langfuse)

- Keep default `docker-compose.yml` completely free of Langfuse, ClickHouse, or Redis containers.
- Keep `backend/pyproject.toml` free of new third-party SDK dependencies ([ADR 0005](0005-apache2-license-and-dependency-policy.md)): implement `LangfuseObservabilityAdapter` with pure `httpx` + existing SSRF pinned transport, 10s timeout, 4 MiB response cap, and `Redactor` scrubbing.
- Persist non-secret settings in `workspaces.observability_settings_json` (`ObservabilitySettings`, disabled `provider="none"` by default) and store Langfuse API keys encrypted via `SecretProvider` as Vault `Credential(kind="langfuse")`.
- Persist optional `eval_case_results.external_trace_id` and Control-Plane-resolved `http(s)` `external_trace_url`. Outages or misconfigurations in external observability never block CI runs or quality gates.
- Support optional failed-trace import strictly as **DRAFT** `EvaluationCandidate` rows subject to mandatory human review before dataset publication.

## Consequences

- **Positive:** Net reduction of >2,000 LOC of unwired/duplicate code; eliminates parallel evaluation paths; unlocks industry-standard DeepEval semantic metrics and Promptfoo red-team security testing under strict deterministic quality gates; enables optional Langfuse trace links and failure-driven regression datasets with zero default operational footprint.
- **Trade-offs:** Users who previously depended on project-level `JudgeCalibration` records lose that workflow and instead rely on deterministic hard gates, `GateHumanReview` on high-risk production tiers, and exact OSS engine/version pinning. Projects choosing `version` overrides incur worker package resolution latency on cold cache.
