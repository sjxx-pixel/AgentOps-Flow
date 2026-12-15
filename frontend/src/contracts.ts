export interface Page<T> { items: T[]; total: number; page: number; page_size: number }
export interface Workspace { id: string; name: string }
export interface Credential { id: string; name: string; kind: string; mask: '********' }
export interface Dependency { name: string; status: string; checked_at: string }
export interface AuditEntry {
  id: string; created_at: string; operation: string; resource_type: string
  resource_id: string | null; correlation_id: string; actor_id: string
}
export type Provider = 'github' | 'gitee' | 'local'
export interface Project {
  id: string; slug: string; name: string; provider: Provider; repository_url: string
  default_branch: string; credential_id: string | null; version_no: number; status: 'ACTIVE' | 'ARCHIVED'
  webhook_credential_id?: string | null; webhook_branch_filter?: string | null
  webhook_blueprint_id?: string | null; auto_deploy_environment_id?: string | null
  baseline_eval_run_id?: string | null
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
}
export interface Preview {
  rendered_jenkinsfile: string; template_version: string; existing_jenkinsfile_detected?: boolean; commit_sha?: string | null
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
}
export type Measurements = Record<string, string | number | null>
export interface MetricStats {
  count: number; mean: string | number | null
  stddev?: string | number | null; min?: string | number | null; max?: string | number | null
}
export interface TrialStats { total_trials: number; metrics: Record<string, MetricStats> }
export interface CitationSummary {
  cases_with_citations: number
  total_citations: number
  CitationExistenceRate: string
  CitationIntegrityRate: string
  CitationSupportRate: string
  all_passed: boolean
}
export interface RawLlmMetrics {
  evaluated_cases: number
  raw_llm_pass_rate: string
  hybrid_pass_rate: string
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
  metric_registry_version?: string | null
  sut_artifact_sha256?: string | null
  judge_calibration_id?: string | null
  judge_fingerprint_sha256?: string | null
  raw_llm_metrics_json?: RawLlmMetrics | null
  citation_summary_json?: CitationSummary | null
}
export const caseStatuses = ['PASS', 'FAIL', 'ERROR', 'SKIPPED'] as const
export const reviewStatuses = ['UNREVIEWED', 'ACCEPTED', 'DISMISSED'] as const
export interface CitationVerification {
  existence_passed: boolean; integrity_passed: boolean; support_passed: boolean; all_passed: boolean
  total_citations: number; failure_reasons?: string[]
}
export interface CaseResult {
  id: string; case_id: string; status: typeof caseStatuses[number]; is_critical?: boolean
  derived_status?: 'PASS' | 'FAIL' | 'ERROR' | 'SKIPPED' | 'UNKNOWN' | null
  judge_assessment_status?: 'PASS' | 'FAIL' | 'UNKNOWN' | 'ERROR' | null
  citation_verification_json?: CitationVerification | null
  raw_evidence_artifact_id?: string | null
  metric_scores_json: Measurements | null; actual_tools_json: unknown; failure_reason: string | null
  review_status: typeof reviewStatuses[number]
  trial_stats_json?: TrialStats | null; evidence_json?: Record<string, unknown> | null
}
export interface EvalCaseRow { case_key: string; is_critical?: boolean; result: CaseResult }
export const ruleSources = ['TEST', 'EVAL', 'BASELINE_DELTA'] as const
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
  calibration_preset_json?: Record<string, unknown> | null
  rules_json: GateRule[]
}
export interface JudgeCalibration {
  id: string; project_id: string; version_no: number; risk_tier: RiskTier; status: string
  judge_model: string; resolved_model_revision: string; fingerprint_sha256: string
  independent_family_count: number; human_fail_count: number; false_pass_count: number
  raw_llm_agreement: string | null; hybrid_agreement: string | null
  fpr_ci95_upper: string | null; critical_fpr_ci95_upper: string | null
  created_at: string
}
export interface GateHumanReview {
  id: string; pipeline_run_id: string; version_no: number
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
  newly_failed_cases?: string[]
  fixed_cases?: string[]
}
export interface DeploymentEnvironment {
  id: string; name: string; compose_project_name: string; require_manual_approval: boolean
  deploy_mode?: 'MANAGED_IMAGE' | 'REPO_COMPOSE'
  target_type?: 'LOCAL_COMPOSE' | 'REMOTE_SSH_COMPOSE'
  compose_file?: string; entry_service?: string | null; container_port?: number
  probe_mode?: 'HTTP' | 'TCP'; health_path?: string; ready_path?: string | null
  env_credential_id?: string | null; env_keys?: string[]; allowed_bind_prefixes_json?: string[]
  ssh_host?: string | null; ssh_port?: number; ssh_user?: string | null
  ssh_credential_id?: string | null; remote_deploy_dir?: string | null
  locked_by_release_id: string | null; current_healthy_release_id: string | null
  version_no?: number
}
export interface Release {
  id: string; environment_id: string; pipeline_run_id: string; commit_sha: string
  image_tag: string; image_digest: string; version_no: number; status: string
  created_at: string; is_rollback: boolean; rollback_target_release_id: string | null
  rollback_of_release_id: string | null; health_check_json: unknown
}
export interface ReleaseLineage {
  release: Release; commit?: Commit | string | null; pipeline_run: Run | null
  gate_decision: GateDecision | null; eval_run: EvalRun | null; dataset_version: (DatasetVersion & { dataset_id: string }) | null
}
export interface DiagnosticReport {
  id: string; created_at: string; eval_run_id: string | null; facts_json: unknown; hypotheses_json: unknown
  confidence: string | number | null; root_cause_category: string | null; recommended_fixes_json: unknown
  suggested_cases_json: unknown; feedback_status: 'UNRATED' | 'HELPFUL' | 'UNHELPFUL'
}
export interface JenkinsSettings { url: string | null; credential_id: string | null }
export type ModelProtocol = 'openai_compatible' | 'anthropic_messages' | 'gemini_generate_content'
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
export const projectPath = (id: string) => '/projects/' + encodeURIComponent(id)
export const runPath = (id: string) => '/runs/' + encodeURIComponent(id)
export const releasePath = (id: string) => '/releases/' + encodeURIComponent(id)
export const remediationPath = (id: string) => '/remediations/' + encodeURIComponent(id)
export const canDiagnose = (status: RunStatus) => status === 'FAILED' || status === 'GATE_BLOCKED'
export function duration(start: string | null, end: string | null) {
  return start && end ? Math.round((Date.parse(end) - Date.parse(start)) / 100) / 10 : null
}
