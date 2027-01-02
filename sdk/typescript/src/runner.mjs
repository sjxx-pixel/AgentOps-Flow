import crypto from 'node:crypto'
import fs from 'node:fs/promises'
import path from 'node:path'
import { performance } from 'node:perf_hooks'

import {
  DETERMINISTIC_ENGINE_VERSION,
  MAX_EXACT_NUMERIC,
  MAX_INT32,
  SDK_VERSION,
  STATUS_RANK,
  nearestRankPercentile,
  nonnegInt,
  normalizeEvalCase,
  normalizeToolCalls,
  sha256Canonical,
  sixDecimal,
  toFiniteNumber,
} from './canonical.mjs'
import { defaultScorers } from './scorers.mjs'

export function defineEval(definition) {
  if (!definition || typeof definition !== 'object' || typeof definition.name !== 'string' || !definition.name.trim()) {
    throw new Error('defineEval requires a non-empty suite name')
  }
  if (typeof definition.task !== 'function') {
    throw new Error('defineEval requires a task function')
  }
  return { ...definition }
}

async function resolveCases(data) {
  let resolved = typeof data === 'function' ? await data() : data
  if (typeof resolved === 'string') {
    const filePath = path.resolve(resolved)
    const text = (await fs.readFile(filePath, 'utf8')).trim()
    if (!text) throw new Error(`Dataset file '${filePath}' is empty`)
    if (filePath.toLowerCase().endsWith('.json')) {
      const parsed = JSON.parse(text)
      resolved = Array.isArray(parsed) ? parsed : parsed.cases
    } else {
      resolved = text
        .split(/\r?\n/)
        .filter((l) => l.trim())
        .map((l) => JSON.parse(l))
    }
  }
  if (!Array.isArray(resolved) || resolved.length === 0) {
    throw new Error('Evaluation suite must contain at least 1 EvalCase')
  }
  const cases = resolved.map((item, idx) => normalizeEvalCase(item, idx + 1))
  cases.sort((a, b) => (a.case_key < b.case_key ? -1 : a.case_key > b.case_key ? 1 : 0))
  const seen = new Set()
  for (const c of cases) {
    if (seen.has(c.case_key)) throw new Error(`Duplicate case_key '${c.case_key}'`)
    seen.add(c.case_key)
  }
  return cases
}

function isTaskOutputShape(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return false
  if (!Object.prototype.hasOwnProperty.call(raw, 'output')) return false
  const allowed = new Set([
    'output',
    'tools',
    'contexts',
    'prompt_tokens',
    'completion_tokens',
    'total_tokens',
    'cost_usd',
    'latency_ms',
    'external_trace_id',
  ])
  return Object.keys(raw).every((k) => allowed.has(k))
}

async function invokeTask(taskFn, evalCase) {
  const t0 = performance.now()
  try {
    const raw = await taskFn(evalCase.input, evalCase)
    const elapsed = Math.max(0, performance.now() - t0)
    if (isTaskOutputShape(raw)) {
      const tools = normalizeToolCalls(raw.tools)
      const pTok = nonnegInt(raw.prompt_tokens)
      const cTok = nonnegInt(raw.completion_tokens)
      let tTok = nonnegInt(raw.total_tokens)
      if (tTok === null && pTok !== null && cTok !== null && pTok + cTok <= MAX_INT32) {
        tTok = pTok + cTok
      }
      const explicitLat = toFiniteNumber(raw.latency_ms)
      return {
        actual_output: raw.output,
        actual_tools: tools,
        retrieved_contexts: Array.isArray(raw.contexts) ? raw.contexts.map(String) : null,
        prompt_tokens: pTok,
        completion_tokens: cTok,
        total_tokens: tTok,
        cost_usd: toFiniteNumber(raw.cost_usd),
        latency_ms: explicitLat !== null ? explicitLat : elapsed,
        external_trace_id: raw.external_trace_id ? String(raw.external_trace_id) : null,
      }
    }
    return {
      actual_output: raw,
      actual_tools: null,
      retrieved_contexts: null,
      prompt_tokens: null,
      completion_tokens: null,
      total_tokens: null,
      cost_usd: null,
      latency_ms: elapsed,
      external_trace_id: null,
    }
  } catch (err) {
    return {
      error: `TASK_EXCEPTION:${err instanceof Error ? err.name : 'Error'}`,
      latency_ms: Math.max(0, performance.now() - t0),
    }
  }
}

async function scoreCase(evalCase, obs, scorers) {
  if (obs.error) {
    return { status: 'ERROR', scores: {}, reason: String(obs.error), trajectory: null }
  }
  const merged = {}
  const statuses = []
  const reasons = []
  let trajectory = null

  for (const spec of scorers) {
    const res = await spec.run(evalCase, obs)
    if (res.status === 'SKIPPED') continue
    statuses.push(res.status)
    if (res.failure_reason) reasons.push(res.failure_reason)
    if (res.trajectory) trajectory = res.trajectory
    for (const [mName, mVal] of Object.entries(res.metrics || {})) {
      if (Object.prototype.hasOwnProperty.call(merged, mName)) {
        return {
          status: 'ERROR',
          scores: merged,
          reason: `METRIC_OWNERSHIP_CONFLICT:${mName}`,
          trajectory,
        }
      }
      merged[mName] = mVal
    }
  }
  if (!statuses.length && !Object.keys(merged).length) {
    return { status: 'ERROR', scores: {}, reason: 'NO_APPLICABLE_ASSERTIONS', trajectory: null }
  }
  const status = statuses.length
    ? statuses.reduce((best, cur) => ((STATUS_RANK[cur] ?? 0) < (STATUS_RANK[best] ?? 0) ? cur : best))
    : 'PASS'
  return {
    status,
    scores: merged,
    reason: status === 'PASS' ? null : (reasons.join('; ') || status),
    trajectory,
  }
}

function assembleSingleTrialReport({
  suiteName,
  cases,
  outcomes,
  scorerNames,
  pipelineRunId,
  datasetVersionId,
  commitSha,
  promptVersion,
  trialIndex,
}) {
  const configSha = sha256Canonical({
    provider: 'deterministic',
    sdk: 'aof-eval-sdk-ts',
    scorers: [...scorerNames].sort(),
  })
  const hasError = outcomes.some((o) => o.status === 'ERROR')
  const engineBlock = {
    provider: 'deterministic',
    version: DETERMINISTIC_ENGINE_VERSION,
    version_source: 'pinned_default',
    status: hasError ? 'ERROR' : 'COMPLETED',
    config_sha256: configSha,
    failure_reason: hasError ? 'DETERMINISTIC_CASE_ERROR' : null,
  }
  const evalConfigHash = sha256Canonical({
    engines: [
      {
        provider: 'deterministic',
        version: DETERMINISTIC_ENGINE_VERSION,
        config_sha256: configSha,
      },
    ],
  })

  const metricBuckets = {}
  const allMetricNames = new Set()
  const latencies = []
  const pTokens = []
  const cTokens = []
  const costs = []

  const wireCases = outcomes.map(({ evalCase, obs, status, scores, reason, trajectory }) => {
    for (const [mName, mVal] of Object.entries(scores)) {
      allMetricNames.add(mName)
      if (mVal !== null) {
        if (!metricBuckets[mName]) metricBuckets[mName] = []
        metricBuckets[mName].push(Number(mVal))
      }
    }
    if (typeof obs.latency_ms === 'number' && Number.isFinite(obs.latency_ms)) latencies.push(obs.latency_ms)
    if (obs.prompt_tokens !== null && obs.prompt_tokens !== undefined) pTokens.push(obs.prompt_tokens)
    if (obs.completion_tokens !== null && obs.completion_tokens !== undefined) cTokens.push(obs.completion_tokens)
    if (typeof obs.cost_usd === 'number' && Number.isFinite(obs.cost_usd)) costs.push(obs.cost_usd)

    const engRes = {
      deterministic: {
        status,
        metrics: scores,
        failure_reason: status === 'PASS' ? null : reason,
      },
    }
    const evidenceDoc = { engines: engRes }
    if (!obs.error && 'actual_output' in obs) evidenceDoc.aof_actual_output = obs.actual_output
    if (trajectory) evidenceDoc.trajectory = trajectory
    if (
      obs.prompt_tokens !== null ||
      obs.completion_tokens !== null ||
      obs.total_tokens !== null ||
      obs.cost_usd !== null ||
      obs.latency_ms !== null
    ) {
      evidenceDoc.telemetry = {
        prompt_tokens: obs.prompt_tokens ?? null,
        completion_tokens: obs.completion_tokens ?? null,
        total_tokens: obs.total_tokens ?? null,
        cost_usd: sixDecimal(obs.cost_usd),
        latency_ms: sixDecimal(obs.latency_ms),
      }
    }
    return {
      case_key: evalCase.case_key,
      input_hash: sha256Canonical(evalCase.input),
      status,
      actual_output_artifact_id: null,
      metric_scores_json: scores,
      actual_tools_json: obs.actual_tools ?? null,
      latency_ms: sixDecimal(obs.latency_ms),
      tokens: obs.total_tokens ?? null,
      cost_usd: sixDecimal(obs.cost_usd),
      failure_reason: status === 'PASS' ? null : reason,
      evidence_json: evidenceDoc,
      engine_results: engRes,
      external_trace_id: obs.external_trace_id ?? null,
    }
  })

  const n = cases.length
  const runStatus = hasError ? 'ERROR' : 'COMPLETED'
  const runMetrics = {}
  for (const mName of [...allMetricNames].sort()) {
    const vals = metricBuckets[mName] || []
    runMetrics[mName] = vals.length ? sixDecimal(vals.reduce((a, b) => a + b, 0) / vals.length) : null
  }
  const sumP = n > 0 && pTokens.length === n ? pTokens.reduce((a, b) => a + b, 0) : null
  const sumC = n > 0 && cTokens.length === n ? cTokens.reduce((a, b) => a + b, 0) : null
  const sumCost = n > 0 && costs.length === n ? costs.reduce((a, b) => a + b, 0) : null
  const hasLat = n > 0 && latencies.length === n

  return {
    schema_version: 1,
    run: {
      pipeline_run_id: pipelineRunId,
      commit_sha: commitSha ?? null,
      dataset_version_id: datasetVersionId,
      prompt_version: promptVersion ?? null,
      evaluator_type: 'deterministic',
      evaluator_version: DETERMINISTIC_ENGINE_VERSION,
      eval_config_hash: evalConfigHash,
      model_config_json: null,
      env_fingerprint_json: {
        aof_engines: [engineBlock],
        aof_local_sdk: {
          language: 'typescript',
          sdk_version: SDK_VERSION,
          suite_name: suiteName,
        },
      },
      engines: [engineBlock],
      engine_versions: { deterministic: DETERMINISTIC_ENGINE_VERSION },
      trial_index: trialIndex,
      total_trials: 1,
      metrics_json: runStatus === 'COMPLETED' ? runMetrics : null,
      p50_latency_ms: hasLat ? nearestRankPercentile(latencies, 50) : null,
      p95_latency_ms: hasLat ? nearestRankPercentile(latencies, 95) : null,
      prompt_tokens: sumP !== null && sumP <= MAX_INT32 ? sumP : null,
      completion_tokens: sumC !== null && sumC <= MAX_INT32 ? sumC : null,
      estimated_cost_usd: sumCost !== null && sumCost <= MAX_EXACT_NUMERIC ? sixDecimal(sumCost) : null,
      status: runStatus,
      failure_reason: hasError ? 'One or more Eval Cases errored' : null,
    },
    cases: wireCases,
  }
}

function mergeMultitrialReports(trialReports, maxConcurrency) {
  const totalTrials = trialReports.length
  if (totalTrials === 1) return trialReports[0]

  const baseRun = { ...trialReports[0].run }
  const orderedKeys = trialReports[0].cases.map((c) => c.case_key)
  const byKey = Object.fromEntries(orderedKeys.map((k) => [k, []]))
  for (const rep of trialReports) {
    for (const row of rep.cases) byKey[row.case_key].push(row)
  }

  const runBuckets = {}
  const allLatencies = []
  const mergedCases = orderedKeys.map((key) => {
    const samples = byKey[key]
    const statuses = new Set()
    const metricNames = new Set()
    const reasons = []
    const aofTrials = samples.map((sample, i) => {
      const idx = i + 1
      const st = sample.status
      const rsn = sample.failure_reason || (st !== 'PASS' ? `TRIAL_${idx}_${st}` : null)
      statuses.add(st)
      if (rsn) reasons.push(`t${idx}:${rsn}`)
      const mScores = { ...(sample.metric_scores_json || {}) }
      Object.keys(mScores).forEach((m) => metricNames.add(m))
      const ev = sample.evidence_json || {}
      const entry = {
        trial_index: idx,
        status: st,
        metric_scores_json: mScores,
        failure_reason: rsn,
      }
      if ('aof_actual_output' in ev) entry.actual_output = ev.aof_actual_output
      const lat = toFiniteNumber(sample.latency_ms)
      if (lat !== null) allLatencies.push(lat)
      return entry
    })

    const caseStatus = statuses.has('ERROR') ? 'ERROR' : statuses.size === 1 && statuses.has('PASS') ? 'PASS' : 'FAIL'
    const caseScores = {}
    for (const mName of [...metricNames].sort()) {
      const vals = aofTrials.map((t) => toFiniteNumber(t.metric_scores_json[mName]))
      if (vals.some((v) => v === null)) {
        caseScores[mName] = null
      } else {
        const mean = vals.reduce((a, b) => a + b, 0) / totalTrials
        caseScores[mName] = sixDecimal(mean)
        if (!runBuckets[mName]) runBuckets[mName] = []
        runBuckets[mName].push(mean)
      }
    }

    const last = samples[samples.length - 1]
    const engMerged = {
      deterministic: {
        status: caseStatus,
        metrics: caseScores,
        failure_reason: caseStatus === 'PASS' ? null : (reasons.join('; ') || null),
      },
    }
    const evDoc = { ...(last.evidence_json || {}), aof_trials: aofTrials, engines: engMerged }
    const lats = samples.map((s) => toFiniteNumber(s.latency_ms))
    const toks = samples.map((s) => nonnegInt(s.tokens))
    const csts = samples.map((s) => toFiniteNumber(s.cost_usd))

    return {
      ...last,
      status: caseStatus,
      metric_scores_json: caseScores,
      latency_ms: lats.every((v) => v !== null) ? sixDecimal(lats.reduce((a, b) => a + b, 0) / totalTrials) : null,
      tokens: toks.every((v) => v !== null) ? toks.reduce((a, b) => a + b, 0) : null,
      cost_usd: csts.every((v) => v !== null) ? sixDecimal(csts.reduce((a, b) => a + b, 0)) : null,
      failure_reason: caseStatus === 'PASS' ? null : (reasons.join('; ') || null),
      evidence_json: evDoc,
      engine_results: engMerged,
    }
  })

  const anyErr =
    trialReports.some((r) => r.run.status === 'ERROR') || mergedCases.some((c) => c.status === 'ERROR')
  const runStatus = anyErr ? 'ERROR' : 'COMPLETED'
  const pVals = trialReports.map((r) => nonnegInt(r.run.prompt_tokens))
  const cVals = trialReports.map((r) => nonnegInt(r.run.completion_tokens))
  const costVals = trialReports.map((r) => toFiniteNumber(r.run.estimated_cost_usd))
  const hasLat = orderedKeys.length * totalTrials > 0 && allLatencies.length === orderedKeys.length * totalTrials
  const runMetrics = {}
  for (const mName of Object.keys(runBuckets).sort()) {
    const vals = runBuckets[mName]
    runMetrics[mName] = sixDecimal(vals.reduce((a, b) => a + b, 0) / vals.length)
  }

  return {
    schema_version: 1,
    run: {
      ...baseRun,
      env_fingerprint_json: {
        ...(baseRun.env_fingerprint_json || {}),
        aof_sampling: {
          version: 1,
          aggregation_policy: 'strict-v1',
          total_trials: totalTrials,
          eval_concurrency: Math.max(1, Math.min(16, maxConcurrency)),
        },
      },
      trial_index: 1,
      total_trials: totalTrials,
      metrics_json: runStatus === 'COMPLETED' ? runMetrics : null,
      p50_latency_ms: hasLat ? nearestRankPercentile(allLatencies, 50) : null,
      p95_latency_ms: hasLat ? nearestRankPercentile(allLatencies, 95) : null,
      prompt_tokens: pVals.every((v) => v !== null) ? pVals.reduce((a, b) => a + b, 0) : null,
      completion_tokens: cVals.every((v) => v !== null) ? cVals.reduce((a, b) => a + b, 0) : null,
      estimated_cost_usd: costVals.every((v) => v !== null) ? sixDecimal(costVals.reduce((a, b) => a + b, 0)) : null,
      status: runStatus,
      failure_reason: anyErr ? 'One or more multi-trial Eval Cases errored' : null,
    },
    cases: mergedCases,
  }
}

async function mapWithConcurrency(items, limit, worker) {
  const results = new Array(items.length)
  let cursor = 0
  const runners = Array.from({ length: Math.min(limit, items.length) }, async () => {
    while (cursor < items.length) {
      const idx = cursor
      cursor += 1
      results[idx] = await worker(items[idx], idx)
    }
  })
  await Promise.all(runners)
  return results
}

export async function runEval(suite, options = {}) {
  const effTrials = Number(options.trials ?? suite.trials ?? 1)
  if (!Number.isInteger(effTrials) || effTrials < 1 || effTrials > 5) {
    throw new Error('trials must be an integer between 1 and 5')
  }
  const effConc = Math.max(1, Math.min(16, Number(options.maxConcurrency ?? suite.maxConcurrency ?? 4)))
  const cases = await resolveCases(suite.data)
  const scorers = suite.scorers && suite.scorers.length ? suite.scorers : defaultScorers()
  const scorerNames = scorers.map((s) => s.name)
  const pipelineRunId = options.pipelineRunId || crypto.randomUUID()
  const datasetVersionId = options.datasetVersionId || crypto.randomUUID()

  const trialReports = []
  for (let tIdx = 1; tIdx <= effTrials; tIdx += 1) {
    const outcomes = await mapWithConcurrency(cases, effConc, async (evalCase) => {
      const obs = await invokeTask(suite.task, evalCase)
      const { status, scores, reason, trajectory } = await scoreCase(evalCase, obs, scorers)
      return { evalCase, obs, status, scores, reason, trajectory }
    })
    trialReports.push(
      assembleSingleTrialReport({
        suiteName: suite.name,
        cases,
        outcomes,
        scorerNames,
        pipelineRunId,
        datasetVersionId,
        commitSha: options.commitSha ?? null,
        promptVersion: suite.promptVersion ?? null,
        trialIndex: tIdx,
      }),
    )
  }

  const report = mergeMultitrialReports(trialReports, effConc)
  const passed = report.run.status === 'COMPLETED' && report.cases.every((c) => c.status === 'PASS')
  return {
    suiteName: suite.name,
    project: options.project ?? suite.project ?? null,
    cases,
    report,
    passed,
  }
}
