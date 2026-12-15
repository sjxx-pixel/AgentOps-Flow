# Development workflow, model routing, & work breakdown

Execute phases in order and strictly within the scope approved by the user (never auto-start the next wave after a commit/merge/push). Within each phase, each row consumes the preceding row's accepted contract unless the scopes are independent. Record actual execution separately in the [progress tracker](progress.md). See [ADR 0015](../decisions/0015-risk-tiered-audit-convergence-and-code-health.md) and `AGENTS.md` §11 for full governance context.

## Risk-tiered model routing & finite autonomous execution budget

The development orchestrator owns technical decisions, scope control, finding triage/verification, unified remediation design, and stop/escalation reporting, while external coding/audit agents execute bounded implementation and read-only independent audits within the authorized budget. **Track and report external agent quota status after invocations without exposing credentials.**

**Default autonomous budget:** `1 implementation -> 1 independent read-only audit -> 1 unified root-cause fix batch -> 1 targeted independent re-review`. Budget is counted strictly by actual audit invocations and fix actions—never reset by renaming `Pass`, `Batch`, `Wave`, or `Stage`—and parallel specialist audits against one frozen candidate revision count against the pre-declared budget.

| Risk tier | Typical scope | Implementation tier / effort | Default autonomous audit budget | Audit tier / effort |
| --- | --- | --- | --- | --- |
| Low | Formatting, docs, minor isolated edits | Lightweight (`low`/`medium`) | `0–1` pass (no re-review unless fixes required) | Standard (`medium`) if needed |
| Routine | Bounded business features, standard UI/API slices behind existing seams | Standard (`medium`/`high`) | `1` audit -> `1` unified fix batch -> optional `1` targeted re-review | Standard (`high`) or Flagship (`high`) |
| Cross-module / High | Trust boundaries, persistence/migrations, concurrency, delivery authority, core eval/gate logic | Flagship (`high`) | Default `1` audit -> `1` unified fix batch -> `1` targeted re-review *(any extra round requires upfront budget or explicit user extension)* | Flagship (`high`/`xhigh`) |
| Major / Release | Major architecture shifts, security primitives, Platform Judge core, production releases | Flagship (`high`) | Default `1` audit (or pre-budgeted parallel specialists on one frozen diff) -> `1` unified fix batch -> `1` targeted re-review *(extra rounds require explicit user authorization)* | Flagship (`xhigh`) |

*This budget restricts autonomous execution authority only; it never lowers quality, security, or release gates. Even when confirmed `P0`/`P1` defects remain open, the agent **must stop** once the authorized budget is spent and escalate for user authorization rather than looping autonomously.*

## Finite-budget audit, triage, & mandatory stop workflow

1. **Lock scope & budget upfront**: Clarify requirements, acceptance criteria, and execution budget. For **Closure, Hardening, and Bugfix** tasks, declare allowed edit paths and forbidden additions upfront—never auto-expand into new feature construction, future Roadmap items, cross-module architecture upgrades, or unrelated historical tech debt.
2. Complete implementation, self-check, and targeted verification.
3. Freeze the candidate code revision and establish a recoverable local checkpoint.
4. Run budgeted `read-only` independent audit(s) covering relevant dimensions in one pass (or pre-budgeted parallel specialists on the frozen diff). Audit agents never directly edit code.
5. **Evidence-verified triage & Minimum Necessary Defense Gate**: Orchestrator (Gemini) consolidates reports, deduplicates findings, verifies reproducibility and real impact, records **severity (`P0–P3`) separately from current-release blocking status**, and filters false positives, subjective preferences, theoretical risks, and zero-caller speculative issues. Before approving any new defensive logic, confirm all six criteria: (a) explicit threat/business risk, (b) reachable trigger path, (c) within authorized scope, (d) existing mechanisms insufficient, (e) complexity proportional to risk reduction, (f) no simpler reliable alternative. Pause and request authorization if a confirmed severe risk falls outside the authorized scope.
6. Design one unified remediation batch around shared root causes (prefer unifying policies/invariants over stacking local layers, shims, or lexical rules).
7. Execute the authorized root-cause fix batch and remove superseded dead code without breaking functional contracts, security redlines, or custom frontend visual design.
8. **Tiered verification & persistent evidence**: Run verification proportionate to the stage—local edit: affected-module targeted checks; fix batch: related regression tests; stage completion: necessary integration checks; frozen candidate: full regression & necessary real runtime verification; Judge behavior change / release: coordinated Platform QA Trigger Policy ([`docs/testing/platform-qa-verification-contract.md`](../testing/platform-qa-verification-contract.md) §4). Reuse `Ruff` (`C901`/`B`/`S`/`F`), `Mypy`, `Pytest`, and `Vitest`, and persist key outputs/reports to local files linked to the candidate revision (main session keeps concise summary + file paths only).
9. Run the budgeted targeted independent re-review on critical changes.
10. **Mandatory stop & 5-state separation**: Distinguish **(1) Development task stopped**, **(2) Feature implementation complete**, **(3) Engineering acceptance passed**, **(4) Production release eligible**, and **(5) External independent QA passed**.
    - **Converged**: Confirmed `P0`/`P1` release blockers closed, required checks pass, security/isolation invariants hold, targeted re-review finds no new blockers, and remaining tech debt is logged -> stop and report readiness for the achieved stage only (never claim external QA or unexecuted runtime checks passed).
    - **Non-convergent at budget limit**: Stop immediately even if `P0`/`P1` blockers remain; do **not** schedule another autonomous round. Report: (1) remaining confirmed defects & evidence, (2) root cause of non-convergence, (3) resources consumed, (4) minimal next fix plan, (5) whether a simpler architectural alternative exists, and (6) whether unverified features can be temporarily restricted or disabled. Wait for explicit user authorization.
    - **External dependency missing**: When acceptance requires unavailable external independent QA, sealed corpora, human annotations, production credentials, or real user actions, mark `BLOCKED` / awaiting external acceptance and stop autonomous development—never substitute extra code, synthetic tests, defenses, or audits.

### Finding schema, severity, & release-blocking policy

Every audit finding must specify: **location**, **actual evidence**, **trigger condition**, **blast radius**, **severity (`P0–P3`)**, **current-release blocking status (`BLOCKING` / `NON_BLOCKING`)**, **reproducibility**, **root cause**, and **suggested direction**. Severity and current-release blocking status are recorded separately.

- **`P0`**: Severe security vulnerability, data corruption, quality-gate bypass, or release-critical failure — blocks engineering acceptance and release; must be fixed (or unsafe capability restricted/disabled with user approval) before release, **not** a license for unbounded autonomous loops past the execution budget.
- **`P1`**: Core functional bug, concrete reliability flaw, or critical business invariant error — blocks engineering acceptance and release; fix within authorized budget or stop, keep release blocked, and escalate.
- **`P2`**: Non-core defect or lower-risk edge case — fix within budget only if impact clearly justifies complexity cost; otherwise record and defer.
- **`P3`**: Style, naming, or optional cleanup — record as tech debt; do not churn code unnecessarily.

### Evidence persistence & handover hygiene

- Persist important test logs, audit reports, and fix summaries in independent local files associated with the exact candidate Git commit/diff; never rely on chat history as the sole engineering record.
- Create a recoverable local checkpoint and concise handover record at each independent stage boundary before pausing or transferring work.

## Developer v1 work breakdown

| Phase / Task ID | Module scope and deliverable | Risk tier | Acceptance checks |
| --- | --- | --- | --- |
| 0 / P0-A | Product requirements, roadmap, glossary alignment and edition scope | Medium | Core entities have canonical meanings. Developer deliverables and future edition boundaries are explicit. |
| 0 / P0-B | System design, API contracts and data model | High | Trace a Workspace-scoped command from Access Context to a versioned aggregate and adapter. Review error and transaction boundaries. |
| 0 / P0-C | Execution model, security, enterprise evolution, five ADRs and tracking logs | High | Enumerate guarded transitions, token reconciliation, mutex recovery, ten threats and nine governed extensions. Check glossary, evidence classifications and cross-links. |
| 1 / P1-A | Bootstrap, IdentityProvider, Workspace, Credential, Audit Entry | High | Authenticate bootstrap once. Deny cross-Workspace access. Persist encrypted secrets and masked responses. Verify local binds. |
| 1 / P1-B | SQLAlchemy aggregates and Alembic migrations | High | Migrate an empty and prior database, check UTC and decimal round-trips, named constraints, ownership and stale-version rejection. |
| 1 / P1-C | Project registration, GitProvider and ProjectDetector | Medium | Detect Stack Profile from bounded static files, reject unsafe URLs/paths and execute no repository code during detection. |
| 1 / P1-D | Pipeline Blueprint, PipelineGenerator, JCasC and agent trust | High | Render trusted job definitions, verify zero Controller executors, untrusted agent mounts and opt-in CD isolation. |
| 1 / P1-E | Pipeline Run, CIEngine, reconciler and log streaming | High | Race duplicate triggers, lose an acknowledgement, restart during execution and replay callbacks. Observe one external build and monotonic redacted log delivery. |
| 1 / P1-F | Official HTTP demo Agent and traditional CI evidence | Medium | Run a passing and intentionally failing revision, import JUnit and demonstrate AC01–AC07 across GitHub, Gitee and local Git. |
| 2 / P2-A | Eval Dataset, Dataset Version, EvalProvider, Eval Run and Case Result | High | Pin dataset hash and evaluator config. Round-trip per-case evidence. Deny forbidden external egress and preserve null cost. |
| 2 / P2-B | GateEngine and Gate Waiver | High | Verify AC08–AC13. Replay all five Gate Decisions. Exercise incompatible inputs and authorized waiver paths. FAIL and ERROR block protected stages. |
| 3 / P3-A | Baseline and Comparability | High | Compare equal and mismatched Dataset Versions and evaluator settings. Suppress unsupported deltas and link Case Results through Release history. |
| 3 / P3-B | Deployment Environment, DeploymentProvider, Release and Rollback | High | Verify AC14–AC18. Race Releases and Rollbacks for one target, verify 409, reconcile expiry and recover the healthy image with volume data intact. |
| 4 / P4-A | Operator views and Diagnostic Report | Medium | Verify AC19 and diagnostic egress under AC10. Trace commit to gate and Release. Show redacted evidence and distinguish model hypotheses. Complete deterministic workflow with LLM disabled. |
| 5 / P5-A | End-to-end Developer verification and recovery | High | Run a clean loopback install and real Jenkins build, blocked gate, authorized delivery and verified Rollback. Exercise restart, isolation and cleanup. |
| 5 / P5-B | Packaging, license inventory and acceptance evidence | Low | Dogfood a change, replay the official demo offline, measure the idle profile below 2 GiB and retain AC01–AC20 results per the [roadmap](../product/roadmap.md). Verify shipped licenses and notices, record versions and reproducible check results, and update capability status only for checks that passed. |
| 6 / P6-A | `Alembic 0002` schema migration, port/Compose static detector, & ephemeral `GIT_ASKPASS` private GitHub/Gitee checkout | High | Verify up/down migration (`SQLite` + `PostgreSQL` DDL), detect `Dockerfile`/`docker-compose.yml` ports & services with user override (`AC21`), and checkout authenticated private Git repos without persisting or logging PAT bytes (`AC24`). |
| 6 / P6-B | `REPO_COMPOSE` (`compose_file` + `entry_service`), Compose security guard, external HTTP/TCP probes (`/ready` optional), encrypted `.env` & host volume allowlist, and `REMOTE_SSH_COMPOSE` | High | Validate Compose YAML safety, probe Python-less `nginx` entry services (`AC22`), seal/redact `.env` bundles & preserve allowlisted host mounts (`AC25`), and verify multi-container local & remote SSH deploy + automatic commit-snapshot Rollback (`AC23`, `AC26`). |
| 6 / P6-C | Signed Gitee & GitHub Webhooks + full `zh-CN` / `en-US` UI language switching & Phase 6 operator views | Medium | Verify constant-time webhook signature validation, replay deduplication, branch-filtered `WEBHOOK` run triggers (`AC26`), and complete bilingual UI switching across Login and all Console pages (`AC27`). |

## Deferred tracks & open-source preview boundaries (as of baseline `fb906b9`)

Architecture simplification Stages `0.3`, `2`, `3`, and `4` are accepted at `fb906b9` (zero domain cycles, single write ownership, composition-root `reconcile_once`). The following items are **explicitly deferred** and must not be represented as delivered or production-qualified:

| Track / Deferred Item | Status | Reason & Exit Boundary |
| --- | --- | --- |
| **Stage 1 / Dedicated Linux Verifier Worker** | **Deferred / Frozen** (`NOT IMPLEMENTED` in production topology) | Requires a separate Linux container Verifier Worker with independent Ed25519 signing key isolation outside `untrusted-eval-1` and Control Plane DB. `protected_runner.py` (with 4 recorded Windows/POSIX Mypy debt items) and `protected_judge.py` remain frozen; `PLATFORM_ATTESTED` protected releases remain strictly **Fail-Closed**. |
| **Platform QA Wave Q3 — External Independent Blind Testing** (`PQA-01–PQA-20`) | **Deferred / `BLOCKED` on External QA** | Requires external sealed Holdout / Adversarial / ≥ 3 Unseen Project corpora and independent human adjudications unavailable to the Coding Agent. Remains a non-waivable hard gate for `v1.4-B` production qualification. |
| **Six-Variant Judge Ablation Experiments (`V1–V6`)** | **Deferred / `BLOCKED` on External QA** | Requires one frozen model revision, frozen target outputs, immutable dataset manifest, and independent human adjudications across `V1–V6` ([`platform-qa-verification-contract.md`](../testing/platform-qa-verification-contract.md) §4). |
| **`MANAGED_IMAGE` CI Build in Default 5-Container Stack** | **Deferred (External Dependency)** | Requires an external `BUILDKIT_HOST` daemon not bundled in the default `< 2 GiB` 5-container Developer Compose stack (`REPO_COMPOSE` local/SSH delivery is the verified default). |
| **Tracked Historical Technical Debt** | **Deferred (Low Priority)** | (1) `remediations/proposals.py -> app.domains.diagnostics._model_settings` (`LEGACY_PRIVATE_IMPORTS`); (2) `compose_guard.py` untyped `yaml` Mypy warning; (3) `tests/test_projects_and_blueprints.py::test_official_demo` `.local/demo-repos/order-support-agent` host ACL fixture coupling; (4) `RT-03` (`Redactor` short-secret substring over-redaction such as `"task-completion" -> "ta********"`). |
| **Auto-Remediation Enhancement Track (`RT-02`, `RT-05`)** | **Deferred (Post-Preview Track)** | Guarded auto-remediation security guards (`patch_guard` path denial, dataset egress block, zero deployment authority) are verified, while cloud-LLM patch reliability and project layout coverage are deferred: (1) `RT-02` — `patch_guard.validate_source_path` top-level directory allowlist (`app/`, `src/`, `prompts/`, `contexts/`) and `SOURCE_CHANGED` error messaging for missing paths; (2) `RT-05` — aligning `_PATCH_SYSTEM` diff format instructions with `patch_guard.py`'s strict `diff --git` header/hunk validator and logging redacted `PATCH_REJECTED` reasons in `remediations/reconciler.py`. Open-source preview must state auto-remediation's actual verified scope honestly without claiming turnkey cloud auto-patching. |
| **Future Product Milestones (`v1.5–v3.0`)** | **Planned / Deferred** | External Knowledge Connectors & Governed Test Generation (`v1.5`), Local Dev Workspace (`v1.6`), Scoped Agent Integration (`v1.7`), Team Edition (`v2.0`), Enterprise Edition (`v3.0`) — see [`roadmap.md`](../product/roadmap.md). |
