# ADR 0013 — Local Dev Workspace runtime execution boundary (`v1.6`)

**Status:** Proposed (high-level scope, dependencies & boundaries agreed for `v1.6`; detailed schema and API design intentionally deferred until after `v1.5`).
**Respects:** [ADR 0001](0001-modular-monolith-without-celery.md), `AGENTS.md` §4 (Control Plane vs. Execution Plane).

## Context

Developers want AgentOpsFlow (`v1.6 Local Dev Workspace`) to discover local projects, inspect runtime environments, manage processes and ports, and provide one-click start/stop. Spawning user project processes directly inside the FastAPI Control Plane process would violate `AGENTS.md` §4 and risk leaking Control Plane secrets or destabilizing the API.

## Decision (Boundary Commitments Only)

1. **Control Plane vs. Execution Plane Split**:
   - FastAPI owns discovery authorization, runtime specification persistence, start/stop command intent (`client_run_token` + idempotency), port allocation policy, permissions, and audit entries.
   - All actual runtime inspection, process-group startup/shutdown, port observation, health probing, and bounded log collection are isolated behind an execution-side `DevelopmentRuntimeProvider` `Protocol`.
2. **Reuse Existing Domain Assets**:
   - Reuse existing `Project` ownership and `RuleBasedProjectDetector` (`StackProfile` + user overrides) for bounded, zero-code-execution static discovery.
3. **Strict Operational Invariants**:
   - A local development runtime process is **never** a `Release` and grants zero staging/production deployment authority.
   - Enforce explicit port-lease exclusion, process-group ownership verification (guarding against stale PID reuse so unrelated host processes are never terminated), bounded log retention, and token-based restart reconciliation.

## Deferred Until `v1.6` Design Phase

- Concrete runtime-instance and port-lease tables, local execution host packaging, and UI workspace interaction details.
