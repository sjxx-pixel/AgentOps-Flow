# Portable data model

## Physical schema notation

Use SQLAlchemy 2.x with SQLite in Developer edition and PostgreSQL-compatible DDL. Alembic is the exclusive schema writer. Enable SQLite foreign keys on every connection and configure Alembic with `render_as_batch=True`. Exercise migration up/down and constraint enforcement on both engines. Store UTC instants, normalize on bind and restore UTC awareness on SQLite reads.

| Symbol | SQLAlchemy type or expansion |
|---|---|
| ID | String(36), canonical lowercase hyphenated UUID |
| S(n), T, I, B | String(n), Text, Integer, Boolean |
| TS, N, J | DateTime(timezone=True), Numeric(12, 6), standard JSON |
| H, SHA | String(64), lowercase hex. H is SHA-256. SHA is a full Git SHA (40 or 64 hex digits). |
| ? | nullable, SQL NULL. JSON null inside documents is explicit. |
| →table | ID foreign key to table.id, subject to ownership rule below |
| U(...), X(...), C(...) | UniqueConstraint, additional nonunique Index, CheckConstraint |
| V | version_no I default 1, C(version_no >= 1), mapper version_id_col |

Each row below expands to **id ID primary key** (application-generated UUID) and **created_at TS** (UTC insertion instant), plus all listed columns. All columns are required unless suffixed with `?`. Defaults apply only where stated. Each table except the Workspace root additionally has **workspace_id ID →workspaces** and **U(workspace_id,id)**, the unique composite lookup index and composite FK target. The root's id is the ownership key. Users are Workspace-local identities, with independent records in each Workspace. Membership supplies the effective role. A Workspace row carries local integration settings to avoid global configuration.

Every arrow to an owned table expands to a composite ForeignKeyConstraint from (workspace_id, column) to (workspace_id, id). Use explicit names `pk_<table>`, `fk_<table>_<column>`, `uq_<table>_<columns>`, `ix_<table>_<columns>` and `ck_<table>_<rule>`. For identifiers over 63 ASCII characters, use the first 54 characters, an underscore and the first eight hex digits of SHA-256 of the full name. Use restrictive deletes. Declare cyclic nullable back-references (`projects.baseline_eval_run_id`, `stage_executions.log_artifact_id`, `deployment_environments.locked_by_release_id`, `deployment_environments.current_healthy_release_id`) with SQLAlchemy `use_alter=True` and attach them via Alembic `batch_alter_table` after both tables exist so `Base.metadata` topological ordering never raises `CircularDependencyError`. Application-level same-Project and lineage checks below supplement these database constraints. Each query, join, mutation, lookup and uniqueness recovery begins with AccessContext.workspace_id. Workspace root lookup uses id = ctx.workspace_id.

Transactions validate role, reference ownership, allowed transitions and expected versions. ORM updates to the five V aggregates predicate on the old version and increment on flush. Stale writes produce conflict. Bulk writes must supply the same predicate and increment. Never hold a Session transaction or mutex *database lock* over external HTTP. Commit intent, call the adapter outside the transaction, then commit its observed result and Audit Entry. The durable environment owner survives these transaction boundaries.

## Governance

The provisioning transaction inserts the Workspace root first. Local login looks up (workspace_id, identity_provider, subject) in the requested scope. After verification, the users.id is the Principal identifier used in membership, approval and audit references. Provision scoped machine identities through the same ownership model. Record failed unauthenticated attempts without an attributable Principal in the redacted security log.

| Table | Additional columns | Additional constraints and indexes |
|---|---|---|
| workspaces | slug S(80), name S(160), jenkins_settings_json J, model_settings_json J | U(slug). Settings initially empty objects. Only endpoint, nonsecret options and same-Workspace Credential references allowed. |
| users | subject S(200), display_name S(160), password_hash T?, identity_provider S(40), enabled B | U(workspace_id,identity_provider,subject). Local identities require salted password hash. |
| workspace_memberships | user_id →users, role S(20) | U(workspace_id,user_id), C(role IN viewer, operator, admin) |
| credentials | name S(160), kind S(40), ciphertext T, key_version S(64), updated_at TS | U(workspace_id,name). Base64 authenticated ciphertext includes nonce and authentication tag. |
| audit_entries | actor_id →users, operation S(100), resource_type S(80), resource_id ID?, correlation_id ID, details_json J | X(workspace_id,created_at,id), X(workspace_id,correlation_id). Append only. Background reconciliation uses an installation-provisioned machine Principal. |
| idempotency_records | operation S(100), idempotency_key S(128), request_hash H, resource_id ID, response_status I, response_json J | U(workspace_id,operation,idempotency_key). Store original safe acceptance response atomically with intent. Hash canonical body, path, method and Principal. |

## Projects and CI

| Table | Additional columns | Additional constraints and indexes |
|---|---|---|
| projects | slug S(80), name S(160), status S(16) default 'ACTIVE', provider S(40), repository_url T, default_branch S(255), credential_id →credentials?, webhook_credential_id →credentials?, webhook_branch_filter S(255)?, webhook_blueprint_id →pipeline_blueprints?, auto_deploy_environment_id →deployment_environments?, stack_profile_json J?, stack_overrides_json J, baseline_eval_run_id →eval_runs?, V | U(workspace_id,slug), C(status in ACTIVE, ARCHIVED). Archived Projects reject new runs and releases. Baseline, webhook blueprint, and auto-deploy environment must belong to this Project. Empty overrides initially. |
| pipeline_blueprints | project_id →projects, revision I, stage_config_json J, schedule_cron S(100)?, poll_scm_cron S(100)?, template_version S(64), rendered_jenkinsfile T, existing_jenkinsfile_mode S(16), V | U(workspace_id,project_id,revision), C(revision >= 1), C(existing_jenkinsfile_mode in GENERATED, EXISTING). |
| pipeline_runs | project_id →projects, blueprint_id →pipeline_blueprints, policy_id →quality_gate_policies, baseline_eval_run_id →eval_runs?, cancel_requested_at TS?, retry_of_run_id →pipeline_runs?, client_run_token ID, commit_sha SHA?, branch S(255), parameters_json J, status S(24), external_queue_id S(128)?, external_build_number I?, trigger_type S(16), test_summary_json J?, queued_at TS?, started_at TS?, finished_at TS?, V | U(workspace_id,client_run_token), X(workspace_id,project_id,created_at,id), X(workspace_id,status), C(trigger_type in MANUAL, SCHEDULED, SCM_POLL, WEBHOOK, RETRY), C(status in run states below) |
| stage_executions | pipeline_run_id →pipeline_runs, stage_key S(80), ordinal I, status S(24), started_at TS?, finished_at TS?, log_artifact_id →artifacts? | U(workspace_id,pipeline_run_id,stage_key), U(workspace_id,pipeline_run_id,ordinal), C(ordinal >= 0), C(status in PENDING, RUNNING, SUCCEEDED, FAILED, SKIPPED, CANCELED, ERROR) |
| artifacts | project_id →projects, pipeline_run_id →pipeline_runs?, stage_execution_id →stage_executions?, name S(255), media_type S(120), storage_key T, content_sha256 H, size_bytes BigInteger | X(workspace_id,pipeline_run_id), X(workspace_id,content_sha256), C(size_bytes >= 0) |

Saving stage config creates a new revision and freezes all fields used for execution. EXISTING pins reviewed repository Jenkinsfile content to the resolved commit. A new Pipeline Run pins its Project's revision and full SHA before dispatch. Unavailable historical commit metadata is NULL. A retry creates a new intent, token and Pipeline Run using the pinned revision. The status CHECK admits CREATED, TRIGGERING, QUEUED, RUNNING, GATE_EVALUATING, SUCCEEDED, FAILED, ABORTED, SYNC_ERROR, GATE_BLOCKED and WAIVED. Apply the edges and evidence guards in the [execution model](execution-model.md#pipeline-run-transitions). Replay missed forward observations in order, leaving unknown timings NULL. An external cancel request alone does not prove cancellation. Only state-machine methods persist transitions. Duplicate observations are no-ops.

## Evaluation and Quality Gate

| Table | Additional columns | Additional constraints and indexes |
|---|---|---|
| eval_datasets | project_id →projects, name S(160), sensitivity_level S(16), allow_external_llm B default false | U(workspace_id,project_id,name), C(sensitivity_level in PUBLIC, INTERNAL, RESTRICTED) |
| eval_dataset_versions | dataset_id →eval_datasets, version_tag S(80), content_sha256 H, case_count I, critical_case_count I | U(workspace_id,dataset_id,version_tag), X(workspace_id,dataset_id,content_sha256), C(0 <= critical_case_count AND critical_case_count <= case_count) |
| eval_cases | dataset_version_id →eval_dataset_versions, case_key S(160), category S(80), tags_json J, is_critical B, input_json J, expected_output_json J?, expected_tools_json J?, expected_contexts_json J? | U(workspace_id,dataset_version_id,case_key) |
| eval_runs | project_id →projects, pipeline_run_id →pipeline_runs, commit_sha SHA?, dataset_version_id →eval_dataset_versions, prompt_version S(160)?, evaluator_type S(80), evaluator_version S(80), eval_config_hash H, model_config_json J?, env_fingerprint_json J?, trial_index I, total_trials I, metrics_json J?, p50_latency_ms N?, p95_latency_ms N?, prompt_tokens I?, completion_tokens I?, estimated_cost_usd N?, status S(16), failure_reason T?, report_sha256 H? | U(workspace_id,pipeline_run_id,dataset_version_id,evaluator_type,eval_config_hash,trial_index), X(workspace_id,project_id,created_at,id), C(1 <= trial_index AND trial_index <= total_trials), C(status in PENDING, RUNNING, COMPLETED, ERROR) |
| eval_case_results | eval_run_id →eval_runs, case_id →eval_cases, input_hash H, status S(16), actual_output_artifact_id →artifacts?, metric_scores_json J, actual_tools_json J?, latency_ms N?, tokens I?, cost_usd N?, failure_reason T?, evidence_json J?, review_status S(16) | U(workspace_id,eval_run_id,case_id), C(status in PASS, FAIL, ERROR, SKIPPED), C(review_status in UNREVIEWED, ACCEPTED, DISMISSED) |
| quality_gate_policies | project_id →projects, revision I, rules_json J, enabled B, block_warning B default false | U(workspace_id,project_id,revision), C(revision >= 1). New revision per edit. |
| quality_gate_decisions | pipeline_run_id →pipeline_runs, policy_id →quality_gate_policies, eval_run_id →eval_runs?, baseline_eval_run_id →eval_runs?, verdict S(16), comparability S(16), rule_results_json J, error_classification S(80)? | U(workspace_id,pipeline_run_id), C(verdict in PASS, FAIL, WARNING, SKIPPED, ERROR), C(comparability in DIRECT, LIMITED, INCOMPATIBLE, NO_BASELINE) |
| gate_waivers | decision_id →quality_gate_decisions, actor_id →users, reason T | U(workspace_id,decision_id), C(length(reason) > 0). created_at is the override timestamp. |

Apply named nonnegative checks to each available latency, token count and cost column. Persist exact Decimal quantities, including decimal strings within JSON policy thresholds. Use Numeric(12, 6) for relational scores, thresholds, precise latency and money. Reject overflow and nonfinite numbers. Preserve unknowns as NULL. Imported cases must belong to the bound Dataset Version and linked artifacts to the same Project and Pipeline Run. Publish immutable versions and case sets atomically. Compute content_sha256 on UTF-8 RFC 8785 canonical JSON of the array of import case objects (API field names), sorted by case_key in UTF-8 byte order. Hash input_json with the same canonical encoding. Hash evaluator configuration including evaluator identity/version, model settings, prompt version, trial configuration and metric definitions, excluding secrets and runtime timestamps.

GateEngine uses only a pinned policy revision, test and evaluation evidence, and the recorded Baseline. Select the latest policy at Pipeline Run creation and persist its ID on the run (`policy_id →quality_gate_policies`, required, same Project). Provision an initial disabled revision when registering a Project. Capture the nullable Baseline ID on the run (`baseline_eval_run_id →eval_runs?`) at the same time. Disabled policy gives SKIPPED. For an enabled policy, missing required report, evaluator crash, empty dataset, unavailable required model or uncomputable required metric yields ERROR. A blocking rule violation yields FAIL, an advisory violation WARNING, otherwise PASS. Apply precedence ERROR > FAIL > WARNING > PASS. Store immutable rule results and Gate Decision. Protected stages require a decision, block FAIL, ERROR and policy-protected WARNING, and honor a recorded Gate Waiver only for FAIL or WARNING. ERROR is non-waivable.

NO_BASELINE records absence. DIRECT requires the same Project, matching content_sha256 and eval_config_hash. LIMITED requires matching dataset content with differing evaluator settings. INCOMPATIBLE covers differing dataset content. Return side-by-side observations for LIMITED or INCOMPATIBLE, and compute deltas only for DIRECT with both operands available. Missing required relative evidence yields ERROR. Preserve the original decision on waiver and append an Audit Entry in the same transaction.

## Delivery and diagnostics

| Table | Additional columns | Additional constraints and indexes |
|---|---|---|
| deployment_environments | project_id →projects, name S(80), deploy_mode S(24) default 'MANAGED_IMAGE', target_type S(24) default 'LOCAL_COMPOSE', compose_file S(255) default 'docker-compose.yml', entry_service S(120)?, container_port I default 8080, probe_mode S(16) default 'HTTP', health_path S(255) default '/health', ready_path S(255)?, env_credential_id →credentials?, allowed_bind_prefixes_json J default '[]', ssh_host S(255)?, ssh_port I default 22, ssh_user S(120)?, ssh_credential_id →credentials?, ssh_known_hosts T?, remote_deploy_dir S(512)?, locked_by_release_id →releases?, locked_until TS?, current_healthy_release_id →releases?, require_manual_approval B, compose_project_name S(80), V | U(workspace_id,project_id,name), U(compose_project_name), C(both lock fields NULL or both present), C(deploy_mode in MANAGED_IMAGE, REPO_COMPOSE), C(target_type in LOCAL_COMPOSE, REMOTE_SSH_COMPOSE), C(probe_mode in HTTP, TCP), C(container_port between 1 and 65535), C(ssh_port between 1 and 65535). Compose names are installation-unique to isolate volumes. |
| releases | project_id →projects, environment_id →deployment_environments, pipeline_run_id →pipeline_runs, commit_sha SHA, image_tag S(255), image_digest H, client_run_token ID, is_rollback B, rollback_target_release_id →releases?, rollback_of_release_id →releases?, status S(24), health_check_json J?, approved_by →users?, started_at TS?, finished_at TS?, V | U(workspace_id,client_run_token), X(workspace_id,environment_id,created_at,id), C(both rollback references present when is_rollback, otherwise both NULL), C(status in release states below) |
| diagnostic_reports | pipeline_run_id →pipeline_runs, eval_run_id →eval_runs?, facts_json J, hypotheses_json J, root_cause_category S(80)?, confidence N?, recommended_fixes_json J, suggested_cases_json J, feedback_status S(16) default 'UNRATED', feedback_note T? | X(workspace_id,pipeline_run_id,created_at,id), C(confidence between 0 and 1 when present), C(feedback_status in UNRATED, HELPFUL, UNHELPFUL) |

The status CHECK admits PENDING_APPROVAL, ACQUIRING_LOCK, DEPLOYING, VERIFYING_HEALTH, HEALTHY, DEGRADED, ROLLING_BACK, ROLLED_BACK and FAILED. Apply the [Release transitions and mutex guards](execution-model.md#release-transitions-and-mutex). Reject a busy environment with 409 even on a request requiring approval. Otherwise persist PENDING_APPROVAL for human review. At approval, or at acceptance when approval is unnecessary, advance through ACQUIRING_LOCK and claim by versioned compare-and-swap before dispatch. Set a 60-second lease and renew every 20 seconds while owned. Expiry prompts reconciliation and fencing before owner-checked clearance. HEALTHY updates current_healthy_release_id in the same commit. On Rollback, link a distinct rollback Release to the affected Release via rollback_of_release_id and the verified healthy image source via rollback_target_release_id. At dispatch, atomically transition the affected Release to ROLLING_BACK and acquire or transfer the mutex to the rollback Release. On verified restoration, set the affected Release to ROLLED_BACK, the rollback Release to HEALTHY and advance the healthy pointer together. On definitive recovery failure record FAILED with evidence. Automatic recovery follows the same owner checks. Reuse the Compose project and preserve persistent volumes.

## Evaluation result wire contract

EvalProvider consumes the scheduled binding from the Control Plane. The trusted worker wrapper supplies the run metadata to the evaluator and registers actual-output artifacts before final import. A custom script can supply null for an unavailable artifact. Never accept a filesystem path in place of an artifact ID.

Version 1 accepts UTF-8 `application/json` with exactly `{"schema_version":1,"run":Run,"cases":[Case,...]}` or `application/x-ndjson` with one `{"schema_version":1,"type":"run","run":Run}` line followed by one `{"type":"case","case":Case}` per result, terminated by LF. These are equivalent encodings. The following grammar lists **every required key**. A question mark on a type permits explicit null. Reject missing/unknown keys, duplicate keys, duplicate cases, invalid types and nonfinite numbers. JSON means arbitrary canonicalizable JSON. Object means JSON object. Decimal means a base-ten JSON string matching `^-?(0|[1-9][0-9]{0,5})([.][0-9]{1,6})?$`. Counts are nonnegative JSON integers. UUID and hashes follow the physical schema.

```text
Run = {
  pipeline_run_id: UUID, commit_sha: SHA?, dataset_version_id: UUID,
  prompt_version: string?, evaluator_type: string, evaluator_version: string,
  eval_config_hash: H, model_config_json: Object?, env_fingerprint_json: Object?,
  trial_index: positive integer, total_trials: positive integer,
  metrics_json: MetricMap?, p50_latency_ms: Decimal?, p95_latency_ms: Decimal?,
  prompt_tokens: count?, completion_tokens: count?, estimated_cost_usd: Decimal?,
  status: "COMPLETED" | "ERROR", failure_reason: string?
}
Case = {
  case_key: string, input_hash: H, status: "PASS" | "FAIL" | "ERROR" | "SKIPPED",
  actual_output_artifact_id: UUID?, metric_scores_json: MetricMap,
  actual_tools_json: [ToolCall,...]?, latency_ms: Decimal?, tokens: count?,
  cost_usd: Decimal?, failure_reason: string?, evidence_json: Object?
}
ToolCall = {name: string, arguments: Object, result: JSON}
MetricMap = {metric_name: Decimal | null, ...}
```

Use exact case-sensitive metric names. Register `ExactMatch`, `IntentAccuracy`, `TaskCompletionRate`, `MultiTurnConsistency`, `Recall@K` (replace K with the positive cutoff, e.g. `Recall@5`), `MRR`, `ContextPrecision`, `ContextRecall`, `Faithfulness`, `AnswerRelevancy`, `ToolSelectionAccuracy`, `ToolArgumentAccuracy`, `ToolSequenceMatch` and `SafetyPass`. All range from 0 to 1 with larger better. ExactMatch, ToolSequenceMatch and SafetyPass are binary per case. A configured custom metric uses `custom.<name>` with range, direction and aggregation pinned in evaluator configuration. For standard metrics the run score is the arithmetic mean of measured cases, rounded half-even to six decimal places. Report null when no values exist. A required metric with missing required case coverage is uncomputable for gating. P50 and P95 are nearest-rank percentiles of measured milliseconds. Token and cost totals are null if any contributing amount is unknown.

Limit an import to 32 MiB decoded and 10,000 cases. Match the header to the scheduled binding and validate trial bounds and all nonnegative resource measures. Resolve case_key inside the bound version, verify input_hash and artifact ownership. Persist review_status = UNREVIEWED. COMPLETED covers every expected case exactly once. ERROR may contain a verified subset and requires failure_reason. Require a reason on each FAIL, ERROR or SKIPPED case. Unavailable output, metadata, evidence and expense use null, including commit_sha and prompt_version. Strip secrets from evidence and tool payloads before persistence. A malformed or missing report marks the scheduled Eval Run ERROR with a safe reason and no partial imports. Canonicalize the decoded envelope with cases sorted by case_key before hashing. Commit header, results and hash atomically. Identical replay returns the existing import. A different report for that binding is a conflict.
