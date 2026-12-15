# ADR 0014 — Scoped agent operations and coding agent integration boundary (`v1.7`)

**Status:** Proposed (high-level scope, dependencies & boundaries agreed for `v1.7`; detailed protocol bindings and reliability mechanics intentionally deferred until after `v1.6`).
**Respects:** [ADR 0004](0004-deterministic-five-state-quality-gate.md), [ADR 0010](0010-project-context-structured-memory-and-transitive-egress.md).

## Context

In `v1.7 Agent Integration`, external coding agents should be able to connect to AgentOpsFlow through a unified, reliable development operation interface without introducing a second autonomous Coding Agent Harness or undermining human-governed security boundaries.

## Decision (Boundary Commitments Only)

1. **Thin Scoped Operation Catalog Over Existing Domains**:
   - Expose a narrow, typed catalog of authorized operations over existing domain services (project/stack inspection, `v1.6` dev runtime inspection/start/stop, pipeline trigger, test/evidence inspection, diagnostics, remediation proposal & verification)—each declaring required role, resource scope, input schema, role-filtered output projection, side-effect class, idempotency requirement, approval requirement, egress class, and audit operation.
   - Do **not** build a heavy proprietary standalone Coding Agent Harness.
2. **Hard Anti-Privilege-Escalation Guardrails**:
   - Connected coding agents must **never** receive automatic authority to read sealed/hidden evaluation answers, modify protected `QualityGatePolicy` rules or calibration labels, approve their own generated test candidates or `RemediationProposal` patches, grant `GateWaiver` overrides, or authorize/dispatch production `Release` operations.
3. **Reliability & Optionality**:
   - Enforce idempotent mutating commands, restart-safe reconciliation, and complete platform operability when agent integration is disabled.

## Deferred Until `v1.7` Design Phase

- Specific transport adapter bindings (e.g., MCP/REST operation schema), external agent session telemetry, and detailed timeout/cancellation policies.
