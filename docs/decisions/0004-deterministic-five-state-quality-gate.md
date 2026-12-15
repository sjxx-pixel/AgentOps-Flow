# ADR 0004 — Deterministic five-state Quality Gate Policy evaluation

**Accepted at Phase 0 for Developer v1.**

Protected delivery requires a replayable explanation. A pure, side-effect-free GateEngine takes a versioned Quality Gate Policy and validated evidence, and emits a Gate Decision with rule outcomes. Persist that record outside the engine. Free-form LLM judgment has variable outputs and no stable threshold semantics. A binary verdict hides evaluation failure.

| Verdict | Meaning and delivery effect |
| --- | --- |
| PASS | Required rules passed. Eligible for delivery approval. |
| FAIL | A blocking threshold was breached. Block protected delivery. |
| WARNING | An advisory threshold was breached. Apply the recorded policy's delivery rule. |
| SKIPPED | Evaluation was explicitly disabled or inapplicable under policy. Record the reason. |
| ERROR | Required evidence is missing or unusable. Block protected delivery. |

Missing reports, crashed evaluators, empty datasets, uncomputable required metrics and unavailable required external models yield ERROR. Check Dataset Version content hash and evaluator configuration before computing Baseline deltas. Record DIRECT, LIMITED or INCOMPATIBLE Comparability. Suppress unsupported comparisons and emit ERROR when a required delta cannot be computed.

Record unknown evidence as null. Only an authorized, audited Gate Waiver for FAIL or WARNING may override a block. Preserve actor, reason, timestamp and original Gate Decision. Test all five verdicts, incomparable Baselines, and exact replay from persisted inputs.
