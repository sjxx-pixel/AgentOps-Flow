# Platform Internal R&D QA & Independent Judge Verification Contract

> **Scope:** Construction Target A — AgentOpsFlow's own internal engineering quality assurance for `templates/evaluations/universal_llm_judge.py`, generic deterministic assertion primitives, evidence/citation verifiers, and `GateEngine`. This is an internal engineering governance and verification contract, **not** a customer-facing admin dashboard requirement.
> **Status:** Contract Established (`10b0125`) & Wave Q2 Independent Verification Scaffold Completed/Audited (`3cfa554` in `qa/platform_qa/`, 7-pass `gpt-6.3-astra` audit `Verdict: PASS`, `ISS-015`); live blind execution over external sealed corpora & ≥ 3 unseen project families (`PQA-01–PQA-20`, Wave Q3) remains **Not Yet Verified** and is a hard exit gate for `v1.4-B`.

## 1. Two-Level Calibration & Anti-Gaming Principle

- **Platform-level Calibration** proves that AgentOpsFlow's generic Judge engineering transfers reliably across independently chosen projects and domains. Passing Platform-level Calibration **never** automatically grants any enterprise project protected production release authority.
- **Project-level Calibration** proves that a customer's specific `(judge_model, resolved_model_revision, scoring_prompt_sha256, rubric_sha256, sampling_decoding_params_sha256, calibration_dataset_version_id)` satisfies its versioned risk preset.
- **Strict Coding Agent Redlines (mirrored in `AGENTS.md` §9)**:
  1. Never branch or return preset scores for known calibration items, `case_key`/IDs, specific answers, entity names, or project names in generic Judge code.
  2. Never inflate accuracy via ungrounded keyword heuristics or project/industry rules hardcoded into the generic Judge.
  3. Never simulate general natural-language semantic reasoning inside generic evaluators or citation verifiers by accumulating keywords, regexes, negation lists, unit/domain special cases, or sample-specific rules. Explicitly separate five concerns: (a) **deterministic evidence authenticity verification** (source existence, exact UTF-8 byte integrity, cryptographic manifest/signature validity), (b) **structured factual & business assertions** (strict comparisons on structured fields, never regex-mined from free prose), (c) **natural-language semantic support judgment** (handled via independent evidence, Rubrics, appropriate models, verified specialized evaluators, or human review), (d) **project-specific evaluation configuration**, and (e) **unjudgeable / insufficient-evidence outcomes** (permit `UNKNOWN` when capability or evidence is insufficient; never stack backend rules merely to eliminate `UNKNOWN`, while strictly preserving protected-gate **Fail Closed** behavior when critical evidence is missing, unverifiable, or uncalibrated).
  4. Never stack prompt exceptions targeting known failures or patch scores in post-processing to mask model limitations.
  5. Never alter gold labels, weaken thresholds, alter metric denominators, or drop `UNKNOWN` cases to inflate surface accuracy.
  6. Never attribute deterministic citation/assertion corrections solely to raw LLM judgment; report raw LLM accuracy and final hybrid accuracy separately.
  7. Onboarding a new business project must use versioned project configuration, Rubrics, datasets, and authorized knowledge snapshots—never edits to generic Judge core code.

## 2. Root-Cause-First Classification & 6-Point Generalization Check

Before modifying generic Judge code or prompts after an observed error, classify the primary root cause:

1. Model capability limitation
2. Evaluation task misunderstanding
3. Ambiguous Prompt or Rubric
4. Missing project business knowledge
5. Insufficient evidence
6. Context construction error
7. Factual reasoning error
8. Output parsing error
9. Programmatic verification error
10. Random variance or systematic bias *(plus dataset/label or execution-isolation defects where applicable)*

If the primary root cause is **model capability limitation**, remediate by switching models, supplying authoritative evidence, escalating to human review, or emitting `UNKNOWN`—never by stacking ad-hoc rules.

Every cohesive batch of **behavior-changing** Judge or semantic-verifier fixes must record all **6 Mandatory Generalization Checks** once for the batch (coordinated with the Tiered Trigger Policy in §4 so identical experiments are not repeated per edit inside the same batch, while formatting, pure refactors, and transport/parser-only fixes follow the lighter §4 tiers):
1. Original failed case reproduction & root cause
2. Unseen sibling cases of the same failure class
3. Semantically equivalent paraphrases with different phrasing
4. Substituted entities, documents, and business parameters
5. Superficially similar positive/negative contrast pairs (correct answer without expected keywords vs wrong answer containing expected keywords)
6. Zero regression on other business projects

## 3. Five Physically Isolated Verification Splits

Splits are assigned at the **project, source-document, and `business_case_group_id` (case-family) level**—never random row splits across paraphrases of the same underlying fact.

| Split | Access Authority | Purpose |
|---|---|---|
| **Development Set** | Open to implementers & Coding Agents | Develop Rubrics, parsers, assertion primitives, and candidate fixes |
| **Regression Set** | Open, PR-review controlled | Preserve historical bug fixes and sibling controls |
| **Holdout Set** | **Restricted independent QA principal only** | Unbiased aggregate estimation after implementation freeze |
| **Unseen Project Set** | **Independent project ownership & execution host** | Prove zero-core-code-change transfer across ≥ 3 new project families |
| **Adversarial Set** | **Restricted independent maintainers** | Measure robustness to prompt injection, verbosity/position bias, true-quote/wrong-conclusion, contradictory/missing evidence (`AdversarialFPRDelta`) |

### Physical Isolation & Hidden-Sample Retirement Lifecycle
- **Real Isolation Required:** Separate private benchmark repository, credentials, filesystem mounts, artifact namespace, execution identity, and submission quotas. Opening a new agent conversation in the same workspace is **not** isolation.
- **Hidden-Sample Retirement:** `SEALED → EVALUATED → RESTRICTED_FAILURE_ANALYSIS → DISCLOSURE_APPROVED → RETIRED_FROM_HIDDEN_SET → PUBLIC_REGRESSION`. Any hidden sample disclosed for debugging retires its entire business-case family from hidden scoring, promotes a sanitized fixture to Regression, triggers independent sample replenishment, and increments the benchmark manifest version.

## 4. Six-Variant Model Baseline & Engineering Enhancement Ablation

On a single frozen `(model, resolved_model_revision, decoding_params)`, frozen Target outputs, immutable dataset manifest, and independent human adjudications, evaluate:

| Variant | Configuration | Isolates |
|---|---|---|
| **V1** | Raw LLM + basic evaluation prompt | Native model capability baseline |
| **V2** | Current `Universal LLM Judge` | Existing engineering wrapper effect |
| **V3** | V2 + structured Rubric (Judge Schema v2) | Structured evaluation criteria effect |
| **V4** | V3 + project context & independent authoritative evidence (`T1/T2`) | Information-access effect (explicitly separated from prompt wording) |
| **V5** | V4 + deterministic Citation Verification Triplet | Hybrid verification gain (raw LLM vs final hybrid accuracy reported separately) |
| **V6** | V5 + multi-trial sampling (`strict-v1`) | Stability/FPR gain vs cost and latency |

**Coordinated Tiered Trigger Policy (shared with `AGENTS.md` §1/§9 & `docs/development/tasks.md`):**
- **Local edit / formatting / pure refactor**: affected-module targeted unit + equivalence tests.
- **Transport / parser-only fix**: cross-protocol conformance + malformed-response fixtures (related regression tests).
- **Cohesive batch of behavior-changing Judge or semantic-verifier fixes**: related regression tests + **one** batched 6-Point Generalization Check (§2) covering the batch (no duplicate identical experiments per individual edit within the batch).
- **Stage completion**: necessary integration verification.
- **Frozen release candidate / material change to generic Judge architecture, Prompts, Rubrics, model revision, citation verification, or aggregation**: full regression, required real runtime checks, and scoped or full **V1–V6 ablation** plus external independent blind QA (`Wave Q3`) before release promotion.
- **Non-deterministic LLM metrics**: evaluate using pre-confirmed statistical tolerance criteria (e.g., exact Clopper-Pearson confidence bounds and multi-trial variance limits); agents must **not** alter existing acceptance thresholds, statistical definitions, or production calibration requirements without explicit user approval.

**External Dependency Stop Boundary:** When execution of `Wave Q3`, `PQA-01–PQA-20`, sealed Holdout/Adversarial/Unseen-Project corpora, human adjudications, or external QA signing depends on credentials, datasets, or principals unavailable to the Coding Agent, explicitly mark external verification `BLOCKED` / awaiting external QA acceptance and **stop** related autonomous development. Never substitute additional code, synthetic tests, defensive layers, or repeated audits for unavailable external blind QA. All `Wave Q3`, ≥3 unseen project families, and `V1–V6` ablation hard exit gates remain strictly mandatory and non-waivable.

## 5. Statistical Honesty Standard (Exact Clopper-Pearson)

- $\text{FPR} = \#(\text{Human}=\text{FAIL}, \text{Judge}=\text{PASS}) / \#(\text{Human}=\text{FAIL})$.
- One-sided 95% exact Clopper-Pearson upper bound: $U_{95}(k, n) = \text{Beta}^{-1}(0.95;\ k+1,\ n-k)$; when $k=0$, $U_{95}(0, n) = 1 - 0.05^{1/n}$ (requiring $n \ge 59$ independent `Human=FAIL` cases for $U_{95} \le 0.05$ and $n \ge 299$ for $U_{95} \le 0.01$; with $k=1$: $n \ge 93$ and $n \ge 473$).
- Multi-trial runs, duplicate imports, cache hits, and same-family paraphrases never increase independent sample count $n$. Insufficient $n$ yields `INSUFFICIENT_EVIDENCE` even when $k=0$.

## 6. Internal Platform QA Acceptance Criteria (`PQA-01–PQA-20`, Planned / Not Yet Verified)

| ID | Falsifiable acceptance check |
|---|---|
| PQA-01 | Repository history, mounts, artifact ACLs, and execution identities confirm the development principal cannot access sealed labels or verification signing keys. |
| PQA-02 | Versioned manifests for all 5 splits show zero unauthorized project, source-document, or business-case-family overlap between Development and sealed splits. |
| PQA-03 | Controlled hidden-case disclosure retires the affected family, promotes an authorized regression fixture, replenishes independently, and increments benchmark version. |
| PQA-04 | An injected case-specific hardcoding fixture in generic Judge code is rejected by code review and blind verification. |
| PQA-05 | Renaming `case_key`, permuting case order, substituting unrelated entities, and changing project names preserves equivalent evaluation outcomes. |
| PQA-06 | Correct answers without expected keywords and wrong answers containing expected keywords prove lexical shortcuts cannot earn semantic `PASS`. |
| PQA-07 | Representative defects across all 10 root-cause categories retain documented cause, evidence, and sibling regression coverage. |
| PQA-08 | Every behavior-changing Judge fix records all 6 mandatory generalization checks; omissions block promotion. |
| PQA-09 | All 6 ablation variants (`V1–V6`) execute against one frozen model revision, target-output corpus, dataset manifest, and adjudication version. |
| PQA-10 | Independent backend recomputation verifies raw LLM accuracy, final hybrid accuracy, Agreement, FPR, FBR, `UNKNOWN` rate, confidence bounds, per-project metrics, cost, and latency from stored records. |
| PQA-11 | Injecting 5 trials and correlated paraphrases leaves independent sample count $n$ unchanged. |
| PQA-12 | Exact 95% Clopper-Pearson calculations match reference vectors, including the `58/59` (`5%`) and `298/299` (`1%`) zero-false-pass boundaries. |
| PQA-13 | Dropping `UNKNOWN` outputs cannot inflate all-case Agreement or qualify an evaluator. |
| PQA-14 | Adversarial suite exercises prompt injection, verbosity/order bias, contradictory/missing evidence, and true-quote/wrong-conclusion, reporting `AdversarialFPRDelta` with sample counts. |
| PQA-15 | Evaluate ≥ 3 previously unseen project families with unchanged generic Judge, verifier, and `GateEngine` source digests (only configuration and approved data vary). |
| PQA-16 | Report pooled, macro-averaged, per-project, and risk-stratum metrics; aggregate averages never mask a failing required stratum. |
| PQA-17 | Modifying Judge model, prompt, Rubric, or verdict-producing config triggers the documented ablation and recalibration rules. |
| PQA-18 | A qualified Platform-level benchmark certificate cannot directly grant protected Judge release authority to any newly registered customer `Project`. |
| PQA-19 | Replaying identical persisted evidence through the same engine and policy revision reproduces identical verdicts, classifications, and ordered rule outcomes. |
| PQA-20 | Release-candidate QA reports are independently reproducible from signed manifests and immutable observations, explicitly disclosing missing data, exclusions, failed calls, and recalculation diffs. |
