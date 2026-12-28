# Core Agent Evaluation Playbook (`core-agent-eval` v1.0.0)

## Methodological Foundations
- **Andrew Ng / DeepLearning.AI**: Evals-Driven Development, trace-based Error Analysis, Human-Level Performance (HLP) calibration, and separating end-to-end task evaluation from component-level fault isolation.
- **Anthropic (*Building Effective Agents*, *Demystifying Evals for AI Agents*)**: Code-based graders first, model-based graders only for genuinely semantic criteria, human review for ambiguity/high-risk decisions; grade observable outcomes rather than rigid execution paths; apply the two-expert rubric test; inspect execution transcripts; distinguish capability (`pass@k`) from reliability (`pass^k`).
- **ISTQB Foundation Level v4.0.1 §4.2**: Equivalence partitioning, boundary value analysis, decision tables, state transition testing (valid and invalid transitions), and negative / failure-recovery testing.

## Non-Negotiable Guardrails
1. **Deterministic-First Grader Selection**: Prefer exact/structured expectations (`$aof_assertions` v1, `expected_tools_json`, `expected_contexts_json`) before invoking LLM Judge scoring. Never emit executable Python, SQL, regex, or shell snippets as assertions.
2. **Hard Anti-Circularity (`T1/T2` vs `T3/T4/T5`)**: Authoritative expected answers may come **only** from `T1` original specifications, `T2` human-reviewed standards/FAQs, or explicit human adjudication. `T3` indexed corpora, `T4` runtime retrieved contexts, and `T5` SUT outputs / READMEs / prompts / source code are **observation evidence only** and must never self-certify authoritative expectations.
3. **Conditional Probe Applicability**: Only generate cases for probes whose required evidence is actually present. Return `NOT_APPLICABLE` or `NEEDS_HUMAN_INPUT` when required inputs are missing rather than fabricating filler cases.
4. **High-Signal Contrast & Deduplication**: Every candidate must state a concrete defect hypothesis, observable success/failure boundary, independent oracle reference, supported grader plan, and `family:<id>` tag. Avoid tautologies, unconstrained assertions, and near-duplicate scenarios.
