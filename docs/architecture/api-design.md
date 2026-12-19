# Control Plane HTTP API

## Transport and authorization

Prefix all paths below with `/api/v1`. Use UTF-8 JSON except for the documented file and SSE responses. IDs are canonical UUID strings, timestamps RFC 3339 UTC with Z suffix, SHA values full lowercase Git hashes and precision-sensitive decimals JSON strings with up to six fractional digits. Required unavailable measurements and metadata serialize as null. Reject unexpected input fields with 422.

| Header | Contract |
|---|---|
| `Authorization: Bearer <token>` | Required except login and public liveness. Verify local JWT signature, issuer, audience, expiry, enabled Principal and active membership. |
| `X-Workspace-Id: <uuid>` | Required except public liveness. Login selects the local identity scope. Other requests resolve AccessContext(principal, workspace_id, role, correlation_id). |
| `X-Correlation-Id: <uuid>` | Optional inbound. Generate if absent, reject malformed values, echo resolved ID on responses and attach it to audit and telemetry. |
| `Idempotency-Key: <key>` | Required on commands marked **K**. Use 1–128 printable ASCII characters excluding spaces. Reserve per (workspace_id, operation, idempotency_key) in the intent transaction. |

Operations in the inventory use method plus route template as operation name. Hash the Principal, concrete path, method, canonical body and semantic query parameters. After authorization, return the stored status and response body for an identical replay (including after completion). Conflicting reuse returns 409. An in-flight duplicate observes the committed reservation or retries the transaction. It never dispatches independently. Every state mutation records a redacted Audit Entry. Viewer can read resources, operator can also change Projects, datasets, blueprints, start and cancel Pipeline Runs and request Releases or diagnostics. Admin can additionally change Credentials, integration settings, gate policies and environments, select a Baseline, grant a Gate Waiver, approve a Release and read audit. Approval and waiver require a human Principal.

All JSON collection reads use `{items,total,page,page_size}`. Page is 1-based, default 1. Page size defaults to 50, range 1–200. Total counts authorized matching records before slicing. Default order is created_at descending, then id descending. Sort branch names ascending, commits newest first then SHA, cases by case_key ascending. Providers must supply or compute the filtered total. Lists with no matches return 200 and an empty items array. Noncollection arrays inside a resource need no pagination. A create response with 201 includes Location for the resource if it has a detail route. A 202 body identifies the durable resource to poll.

```json
{"error":{"code":"ENVIRONMENT_LOCKED","message":"Deployment Environment has an active Release.","details":{},"correlation_id":"aabbccdd-1111-4222-8333-abcdef123456"}}
```

All error responses use that envelope. Details is an object of allowlisted field names, constraint codes or authorized resource IDs. Common failures in every row are 400 INVALID_HEADER (including missing required command key), 401 UNAUTHENTICATED, 403 FORBIDDEN, 404 NOT_FOUND (includes other-Workspace or wrong-parent resources), 409 CONFLICT (duplicate, stale version or illegal transition), 413 TOO_LARGE, 422 VALIDATION_ERROR and 503 DEPENDENCY_UNAVAILABLE. Enforce Workspace membership before resource lookup. Return only Credential IDs and a fixed mask `********`. Never echo submitted tokens, passwords or keys in bodies, errors, previews, logs, SSE, settings or diagnostics. Login issues a fresh bearer over a protected channel with Cache-Control: no-store.

## Resource shapes

The following field names reference the [portable schema](data-model.md). A named resource response projects its table's columns including id, workspace_id, created_at and, where present, version_no. Workspace projects id, slug, name and created_at. Credential projects id, workspace_id, name, kind, created_at, updated_at and mask. Principal projects id and display_name. Artifact references expose id, name, content_sha256, media_type and size_bytes. Pipeline Run and Release omit `client_run_token` and internal snapshot/controller digests (`controller_identity_sha256`, `automation_policy_sha256`, `environment_config_sha256`, `authorization_snapshot_sha256`, `compose_content_sha256`), and `ReleaseView.health_check_json` projects only the public allowlist (`smoke`, `health`, `recovery`, `rollback_release_id`). `EvalRunView` exposes server-controlled provenance fields (`origin`, `trust_level`, `integrity_status`, `integrity_reasons_json`) and omits internal cache lookup hashes. Audit details, facts, artifact evidence and model configuration pass the same redaction policy. Dataset Version exports contain logical Eval Case fields only. In request summaries a question mark denotes optional input. For updates to mutable aggregates, require the last observed version_no in the body and return 409 STALE_VERSION on mismatch. A command creating a child identifies its parent without editing the parent's configuration.

## Auth, Workspaces and settings

| Method and path | Request and behavior | Success and specific failures |
|---|---|---|
| POST /auth/login | Workspace header, {subject,password}. Verify salted local hash and membership. | 200 {access_token,token_type:"Bearer",expires_at}. 401 for invalid proof, 429 for throttling. |
| GET /auth/me | Resolve currently selected membership. | 200 {principal,workspace_id,role}. |
| GET /workspaces | List Workspaces selectable by authenticated identity. Workspace-local identities see only their verified membership. | 200 page of Workspace. |
| GET /audit-entries | Admin. Optional operation, correlation_id, resource_id filters combined with AND. | 200 page of immutable Audit Entry. |
| GET /system/health | Public process liveness, no dependency addresses. | 200 {status:"ok"}. |
| GET /system/dependencies | Probe configured SQL, artifact storage and Jenkins with bounded read-only checks. | 200 {items:[{name,status,checked_at}]} (fixed check set, status UP, DOWN or UNCONFIGURED). |
| GET /credentials | Admin. | 200 page of Credential. |
| POST /credentials | Admin. {name,kind,secret}. Seal immediately using SecretProvider. | 201 Credential. 409 duplicate name. |
| PUT /credentials/{id} | Admin. {secret}. Rotate encrypted material. | 200 Credential. |
| GET /settings/jenkins | Admin. Read Workspace integration. | 200 {url,credential_id}, both nullable when unset. |
| PUT /settings/jenkins | Admin. {url,credential_id}. Validate allowed destination and Credential ownership before save. | 200 same shape as GET. 422 disallowed URL. |
| GET /settings/models | Admin. Read optional diagnostic/evaluation endpoint. | 200 {endpoint,model,credential_id}, all nullable. |
| PUT /settings/models | Admin. {endpoint,model,credential_id}. All null disables integration. Otherwise require approved endpoint and model. Dataset egress permission is evaluated separately. | 200 same shape as GET. |

## Projects and Stack Profiles

| Method and path | Request and behavior | Success and specific failures |
|---|---|---|
| GET /projects | Current Workspace. | 200 page of Project. |
| POST /projects | `{slug,name,provider?,repository_url?,default_branch?,credential_id?}`. Omit Git fields collectively for `LOCAL_ONLY`; otherwise validate URL against provider allowlist (`GIT_BOUND`). | 201 Project. 409 duplicate slug. |
| POST /projects/{id}/attach-git | `{version_no,provider,repository_url,default_branch,credential_id?}`. Attach a Git repository to a `LOCAL_ONLY` Project without changing `project_id`. | 200 Project (`GIT_BOUND`). 409 already Git-bound or stale version. |
| GET /projects/{id}/context | Minimal read-only `ProjectContext` (`schema_version=1`, `Cache-Control: no-store`). Composes sanitized project identity, stack profile, local workspace service topology, fail-closed `effective_egress`, canonical SHA-256 `provenance`, and `capabilities.local_runtime_logs: "DISABLED"`. Strictly omits secrets, credentials, and host absolute paths. | 200 ProjectContext v1. 404 unknown/other-Workspace Project. |
| GET /projects/{id} | Load scoped Project. | 200 Project. |
| PATCH /projects/{id} | {version_no,name?,status?,default_branch?,credential_id?,webhook_credential_id?,webhook_branch_filter?,webhook_blueprint_id?,auto_deploy_environment_id?,baseline_eval_run_id?}. `status` in `ACTIVE`, `ARCHIVED` (archiving disables new triggers and releases without deleting history). Explicit null clears a nullable reference. Admin for Baseline and webhook/auto-deploy policy selection. | 200 Project. 422 invalid reference or status. |
| POST /projects/{id}/test-connection | Empty object. Read-only provider check, operator required. | 200 {reachable:true,checked_at}. 422 rejected repository/Credential combination, 503 unavailable. |
| GET /projects/{id}/branches | Paginated provider metadata. | 200 page of {name,head_sha}. |
| GET /projects/{id}/commits | Optional branch, defaults to Project.default_branch. | 200 page of {sha,subject,committed_at}. 404 unknown branch. |
| POST /projects/{id}/detect-stack | {version_no,branch?}. Resolve branch to SHA, inspect bounded files, commit detected profile only if version still matches. | 200 profile view below. 409 stale Project. |
| GET /projects/{id}/stack-profile | Return detected evidence, confirmed overrides and effective result. | 200 {commit_sha,detected,overrides,effective,version_no}. Before detection commit_sha and detected are null. |
| PUT /projects/{id}/stack-profile | {version_no,overrides}. Replace overrides. Supported array keys languages, frameworks, package_managers, test_runners, container_manifests, compose_files, compose_services, plus optional integer `container_port` (1–65535) and string `entry_service`. | 200 profile view. 422 unsupported field. |
| POST /webhooks/gitee/{project_id} | Public inbound Gitee Push / Merge Request webhook verified via `X-Gitee-Token` (HMAC-SHA256 or constant-time token match against project's `webhook_credential_id`). Deduplicates `X-Gitee-Timestamp` / delivery event ID and dispatches `WEBHOOK` Pipeline Run on matching branch. | 202 `{triggered:bool,run_id?,reason?}`. 401/403 invalid signature, 404 unknown project. |
| POST /webhooks/github/{project_id} | Public inbound GitHub `push` / merged `pull_request` webhook verified via `X-Hub-Signature-256` HMAC-SHA256 against project's `webhook_credential_id`. Deduplicates `X-GitHub-Delivery`. | 202 `{triggered:bool,run_id?,reason?}`. 401/403 invalid signature, 404 unknown project. |

Detected contains those five arrays plus evidence (array of {field,value,path}) and truncated (boolean). Effective applies overrides to detected arrays, using empty arrays for unknown categories. Keep the detection SHA with the stored profile. Git access and bounded manifest inspection never execute repository code.

## Pipeline Blueprints and execution

BlueprintInput is {existing_jenkinsfile_mode,stages,schedule_cron?,poll_scm_cron?,commit_sha?}. Stages is an ordered list of {key,enabled,parameters}, with distinct keys selected from the 14 canonical stages: `checkout`, `dependency_setup`, `lint`, `unit_tests`, `integration_tests`, `eval`, `gate`, `build_image`, `deploy_test`, `smoke`, `manual_approval`, `deploy`, `health_check`, `rollback`. Parameters is an object validated against the selected versioned template. Reject unknown parameters. GENERATED renders the trusted template. EXISTING requires commit_sha and reviewed repository Jenkinsfile content at that SHA. Enforce stage dependencies and protected delivery checks independently of rendered content.

| Method and path | Request and behavior | Success and specific failures |
|---|---|---|
| GET /projects/{id}/pipeline-blueprints | Revisions descending. | 200 page of Pipeline Blueprint. |
| POST /projects/{id}/pipeline-blueprints/preview | BlueprintInput. Validate and render without saving or submitting. | 200 {stage_config_json,template_version,rendered_jenkinsfile}. 422 invalid config. |
| POST /projects/{id}/pipeline-blueprints | BlueprintInput plus expected_revision (0 for first save). Append if latest revision matches. | 201 Pipeline Blueprint. 409 revision conflict. |
| GET /projects/{id}/runs | Optional status, branch filters. | 200 page of Pipeline Run. |
| POST /projects/{id}/runs **K** | {blueprint_id,branch?,commit_sha?,parameters?}. Reject with 409 if Project is ARCHIVED. Resolve omitted revision of source from branch head, default branch from Project. Verify SHA belongs to selected branch and matches any EXISTING pin. Validate typed `parameters` (default `{}`). Persist intent and policy snapshot before dispatch. | 202 Pipeline Run in CREATED. 409 archived Project, 422 invalid revision or parameters. |
| GET /runs/{run_id} | Read current state. | 200 {run,stages}, Stage Executions ordered by ordinal. |
| POST /runs/{run_id}/cancel **K** | {version_no}. Record cancellation intent and reconcile queued/running execution. | 202 {run_id,cancel_requested:true}. 409 terminal. |
| POST /runs/{run_id}/retry **K** | Empty object. Require terminal original and pinned Git SHA. Use original Project, SHA, branch and Pipeline Blueprint with fresh token, current gate policy and new ID. | 202 new Pipeline Run. 409 nonterminal or unavailable pin. |
| GET /runs/{run_id}/logs/stream | Optional offset or Last-Event-ID. Authenticate before opening stream. | 200 text/event-stream. 409 INVALID_OFFSET or 410 OFFSET_EXPIRED before streaming. |
| GET /runs/{run_id}/tests | Read redacted test import, no synchronous test execution. | 200 {run_id,summary}, summary null until available, otherwise {passed,failed,skipped,errors,duration_ms}, nonnegative counts and nullable decimal duration. |

### SSE resume protocol

Use authenticated streaming fetch with bearer and Workspace headers. Persist an ordered redacted event journal per Pipeline Run in Workspace artifact storage. Offset is a nonnegative **record cursor** in this journal, independent of Jenkins byte positions. Cursor 0 precedes the first record. For each persisted event, emit SSE id equal to its cursor (previous cursor + 1), event equal to its type, and data equal to one JSON object on one line followed by a blank line. Replay only records strictly after the supplied cursor and then tail the same journal. Last-Event-ID takes precedence over query offset. Default 0. Reject a cursor beyond the last record. If a retained prefix is missing, 410 includes earliest available resume cursor. Reconnecting at the final cursor returns HTTP 204. Heartbeats carry no id and never advance the cursor.

```text
id: 1
event: stage_update
data: {"offset":1,"stage_key":"checkout","status":"RUNNING","started_at":"2026-01-01T12:00:00Z","finished_at":null}

```

| Event | Data and meaning |
|---|---|
| stage_update | {offset,stage_key,status,started_at,finished_at}. Journal each newly accepted Stage Execution transition. |
| log_chunk | {offset,stage_key,text}. UTF-8 redacted text, nullable stage_key for run-wide output. |
| heartbeat | {offset}. Current delivered cursor after 15 seconds of inactivity. |
| done | {offset,status}. Emit once after execution logs finish and the post-execution gate transition (or definitive execution failure), then close. GATE_BLOCKED ends this execution stream. Poll the run for a subsequent waiver. |

Use Cache-Control: no-cache and disable proxy buffering. Redact across provider chunk boundaries before journal append. Atomically checkpoint provider position with redacted journal progress so reconnect does not duplicate or leak raw bytes. Recheck authorization while tailing. After headers, transport failure closes the stream. Reconnect using last fully processed id and deduplicate by cursor.

### Local Workspace API & runtime logs (`v1.5 / P10-B + P10-C + Real-Project & Usability Closure`, Logs Disabled)

Workspace-scoped developer workbench, discovery curation, and port-conflict endpoints under `/api/v1/local-workspace`:

- `POST /local-workspace/roots/{id}/discover`: dispatch bounded static `aof-hostd` discovery (`mode`: `"projects"` project-level batch discovery with `max_depth` 1–6, `"browse"` single-directory listing, `"inspect"` targeted single-project inspection, or `"legacy"`). All three modern modes share one structural classifier (`CONTAINER`, `PROJECT_ROOT`, `INTERNAL_SERVICE`, `AUXILIARY_OR_BACKUP`, `NESTED_REPO`, `UNCERTAIN`) and attach opaque workspace-scoped HMAC `directory_identity` tokens without leaking host absolute paths.
- `POST /local-workspace/roots/{id}/check-conflicts`: read-only batch ownership status check for candidate `relative_path` values (`UNBOUND`, `BOUND_ACTIVE`, `BOUND_ARCHIVED`, `CONTAINS_BOUND_CHILD`, `INSIDE_BOUND_PARENT`) using lexical Windows/POSIX normalization and trusted cross-root `directory_identity` from `discovery_command_id`.
- `PUT /local-workspace/roots/{id}/curation`: persist root-level discovery curation (`excluded_paths`, `pinned_roots`, `merged_groups`) with optimistic concurrency (`version_no`).
- `POST /local-workspace/bindings` and `POST /local-workspace/bindings/batch`: atomically register single or batch discovered projects (`1..32` projects per batch) while enforcing workspace-serialized directory ownership invariants (`409 DIRECTORY_ALREADY_BOUND`, `409 DIRECTORY_OVERLAP_CONFLICT`, and fail-closed `409 DIRECTORY_IDENTITY_REQUIRED` across multiple authorized roots on the same physical host; archived-but-bound projects participate).
- `DELETE /local-workspace/bindings/{id}` and `DELETE /local-workspace/services/{id}`: safe unbind / service removal guarded against active runtimes, active `PortLease` rows, and `PENDING`/`CLAIMED` `DevelopmentHostCommand` rows; cleans terminal runtime commands.
- `GET /projects/{id}/deletion-preview` and `DELETE /projects/{id}`: controlled permanent project deletion (operator/admin normal confirmation for history-less projects; human admin + exact `confirm_project_name` + fresh `impact_digest` for projects with business history). Blocks on active runtimes/leases/commands/runs/locks, live `current_healthy_release_id` (`LIVE_DEPLOYMENT_PRESENT`), and cross-project references (`409 PROJECT_REFERENCED_BY_OTHER_PROJECT`). Preserves shared Workspace resources (`Credential`, `DevelopmentHost`, `AuthorizedRoot`, `AuditEntry`, sibling artifacts) and never touches host source files or Git repositories; reports post-commit artifact file cleanup honestly (`cleaned`, `shared_preserved`, `already_missing`, `failed`, `deferred`).
- `GET /local-workspace/bindings?project_id=&host_id=`: list local project bindings scoped to the current Workspace (validates optional `project_id`/`host_id` ownership and returns `404` on unknown or cross-Workspace IDs).
- `GET /local-workspace/projects/summary`: batch overall local runtime status summary (`total_services`, `confirmed_services`, `running_services`, `healthy_services`, `overall_status`, `active_endpoints`) for Dashboard cockpit and `Projects` list views.
- `GET /local-workspace/projects/{project_id}/workspace`: unified project local-dev view combining host status, bindings, confirmed/unconfirmed services, `port_override` capability (`CLI_FLAG` / `ENV_PORT` / `UNSUPPORTED` + `downstream_impact_hint`), latest runtimes (`configured_port`, `target_port`, `observed_port`, `is_temporary_port`), active loopback endpoints (suppressing runtimes with confirmed listening failures), and `local_runtime_logs_enabled: false`. Note: `is_temporary_port` compares the runtime's `target_port` against the service's current configured port.
- `POST /local-workspace/projects/{project_id}/check-ports`: dispatch read-only host port availability & owner inspection (`bind_address`, optional `extra_ports` strict integers `1..65535`); returns per-port `available`, `owner_kind` (`EXTERNAL` / `MANAGED` / `UNKNOWN`), `pid`, executable basename `process_name` (zero host paths), and `recommended_port` skipping OS-occupied and actively leased ports.
- `POST /local-workspace/services/{id}/start` and `/restart` (**K**): accept `{bind_address, override_port?}` (`StrictPort` `1..65535`). A temporary `override_port` reserves a `PortLease` only for that runtime instance without modifying source code or `DevelopmentService.launch_profile_json`, rejects unsupported fixed-port profiles with `422 PORT_OVERRIDE_UNSUPPORTED`, and verifies actual Job Object listening ownership post-start (automatically stopping managed processes that ignore port overrides with `PORT_OVERRIDE_FAILED` while never terminating external host processes).

Local Workspace runtime log collection, host capture, and HTTP/SSE log transport remain **disabled** (Option C scope trim): `aof-hostd` redirects managed child stdout/stderr to `os.devnull` with zero local log file persistence or upload, companion/viewer local-log HTTP routes are not mounted (`404`), `CompanionCommandRuntimeProvider.logs()` returns `501 LOCAL_LOGS_DISABLED`, and the Console renders zero local-log viewer actions. Official Jenkins CI/CD `Journal` logs (`/api/v1/runs/{run_id}/logs/stream`), evaluation evidence, quality gates, and release workflows remain completely unchanged.

## Eval Datasets, Eval Runs and Quality Gates

| Method and path | Request and behavior | Success and specific failures |
|---|---|---|
| GET /datasets | Optional project_id. | 200 page of Eval Dataset. |
| POST /datasets | {project_id,name,sensitivity_level,allow_external_llm?}. Egress defaults false. | 201 Eval Dataset. 409 duplicate name. |
| POST /datasets/{id}/versions/import | {version_tag,cases:[CaseInput]}. Validate all cases, compute canonical content hash and freeze atomically. | 201 Dataset Version. Same tag and hash returns 200 existing version, different hash returns 409. |
| GET /datasets/{id}/versions/{ver}/export | ver is the URL-encoded version_tag. Return logical import document sorted by case_key. | 200 application/json {version_tag,cases}. ETag is quoted content_sha256. |
| GET /eval-runs | Optional project_id, pipeline_run_id, dataset_version_id, status. | 200 page of Eval Run. |
| GET /eval-runs/{id} | Load aggregate and metadata. | 200 Eval Run. |
| GET /eval-runs/{id}/cases | Optional status, review_status. Join Eval Case through Dataset Version. | 200 page of {case_key,result}, result is Case Result. |
| PATCH /eval-runs/{id}/cases/{case_id} | Operator. {review_status}, in `UNREVIEWED`, `ACCEPTED`, `DISMISSED`. Record human review decision and Audit Entry. | 200 Case Result. |
| POST /eval-runs/{id}/promote-failures **K** | {case_result_ids,dataset_id,base_version_tag,version_tag}. Require unique FAIL/ERROR results, same Project. Copy base cases then add selected source cases using original expectations. Deduplicate identical case keys/content, reject conflicting definitions. | 201 new immutable Dataset Version. 409 conflicting key or version tag. |
| GET /projects/{id}/quality-gate-policy | Latest revision. | 200 Quality Gate Policy. |
| PUT /projects/{id}/quality-gate-policy | Admin. {expected_revision,enabled,block_warning,rules}. Validate and append revision atomically. Enabled policies require at least one rule (empty enabled rules rejected with `422` and evaluated as `ERROR / EMPTY_POLICY`). | 200 Quality Gate Policy. 409 stale revision, 422 empty enabled rules. |
| GET /runs/{run_id}/gate-decision | Immutable verdict, Comparability, Baseline reference, rule outcomes and error classification. | 200 {decision,waiver}, waiver nullable. 404 before decision. |
| POST /runs/{run_id}/gate-waiver **K** | Human admin. {reason}, trimmed nonempty. Record verified actor and server timestamp atomically with audit. | 201 Gate Waiver. 409 absent decision, existing waiver or verdict outside FAIL/WARNING. |
| GET /projects/{id}/compare?base_run_id=...&target_run_id=... | Both IDs identify Eval Runs in this Project. Compare content hash and evaluator configuration before calculating target minus base. | 200 {base_run_id,target_run_id,comparability,reason,metrics:[{name,base,target,delta}]}. Nullable decimal values, null deltas unless DIRECT with measured pair. |

CaseInput has exactly case_key, category, tags_json (unique string array), is_critical (boolean), input_json, expected_output_json, expected_tools_json and expected_contexts_json. The last three accept null. Expected tools is an ordered array of {name,arguments}. Expected contexts is an array of relevant document IDs. Require unique nonempty case keys, ≤10,000 cases and ≤32 MiB decoded body. Store zero-case versions honestly and classify evaluation against one as ERROR. Dataset egress applies to worker evaluations and diagnostics, including derived evidence.

Rules are an ordered array of {id,source,metric,comparison,threshold,severity}. IDs are distinct strings. Source is TEST, EVAL or BASELINE_DELTA. TEST metrics name fields in the test summary. EVAL and BASELINE_DELTA select keys in aggregate metrics_json or measured Eval Run latency/cost columns. Comparison is GE or LE. A rule passes when the measured value meets the inclusive bound. Severity is BLOCK or WARN. For multi-trial or multi-dataset pipelines pin the gate input in eval stage parameters by dataset_version_id, evaluator_type, eval_config_hash and trial_index. An absent or ambiguous required binding produces ERROR. Each rule result records {id,observed,threshold,outcome,reason}, outcome PASS, FAIL, WARNING or ERROR. Store decimal thresholds and deltas exactly. GateEngine applies the precedence and Comparability rules in the [data model](data-model.md#evaluation-and-quality-gate). Missing evidence never silently waives a required check.

## Deployment Environments, Releases and diagnostics

| Method and path | Request and behavior | Success and specific failures |
|---|---|---|
| GET /projects/{id}/environments | Scope by Project. | 200 page of Deployment Environment. |
| POST /projects/{id}/environments | Admin. `{name,require_manual_approval,protection_level?,minimum_evidence_trust?,require_evaluation?,allow_skipped_gate?,deploy_mode?,target_type?,compose_file?,entry_service?,container_port?,probe_mode?,health_path?,ready_path?,env_vars?,allowed_bind_prefixes?,ssh_host?,ssh_port?,ssh_user?,ssh_credential_id?,ssh_known_hosts?,remote_deploy_dir?}`. Enforces `prod`/`production` -> `PROTECTED` + `require_manual_approval=true`, `NOT (require_evaluation AND allow_skipped_gate)`, and seals `env_vars` (`dict[str,str]`) into `SecretProvider` (`kind="env_bundle"`), returning only `env_keys` + `********` mask. | 201 Deployment Environment. 409 duplicate, 422 invalid protection or config. |
| PATCH /environments/{id} | Admin. `{version_no, ...}` updates protection policy (`protection_level`, `minimum_evidence_trust`, `require_evaluation`, `allow_skipped_gate`; promoting `STANDARD -> PROTECTED` defaults `allow_skipped_gate=false`), probe paths, `container_port`, `compose_file`, `entry_service`, `allowed_bind_prefixes`, SSH target settings, or rotates/merges encrypted `env_vars`. | 200 Deployment Environment. 409 STALE_VERSION or ENVIRONMENT_LOCKED, 422 invalid policy/config. |
| GET /projects/{id}/releases | Optional environment_id, status. | 200 page of Release. |
| POST /projects/{id}/releases **K** | `{environment_id,pipeline_run_id,image_tag?,image_digest?}`. In `MANAGED_IMAGE` mode requires `image_tag` & byte-verified OCI `image_digest`; in `REPO_COMPOSE` mode pins `compose_content_sha256` from the immutable Git commit and derives `repo-compose:<commit_sha[:12]>` & canonical commit+compose bundle SHA-256 when omitted. Requires `SUCCEEDED` or `WAIVED` Pipeline Run passing `validate_execution_authority` and freezes immutable environment/authorization snapshots. | 202 Release (PENDING_APPROVAL or DEPLOYING). 409 ENVIRONMENT_LOCKED or GATE_BLOCKED. |
| GET /releases/{id} | Poll approval, execution and health verification. | 200 Release. |
| POST /releases/{id}/approve **K** | Human admin. `{version_no}`. Require `PENDING_APPROVAL`, verify immutable environment/authorization snapshots and stored artifact/compose integrity (failing closed on `AUTHORIZATION_DRIFT`), recheck gates, atomically acquire the mutex and persist `approved_by` before dispatch. | 202 Release. 409 invalid state, stale version, `AUTHORIZATION_DRIFT`, or `ENVIRONMENT_LOCKED`. |
| POST /releases/{id}/rollback **K** | Empty object. Path identifies Release being rolled back. Select `current_healthy_release_id` if different, otherwise the most recently finished prior `HEALTHY` Release in that environment (id descending breaks ties). Verify that the subject still identifies the deployed image and is `HEALTHY` or `DEGRADED`. Pin verified target image/compose digest, recheck delivery authorization, acquire same mutex and apply environment approval policy. | 202 new Release with `is_rollback` true and `rollback_target_release_id`. 409 `ENVIRONMENT_LOCKED`, `GATE_BLOCKED` or `NO_HEALTHY_TARGET`. |
| POST /releases/{id}/recover **K** | Human admin. `{version_no,reason,confirm_quiescent:true}`. Audited manual recovery for an unresolved legacy/controller-unbound deployment stuck in `DEPLOYING` (`-> FAILED`) or `VERIFYING_HEALTH` (`-> DEGRADED -> FAILED`). Atomically transitions the release, clears the environment mutex lock, and records `release.admin_recovered`. | 202 Release (`FAILED`). 403 non-admin or machine principal, 409 invalid state or stale version, 422 `confirm_quiescent` false or invalid reason. |
| GET /runs/{run_id}/diagnostics | Read existing reports newest first. | 200 page of Diagnostic Report. |
| POST /runs/{run_id}/diagnostics | {eval_run_id?,use_model?}. Verify Eval Run belongs to Pipeline Run. Build facts from stored redacted evidence. Default use_model false. If requested, validate model configuration and all dataset egress permissions before calling model outside a transaction. | 201 Diagnostic Report. 403 EGRESS_DENIED, 503 requested model unavailable. |
| PATCH /diagnostics/{id}/feedback | Operator. {feedback_status,feedback_note?}, status in `HELPFUL`, `UNHELPFUL`. Persist human diagnostic feedback and Audit Entry. | 200 Diagnostic Report. |

Recheck protected-stage authorization immediately before execution. A missing decision, ERROR, or unwaived FAIL or policy-protected WARNING blocks delivery. Rollback uses the target's commit-tagged image pinned by verified digest. Health verification and volume-preserving deployment run on the Execution Plane. Keep evidence facts separate from diagnostic hypotheses. Unknown root cause and confidence are null.
