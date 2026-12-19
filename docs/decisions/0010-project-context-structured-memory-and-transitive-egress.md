# ADR 0010 — Project context, structured SQL memory, and transitive egress

**Status:** Accepted architectural boundaries (staged across **`v1.5`** minimal `ProjectContextReader` and **`v1.6`** full SQL memory, knowledge projections & transitive egress interlock per [ADR 0016](0016-agent-workflow-architecture-and-roadmap-realignment.md)); concrete table indexes and retention jobs **Proposed** (not yet implemented).
**Extends:** [ADR 0001](0001-modular-monolith-without-celery.md), [ADR 0003](0003-workspace-scoped-portable-persistence.md).

## Context

Multiple workflows—Test Design (`v1.6`), LLM Judge, Failure Diagnostics, Guarded Remediation (`v1.7`), Local Dev Workspace (`v1.5`), and Scoped Agent Integration (`v1.7`)—require structured project knowledge and historical lessons. Building separate memory stores or mandating a vector database would duplicate domain state, violate the Developer `< 2 GiB` RAM budget, and risk leaking hidden test answers or restricted datasets.

## Decision

1. **Five Distinct Knowledge Boundaries**:
   - Keep **Agent Memory**, **Project Knowledge**, **External Domain Knowledge**, **Evaluation Dataset**, and **Evidence Store** explicitly separate. Only approved `Evaluation Dataset` versions and integrity-verified `Evidence Store` records may determine protected `GateDecision` outcomes.
2. **SQL-First Structured Agent Memory**:
   - Reuse existing SQL domain assets (`StackProfile`, `DiagnosticReport` + feedback, `EvalCaseResult`, `RemediationProposal`, `QualityGateDecision`) plus one lightweight `project_context_notes` table for reviewed project rules/lessons.
   - Do **not** require a vector database, embedding daemon, or standalone memory microservice.
3. **Role-Scoped `ProjectContextReader` Projections (Application Composition Boundary)**:
   - Because `ProjectContext` aggregates read-only facts across multiple domains (`projects`, `local_workspace`, `knowledge`, `evaluations`, `quality_gates`, `diagnostics`, `remediations`), implement `ProjectContextReader` as a thin read-only composition module at the application boundary (e.g., `backend/app/project_context.py`, mirroring `backend/app/reconciliation.py`) rather than placing cross-domain upward imports inside `domains/projects/`.
   - Expose one typed reader returning `(projection, provenance, effective_egress)` scoped to `(AccessContext, Project, consumer_role, revision)`:
     - **Local Dev Workspace (`v1.5` MVP)**: confirmed stack, multi-service runtime definitions, status/health summary, provenance digest, and fail-closed effective egress (no raw secrets, unrestricted absolute paths, or persistent Agent Memory tables yet).
     - **Test Design (`v1.6`)**: approved specs, authorized knowledge snapshots, historical failure categories (no hidden benchmark labels).
     - **Judge (`v1.6`)**: current Rubric, authorized reference evidence, target observations (no remediation proposals, expected verdicts, or target pass rates).
     - **Diagnostics (`v1.6`)**: authorized failure evidence and immutable gate facts (no secrets or cross-project data).
     - **Remediation / External Coding Agent (`v1.7`)**: sanitized failure categories, allowlisted source files, reviewed lessons, and confirmed runtime readouts (**strictly excluding hidden expected answers, calibration labels, and signing material**).
4. **Transitive Egress Interlock**:
   - Enforce `ExternalLLMAllowed = Workspace ∧ Project ∧ AllDatasets ∧ AllKnowledgeSnapshots ∧ AllEvidence ∧ AllMemory ∧ Destination` before any external evaluation, calibration, test generation, embedding, diagnostics, remediation, or agent call. Missing provenance fails closed.

## Consequences

- Eliminates duplicate context/memory subsystems while enforcing least-privilege information flow and end-to-end egress safety.
