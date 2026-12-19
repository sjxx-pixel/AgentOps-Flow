# AgentOpsFlow

[简体中文](README.zh-CN.md)

**Local-first CI/CD, deterministic AI evaluation, quality gating, and controlled delivery for LLM & Agent applications.**

> **Preview Release Notice (`v1.5.0-preview.1` — Developer Edition, Local Dev Workspace Windows MVP):** Core CI/CD, deterministic Agent evaluation, standard (non-protected) OpenAI-compatible LLM Judge evaluation, 5-state deterministic quality gates, version comparison, local/SSH Compose delivery with volume-preserving rollback, offline/online failure diagnosis, authenticated Web Console UI, and the **Windows Local Dev Workspace MVP** (opt-in `aof-hostd` host companion, Git-optional `LOCAL_ONLY`/`GIT_BOUND` projects, bounded local discovery, directory ownership invariants, controlled permanent project deletion, `/archived-projects`, and `ProjectContextReader` v1) are **live-verified**. Local runtime log streaming (`Option C`) is **intentionally disabled** (`501 LOCAL_LOGS_DISABLED`); Linux/macOS host companions (`P10-D`), guarded auto-remediation end-to-end closure, dedicated attested protected-Judge execution, and external independent blind QA remain **deferred** (protected production Judge gates stay strictly **Fail-Closed**).

---

## The Problem: Green Unit Tests Do Not Catch Agent Regressions

Traditional CI tells you whether code compiles and HTTP endpoints return `200 OK` — **not** whether a prompt edit, retrieval tweak, or model change quietly broke retrieval depth, tool arguments, multi-turn follow-ups, or refusal boundaries.

### Real Verified Case: Same 10/10 Unit Tests, Blocked by the AI Quality Gate

In the bundled [`order-support-agent`](examples/order-support-agent/README.md) demo (live-tested on the local Docker Compose + Jenkins stack), two branches share the exact same unit tests. On `regressed-ai`, retrieval depth drops from top-3 to top-1, stopword filtering is disabled, and refund-reason normalization is skipped:

| Branch | Traditional Unit Tests (Pytest) | Agent Evaluation (19 Cases, 9 Critical) | Key Observed Metrics | Quality Gate & Pipeline Result |
| --- | --- | --- | --- | --- |
| `main` (healthy Agent) | **10/10 passed** | **19/19 passed** (0 critical failed) | `TaskCompletionRate = 1.000000`<br>`CriticalCasePassRate = 1.000000`<br>`Recall@3 = 1.000000` · `MultiTurnConsistency = 1.000000` | **`PASS`** → **`SUCCEEDED`** |
| `regressed-ai` (regressed Agent) | **10/10 passed** *(CI stays green)* | **14/19 passed** (**5/9 critical failed**) | `TaskCompletionRate = 0.736842`<br>`CriticalCasePassRate = 0.444444`<br>`Recall@3 = 0.772727` · `MultiTurnConsistency = 0.666667`<br>`ToolArgumentAccuracy = 0.875000` | **`FAIL`** → **`GATE_BLOCKED`** *(blocks downstream release)* |

*(A second bundled example, [`examples/grounded-qa-agent`](examples/grounded-qa-agent/README.md), demonstrates the same pattern for prompt/keyword overfitting in automated tests: `10/10` unit tests pass while paraphrase and entity-switch probes fail `2/4`.)*

### What AgentOpsFlow Adds to Your Workflow

- **Zero GPU & Zero Paid API Needed to Start:** Core CI, versioned SHA-256 datasets, deterministic evaluation, 5-state quality gates (`PASS`, `FAIL`, `WARNING`, `SKIPPED`, `ERROR`), version comparison, rollback, and offline diagnosis all run locally without external LLM APIs.
- **Local Dev Workspace (Windows MVP):** Start from local project folders without requiring a Git remote first (`LOCAL_ONLY` → audited `GIT_BOUND` attach). An opt-in Windows host companion (`aof-hostd`) pairs via one-time human approval, discovers multi-service folders statically without running code, enforces cross-root directory ownership & physical port leases, and supports controlled permanent project deletion with strong confirmation.
- **Deterministic, Fail-Closed Quality Gates:** Pass/fail release authority never rests on free-form LLM judgment. Missing reports, crashed evaluators, uncomputable metrics, or insufficient evidence trust classify as `ERROR` and block protected releases.
- **Isolated Execution:** The web control plane manages configuration, credentials, audit logs, and gate decisions—it never runs repository scripts, `pytest`, or `docker build`. Build/evaluation and optional deployment run in separate worker containers.
- **Built for Single-Machine Start, Ready to Evolve:** Starts locally on SQLite with zero Redis/Celery overhead, while preserving workspace isolation and PostgreSQL-portable migrations for future Team/Enterprise tiers.

---

## Quickstart

### Prerequisites

- **Docker & Docker Compose v2** (`docker compose version`)
- **Git** and **Python 3.12+** on the host (used to seed the local demo repository)
- **No GPU or paid LLM API key** required for the core workflow

### 1. Clone and Start the Local Stack

```bash
git clone https://github.com/sjxx-pixel/AgentOps-Flow.git
cd AgentOps-Flow
```

Start the 4 default containers (`frontend`, `backend`, `jenkins-controller`, `jenkins-agent-untrusted`):

- **Windows (PowerShell — Live Cold-Start Verified):**
  ```powershell
  .\scripts\quickstart.ps1
  ```
- **Linux / macOS (Bash — Preview; static review only, not yet live-tested):**
  ```bash
  bash ./scripts/quickstart.sh
  ```

On first run, the script creates `.env` from `.env.example`, generates independent random passwords for Jenkins and the platform admin account, restricts `.env` permissions, initializes `.local/demo-repos/order-support-agent` (with `main`, `regressed-ai`, and `failing-unit-test` branches), and starts the stack bound to `127.0.0.1`.

- **Optional — Enable controlled deployment & rollback worker:**
  ```bash
  docker compose --profile cd up -d
  ```
- **Manual `.env` note:** If you copy `.env.example` manually instead of running the quickstart script, set `JENKINS_ADMIN_PASSWORD` and `BOOTSTRAP_ADMIN_PASSWORD` in `.env` and run `python scripts/init_demo_repo.py` before starting Docker Compose.
- **PyPI mirror note:** `docker-compose.yml` defaults the worker's `PIP_INDEX_URL` and `UV_DEFAULT_INDEX` to `https://pypi.tuna.tsinghua.edu.cn/simple`. Outside mainland China, override them in `.env` (for example, `https://pypi.org/simple`).
- **Windows ACL note:** Standard Windows user accounts work directly without extra setup. If run under a restricted sandbox/service account where containers report `Permission denied` on `.local/demo-repos/order-support-agent`, restore inherited permissions with `icacls .local\demo-repos\order-support-agent /reset /T`.

| Service | Local URL | Default Credentials |
| --- | --- | --- |
| **Web Console** | <http://127.0.0.1:15173> | `BOOTSTRAP_ADMIN_SUBJECT` (`admin`) + `BOOTSTRAP_ADMIN_PASSWORD` in `.env` |
| **API / OpenAPI** | <http://127.0.0.1:18000/docs> | Same workspace login |
| **Jenkins Controller** | <http://127.0.0.1:18080> | `JENKINS_ADMIN_USER` (`aof_jenkins_admin`) + `JENKINS_ADMIN_PASSWORD` in `.env` |

### 2. Reproduce the `main` vs. `regressed-ai` Demo

1. **Connect Jenkins:** Sign in to Jenkins (`http://127.0.0.1:18080`), create a User API Token, then open AgentOpsFlow **Settings**, add a `jenkins` credential (`aof_jenkins_admin:<api-token>`), and save Jenkins URL `http://jenkins-controller:8080`.
2. **Register the Demo Project:** Create a **Local Git** project at `/mnt/demo-repos/order-support-agent` (default branch `main`), then run **Test Connection** and **Detect Stack**.
3. **Import the Evaluation Dataset:** In **Datasets**, create a dataset with external LLM access disabled (`allow_external_llm = false`) and import [`dataset_v1.jsonl`](examples/order-support-agent/eval/dataset_v1.jsonl) (`19` cases, `9` critical).
4. **Configure Pipeline & Quality Gate:** In **Pipeline**, bind that dataset version to the `eval` stage and save the generated Pipeline Blueprint. In **Quality Gates**, enable a policy requiring `TEST failed <= 0` and `EVAL CriticalCasePassRate >= 1`.
5. **Run Both Branches:** Trigger `main` (passes `10/10` tests and `19/19` eval cases → `PASS` / `SUCCEEDED`), then trigger `regressed-ai` (passes `10/10` tests, fails `5/9` critical eval cases → `FAIL` / `GATE_BLOCKED`).

> **Observed Timing & Memory (Specific Test Environment — Not a Universal Guarantee):**
> In our clean Windows test environment (PowerShell 5.1, Docker Desktop 29.9.2, Compose v5.6.1, Python 3.14.6, Git 2.56.0), first-time Docker image builds took roughly 3–5 minutes; the very first build on a cold Python wheel cache took over 5 minutes while downloading PyPI dependencies, whereas subsequent warm-cache runs finished in tens of seconds. Measured container memory was **~868 MiB** cold idle / **~1.14 GiB** (`1,170 MiB`) post-workload across the 4 default containers, and **~1.34 GiB** (`1,375 MiB`) post-workload across 5 containers with `--profile cd`. These numbers are observed test-environment measurements only—actual timing and memory depend on your OS, Docker VM configuration, network/mirror speed, and project size.

---

## Product Screenshots (Official Demo Live Captures)

Captured directly from the local Docker Compose + Jenkins stack running the synthetic [`order-support-agent`](examples/order-support-agent/README.md) demo:

### 1. Deterministic Quality Gate Policy
![Quality Gate Policy](docs/assets/screenshots/02-quality-gate-en.png)

### 2. Pipeline Runs — `main` Passed vs. `regressed-ai` Gate-Blocked
![Pipeline Runs](docs/assets/screenshots/01-pipeline-runs-en.png)

### 3. Version Comparison — Direct Comparability & Metric Deltas
![Version Comparison](docs/assets/screenshots/03-version-comparison-en.png)

### 4. Controlled Deployment Environment & Approval Guard
![Controlled Deployment](docs/assets/screenshots/04-deployments-en.png)

---

## Architecture Overview

AgentOpsFlow separates the **Control Plane** (state, policies, secrets, audit trail) from the **Execution Plane** (isolated build, evaluation, and optional deployment workers):

```mermaid
flowchart LR
  subgraph CP["Control Plane (127.0.0.1)"]
    UI["Vue 3 Web Console"] --> API["FastAPI Control Plane"]
    API --> DB["SQLite (PostgreSQL-portable)"]
    API --> ART["Artifact Store"]
  end
  subgraph EP["Execution Plane (Isolated Workers)"]
    J["Jenkins LTS (Orchestrator Only)"]
    J --> U["Evaluation Worker (CI & Eval · No Docker Socket)"]
    J --> T["Delivery Worker (--profile cd · Optional Deploy)"]
  end
  API --> J
  U -. "Test & Eval Reports" .-> J
  T -. "Local / SSH Compose Deploy & Rollback" .-> TGT["Target Environment"]
```

Core flow: **Connect Git Repo → Import Versioned Dataset → Detect Stack & Save Blueprint → Run CI + Agent Eval → Deterministic Quality Gate → Compare / Diagnose → Controlled Deploy & Rollback**.

For deep design contracts, see [System Design](docs/architecture/system-design.md), [Security Boundaries](docs/architecture/security-boundaries.md), [Execution Model](docs/architecture/execution-model.md), [Data Model](docs/architecture/data-model.md), and [Architecture Decisions](docs/decisions/).

---

## Verification Boundary (What Is Live-Tested vs. Automated vs. Not Yet Accepted)

We explicitly separate real runtime verification, automated test coverage, and unfinished/deferred scope so nothing is overstated:

### 1. Live-Verified (Tested on Running Docker Compose + Jenkins Containers)

- **CI/CD & Git Integration:** Loopback Compose stack (`127.0.0.1`), JWT auth, AES-GCM credential encryption and rotated-secret redaction, GitHub/Gitee/Local Git (including private Gitee checkout), static stack & multi-container Compose port/ingress detection, isolated CI/eval worker with persistent Python wheel cache, redacted resumable live logs, JUnit import, and signed Gitee webhooks.
- **Deterministic Agent Evaluation & Optional Eval Toggle:** Immutable SHA-256 `JSON`/`JSONL` datasets with external LLM egress blocking, two-level run + per-case persistence, 14 deterministic metrics on `order-support-agent`, and per-run `run_eval` toggle with `allow_skipped_eval` verified on real Python CI pipelines.
- **Standard (Non-Protected) LLM Judge (OpenAI-Compatible):** Multi-vendor model profile configuration with stage-scoped Jenkins credential injection, live OpenAI-compatible evaluation (tested with DeepSeek), and honest `null` cost reporting when model pricing is unset.
- **5-State Deterministic Quality Gates:** `PASS`, `FAIL`, `WARNING`, `SKIPPED`, `ERROR`; absolute and relative baseline-delta rules; fail-closed blocking on `FAIL`/`ERROR`; non-waivable `ERROR`; audited human waivers; and `409` blocking when self-reported evidence targets a protected environment.
- **Version Comparison & Lineage:** `DIRECT` / `INCOMPATIBLE` comparability checks across dataset hashes and evaluator configs, plus bidirectional `Commit ↔ Run ↔ Gate ↔ Eval ↔ Dataset ↔ Release` lineage.
- **Controlled Delivery & Volume-Preserving Rollback:** Opt-in `--profile cd` delivery worker, local and remote Linux SSH multi-container Compose deployment (`REPO_COMPOSE`, strict host-key checking), static Compose safety checks, encrypted `.env` bundle injection, configurable HTTP health probes, single-environment deployment mutex (`409`), production manual approval, and volume-preserving rollback.
- **Offline & Online Failure Diagnosis:** Prompt-injection-hardened separation of verified platform facts from redacted logs, `403` egress blocking on restricted datasets, human feedback audit, and live online LLM diagnosis (tested with DeepSeek) with configurable timeouts, output token budgets, and redacted failure logging.
- **Web Console & Project Pipeline Workbench:** Authenticated interactive Web Console manually verified across workspace overview, Local Dev Workspace flows, and the 8-step project pipeline workbench (`Overview → Pipeline Designer → Quality Gates → Pipeline Runs → Evaluations → Version Comparison → Deployments → Diagnostics`), with bilingual `中文` / `English` switching and light/dark themes.
- **Local Dev Workspace MVP (`v1.5`, Windows Host & Browser Verified):** Git-optional `LOCAL_ONLY` / `GIT_BOUND` projects (`Alembic 0008–0011`), opt-in Windows `aof-hostd` companion (`MachineGuid` + DPAPI identity, Win32 Job Object + `GetProcessTimes`, loopback health probes, physical `PortLease` exclusion), bounded static discovery & curation, exact/case/overlap/cross-root directory ownership invariants, two-step controlled permanent project deletion (preserving sibling projects, shared credentials/artifacts, and host source files), `/archived-projects` navigation, and read-only `ProjectContextReader` v1 (`GET /api/v1/projects/{id}/context`).
- **Windows Clean Cold-Start (`PARTIAL-PASS`):** Tested end-to-end from a clean archive on Windows PowerShell + Docker Desktop (`.env` generation, demo seeding, empty-DB migration, Jenkins onboarding, and `regressed-ai` CI + Eval + `GATE_BLOCKED`; note that the initial cold-cache `main` run exceeded the script's 300s polling window while downloading initial PyPI wheels, while `main` `PASS → SUCCEEDED` was live-verified on the main 5-container stack).

### 2. Automated-Test Verified Only (Not Separately Live-Tested in This Preview)

- **Parallel Case Evaluation, Multi-Trial Statistical Aggregation (`1–5` trials), Trial-Aware `LIMITED` Comparability, & Control-Plane Eval Cache:** Verified by backend automated test suites.
- **Anthropic & Gemini Native Wire Protocols and GitHub Webhook Signatures:** Verified by automated integration tests (live cloud runs in this preview used OpenAI-compatible endpoints and Gitee webhooks).
- **Anti-Overfitting Grounded-QA Demo (`examples/grounded-qa-agent`), Release Authorization Immutability, & Recovery API:** Verified by backend/frontend automated test suites.
- **Control-Plane Trustworthy-Evaluation Foundations & Internal QA Harness:** Metric registry, calibration statistics, 3-state citation ingestion, durable human review records, domain boundary checks, and internal verification harness are verified by automated test suites.

### 3. Experimental or Deferred (Not Yet Production-Qualified)

- **Local Runtime Log Collection (`Option C`, Disabled):** Companion child stdio is redirected to `os.devnull` and local runtime log endpoints return `501 LOCAL_LOGS_DISABLED` (Jenkins CI/CD `Journal` is unchanged).
- **Linux / macOS Host Companion (`P10-D`, Deferred):** Separate per-OS live certification on Linux (`cgroup v2`/PGID) and macOS (POSIX PGID) is pending.
- **Active Deployment Environment Decommissioning (`LIVE_DEPLOYMENT_PRESENT`, Deferred):** Projects with active deployed environments remain fail-closed on permanent deletion until controlled environment decommissioning is implemented.
- **Guarded Auto-Remediation (Experimental — Incomplete End-to-End):** Safety guardrails (restricted source-path allowlist, `403` dataset egress block, and zero deployment/waiver/baseline authority `409`) are verified. However, cloud LLM unified-diff acceptance and end-to-end verification replay are **not yet closed**, and remote Git repos require manually pushing the remediation branch before verification. Do not rely on turnkey auto-patching in this preview.
- **Dedicated Linux Verifier Worker & End-to-End Protected Attested Evaluation (Deferred):** Not yet wired into the container topology; protected production Judge releases remain strictly **Fail-Closed**.
- **External Independent Blind QA & Ablation Verification (Blocked / Deferred):** Requires external sealed datasets and independent human adjudication before claiming production Judge qualification.
- **OCI Image Build Mode (`MANAGED_IMAGE`):** Requires an external BuildKit daemon not bundled in the default local Compose stack (`REPO_COMPOSE` is the verified delivery mode).
- **Linux / macOS Cold-Start (`scripts/quickstart.sh`):** Statically reviewed only; not yet live-tested on native Linux or macOS hosts.
- **Future Editions:** Team (PostgreSQL, Redis, S3/MinIO, multi-user RBAC) and Enterprise (OIDC/SAML, Vault/KMS, Kubernetes ephemeral workers, HA) are planned only.

---

## Known Limitations

- **Auto-Remediation Limits:** Allowed source paths are currently restricted to top-level `app/`, `src/`, `prompts/`, and `contexts/`, and cloud LLM diff output may still be rejected by strict Git patch validation.
- **Short-Secret Over-Redaction:** Workspace log redaction uses substring matching against active and retired secrets, which can over-mask short unrelated words if very short test secrets were ever saved.
- **Single-Host Multi-Instance Compose:** `docker-compose.yml` sets `name: agentopsflow`; pass `-p <project-name>` and override ports in `.env` when running multiple instances on the same machine.

---

## Documentation & Roadmap

Detailed engineering records, verification evidence, known issues, and post-preview plans are maintained in the repository docs:

- [Changelog](CHANGELOG.md) — detailed version-by-version changes and verification split
- [Roadmap](docs/product/roadmap.md) · [Development Progress](docs/development/progress.md) · [Tasks & Deferred Tracks](docs/development/tasks.md) · [Issue Log](docs/testing/issue-log.md)
- [Edition Scope](docs/product/deployment-editions.md) · [License & Naming Audit](docs/product/license-and-naming-audit.md)
- [Chinese User Manual (v1.0–v1.1 basics)](docs/product/user-manual.zh-CN.md)

---

[Apache-2.0 License](LICENSE) · [Contributing](CONTRIBUTING.md) · [Security Policy](SECURITY.md) · [Changelog](CHANGELOG.md)
