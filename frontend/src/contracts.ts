export interface Page<T> { items: T[]; total: number; page: number; page_size: number }
export interface Workspace { id: string; name: string }
export interface Credential { id: string; name: string; kind: string; mask: '********' }
export interface Dependency { name: string; status: string; checked_at: string }
export interface AuditEntry {
  id: string; created_at: string; operation: string; resource_type: string
  resource_id: string | null; correlation_id: string; actor_id: string
}
export type Provider = 'github' | 'gitee' | 'gitlab' | 'gitea' | 'generic_git' | 'local'
export type SourceKind = 'LOCAL_ONLY' | 'GIT_BOUND'
export const gitHttpCredentialKinds = ['git', 'github', 'gitee', 'gitlab', 'gitea'] as const
export const gitSshCredentialKinds = ['git_ssh'] as const
export function isSshGitUrl(url?: string | null): boolean {
  const raw = (url ?? '').trim()
  if (!raw) return false
  return raw.toLowerCase().startsWith('ssh://') || /^[^/\s:@]+@[^/\s:]+:.+/.test(raw)
}
export type SourceSnapshotOrigin = 'HOSTD_LOCAL' | 'ARCHIVE_UPLOAD'
export interface SourceSnapshot {
  id: string
  workspace_id?: string
  project_id: string
  artifact_id?: string | null
  origin: SourceSnapshotOrigin
  content_sha256: string
  size_bytes: number
  file_count: number
  label: string | null
  metadata_json?: Record<string, unknown>
  archive_purged_at?: string | null
  created_by?: string | null
  created_at: string
}
export interface CaptureLocalSnapshotResponse {
  command_id: string
  project_id: string
  binding_id: string
  host_id: string
  client_run_token: string
  status: string
  expires_at: string
}
export interface GitSettings {
  allowed_hosts: string[]
  allow_insecure_http_hosts: string[]
  ssh_known_hosts: string | null
  ca_bundle_pem: string | null
}
export interface Project {
  id: string; slug: string; name: string; provider: Provider | null; repository_url: string | null
  default_branch: string | null; credential_id: string | null; version_no: number; status: 'ACTIVE' | 'ARCHIVED'
  source_kind?: SourceKind
  webhook_credential_id?: string | null; webhook_branch_filter?: string | null
  webhook_blueprint_id?: string | null; auto_deploy_environment_id?: string | null
  baseline_eval_run_id?: string | null
}
export interface ProjectDeletionBlocker {
  code: string
  count: number
  message: string
}
export interface ProjectDeletionPreview {
  project_id: string
  project_name: string
  project_slug: string
  project_status: 'ACTIVE' | 'ARCHIVED'
  version_no: number
  can_delete: boolean
  has_business_history: boolean
  confirmation_mode: 'NORMAL' | 'PROJECT_NAME'
  impact_digest: string
  counts: Record<string, number>
  preserved_shared_resources: string[]
  blockers: ProjectDeletionBlocker[]
  warnings: ProjectDeletionBlocker[]
}
export interface ArtifactCleanupSummary {
  cleaned: number
  shared_preserved: number
  already_missing: number
  failed: number
  deferred: number
}
export interface ProjectDeletionResult {
  deleted: true
  project_id: string
  project_slug: string
  project_name: string
  has_business_history: boolean
  deleted_counts: Record<string, number>
  artifact_cleanup: ArtifactCleanupSummary
}
export interface Branch { name: string; head_sha: string }
export interface Commit { sha: string; subject: string; committed_at: string }
export const stackFields = ['languages', 'frameworks', 'package_managers', 'test_runners', 'container_manifests', 'compose_files', 'compose_services'] as const
export type StackArrayKey = typeof stackFields[number]
export type StackValues = Record<StackArrayKey, string[]> & {
  detected_port?: number; container_port?: number; entry_service?: string | null
}
export interface StackProfile {
  commit_sha: string | null
  detected: (StackValues & { evidence: { field: string; value: string; path: string }[]; truncated: boolean }) | null
  effective: StackValues
  overrides: Partial<Record<StackArrayKey, string[]>> & { container_port?: number; entry_service?: string }
  version_no: number
}
export const stageKeys = ['checkout', 'dependency_setup', 'lint', 'unit_tests', 'integration_tests', 'eval', 'gate', 'build_image', 'deploy_test', 'smoke', 'manual_approval', 'deploy', 'health_check', 'rollback'] as const
export interface StageInput { key: typeof stageKeys[number]; enabled: boolean; parameters: Record<string, unknown> }
export interface BlueprintInput {
  existing_jenkinsfile_mode: 'GENERATED' | 'EXISTING'
  stages: StageInput[]
  schedule_cron?: string | null
  poll_scm_cron?: string | null
  commit_sha?: string | null
  branch?: string
  source_snapshot_id?: string | null
}
export interface Preview {
  rendered_jenkinsfile: string; template_version: string; existing_jenkinsfile_detected?: boolean; commit_sha?: string | null; source_snapshot_id?: string | null
}
export interface Blueprint extends Preview {
  id: string; revision: number; stage_config_json: StageInput[] | { stages: StageInput[]; commit_sha?: string }
  existing_jenkinsfile_mode: BlueprintInput['existing_jenkinsfile_mode']
  schedule_cron: string | null; poll_scm_cron: string | null; commit_sha?: string | null
}
export const runStatuses = ['CREATED', 'TRIGGERING', 'QUEUED', 'RUNNING', 'GATE_EVALUATING', 'SUCCEEDED', 'FAILED', 'GATE_BLOCKED', 'ABORTED', 'SYNC_ERROR', 'WAIVED'] as const
export type RunStatus = typeof runStatuses[number]
export const terminal = new Set<RunStatus>(['SUCCEEDED', 'FAILED', 'GATE_BLOCKED', 'ABORTED', 'SYNC_ERROR', 'WAIVED'])
export interface Run {
  id: string; project_id: string; status: RunStatus; blueprint_id: string; version_no: number
  branch: string; commit_sha: string | null; trigger_type: string; created_at: string
  started_at: string | null; finished_at: string | null; cancel_requested_at: string | null
  external_build_number?: number | null
  source_snapshot_id?: string | null
  source_kind?: 'GIT' | 'SNAPSHOT'
  failure_reason?: string | null
}
export interface Stage {
  stage_key: string; status: string; started_at: string | null; finished_at: string | null
}
export interface RunDetail { run: Run; stages: Stage[] }
export interface TestSummary { passed: number; failed: number; skipped: number; errors: number; duration_ms: string | null }
export const sensitivityLevels = ['PUBLIC', 'INTERNAL', 'RESTRICTED'] as const
export interface Dataset {
  id: string; project_id: string; name: string; sensitivity_level: typeof sensitivityLevels[number]; allow_external_llm: boolean
}
export interface DatasetVersion {
  id: string; version_tag: string; content_sha256: string; case_count: number; critical_case_count: number
  approval_manifest_json?: Record<string, unknown> | null
}
export type Measurements = Record<string, string | number | null>
export interface MetricStats {
  count: number; mean: string | number | null
  stddev?: string | number | null; min?: string | number | null; max?: string | number | null
}
export interface TrialStats { total_trials: number; metrics: Record<string, MetricStats> }
export const evalProviderIds = ['deterministic', 'deepeval', 'promptfoo'] as const
export type EvalProviderId = typeof evalProviderIds[number]
export type EngineVersionSource = 'pinned_default' | 'user_override'
export const promptfooSuites = ['blackbox_e2e', 'redteam_prompt_injection', 'redteam_pii', 'redteam_jailbreak'] as const
export type PromptfooSuite = typeof promptfooSuites[number]
export const sutProtocols = ['auto', 'json', 'sse'] as const
export type SutProtocol = typeof sutProtocols[number]
export interface SutSseConfig {
  delta_events?: string[]
  done_events?: string[]
  error_events?: string[]
  text_path?: string
  final_output_path?: string
  contexts_path?: string
  context_text_field?: string
  tools_path?: string
  usage_path?: string
  done_sentinel?: string
  session_id_field?: string
}
export const SEMVER_PATTERN = /^(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})$/
export interface EvalEngineConfig {
  provider: EvalProviderId
  enabled: boolean
  version?: string | null
  metrics?: string[]
  config?: Record<string, unknown>
}
export interface EngineExecutionBlock {
  provider: EvalProviderId
  version: string
  version_source: EngineVersionSource
  status: 'COMPLETED' | 'ERROR' | 'SKIPPED'
  config_sha256: string
  failure_reason?: string | null
}
export interface EngineCaseResult {
  status: 'PASS' | 'FAIL' | 'ERROR' | 'SKIPPED'
  metrics?: Measurements | null
  findings?: Record<string, unknown>[]
  failure_reason?: string | null
}
export interface EvalRun {
  id: string; project_id: string; pipeline_run_id: string; commit_sha: string | null
  evaluator_type: string; status: 'PENDING' | 'RUNNING' | 'COMPLETED' | 'ERROR'; metrics_json: Measurements | null
  p95_latency_ms: string | null; prompt_tokens: number | null; completion_tokens: number | null
  estimated_cost_usd: string | null; failure_reason: string | null
  trial_index?: number; total_trials?: number; trial_stats_json?: TrialStats | null
  cache_source_eval_run_id?: string | null; cache_status?: 'HIT' | 'MISS' | 'BYPASS' | 'DISABLED' | null
  origin?: 'LEGACY' | 'MANUAL_IMPORT' | 'REPOSITORY_RUNNER' | 'PLATFORM_RUNNER' | 'CACHE'
  trust_level?: 'UNVERIFIED' | 'SELF_REPORTED' | 'OBSERVED' | 'ATTESTED'
  integrity_status?: 'UNKNOWN' | 'VERIFIED' | 'FAILED'
  integrity_reasons_json?: string[] | null
  metric_registry_version?: string | null
  sut_artifact_sha256?: string | null
  engines_json?: EngineExecutionBlock[] | null
  engine_versions_json?: Record<string, string> | null
  reference_knowledge_snapshot_id?: string | null
  runtime_knowledge_snapshot_id?: string | null
  retrieval_config_sha256?: string | null
}
export const caseStatuses = ['PASS', 'FAIL', 'ERROR', 'SKIPPED'] as const
export const caseFilterStatuses = ['PASS', 'FAIL', 'ERROR', 'SKIPPED', 'UNKNOWN'] as const
export const reviewStatuses = ['UNREVIEWED', 'ACCEPTED', 'DISMISSED'] as const
export interface CaseResult {
  id: string; case_id: string; status: typeof caseStatuses[number]; is_critical?: boolean
  derived_status?: 'PASS' | 'FAIL' | 'ERROR' | 'SKIPPED' | 'UNKNOWN' | null
  metric_scores_json: Measurements | null; actual_tools_json: unknown; failure_reason: string | null
  review_status: typeof reviewStatuses[number]
  trial_stats_json?: TrialStats | null; evidence_json?: Record<string, unknown> | null
  engine_results_json?: Record<string, EngineCaseResult> | null
  external_trace_id?: string | null
  external_trace_url?: string | null
}
export type EvaluationMode = 'DETERMINISTIC_COMPONENT' | 'HYBRID' | 'SEMANTIC_OR_HUMAN'
export type SemanticVerifier = 'NONE' | 'JUDGE' | 'HUMAN_REVIEW'
export interface EvalCaseRow {
  case_key: string
  category?: string
  is_critical?: boolean
  requires_authoritative_verification?: boolean
  evaluation_mode?: EvaluationMode | null
  case_verification_spec_json?: Record<string, unknown> | null
  input?: unknown
  expected_output?: unknown
  expected_tools?: { name: string; arguments: Record<string, unknown> }[] | null
  expected_contexts?: string[] | null
  actual_output?: unknown
  output_truncated?: boolean
  result: CaseResult
}
export const ruleSources = ['TEST', 'EVAL', 'BASELINE_DELTA'] as const
export const testGateMetrics = ['passed', 'failed', 'skipped', 'errors', 'duration_ms'] as const
export const riskTiers = ['DEV_EXPLORATORY', 'STANDARD_PRODUCTION', 'HIGH_RISK_PRODUCTION'] as const
export type RiskTier = typeof riskTiers[number]
export interface GateRule {
  id: string; source: typeof ruleSources[number]; metric: string; comparison: 'GE' | 'LE'
  threshold: string | number; severity: 'BLOCK' | 'WARN'
  delta_mode?: 'ABSOLUTE' | 'RELATIVE'
}
export interface GatePolicy {
  revision: number; enabled: boolean; block_warning: boolean; allow_skipped_eval?: boolean
  risk_tier?: RiskTier; human_review_timeout_minutes?: number
  rules_json: GateRule[]
}
export interface GateHumanReview {
  id: string; pipeline_run_id: string; eval_run_id?: string | null; version_no: number
  status: 'PENDING' | 'APPROVED' | 'REJECTED' | 'TIMED_OUT'
  trigger_reasons_json: string[]
  pending_cases_json: { case_key: string; derived_status?: string; reasons: string[] }[]
  due_at: string; decided_by: string | null; decided_at: string | null; decision_note: string | null
}
export const gateVerdicts = ['PASS', 'FAIL', 'WARNING', 'SKIPPED', 'ERROR'] as const
export interface GateDecision {
  verdict: typeof gateVerdicts[number]; comparability: 'DIRECT' | 'LIMITED' | 'INCOMPATIBLE' | 'NO_BASELINE'
  error_classification: string | null
  eval_run_id?: string | null
  rule_results_json: { id: string; source?: GateRule['source']; observed: string | number | null; threshold: string | number; outcome: string; reason: string | null }[]
}
export interface GateWaiver { actor_id: string; reason: string; created_at: string }
export interface GateEvidence { decision: GateDecision; waiver: GateWaiver | null }
export function isMissingEvaluationDecision(decision?: GateDecision) {
  return decision?.verdict === 'ERROR' && decision.error_classification === 'MISSING_REPORT' && !decision.eval_run_id
}
export interface ComparisonMetric {
  name: string; base: string | number | null; target: string | number | null; delta: string | number | null
}
export interface EvalComparison {
  base_run_id: string; target_run_id: string
  comparability: 'DIRECT' | 'LIMITED' | 'INCOMPATIBLE'
  reason: string | null; metrics: ComparisonMetric[]
  base_engine_versions?: Record<string, string>
  target_engine_versions?: Record<string, string>
  newly_failed_cases?: string[]
  newly_unknown_cases?: string[]
  fixed_cases?: string[]
}
export type ProtectionLevel = 'STANDARD' | 'PROTECTED'
export type MountKind = 'NAMED_VOLUME' | 'HOST_BIND'
export type BackupTargetType = 'NONE' | 'SQLITE_PATH' | 'VOLUME_DIR' | 'MYSQL_DUMP' | 'POSTGRES_DUMP'
export interface DeclaredMount {
  name: string
  service: string
  container_path: string
  kind: MountKind
  source: string
  backup_before_migrate?: boolean
}
export interface PreDeployMigrationPolicy {
  enabled: boolean
  service: string
  command: string[]
  timeout_seconds: number
  backup_before_run: boolean
  backup_target_type: BackupTargetType
  backup_target_path?: string | null
  command_sha256?: string | null
}
export interface PersistencePolicy {
  declared_mounts: DeclaredMount[]
  pre_deploy_migration?: PreDeployMigrationPolicy | null
}
export interface DataBootstrapJob {
  id: string
  workspace_id: string
  project_id: string
  environment_id: string
  source_kind: 'HOST_PATH' | 'DIRECT_UPLOAD'
  payload_kind: 'SQLITE_DB' | 'DIRECTORY_ARCHIVE' | 'SQL_DUMP'
  mode: 'IF_EMPTY' | 'BACKUP_AND_REPLACE'
  target_service: string
  target_path: string
  source_relative_path?: string | null
  host_command_id?: string | null
  payload_sha256?: string | null
  payload_bytes: number
  backup_ref?: string | null
  status: string
  result_json?: Record<string, unknown> | null
  initiated_by?: string | null
  reason?: string | null
  created_at: string
  started_at?: string | null
  finished_at?: string | null
  version_no: number
}
export interface StateProfileReport {
  topology: 'STATELESS' | 'EMBEDDED_STATE' | 'EXTERNAL_STATE' | 'HYBRID_STATE'
  embedded_engines: string[]
  external_engines: string[]
  migration_tools: string[]
  heavy_asset_signals: string[]
  cross_engine_upgrade_detected: boolean
  cross_engine_pair?: string | null
  embedded_state_unmounted: boolean
  recommended_migration_commands: string[][]
}
export interface ComposeManifestServiceItem {
  name: string
  image: string | null
  has_build: boolean
  is_infra: boolean
  profiles: string[]
  ports: string[]
}
export interface DetectedDependencyOption {
  kind: string
  label: string
  default_service_name: string
  default_image: string
  recommended_images: string[]
  detected: boolean
  detected_from: string | null
  env_keys: string[]
}
export interface ComposeManifestServicesResponse {
  compose_file: string
  exists: boolean
  services: ComposeManifestServiceItem[]
  available_profiles: string[]
  detected_dependencies: DetectedDependencyOption[]
}
export interface StarterDependencySelection {
  kind: string
  mode: 'COMPOSE' | 'EXTERNAL'
  service_name?: string
  image?: string
}
export interface StarterComposePreviewRequest {
  entry_service?: string
  port?: number
  protection_level?: 'STANDARD' | 'PROTECTED'
  dependencies: StarterDependencySelection[]
}
export interface StarterComposePreviewResponse {
  compose_yaml: string
  dotenv_example: string
  env_bundle_required_keys: string[]
}
export interface ComposeDeploymentOptions {
  selected_services: string[]
  compose_profiles: string[]
  image_overrides: Record<string, string>
}
export interface DeploymentEnvironment {
  id: string; name: string; compose_project_name: string; require_manual_approval: boolean
  protection_level?: ProtectionLevel
  deploy_mode?: 'MANAGED_IMAGE' | 'REPO_COMPOSE'
  target_type?: 'LOCAL_COMPOSE' | 'REMOTE_SSH_COMPOSE'
  compose_file?: string; entry_service?: string | null; container_port?: number
  probe_mode?: 'HTTP' | 'TCP'; health_path?: string; ready_path?: string | null
  env_credential_id?: string | null; env_keys?: string[]; allowed_bind_prefixes_json?: string[]
  persistence_policy_json?: PersistencePolicy | null
  compose_options?: ComposeDeploymentOptions | null
  ssh_host?: string | null; ssh_port?: number; ssh_user?: string | null
  ssh_credential_id?: string | null; remote_deploy_dir?: string | null
  locked_by_release_id: string | null; locked_by_bootstrap_job_id?: string | null
  current_healthy_release_id: string | null
  version_no?: number
}
export interface DeploymentEnvironmentWritePayload {
  name?: string
  version_no?: number
  require_manual_approval: boolean
  protection_level: ProtectionLevel
  deploy_mode: 'MANAGED_IMAGE' | 'REPO_COMPOSE'
  target_type: 'LOCAL_COMPOSE' | 'REMOTE_SSH_COMPOSE'
  compose_file: string
  entry_service: string | null
  container_port: number
  probe_mode: 'HTTP' | 'TCP'
  health_path: string
  ready_path: string | null
  allowed_bind_prefixes: string[]
  env_vars?: Record<string, string>
  env_vars_mode?: EnvVarsMode
  remove_env_keys?: string[]
  ssh_host?: string
  ssh_port?: number
  ssh_user?: string
  ssh_credential_id?: string | null
  ssh_known_hosts?: string
  remote_deploy_dir?: string | null
  persistence_policy?: PersistencePolicy
  compose_options?: ComposeDeploymentOptions | null
}
export interface Release {
  id: string; environment_id: string; pipeline_run_id: string; commit_sha: string
  image_tag: string; image_digest: string; version_no: number; status: string
  created_at: string; is_rollback: boolean; rollback_target_release_id: string | null
  rollback_of_release_id: string | null; health_check_json: unknown
  migration_command_sha256?: string | null
  migration_result_json?: Record<string, unknown> | null
}
export interface ReleaseLineage {
  release: Release; commit?: Commit | string | null; source_snapshot?: SourceSnapshot | null; pipeline_run: Run | null
  gate_decision: GateDecision | null; eval_run: EvalRun | null; dataset_version: (DatasetVersion & { dataset_id: string }) | null
}
export interface DiagnosticReport {
  id: string; created_at: string; eval_run_id: string | null; facts_json: unknown; hypotheses_json: unknown
  confidence: string | number | null; root_cause_category: string | null; recommended_fixes_json: unknown
  suggested_cases_json: unknown; feedback_status: 'UNRATED' | 'HELPFUL' | 'UNHELPFUL'
}
export interface ModelReadinessProfile {
  id: string
  label: string
  vendor: string
  model: string
  is_local: boolean
}
export interface DiagnosticModelReadiness {
  status: 'LOCAL_READY' | 'CLOUD_READY' | 'UNCONFIGURED'
  recommended_profile: ModelReadinessProfile | null
  local_profiles: ModelReadinessProfile[]
  cloud_profiles: ModelReadinessProfile[]
  has_local_model: boolean
  has_cloud_model: boolean
  external_llm_allowed: boolean
}
export interface ErrorExplainRequest {
  error_code?: string | null
  title: string
  detail?: string | null
  source?: 'local_runtime' | 'pipeline' | 'deployment' | 'knowledge' | 'snapshot' | 'api' | 'other'
  project_id?: string | null
  profile_id?: string | null
  allow_cloud_send?: boolean
  preview_only?: boolean
  context_json?: Record<string, unknown>
  log_lines?: string[]
}
export interface ErrorExplainResult {
  mode: 'PREVIEW' | 'LOCAL_LLM' | 'CLOUD_LLM'
  profile_id: string | null
  profile_label: string | null
  model: string | null
  is_local: boolean
  root_cause_category: string | null
  confidence: string | number | null
  hypotheses: string[]
  recommended_fixes: string[]
  redacted_payload_preview: Record<string, unknown>
}
export interface JenkinsSettings { url: string | null; credential_id: string | null }
export type ModelProtocol = 'openai_compatible' | 'anthropic_messages' | 'gemini_generate_content'
export type ThinkingMode = 'default' | 'enabled' | 'disabled'
export type BillingCurrency = 'USD' | 'CNY'
export interface ModelProfile {
  id: string
  name: string
  vendor: string
  protocol: ModelProtocol
  endpoint: string
  model: string
  credential_id?: string | null
  is_local?: boolean
  supports_json_mode?: boolean
  thinking_mode?: ThinkingMode
  billing_currency?: BillingCurrency
  input_cost_per_1m?: string | null
  output_cost_per_1m?: string | null
  tiered_pricing_enabled?: boolean
  off_peak_input_cost_per_1m?: string | null
  off_peak_output_cost_per_1m?: string | null
  peak_hours_window?: string | null
  input_cost_per_1m_usd?: string | null
  output_cost_per_1m_usd?: string | null
}
export interface DiagnosticRouting { fast_profile_id: string | null; deep_profile_id: string | null }
export interface ModelSettings {
  endpoint: string | null
  model: string | null
  credential_id: string | null
  default_profile_id?: string | null
  profiles?: ModelProfile[]
  diagnostic_routing?: DiagnosticRouting | null
}
export interface ModelConnectionTestRequest {
  profile_id?: string
  protocol?: ModelProtocol
  endpoint?: string
  model?: string
  credential_id?: string | null
  is_local?: boolean
  vendor?: string
}
export interface ModelConnectionTestResult {
  ok: boolean
  status_code: number | null
  latency_ms: number
  message: string
  resolved_endpoint: string
}
export type ObservabilityProviderId = 'none' | 'langfuse'
export interface ObservabilitySettings {
  provider: ObservabilityProviderId
  enabled: boolean
  base_url: string | null
  credential_id: string | null
  project_slug: string | null
  emit_eval_scores: boolean
  enable_trace_import: boolean
}
export interface ObservabilityConnectionView {
  connected: boolean
  provider: ObservabilityProviderId
  checked_at: string
  detail: string | null
}
export interface ImportLangfuseTracesRequest {
  limit?: number
  since?: string | null
  tag?: string | null
  max_score?: string | number | null
}
export type RemediationStatus = 'DRAFT' | 'PROPOSED' | 'VERIFYING' | 'VERIFIED_PASS' | 'VERIFIED_BLOCKED' | 'APPROVED' | 'REJECTED' | 'FAILED' | 'CANCELLED'
export interface RemediationProposal {
  id: string; created_at: string; workspace_id: string; version_no: number; status: RemediationStatus
  routing_tier: 'FAST' | 'DEEP'; project_id: string; source_run_id: string; diagnostic_report_id: string
  requested_by: string; model_profile_id: string; target_branch: string; proposal_branch: string
  base_commit_sha: string; source_paths_json: string[]; patch_sha256: string | null
  touched_files_json: string[] | null; summary: string | null; generation_started_at: string | null
  candidate_commit_sha: string | null; verification_run_id: string | null; review_only: boolean
  approved_by: string | null; approved_at: string | null; decision_note: string | null
  failure_code: string | null; cancel_requested_at: string | null
}
export type HostOS = 'WINDOWS' | 'WSL2' | 'LINUX' | 'MACOS' | 'UNKNOWN'
export type ServiceKind = 'FRONTEND' | 'BACKEND' | 'WORKER' | 'AGENT' | 'FULLSTACK' | 'OTHER'
export interface DevelopmentHost {
  id: string; workspace_id: string; version_no: number; name: string; os_family: HostOS
  host_fingerprint: string | null; device_key_id: string | null; status: string
  last_seen_at: string | null; created_at?: string
}
export interface PairingTokenView {
  host_id: string; name: string; pairing_token: string; expires_at: string; version_no: number
}
export interface RootDiscoveryCuration {
  excluded_paths: string[]
  pinned_roots: string[]
  merged_groups: Record<string, string[]>
}
export interface AuthorizedRoot {
  id: string; workspace_id: string; version_no: number; host_id: string
  opaque_root_key: string; display_label: string; revoked_at: string | null
  discovery_curation_json?: RootDiscoveryCuration | null
}
export type PythonEnvSpec =
  | { kind: 'host_default' }
  | { kind: 'uv' }
  | { kind: 'project_venv'; relative_dir: string }
  | { kind: 'external_venv'; venv_path: string }
  | { kind: 'conda'; env_name: string }
export interface LaunchProfile {
  kind?: 'direct' | 'package_script'
  executable: string
  args?: string[]
  port: number
  bind_address?: string
  shell: false
  python_env?: PythonEnvSpec | null
  script_name?: string
  script_command?: string
  script_sha256?: string
  reload?: boolean
  extra_args?: string[]
  env_vars?: Record<string, string>
}
export interface HealthProbeSpec {
  kind: 'HTTP' | 'TCP'; path?: string | null; interval_seconds: number; timeout_seconds: number
}
export interface ExternalDependencyHint {
  name: string; kind: string; source: string
}
export interface HostNetworkAddresses {
  tailscale_ips: string[]
  lan_ips: string[]
}
export interface HostEnvironments {
  conda_envs: string[]; has_uv: boolean; has_node: boolean; package_managers: string[]
  network_addresses?: HostNetworkAddresses
}
export interface EnvMatchInfo {
  source: string
  label: string
  matched: number
  total: number
  missing: string[]
}
export type DirectoryRole = 'CONTAINER' | 'PROJECT_ROOT' | 'INTERNAL_SERVICE' | 'UNCERTAIN'
export type ProjectClassification =
  | 'APP_PROJECT'
  | 'NESTED_REPO'
  | 'LIBRARY_OR_CLI'
  | 'AUXILIARY_OR_BACKUP'
  | 'CONTAINER'
  | 'UNCERTAIN'
export interface DiscoveredService {
  name: string; service_kind: ServiceKind; relative_root: string
  launch_profile_json?: LaunchProfile; health_probe_json?: HealthProbeSpec | null
  env_confidence?: 'AUTO' | 'NEEDS_SELECTION'
  env_match?: EnvMatchInfo
  available_scripts?: Record<string, string>
  has_node_modules?: boolean
}
export interface DiscoveredProject {
  relative_path: string
  suggested_name: string
  discovery_digest: string
  is_authorized_root?: boolean
  directory_role?: DirectoryRole
  classification: ProjectClassification
  signals: string[]
  recommended_selected: boolean
  has_children?: boolean
  has_git: boolean
  has_compose: boolean
  has_env_file: boolean
  has_env_example: boolean
  languages: string[]
  frameworks: string[]
  package_managers: string[]
  python_envs_detected: PythonEnvSpec[]
  external_dependencies: ExternalDependencyHint[]
  service_relations: { from: string; to: string; proxy_port_hint?: number | null }[]
  services: DiscoveredService[]
  evidence_paths: string[]
}
export interface BrowseDirectoryEntry {
  name: string
  relative_path: string
  has_git: boolean
  has_package_json: boolean
  has_pyproject: boolean
  has_compose: boolean
  has_venv: boolean
  is_excluded: boolean
  has_children: boolean
  is_authorized_root?: boolean
  directory_role?: DirectoryRole
  classification?: ProjectClassification
  signals?: string[]
  recommended_selected?: boolean
}
export interface BrowseDirectoryResult {
  mode: 'browse'
  relative_path: string
  truncated: boolean
  is_authorized_root?: boolean
  directory_role?: DirectoryRole
  classification?: ProjectClassification
  signals?: string[]
  recommended_selected?: boolean
  has_children?: boolean
  current_markers: {
    has_git: boolean; has_package_json: boolean; has_pyproject: boolean
    has_compose: boolean; has_venv: boolean
  }
  entries: BrowseDirectoryEntry[]
  host_environments?: HostEnvironments
}
export interface InspectProjectResult {
  mode: 'inspect'
  project: DiscoveredProject
  host_environments?: HostEnvironments
}
export interface PortCheckEntry {
  available: boolean
  owner_kind?: 'EXTERNAL' | 'MANAGED' | 'UNKNOWN' | null
  pid?: number | null
  process_name?: string | null
  recommended_port?: number | null
}
export interface CheckPortsResult {
  mode: 'check_ports'
  bind_address: string
  ports: Record<string, PortCheckEntry>
}
export interface PortOverrideCapability {
  mode: 'CLI_FLAG' | 'ENV_PORT' | 'UNSUPPORTED'
  supported: boolean
  reason_code: string
  downstream_impact_hint: boolean
}
export interface DiscoveryCandidate {
  relative_path: string; services: DiscoveredService[]; evidence_paths?: string[]
  languages?: string[]; frameworks?: string[]
}
export interface DiscoveryResult {
  mode?: 'projects' | 'legacy'
  discovery_digest: string; truncated: boolean; candidates: DiscoveryCandidate[]
  projects?: DiscoveredProject[]
  host_environments?: HostEnvironments
}
export interface HostCommand {
  id: string; workspace_id: string; version_no: number; host_id: string
  command_type: string; target_type: string; target_id: string; client_run_token: string
  payload_json: Record<string, unknown>; status: string; expires_at: string
  claimed_at: string | null; finished_at: string | null
  result_json: DiscoveryResult | Record<string, unknown> | null; error_code: string | null
}
export interface ComposeDepsConfig {
  auto_start: boolean
  compose_file?: string | null
  selected_services?: string[] | null
}
export type ComposeServiceRole = 'INFRA' | 'DEV_TOOL' | 'APP' | 'GATEWAY' | 'INIT_JOB' | 'CUSTOM'
export type ComposeDepRuntimeStatus =
  | 'RUNNING_COMPOSE'
  | 'SATISFIED_EXTERNAL'
  | 'STOPPED'
  | 'PORT_CONFLICT'
  | 'DOCKER_UNAVAILABLE'
export interface ComposeDepServiceStatus {
  name: string
  role: ComposeServiceRole
  engine_kind: string | null
  engine_label: string | null
  image: string | null
  has_build: boolean
  profiles: string[]
  host_ports: number[]
  target_ports: number[]
  default_selected: boolean
  selected: boolean
  reason_code: string
  runtime_status: ComposeDepRuntimeStatus
  health: 'healthy' | 'starting' | 'unhealthy' | 'none'
  runtime_detail: string | null
  warning_code: string | null
}
export interface CodeDependencyProbeStatus {
  name: string
  engine_kind: string
  engine_label: string
  source: string
  default_port: number | null
  runtime_status: 'SATISFIED_EXTERNAL' | 'NOT_RUNNING'
  runtime_detail: string | null
}
export interface ComposeDepsInspectionResult {
  mode: 'compose_deps_inspect'
  has_compose: boolean
  compose_file: string | null
  available_compose_files: string[]
  docker_status: 'READY' | 'DAEMON_STOPPED' | 'NOT_INSTALLED'
  services: ComposeDepServiceStatus[]
  code_dependencies: CodeDependencyProbeStatus[]
  summary: {
    selected_count: number
    ready_count: number
    to_start_count: number
    conflict_count: number
    all_selected_ready: boolean
  }
}
export interface ComposeDepsActionResult {
  action: 'START' | 'STOP'
  started_services?: string[]
  already_running_services?: string[]
  skipped_external_services?: string[]
  stopped_services?: string[]
  inspection: ComposeDepsInspectionResult
}
export interface LocalProjectBinding {
  id: string; workspace_id: string; version_no: number; host_id: string
  authorized_root_id: string; relative_path: string; project_id: string
  project_name?: string | null; project_status?: 'ACTIVE' | 'ARCHIVED' | null
  discovery_digest: string | null; local_stack_evidence_json: Record<string, unknown> | null
  compose_deps_config_json?: ComposeDepsConfig | null
}
export interface DirectoryConflictItem {
  binding_id: string
  project_id: string
  project_name: string
  project_status: 'ACTIVE' | 'ARCHIVED'
  authorized_root_id: string
  relative_path: string
  relation: 'EXACT' | 'INSIDE_BOUND_PARENT' | 'CONTAINS_BOUND_CHILD'
}
export type DirectoryOwnershipStatus =
  | 'UNBOUND'
  | 'BOUND_ACTIVE'
  | 'BOUND_ARCHIVED'
  | 'CONTAINS_BOUND_CHILD'
  | 'INSIDE_BOUND_PARENT'
export interface DirectoryPathStatus {
  relative_path: string
  status: DirectoryOwnershipStatus
  conflicts: DirectoryConflictItem[]
}
export interface DirectoryConflictCheckResponse {
  statuses: Record<string, DirectoryPathStatus>
}
export interface DevelopmentService {
  id: string; workspace_id: string; version_no: number; binding_id: string
  name: string; service_kind: ServiceKind; relative_root: string
  launch_profile_json: LaunchProfile; health_probe_json: HealthProbeSpec | null
  confirmed_by: string | null; confirmed_at: string | null
}
export interface PortLease {
  id: string; bind_address: string; port: number; protocol: string; leased_until: string
}
export interface DevelopmentRuntime {
  id: string; workspace_id: string; version_no: number; service_id: string; host_id: string
  client_run_token: string; status: string; health_status: string
  os_pid: number | null; process_started_at: string | null; os_group_id: string | null
  started_at: string | null; finished_at: string | null; failure_reason: string | null
  configured_port?: number | null; target_port?: number | null
  observed_port?: number | null; is_temporary_port?: boolean
  port_lease: PortLease | null
}
export interface LocalServiceStatus {
  service: DevelopmentService; latest_runtime: DevelopmentRuntime | null
  port_override?: PortOverrideCapability | null
}
export interface LocalBindingRuntime {
  binding: LocalProjectBinding; host_name: string; host_status: string; host_os_family: HostOS
  root_display_label: string; root_revoked_at: string | null; services: LocalServiceStatus[]
}
export interface ProjectLocalSummary {
  project_id: string; host_name: string | null; host_status: string | null
  total_services: number; confirmed_services: number; running_services: number
  healthy_services: number; unhealthy_services: number; unknown_services: number
  overall_status: string; active_endpoints: string[]
}
export interface ProjectLocalWorkspace {
  project_id: string; summary: ProjectLocalSummary; bindings: LocalBindingRuntime[]
  local_runtime_logs_enabled: boolean
}
export interface ProjectContextNote {
  id: string
  created_at: string
  workspace_id: string
  project_id: string
  version_no: number
  kind: 'SPEC' | 'RULE' | 'LESSON' | 'CONSTRAINT' | 'TOOL_CONTRACT' | 'STATE_MACHINE' | 'IO_CONTRACT'
  title: string
  body_json: Record<string, unknown>
  source_refs_json: Record<string, unknown>[]
  sensitivity_level: 'PUBLIC' | 'INTERNAL' | 'RESTRICTED'
  allow_external_llm: boolean
  content_sha256: string
  review_status: 'DRAFT' | 'APPROVED' | 'REJECTED'
  reviewed_content_sha256?: string | null
  reviewed_by?: string | null
  reviewed_at?: string | null
}
export interface PlaybookProbeView {
  probe_id: string
  title: string
  methodology_tags: string[]
  required_inputs: string[]
  preferred_grader: string
  defect_strategy: string
}
export interface PlaybookView {
  playbook_id: string
  version: string
  name: string
  description: string
  schema_version: number
  version_sha256: string
  source_attribution: Record<string, string>[]
  methodology_tags: string[]
  required_inputs: string[]
  allowed_operations: string[]
  grader_selection_rules: Record<string, unknown>
  anti_circularity_checks: string[]
  probes: PlaybookProbeView[]
  bundled_files: Record<string, string>
}
export interface TestGenerationRun {
  id: string
  created_at: string
  workspace_id: string
  project_id: string
  dataset_id: string
  version_no: number
  requested_by: string
  producer: 'HUMAN' | 'NATIVE_TEMPLATE' | 'NATIVE_LLM'
  status: 'RUNNING' | 'SUCCEEDED' | 'FAILED'
  playbook_id: string | null
  playbook_version: string | null
  playbook_sha256: string | null
  context_sha256: string
  generation_config_json: Record<string, unknown>
  source_manifest_json: Record<string, unknown>
  probe_applicability_json: {
    probe_id: string
    status: string
    reason: string
    missing_inputs?: string[]
  }[]
  egress_json: Record<string, unknown>
  request_sha256: string
  candidate_count: number
  rejected_draft_count: number
  rejected_drafts?: { case_key: string; reason: string }[]
  cost_usd: string | null
  error_message: string | null
  finished_at: string | null
}
export interface EvaluationCandidate {
  id: string
  created_at: string
  workspace_id: string
  project_id: string
  dataset_id: string
  generation_run_id: string | null
  version_no: number
  case_key: string
  case_json: {
    case_key: string
    category: string
    tags_json: string[]
    is_critical: boolean
    requires_authoritative_verification?: boolean
    evaluation_mode?: EvaluationMode | null
    case_verification_spec_json?: Record<string, unknown> | null
    input_json: unknown
    expected_output_json: unknown
    expected_tools_json: { name: string; arguments: Record<string, unknown> }[] | null
    expected_contexts_json: string[] | null
  }
  provenance_json: {
    producer?: {
      kind?: string
      actor?: string
      generator_version?: string
    }
    methodology?: {
      playbook_id?: string | null
      playbook_version?: string | null
      playbook_sha256?: string | null
      probe_id?: string
    }
    oracle?: {
      authority_kind?: string
      ref_integrity?: string
      source_authority_tier?: string
      oracle_support_status?: string
      spans?: {
        snapshot_id: string
        item_id: string
        authority_tier: string
        byte_start: number
        byte_end: number
        quote: string
      }[]
      note_refs?: {
        note_id: string
        kind: string
        title?: string
        content_sha256?: string
        quote?: string | null
      }[]
      human_adjudication_note?: string | null
      support_confirmed_by?: string | null
      support_confirmed_at?: string | null
      downgrade_reason?: string | null
    }
    test_design?: {
      rule_statement?: string
      design_rationale?: string
      defect_hypothesis?: string
      family?: string
      grader_preference?: string
      recommended_evaluation_mode?: EvaluationMode
      recommended_semantic_verifier?: SemanticVerifier
      coverage_warnings?: string[]
      control_signal_only?: boolean
      unverified_answer_body?: boolean
      requires_scope_decision?: boolean
      uses_declarative_assertions?: boolean
    }
    approval?: {
      status?: string
      evaluation_mode?: EvaluationMode | null
      semantic_verifier?: SemanticVerifier | null
    }
    governance?: {
      sensitivity_level?: string
      allow_external_llm?: boolean
    }
    [key: string]: unknown
  }
  content_sha256: string
  approval_status: 'DRAFT' | 'APPROVED' | 'REJECTED' | 'SUPERSEDED'
  approved_content_sha256: string | null
  approved_by: string | null
  reviewed_at: string | null
  review_reason: string | null
  published_dataset_version_id: string | null
}
export interface ProjectContextView {
  schema_version: 1
  consumer_role: 'local_dev_workspace' | 'test_design' | 'judge' | 'diagnostics'
  projection: {
    identity: {
      project_id: string; slug: string; name: string; status: string; source_kind: SourceKind
      provider: string | null; repository_url: string | null; default_branch: string | null
      has_git_credential: boolean
      latest_source_snapshot?: {
        snapshot_id: string
        content_sha256: string
        origin: SourceSnapshotOrigin
        file_count: number
        size_bytes: number
        label: string | null
        has_jenkinsfile: boolean
        created_at: string
      } | null
    }
    stack: {
      commit_sha: string | null; languages: string[]; frameworks: string[]
      package_managers: string[]; test_runners: string[]; container_manifests: string[]
      compose_files: string[]; compose_services: string[]; container_port: number | null
      entry_service: string | null
    }
    local_workspace_summary: {
      overall_status: string; total_services: number; confirmed_services: number
      running_services: number; healthy_services: number; unhealthy_services: number
      unknown_services: number; active_endpoints: string[]
    }
    local_bindings: {
      binding_id: string; host_id: string; host_name: string; host_status: string
      host_os_family: string; root_label: string; root_revoked: boolean; relative_path: string
      discovery_digest: string | null; detected_languages: string[]; detected_frameworks: string[]
      detected_package_managers?: string[]; external_dependencies?: ExternalDependencyHint[]
      services: {
        service_id: string; name: string; service_kind: string; relative_root: string
        confirmed: boolean; launch_profile: LaunchProfile; health_probe: HealthProbeSpec | null
        latest_runtime: {
          runtime_id: string; status: string; health_status: string
          bind_address: string | null; port: number | null; failure_reason: string | null
        } | null
      }[]
    }[]
    capabilities: Record<string, string>
    approved_notes?: {
      note_id: string; kind: string; title: string; body_json: Record<string, unknown>
      sensitivity_level: string; allow_external_llm: boolean; content_sha256: string
      reviewed_by?: string | null
    }[]
    knowledge_snapshots?: {
      snapshot_id: string; source_id: string; authority_tier: string; sensitivity_level: string
      allow_external_llm: boolean; version_strength: string; coverage_status: string
      captured_item_count: number; content_sha256: string; limitation_badges: string[]
    }[]
    failure_categories?: { category: string; failed_count: number }[]
  }
  provenance: {
    digest_sha256: string; project_version_no: number; stack_commit_sha: string | null
    binding_digests: string[]; note_digests?: string[]; knowledge_snapshot_digests?: string[]
    generated_at: string
  }
  effective_egress: {
    external_llm_allowed: boolean; reason: string; dataset_count: number; restricted_dataset_count: number
    restricted_knowledge_count?: number; restricted_note_count?: number
  }
}
export type KnowledgeConnectorKind = 'LOCAL_FILE' | 'HTTP_API' | 'MYSQL_VIEW' | 'MILVUS_REST'
export type KnowledgeAuthorityTier = 'T1' | 'T2' | 'T3' | 'T4' | 'T5'
export type KnowledgeSensitivityLevel = 'PUBLIC' | 'INTERNAL' | 'RESTRICTED'
export type KnowledgeVersionStrength = 'IMMUTABLE' | 'CONSISTENT_SNAPSHOT' | 'OBSERVED_HASH' | 'WEAK' | 'UNKNOWN'
export type KnowledgeCoverageStatus = 'COMPLETE' | 'SAMPLED' | 'UNKNOWN'
export type KnowledgeOwnershipScope = 'WORKSPACE_SHARED' | 'PROJECT_EXCLUSIVE'

export interface KnowledgeSource {
  id: string
  created_at: string
  workspace_id: string
  project_id: string | null
  ownership_scope: KnowledgeOwnershipScope
  version_no: number
  name: string
  connector_kind: KnowledgeConnectorKind
  authority_tier: KnowledgeAuthorityTier
  sensitivity_level: KnowledgeSensitivityLevel
  allow_external_llm: boolean
  credential_id: string | null
  config_json: Record<string, unknown>
  enabled_capabilities_json: string[]
  effective_capabilities: string[]
  read_budget_json: {
    max_items: number
    max_bytes: number
    max_item_bytes: number
    timeout_seconds: number
  }
  status: 'ACTIVE' | 'DISABLED'
}

export interface KnowledgeConnectionTestResult {
  source_id: string
  ok: boolean
  version_strength: KnowledgeVersionStrength
  source_version_label: string | null
  observed_total_items: number | null
  detail: string | null
  provenance_json: Record<string, unknown>
}

export interface KnowledgeSnapshotItem {
  id: string
  created_at: string
  snapshot_id: string
  item_index: number
  external_id: string
  title: string | null
  locator: string
  content_text: string
  content_sha256: string
  byte_size: number
  metadata_json: Record<string, unknown>
}

export interface KnowledgeSnapshot {
  id: string
  created_at: string
  workspace_id: string
  source_id: string
  project_id: string | null
  ownership_scope: KnowledgeOwnershipScope
  connector_kind: KnowledgeConnectorKind
  authority_tier: KnowledgeAuthorityTier
  sensitivity_level: KnowledgeSensitivityLevel
  allow_external_llm: boolean
  version_strength: KnowledgeVersionStrength
  coverage_status: KnowledgeCoverageStatus
  observed_total_items: number | null
  captured_item_count: number
  captured_bytes: number
  truncated: boolean
  source_version_label: string | null
  retrieval_config_json: Record<string, unknown>
  retrieval_config_sha256: string
  content_sha256: string
  limitation_badges_json: string[]
  provenance_json: Record<string, unknown>
}

export interface KnowledgeSnapshotDetail extends KnowledgeSnapshot {
  items: KnowledgeSnapshotItem[]
}

export interface AuthorityConflictFinding {
  code: string
  severity: 'BLOCKING' | 'WARNING' | 'INFO'
  external_id: string | null
  authoritative_tier: KnowledgeAuthorityTier
  comparison_tier: KnowledgeAuthorityTier
  authoritative_sha256: string | null
  comparison_sha256: string | null
  message: string
}

export interface AuthorityConflictReport {
  reference_snapshot_id: string
  comparison_snapshot_id: string
  reference_authority_tier: KnowledgeAuthorityTier
  comparison_authority_tier: KnowledgeAuthorityTier
  authoritative_winner: 'REFERENCE' | 'UNRESOLVED_CONFLICT'
  has_blocking_conflict: boolean
  limitation_badges: string[]
  findings: AuthorityConflictFinding[]
}

export interface AgentApiToken {
  id: string
  created_at: string
  workspace_id: string
  created_by_user_id: string
  name: string
  role: 'viewer' | 'operator'
  token_prefix: string
  expires_at: string | null
  last_used_at: string | null
  revoked_at: string | null
}

export interface AgentApiTokenIssued extends AgentApiToken {
  token: string
}

export type ReadinessTarget = 'ci_only' | 'cd_local_compose' | 'cd_remote_ssh'
export type ReadinessActionOwner = 'NONE' | 'AGENT_AUTO_FIX' | 'USER_INPUT_IN_CHAT' | 'USER_ACTION_IN_UI'

export interface ReadinessCheckItem {
  id: string
  category: 'ci' | 'cd' | 'security' | 'eval' | 'repair'
  title: string
  status: 'PASS' | 'WARNING' | 'BLOCKED'
  action_owner: ReadinessActionOwner
  sensitive: boolean
  summary: string
  details: Record<string, unknown>
  console_path: string | null
  console_action: string | null
}

export interface MissingSensitiveItem {
  id: string
  kind: string
  title: string
  missing_keys: string[]
  console_path: string
  instruction: string
}

export interface StarterTemplate {
  path: string
  reason: string
  content: string
}

export interface ProjectReadinessView {
  schema_version: number
  checked_at: string
  project_id: string
  project_slug: string
  project_name: string
  source_kind: 'LOCAL_ONLY' | 'GIT_BOUND'
  target: ReadinessTarget
  enable_eval: boolean
  enable_repair: boolean
  overall_status: 'READY' | 'NEEDS_ATTENTION' | 'BLOCKED'
  commit_sha: string | null
  source_snapshot_id?: string | null
  repo_scan_status: 'SCANNED' | 'SNAPSHOT_SCANNED' | 'LOCAL_ONLY' | 'UNREACHABLE' | 'AUTH_REQUIRED' | 'HOST_NOT_ALLOWED'
  selected_environment_id: string | null
  selected_environment_name: string | null
  summary: {
    total: number
    passed: number
    warnings: number
    blocked: number
    agent_auto_fix_count: number
    user_input_count: number
    user_ui_action_count: number
  }
  checks: ReadinessCheckItem[]
  action_groups: {
    agent_auto_fix: ReadinessCheckItem[]
    user_input_in_chat: ReadinessCheckItem[]
    user_action_in_ui: ReadinessCheckItem[]
  }
  missing_sensitive_items: MissingSensitiveItem[]
  recommended_templates: StarterTemplate[]
  next_steps: string[]
  state_profile?: StateProfileReport | null
}

export const isLocalOnlyProject = (project?: Project | null) =>
  !!project && (project.source_kind === 'LOCAL_ONLY' || project.provider === null)
export const isSnapshotRun = (run?: Pick<Run, 'source_snapshot_id' | 'source_kind' | 'branch'> | null) =>
  !!run && (Boolean(run.source_snapshot_id) || run.source_kind === 'SNAPSHOT')
export function formatBytes(bytes?: number | null): string {
  if (bytes == null || !Number.isFinite(bytes)) return '—'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`
}
export const projectPath = (id: string) => '/projects/' + encodeURIComponent(id)
export const runPath = (id: string) => '/runs/' + encodeURIComponent(id)
export const releasePath = (id: string) => '/releases/' + encodeURIComponent(id)
export const remediationPath = (id: string) => '/remediations/' + encodeURIComponent(id)
export const canDiagnose = (status: RunStatus) => status === 'FAILED' || status === 'GATE_BLOCKED'
export function duration(start: string | null, end: string | null) {
  return start && end ? Math.round((Date.parse(end) - Date.parse(start)) / 100) / 10 : null
}

export interface EnvironmentDecommissionRequest {
  version_no: number
  reason: string
  confirm_external_stopped: boolean
}
export type EnvVarsMode = 'MERGE' | 'REPLACE'
export interface ReleaseCancelRequest {
  version_no: number
  reason?: string | null
}
export interface RuntimeForceReleaseRequest {
  version_no: number
  reason?: string
}
export const environmentPath = (id: string) => '/environments/' + encodeURIComponent(id)

export interface RuntimeLogLine {
  seq: number
  ts: string
  stream: 'stdout' | 'stderr' | 'system'
  text: string
}
export interface RuntimeLogsResponse {
  runtime_id: string
  status: string
  lines: RuntimeLogLine[]
  next_cursor: number
  first_seq: number
  total_retained_lines: number
  total_retained_bytes: number
  truncated: boolean
  dropped_lines: number
  dropped_bytes: number
  max_lines: number
  max_bytes: number
}

export interface GenerateCandidatesPayload {
  producer: 'NATIVE_TEMPLATE' | 'NATIVE_LLM'
  playbook_id: string
  playbook_version: string
  probe_ids: string[] | null
  knowledge_snapshot_ids: string[]
  runtime_knowledge_snapshot_id: string | null
  model_profile_id: string | null
  thinking_mode: 'enabled' | 'disabled' | null
  max_candidates: number
  max_tokens?: number | null
  timeout_seconds?: number | null
  focus_notes: string | null
}
