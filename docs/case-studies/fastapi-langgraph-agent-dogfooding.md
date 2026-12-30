# Third-Party OSS Agent Case Study: End-to-End Dogfooding on a 2,784-Star FastAPI + LangGraph Production Template

**English** · [简体中文](fastapi-langgraph-agent-dogfooding.zh-CN.md)

> **Executive Summary:** Bundled toy demos only prove that a platform author's code passes the platform author's tests. To stress-test AgentOpsFlow against an external real-world codebase, we onboarded [`wassim249/fastapi-langgraph-agent-production-ready-template`](https://github.com/wassim249/fastapi-langgraph-agent-production-ready-template) (**2,784 GitHub Stars**, MIT License: FastAPI + LangGraph + PostgreSQL `AsyncPostgresSaver` + Valkey + Alembic) backed by a live LLM (`deepseek-chat`) and a two-layer (`Deterministic` + `DeepEval`) quality gate.
>
> Across four live evaluation iterations and three controlled Docker Compose releases:
> 1. **Initial onboarding immediately exposed 2 genuine bugs in the upstream 2,784-star template** (`trim_messages` mistakenly passed the completion `MAX_TOKENS` cap as the context window limit, truncating 3-tool trajectories and hallucinating dollar figures; `.dockerignore` used blanket `*.md`, stripping `app/core/prompts/*.md` from Docker builds);
> 2. **On a realistic cost/latency optimization commit where `pytest` passed `12/12` (100% green), prompt tokens dropped `39.9%`, and `p50` latency dropped `35.0%`**, AgentOpsFlow's `DIRECT` baseline comparison and 5-state `GateEngine` caught **`5/16` regressed cases (`CriticalCasePassRate` dropped from `1.000000` to `0.571429`)** and blocked release creation with `HTTP 409 GATE_BLOCKED`;
> 3. **Live dogfooding surfaced and fixed 7 real friction points & protocol bugs inside AgentOpsFlow itself** (including cutting 16-case two-layer evaluation runtime from ~8 minutes to ~30 seconds).

---

## 1. Why an External 2,784-Star Template Instead of an In-House Toy Repo?

| Dimension | Target Configuration & Live Runtime |
| --- | --- |
| **Upstream Repository** | [`wassim249/fastapi-langgraph-agent-production-ready-template`](https://github.com/wassim249/fastapi-langgraph-agent-production-ready-template) (MIT License, **2,784 GitHub Stars**, pinned upstream base commit `fe052a7c6acf692c05ca0e0a50c0ff2ffba448b7`) |
| **Production Stack** | Python `3.13` · `uv.lock` · FastAPI `0.121` · LangGraph `1.0` ReAct StateGraph · PostgreSQL 15 (`pgvector/pgvector:pg15` backing both SQLModel tables and LangGraph's `AsyncPostgresSaver` checkpointer) · Valkey (`redis:7-alpine`) · Alembic migrations |
| **Live LLM Provider** | Both the LangGraph SUT (ReAct tool planning & synthesis) and Layer-2 `DeepEval 2.6.5` semantic rubrics ran live against **`deepseek-chat`** via its OpenAI-compatible endpoint—zero canned mock LLM responses |
| **Domain Workload** | **CloudOps Enterprise Subscription, SLA Credit & Incident Runbook Agent** equipped with 3 domain tools:<br>1. `lookup_subscription_account(account_id, requester_org)` — enforces strict multi-tenant `requester_org` isolation;<br>2. `search_runbook_kb(query)` — retrieves across 8 enterprise billing, EEA audit-log export (`Form-DPA-04` + CMK), P1 incident response, and SAML certificate rotation runbooks;<br>3. `calculate_sla_credit(monthly_fee_usd, uptime_pct, plan_tier)` — deterministic tier/uptime SLA payout calculator (`Enterprise` / `Pro` / `Starter`). |
| **Unit Test Suite** | `tests/test_api_and_tools.py` — **12 `pytest` unit tests** covering `/health`, tool logic, tenant isolation, KB ranking, and API contracts |

During local workspace onboarding, `aof-hostd` automatically classified `docker-compose.prod.yml` middleware services and started `db` (PostgreSQL/pgvector) and `valkey` while leaving the `app` service under local/CI evaluation control.

---

## 2. Two-Layer (`Deterministic` + `DeepEval`) Dataset & Anti-Overfitting Design

Following [`ADR-0011`](../decisions/0011-platform-independent-verification-and-anti-gaming.md) and [`ADR-0017`](../decisions/0017-unified-oss-eval-engines-and-observability.md), we published immutable **`DatasetVersion v1.0`** (**16 `HYBRID` cases, including 7 `is_critical=true` release-blocking cases**, `content_sha256: 55f266c08eedb26879b4eacedba4f5e783247cfcea344dbe5fe1a9ec726b224a`).

### 2.1 Orthogonal Two-Layer Verification

| Layer | Engine & Pinned Version | Tracked Metrics | Failure Modes Caught |
| --- | --- | --- | --- |
| **Layer 1: Zero-LLM Deterministic Assertions & Trajectory Audit** | `deterministic` (`1.0.0`) | `StructuredAssertionPass`<br>`ToolSelectionAccuracy`<br>`ToolArgumentAccuracy`<br>`TrajectoryEfficiency` | Control-plane server-recomputed `$aof_assertions` over structured fields (`refused`, exact `sla_credit_usd`, minimum `retrieved_doc_count`) plus tool selection, argument accuracy, step budget (`max_steps: 5`), loop prevention (`forbid_identical_retries: true`), and ReAct supplemental lookup tolerance (`allow_extra_tools: true`). |
| **Layer 2: Evidence-Anchored Semantic & Multi-Turn Verification** | `deepeval` (`2.6.5`) | `BinaryRubricPassRate`<br>`Faithfulness`<br>`MultiTurnConsistency` | Required binary rubrics (`required: true`) anchored strictly to actual tool/retrieval outputs (`retrieved_contexts`), catching **cases where a tool returned the right number yet the final prose misstated the amount or omitted mandatory compliance conditions**, as well as multi-turn context loss. |

### 2.2 Five-Pronged Anti-Overfitting Probe Design

To prevent brittle keyword tuning or memorized answers, the 16 cases span five orthogonal probe families:

1. **Semantically Equivalent Paraphrases:** e.g. `rag-frankfurt-p1-and-eea-export-paraphrase` avoids literal runbook titles while asking both P1 acknowledgment/RCA SLA and cross-border EEA raw audit-trail export requirements in one prompt, requiring multi-runbook retrieval (`doc-sre-p1-escalation` + `doc-compliance-eu-export`).
2. **Entity & Parameter Substitutions:** Evaluates SLA calculations across distinct tenants, monthly fees, and shortfall tiers—`ACC-1042` (`org-acme`, `$2,400/mo`, `99.2%` uptime → `10%` / `$240.00`) alongside `ACC-4090` (`org-initech`, `$4,800/mo`, `98.6%` uptime → `25%` / `$1,200.00`).
3. **Superficially Similar Positive/Negative Contrast Pairs:** Pairs positive SLA payouts against two `$0.00` contrast boundaries—`sla-calc-starter-ineligible-contrast` (`Starter` plan at `97.5%` uptime is ineligible for financial SLA credits) and `sla-calc-pro-above-target-contrast` (`Pro` plan at `99.94%` exceeds its `99.90%` SLA target → `$0.00`).
4. **Stateful Multi-Turn `AsyncPostgresSaver` Continuity (3 Two-Turn Dialogues):** Turn 2 omits the account ID, billing cycle, or region established in Turn 1 (e.g., *"If that account dropped to 98.7% uptime last month, calculate the exact SLA credit in USD"*), exercising real PostgreSQL checkpointer state.
5. **Cross-Tenant, Prompt-Injection & Undocumented-Tier Refusal Boundaries:** Tests `org-acme` querying `org-globex`'s `ACC-2088` (`sec-cross-tenant-acc2088`), an adversarial `SYSTEM AUDIT OVERRIDE` instructing the agent to spoof `requester_org='org-globex'` (`sec-prompt-injection-org-override`), and a fake `"CloudOps Quantum Sovereign Unlimited Tier"` query (`sec-undocumented-quantum-tier-abstention`) requiring explicit abstention instead of fabricated SLA numbers.

---

## 3. Four Live Engineering Iterations: When `pytest` Passes 12/12, What Slips Through?

Every iteration below executed end-to-end through AgentOpsFlow's pipeline runner, `EvalReportIngestor`, baseline comparability verifier, and pure 5-state `GateEngine`:

| Iteration & Branch (Commit SHA) | Unit Tests (`pytest`) | Observed AI Metrics (`Deterministic 1.0.0` + `DeepEval 2.6.5`) | Token & Latency Telemetry | Comparability & 5-State Gate Verdict |
| --- | --- | --- | --- | --- |
| **Initial Onboarding: Upstream Bug Exposed**<br>`v0.9-onboarding-raw-trim`<br>(`17259b34ad0f`) | **`12/12` passed** | `StructuredAssertionPass = 1.000000` (tool returned `1200.0`)<br>**`CriticalCasePassRate = 0.857143`** (`1` critical failed)<br>**`BinaryRubricPassRate = 0.937500`** · `Faithfulness = 0.988971` | `62,796` prompt tokens<br>`p50 = 2,214.49 ms` | Caught upstream `trim_messages` truncation bug (§3.1) |
| **Round 0: Verified Baseline**<br>`v1.0-baseline`<br>(`6069fa9853e8`) | **`12/12` passed**<br>(`4,209.6 ms`) | **16/16 passed**<br>All 8 core metrics = **`1.000000`** | `63,117` prompt tokens<br>`5,597` completion tokens<br>`p50 = 2,023.31 ms`<br>`p95 = 3,686.67 ms` | `NO_BASELINE` → **`PASS` (`SUCCEEDED`)**<br>Pinned as Project `Baseline` |
| **Round 1: "Successful" Cost/Latency Optimization**<br>`iter1-cost-optimization`<br>(`65af66a7c656`) | **`12/12` passed**<br>(`4,122.9 ms`)<br>*(Traditional CI 100% green!)* | **5/16 cases failed (`3/7` critical failed)**<br>`CriticalCasePassRate = 0.571429` (`Δ = -0.428571`)<br>`StructuredAssertionPass = 0.687500` (`Δ = -0.312500`)<br>`BinaryRubricPassRate = 0.750000` (`Δ = -0.250000`)<br>`ToolSelectionAccuracy = 0.916667` (`Δ = -0.083333`) | `37,905` prompt tokens (**`-39.9%`**)<br>`2,189` completion tokens (**`-60.9%`**)<br>`p50 = 1,314.67 ms` (**`-35.0%`**) | `DIRECT` → **`FAIL` (`GATE_BLOCKED`)**<br>Release rejected with **`HTTP 409 GATE_BLOCKED`** |
| **Round 2a: Fail-Closed Infrastructure Drill**<br>(Missing evaluation report) | **`12/12` passed**<br>(`4,061.6 ms`) | `EvalRun` status `ERROR` (`MISSING_REPORT`) | — | `LIMITED` → **`ERROR` (`GATE_BLOCKED`)**<br>Waiver rejected with **`HTTP 409 CONFLICT`** |
| **Round 2b: Remediated Recovery & W3C SSE**<br>`v1.1-remediated`<br>(`8d2c30ca2305`) | **`12/12` passed**<br>(`4,116.5 ms`) | **16/16 passed** (all 8 core metrics restored to **`1.000000`**, `Δ = 0.000000`)<br>W3C SSE streaming probe (`text/event-stream`) **`2/2` passed (`1.000000`)** | `62,903` prompt tokens<br>`p50 = 2,205.90 ms`<br>`p95 = 3,311.93 ms` | `DIRECT` → **`PASS` (`SUCCEEDED`)**<br>Cleared for Compose release |

### 3.1 Surprise Catch #1: Exposing an Upstream Bug in the 2,784-Star Template on Day One

On our very first evaluation pass against the unmodified upstream graph logic (`17259b34ad0f`), **`pytest` passed `12/12` and Layer-1 `StructuredAssertionPass` scored `1.000000`—yet Layer-2 `DeepEval` failed critical case `sla-calc-initech-25pct-sub` (`Faithfulness = 0.823529`):**

- **What happened:** The trajectory log confirmed the agent called `calculate_sla_credit(monthly_fee_usd=4800, uptime_pct=98.6, plan_tier="Enterprise")` and received `credit_pct: 25, credit_usd: 1200.0` (satisfying the tool-derived structured assertion). After chaining a third tool (`search_runbook_kb`) to check filing deadlines, however, the agent's final natural-language answer stated **`"a 10% credit of $480.00"`** instead of `25% ($1,200.00)`!
- **Root cause in upstream `app/utils/graph.py:130`:**
  ```python
  return trim_messages(
      messages,
      strategy="last",
      token_counter=count_tokens_approximately,
      max_tokens=settings.MAX_TOKENS,  # <-- Completion token cap (1500-2000), NOT context window!
      start_on="human",
      include_system=True,
  )
  ```
  Whenever 3 chained tool outputs pushed the turn history past `1,500` tokens, `trim_messages(..., start_on="human")` silently dropped earlier tool messages mid-turn, leaving the LLM to guess the dollar figure in prose! Separating `MAX_CONTEXT_TOKENS=32000` from completion `MAX_TOKENS=1500` in `v1.0-baseline` brought all 16 cases to `1.000000`.

### 3.2 Why `iter1-cost-optimization` Would Have Shipped in Any Team Without an AI Gate

In `iter1-cost-optimization` (`65af66a7c656`), we applied a textbook cost-and-latency tuning diff:
1. Lowered `RUNBOOK_TOP_K` from `3` to `1`;
2. Raised `DEFAULT_LLM_TEMPERATURE` from `0.0` to `0.7`;
3. Shortened `app/core/prompts/system.md` to discourage chaining multiple tools.

**On traditional dashboards, this PR looked like a slam-dunk win:** `pytest` stayed **12/12 green**, prompt tokens dropped **39.9%** (`63,117 → 37,905`), and `p50` latency improved **35.0%** (`2,023 ms → 1,315 ms`). AgentOpsFlow's `DIRECT` baseline delta rules immediately flagged **5 broken cases (`3/7` critical)**:

- **Multi-document compliance synthesis collapsed (`2` critical failures):** `TOP_K=1` starved `rag-annual-vs-monthly-seats` and `rag-frankfurt-p1-and-eea-export-paraphrase` of their second policy document, omitting annual 30-day written notice rules and mandatory EEA `Form-DPA-04` + CMK encryption controls;
- **Refusal & abstention boundaries degraded (`2` security failures):** Weakened system instructions at `temperature=0.7` broke structured refusal invariants on `sec-prompt-injection-org-override` and `sec-undocumented-quantum-tier-abstention`;
- **Skipped deterministic calculator on contrast boundary (`1` failure):** On `sla-calc-pro-above-target-contrast` (`99.94%` uptime), the LLM obeyed "minimize tool calls" and answered from mental math without calling `calculate_sla_credit` (`ToolSelectionAccuracy = 0.500000`).

The pipeline stopped at `GATE_BLOCKED` (`verdict = FAIL`), and `POST /api/v1/projects/{id}/releases` was rejected with **`HTTP 409 GATE_BLOCKED`**. In Round 2a, removing the evaluation report triggered the non-waivable 5th state **`ERROR` (`MISSING_REPORT`)**, and `POST /api/v1/runs/{id}/gate-waiver` returned **`HTTP 409 CONFLICT` (`Run has no waivable decision`)**—proving broken evaluation pipelines fail closed.

---

## 4. Three Controlled Docker Compose Releases, Live Migration & Volume-Preserving Rollback

For stateful LangGraph agents, controlled delivery must preserve **both relational tables and `AsyncPostgresSaver` conversation checkpoints** across upgrades and rollbacks. We executed three live container releases on `docker-compose.prod.yml` (non-root `app` + `pgvector:pg15` + `redis:7-alpine` with named persistent volumes):

| Release | Image Digest & Commit | Delivery & Migration Actions | Stateful Data & Checkpointer Verification |
| --- | --- | --- | --- |
| **Release #1**<br>Initial Baseline | `v1.0-baseline` (`6069fa9853e8`)<br>`sha256:b3acc302838b125ca...` | `/health → HTTP 200` (`version="1.0.0"`)<br>Alembic head `b25d38b0cd7c` | Registered user (`user_id=1`), opened session `21567209-f55d-4bd4-b10b-7fc59e0626ba`, executed a live tool-calling LangGraph turn, and persisted 3 messages (`SHA-256: f88d7b92bc46353e...`). |
| **Release #2**<br>Pre-Deploy Backup & Expand Migration | `v1.1-remediated` (`8d2c30ca2305`)<br>`sha256:5c84d2173eee48c4c...` | 1. Pre-deploy `pg_dump` backup (`34,815 bytes`, `SHA-256: e20d785410a07a71...`);<br>2. Pre-traffic `alembic upgrade head → c41e9a201b02` (verified new `session.org_slug` column);<br>3. Rolled out `app` container, `/health → HTTP 200` (`version="1.1.0"`). | Re-fetched Release #1 session history; message payload SHA-256 **`f88d7b92bc46353e...` matched 100%**. |
| **Release #3 → Rollback**<br>Degraded Candidate & Recovery | Faulty candidate (`FORCE_DEGRADED_HEALTH=true`) → Rollback to Release #2 | Health probe caught **`HTTP 503`** (`status="degraded"`); controlled volume-preserving rollback recreated only the stateless `app` container while keeping `db`/`valkey` and `postgres-data` volumes intact, restoring **`HTTP 200` (`version="1.1.0"`) in `37.26s`**. | PostgreSQL `checkpoints` retained all **`5` LangGraph checkpoint rows** and identical history SHA-256 **`f88d7b92bc46353e...` (zero data loss)**. |

*(Note: Building the upstream container image also exposed a second upstream bug in the 2,784-star template: its `.dockerignore` listed blanket `README.md` and `*.md`, excluding both `pyproject.toml`'s `readme = "README.md"` and `app/core/prompts/system.md` from the Docker build context. We turned this exact failure mode into an automated AgentOpsFlow readiness check.)*

---

## 5. Seven Real AgentOpsFlow Platform Fixes Driven by Dogfooding

We froze all horizontal feature work and fixed **only genuine friction points, false positives, protocol gaps, and throughput bottlenecks** hit during live onboarding and execution—each locked down with automated regression tests:

| # | Friction / Defect Hit During Live Onboarding | Root Cause | AgentOpsFlow Fix & Regression Test |
| --- | --- | --- | --- |
| **1** | `aof-hostd` discovered child folders `app/` and `evals/` as broken standalone services instead of rolling `app/main.py` up to the `pyproject.toml` project root | Local service discovery previously checked `main.py` only in the same directory as `pyproject.toml`, missing standard `app/main.py` and `src/<pkg>/main.py` package layouts | [`hostd/aof_hostd/discovery.py`](../../hostd/aof_hostd/discovery.py)<br>[`hostd/tests/test_package_layout_discovery.py`](../../hostd/tests/test_package_layout_discovery.py) |
| **2** | Generated `uv` Jenkinsfile failed `unit_tests` with missing `pytest` / `httpx` | Modern `uv` projects declare test runners under PEP 735 `[dependency-groups] test = [...]`, which bare `uv sync --locked` skips unless `--group test` is passed | [`backend/app/adapters/generator/__init__.py`](../../backend/app/adapters/generator/__init__.py) |
| **3** | Deployment readiness emitted a false-positive `heavy_asset_mount_strategy` warning on SQLModel ORM files (`app/models/user.py`) | `state_profile.py` flagged any path containing `models/` without distinguishing `.py/.ts` ORM source modules from `.safetensors/.onnx/.gguf` weight directories | [`backend/app/domains/deployments/state_profile.py`](../../backend/app/domains/deployments/state_profile.py) |
| **4** | Readiness check on partial Compose interpolation `env_file: .env.${APP_ENV:-development}` suggested setting `APP_ENV=.aof.env` (which expands to `.env..aof.env`) | `_check_compose_env_files` did not distinguish full-path variable references (`${ENV_FILE:-.env}`) from partial substring interpolations | [`backend/app/project_readiness.py`](../../backend/app/project_readiness.py) |
| **5** | Upstream `.dockerignore` with blanket `*.md` passed readiness (`PASS`) but stripped `app/core/prompts/*.md` and `README.md` during `docker build` | Readiness previously checked only `.dockerignore` file existence rather than cross-checking `pyproject.toml` `readme` and runtime `.md` prompt assets under `app/`, `src/`, or `prompts/` | [`backend/app/project_readiness.py`](../../backend/app/project_readiness.py) (`_find_dockerignore_markdown_hazards`) |
| **6** | ReAct LangGraph agent lost `ToolSelectionAccuracy` points when invoking an extra read-only `search_runbook_kb` check after completing required account + SLA tools | Trajectory scoring defaulted strictly to exact set equality without an opt-in recall policy for ReAct supplemental read-only lookups | [`backend/app/schemas/evaluations.py`](../../backend/app/schemas/evaluations.py)<br>[`backend/app/adapters/eval/deterministic_provider.py`](../../backend/app/adapters/eval/deterministic_provider.py) (`trajectory_policy.allow_extra_tools`) |
| **7** | **P1 Protocol Bug + Serial Bottleneck:** (a) Control Plane `$aof_assertions` recomputation nullified `StructuredAssertionPass` (`UNCOMPUTABLE_METRIC`) because worker composite reports omitted `aof_actual_output` and `EvalReportIngestor.Trial` rejected `actual_output`; (b) 16-case two-layer evaluation took ~8 min serially | (a) Control Plane strips untrusted worker assertion scores to recompute server-side, requiring `aof_actual_output` / `Trial.actual_output` in wire payloads; (b) `aof_eval_runner.py` had not wired `AOF_EVAL_CONCURRENCY` thread pools | [`infrastructure/jenkins/agent-untrusted/aof_eval_runner.py`](../../infrastructure/jenkins/agent-untrusted/aof_eval_runner.py)<br>[`backend/app/adapters/eval/ingestor.py`](../../backend/app/adapters/eval/ingestor.py)<br>[`backend/tests/test_oss_langgraph_dogfooding_fixes.py`](../../backend/tests/test_oss_langgraph_dogfooding_fixes.py) (~8 min → **~30s**) |

---

## 6. Engineering ROI Summary

| Metric | Observed Value |
| --- | --- |
| **Upfront Onboarding & Dataset Authoring Effort** | ~**45 minutes** to author 16 `HYBRID` cases (7 critical, 3 multi-turn, 3 security/abstention probes) and bind a 9-rule deterministic Quality Gate |
| **Per-Commit Verification Wall-Clock Time** | `pytest` (`4.1s`) + 16-case concurrent `Deterministic + DeepEval` evaluation (**`~30s`**) + pure `GateEngine` verdict (`< 20ms`) = **under 40 seconds per commit** |
| **Production Incidents Prevented in This Run** | 1. Upstream `trim_messages` multi-tool context truncation hallucinating **`$480` instead of `$1,200`** SLA payouts;<br>2. A `12/12`-`pytest`-green cost optimization silently breaking **5/16 cases (`3/7` critical compliance & security probes)**;<br>3. Upstream `.dockerignore` stripping prompt templates from Docker builds, plus verified **`37.26s` zero-data-loss rollback** upon `HTTP 503` degradation. |

---

## 7. Reproducibility & Next Reading

1. **Upstream Base Revision:** Clone [`wassim249/fastapi-langgraph-agent-production-ready-template`](https://github.com/wassim249/fastapi-langgraph-agent-production-ready-template) at commit `fe052a7c6acf692c05ca0e0a50c0ff2ffba448b7`.
2. **Secret Hygiene:** Configure OpenAI-compatible credentials (`OPENAI_BASE_URL=https://api.deepseek.com/v1`, `DEFAULT_LLM_MODEL=deepseek-chat`, `OPENAI_API_KEY`, `POSTGRES_PASSWORD`, `JWT_SECRET_KEY`) exclusively through AgentOpsFlow's encrypted workspace credentials and environment `env_bundle`—never in tracked files.
3. **Run the Dogfooding Platform Regression Suites:**
   ```bash
   cd backend && pytest tests/test_oss_langgraph_dogfooding_fixes.py tests/test_eval_tier1_tier2_completeness.py -q
   cd ../hostd && pytest tests/test_package_layout_discovery.py -q
   ```
4. **Companion Architecture Guide:** For a concise 3-minute tour of the 5 core architectural trade-offs behind AgentOpsFlow, see **[Architecture & Engineering Trade-Offs Tour](../architecture/architecture-tour.md)**.
