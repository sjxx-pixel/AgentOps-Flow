export interface ToolCall {
  name: string
  arguments?: Record<string, unknown>
  result?: unknown
}

export interface TaskOutput<TOut = unknown> {
  output: TOut
  tools?: ToolCall[]
  contexts?: string[]
  prompt_tokens?: number
  completion_tokens?: number
  total_tokens?: number
  cost_usd?: string | number
  latency_ms?: string | number
  external_trace_id?: string
}

export interface EvalCase<TIn = unknown, TExpected = unknown> {
  case_key: string
  input: TIn
  expected_output?: TExpected
  expected_tools?: { name: string; arguments?: Record<string, unknown> }[]
  expected_contexts?: string[]
  category?: string
  tags?: string[]
  is_critical?: boolean
  requires_authoritative_verification?: boolean
  evaluation_mode?: 'DETERMINISTIC_COMPONENT' | 'HYBRID' | 'SEMANTIC_OR_HUMAN'
  case_verification_spec?: Record<string, unknown>
}

export interface Score {
  value: number | boolean | string
  name?: string
  passed?: boolean
  reason?: string | null
}

export interface ScorerContext<TIn = unknown, TOut = unknown, TExpected = unknown> {
  output: TOut
  expected: TExpected | undefined
  input: TIn
  case: EvalCase<TIn, TExpected>
  tools: ToolCall[] | null
  contexts: string[] | null
}

export interface ScorerOutcome {
  status: 'PASS' | 'FAIL' | 'ERROR' | 'SKIPPED'
  metrics: Record<string, string | null>
  failure_reason?: string | null
  trajectory?: Record<string, unknown> | null
}

export interface ScorerSpec {
  readonly name: string
  readonly isBuiltin: boolean
  run(evalCase: EvalCase, observation: Record<string, unknown>): ScorerOutcome | Promise<ScorerOutcome>
}

export interface EvalDefinition<TIn = unknown, TOut = unknown, TExpected = unknown> {
  name: string
  project?: string
  promptVersion?: string
  trials?: number
  maxConcurrency?: number
  data:
    | EvalCase<TIn, TExpected>[]
    | string
    | (() => EvalCase<TIn, TExpected>[] | Promise<EvalCase<TIn, TExpected>[]>)
  task: (
    input: TIn,
    evalCase: EvalCase<TIn, TExpected>,
  ) => TOut | TaskOutput<TOut> | Promise<TOut | TaskOutput<TOut>>
  scorers?: ScorerSpec[]
}

export interface EvalSuiteResult {
  suiteName: string
  project: string | null
  cases: EvalCase[]
  report: Record<string, any>
  passed: boolean
  submission?: Record<string, any>
}

export interface ControlPlaneClientOptions {
  apiUrl?: string
  pipe?: string
  token?: string
  workspaceId?: string
  allowRemote?: boolean
  timeoutMs?: number
}

export declare class ControlPlaneClient {
  readonly apiUrl: string | null
  readonly pipe: string | null
  workspaceId: string | null
  constructor(options?: ControlPlaneClientOptions)
  discoverWorkspaceId(): Promise<string>
  resolveProjectId(projectRef: string): Promise<string>
  submitLocalEval(
    result: EvalSuiteResult,
    options?: {
      project?: string
      branch?: string
      commitSha?: string | null
      baseEvalRunId?: string | null
      idempotencyKey?: string
    },
  ): Promise<Record<string, any>>
}

export declare function sha256Canonical(value: unknown): string
export declare function sixDecimal(value: unknown): string | null
export declare function strictJsonEqual(left: unknown, right: unknown): boolean
export declare function exactMatch(): ScorerSpec
export declare function structuredAssertions(): ScorerSpec
export declare function toolTrajectory(options?: {
  allowExtraTools?: boolean
  maxSteps?: number
  forbidIdenticalRetries?: boolean
  requireErrorRecovery?: boolean
}): ScorerSpec
export declare function sourceAttribution(options?: { recallK?: number }): ScorerSpec
export declare function scorer<TIn = unknown, TOut = unknown, TExpected = unknown>(
  name: string,
  fn: (ctx: ScorerContext<TIn, TOut, TExpected>) => number | boolean | Score | Promise<number | boolean | Score>,
  options?: { threshold?: number },
): ScorerSpec
export declare function defineEval<TIn = unknown, TOut = unknown, TExpected = unknown>(
  definition: EvalDefinition<TIn, TOut, TExpected>,
): EvalDefinition<TIn, TOut, TExpected>
export declare function runEval(
  suite: EvalDefinition<any, any, any>,
  options?: {
    project?: string
    trials?: number
    maxConcurrency?: number
    pipelineRunId?: string
    datasetVersionId?: string
    commitSha?: string | null
  },
): Promise<EvalSuiteResult>
