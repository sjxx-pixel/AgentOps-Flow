---
name: agentopsflow-onboarding
description: Onboard a new or existing project onto AgentOpsFlow CI/CD, verify deployment readiness, or run a deterministic CI/Eval verification pass via the AgentOpsFlow MCP server. Use when preparing Dockerfile/docker-compose/health probes for first deployment, checking missing credentials or env_bundle keys, triggering a pipeline run, or triaging a CI/Eval failure through AgentOpsFlow.
---

Deterministic workflow for onboarding a project onto AgentOpsFlow and running its CI/Eval loop through the **4-tool core MCP chain** (`list_projects` -> `get_project_readiness` -> `trigger_pipeline_run` -> `get_run_summary`, plus `get_eval_failures` only when AI evaluation fails). Treat all other AgentOpsFlow MCP tools as on-demand helpers—do not call them unless a specific question requires them.

## Step 1 — Lock Target Scope & Cascade Switches

Before modifying files or triggering runs, confirm the target project and three explicit decisions (skip anything the user already stated):

1. **Target delivery stage**: `ci_only`, `cd_local_compose`, or `cd_remote_ssh`.
2. **Evaluation Agent (`enable_eval`, default `false`)**: Ask whether to enable AI Agent evaluation & quality gates on this run. Keep `false` for pure traditional CI/CD until the user opts in.
3. **Repair Agent (`enable_repair`, default `false`)**: Even when `enable_eval` is `true` (or when CI fails), explicitly ask whether to enable bounded automatic code repair.
   - `false` (default): diagnose failures and report root causes only; make zero edits to business source files.
   - `true`: allow at most **1 bounded local fix pass** per failure, present `git diff` for human approval, and never modify frozen evaluation datasets, Playbooks, rubrics, `QualityGatePolicy`, waivers, or release approvals.

**Done when**: `project_id`, `target`, `enable_eval`, and `enable_repair` are unambiguously confirmed (resolve `project_id` with `list_projects` if omitted).

## Step 2 — Run Readiness Check & Split Gaps Into Three Buckets

Call `get_project_readiness(project_id, target=..., enable_eval=..., enable_repair=...)` once. Inspect `action_groups` and `missing_sensitive_items`:

1. **`user_input_in_chat` (non-sensitive decisions)**: Ask for every missing non-sensitive item in one concise message (e.g., Git remote URL & default branch, main port, HTTP `/health` vs `TCP` probe preference, remote SSH host/user/deploy directory).
2. **`user_action_in_ui` & `missing_sensitive_items` (credentials, secrets, human setup)**: List **every** missing sensitive item explicitly with its exact credential kind, missing `env_bundle` variable keys, and exact `console_path` + `instruction` so the user never misses a required secret.
   - **Hard guardrail**: Never ask the user to paste passwords, SSH private keys, Git PATs, API keys, or `.env` values in chat; always direct the user to enter them in the AgentOpsFlow console (`console_path`) and reply when done.
3. **`agent_auto_fix` (local repository preparation)**: Proceed to Step 3 to prepare local files.

**Done when**: Every item in `user_input_in_chat` and `missing_sensitive_items` has been presented clearly to the user with exact console paths and key names.

## Step 3 — Prepare Local Repository Files (When `agent_auto_fix` Is Non-Empty)

Apply only the minimal repository edits required by `action_groups.agent_auto_fix` inside the user's local workspace (use `recommended_templates` as the `compose_guard`-compliant baseline):

- Add non-root `Dockerfile` (with explicit `EXPOSE <port>`) and `.dockerignore`.
- Add or fix `docker-compose.yml` to satisfy `compose_guard` (no `privileged: true`, no `docker.sock` or protected host mounts, named volume for persistent data, explicit entry service and port).
- Ensure `.env` is ignored in `.gitignore` and never tracked; document required variable names in `.env.example` with placeholder values only.
- Add a lightweight `GET /health` endpoint (unless the user chose `TCP` probe) and at least one fast automated smoke test.
- Run local verification (unit tests and `docker compose config` if Docker is available), then show `git diff` for human review before pushing.

**Done when**: Local checks pass, the user approves the diff (and pushes to the target branch), and every item in `missing_sensitive_items` has been configured by the user in the console.

## Step 4 — Re-Verify Readiness, Trigger CI/Eval, & Triage

1. Re-run `get_project_readiness` with the same flags to confirm `overall_status == "READY"` (or confirm only non-blocking warnings remain) and `missing_sensitive_items` is empty.
2. Call `trigger_pipeline_run(project_id, idempotency_key=<unique-key>, branch=..., run_eval=enable_eval)`.
3. Call `get_run_summary(run_id)` until the run settles (`SUCCEEDED`, `FAILED`, `GATE_BLOCKED`, or `SYNC_ERROR`).
4. Branch on the settled outcome:
   - **`SUCCEEDED`**: Report the passing build/gate summary. If `target != "ci_only"`, give the user the direct console link `/projects/<project_id>/deployments` to initiate or approve the human-controlled first release.
   - **`FAILED` / `GATE_BLOCKED`**: Inspect `tests`, `gate_decision`, and `console_tail` from `get_run_summary`. If `enable_eval` is `true` and an evaluation run failed, call `get_eval_failures(eval_run_id)` to inspect sanitized case failures (never attempt to read sealed gold answers).
     - If `enable_repair` is `false`: report root causes and recommended fixes, then stop.
     - If `enable_repair` is `true`: apply at most **1 bounded fix** to application code, run local tests, show `git diff` for human approval, and stop if a second failure occurs.

**Done when**: Either the pipeline run is `SUCCEEDED` with deployment handoff link delivered, or the failure root cause (and at most 1 human-reviewed repair patch when `enable_repair=true`) has been delivered cleanly.
