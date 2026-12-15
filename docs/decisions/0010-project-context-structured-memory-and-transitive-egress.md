# ADR 0010 — Project context, structured SQL memory, and transitive egress

**Status:** Accepted architectural boundaries (`v1.4-B` / `v1.5`); concrete table indexes and retention jobs **Proposed** (not yet implemented).
**Extends:** [ADR 0001](0001-modular-monolith-without-celery.md), [ADR 0003](0003-workspace-scoped-portable-persistence.md).

## Context

Multiple workflows—Test Design, LLM Judge, Failure Diagnostics, Guarded Remediation, and later Local Dev Workspace (`v1.6`) and Agent Integration (`v1.7`)—require structured project knowledge and historical lessons. Building separate memory stores or mandating a vector database would duplicate domain state, violate the Developer `< 2 GiB` RAM budget, and risk leaking hidden test answers or restricted datasets.

## Decision

1. **Five Distinct Knowledge Boundaries**:
   - Keep **Agent Memory**, **Project Knowledge**, **External Domain Knowledge**, **Evaluation Dataset**, and **Evidence Store** explicitly separate. Only approved `Evaluation Dataset` versions and integrity-verified `Evidence Store` records may determine protected `GateDecision` outcomes.
2. **SQL-First Structured Agent Memory**:
   - Reuse existing SQL domain assets (`StackProfile`, `DiagnosticReport` + feedback, `EvalCaseResult`, `RemediationProposal`, `QualityGateDecision`) plus one lightweight `project_context_notes` table for reviewed project rules/lessons.
   - Do **not** require a vector database, embedding daemon, or standalone memory microservice.
3. **Role-Scoped `ProjectContextReader` Projections**:
   - Expose one domain reader returning `(projection, provenance, effective_egress)` scoped to `(AccessContext, Project, consumer_role, revision)`:
     - **Test Design**: approved specs, authorized knowledge snapshots, historical failure categories (no hidden benchmark labels).
     - **Judge**: current Rubric, authorized reference evidence, target observations (no remediation proposals, expected verdicts, or target pass rates).
     - **Diagnostics**: authorized failure evidence and immutable gate facts (no secrets or cross-project data).
     - **Remediation**: sanitized failure categories, allowlisted source files, reviewed lessons (**strictly excluding hidden expected answers, calibration labels, and signing material**).
     - **Local Dev Workspace / Coding Agent (`v1.6/v1.7`)**: confirmed stack/runtime commands and explicitly scoped readouts only.
4. **Transitive Egress Interlock**:
   - Enforce `ExternalLLMAllowed = Workspace ∧ Project ∧ AllDatasets ∧ AllKnowledgeSnapshots ∧ AllEvidence ∧ AllMemory ∧ Destination` before any external evaluation, calibration, test generation, embedding, diagnostics, remediation, or agent call. Missing provenance fails closed.

## Consequences

- Eliminates duplicate context/memory subsystems while enforcing least-privilege information flow and end-to-end egress safety.
