# ADR 0014 — Scoped agent operations, hardened remediation, and coding agent integration boundary (`v1.7`)

**Status:** Proposed (refined for **`v1.7`** Scoped Agent Integration & Remediation per [ADR 0016](0016-agent-workflow-architecture-and-roadmap-realignment.md) on `2026-12-15`, retaining stable acceptance IDs **`AC99–AC102`**; concrete transport bindings deferred until `v1.7` design).
**Respects:** [ADR 0004](0004-deterministic-five-state-quality-gate.md), [ADR 0010](0010-project-context-structured-memory-and-transitive-egress.md), [ADR 0013](0013-local-dev-workspace-runtime-boundary.md), [ADR 0016](0016-agent-workflow-architecture-and-roadmap-realignment.md).

## Context

In `v1.7`, AgentOpsFlow completes two closely linked capabilities:
1. Hardening the experimental guarded auto-remediation subsystem shipped in `v1.3`/`v1.4-B` (`RT-02` flexible allowlisted source roots + `SOURCE_CHANGED` classification, `RT-05` single authoritative patch-size/format contract aligning `_PATCH_SYSTEM` [64 KiB] with `patch_guard.py` [32 KiB / strict Git diff / `<= 8` files / `<= 400` lines] and redacted `PATCH_REJECTED` diagnostics, and removing the legacy private import `remediations/proposals.py -> diagnostics._model_settings`).
2. Integrating existing external coding agents (such as Codex CLI or Claude Code) on demand without building a proprietary standalone Coding Agent Harness or relaxing human-governed security boundaries.

## Decision

1. **Dual Complementary Integration Surface Over Existing Domains**:
   - **Inbound Scoped Operation Catalog:** Expose a narrow, typed catalog of authorized operations over existing domain services (`projects`, `local_workspace` runtime inspection/start/stop, `pipelines` trigger/status, `evaluations` sanitized evidence/candidates, `diagnostics`, `remediations` proposal & verification). Every catalog operation explicitly declares: required role, resource scope, strict input schema, role-filtered output projection (`ProjectContextReader`), side-effect class, idempotency requirement, human approval requirement, egress class, and audit operation.
   - **Outbound Sandboxed Coding Agent Adapter (`RemediationLLMProvider` / Patch Proposal Adapter):** Allow opt-in delegation of bounded patch preparation to an external coding CLI adapter when explicitly configured by the user.
   - Do **not** build a heavy proprietary standalone Coding Agent Harness or mandate MCP/LangGraph upfront; choose concrete transport bindings (typed REST or thin MCP wrapper over the same catalog) only when `v1.7` implementation begins.
2. **External Coding CLI Execution Sandbox (Critical Anti-Escalation Boundary)**:
   - Because an external coding CLI possesses far broader OS capability than an HTTP API token, outbound coding adapters must execute **exclusively inside a disposable, isolated execution environment** receiving only: an isolated working copy or allowlisted source projection, sanitized diagnostic evidence, explicit resource/time budgets, and a constrained patch-output channel passed through `patch_guard.py`.
   - External coding adapters must **never** run against the developer's live working directory with inherited host credentials, home directory, personal CLI tokens, Docker socket, protected evaluation datasets, signing keys, gate configs, or deployment credentials. Where required isolation or transitive egress checks cannot be enforced, the adapter remains strictly disabled.
3. **Single Authorized Repair Attempt & Immutable Verification Boundary**:
   - **Repair Agent is disabled by default** and requires explicit per-project opt-in plus human approval boundaries.
   - Enforce a **durable automated repair attempt budget** (unique constraint keyed by `(workspace_id, source_pipeline_run_id)`) so restarts, retries, or distinct idempotency keys cannot spawn repeated automated proposals or self-healing loops.
   - Every verification executes as a separate `trigger_type="REMEDIATION"` child `PipelineRun` (`409 VERIFICATION_ONLY`: zero deployment, zero waiver, zero baseline authority), preserving the original failed `PipelineRun` and `GateDecision` immutably. Infrastructure/evaluator/calibration `ERROR` runs and pending `UNKNOWN` reviews are ineligible for automated repair.
   - Retain current remediation eligibility (requiring tests + bound evaluation) unless a separately specified traditional-test-only verification contract is explicitly approved.
4. **Hard Anti-Privilege-Escalation Guardrails**:
   - Connected agents must **never** read sealed/hidden evaluation answers or calibration labels, modify protected `QualityGatePolicy` rules or frozen acceptance datasets, approve their own `EvaluationCandidate`s or `RemediationProposal`s, grant `GateWaiver` overrides, or authorize/dispatch staging/production `Release` operations.
5. **Reliability & Full Optionality**:
   - Enforce idempotent mutating commands, restart-safe reconciliation, and 100% platform operability when agent integration and Repair Agent are disabled (`LLM-Optional`).

## Deferred Until `v1.7` Design Phase

- Concrete transport wire schema (REST vs optional thin MCP projection), external CLI container image packaging and quota telemetry, and any separate contract for traditional-CI-only remediation.
