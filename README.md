<div align="center">

# AgentOpsFlow

**English** · [简体中文](README.zh-CN.md)

[![License](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)
[![Release](https://img.shields.io/badge/Release-v1.9.6-brightgreen.svg)](https://github.com/sjxx-pixel/AgentOps-Flow/releases/latest)
[![Platform](https://img.shields.io/badge/Platform-Windows%20Desktop%20%7C%20Docker-informational.svg)](#quick-start)

**Open-source, local-first all-in-one platform for developing, evaluating, quality-gating, and deploying LLM & Agent apps.**
Available as a zero-port **Windows Desktop App** or via **Docker Compose**.

> **[Download AgentOpsFlow `v1.9.6` for Windows (GitHub Releases)](https://github.com/sjxx-pixel/AgentOps-Flow/releases/latest)**
> Get the NSIS (`AgentOpsFlow_1.9.6_x64-setup.exe`) or MSI installer. Start managing local projects, virtualenvs, ports, and logs immediately — **no Docker required to begin**, with a built-in toggle to launch the isolated Docker CI engine on demand.

</div>

---

## Why AgentOpsFlow?

Traditional CI tells you whether code compiles and HTTP endpoints return `200 OK` — **not** whether a prompt tweak, retrieval change, or model switch silently broke retrieval depth, tool arguments, multi-turn memory, or refusal boundaries.

### Real Example: 10/10 Unit Tests Pass, Quality Gate Catches the Regression

In the bundled [`order-support-agent`](examples/order-support-agent/README.md) demo, both branches pass the exact same unit tests. On `regressed-ai`, retrieval depth drops from top-3 to top-1, stopword filtering is disabled, and refund-reason normalization is skipped:

| Branch | Traditional Unit Tests (Pytest) | Agent Evaluation (19 Cases, 9 Critical) | Key Observed Metrics | Quality Gate & Pipeline Result |
| --- | --- | --- | --- | --- |
| `main` (healthy Agent) | **10/10 passed** | **19/19 passed** (0 critical failed) | `TaskCompletionRate = 1.000000`<br>`CriticalCasePassRate = 1.000000`<br>`Recall@3 = 1.000000` · `MultiTurnConsistency = 1.000000` | **`PASS`** → **`SUCCEEDED`** |
| `regressed-ai` (regressed Agent) | **10/10 passed** *(CI stays green)* | **14/19 passed** (**5/9 critical failed**) | `TaskCompletionRate = 0.736842`<br>`CriticalCasePassRate = 0.444444`<br>`Recall@3 = 0.772727` · `MultiTurnConsistency = 0.666667`<br>`ToolArgumentAccuracy = 0.875000` | **`FAIL`** → **`GATE_BLOCKED`** *(blocks downstream release)* |

*(A second bundled example, [`grounded-qa-agent`](examples/grounded-qa-agent/README.md), shows the same pattern for keyword overfitting: 10/10 unit tests pass while paraphrase and entity-substitution probes fail 2/4.)*

### Design Principles

- **Offline & Zero-API Ready:** Core CI, versioned datasets, deterministic evaluation, 5-state quality gates, version comparison, rollback, and offline failure diagnosis run locally with **no GPU and no paid LLM API**.
- **Private Code Stays Private:** Run full CI/CD and evaluation directly from **local folder snapshots** or self-hosted internal Git servers — never upload private repositories to public hosting.
- **Deterministic, Fail-Closed Quality Gates:** Release decisions never rely on free-form LLM output. Missing reports, crashed evaluators, schema/version drift, or blocked egress fail closed as `ERROR`.
- **Isolated Execution:** The Control Plane manages configuration, encrypted secrets, audit trails, and gate verdicts; builds, tests, evaluations, and deployments execute inside isolated workers.

---

## Core Features

| Area | What You Get |
| --- | --- |
| **1. Local Dev Workspace** | Auto-discover local Python and Node.js projects (reconciling authoritative entrypoints & ports against `Dockerfile` / `docker-compose`), match virtual environments (`venv` / Conda / `uv` / launch-script `.venv`), **auto-recognize & pre-start 50+ Docker middleware dependency containers** on `Start` (excluding `build:` apps/gateways, skipping externally satisfied ports, and auto-bridging `127.0.0.1` loopback ports for portless Compose services), bind services to `127.0.0.1` / Tailscale / LAN, and inspect redacted runtime logs with unified root-cause troubleshooting & optional AI diagnosis. |
| **2. Private Git & Local Source Snapshots** | Connect public or private **GitHub**, **Gitee**, self-hosted **GitLab**, **Gitea / Forgejo**, or **Generic HTTPS / SSH Git** (Codeup, Coding, Bitbucket, LAN bare repos) with admin-managed internal host allowlists, custom CA certificates, SSH keys, and webhooks — or capture **1-click local folder snapshots** (via the built-in local companion or `.tar.gz`/`.zip` upload, auto-excluding `.env` and keys) to run full CI/CD with **no Git server at all**. |
| **3. Unified Open-Source AI Evaluation** | Combine built-in zero-LLM **Deterministic** assertions & flexible agent trajectory metrics (`ToolSelectionAccuracy`, `ToolArgumentAccuracy`, `TrajectoryEfficiency`, `ToolRecoveryRate`) with **DeepEval** (evidence-anchored `BinaryRubricPassRate`, `AuthoritativeSemanticCorrectness`, `MultiTurnConsistency`, RAG metrics, plus local Ollama / OpenAI-compatible Judge support) and **Promptfoo** (out-of-the-box black-box HTTP E2E and AI red-team security suites for prompt injection, PII leakage, and jailbreaks). Supports stateful multi-turn SUT loops, **native W3C SSE (`text/event-stream`) streaming SUT adaptation** (OpenAI, Anthropic, and custom event/path mappings with real `ttft_ms` & token/cost/latency gating), pinned versions with `X.Y.Z` overrides, and version-aware baseline comparability. |
| **4. Deterministic 5-State Quality Gate & Comparison** | Enforce `PASS` / `FAIL` / `WARNING` / `SKIPPED` / `ERROR` gates combining unit tests, AI metrics, and baseline-delta rules. Fail-Closed on missing reports or engine drift, compare any two runs side-by-side, record audited human waivers, and troubleshoot failures with offline guidance or optional local-first / redacted-preview cloud AI root-cause diagnosis. |
| **5. Controlled Deployment, Data Persistence & Rollback** | Generate starter `docker-compose.yml` & `.env.example` manifests with the **First-Deploy Dependencies & Versions Customizer** (`COMPOSE` container vs `EXTERNAL` cloud URL), configure per-environment `compose_options` (service subsets, profiles, and image tag / `PROTECTED` `@sha256` overrides), deploy locally or over verified SSH, boot & health-poll infra containers before fail-closed pre-deploy schema migrations (with WAL-safe SQLite, volume archive, or container-internal `pg_dump` / `mysqldump` backups), seed data via `DataBootstrapJob`, and roll back while preserving persistent volumes. |
| **6. Optional Ecosystem Integrations** | Pull read-only context from **Local Files** (UTF-8 CJK & GBK/BOM safe), **HTTP APIs**, **MySQL**, and **Milvus** into methodology **Evaluation Playbooks** for human-reviewed test generation; test local/cloud LLM connections directly in Settings; connect an optional external **Langfuse** instance for trace links and failed-trace import (zero extra default containers); and connect coding agents (**Cursor**, **Claude Code**, **Codex**, **Antigravity**) via the built-in **MCP Server** (18 scoped tools, revocable tokens). |

---

## Screenshots

### Workspace Overview & Local Dev Services
Monitor platform health, active projects, recent pipeline runs, and locally managed development services in one place.

![Workspace Overview and Local Dev Services](docs/assets/screenshots/en-01-dashboard.png)

### Pipeline Designer — Composable Evaluation Engines
Configure traditional CI stages alongside composable **Deterministic**, **DeepEval**, and **Promptfoo** evaluation engines with pinned or custom versions.

![Pipeline Designer with Composable Evaluation Engines](docs/assets/screenshots/en-02-pipeline-engines.png)

### Pipeline Run & Quality Gate Verdict
Inspect rule-by-rule `PASS` / `FAIL` / `ERROR` gate verdicts on a pipeline run — 10/10 unit tests pass while the deterministic AI Quality Gate blocks the regressed version.

![Pipeline Run & Quality Gate Verdict — 10/10 unit tests pass while the deterministic AI Quality Gate blocks the regressed version](docs/assets/screenshots/en-03-gate-comparison.png)

### Settings — Self-Hosted Git Allowlist, Optional Langfuse & MCP
Manage internal Git allowlists, custom CA certificates, optional external Langfuse observability, and 1-click MCP integration for coding agents.

![Settings for Self-Hosted Git, Optional Langfuse, and MCP](docs/assets/screenshots/en-04-settings-integrations.png)

---

## Quick Start

Choose the setup that fits your workflow best:

### Option A: Windows Desktop App (Zero-Port Installer)

Best for individual Windows developers who want an instant local workspace without configuring containers first.

1. **Download the Installer:** Grab `AgentOpsFlow_1.9.6_x64-setup.exe` (NSIS, recommended) or `AgentOpsFlow_1.9.6_x64_en-US.msi` from **[GitHub Releases (`v1.9.6`)](https://github.com/sjxx-pixel/AgentOps-Flow/releases/latest)**.
2. **Install & Launch:** Run the installer and open **AgentOpsFlow**. The app communicates over a private local pipe (**zero TCP ports exposed**) and stays accessible from the Windows system tray.
3. **Authorize a Local Folder:** Open **Settings → Local Hosts** (or click **Discover Local Projects** on the Dashboard), use the native folder picker to authorize your workspace folder, and start/stop local Python or Node.js services with automatic port-conflict checks and optional Docker dependency container auto-start.
4. **Run CI & AI Evaluation On Demand:** When you are ready to run isolated CI/Eval pipelines or 1-click local snapshot runs, click **Start CI Engine** in the top bar (uses Docker Desktop on demand; no source repo clone required).

### Option B: Docker Compose (Self-Hosted / Linux / Windows)

Best for headless Linux hosts, WSL2, or teams self-hosting the full web console and Jenkins execution stack.

**Prerequisites:** Docker & Docker Compose v2, Git, and Python 3.12+ (for initializing the local demo repository). No GPU or paid LLM key is required.

```bash
git clone https://github.com/sjxx-pixel/AgentOps-Flow.git
cd AgentOps-Flow
```

- **Windows (PowerShell):**
  ```powershell
  .\scripts\quickstart.ps1
  ```
- **Linux / macOS (Bash — preview script):**
  ```bash
  bash ./scripts/quickstart.sh
  ```
- **Manual Compose Start:** Copy `.env.example` to `.env`, set `JENKINS_ADMIN_PASSWORD` and `BOOTSTRAP_ADMIN_PASSWORD`, run `python scripts/init_demo_repo.py`, and run:
  ```bash
  docker compose up -d
  ```
- **Optional — Enable Controlled Deployment & Rollback Worker (`--profile cd`):**
  ```bash
  docker compose --profile cd up -d
  ```
- **Windows Launcher Shortcut:** After `.env` is created, double-click `launch_platform.bat` to start the full Compose stack (including `--profile cd`), auto-launch a paired local `aof-hostd` companion if configured, and open the browser automatically.

| Service | Local URL | Default Credentials |
| --- | --- | --- |
| **Web Console** | <http://127.0.0.1:15173> | `BOOTSTRAP_ADMIN_SUBJECT` (`admin`) + `BOOTSTRAP_ADMIN_PASSWORD` in `.env` |
| **API / OpenAPI** | <http://127.0.0.1:18000/docs> | Same workspace login |
| **Jenkins Controller** | <http://127.0.0.1:18080> | `JENKINS_ADMIN_USER` (`aof_jenkins_admin`) + `JENKINS_ADMIN_PASSWORD` in `.env` |

> **Network Mirror Note:** `docker-compose.yml` defaults worker PyPI mirrors (`PIP_INDEX_URL`, `UV_DEFAULT_INDEX`) to a China mirror for faster downloads inside mainland China. Outside mainland China, override them in `.env` (for example, `https://pypi.org/simple`).

### Try the Built-In Demo (`main` vs. `regressed-ai`)

1. **Connect Jenkins:** In Docker Compose mode, open Jenkins (`http://127.0.0.1:18080`), create an API Token, and save it under AgentOpsFlow **Settings** (`jenkins` credential `aof_jenkins_admin:<token>`, URL `http://jenkins-controller:8080`). *(The Desktop App's **Start CI Engine** configures Jenkins automatically.)*
2. **Register the Demo Project:** Create a **Local Git** project pointing to `/mnt/demo-repos/order-support-agent` (default branch `main`), then run **Test Connection** and **Detect Stack**.
3. **Import the Dataset:** Under **Datasets**, create a dataset with external LLM access disabled (`allow_external_llm = false`) and import [`dataset_v1.jsonl`](examples/order-support-agent/eval/dataset_v1.jsonl) (19 cases, 9 critical).
4. **Save Pipeline & Quality Gate:** Bind that dataset version in **Pipeline**, save the blueprint, and enable a **Quality Gate** policy requiring `TEST failed <= 0` and `EVAL CriticalCasePassRate >= 1`.
5. **Run Both Branches:** Run `main` (`PASS` / `SUCCEEDED`), then run `regressed-ai` (`10/10` unit tests green, `5/9` critical AI cases failed → `FAIL` / `GATE_BLOCKED`).

---

## Architecture at a Glance

AgentOpsFlow strictly separates the **Control Plane** (state, policies, encrypted secrets, audit logs) from the **Execution Plane** (isolated build, evaluation, and optional deployment workers) and the optional **Local Dev Companion** (`aof-hostd`):

```mermaid
flowchart LR
  subgraph CP["Control Plane (Desktop IPC or 127.0.0.1)"]
    UI["Vue 3 Web Console"] --> API["FastAPI Control Plane"]
    API --> DB["SQLite (PostgreSQL-portable)"]
    API --> ART["Artifact & Snapshot Store"]
  end
  subgraph LOCAL["Local Dev Workspace (Optional)"]
    HOSTD["aof-hostd Companion"] -. "Local Services, Ports & Snapshots" .-> API
  end
  subgraph EP["Execution Plane (Isolated Workers)"]
    J["Jenkins Orchestrator"]
    J --> U["Evaluation Worker (CI + Deterministic / DeepEval / Promptfoo)"]
    J --> T["Delivery Worker (--profile cd · Optional Deploy)"]
  end
  API --> J
  U -. "JUnit & Eval Reports" .-> J
  T -. "Local / SSH Compose Deploy & Rollback" .-> TGT["Target Environment"]
```

---

## Release History

### `v1.9.6`
- **Tier 1 & Tier 2 AI Evaluation Completeness:** Added evidence-anchored binary rubrics (`BinaryRubricPassRate` with `strict_mode=True` and Fail-Closed required-criterion clamping to `0.000000`), `AuthoritativeSemanticCorrectness` & `MultiTurnConsistency` DeepEval GEval wiring with local Ollama / OpenAI-compatible Judge support, stateful multi-turn HTTP SUT execution with real token/cost/latency aggregation for `GateEngine` resource gating, out-of-the-box Promptfoo v0.109.0 security/E2E suites (`blackbox_e2e`, `redteam_prompt_injection`, `redteam_pii`, `redteam_jailbreak`), and zero-LLM flexible agent trajectory metrics (`ToolSelectionAccuracy`, `ToolArgumentAccuracy`, `TrajectoryEfficiency`, `ToolRecoveryRate`).
- **Native SSE Streaming SUT Protocol (`sut_protocol` & `sut_sse`):** Added bounded, wall-clock-deadline W3C `text/event-stream` SUT support directly in the evaluation runner and Control Plane across `deterministic`, `deepeval`, and `promptfoo` engines — supporting OpenAI streaming, Anthropic Messages SSE, and custom event/field/session-ID mappings with real `ttft_ms` telemetry and zero external bridge required.
- **Evaluation Console & Worker Hardening:** Added SUT protocol/SSE mapping controls in `Pipeline.vue`, rubric checklists / trajectory summaries / multi-turn transcripts / token-latency-cost cards in `EvaluationDetail.vue`, and layered `uv` worker Docker builds (`deepeval==2.6.5`, `promptfoo@0.109.0`).

### `v1.9.5`
- **4-Layer Local Docker Dependency Recognition & Auto-Start (`aof-hostd`):** Automatically classifies 50+ middleware engines (SQL/poolers, caches, NoSQL/graph, AI vector DBs & local LLM servers, search/TSDB, message brokers/Temporal, object storage/emulators, IAM/Vault, OTLP/Jaeger, headless browser/document sidecars) while excluding `build:` app/gateway/migration containers, reconciles external containers & native host services across ports without collisions, auto-bridges `127.0.0.1` loopback ports for portless Compose infra services, pre-starts selected dependencies when clicking service `Start`, and persists custom selections per project (`Alembic 0023`).
- **First-Deploy Compose Customizer, Per-Environment Overrides & Real SQL Backups:** Added interactive first-deploy Compose dependency & version generation (`COMPOSE` vs `EXTERNAL` URL) in Onboarding Readiness, per-environment `compose_options` (`selected_services`, `compose_profiles`, `image_overrides` with `PROTECTED` `@sha256` lock, `Alembic 0022`), first-deploy infra health bootstrap before migrations, and real container-internal `pg_dump` / `mysqldump` pre-migration backups.
- **Global Root-Cause Troubleshooting, AI Error Diagnosis & Authoritative Entrypoints:** Added unified troubleshooting popup with optional local-first / redacted-preview cloud AI root-cause diagnosis, `Dockerfile`/`docker-compose` authoritative Python entrypoint reconciliation, and automatic stale crash banner clearing.

### `v1.9.4`
- **Smart Local Workspace & Network Host Binding (`aof-hostd`):** Added end-to-end `--host` binding (`127.0.0.1`, Tailscale, LAN `0.0.0.0`, custom IP), `--reload`, custom args/env, Uvicorn `--factory` & `python -m <pkg>` launch, Windows Conda-in-prefix `.venv`, strict dependency-scored `env_matcher` (with launch-script external `.venv` detection), 1-click observed-port fix, crash quick-fix diagnostics, and operator audited `UNKNOWN` runtime force-release.
- **Generalized CI/Eval, Snapshot, Knowledge & Desktop CI Engine Hardening:** Fixed generated Jenkinsfiles for dynamic frontend dirs, Python extras/`requirements*.txt`, integration-test exit-5 handling, and no-Dockerfile `build_image` guards; synced composable DeepEval/Promptfoo credentials and surfaced redacted dispatch failure reasons; added `.aofignore`, safe public frontend build env & `.env.*.example` whitelisting, CJK/GBK/BOM knowledge decoding, SQLite `immediate_write_transaction` concurrency fix, Desktop startup `worker_fetch` reconciliation, opt-in Trusted CD (`--profile cd`) toggle, local LLM connection test + egress bypass + Docker loopback rewrite, MCP `get_host_command` & `list_source_snapshots` (18 tools), structured Pydantic field errors, split Comparison charts, Gate Human Review queue, and Knowledge edit/disable UX.
- **3-Layer Generalized CD Data Persistence & Migration (ADR-0018):** Added Layer 1 state-profile & volume-coverage readiness checks (embedded SQLite/Chroma/FAISS, external DBs, migration tools, heavy assets, cross-engine advisory), Layer 2 fail-closed pre-deploy schema migration (`shell=False` argv locked in `authorization_snapshot_sha256` with `scripts/migrate.py` guidance, optional WAL-safe atomic backup, and rollback schema-compatibility confirmation), Layer 3 decoupled one-time Data Bootstrap (`IF_EMPTY` default + human-admin `BACKUP_AND_REPLACE` + `hostd` WAL-safe packaging), key-level `env_bundle` merge/remove, and `PENDING_APPROVAL` release cancel/reject.

### `v1.9.3`
- **Multi-Source Frontend/Backend Port Discovery (`aof-hostd`):** Backfills unspecified backend ports from frontend proxy targets (`vite.config.*`, `vue.config.*`, `nuxt.config.*`, `next.config.*`, `package.json` `"proxy"`), Python `os.getenv`/Flask/Uvicorn defaults, Node `listen`/env defaults, safe `.env.example` templates, `Dockerfile` `EXPOSE`, and non-infra `docker-compose*.yml` services (strictly zero code execution and never reads `.env`).
- **Unified Bilingual Error UX & External Venv Validation:** Standardized readable Chinese/English error titles, actionable details, and subtle code/correlation footers across the console, replaced hardcoded external virtualenv placeholders with generic bilingual prompts, and added upfront form validation + specific backend validation details.

### `v1.9.2`
- **Cross-Environment Local Dev Runtime Fixes (`aof-hostd`):** Fixed `pnpm`/`yarn`/`npm` lookup to prefer real globally installed CLIs across custom prefixes and `PNPM_HOME` over Corepack (eliminating `PORT_NOT_LISTENING` hangs), added **External Shared Virtualenv (`external_venv`)** with 1-click Desktop folder browsing, skipped Windows Store `WindowsApps\python.exe` stubs, added `~/.conda/environments.txt` Conda discovery without PATH, and surfaced `PROCESS_EXITED_NONZERO` crash alerts with guaranteed pre-exit log flushing.

### `v1.9.1`
- **Refusal-Aware Evaluation Metric Routing (`registry-v4`):** Automatically excludes explicit refusal cases from `AnswerRelevancy` (and contextless refusal cases from `Faithfulness`) in both the Control Plane registry and DeepEval worker, preventing false `ZERO_ASSERTION_SCORE` failures on compliant refusals while saving Judge LLM tokens.
- **Baseline Guidance & Quick Re-Baselining UX:** Distinguishes `NO_BASELINE`, `INCOMPATIBLE`, and `LIMITED` baseline gate blocks with clear explanations, adds a one-click admin **Set This Evaluation as Baseline** action on run details, and shows a first-run baseline hint when loading `BASELINE_DELTA` rules without a baseline.

### `v1.9.0`
- **Private & Self-Hosted Git:** Added native support for self-hosted **GitLab**, **Gitea / Forgejo**, and **Generic HTTPS / SSH Git** (Codeup, Coding, Bitbucket, LAN bare repositories) with workspace internal host/CIDR allowlists, custom CA certificate bundles, dedicated `git_ssh` key credentials, and GitLab/Gitea webhooks.
- **Local Immutable Source Snapshots:** Added 1-click local folder snapshot capture (via `aof-hostd`) and `.tar.gz`/`.zip` archive upload — automatically excluding `.env` files, private keys, and build caches — enabling full CI, AI evaluation, quality gates, and deployment without uploading code to GitHub or Gitee.
- **Unified Open-Source Evaluation Engines:** Composable **Deterministic** (zero-LLM offline default), **DeepEval** (RAG/Agent semantic metrics), and **Promptfoo** (black-box HTTP E2E & AI red-team security suites) engines with worker-pinned defaults, optional `X.Y.Z` overrides, and version-aware comparability.
- **Optional External Langfuse Integration:** Connect an existing Langfuse instance (disabled by default, zero extra containers) to display evaluation trace links and import failed production traces into human-reviewed draft test cases.

### `v1.8.0`
- **Zero-Port Windows Desktop App:** Packaged a native Tauri 2 Windows installer (NSIS & MSI) with system tray support, built-in local companion (`aof-hostd`), native 1-click folder picker, on-demand Docker CI engine toggle with guided setup, and an interactive in-app User Guide.

### `v1.7.0`
- **Built-In MCP Server for Coding Agents:** Added a workspace-scoped Model Context Protocol server with revocable API tokens, 1-click config generation for Cursor, Claude Code, Codex, and Antigravity, and an interactive project CI/CD readiness checklist.
- **Guarded Auto-Remediation:** Added opt-in, human-approved remediation proposals with strict path/diff boundaries and durable single-attempt tracking.

### `v1.6.0`
- **External Read-Only Knowledge Connectors:** Added read-only **Local Files**, **HTTP API**, **MySQL**, and **Milvus** knowledge sources with immutable versioned snapshots.
- **Methodology-Driven Test Generation Playbooks:** Added structured Evaluation Playbooks and governed test-case drafting with mandatory human review before freezing into datasets.

### `v1.5.0`
- **Local Dev Workspace (`aof-hostd`):** Added a native local host companion for Windows and Linux/WSL2 to auto-discover Python/Node services, select virtualenvs (venv / Conda / `uv`), resolve port conflicts with recommended or temporary ports, stop full process trees cleanly, and stream redacted runtime logs.

### `v1.3.0 – v1.4.0`
- **Scalable Evaluation & Execution Hardening:** Added parallel case execution, multi-trial statistical aggregation (1–5 trials), evaluation result caching, execution-authority verification, durable human review workflows, and enhanced offline/online failure diagnostics.

### `v1.1.0 – v1.2.0`
- **Multi-Vendor LLMs & Controlled Multi-Container Delivery:** Added OpenAI-compatible, Anthropic, and Gemini model profiles, relative baseline-delta gate rules, multi-container Docker Compose and remote Linux SSH deployment, encrypted `.env` bundles, GitHub/Gitee webhooks, and a bilingual English/Chinese console.

### `v1.0.0`
- **Initial Release:** Local-first CI/CD, SHA-256 versioned datasets, deterministic AI evaluation, 5-state Fail-Closed quality gates, version comparison, and volume-preserving rollback.

For complete technical notes, see [`CHANGELOG.md`](CHANGELOG.md).

---

## FAQ

**1. Can I use AgentOpsFlow offline without a GPU or paid LLM API?**
Yes. Core CI, local dev workspace management, versioned datasets, deterministic AI evaluation, 5-state quality gates, version comparison, controlled deployment, rollback, and offline failure diagnosis all run locally with zero GPU and zero external API keys. LLM APIs are only needed if you opt into semantic metrics (such as DeepEval), LLM-assisted test drafting, or online failure diagnosis.

**2. Do I have to push private code to public GitHub or Gitee?**
No. You can keep code 100% local and run full CI/CD, evaluation, and deployment using **1-click Local Source Snapshots** (via the built-in companion or `.tar.gz`/`.zip` upload, with automatic `.env`/key exclusion), or connect a self-hosted private Git server.

**3. How does AgentOpsFlow handle port conflicts when running local services?**
The local companion (`aof-hostd`) inspects active loopback ports before starting a service. If a configured port is already occupied, AgentOpsFlow alerts you and lets you switch to a recommended free port or a temporary port without killing unrelated host processes. Stopping a service terminates its entire process tree cleanly.

**4. Does AgentOpsFlow require Langfuse or extra monitoring containers?**
No. Langfuse integration is completely optional and disabled by default. AgentOpsFlow never adds Langfuse, ClickHouse, or Redis containers to the default local stack; when enabled, it connects over HTTP to your existing external Langfuse server.

**5. Can I connect my company's internal GitLab, Gitea, or private SSH Git server?**
Yes. Under **Settings → Git & Network**, workspace admins can allowlist internal hostnames or CIDR subnets, upload custom internal CA certificates, store dedicated SSH private keys (`git_ssh`) with pinned `known_hosts`, and configure GitLab, Gitea/Forgejo, or Generic HTTPS/SSH Git projects (including Codeup, Coding, Bitbucket, or LAN bare repos).

**6. What is the status of Team (`v2.0`) and Enterprise (`v3.0`) editions?**
`v1.9.6` delivers the open-source **Developer Edition** (single-machine Desktop App or Docker Compose). **Team Edition (`v2.0`)** (PostgreSQL, Redis, S3/MinIO, multi-user RBAC) and **Enterprise Edition (`v3.0`)** (OIDC/SAML, Vault/KMS, Kubernetes ephemeral workers, HA) are **planned on the roadmap** and not yet implemented. See [Deployment Editions](docs/product/deployment-editions.md) for the exact boundaries.

---

## Documentation

- [System Design](docs/architecture/system-design.md) — Control Plane, Execution Plane, and adapter seams
- [Security Boundaries](docs/architecture/security-boundaries.md) — credential encryption, egress controls, redaction, and trust zones
- [Architecture Decisions (ADRs)](docs/decisions/) — key design trade-offs
- [Deployment Editions](docs/product/deployment-editions.md) — Developer Edition scope vs. planned Team & Enterprise tiers
- [User Manual (Simplified Chinese)](docs/product/user-manual.zh-CN.md) — step-by-step operational guide
- [Changelog](CHANGELOG.md) · [Contributing](CONTRIBUTING.md) · [Security Policy](SECURITY.md)

---

## Acknowledgements & License

AgentOpsFlow is licensed under the **[Apache License 2.0](LICENSE)**.

We gratefully acknowledge the open-source projects and standards that AgentOpsFlow integrates with or builds upon:

| Project / Standard | License | Role in AgentOpsFlow |
| --- | --- | --- |
| **[DeepEval](https://github.com/confident-ai/deepeval)** | Apache-2.0 | Optional semantic evaluation engine for RAG & Agent metrics |
| **[Promptfoo](https://github.com/promptfoo/promptfoo)** | MIT | Optional black-box HTTP E2E & AI red-team security evaluation engine |
| **[Langfuse](https://github.com/langfuse/langfuse)** | MIT (core) | Optional external observability integration (trace links & failed-trace import) |
| **[Jenkins](https://www.jenkins.io/)** | MIT | Isolated CI/CD execution orchestrator |
| **[FastAPI](https://fastapi.tiangolo.com/)** | MIT | Control Plane HTTP & SSE API framework |
| **[SQLAlchemy](https://www.sqlalchemy.org/) & [Alembic](https://alembic.sqlalchemy.org/)** | MIT | Portable persistence layer and schema migrations |
| **[Vue 3](https://vuejs.org/) · [Element Plus](https://element-plus.org/) · [Apache ECharts](https://echarts.apache.org/)** | MIT / Apache-2.0 | Web & Desktop console interface and visualizations |
| **[Tauri 2](https://v2.tauri.app/)** | MIT / Apache-2.0 | Native Windows Desktop shell and system tray integration |
| **[Model Context Protocol (MCP)](https://modelcontextprotocol.io/)** | Open Specification | Scoped tool & resource protocol for coding agent integration |

*AgentOpsFlow is an independent open-source project and is not affiliated with, endorsed by, or sponsored by any of the organizations or projects listed above. All product names, logos, and trademarks are the property of their respective owners. See [`NOTICE`](NOTICE) and [`LICENSE`](LICENSE) for full attribution and license terms.*
