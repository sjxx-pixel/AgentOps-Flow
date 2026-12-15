# 0006 — Repository Multi-Container Compose (`entry_service`), Remote SSH Delivery, Ephemeral Private Git Checkout, & Signed Webhooks

* **Status:** Accepted (Phase 6 · Developer Edition v1.1)
* **Date:** 2026-12-12

## Context and Problem Statement

Developer Edition v1.0 (`Phases 0–5`, `AC01–AC20`) proved the core AI-native CI/Eval/5-state Quality Gate/Rollback loop using a platform-synthesized single-container Compose manifest (`MANAGED_IMAGE` on `127.0.0.1` port `8080` with mandatory `/health` and `/ready` endpoints). When onboarding real full-stack AI applications (such as `Nginx + FastAPI + MySQL + Redis` multi-container stacks with large model/storage bind mounts hosted in private Gitee/GitHub repositories and deployed directly to remote Linux servers over SSH), six practical gaps emerged:

1. Real applications expose varied container ports (`80`, `3000`, `8000`, `8008`) rather than hardcoded `8080`.
2. Many services expose `/health` (or only a TCP listener) without a separate `/ready` endpoint, and `entry_service` images such as `nginx:alpine` do not ship a Python runtime inside the target container.
3. Multi-container stacks already declare service topology, internal networking, `depends_on`, and named volumes in their repository `docker-compose.yml`; re-modeling multi-container orchestration inside CI/CD UI forms duplicates Compose's job while remaining insufficient for true cluster orchestration (which belongs to Kubernetes/Helm in Enterprise Edition).
4. Private Gitee/GitHub repositories require automatic, stage-scoped credentialed `git fetch` on `untrusted-eval` workers without leaking PATs to untrusted test/eval stages or console logs.
5. Production AI deployments require encrypted per-environment `.env` secret bundles (`DEEPSEEK_API_KEY`, `MYSQL_PASSWORD`, `JWT_SECRET`) and preserved host bind-mount directories (`models/bge-m3`, `storage/`).
6. Solo developers and small teams frequently deploy directly from local/private control planes to a dedicated remote Linux cloud server over SSH and trigger runs automatically on Gitee/GitHub branch pushes or PR merges.

## Decision Drivers

* Preserve **one shared domain codebase** and **strict Control Plane vs. Execution Plane separation** (`FastAPI` never runs `ssh`, `docker compose build`, or untrusted scripts in-process).
* Keep `MANAGED_IMAGE` working unchanged while adding `REPO_COMPOSE` (`compose_file` + `entry_service`) and `REMOTE_SSH_COMPOSE` behind `DeploymentProvider`.
* Guarantee **deterministic volume-preserving Rollback** even when a repository `docker-compose.yml` uses `build:` contexts.
* Prevent container escape (`privileged`, `docker.sock`, host root mounts), MITM on remote SSH targets, credential leakage during private Git checkout, and forged Webhooks.
* Maintain PostgreSQL-portable SQLAlchemy 2.x schema evolution via `Alembic 0002` (`render_as_batch=True`).

## Considered Options

1. **Build a custom multi-service form-based container orchestrator inside AgentOpsFlow** — Rejected: high UI/schema complexity, duplicates `docker-compose.yml`, and conflicts with future Enterprise Kubernetes/Helm evolution.
2. **Execute `ssh` and `docker compose up -d` raw inside FastAPI route handlers without Compose validation or snapshot pinning** — Rejected: blocks Control Plane event loop, allows `docker.sock` / privileged host escapes, cannot deterministically roll back `build:` services, and fails health probes on Python-less `nginx` containers.
3. **Adopt `REPO_COMPOSE` (`compose_file` + `entry_service`) with Static Compose Security Guard, External Health Probes, Commit-Snapshot Rollback, `trusted-cd` Remote SSH Transport, Ephemeral `GIT_ASKPASS`, and HMAC-Verified Webhooks** — **Chosen**.

## Decision Outcome

1. **Port & Compose Auto-Detection with Override**: `RuleBasedProjectDetector` statically parses `Dockerfile` `EXPOSE` directives and `docker-compose.yml` / `compose.yaml` service names and `ports`/`expose` mappings to populate `detected_port` (fallback `8080`), `compose_files`, and `compose_services` in `StackProfile`, editable via `stack_overrides_json` and per-environment settings.
2. **External Execution-Side Health Probes + Optional `/ready` Fallback**: `DeploymentEnvironment` configures `probe_mode` (`HTTP` | `TCP`), `container_port`, `health_path` (default `/health`), and nullable `ready_path`. Probes run from the execution side (`trusted-cd` / remote host Python/socket probe against the `entry_service` container's Compose-network IP or published loopback port) rather than `docker exec ... python`, supporting `nginx:alpine`, Node, Go, and distroless images.
3. **`REPO_COMPOSE` Mode + Static Compose Security Guard + Deterministic Snapshot Rollback**:
   - `compose_guard.py` parses repository Compose YAML before deployment, rejecting `privileged: true`, `network_mode: host`, `pid: host`, `ipc: host`, `/var/run/docker.sock` mounts, dangerous capabilities (`SYS_ADMIN`, `NET_ADMIN`, `ALL`), and host bind mounts outside the project checkout or the environment's admin-configured `allowed_bind_prefixes_json`.
   - Each `Release` stages an immutable source archive of the verified `PipelineRun.commit_sha` into a revision-scoped directory (`releases/<commit_sha>/`), tags built Compose service images by `<compose_project_name>-<service>:<commit_sha>`, writes encrypted environment variables (`env_credential_id`) to a `0600` `.env` file passed via `--env-file`, runs `docker compose -p <compose_project_name> -f <compose_file> --env-file .aof.env up -d --build`, probes only `entry_service`, and on health failure automatically rolls back by switching to the prior healthy `Release`'s `commit_sha` snapshot directory and re-applying `up -d` **without `-v`**.
4. **Ephemeral Stage-Scoped Private Git Checkout**: When a `Project` binds a `git` PAT `Credential`, `CIEngine` injects the credential exclusively into the trusted `checkout` step via an ephemeral `0700` `GIT_ASKPASS` helper outside the workspace that is `rm -f` deleted before `checkout` exits—never persisted in `.git/config`, never visible to downstream repository test/eval scripts, and scrubbed by `StreamingRedactor`.
5. **Remote Linux SSH Target (`REMOTE_SSH_COMPOSE`)**: Executed asynchronously on `trusted-cd` using OpenSSH `BatchMode=yes`, `StrictHostKeyChecking=yes` against pinned `ssh_known_hosts`, and an ephemeral `0600` SSH key from `SecretProvider` (`kind="ssh"`).
6. **Signed Gitee & GitHub Webhooks**: `POST /api/v1/webhooks/gitee/{project_id}` and `POST /api/v1/webhooks/github/{project_id}` verify `X-Gitee-Token` / HMAC-SHA256 (`X-Hub-Signature-256`) using constant-time comparison (`hmac.compare_digest`) against the project's `webhook_credential_id`, deduplicate deliveries through `IdempotencyService`, trigger a `WEBHOOK` `PipelineRun` on matching branch Push / merged PR events, and optionally auto-create a `Release` for a configured non-approval `auto_deploy_environment_id` when the run settles `SUCCEEDED`.
