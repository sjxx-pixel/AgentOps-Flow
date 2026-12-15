# Changelog

## 1.4.0-preview.1 (Developer Edition — Open-Source Preview)

### Live-Verified Capabilities Added Since `1.1.0` (Real Container & Runtime Tested)

- **Python Sandbox & Persistent Wheel Cache (`untrusted-eval-1`)**:
  - Pre-installed `uv` multi-Python CI sandbox and persistent pip/uv wheel cache (`aof_untrusted_cache`) with configurable PyPI timeouts/fallbacks, live-verified on real Python CI pipelines and local demos.
- **Standard (Non-Protected) OpenAI-Compatible LLM Judge & Relative Gate Rules**:
  - Multi-vendor `ModelProfile` configuration with stage-scoped Jenkins `withCredentials` secret injection, nested egress enforcement (`allow_external_llm`), standalone `templates/evaluations/universal_llm_judge.py` worker SDK, subset-applicable metric denominators, `RELATIVE` `BASELINE_DELTA` percentage rules, and honest `null` cost reporting when model pricing is unset (live-verified with DeepSeek `openai_compatible` endpoints).
- **Optional AI Evaluation Toggle & Runtime Reliability Hardening (Alembic `0006`)**:
  - Per-run `run_eval` toggle with `-noeval` job isolation and `QualityGatePolicy.allow_skipped_eval` (preserving protected-environment guards), SQLite write concurrency (`busy_timeout=15000` + `BEGIN IMMEDIATE`), manifest-first bounded stack scanning, paginated remote Git commit fetching, and Jenkins post-failure stage normalization + ANSI console-note stripping.
- **Offline & Online Failure Diagnostics Hardening**:
  - Evidence-driven `OFFLINE` / `FAST` / `DEEP` diagnostic routing with recursive Baseline/cache egress enforcement (`403 EGRESS_DENIED`), configurable segmented HTTP timeouts (`llm_connect_timeout_seconds`, `llm_diagnose_timeout_seconds`, `llm_remediation_timeout_seconds`) and diagnostic output token budget (`llm_diagnose_max_tokens=4096`), explicit classification of `output_truncated` vs. `unexpected_model_action` vs. `invalid_diagnostic_schema`, and redacted structured failure warning logs (live-verified with DeepSeek online diagnosis `HTTP 201`).
- **Protected-Environment Trust Guard, Web Console Pipeline Workbench, & Windows Clean Cold-Start**:
  - Live-verified `409 GATE_BLOCKED` rejection when `SELF_REPORTED` evidence targets a `PROTECTED` environment, isolated `REPO_COMPOSE` local deployment & volume-preserving rollback, and Windows PowerShell + Docker Desktop clean cold-start (`scripts/quickstart.ps1` + `scripts/init_demo_repo.py`; `PARTIAL-PASS` on initial cold-cache wheel download timeout, warmed-cache run passed).
  - Reorganized Web Console navigation into a Workspace Global + 8-step Current Project Pipeline Workbench (`Overview → Pipeline Designer → Quality Gates → Pipeline Runs → Evaluations → Version Comparison → Deployments → Diagnostics`) with top-left back navigation and unified semantic button hierarchy; verified via `77/77` frontend Vitest, `vue-tsc`, Vite build, and manual authenticated browser walkthrough.

### Automated-Test Verified Capabilities Added Since `1.1.0` (Not Separately Live-Tested in Preview)

- **Additional Wire Protocols, Anti-Overfitting Demo, & GitHub Webhook Signing**:
  - `anthropic_messages` and `gemini_generate_content` wire protocols in `ModelProfile`, 4-probe `examples/grounded-qa-agent` anti-overfitting demo, bilingual `Not Evaluated · Release Blocked` UI guard, and GitHub webhook signature verification (verified via backend/frontend automated tests).
- **Parallel Evaluation, Multi-Trial Statistical Aggregation, & Control-Plane Eval Cache (Alembic `0003`)**:
  - Bounded case-level parallelism (`eval_concurrency 1..16`), `strict-v1` multi-trial aggregation (`1..5`) with trial-aware `LIMITED` comparability, and zero-credential Control Plane evaluation cache skipping only `stage('eval')` on HIT.
- **Control-Plane Execution Authority & Release Immutability (Alembic `0004`)**:
  - Server-controlled `EvalRun` provenance (`origin`, `trust_level`, `integrity_status`), manual vs. scheduled isolation, unified `validate_execution_authority()` blocking `EXISTING` Jenkinsfiles from protected delivery, byte-exact OCI manifest verification & commit-pinned `REPO_COMPOSE` `compose_content_sha256`, immutable release authorization snapshots (`AUTHORIZATION_DRIFT`), Gitee replay & webhook role enforcement, Jenkins controller identity pinning, and admin-only `POST /api/v1/releases/{id}/recover`.
- **Control-Plane Trustworthy-Eval Foundations, Architecture Simplification, & Internal QA Scaffold (Alembic `0005`, `0007`)**:
  - Control-plane attested execution protocol (`EvalExecution` + Ed25519 Wire v2), versioned `MetricRegistry` + `derived_status`, Judge calibration statistics (`JudgeCalibration`), 3-state `citation_report_outcome`, durable `GateHumanReview`, unified evaluation report ingestion core, single authoritative `CompiledGatePolicy`, acyclic domain DAG enforced by AST boundary tests, single aggregate write ownership, slimmed `pipelines/reconciler.py`, composition-root `reconcile_once`, and internal `qa/platform_qa/` verification scaffold.

### Experimental (Included with Explicit Limits)

- **Guarded Auto-Remediation (`domains/remediations/`)**:
  - Security guardrails (`patch_guard` path restrictions to top-level `app/`/`src/`/`prompts/`/`contexts/`, `403` egress block, isolated bare-repo preparation, zero deployment/waiver/baseline authority `409`) are verified via live/automated tests. End-to-end cloud LLM unified-diff acceptance and verification replay remain incomplete (deferred to the post-preview Auto-Remediation Enhancement Track; remote Git repositories also require manually pushing `aof-remediation/<id8>` before `/verify`).

### Deferred / Not Yet Shipped in This Preview

- **Dedicated Linux Verifier Worker & End-to-End Protected `PLATFORM_ATTESTED` Execution (Deferred)**: `protected_runner.py` / `protected_judge.py` remain frozen and unwired in the container topology; protected production Judge releases remain strictly **Fail-Closed**.
- **External Independent Platform QA & Ablation Experiments (Blocked / Deferred)**: `qa/platform_qa/` scaffold is verified by automated tests, while external sealed cross-project blind testing and `V1–V6` ablations remain blocked on external QA splits and human adjudications.
- **Additional Deferred / Known Items**: `MANAGED_IMAGE` CI build in the default local Compose stack (requires external `BUILDKIT_HOST`), native Linux/macOS cold-start live testing (`scripts/quickstart.sh` statically reviewed only), and tracked low-priority debt (such as short-secret substring over-redaction in `Redactor`).

---

## 1.1.0 (Developer Edition — Multi-Container Compose, Remote SSH Delivery, Webhooks, & Bilingual UI)

- **Port & Compose Topology Auto-Detection (`AC21`)**: Static `Dockerfile` (`EXPOSE`) and `docker-compose.yml` ingress service/port detection with manual user override (`container_port`, `entry_service`).
- **Configurable Health Probes & Optional `/ready` Fallback (`AC22`)**: Per-environment `HTTP` or `TCP` probes, custom `health_path`, optional `ready_path` fallback, and external probing for Python-less ingress containers (such as `nginx:alpine`).
- **Multi-Container `REPO_COMPOSE` Delivery & Static Security Guard (`AC23`)**: Deploy multi-service `docker-compose.yml` stacks (`nginx + backend + mysql + redis`) via `entry_service` verification, static `compose_guard.py` privilege/mount checks, and automatic commit-snapshot rollback preserving persistent data volumes.
- **Private Gitee / GitHub Automatic Jenkins Checkout (`AC24`)**: Encrypted Control Plane PAT sync to Jenkins `credentials-binding` with stage-scoped `withCredentials` + ephemeral `0700` `GIT_ASKPASS` during `checkout`.
- **Encrypted `.env` Bundles & Host Bind Mount Allowlist (`AC25`)**: AES-GCM `env_bundle` sealing (`env_keys` + `********` projection), automatic log/diagnostic redaction, `0600` `--env-file .aof.env` injection, and admin-configured `allowed_bind_prefixes` for host model/data directories.
- **Remote Linux Server SSH Deployment & Signed Webhooks (`AC26`)**: `REMOTE_SSH_COMPOSE` over pinned OpenSSH (`StrictHostKeyChecking=yes` + `ssh_known_hosts`), plus signed Gitee & GitHub Push/Merged-PR webhooks (`POST /api/v1/webhooks/{gitee|github}/{project_id}`) with replay protection and optional `auto_deploy_environment_id`.
- **Bilingual Web Console (`AC27`)**: Persistent `中文` / `English` (`zh-CN` / `en-US`) language switcher across Login and all Console pages with Element Plus localization.

## 1.0.0 (Developer Edition — Core CI, Deterministic AI Eval, Quality Gates, & Controlled Delivery)

- Local Developer Compose stack, workspace authentication, and encrypted Credential storage.
- GitHub, Gitee, and local Git Projects with static detection and versioned Pipeline Blueprints.
- Jenkins execution, resumable logs, and JUnit reports.
- Versioned Eval Datasets, per-case evidence, deterministic five-state Quality Gates, and baseline comparison.
- Order Support Agent demo branches, bilingual quickstarts, and repository CI.

See the [verification record](docs/development/progress.md), [roadmap](docs/product/roadmap.md), [tasks & deferred ledger](docs/development/tasks.md), and [license audit](docs/product/license-and-naming-audit.md) for full engineering details.
