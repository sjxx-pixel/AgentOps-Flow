# ADR 0008 — Two-level Judge calibration, citation verification triplet, and uncertainty

**Status:** Accepted policy & statistical contract (`v1.4-B` Control Plane `JudgeCalibration`, 3-preset `CompiledGatePolicy`, 3-state `citations.py` with `EntailmentChecker` protocol, and durable `GateHumanReview` implemented at `fb906b9`, `Alembic 0007`). **Production qualification** remains strictly **`BLOCKED`** on `v1.6-B` Dedicated Linux Verifier Worker plus external `Wave Q3 (PQA-01–PQA-20)` & `V1–V6` ablation per [ADR 0016](0016-agent-workflow-architecture-and-roadmap-realignment.md).
**Extends:** [ADR 0004](0004-deterministic-five-state-quality-gate.md) (strictly preserves the deterministic 5-state `GateEngine`).

## Context

Multi-trial sampling (`strict-v1`) reduces variance but cannot measure systematic LLM Judge bias (false passes, verbosity/order bias, hallucinated citations). Conversely, requiring LLM Judge calibration for deterministic-only projects would violate AgentOpsFlow's `LLM-Optional, Deterministic-First` architecture.

## Decision

1. **Two-Level Calibration**:
   - **Platform-level Calibration** (internal QA) verifies generic Judge engineering across unseen projects; it never auto-qualifies customer projects.
   - **Project-level Calibration** qualifies a specific project's Judge configuration against independently adjudicated, representative samples.
2. **LLM-Optional Enforcement**:
   - Calibration is checked **per metric dependency** (`MetricDefinition.requires_judge_calibration`).
   - Deterministic-only policies (including projects whose SUT invokes a Target LLM while evaluation remains 100% deterministic) require zero Judge configuration, zero calibration, and zero external Judge traffic.
   - Optional AI enhancement failures must never fail an independent deterministic gate.
3. **Versioned Risk Presets (Never Hardcoded)** — stored as immutable snapshots on `QualityGatePolicy` revisions with enterprise override support:
   - **`DEV_EXPLORATORY` (开发探索级)**: Exploratory & auxiliary analysis only; forbidden as protected production release authority.
   - **`STANDARD_PRODUCTION` (普通生产级 · Approved Default)**: Agreement ≥ `0.90`, overall FPR 95% exact Clopper-Pearson upper bound ≤ `0.05`, critical high-risk FPR 95% upper bound ≤ `0.01`, 100% pass across all 3 citation metrics, configurable FBR reporting/thresholds.
   - **`HIGH_RISK_PRODUCTION` (高风险生产级 · Approved Default)**: Agreement ≥ `0.95`, overall FPR 95% upper bound ≤ `0.02`, critical high-risk FPR 95% upper bound ≤ `0.005`, 100% 3-part citation verification, **mandatory deterministic hard gates + mandatory human review**, plus configurable `UNKNOWN` ceiling and FBR warning/blocking caps.
4. **Ten Mandatory Calibration & Honesty Invariants**:
   - FPR is strictly `#(Human=FAIL, Judge=PASS) / #(Human=FAIL)`.
   - Persist sample size, class/risk distribution, false passes, false blocks, observed FPR, exact one-sided Clopper-Pearson 95% upper bound, and method version.
   - Mark insufficient denominators `INSUFFICIENT_EVIDENCE` (never pass merely because `k=0`; e.g., `k=0` needs `n >= 59` for `≤0.05` and `n >= 299` for `≤0.01`).
   - Deduplicate by business-case family; multi-trial sampling and cache clones never inflate independent sample count.
   - Bind qualification to `(judge_model, resolved_model_revision, scoring_prompt_sha256, rubric_sha256, sampling_decoding_params_sha256, calibration_dataset_version_id)` plus effective evidence/knowledge dependencies; any change marks calibration `INVALIDATED`.
   - Separate the **Citation Verification Triplet**: (a) **Citation Existence**, (b) **Citation Integrity** (exact UTF-8 byte match), (c) **Citation Conclusion Support** (semantic entailment—never conflated with exact quote match; Judge cannot self-certify support). The existing `EntailmentChecker` `Protocol` (`backend/app/domains/evaluations/citations.py:32–35`) defaults to honest verbatim-or-`None` (`UNKNOWN`) behavior and remains an **optional candidate enhancement**, implemented only when empirical evidence establishes operational burden from non-verbatim `UNKNOWN` cases, acceptable false-support risk, reproducible calibration, acceptable cost/latency/egress, and satisfaction of generalization/ablation gates.
   - Uncalibrated Judges remain usable for exploratory analysis only.
   - High-risk scenarios never rely solely on LLM Judge.
   - Deterministic-only projects bypass Judge calibration completely.
   - Backend computes all calibration statistics programmatically from real execution records.
5. **Five-State Gate Preservation**:
   - Do **not** add a 6th gate verdict. Keep three distinct state domains: Judge Assessment (`PASS/FAIL/UNKNOWN/ERROR`), Calibration Qualification (`PENDING/QUALIFIED/FAILED/INSUFFICIENT_EVIDENCE/INVALIDATED/EXPIRED`), and Gate Decision (`PASS/FAIL/WARNING/SKIPPED/ERROR`).
   - Low-confidence, high-variance, high-risk, or `UNKNOWN` required outcomes pause inside `GATE_EVALUATING` for durable human review; unresolved timeout or missing/invalid calibration maps to non-waivable `ERROR`.

## Consequences

- Keeps ADR-0004 intact while eliminating statistical gaming, black-box scoring, and unnecessary LLM coupling.
