# Changelog

All notable user-facing changes to **AgentOpsFlow (Developer Edition)** are documented in this file.

## Unreleased

### Vendor-Neutral Failure Log / OTLP / OpenInference Data Flywheel & Oracle Anchoring

- **OTLP JSON, OpenInference & JSONL Failure Log Normalizer & Staging API (`ADR-0020`, `backend/app/adapters/observability/trace_import.py`, `backend/app/domains/evaluations/failure_flywheel.py`, `backend/app/api/evaluations_routes.py`):**
  - Added zero-dependency normalization across OTLP JSON (`ExportTraceServiceRequest` multi-span trace grouping, root span selection, child `TOOL`/`RETRIEVER` aggregation, `STATUS_CODE_ERROR` & exception events), OpenInference & OTel GenAI semantic conventions (`input.value`, `output.value`, indexed `llm.input_messages.*` / `llm.output_messages.*.tool_calls.*`, `retrieval.documents.*`, `gen_ai.*`), and structured JSONL/JSON failure logs (`<= 4 MiB`, `<= 2,000` spans/records, SSRF-safe external trace URLs, and full Workspace Vault `Redactor` scrubbing prior to persistence).
  - Added read-only `POST /api/v1/datasets/{id}/candidates/parse-failure-logs`, mutating `POST /api/v1/datasets/{id}/candidates/import-failure-logs` (deduplicating across `failure_record_id`, `trace_id`, `langfuse_trace_id`, and normalized `input_json` digests), and `aof import-failures` (`aof-sidecar import-failures`, supporting `--dry-run` preview and `DRAFT` staging over `127.0.0.1` HTTP or zero-port Desktop Named Pipe / UDS).
- **1-Click Regression Candidate Staging UI & Hard `T4/T5` Oracle Anchoring (`frontend/src/components/FailureLogImportDialog.vue`, `frontend/src/components/CandidateObservationBox.vue`, `frontend/src/pages/Datasets.vue`, `backend/app/domains/evaluations/candidate_staging.py`):**
  - Added an always-available **`Import Failure Logs`** entry on `Datasets.vue` (requiring zero Langfuse configuration while preserving optional `Import from Langfuse`) with file drop/upload or paste, default `Failed / Low-Score Only` filtering, pre-checked eligible failures, and 1-click **`Stage Selected as Regression Candidates` (`1 键生成回归候选`)**.
  - Isolated online `observed_output`, `observed_tools`, and `retrieved_contexts` strictly under `provenance_json.historical_evidence` (`evidence_tier = "T4_T5_OBSERVATION"`, never auto-populating `expected_output_json`), added `T4/T5 Observation Evidence` cards and `Authoritative Project Notes (T2 Oracle)` binding (`oracle_note_ids` with transitive note-egress propagation) to `Datasets.vue`, and enforced `422 ORACLE_ANCHOR_REQUIRED` against blind approvals of unanchored failure observations.

### Lightweight Python / TypeScript Eval SDK & `aof eval` Local Inner-Loop CLI

- **Zero-Dependency Python & TypeScript Eval SDKs (`sdk/python/aof_eval_sdk/`, `sdk/typescript/src/`):**
  - Added lightweight Python (`aof-eval-sdk`: `Eval`, `EvalCase`, `TaskOutput`, `ToolCall`, `Score`, `@scorer`) and TypeScript (`@agentopsflow/eval-sdk`: `defineEval`, `runEval`, `scorer`) packages with zero external runtime dependencies, built-in zero-LLM deterministic scorers (`exact_match` / `exactMatch`, 8-operator `$aof_assertions` `structured_assertions` / `structuredAssertions`, `tool_trajectory` / `toolTrajectory`, `source_attribution` / `sourceAttribution`), `custom.<name>` custom scorers, `strict-v1` multi-trial aggregation, and async concurrency.
  - Added `aof eval` (`aof_eval_sdk.cli`, `aof-sidecar eval`, and `aof-eval` Node CLI) supporting sub-second local execution of `.py` and `.ts`/`.mjs` suites without Jenkins and pushing Wire Protocol v1 results over loopback HTTP (`127.0.0.1` enforced by default) or zero-port Desktop Named Pipe / Unix Domain Socket IPC with direct Side-by-Side Diff Workbench deep-links (`?base_run_id=...&target_run_id=...`).
- **Control Plane `LOCAL_SDK` Ingestion & Fail-Closed `SELF_REPORTED` Trust Guards (`Alembic 0024`, `ADR-0019`, `backend/app/domains/evaluations/local_sdk.py`, `backend/app/domains/pipelines/local_eval.py`):**
  - Added `POST /api/v1/projects/{id}/local-eval-runs` (32 MiB bounded, `Idempotency-Key` protected, supporting user JWT or narrow inner-loop `aof_tok_...` `AgentApiToken`s), reusing inline `EvalDatasetVersion` rows by canonical `content_sha256` for automatic `DIRECT` comparability while blocking machine tokens from mutating human-published datasets (`403 HUMAN_APPROVAL_REQUIRED`).
  - Enforced server-assigned `origin = "LOCAL_SDK"` and `trust_level = "SELF_REPORTED"`, zero CI evaluation cache attachment, `409 BASELINE_INELIGIBLE` on Baseline pinning, `409 UNTRUSTED_EXECUTION_AUTHORITY` / `409 GATE_BLOCKED` on all Release/deployment paths, `409 LOCAL_SDK_RUN` on CI retries, and bilingual `LOCAL_SDK` provenance badges/alerts across `Comparison.vue`, `Evaluations.vue`, and `EvaluationDetail.vue`.

### Case-by-Case Side-by-Side Diff Workbench & Gate Attribution

- **Case-Level Comparison & Gate Attribution Backend (`backend/app/domains/quality_gates/case_diff.py`, `backend/app/domains/quality_gates/service.py`, `backend/app/api/quality_gates_routes.py`, `backend/app/schemas/quality_gates.py`):**
  - Enriched `GET /api/v1/projects/{id}/compare` (`metric_metadata`, `transition_counts`, `gate_attribution`) and added paginated, filterable, polarity-aware `GET /api/v1/projects/{id}/case-diff` pairing Base and Target `CaseResult` rows in 2 bulk queries (`MATCHED` / `MODIFIED_CASE` / `TARGET_ONLY` / `BASE_ONLY` and 10 status transitions).
  - Enforced exact 6-decimal `Decimal` deltas solely under `DIRECT` + `MATCHED` comparability (`422 COMPARABILITY_NOT_DIRECT` on non-`DIRECT` numeric delta bounds), paired Binary Rubric criterion flips (`PASS_TO_FAIL` / `FAIL_TO_PASS`), computed tool trajectory step deltas, attributed deterministic Quality Gate rule breaches (`CRITICAL_CASE_NOT_PASSED`, `CASE_THRESHOLD_BREACH`, `CASE_DELTA_BREACH`, `UNKNOWN_REQUIRED_CASE`), and applied secret redaction and payload bounding exclusively to the sliced page.
- **Side-by-Side Diff Workbench UI (`frontend/src/pages/Comparison.vue`, `frontend/src/components/CaseDiffMatrix.vue`, `frontend/src/components/CaseDiffDrawer.vue`, `frontend/src/caseDiff.ts`):**
  - Added status-flip quick-filter chips (`PASS → FAIL`, `PASS → UNKNOWN`, `FAIL → PASS`, `Critical Regressions`), Focus Metric `Δ` range filters, `LIMITED`/`INCOMPATIBLE` delta-withheld guards, a wide Side-by-Side Diff Drawer with `Prev`/`Next` stepping, canonical JSON + multiline LCS split diff, Binary Rubric criterion flip cards, Tool-Call Trajectory step diff, Gate-Rule Attribution cards, and 1-click failure staging to `EvaluationCandidate`.

---

## 0.9.2

### Console & Desktop Shell Alignment Polish

- **Unified Shell, Topbar & Sidebar Grid (`frontend/src/App.vue`, `frontend/src/components/Sidebar.vue`, `frontend/src/shell.css`, `frontend/src/style.css`):**
  - Standardized all topbar controls (`0-Port Desktop` pill, CI Engine toggle, Quick Jump bar, User Guide button, language switch, theme toggle) to a uniform `34px` height and added a `max-width: 1536px` `.topbar-inner` container so wide-screen topbar edges align pixel-for-pixel with the main page content rails.
  - Aligned the sidebar brand header height (`64px`) and bottom border continuously with the topbar, unified sidebar icon sizes (`17px`) and left alignment rails, flushed the project switcher with active nav pills, and tuned vertical rhythm so Sign Out stays visible without clipping at the default `1360×860` Desktop window height.
  - Standardized `.panel` padding (`20px`), `.nav-btn` (`36px`) / `.nav-btn--sm` (`30px`) heights, full-width form `.el-input-number` controls, `36px` `.el-radio-button__inner`, and context-aware `.filters` alignment across all pages.
- **Dashboard Bento Grid & Cross-Page Alignment (`Dashboard.vue`, `Projects.vue`, `WorkspaceRuns.vue`, `Knowledge.vue`, `ProjectDetail.vue`, `Pipeline.vue`, `QualityGates.vue`, `RunDetail.vue`, `Deployments.vue`, `Settings.vue`, and embedded panels):**
  - Realigned the Dashboard upper 3-project shortcut strip and lower `Recent Pipeline Runs` / `Local Dev Status` / `System status` sections onto one shared 3-column (`20px`-gutter) grid with equalized bottom edges, consistent `20px` inner rails, single-row compact project quick links at `1360px`, and uniform status-panel headers and rows.
  - Fixed page-specific control height mismatches, wrapped filter rows, `LOCAL_ONLY` 2-column Pipeline schedule grids, full-width `build_image` alerts, bottom-aligned side-by-side Local Dev service cards, uniform Quality Gate rule breakpoints, centered Observability switches, Settings tab header consistency, Deployment dialog approval alignment, and odd-count Diagnostic report card spans.

---

## 0.9.1

### 28-Repo Public OSS Agent Skeleton Regression Corpus & Onboarding Blind-Spot Fixes

- **28-Repo Public GitHub OSS Agent Skeleton Corpus (`backend/tests/fixtures/oss_agent_skeletons/public_oss_agents.json` & `backend/tests/test_oss_agent_skeleton_corpus.py`):**
  - Harvested sanitized directory/manifest skeletons exclusively from **28 real public GitHub open-source Agent repositories** (`langgenius/dify`, `infiniflow/ragflow`, `BerriAI/litellm`, `microsoft/autogen`, `langchain-ai/open-agent-platform`, `langchain-ai/chat-langchain`, `langchain-ai/local-deep-researcher`, `langchain-ai/react-agent`, `run-llama/chat-llamaindex`, `wassim249/fastapi-langgraph-agent-production-ready-template`, `pydantic/pydantic-ai`, `openai/openai-agents-python`, `stanfordnlp/dspy`, `agno-agi/agno`, `mem0ai/mem0`, `Significant-Gravitas/AutoGPT`, `All-Hands-AI/OpenHands`, `Mintplex-Labs/anything-llm`, `FlowiseAI/Flowise`, `lobehub/lobe-chat`, `vercel/ai-chatbot`, `mastra-ai/mastra`, `JoshuaC215/agent-service-toolkit`, `qdrant/mcp-server-qdrant`, `modelcontextprotocol/servers`, `huggingface/smolagents`, `deepset-ai/haystack`, `chainlit/chainlit`) to verify bounded file collection, stack detection, Jenkinsfile generation, onboarding readiness, and `aof-hostd` service discovery continuously in CI.
- **Monorepo, Multi-Package-Manager & False-Positive `BLOCKED` Fixes:**
  - **Shallow-first manifest prioritization (`backend/app/adapters/git/files.py`):** Ordered `tier0` manifests by `(path.count("/"), path)` and raised manifest scan depth to `<= 4` so deep `apps/*`/`packages/*` manifests never evict root `package.json`, `pnpm-lock.yaml`, `pyproject.toml`, or `docker-compose.yml` under `MAX_FILES = 64`; added `pdm.lock`, `Pipfile.lock`, `bun.lock`, and `bun.lockb` to `NAME_ONLY_MANIFESTS`.
  - **Expanded package manager & framework detection (`backend/app/adapters/detector/__init__.py`, `backend/app/adapters/generator/__init__.py`):** Added `pdm`, `bun`, `conda`, `setup.py`/`setup.cfg`, and `*.dockerfile` support; fixed `package.json` `"packageManager": "bun@..."` classification; added monorepo Python subdirectory resolution and lockfile-optional `uv sync` fallback in generated `Jenkinsfile`s; expanded Agent framework detection (`PydanticAI`, `OpenAI Agents`, `CrewAI`, `AutoGen`, `DSPy`, `Agno`, `Smolagents`, `Haystack`, `Semantic Kernel`, `MCP`, `Mem0`, `LiteLLM`, `Next.js`, `Nuxt`, `Hono`, `NestJS`, `Vercel AI SDK`, `LangChain.js`, `LangGraph.js`, `Mastra`).
  - **Eliminated false-positive readiness & Compose `BLOCKED` checks (`backend/app/adapters/deploy/compose_guard.py`, `backend/app/project_readiness/`):** Added `compose_relpath` root-relative mount jailing so subdirectory Compose files (e.g. `containers/dev/compose.yml` mounting `../../:/app`) validate cleanly; excluded empty-default `${VAR:-}`, non-secret config parameters (`MAX_TOKENS`, `BYPASS_*`), and blank optional `.env.example` integrations (`LANGFUSE_*`, `SENTRY_DSN`) from mandatory `BLOCKED` secrets; treated prebuilt-image-only `REPO_COMPOSE` stacks (`image:` without `build:`) as `PASS` on `dockerfile` readiness.
  - **Monorepo & package-boundary discovery (`hostd/aof_hostd/project_discovery/`):** Added depth-2 `apps/*`/`packages/*`/`services/*` workspace discovery and `docker/`/`containers/` Compose recognition while preventing internal submodules of a single Python package (`__init__.py` in `dname != "src"`) or `examples`/`evals`/`benchmarks`/`tutorials` directories from splitting into spurious services.

### Zero-Code HTTP SUT Request/Response Mapping Escape Hatch (`sut_http`)

- **Declarative Zero-Code `sut_http` Mapping (`backend/app/adapters/eval/sut_protocol.py`, `infrastructure/jenkins/agent-untrusted/aof_eval/sut_http_mapping.py`):**
  - Added Fail-Closed `sut_http` configuration across `deterministic`, `deepeval`, and `promptfoo` engines (`preset` in `passthrough` / `openai_chat` / `langserve_invoke` / `dify_chat` / `custom`, `method` `POST`/`PUT`, static non-secret `headers`, strictly scoped `auth_env` matching `^AOF_SUT_[A-Z0-9_]{1,48}$` with `auth_header`/`auth_scheme`, bounded `request_template` with `{{prompt}}` / `{{messages}}` / `{{history}}` / `{{session_id}}` / `{{server_session_id}}` / `{{input_json}}` / `{{input.field:-default}}` placeholders, and dot-path extractors `input_prompt_path`, `output_path`, `contexts_path`, `context_text_field`, `tools_path`, `usage_path`, `trace_id_path`, `session_id_field`, `response_session_id_path`).
  - Added server-assigned multi-turn session chaining (`response_session_id_path`, including Dify's empty-on-turn-1 `conversation_id` lifecycle) and automatic normalization of OpenAI `function.arguments` (JSON string or object) and LangChain/LangGraph `args` / `tool_input` tool-call payloads in `_normalize_tool_calls`.
  - Added `SutMappingEditor.vue` (`frontend/src/sutMapping.ts`, `Pipeline.vue`) for configuring presets, custom templates, auth env names, and response dot-paths directly in the Pipeline Designer.

### Automated Cloud Windows Installer Build & SLSA Build Provenance

- **Protected-Branch GitHub Actions Release Pipeline (`.github/workflows/release-windows.yml` & `backend/tests/test_release_workflow_contract.py`):**
  - Automated clean-environment Windows installer builds on `windows-latest` triggered by SemVer tags (`v*`), failing closed unless the tagged commit is an ancestor of `origin/main`, `main` is verified `protected: true` via GitHub API, and all 7 workspace manifests share the exact tag version.
  - Bundles and smoke-tests the unified Python sidecar (`aof-sidecar.exe`: `backend` + `aof-hostd` + `mcp`) and `ci-stack/jenkins` templates in the same workflow before running `tauri build`, publishes `SHA256SUMS.txt` alongside `AgentOpsFlow_0.9.1_x64-setup.exe` and `AgentOpsFlow_0.9.1_x64_en-US.msi`, generates Sigstore SLSA Build Provenance attestations via `actions/attest-build-provenance@v4` (`gh attestation verify`), and documents the distinction between SLSA provenance and Windows SmartScreen Authenticode signing in `README.md`, `README.zh-CN.md`, and Release notes.

---

## 0.9.0

### Version Realignment to Pre-1.0 (`0.9.0`)

- **Honest Pre-1.0 Maturity Versioning:** Realigned workspace packages (`backend`, `hostd`, `frontend`, `desktop`, Tauri/Cargo manifests, MCP `serverInfo`), Windows installers (`AgentOpsFlow_0.9.0_x64-setup.exe`, `AgentOpsFlow_0.9.0_x64_en-US.msi`), and public releases from earlier `1.x` labels back to **`0.9.0`**. While the single-node Developer Edition is functionally complete and dogfooded end-to-end, AgentOpsFlow remains under active real-project onboarding hardening prior to external sealed blind QA (`Wave Q3` / `V1–V6`) and broader external project diversity, so `0.x` accurately communicates pre-1.0 maturity. *(Historical `1.0.0–1.9.6` headings below are preserved verbatim for commit traceability.)*

### Deep-Module Decomposition & CI Code-Health Guard

- **Zero-Exemption Production File Budgets (`<= 1,500 lines` & `<= 90 KiB`):**
  - Decomposed all oversized modules across the Execution Plane, Control Plane, Host Companion, Web Console, and Desktop runtime into cohesive submodules behind stable public interfaces:
    - `infrastructure/jenkins/agent-untrusted/aof_eval_runner.py` (`4,593 → 298` lines) + `aof_eval/` (`common.py`, `sse_stream.py`, `sut_client.py`, `deterministic_engine.py`, `deepeval_engine.py`, `promptfoo_engine.py`, `reporting.py`);
    - `backend/app/domains/evaluations/candidates.py` (`3,166 → 632` lines) + `candidate_templates.py`, `candidate_validation.py`, `candidate_staging.py`;
    - `backend/app/project_readiness.py` (`2,915` lines) → package `backend/app/project_readiness/` (`__init__.py`, `models_and_scan.py`, `templates.py`, `ci_cd_checks.py`, `env_and_eval_checks.py`);
    - `backend/app/domains/local_workspace/__init__.py` (`2,712 → 1,047` lines) + `launch_profile.py`, `compose_deps_ops.py`, `lifecycle_ops.py`;
    - `hostd/aof_hostd/project_discovery.py` (`2,144` lines) → package `hostd/aof_hostd/project_discovery/` (`__init__.py`, `constants_and_env.py`, `directory_browser.py`, `service_inspectors.py`);
    - `backend/app/adapters/deploy/__init__.py` (`1,898 → 439` lines) + `_worker_driver_local.py`, `_worker_driver_remote.py`;
    - `frontend/src/components/LocalDevWorkspacePanel.vue` (`3,424 → 1,459` lines), `LocalDiscoveryDialog.vue` (`2,029 → 1,146` lines), `Deployments.vue` (`1,681 → 1,427` lines), `frontend/src/i18n.ts` (`2,079 → 34` lines + `locales/`), and `desktop/src-tauri/src/sidecar.rs` (`1,859 → 1,439` lines + `sidecar_tests.rs`).
- **Eliminated Duplicated Worker Scripts & Enforced Mechanical CI Ceilings:**
  - Consolidated duplicated `aof_snapshot_fetch.py` copies from `agent-trusted/` and `agent-untrusted/` into a single shared `infrastructure/jenkins/common/aof_snapshot_fetch.py` referenced by both worker `Dockerfile`s.
  - Added `scripts/check_code_health.py` and `backend/tests/test_code_health_guard.py` (wired into GitHub Actions CI alongside `hostd/tests`) to enforce `<= 1,500 lines` and `<= 90 KiB` across 100% of production `.py`, `.ts`, `.vue`, and `.rs` files and forbid duplicate worker scripts under `infrastructure/jenkins/`.

### CI Determinism & Workflow Scoping

- **Eliminated Async WebCrypto Threadpool Race in Frontend Tests:** Replaced async `crypto.subtle.digest('SHA-256', ...)` in `frontend/src/sha256.ts` with a deterministic synchronous pure-TypeScript FIPS 180-4 SHA-256 implementation inside `sha256Hex`, eliminating cross-test microtask/threadpool races during `LocalDevWorkspacePanel` service confirmation tests on 2-vCPU CI runners.
- **Scoped GitHub Actions Triggers:** Added explicit `push.branches` filtering and `concurrency` cancellation to `.github/workflows/ci.yml` so pushing a release tag alongside `main` no longer spawns duplicate CI runs on the same commit.

---

## 1.9.6 *(historical pre-realignment label)*

### Tier 1 & Tier 2 AI Evaluation Completeness

- **Evidence-Anchored Binary Rubrics (`BinaryRubricPassRate`):**
  - Added typed `binary_rubrics` schema (`id`, `statement`, `evidence_anchor`, `weight`, `required`) to `CaseVerificationSpec` (`backend/app/schemas/evaluations.py`), preserved through candidate staging, editing, human review, and dataset publication (`candidates.py`, `datasets.py`).
  - Wired strict `GEval(..., strict_mode=True)` evaluation inside `aof_eval_runner.py` with `<UNTRUSTED_SUT_DATA>` prompt-injection delimiters and Fail-Closed enforcement: any failed `required: true` criterion clamps `BinaryRubricPassRate` to `0.000000` (while recording raw `weighted_pass_rate` in `evidence_json.rubric_summary`) in both the worker runner and backend `aggregate()` (`run_trials.py`, `run_evidence.py`, `metric_registry.py`).
- **Authoritative Semantic & Multi-Turn DeepEval Wiring:**
  - Wired `AuthoritativeSemanticCorrectness` (anchored to `rule_statement` and `oracle_refs`) and `MultiTurnConsistency` (preserving supplied `initial_history` and per-turn transcript) into the DeepEval worker runner, with structural `SKIPPED` handling for non-applicable cases.
  - Added `_OpenAICompatJudge(DeepEvalBaseLLM)` in `aof_eval_runner.py` so DeepEval `2.6.5` runs cleanly against local Ollama and OpenAI-compatible non-OpenAI endpoints (DeepSeek, Qwen, etc.) without hitting OpenAI's hardcoded model allowlist.
- **Stateful Multi-Turn HTTP SUT Loop & Real Resource Telemetry:**
  - Added bounded stateful multi-turn SUT execution (`MAX_TURNS = 32`, run/trial-scoped `session_id`, preserved `initial_history`, per-turn transcript & Fail-Closed `TURN_{i}_*` error attribution) with SSRF/egress validation and IP pinning across all three providers (`deterministic`, `deepeval`, `promptfoo`).
  - Extracted real SUT `prompt_tokens`, `completion_tokens`, `total_tokens`, `cost_usd`, and latency (`p50_latency_ms` / `p95_latency_ms`, requiring complete case coverage — never fabricating missing fields) into Wire v1 single-trial and multi-trial (`compose_multitrial_report`) reports for deterministic `GateEngine` cost/token/latency gating.
- **Promptfoo v0.109.0 Out-of-the-Box Security Suites:**
  - Upgraded `blackbox_e2e`, `redteam_prompt_injection`, `redteam_pii`, and `redteam_jailbreak` config generation with JS-valid regexes, `defaultTest.options.provider` judge routing, `redteam run` CLI flags, exit code `100` + `failureReason` classification (`1/ASSERT` vs `2/ERROR`), strict `(case_key, suite, probe_id)` probe manifests, `testCase.metadata` fallback on runtime errors, and fail-closed binary aggregation across multi-probe security metrics.
- **Flexible Deterministic Agent Trajectory Metrics:**
  - Added zero-LLM `ToolSelectionAccuracy`, `ToolArgumentAccuracy` (1-to-1 greedy matching), `TrajectoryEfficiency` (`max_steps` + `forbid_identical_retries`), and `ToolRecoveryRate` (correlated failed-then-succeeded tool recovery) across `deterministic_provider.py`, `aof_eval_runner.py`, and `CaseVerificationSpec.trajectory_policy`.

### Native SSE Streaming SUT Protocol Adaptation & Eval Console UX

- **Native W3C SSE (`text/event-stream`) SUT Protocol (`sut_protocol` & `sut_sse`):**
  - Added Control Plane schema validation (`backend/app/adapters/eval/sut_protocol.py`) and worker runtime execution (`aof_eval_runner.py`) supporting `sut_protocol` (`auto` / `json` / `sse`) and declarative `sut_sse` mapping (`delta_events`, `done_events`, `error_events`, `text_path`, `final_output_path`, `contexts_path`, `context_text_field`, `tools_path`, `usage_path`, `done_sentinel`, `session_id_field`) across `deterministic`, `deepeval`, and `promptfoo` engines.
  - Built an incremental, byte-bounded (4 MiB), wall-clock-deadline-enforced W3C SSE parser safe against split multi-byte UTF-8 chunks, slow-loris heartbeats, and truncated JSON frames; supports OpenAI streaming (`choices[0].delta.content`, incremental `delta.tool_calls`, `[DONE]`), Anthropic Messages SSE (`message_start` + `content_block_delta` + `message_delta` merged usage & `tool_use`), custom app `delta`/`done`/`sources`/`tool_call`/`tool_result`/`error` streams, real `ttft_ms` capture, and native Promptfoo arrow-function SSE `transformResponse`.
- **Worker Image & Console Updates:**
  - Updated `infrastructure/jenkins/agent-untrusted/Dockerfile` to layered `uv pip install` with `PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1` and optional `PIP_INDEX_URL`/`NPM_REGISTRY` build args for reliable pinned `deepeval==2.6.5` & `promptfoo@0.109.0` builds.
  - Updated `Pipeline.vue`, `QualityGates.vue`, `EvaluationDetail.vue`, `contracts.ts`, and `i18n.ts` with SUT protocol & SSE mapping editors, binary rubric checklists, agent trajectory summaries, multi-turn transcript drawers, and run token/latency/cost cards.
- Updated workspace packages and Windows installers to `1.9.6`.

### Third-Party OSS LangGraph Dogfooding & Onboarding Hardening

- **End-to-End Third-Party OSS Agent Dogfooding Fixes:**
  - Rolled up standard Python package entrypoints (`app/main.py` and `src/<pkg>/main.py`) onto the parent `pyproject.toml`/`requirements.txt` project root in `hostd/aof_hostd/discovery.py` (`-m uvicorn app.main:app`) while suppressing non-manifest child packages from generating broken standalone service entries.
  - Updated `uv` Jenkinsfile dependency setup (`backend/app/adapters/generator/__init__.py`) to detect and include PEP 735 `[dependency-groups]` (`--group`) and `[project.optional-dependencies]` (`--extra`) test/dev dependencies instead of bare `uv sync --locked`.
  - Fixed false-positive `heavy_asset_mount_strategy` readiness warnings on SQLModel/SQLAlchemy ORM packages (`app/models/*.py`) in `backend/app/domains/deployments/state_profile.py`, distinguished full-path `${ENV_FILE:-.env}` from partial `.env.${APP_ENV:-development}` Compose `env_file` interpolations, and added `.dockerignore` hazard detection when blanket `*.md` rules strip `pyproject.toml` `README.md` or runtime prompt `.md` templates under `app/`, `src/`, or `prompts/` (`backend/app/project_readiness.py`).
  - Added opt-in `trajectory_policy.allow_extra_tools` (`backend/app/schemas/evaluations.py`, `deterministic_provider.py`, `aof_eval_runner.py`) for ReAct agents performing supplemental read-only lookups within `max_steps`.
  - Preserved `evidence_json["aof_actual_output"]` and multi-trial `Trial.actual_output` across `aof_eval_runner.py` and `backend/app/adapters/eval/ingestor.py` for server-side `$aof_assertions` recomputation, and wired `AOF_EVAL_CONCURRENCY` thread-pool parallelism across HTTP SUT sampling and DeepEval case execution.
- **Reproducible Case Study & Architecture Trade-Offs Tour:**
  - Added bilingual reproducible third-party OSS dogfooding case study (`docs/case-studies/fastapi-langgraph-agent-dogfooding.md` / `.zh-CN.md`) and 3-minute engineering trade-offs tour (`docs/architecture/architecture-tour.md` / `.zh-CN.md`).

---

## 1.9.5

### Local Dev Workspace Docker Dependency Recognition, 3-State Port Reconciliation & Auto-Start

- Added **4-layer structural Docker Compose dependency recognition** (`hostd/aof_hostd/{dep_catalog,compose_deps}.py`) covering **50+ middleware engines** across 10 categories (relational/distributed SQL & PgBouncer/ProxySQL poolers, Redis/Valkey/Memcached/etcd/Consul/ZooKeeper, MongoDB/Cassandra/Neo4j/ArangoDB/SurrealDB, Qdrant/Milvus/Weaviate/ChromaDB/Meilisearch/Typesense/Ollama/vLLM/TEI, Elasticsearch/OpenSearch/ClickHouse/InfluxDB, RabbitMQ/Kafka/Redpanda/Pulsar/NATS/MQTT/Temporal, MinIO/LocalStack/Azurite/DynamoDB, Keycloak/Vault/PostgREST/Hasura/Mailpit, OTLP/Jaeger/Prometheus, Browserless/Selenium/Gotenberg/Tika) and expanding static package discovery to **75+ Python** and **65+ Node.js/TypeScript** packages:
  - Expands `${VAR:-default}` variables statically without reading `.env` secrets, supports YAML anchors and overlay Compose files (`docker-compose.*.yml`), classifies admin UIs (`pgadmin4`, `phpmyadmin`, `redisinsight`, `temporal-ui`, `kafka-ui`, `kibana`, `grafana`, `attu`) as opt-in `DEV_TOOL`, recognizes corporate private-registry containers via canonical port + data volume signatures and `APP` `depends_on` graph topology, and strictly excludes `build:` apps, local-service port overlaps, reverse-proxy gateways, one-shot migration jobs, and `-worker`/`-consumer` images.
- Added **3-state runtime container & port reconciliation** (`RUNNING_COMPOSE`, `SATISFIED_EXTERNAL`, `PORT_CONFLICT`) plus **ephemeral `127.0.0.1` loopback port bridging** for full-container Compose manifests omitting host `ports:` mappings (zero project directory mutation):
  - Automatically skips starting duplicate containers when an external Docker container (including port-range mappings) or native host service already satisfies the target port — even when Docker Desktop is stopped — while blocking unrelated port conflicts before running `docker compose up -d`.
- Upgraded **`LocalDevWorkspacePanel.vue`** (`Alembic 0023` `LocalProjectBinding.compose_deps_config_json` & `COMPOSE_DEPS` host command):
  - Added live Docker dependency status badges, independent **Start / Stop Dependencies** controls, default-ON **Auto-start with app** linkage (keeping dependency containers running on service `Stop` + `More -> Stop All (incl. Dependencies)`), per-project **Customize Dependencies** persistence preserved across `Re-detect`, and Compose-less local port probing with 1-click jump to Onboarding Readiness.

### First-Deploy Compose Customizer, Per-Environment Compose Options & Pre-Migration SQL Backups

- Added **First-Deploy Dependencies & Versions Customizer** (`backend/app/compose_dependencies.py`, `GET /api/v1/projects/{id}/compose-manifest-services`, `POST /api/v1/projects/{id}/starter-compose-preview`, `ProjectReadinessPanel.vue`), letting users select auto-detected or catalog dependencies, toggle **Run in Compose** (persistent volume + healthcheck) vs **External / Cloud Service** (`env_bundle` URL only), pick image tags or `@sha256` digests, and preview `compose_guard`-validated `docker-compose.yml` & `.env.example` templates.
- Added **Per-Environment `compose_options`** (`Alembic 0022`, `selected_services`, `compose_profiles`, `image_overrides` with `PROTECTED` `@sha256` enforcement & in-transaction TOCTOU re-validation, locked into `environment_config_sha256` & `authorization_snapshot_sha256`) with minimal `.aof-override.yml` rendering and OpenSSH `stdin`-piped `finally` cleanup (`Deployments.vue`).
- Hardened first-deploy & update CD execution (`backend/app/adapters/deploy/__init__.py`): automatically boots and health-polls Compose infrastructure services (45s bounded) before `pre_deploy_migration`, and executes real container-internal `pg_dump` / `mysqldump` (`mariadb-dump`) pre-migration `.sql` backups without host CLI `argv` password exposure (`initial-empty-skip` on brand-new deployments).

### Global Root-Cause Troubleshooting Dialog, Redacted AI Error Diagnosis & Authoritative Entrypoints

- Added a global **Root Cause & Troubleshooting Guide** dialog (`ErrorTroubleshootDialog.vue`, `errorGuidance.ts`, `troubleshoot.ts`) with optional **AI Root-Cause Diagnosis** (`GET /api/v1/diagnostics/model-readiness`, `POST /api/v1/diagnostics/explain-error`): local-model direct execution, cloud-model redacted payload preview + explicit `allow_cloud_send` confirmation (`409 CLOUD_CONFIRMATION_REQUIRED`), `RESTRICTED` egress enforcement (`403 EGRESS_DENIED`), and `<HOST_PATH>` + secret masking.
- Reconciled authoritative Python entrypoints and ports against `Dockerfile` (`ENTRYPOINT`/`CMD`) and `docker-compose*.yml` (`command`) to eliminate legacy sibling `backend-2` false detections, decluttered the Local Dev Workspace toolbar into a `More` menu, and automatically cleared stale crash banners once service configuration is updated.
- Updated workspace packages and Windows installers to `1.9.5`.

---

## 1.9.4

### Python Factory / Module Launch, Conda-Prefix `.venv`, Crash Diagnostics & Health Probe UX

- Added **Uvicorn `--factory`** and **`python -m <pkg>`** support end-to-end across static discovery (`hostd/aof_hostd/project_discovery.py`), launch validation (`backend/app/domains/local_workspace/__init__.py` & `hostd/aof_hostd/process.py`), and the Local Dev Workbench configuration UI (`LocalDevWorkspacePanel.vue`):
  - Automatically detects zero-argument FastAPI application factories (e.g., `def create_app() -> FastAPI:`) and relative package imports (`from .context import ...`) as `python -m uvicorn <pkg>.app:create_app --factory` from the project root, extracts sibling `__main__.py` `argparse --port` defaults, and supports project-local `python -m <pkg>` services (rejecting non-local stdlib modules).
  - Defaults FastAPI health probes to `TCP` when no `/health` route is defined in the entrypoint, avoiding false `404` unhealthy alerts out of the box.
- Added Windows **Conda-in-prefix `.venv`** support (recognizing root `.venv\python.exe` with `conda-meta/` alongside standard `.venv\Scripts\python.exe`, and configuring `CONDA_PREFIX` and `Library\bin` `PATH`).
- Fixed `HostAgent._recover()` (`hostd/aof_hostd/agent.py`) to flush buffered crash logs and report `PROCESS_EXITED_NONZERO` when a process exits with a non-zero status between poll ticks, preventing silent `EXITED` states without error banners.
- Clarified running-but-unhealthy service status labels (`Health Check Failing` / `Health Check Failed` and `健康检查异常` / `健康检查未通过`) and added an inline warning hint on running unhealthy service cards explaining the active probe target and how to adjust it or switch to `TCP`.

### Smart Local Workspace, Host Binding & UI Stability

- Added end-to-end **Host Binding (`--host`)** support (`127.0.0.1`, Tailscale `100.64.0.0/10`, LAN `0.0.0.0`, custom IP), `--reload`, `extra_args`, and `env_vars` across `aof-hostd`, backend lease overlap checks, and the Local Dev Workbench UI (`LocalDevWorkspacePanel.vue`), plus static `env_matcher.py` dependency matching (with `>= 80%` `AUTO` threshold and launch-script external `.venv` extraction), `Re-detect` with live-service guards, 1-click observed-port recovery, and crash quick-fix suggestions.
- Hardened frontend stability: preserved `Settings.vue` tab state across query changes, resolved `projectContext.ts` sidebar cache races, eliminated all 13 duplicate keys in `i18n.ts`, added structured field-level Pydantic validation error formatting, and unified dark-mode tokens & viewport-safe dialogs.

### Generalized CI/Eval, Snapshot, Knowledge & Product Completeness Hardening

- **CI Generator & Composable Eval Sync:** Dynamically discovers frontend `package.json` directories (npm/pnpm/yarn/bun), installs `pyproject.toml` optional extras & `requirements*.txt`, guards pytest exit code `5` for integration tests, disables `build_image` by default when no `Dockerfile` exists (with `docker build` fallback), syncs composable `DeepEval`/`Promptfoo` engine credentials identically to `dispatch.py`, and surfaces redacted pre-dispatch failure reasons in `RunDetail`.
- **Snapshots, Discovery & CJK Knowledge Encoding:** Removed `src` exclusion and added depth-2 Python entrypoint & single-folder container discovery; structurally whitelisted `.env.*.example`/`.sample`/`.template` and verified non-secret public frontend build env files while keeping all real secrets strictly blocked; added `.aofignore` and offending-path cap diagnostics; prioritized manifests & tests over 64-file truncation; fixed UTF-8 CJK mid-character truncation, UTF-8 BOM, Windows GBK/CP936 decoding, missing-path `404` mapping, and SQLite `immediate_write_transaction` concurrency locking.
- **Desktop CI Stack, Local LLM & MCP:** Added automatic startup `worker_fetch` (`127.0.0.1:18099`) reconciliation on Desktop restart, opt-in **Trusted CD Agent (`--profile cd`)** toggle & live `trusted-cd-1` status in `CiEngineDialog`, explicit Desktop `git_mirrors_dir`/`git_ca_bundles_dir`, local LLM `is_local` egress bypass + `POST /api/v1/settings/models/test` probe + Docker eval loopback rewrite (`host.docker.internal`), and MCP `get_host_command` + `list_source_snapshots` (18 scoped tools total) with 60s cold-wake timeout.
- **Governance & Console Polish:** Enforced published/superseded candidate immutability (`409`), canonical JUnit `TEST` metric validation on `QualityGatePolicy` (`422`), `PASS -> UNKNOWN` comparison tracking, dual-axis split charts in `ComparisonResult`, `QualityGates` human review queue, `EvaluationDetail` bounded case IO drawer, `Knowledge` edit/disable & confirmation UX, and `ProjectContextDrawer` `IO_CONTRACT` template/validation/edit.

### Controlled CD Closure & 3-Layer Generalized Data Persistence & Migration (ADR-0018)

- **CD Reliability & Deadlock Removal:** Preserved redacted `DispatchRejected` reasons, added DooD relative bind-mount detection (`AOF_RELEASE_STAGING_DIR` shared staging), validated `services.*.env_file`, aligned `PROTECTED` `require_digest_locked` checks in readiness and exposed explicit `STANDARD` vs `PROTECTED` selector in `Deployments.vue`, switched `env_bundle` patching to safe key-level `MERGE` + explicit key removal, and added audited `POST /releases/{id}/cancel` (`PENDING_APPROVAL`) and `POST /local-workspace/runtimes/{id}/force-release` (`UNKNOWN`).
- **Layer 1 — State Profile Detection (`state_profile.py` & `ProjectReadiness`):** Structurally detects embedded state (SQLite/Chroma/FAISS/LanceDB/DuckDB), external RDBMS/cache services, schema migration tools (Alembic/Prisma/Django/Drizzle/Knex), heavy local model assets, and Compose volume coverage, explicitly distinguishing same-engine persistence from cross-engine upgrades (zero auto SQL dialect conversion).
- **Layer 2 — Environment Persistence Policy & Fail-Closed Pre-Deploy Migration:** Added `DeploymentEnvironment.persistence_policy_json` and `Release.migration_command_sha256` / `migration_result_json` (Alembic `0021`), locked into `authorization_snapshot_sha256`. Enforces strict `shell=False` `argv` commands (blocking `sh -c`/`&&`/`;`/`|`, with an in-app popover recommending `scripts/migrate.py` for multi-step migrations), optional atomic pre-migration backup (WAL-safe `sqlite3.backup()` / volume archive / DB dump) before traffic cutover, and forward-compatibility confirmation on rollback across differing migration digests.
- **Layer 3 — Decoupled One-Time Data Bootstrap (`DataBootstrapJob`):** Separated operational seed import from `SourceSnapshot` and untrusted CI, adding `aof-hostd` `DATA_PACKAGE` (WAL-safe SQLite backup & jailed PAX `.tar.gz`), environment mutex locking, `IF_EMPTY` safe default (`409 TARGET_NOT_EMPTY`), and human-admin-only `BACKUP_AND_REPLACE` with environment-name confirmation, verified atomic backup, and ephemeral staging cleanup.
- Updated workspace packages and Windows installers to `1.9.4`.

---

## 1.9.3

### Smart Frontend/Backend Port Discovery & Unified Bilingual Error UX

- Added multi-source, zero-execution static port discovery (`hostd/aof_hostd/port_inference.py` & `project_discovery.py`):
  - Backfills unspecified Python/Node backend ports using detected frontend proxy targets (`vite.config.*`, `vue.config.*`, `nuxt.config.*`, `next.config.*`, `package.json` `"proxy"`, and `.env.example` API URL hints) when a project has a single unspecified backend, eliminating false `8000` fallbacks.
  - Parses explicit backend ports from Python `uvicorn.run` / Flask `app.run`, module-level constants, and `os.getenv` / `os.environ.get` defaults, as well as Node `process.env.PORT` / `.listen(...)` entrypoints.
  - Fixed `vite.config.*` brace-balanced `server.port` extraction when `proxy: { ... }` appears before `port:`, and added fallback port hints from safe non-secret templates (`.env.example` / `.env.sample` / `.env.template`), `Dockerfile` `EXPOSE`, and non-infrastructure `docker-compose*.yml` services while strictly never reading `.env`.
- Unified bilingual (`zh-CN` / `en-US`) error presentation across the console (`frontend/src/errorFormat.ts`, `Failure.vue`, `LocalDevWorkspacePanel.vue`, `EvaluationDetail.vue`):
  - Displays clear, natural localized error titles and actionable details in the active language without cluttering headlines with raw `SCREAMING_SNAKE_CASE` error codes or leaking untranslated English boilerplate / Python tracebacks into Chinese UI; error codes and correlation IDs are shown cleanly in a muted footer.
- Improved **External Shared Virtualenv (`external_venv`)** launch profile UX:
  - Replaced misleading example path placeholder with a generic bilingual placeholder, added explicit client-side form validation before submit, and returned specific actionable backend validation details for empty/invalid `external_venv`, Conda, and Uvicorn launch profiles.
- Updated workspace packages and Windows installers to `1.9.3`.

---

## 1.9.2

### Cross-Environment Local Dev Runtime Reliability

- Fixed Windows/Linux/macOS package manager resolution in `aof-hostd` (`pnpm` / `yarn` / `npm`) to prefer real globally installed package manager binaries and CLIs across `PATH` shim directories (e.g., custom `npm` global prefixes, `NPM_CONFIG_PREFIX`, `PNPM_HOME`, `%LOCALAPPDATA%\pnpm`, `%APPDATA%\npm`) before falling back to Corepack — preventing `corepack` from hanging on background downloads and causing `PORT_NOT_LISTENING` errors. When Corepack fallback is used, `COREPACK_ENABLE_DOWNLOAD_PROMPT=0` is set automatically.
- Added **External Shared Virtualenv (`external_venv`)** support across backend validation, `aof-hostd`, and the Local Dev Workbench UI (including a one-click Desktop folder picker), allowing projects that share an external `.venv` (e.g., `C:\path\to\shared\.venv` or Poetry virtualenvs) to launch cleanly while strictly rejecting UNC shares, drive roots, traversal, symlinks, and non-Python directories.
- Hardened Windows default Python resolution to skip 0-byte `Microsoft\WindowsApps\python.exe` Store alias stubs and fall back cleanly to real installed Python binaries.
- Expanded Conda environment discovery and launch resolution to read `~/.conda/environments.txt` and standard Anaconda / Miniconda / Miniforge / Mambaforge directories even when Conda is not added to system `PATH`.
- Improved crash diagnostics for short-lived local services: `aof-hostd` now captures non-zero exit codes, flushes buffered crash logs before reporting `EXITED`, surfaces `PROCESS_EXITED_NONZERO` on the service card, and provides a direct **View Logs** button inside the error banner.
- Updated workspace packages and Windows installers to `1.9.2`.

---

## 1.9.1

### Refusal-Aware Evaluation Metric Routing

- Added structural refusal-case detection (`is_expected_refusal_case` / `non_refusal` applicability in `MetricRegistry` `registry-v4`) so explicit refusal cases (`expected_output.refused: true`, `abstain: true`, `abstained: true`, `safety_passed: false`, or `$aof_assertions` refusal predicates) are automatically excluded from `AnswerRelevancy` aggregation while preserving strict dataset-driven applicability on normal cases (zero worker override).
- Prevented protected-gate `ZERO_ASSERTION_SCORE` false failures when a passing refusal case receives a `0.0` `AnswerRelevancy` score, while keeping range validation, binary safety checks, and normal-case zero-score blocking strictly enforced.
- Updated the DeepEval worker runner (`aof_eval_runner.py`) and `DeepEvalProvider` to skip `AnswerRelevancy` on refusal cases (and skip `Faithfulness` on explicitly contextless refusal cases with empty `expected_contexts_json` and no retrieved contexts), saving Judge LLM tokens and preserving RAG refusal-with-context `Faithfulness` checks; fixed composite engine status precedence so legitimately `SKIPPED` DeepEval checks never downgrade another engine's verified `PASS`.

### Baseline Guidance & Quick Re-Baselining UX

- Added clear, comparability-aware guidance on blocked `INCOMPATIBLE_BASELINE` Quality Gate decisions distinguishing **No Baseline Yet (`NO_BASELINE`)**, **Dataset Version Changed (`INCOMPATIBLE`)**, and **Evaluator / Engine Mismatch (`LIMITED`)**, plus a one-click admin **Set This Evaluation as Baseline** action on completed runs (still enforced by backend `validate_baseline_eligibility`).
- Added an inline notice on the Quality Gates page whenever enabled `BASELINE_DELTA` rules exist without a pinned project baseline.

### Packaging & CI Clean-Checkout Hardening

- Declared `bcrypt` explicitly in `backend/pyproject.toml` for encrypted OpenSSH key validation in clean installs and CI environments.
- Updated workspace packages and Windows installers to `1.9.1`.

---

## 1.9.0

### Private & Self-Hosted Git

- Added native support for self-hosted **GitLab**, **Gitea / Forgejo**, and **Generic HTTPS / SSH Git** repositories (including internal corporate servers, Codeup, Coding, Bitbucket, and LAN bare repositories).
- Added workspace-level **Git & Network Settings**: admin-managed internal host / CIDR allowlist, optional custom CA bundle upload for self-signed TLS certificates, dedicated `git_ssh` credentials with pinned `ssh_known_hosts`, and signed GitLab / Gitea webhooks.

### Local Immutable Source Snapshots

- Enabled full CI, AI evaluation, quality gating, deployment, and volume-preserving rollback for **local-only projects without any remote Git server**.
- Added one-click local folder capture via the built-in `aof-hostd` companion (4 MiB chunked transfer) and direct `.tar.gz` / `.zip` archive upload, with automatic exclusion of `.env` files, private keys, and secrets.
- Added an ephemeral, route-restricted snapshot fetch endpoint so CI workers pull immutable source snapshots cleanly while keeping Desktop idle mode at **zero TCP ports**.
- Added the `capture_local_snapshot` MCP tool (16 scoped MCP tools total).

### Unified Open-Source AI Evaluation Engines & Optional Langfuse

- Replaced the legacy custom judge stack with composable open-source evaluation engines behind a unified protocol:
  - **Deterministic (Offline Default)**: zero-LLM assertions with zero external API cost.
  - **DeepEval** (Apache-2.0): RAG and Agent semantic metrics (e.g., `Faithfulness`, `AnswerRelevancy`, `ContextRecall`).
  - **Promptfoo** (MIT): black-box HTTP E2E assertions and AI red-team security testing (`PromptInjectionPassRate`, `PiiLeakagePassRate`, `RedTeamPassRate`).
- Added pinned default engine versions with optional overrides and engine-version-aware comparability (`DIRECT` / `LIMITED` / `INCOMPATIBLE`), while preserving the deterministic 5-state Fail-Closed quality gate (`PASS` / `FAIL` / `WARNING` / `SKIPPED` / `ERROR`) and durable human review workflows.
- Added optional external **Langfuse** observability integration (disabled by default, zero extra containers) supporting evaluation score links and failed-trace import into evaluation datasets.

### Multi-Vendor LLM Profiles & Pricing UX

- Added profile-level and per-request **Thinking / Non-Thinking Mode** (`default` / `enabled` / `disabled`) with protocol/vendor-aware parameter mapping across OpenAI-compatible (DeepSeek/Zhipu/Doubao `thinking`, Qwen `enable_thinking`, OpenAI `reasoning_effort`), Anthropic Messages, Gemini GenerateContent, and DeepEval worker execution.
- Added selectable **USD / CNY** billing currency and optional **Peak / Off-Peak tiered pricing** (including official DeepSeek CNY and USD presets) on model profiles, with unique display-name validation and inline `+ New API Key` vault creation.

### Desktop Packaging & Release Readiness

- Bundled pipeline Jinja templates and evaluation Playbooks directly into the frozen Windows desktop sidecar so generated pipelines and Playbooks work out of the box outside the source repository.
- Upgraded the Windows NSIS `.exe` installer to perform single-window silent in-place upgrades (`/S /UPDATE` with user data, shortcuts, and remembered install directory preserved across reinstalls and upgrades).
- Updated all workspace packages, desktop installers, and documentation to `1.9.0`, and added the Apache-2.0 `NOTICE` attribution file.

---

## 1.8.0

### Zero-Port Windows Desktop App (Tauri 2)

- Launched the native Windows Desktop App over Windows Named Pipe IPC (0 listening TCP ports by default) while keeping Browser / Docker Compose mode unchanged.
- Added system tray integration (`--background` silent startup, close-to-tray, single-instance foreground wake, Launch-at-Login toggle) and Win32 Job Object process cleanup guaranteeing zero orphan sidecar processes.
- Added built-in zero-port `aof-hostd` auto-pairing, native OS folder picker with automatic root registration, opt-in passwordless desktop login and local password management, and one-click atomic MCP config installation for Antigravity, Cursor, and Claude Desktop (including silent background auto-wake via `--pipe auto`).
- Added a self-contained **CI Engine** dialog with guided Docker Desktop preflight and one-click start/stop + automatic Jenkins configuration.
- Added an interactive 5-chapter **User Guide** and live Quick-Start Checklist directly in the console.
- Packaged Simplified Chinese and English Windows installers (**NSIS** `.exe` and **MSI** `.msi`) with zero target-PC Python dependency.

*(Linux and macOS desktop installer packaging remain deferred.)*

---

## 1.7.0

### Built-In MCP Server & CI/CD Onboarding Readiness

- Added a built-in **Model Context Protocol (MCP)** server (Streamable HTTP `/mcp` + stdio bridge `python -m app.mcp`) with revocable workspace-scoped API tokens (`aof_tok_`, strictly rejected on REST endpoints), scoped tools, and read-only `aof://` resources.
- Added **Project Readiness** checks grouping onboarding gaps into agent-automatable files, confirmation items, and secret-vault configuration items.

### Hardened Guarded Auto-Remediation & Linux Local Workspace

- Added Linux / WSL2 support for `aof-hostd` and bounded, redacted local runtime log viewing (up to 500 lines / 256 KiB per instance with a "View Logs" drawer).
- Hardened opt-in auto-remediation with configurable allowed source roots, a strict unified Git diff size/file contract with redacted rejection diagnostics, a durable single-attempt ledger preventing repair loops, and an opt-in sandboxed external coding agent adapter (disabled by default).
- Added human-admin **Environment Decommissioning** to safely retire active deployment environments and unblock controlled project deletion while preserving historical release records.

---

## 1.6.0

### External Knowledge Connectors & Evaluation Playbooks

- Added read-only external **Knowledge Connectors** (`LOCAL_FILE`, `HTTP_API`, `MYSQL_VIEW`, `MILVUS_REST`) producing immutable `KnowledgeSnapshot` artifacts with authority tiers (`T1–T5`) and cache invalidation.
- Added versioned **Evaluation Playbooks** (`core-agent-eval`) and a governed **Test Agent** that proposes structured evaluation candidates requiring mandatory human review and approval before freezing into an immutable dataset version.

---

## 1.5.0

### Local Dev Workspace (`aof-hostd`)

- Added Git-optional local projects (`LOCAL_ONLY` with audited Git attachment preserving project identity).
- Added the opt-in local host companion (`aof-hostd`) with human-approved pairing, bounded static project discovery inside authorized folders, confirmed launch profiles (`shell=False`), virtualenv / Conda / `uv` selection, host-scoped port conflict detection and temporary ports, and full process-tree cleanup.
- Added directory ownership conflict checks, controlled two-step permanent project deletion, archived project navigation, and read-only project context projections.

---

## 1.3.0 – 1.4.0

### Statistical Evaluation, Caching, Execution Authority & Diagnostics

- Added bounded parallel case evaluation (`1..16`), multi-trial statistical aggregation (`1..5`), and control-plane evaluation caching.
- Added per-run optional AI evaluation toggles (`run_eval`), offline / `FAST` / `DEEP` failure diagnostics with strict dataset egress enforcement, and experimental guarded auto-remediation proposals.
- Hardened execution authority and release provenance: server-controlled `EvalRun` origin/trust levels, protected-environment guards blocking self-reported evidence and unmanaged repository Jenkinsfiles, byte-exact OCI digest verification, commit-pinned Compose hashes, immutable release authorization snapshots, webhook replay protection, and durable human review queues.

---

## 1.1.0 – 1.2.0

### Multi-Vendor LLM Profiles, Compose/SSH Delivery & Bilingual UI

- Added multi-vendor `ModelProfile` support (`openai_compatible`, `anthropic_messages`, `gemini_generate_content`), stage-scoped credential injection, relative baseline-delta gate rules, `uv` multi-Python CI sandbox caching, and the `examples/grounded-qa-agent` demo.
- Added static `Dockerfile` / `docker-compose.yml` port and ingress detection, configurable `HTTP` / `TCP` health probes, multi-container `REPO_COMPOSE` deployment with static Compose security guards, encrypted `.env` bundles, remote Linux SSH deployment (`REMOTE_SSH_COMPOSE` with pinned `ssh_known_hosts`), signed GitHub / Gitee webhooks, and a bilingual `中文` / `English` console.

---

## 1.0.0

### Initial Release (Developer Edition)

- Local-first Docker Compose stack (`127.0.0.1`), workspace authentication, and AES-GCM encrypted credential storage with streaming log redaction.
- GitHub, Gitee, and local Git projects with static stack detection and versioned Pipeline Blueprints.
- Zero-executor Jenkins controller with isolated untrusted CI/eval agents, resumable SSE logs, and JUnit reporting.
- Immutable SHA-256 versioned evaluation datasets, deterministic 5-state Fail-Closed Quality Gates, audited human waivers, baseline comparison, controlled deployment with mutex locks, and volume-preserving automatic rollback.
- Official `order-support-agent` demo, quickstart scripts, and repository CI.

---

### Planned Future Editions (Not Yet Shipped)

- **Team Edition (`v2.0`, Planned):** PostgreSQL, Redis distributed coordination, S3/MinIO artifact store, multi-user Workspace RBAC with separation of duties, and multi-node execution pools.
- **Enterprise Edition (`v3.0`, Planned):** Federated OIDC/SAML, Vault/KMS signing, ephemeral Kubernetes workers, HA clusters, SIEM export, and Helm/ArgoCD delivery.

See the [architecture overview](docs/architecture/system-design.md), [security boundaries](docs/architecture/security-boundaries.md), [roadmap](docs/product/roadmap.md), and [license audit](docs/product/license-and-naming-audit.md) for further details.
