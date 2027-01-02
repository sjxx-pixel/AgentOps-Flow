export interface ComparisonMetric {
  name: string; base: string | number | null; target: string | number | null; delta: string | number | null
}
export type CaseDiffTransitionFilter =
  | 'ALL'
  | 'REGRESSED'
  | 'PASS_TO_FAIL'
  | 'PASS_TO_ERROR'
  | 'PASS_TO_UNKNOWN'
  | 'IMPROVED'
  | 'FAIL_TO_PASS'
  | 'UNKNOWN_TO_PASS'
  | 'CHANGED'
  | 'UNCHANGED'
  | 'ADDED_OR_REMOVED'
export type CaseDiffSortBy =
  | 'regression_first'
  | 'case_key'
  | 'metric_delta'
  | 'latency_delta'
  | 'tokens_delta'
  | 'cost_delta'
export type CaseDiffSortDir = 'asc' | 'desc'
export interface MetricPolarity {
  higher_is_better: boolean
  owner_engine?: string | null
  binary?: boolean
}
export interface CaseTransitionCounts {
  total_cases: number
  pass_to_fail: number
  pass_to_error: number
  pass_to_unknown: number
  fail_to_pass: number
  unknown_to_pass: number
  unchanged_pass: number
  unchanged_non_pass: number
  other_changed: number
  added_in_target: number
  removed_in_target: number
  modified_case_spec: number
  critical_regressions: number
}
export interface GateRuleSummary {
  id: string
  source: 'EVAL' | 'BASELINE_DELTA'
  metric: string
  comparison: string
  threshold: string
  delta_mode?: string
  severity: string
  observed: string | null
  outcome: string
  reason: string | null
}
export interface ComparisonGateAttribution {
  policy_id: string | null
  policy_revision: number | null
  policy_enabled: boolean
  risk_tier: string | null
  source: 'RECORDED_DECISION' | 'POLICY_PREVIEW' | 'NONE'
  verdict: string | null
  error_classification: string | null
  rules: GateRuleSummary[]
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
  metric_metadata?: Record<string, MetricPolarity>
  transition_counts?: CaseTransitionCounts
  gate_attribution?: ComparisonGateAttribution
}
export interface CaseMetricDiff {
  name: string
  base: string | null
  target: string | null
  delta: string | null
  higher_is_better: boolean
  owner_engine?: string | null
}
export interface CaseDecimalDelta {
  base: string | null
  target: string | null
  delta: string | null
}
export interface CaseIntDelta {
  base: number | null
  target: number | null
  delta: number | null
}
export interface CaseResourcesDiff {
  latency_ms: CaseDecimalDelta
  tokens: CaseIntDelta
  cost_usd: CaseDecimalDelta
}
export interface RubricCriterionDiff {
  id: string
  statement: string
  evidence_anchor?: string | null
  required: boolean
  weight?: string | null
  base_passed: boolean | null
  target_passed: boolean | null
  flip_kind:
    | 'PASS_TO_FAIL'
    | 'FAIL_TO_PASS'
    | 'UNCHANGED_PASS'
    | 'UNCHANGED_FAIL'
    | 'ADDED_IN_TARGET'
    | 'REMOVED_IN_TARGET'
  base_reason?: string | null
  target_reason?: string | null
}
export interface ToolCallItem {
  name?: string
  arguments?: Record<string, unknown>
  [key: string]: unknown
}
export interface TrajectoryTelemetry {
  total_steps?: number
  max_steps?: number
  identical_retries?: number
  error_calls?: number
  recovered_errors?: number
  unrecovered_errors?: number
}
export interface CaseToolsDiff {
  changed: boolean
  expected_tools: ToolCallItem[] | null
  base_tools: ToolCallItem[] | null
  target_tools: ToolCallItem[] | null
  base_trajectory: TrajectoryTelemetry | null
  target_trajectory: TrajectoryTelemetry | null
  steps_delta: number | null
}
export interface CaseGateRuleAttribution {
  rule_id: string
  source: 'EVAL' | 'BASELINE_DELTA' | 'POLICY_INVARIANT'
  metric: string
  comparison: string
  threshold: string
  severity: 'BLOCK' | 'WARN'
  rule_outcome: string
  case_value: string | null
  attribution_reason:
    | 'CRITICAL_CASE_NOT_PASSED'
    | 'CASE_THRESHOLD_BREACH'
    | 'CASE_DELTA_BREACH'
    | 'UNKNOWN_REQUIRED_CASE'
}
export interface CaseDiffSide {
  case_result_id: string
  case_id: string
  status: string
  derived_status: string | null
  effective_status: string
  review_status: string
  actual_output: unknown
  failure_reason: string | null
  derived_reasons: string[]
  verification_stages: Record<string, unknown> | null
  external_trace_url: string | null
  output_truncated: boolean
}
export interface CaseDiffRow {
  case_key: string
  category: string
  is_critical: boolean
  requires_authoritative_verification: boolean
  evaluation_mode: string | null
  rule_statement: string | null
  pairing_status: 'MATCHED' | 'MODIFIED_CASE' | 'TARGET_ONLY' | 'BASE_ONLY'
  transition_kind: string
  base_status: string | null
  target_status: string | null
  output_changed: boolean | null
  metrics: CaseMetricDiff[]
  resources: CaseResourcesDiff
  rubric_diffs: RubricCriterionDiff[]
  tools_diff: CaseToolsDiff
  gate_attributions: CaseGateRuleAttribution[]
  input: unknown
  expected_output: unknown
  output_truncated: boolean
  base_side: CaseDiffSide | null
  target_side: CaseDiffSide | null
}
