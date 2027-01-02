import type { EvaluationCandidate } from './contracts'

export type FailureLogFormat = 'otlp_json' | 'openinference_json' | 'jsonl'
export type FailureLogFormatHint = 'auto' | FailureLogFormat
export type FailureRecordStatus = 'ERROR' | 'FAILED' | 'LOW_SCORE' | 'OK'
export type FailureSkipReason = 'EMPTY_TRACE_INPUT' | 'DUPLICATE_CANDIDATE'

export interface NormalizedFailureRecordView {
  record_id: string
  trace_id?: string | null
  span_id?: string | null
  source_format: FailureLogFormat
  name?: string | null
  status: FailureRecordStatus
  is_failure: boolean
  failure_summary?: string | null
  input_payload: unknown
  observed_output?: unknown
  observed_tools: Record<string, unknown>[]
  retrieved_contexts: string[]
  score?: string | null
  latency_ms?: string | null
  tags: string[]
  timestamp?: string | null
  external_trace_url?: string | null
  metadata?: Record<string, unknown>
  selectable: boolean
  skip_reason?: FailureSkipReason | null
}

export interface ParseFailureLogsRequest {
  payload?: string
  records?: Record<string, unknown>[]
  format_hint?: FailureLogFormatHint
  failed_only?: boolean
  tag?: string
  max_score?: string
  limit?: number
}

export interface ParseFailureLogsResponse {
  detected_format: FailureLogFormat
  total_parsed: number
  failed_count: number
  matched_count: number
  truncated: boolean
  records: NormalizedFailureRecordView[]
  warnings: string[]
}

export interface ImportFailureLogsRequest {
  payload?: string
  records?: Record<string, unknown>[]
  format_hint?: FailureLogFormatHint
  failed_only?: boolean
  tag?: string
  max_score?: string
  limit?: number
  selected_record_ids?: string[]
}

export interface StageCandidatesResult {
  candidates: EvaluationCandidate[]
  rejected?: { case_key: string; reason: string }[]
}

export interface HistoricalObservationEvidence {
  evidence_tier?: string
  failure_record_id?: string
  trace_id?: string | null
  langfuse_trace_id?: string | null
  span_id?: string | null
  source_format?: FailureLogFormat | string
  trace_name?: string | null
  external_trace_url?: string | null
  status?: string
  failure_summary?: string | null
  score?: string | null
  latency_ms?: string | null
  tags?: string[]
  timestamp?: string | null
  observed_output?: unknown
  observed_tools?: Record<string, unknown>[]
  retrieved_contexts?: string[]
  metadata?: Record<string, unknown>
  eval_run_id?: string
  case_result_id?: string
  diagnostic_report_id?: string
}
