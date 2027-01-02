# ADR 0019 — Local Eval SDK, `aof eval` Inner-Loop CLI, and `LOCAL_SDK` Trust Boundary

**Status:** Accepted (`feat/local-eval-sdk-cli`)
**Extends:** [ADR 0004](0004-deterministic-five-state-quality-gate.md), [ADR 0007](0007-protected-evaluation-execution-and-evidence-authority.md), [ADR 0014](0014-scoped-agent-integration-boundary.md), [ADR 0017](0017-unified-oss-eval-engines-and-observability.md).

## Context

Isolated CI evaluation via Jenkins (`untrusted-eval` and Wire v2 `PLATFORM_ATTESTED` execution) provides clean source checkout, reproducibility, and protection against developer-workstation tampering, which are essential for protected **Baseline** pinning and **Release** gating. However, during active prompt, tool-schema, and agent-logic iteration, waiting for a full container/CI checkout loop adds tens of seconds to minutes of feedback latency per change.

Developers need a sub-second local inner loop—defining datasets, agent tasks, custom `@scorer` functions, and zero-LLM deterministic trajectory/assertion checks in a few lines of Python or TypeScript, running `aof eval` locally without Jenkins, and pushing Wire v1 results over `127.0.0.1` HTTP or the zero-port Desktop Named Pipe / Unix Domain Socket for immediate inspection in the Case-by-Case Side-by-Side Diff Workbench.

At the same time, workstation executions run inside the developer's mutable local environment alongside unisolated code, expected answers, and local credentials. If local SDK runs shared the same `origin` as CI-scheduled `REPOSITORY_RUNNER` runs (both of which carry `trust_level = SELF_REPORTED` under Wire v1), a local workstation script could pollute the Control Plane evaluation cache, overwrite a project's **Baseline**, or satisfy a `DeploymentEnvironment` configured with `minimum_evidence_trust` of `UNVERIFIED` or `SELF_REPORTED`.

## Decision

1. **Dedicated Server-Assigned `LOCAL_SDK` Origin & Trigger Type**:
   - Extend `EvalRun.origin` with `LOCAL_SDK` and `PipelineRun.trigger_type` with `LOCAL_SDK` (`Alembic 0024`, batch-compatible across SQLite and PostgreSQL 16 with zero new tables).
   - Completed local SDK submissions ingested through `POST /api/v1/projects/{id}/local-eval-runs` pass through the single authoritative `EvalReportIngestor`, `MetricRegistry` (`registry-v4`), `$aof_assertions` recomputation, and secret `Redactor`, receiving server-assigned `origin = "LOCAL_SDK"`, `trust_level = "SELF_REPORTED"`, and `integrity_status = "VERIFIED"` (or `trust_level = "UNVERIFIED"` and `integrity_status = "FAILED"` when `status = "ERROR"`). Clients can never override `origin` or `trust_level`.

2. **Strict Non-Eligibility for Protected Baselines, CI Cache, and Releases (Fail-Closed)**:
   - **No Baseline Authority:** `validate_baseline_eligibility` rejects `EvalRun.origin == "LOCAL_SDK"` and `PipelineRun.trigger_type == "LOCAL_SDK"` with `409 BASELINE_INELIGIBLE`.
   - **No Release / Delivery Authority:** `LOCAL_SDK` runs do not persist an authoritative `QualityGateDecision` (computing a deterministic `GateEngine` `POLICY_PREVIEW` over `EVAL` and `BASELINE_DELTA` rules instead), and `require_delivery_run`, `validate_run_delivery_authority`, and `check_delivery_gate_eligibility` unconditionally reject `LOCAL_SDK` runs and `LOCAL_SDK` evaluation evidence from authorizing any **Release** (`409 UNTRUSTED_EXECUTION_AUTHORITY` / `409 GATE_BLOCKED`), regardless of the target environment's `minimum_evidence_trust`.
   - **No CI Cache Pollution or CI Retry:** `LOCAL_SDK` runs never attach `cache_key_sha256` / `verified_evidence_sha256` for CI cache reuse, are excluded from `dispatch.py` cache lookups, and cannot be retried on the CI engine (`POST /runs/{id}/retry` rejects `LOCAL_SDK`).

3. **Zero-Dependency Python & TypeScript Eval SDKs + Unified Local Transport**:
   - Provide zero-external-dependency Python (`sdk/python`, `aof_eval_sdk` + `aof eval` CLI) and TypeScript (`sdk/typescript`, `@agentopsflow/eval-sdk` + `aof-eval` CLI) packages implementing identical canonical JSON SHA-256 hashing, built-in zero-LLM scorers (`ExactMatch`, `$aof_assertions` `StructuredAssertionPass`, `ToolSequenceMatch` / `ToolSelectionAccuracy` / `ToolArgumentAccuracy` / `TrajectoryEfficiency` / `ToolRecoveryRate`, `SourceAttributionAccuracy`), custom `custom.<name>` scorers, and Wire Protocol v1 assembly.
   - Support both loopback HTTP (`127.0.0.1` / `localhost` / `::1` enforced by default to prevent accidental credential/dataset egress) and zero-port Desktop Named Pipe / UDS IPC, authenticating via either human JWT or narrow inner-loop `AgentApiToken` (`aof_tok_...` with `operator` role and `Principal.machine = True`, keeping admin, candidate-approval, waiver, and release endpoints strictly closed to machine tokens).
   - Reuse existing `EvalDatasetVersion` rows by canonical `content_sha256` on inline SDK runs so consecutive inner-loop iterations achieve `DIRECT` comparability in the Side-by-Side Diff Workbench automatically, without forging `HUMAN_ATTESTED_IMPORT` approval manifests.

## Consequences

- **Positive:** Reduces prompt/agent evaluation iteration from minutes (full CI checkout) to sub-second local execution with 1-click Side-by-Side Diff Workbench links, while reusing one canonical `EvalReportIngestor` and `GateEngine`.
- **Positive:** Preserves hard separation between exploratory local workstation evidence (`LOCAL_SDK` / `SELF_REPORTED`) and CI-scheduled or attested evidence (`REPOSITORY_RUNNER` / `PLATFORM_RUNNER`), with zero extra background services and zero impact on the `< 2 GiB` single-node RAM budget.
- **Trade-off:** Promoting a winning local iteration to a project **Baseline** or **Release** requires committing/snapshotting the change and running an isolated CI **Pipeline Run**—an intentional friction boundary ensuring governance integrity.
