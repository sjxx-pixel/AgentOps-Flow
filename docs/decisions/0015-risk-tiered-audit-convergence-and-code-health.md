# ADR 0015 — Risk-tiered independent auditing, quality convergence, and anti-patch-stacking

**Status:** Accepted (applies immediately to all ongoing and future development waves without altering the product Roadmap; amended `2026-12-25` to retire external Codex CLI dispatch in favor of direct single-agent execution by Antigravity).
**Respects:** [ADR 0004](0004-deterministic-five-state-quality-gate.md), [ADR 0007](0007-protected-evaluation-execution-and-evidence-authority.md), [ADR 0011](0011-platform-independent-verification-and-anti-gaming.md).

## Context

Multi-pass independent Codex audits during `v1.4-A` (5 passes, `ISS-014`), Platform QA Wave Q2 (7 passes, `ISS-015`), and `v1.4-B` Wave W3 (6+ passes) caught real security and provenance bugs, but devolved into a mechanical serial loop ("patch one batch of findings -> launch another full flagship re-audit until zero findings"). A read-only codebase health audit confirmed concrete side effects of this pattern:

1. Severe cyclomatic complexity spikes concentrated in multi-pass modules (`evaluate_qualification` C901=53, `retire_hidden_family` C901=52, `pipelines/reconciler._one` C901=49, `verify_signed_qa_report` C901=43, `reconcile_release` C901=43, `handle_webhook` C901=39, `import_report` C901=33).
2. Duplicated control flows across parallel ingestion/validation paths (`import_report` vs `import_attested_report`, duplicated `PLATFORM_ATTESTED` guards across 5 modules, copy-pasted `protected_eval_runner.py`).
3. Premature, unwired defensive complexity and test-driven shims (`protected_runner.py` reaching 1,045 LOC with Win32 `ctypes` Job Objects and sync-to-async wrappers while having zero production callers yet).
4. Unnecessary flagship model quota burn on non-blocking P2/theoretical edge cases.
5. Even after replacing fixed 6-pass loops with risk-tiered defaults, conflating *"all P0/P1 blockers must close before release"* with *"autonomous execution may continue until zero blockers remain"* still permitted unbounded autonomous repair/re-audit cycles, lexical rule stacking in citation verification, and defensive sprawl inside unwired modules.

## Decision

1. **Separate Task Stopping from Acceptance & Enforce a Finite Autonomous Execution Budget**:
   - Strictly distinguish five states: (a) **Development task stopped**, (b) **Feature implementation complete**, (c) **Engineering acceptance passed**, (d) **Production release eligible**, and (e) **External independent QA passed**. Stopping never implies resolved defects, passed acceptance, or release eligibility; conversely, open `P0`/`P1` blockers never authorize extending autonomous development indefinitely.
   - Bound default autonomous execution to: **1 implementation -> 1 independent `read-only` audit -> 1 unified root-cause fix batch -> 1 targeted independent re-review**. Low-risk tasks may reduce or omit audit steps; higher depth for high-risk or major releases requires an explicit upfront budget or mid-run user authorization.
   - Count budget strictly by actual audit invocations and fix actions—never reset by renaming `Pass`, `Batch`, `Wave`, or `Stage`. Parallel specialist sessions against one frozen candidate revision count against the pre-declared budget.
   - If blockers remain after the budgeted fix batch and targeted re-review, **stop immediately** and report: (1) remaining confirmed defects & evidence, (2) root cause of non-convergence, (3) consumed resources, (4) minimal next remediation plan, (5) whether a simpler architectural alternative exists, and (6) whether unverified features can be temporarily restricted or disabled. Continuation requires explicit user approval. This restricts autonomous execution authority only and lowers no quality or security threshold.
2. **Minimum Necessary Defense Admission Gate & Anti-Patch-Stacking**:
   - Before adding new defensive code, verify all six criteria: (1) explicit threat or business risk, (2) reachable trigger path, (3) within authorized scope, (4) inadequately covered by existing mechanisms, (5) complexity proportional to risk reduction, and (6) no simpler reliable alternative.
   - Do not add code by default for theoretical risks, zero-caller future features, unconfirmed threat models, or subjective reviewer design preferences. Real severe risks must be logged, block unsafe release, and request explicit additional fix authorization. Unify security policies and business invariants while keeping genuine defense-in-depth across real trust boundaries; prohibit endless defensive layers, states, configs, compatibility shims, or lexical special-case rules.
   - Audit agents are `read-only` by default; Gemini (orchestrator) deduplicates, verifies reproducibility and real impact, records **severity (`P0–P3`) separately from current-release blocking status**, and designs unified root-cause fixes without expanding Closure/Hardening/Bugfix tasks into new features, future Roadmap waves, or unrelated tech debt.
3. **Tiered Testing, Incremental Code Health, & Persistent Evidence**:
   - Reuse installed `Ruff` (`C901`, `B`, `S`, `F`), `Mypy`, `Pytest`, and `Vitest` before introducing new tools, and run tiered verification matching change scope (local -> targeted checks; fix batch -> related regression; stage -> integration; frozen RC -> full regression & required real runtime; Judge major change/release -> coordinated Platform QA Trigger Policy).
   - Persist key test outputs, audit reports, and fix records as independent local files bound to the exact candidate revision; keep main session replies to concise summaries and paths; create recoverable checkpoints and handover artifacts per independent stage rather than relying on chat context.
4. **External Dependency Stop Boundary & Direct Execution Discipline (`2026-12-25` Amendment)**:
   - When acceptance depends on unavailable external independent QA, sealed corpora, human annotations, production credentials, or real user actions, mark the gate `BLOCKED` / awaiting external acceptance and stop autonomous development—never substitute extra code, synthetic tests, defensive layers, or extra audits.
   - Execute only user-authorized actions directly within the primary Antigravity session (external Codex CLI dispatch and `codex-dispatch --status` quota reporting are retired per `AGENTS.md` §11).
5. **Unchanged Core Trust, Fail-Closed Gates, & External Platform QA Standards**:
   - Protected-gate Fail Closed enforcement, Platform R&D QA physical isolation, anti-gaming and anti-lexical-rule-stacking boundaries, 10-root-cause classification, coordinated 6-point generalization verification, Wave Q3 blind cross-project verification, and 6-variant ablation (`V1–V6`) (`AGENTS.md` §§7–9, `ADR-0004`, `ADR-0007`..`0014`) remain strictly enforced without relaxation.

## Consequences

- Prevents complexity creep, rule stacking, and wasted flagship Codex quota while maintaining high-rigor adversarial verification on genuine security, concurrency, Judge, and release boundaries.
- Creates an actionable, non-disruptive backlog of bounded cleanup targets (e.g., unifying `import_report`/`import_attested_report`, centralizing `PLATFORM_ATTESTED` policy checks, deduplicating `protected_eval_runner.py`, and refactoring top `C901` hotspots incrementally when touching those modules) without triggering an unauthorized repo-wide rewrite.
