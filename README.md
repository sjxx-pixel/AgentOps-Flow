<div align="center">

# AgentOpsFlow

**English** · [简体中文](README.zh-CN.md)

[![License](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)
[![Release](https://img.shields.io/badge/Release-v0.9.2-brightgreen.svg)](https://github.com/sjxx-pixel/AgentOps-Flow/releases/latest)
[![Platform](https://img.shields.io/badge/Platform-Windows%20Desktop%20%7C%20Docker-informational.svg)](#quick-start)

**Local-first AI Agent regression gate, deterministic evaluation, and controlled delivery workbench.**
Runs offline with zero GPU and zero paid LLM APIs — available as a zero-port **Windows Desktop App** or **Docker Compose**.

> **[Download AgentOpsFlow `v0.9.2` for Windows (GitHub Releases)](https://github.com/sjxx-pixel/AgentOps-Flow/releases/latest)**
> Install the cloud-built NSIS (`AgentOpsFlow_0.9.2_x64-setup.exe`) or MSI package (attested with SLSA Build Provenance & `SHA256SUMS.txt`). Manage local services immediately with **zero TCP ports exposed**, and toggle the isolated Docker CI/Eval engine on demand.

</div>

---

## Why AgentOpsFlow?

Traditional CI tells you whether code compiles and HTTP endpoints return `200 OK` — **not** whether a prompt edit, retrieval tweak, or model swap silently broke retrieval depth, tool arguments, multi-turn memory, or refusal boundaries.

### Real Example: 10/10 Unit Tests Pass, Quality Gate Catches the Regression

In the bundled [`order-support-agent`](examples/order-support-agent/README.md) demo (verified on every commit in GitHub Actions), both branches pass the exact same unit tests. On `regressed-ai`, retrieval depth drops from top-3 to top-1, stopword filtering is disabled, and refund-reason normalization is skipped:

| Branch | Traditional Unit Tests (Pytest) | Agent Evaluation (19 Cases, 9 Critical) | Key Observed Metrics | Quality Gate & Pipeline Result |
| --- | --- | --- | --- | --- |
| `main` (healthy Agent) | **10/10 passed** | **19/19 passed** (0 critical failed) | `TaskCompletionRate = 1.000000`<br>`CriticalCasePassRate = 1.000000`<br>`Recall@3 = 1.000000` · `MultiTurnConsistency = 1.000000` | **`PASS`** → **`SUCCEEDED`** |
| `regressed-ai` (regressed Agent) | **10/10 passed** *(CI stays green)* | **14/19 passed** (**5/9 critical failed**) | `TaskCompletionRate = 0.736842`<br>`CriticalCasePassRate = 0.444444`<br>`Recall@3 = 0.772727` · `MultiTurnConsistency = 0.666667`<br>`ToolArgumentAccuracy = 0.875000` | **`FAIL`** → **`GATE_BLOCKED`** *(blocks downstream release)* |

*(A second bundled example, [`grounded-qa-agent`](examples/grounded-qa-agent/README.md), demonstrates the same pattern for keyword overfitting: 10/10 unit tests pass while paraphrase and entity-substitution probes fail 2/4. For a full end-to-end production dogfooding report on an external **2,784-star FastAPI + LangGraph + PostgreSQL/pgvector + Valkey** open-source repository using live LLM tool-calling, DeepEval semantic rubrics, and volume-preserving Compose rollback, see **[Third-Party OSS LangGraph Agent Case Study](docs/case-studies/fastapi-langgraph-agent-dogfooding.md)**.)*

---

## Core Architecture Pillars

AgentOpsFlow focuses on three tightly integrated core guarantees — built for private, offline, and self-hosted workflows:

| Core Pillar | What It Does |
| --- | --- |
| **1. Deterministic & Composable OSS AI Evaluation** | Combine built-in zero-LLM **Deterministic** assertions & flexible agent trajectory metrics (`ToolSelectionAccuracy`, `ToolArgumentAccuracy`, `TrajectoryEfficiency`, `ToolRecoveryRate`) with pinned or `X.Y.Z`-overridable **DeepEval** (evidence-anchored `BinaryRubricPassRate`, `AuthoritativeSemanticCorrectness`, `MultiTurnConsistency`, local Ollama / OpenAI-compatible Judges) and **Promptfoo** (black-box HTTP E2E & red-team security suites). Supports SHA-256 immutable datasets, stateful multi-turn loops, **zero-code HTTP SUT request/response mapping (`sut_http` presets for OpenAI, LangServe, Dify & custom REST APIs)**, and **native W3C SSE (`text/event-stream`) streaming SUT adaptation** with real `ttft_ms`, token, cost, and latency telemetry. |
| **2. 5-State Fail-Closed Quality Gate & Lineage** | Pure, deterministic policy evaluation across `PASS` / `FAIL` / `WARNING` / `SKIPPED` / `ERROR` combining unit tests, AI metrics, and baseline deltas. Missing reports, crashed evaluators, schema/version drift, or egress blocks fail closed as `ERROR`. Preserves full `commit / snapshot ↔ dataset version ↔ eval run ↔ gate verdict ↔ release` lineage with side-by-side run comparison and audited human waivers. |
| **3. Private-First Controlled Delivery & Rollback** | Run full CI/CD from **self-hosted Git** (GitLab, Gitea/Forgejo, Codeup, LAN bare repos with SSRF allowlists, custom CA bundles, and SSH keys) or **zero-Git immutable local source snapshots**. Deploy via `compose_guard`-validated Docker Compose or verified SSH with per-environment `compose_options` (`PROTECTED` `@sha256` locks), fail-closed pre-deploy schema migrations & real backups (SQLite WAL / `pg_dump` / `mysqldump`), and volume-preserving automatic rollback. |

### Optional & Extensible Modules

Enabled only when needed — zero mandatory external databases, queues, or extra containers in the default stack:

- **Local Dev Workspace (`aof-hostd`) & Windows Desktop App:** Auto-discover local Python/Node services, match virtualenvs (`venv`/Conda/`uv`), auto-start 50+ Docker middleware dependencies on demand, resolve port conflicts without killing unrelated processes, and stream redacted runtime logs over a zero-port local Named Pipe.
- **Read-Only Knowledge Connectors & Evaluation Playbooks:** Pull versioned read-only context from Local Files (UTF-8/GBK safe), HTTP APIs, MySQL, and Milvus into structured playbooks for human-reviewed regression test drafting.
- **Scoped MCP Server for Coding Agents:** Workspace-scoped Model Context Protocol server (18 read/trigger tools, revocable `aof_tok_` tokens, zero waiver or production approval authority) with 1-click config generation for Cursor, Claude Code, Codex, and Antigravity.
- **Optional Observability & Diagnostics:** Built-in offline root-cause troubleshooting, optional local-first / redacted-preview cloud AI error diagnosis, and optional pure-HTTP external Langfuse trace linking & failed-trace import.

---

## Engineering Highlights & 3-Minute Architecture Tour

For engineers and reviewers evaluating the codebase directly, see **[Architecture & Trade-Offs Tour](docs/architecture/architecture-tour.md)**, **[Third-Party OSS LangGraph Agent Case Study](docs/case-studies/fastapi-langgraph-agent-dogfooding.md)**, and the **[18 ADRs](docs/decisions/)**:

- **AST-Enforced Modular Monolith:** [`test_domain_boundaries.py`](backend/tests/test_domain_boundaries.py) enforces strictly acyclic domain imports, zero private cross-domain calls, and single aggregate write ownership—without Redis or Celery.
- **Zero Complexity Exemptions:** Ruff enforces `C901 <= 15` across 100% of `backend/app/` and `backend/tests/` with **zero per-file waivers**.
- **Proactive Simplification (`ADR-0017`):** Retired bespoke self-built LLM judge/calibration tables (`Alembic 0019`) in favor of composable OSS engines and strict Control/Execution Plane isolation.
- **Live Public CI Proof ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)):** Runs full SQLite backend & Ruff checks, **live PostgreSQL 16** Alembic upgrade/downgrade/metadata parity drills, the `order-support-agent` regression demo, live loopback **W3C SSE SUT + GateEngine** contract checks, and frontend TypeScript/Vitest/Vite verification on every push.

---

## Screenshots

### Workspace Overview & Local Dev Services
![Workspace Overview and Local Dev Services](docs/assets/screenshots/en-01-dashboard.png)

### Pipeline Designer — Composable Evaluation Engines
![Pipeline Designer with Composable Evaluation Engines](docs/assets/screenshots/en-02-pipeline-engines.png)

### Pipeline Run & Quality Gate Verdict
![Pipeline Run & Quality Gate Verdict — 10/10 unit tests pass while the deterministic AI Quality Gate blocks the regressed version](docs/assets/screenshots/en-03-gate-comparison.png)

### Settings — Self-Hosted Git Allowlist, Optional Langfuse & MCP
![Settings for Self-Hosted Git, Optional Langfuse, and MCP](docs/assets/screenshots/en-04-settings-integrations.png)

---

## Quick Start

### Option A: Windows Desktop App (Zero-Port Installer)

1. **Download:** Grab `AgentOpsFlow_0.9.2_x64-setup.exe` (NSIS, recommended) or `AgentOpsFlow_0.9.2_x64_en-US.msi` alongside `SHA256SUMS.txt` from **[GitHub Releases (`v0.9.2`)](https://github.com/sjxx-pixel/AgentOps-Flow/releases/latest)**.
2. **Verify Build Provenance & Checksum (Optional):** Every Windows installer is built on an ephemeral GitHub-hosted runner from a tag on the protected `main` branch (bundling the Tauri shell + unified `aof-sidecar` for `backend`, `aof-hostd`, and `mcp`) and signed with GitHub SLSA Build Provenance:
   ```powershell
   gh attestation verify AgentOpsFlow_0.9.2_x64-setup.exe -R sjxx-pixel/AgentOps-Flow
   ```
   *(Note: SLSA build provenance cryptographically proves clean GitHub Actions origin from an exact commit, but it is **not** an Authenticode code-signing certificate — Windows SmartScreen will still display an "Unknown Publisher" prompt until Authenticode signing via SignPath or Azure Trusted Signing is attached.)*
3. **Launch:** Open **AgentOpsFlow** (communicates over a private owner-only Named Pipe with **zero TCP ports exposed**).
4. **Discover Local Projects:** Authorize a workspace folder under **Settings → Local Hosts** to manage local services, virtualenvs, ports, and logs immediately.
5. **Toggle CI Engine On Demand:** Click **Start CI Engine** in the top bar whenever you want isolated Docker CI, AI evaluation, or 1-click local snapshot pipelines.

### Option B: Docker Compose (Self-Hosted / Linux / Windows)

**Prerequisites:** Docker & Docker Compose v2, Git, Python 3.12+ (for initializing the local demo repo). No GPU or paid LLM key required.

```bash
git clone https://github.com/sjxx-pixel/AgentOps-Flow.git
cd AgentOps-Flow
```

- **Windows (PowerShell):** `.\scripts\quickstart.ps1`
- **Linux / macOS (Bash — preview):** `bash ./scripts/quickstart.sh`
- **Manual Compose:** Copy `.env.example` to `.env`, set `JENKINS_ADMIN_PASSWORD` and `BOOTSTRAP_ADMIN_PASSWORD`, run `python scripts/init_demo_repo.py`, then run `docker compose up -d` (add `--profile cd` to enable controlled deployment/rollback workers).

| Service | Local URL | Default Credentials |
| --- | --- | --- |
| **Web Console** | <http://127.0.0.1:15173> | `BOOTSTRAP_ADMIN_SUBJECT` (`admin`) + `BOOTSTRAP_ADMIN_PASSWORD` in `.env` |
| **API / OpenAPI** | <http://127.0.0.1:18000/docs> | Same workspace login |
| **Jenkins Controller** | <http://127.0.0.1:18080> | `JENKINS_ADMIN_USER` (`aof_jenkins_admin`) + `JENKINS_ADMIN_PASSWORD` in `.env` |

> **PyPI Mirror Note:** `docker-compose.yml` defaults worker PyPI mirrors (`PIP_INDEX_URL`, `UV_DEFAULT_INDEX`) to a China mirror; outside mainland China, override them in `.env` (e.g. `https://pypi.org/simple`).

### 5-Minute Built-In Demo (`main` vs. `regressed-ai`)

1. **Connect Jenkins:** In Compose mode, create a Jenkins API token (`http://127.0.0.1:18080`) and save it in **Settings** (`aof_jenkins_admin:<token>`, URL `http://jenkins-controller:8080`). *(Desktop mode configures Jenkins automatically.)*
2. **Register Demo Project:** Add a **Local Git** project at `/mnt/demo-repos/order-support-agent` (branch `main`), then run **Test Connection** and **Detect Stack**.
3. **Import Dataset:** Create a dataset with `allow_external_llm = false` and import [`dataset_v1.jsonl`](examples/order-support-agent/eval/dataset_v1.jsonl) (19 cases, 9 critical).
4. **Configure Gate:** Bind the dataset in **Pipeline**, save the blueprint, and enable a **Quality Gate** requiring `TEST failed <= 0` and `EVAL CriticalCasePassRate >= 1`.
5. **Run Both Branches:** `main` passes (`PASS` / `SUCCEEDED`); `regressed-ai` passes `10/10` unit tests but fails `5/9` critical AI cases (`FAIL` / `GATE_BLOCKED`).

---

## Architecture at a Glance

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

## Latest Release (`v0.9.2` — Pre-1.0 Developer Edition)

- **Console & Desktop Shell Alignment Polish (`v0.9.2`):** Unified topbar control heights (`34px`), wide-screen topbar-to-content alignment, continuous `64px` sidebar/topbar header chrome, 3-column Dashboard bento grid with aligned gutters and equalized bottom edges, single-row `1360px` project shortcut actions, and consistent `36px`/`30px` control heights and form grids across Projects, Global Runs, Knowledge, Project Detail, Local Dev Workspace, Pipeline Designer, Quality Gates, Run Detail, Deployments, Diagnostics, and Settings.

- **28-Repo Public OSS Agent Skeleton Regression Corpus & Zero-False-Blocked Onboarding (`v0.9.1`):** Added a static regression corpus built from **28 public GitHub open-source Agent repositories** (`Dify`, `RAGFlow`, `LiteLLM`, `AutoGen`, `OpenHands`, `LobeChat`, `Flowise`, `AnythingLLM`, `PydanticAI`, `OpenAI Agents`, `DSPy`, `Agno`, `Mastra`, `Smolagents`, `Haystack`, `Chainlit`, etc.), eliminating monorepo shallow-manifest eviction, `pdm`/`bun`/`conda`/`setup.py` detection blind spots, subdirectory `compose_guard` path false blocks, and false-positive `env_bundle` / prebuilt-image `Dockerfile` `BLOCKED` checks.
- **Zero-Code HTTP SUT Request/Response Mapping Escape Hatch (`sut_http`):** Connect existing third-party Agent APIs (`openai_chat`, `langserve_invoke`, `dify_chat`, or `custom` `POST`/`PUT` templates with `AOF_SUT_*` auth header injection, multi-turn `conversation_id`/`thread_id` chaining, and OpenAI `function.arguments` / LangGraph `args` tool-call normalization) to Deterministic, DeepEval, and Promptfoo quality gates with **zero code changes** to the target Agent.
- **Cloud-Built Windows Installers & SLSA Build Provenance ([`release-windows.yml`](.github/workflows/release-windows.yml)):** Automated GitHub Actions Windows packaging gated strictly to tags on the protected `main` branch, bundling the unified `aof-sidecar` (`backend` + `aof-hostd` + `mcp`), publishing `SHA256SUMS.txt`, and generating `gh attestation verify`-verifiable SLSA Build Provenance.

For full version history and the `0.9.x` pre-1.0 realignment notes, see [`CHANGELOG.md`](CHANGELOG.md).

---

## FAQ

**1. Can I use AgentOpsFlow offline without a GPU or paid LLM API?**
Yes. Core CI, local dev workspace management, versioned datasets, deterministic AI evaluation, 5-state quality gates, version comparison, controlled deployment, rollback, and offline failure diagnosis all run locally with zero GPU and zero external API keys.

**2. Do I have to push private code to public GitHub or Gitee?**
No. Run full CI/CD and evaluation using **1-click Local Source Snapshots** (auto-excluding `.env` and keys) or connect a self-hosted private Git server (GitLab, Gitea/Forgejo, Codeup, or LAN bare repos).

**3. Does AgentOpsFlow require Langfuse, Redis, or extra monitoring containers?**
No. Langfuse is completely optional and disabled by default (pure HTTP to your existing server), and Developer Edition uses zero Redis or Celery containers.

**4. What is the status of Team (`v2.0`) and Enterprise (`v3.0`) editions?**
`v0.9.2` delivers the open-source **Developer Edition** (pre-1.0 baseline). **Team Edition (`v2.0`)** (PostgreSQL, Redis, S3/MinIO, multi-user RBAC) and **Enterprise Edition (`v3.0`)** (OIDC/SAML, Vault/KMS, Kubernetes ephemeral workers, HA) are **planned on the roadmap** and not yet implemented. See [Deployment Editions](docs/product/deployment-editions.md) and [Roadmap](docs/product/roadmap.md).

---

## Documentation

- **[Third-Party OSS LangGraph Agent Case Study](docs/case-studies/fastapi-langgraph-agent-dogfooding.md)** — end-to-end 2,784-star repo onboarding, catching regressions where `pytest` passes 12/12, and volume-preserving Compose rollback
- **[3-Minute Architecture & Trade-Offs Tour](docs/architecture/architecture-tour.md)** — key design decisions and code reading map
- [System Design](docs/architecture/system-design.md) — Control Plane, Execution Plane, and adapter seams
- [Security Boundaries](docs/architecture/security-boundaries.md) — credential encryption, egress controls, redaction, and trust zones
- [Architecture Decisions (ADRs)](docs/decisions/) — 18 settled architectural trade-offs
- [Engineering Roadmap](docs/product/roadmap.md) · [Deployment Editions](docs/product/deployment-editions.md)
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
