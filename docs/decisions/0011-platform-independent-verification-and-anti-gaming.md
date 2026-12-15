# ADR 0011 — Independent platform verification and anti-gaming governance

**Status:** Accepted (`Platform R&D QA` governance contract active immediately; sealed benchmark execution infrastructure in progress).

## Context

Because Coding Agents (Gemini, Codex, etc.) participate in developing and tuning AgentOpsFlow's own `universal_llm_judge.py` and evaluation helpers, validating accuracy solely against in-repo demo datasets risks accidental overfitting, case-specific hacks, or inflated claims of cross-project reliability.

## Decision

1. **Strict Separation of Platform R&D QA (Target A) from Customer Governance (Target B)**:
   - Platform internal QA verifies AgentOpsFlow's generic evaluation engineering via scripts, private benchmark repositories, and signed reports—without building unnecessary customer-facing benchmark administration UIs.
   - Passing Platform-level verification never auto-qualifies a customer project for production gates.
2. **Enforceable Coding Agent Redlines (`AGENTS.md` §9)**:
   - Prohibit case-ID/entity/project hardcoding, ungrounded keyword rules, stacked failure-specific prompt exceptions, post-processing score patching, label/threshold tampering, and conflating deterministic corrections with raw LLM accuracy.
   - Require 10-category root-cause classification and the 6-point generalization verification check on every behavior-changing Judge fix.
3. **Five Physically Isolated Benchmark Splits**:
   - Maintain **Development**, **Regression**, **Holdout**, **Unseen Project** (≥ 3 unseen project families with zero changes to generic Judge core code), and **Adversarial** splits partitioned by project/document/case family.
   - Enforce real physical isolation (separate private repository, credentials, execution host, artifact namespace, submission quota)—never merely opening a fresh agent chat.
   - Follow the mandatory hidden-sample retirement lifecycle (`SEALED → ... → RETIRED_FROM_HIDDEN_SET → PUBLIC_REGRESSION`) whenever a hidden case is disclosed for debugging.
4. **Six-Variant Ablation Protocol (`V1–V6`)**:
   - Evaluate Raw LLM, Current Universal Judge, +Structured Rubric, +Project Context & Independent Evidence, +Deterministic Citation Triplet, and +Multi-Trial Sampling over frozen model revisions and frozen target responses, reporting raw LLM vs final hybrid accuracy separately.

## Consequences

- Provides falsifiable, reproducible proof (`PQA-01–PQA-20`) of cross-project Judge reliability before promoting `v1.4-B` release candidates.
