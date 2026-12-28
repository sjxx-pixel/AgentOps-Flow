# Changelog

All notable user-facing changes to **AgentOpsFlow (Developer Edition)** are documented in this file.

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
