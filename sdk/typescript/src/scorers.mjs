import { sixDecimal, strictJsonEqual, toFiniteNumber } from './canonical.mjs'

const ASSERTION_KEY = '$aof_assertions'
const ALLOWED_OPS = new Set(['eq', 'exists', 'absent', 'type', 'in', 'range', 'length', 'set_eq'])
const ALLOWED_TYPES = new Set(['null', 'boolean', 'integer', 'number', 'string', 'array', 'object'])
const CUSTOM_NAME_RE = /^[A-Za-z0-9_.-]{1,64}$/
const MISSING = Symbol('MISSING')

function isScalar(v) {
  if (v === null) return true
  const t = typeof v
  if (t === 'boolean' || t === 'string') return true
  if (t === 'number') return Number.isFinite(v)
  return false
}

function scalarKey(v) {
  if (v === null) return 'null:'
  if (typeof v === 'boolean') return `bool:${v}`
  if (typeof v === 'number') return `num:${Number(v)}`
  return `str:${v}`
}

function resolvePath(doc, pathSegs) {
  let cur = doc
  for (const seg of pathSegs) {
    if (typeof seg === 'string') {
      if (!cur || typeof cur !== 'object' || Array.isArray(cur) || !Object.prototype.hasOwnProperty.call(cur, seg)) {
        return MISSING
      }
      cur = cur[seg]
    } else if (typeof seg === 'number' && Number.isInteger(seg) && seg >= 0) {
      if (!Array.isArray(cur) || seg >= cur.length) return MISSING
      cur = cur[seg]
    } else {
      throw new Error('INVALID_ASSERTION_PATH_SEGMENT')
    }
  }
  return cur
}

function jsonTypeMatches(val, expectedType) {
  switch (expectedType) {
    case 'null':
      return val === null
    case 'boolean':
      return typeof val === 'boolean'
    case 'integer':
      return typeof val === 'number' && Number.isInteger(val)
    case 'number':
      return typeof val === 'number' && Number.isFinite(val)
    case 'string':
      return typeof val === 'string'
    case 'array':
      return Array.isArray(val)
    case 'object':
      return Boolean(val) && typeof val === 'object' && !Array.isArray(val)
    default:
      return false
  }
}

function evalSinglePredicate(actual, pred) {
  const op = pred?.op
  if (typeof op !== 'string' || !ALLOWED_OPS.has(op)) {
    throw new Error(`UNSUPPORTED_ASSERTION_OP:${op}`)
  }
  if (!Array.isArray(pred.path) || pred.path.length > 8) {
    throw new Error('INVALID_ASSERTION_PATH')
  }
  const val = resolvePath(actual, pred.path)
  if (op === 'exists') return [val !== MISSING, 'MISSING_PATH']
  if (op === 'absent') return [val === MISSING, 'UNEXPECTED_PATH_PRESENT']
  if (val === MISSING) return [false, 'MISSING_PATH']
  if (op === 'eq') return [strictJsonEqual(val, pred.value), 'VALUE_MISMATCH']
  if (op === 'type') {
    if (!ALLOWED_TYPES.has(pred.type)) throw new Error('INVALID_ASSERTION_TYPE')
    return [jsonTypeMatches(val, pred.type), 'TYPE_MISMATCH']
  }
  if (op === 'in') {
    if (!Array.isArray(pred.values) || !pred.values.length) throw new Error('INVALID_ASSERTION_VALUES:in')
    return [pred.values.some((opt) => strictJsonEqual(val, opt)), 'NOT_IN_ALLOWED_VALUES']
  }
  if (op === 'range') {
    if (typeof val !== 'number' || !Number.isFinite(val)) return [false, 'NON_NUMERIC_VALUE']
    if ('min' in pred && val < Number(pred.min)) return [false, 'BELOW_MIN']
    if ('max' in pred && val > Number(pred.max)) return [false, 'ABOVE_MAX']
    return [true, 'OK']
  }
  if (op === 'length') {
    if (typeof val !== 'string' && !Array.isArray(val)) return [false, 'NON_SIZED_VALUE']
    if ('min' in pred && val.length < Number(pred.min)) return [false, 'LENGTH_BELOW_MIN']
    if ('max' in pred && val.length > Number(pred.max)) return [false, 'LENGTH_ABOVE_MAX']
    return [true, 'OK']
  }
  if (!Array.isArray(pred.values) || !pred.values.length || !pred.values.every(isScalar)) {
    throw new Error('INVALID_ASSERTION_VALUES:set_eq')
  }
  if (!Array.isArray(val) || !val.every(isScalar)) return [false, 'NOT_SCALAR_ARRAY']
  const leftSet = new Set(val.map(scalarKey))
  const rightSet = new Set(pred.values.map(scalarKey))
  const ok = leftSet.size === rightSet.size && [...leftSet].every((k) => rightSet.has(k))
  return [ok, 'SET_MISMATCH']
}

export function evaluateAofAssertions(actual, envelope) {
  const keys = Object.keys(envelope || {})
  if (keys.length !== 1 || keys[0] !== ASSERTION_KEY) {
    throw new Error('INVALID_ASSERTION_ENVELOPE_KEYS')
  }
  const body = envelope[ASSERTION_KEY]
  if (!body || typeof body !== 'object' || body.version !== 1) {
    throw new Error('INVALID_ASSERTION_BODY')
  }
  if (!Array.isArray(body.all) || body.all.length < 1 || body.all.length > 32) {
    throw new Error('INVALID_ASSERTION_PREDICATE_COUNT')
  }
  const failures = []
  body.all.forEach((pred, idx) => {
    const [ok, reason] = evalSinglePredicate(actual, pred)
    if (!ok) failures.push(`[${idx}]${pred?.op}:${reason}`)
  })
  return { passed: failures.length === 0, failures }
}

export function exactMatch() {
  return {
    name: 'ExactMatch',
    isBuiltin: true,
    run(evalCase, obs) {
      const exp = evalCase.expected_output
      if (exp === null || exp === undefined || (typeof exp === 'object' && !Array.isArray(exp) && ASSERTION_KEY in exp)) {
        return { status: 'SKIPPED', metrics: {} }
      }
      const matched = strictJsonEqual(obs.actual_output, exp)
      return {
        status: matched ? 'PASS' : 'FAIL',
        metrics: { ExactMatch: matched ? '1.000000' : '0.000000' },
        failure_reason: matched ? null : 'OUTPUT_MISMATCH',
      }
    },
  }
}

export function structuredAssertions() {
  return {
    name: 'StructuredAssertionPass',
    isBuiltin: true,
    run(evalCase, obs) {
      const exp = evalCase.expected_output
      if (!exp || typeof exp !== 'object' || Array.isArray(exp) || !(ASSERTION_KEY in exp)) {
        return { status: 'SKIPPED', metrics: {} }
      }
      try {
        const { passed, failures } = evaluateAofAssertions(obs.actual_output, exp)
        return {
          status: passed ? 'PASS' : 'FAIL',
          metrics: { StructuredAssertionPass: passed ? '1.000000' : '0.000000' },
          failure_reason: passed ? null : `STRUCTURED_ASSERTION_FAILED:${failures.join(',')}`,
        }
      } catch (err) {
        return {
          status: 'ERROR',
          metrics: { StructuredAssertionPass: null },
          failure_reason: err instanceof Error ? err.message : String(err),
        }
      }
    },
  }
}

function toolHasError(call) {
  if (call?.error) return true
  const res = call?.result
  if (res && typeof res === 'object' && !Array.isArray(res)) {
    if (res.error || res.ok === false || res.success === false) return true
    const st = String(res.status || '').toLowerCase()
    if (st === 'error' || st === 'failed' || st === 'timeout') return true
  }
  return false
}

export function toolTrajectory(options = {}) {
  return {
    name: 'ToolTrajectory',
    isBuiltin: true,
    run(evalCase, obs) {
      const specPol = evalCase.case_verification_spec?.trajectory_policy
      const pol = specPol && typeof specPol === 'object' ? { ...specPol } : {}
      if (options.allowExtraTools !== undefined) pol.allow_extra_tools = options.allowExtraTools
      if (options.maxSteps !== undefined) pol.max_steps = options.maxSteps
      if (options.forbidIdenticalRetries !== undefined) pol.forbid_identical_retries = options.forbidIdenticalRetries
      if (options.requireErrorRecovery !== undefined) pol.require_error_recovery = options.requireErrorRecovery

      const expTools = evalCase.expected_tools
      const hasPol = Object.keys(pol).length > 0
      if (expTools === null && !hasPol) return { status: 'SKIPPED', metrics: {} }
      const actTools = obs.actual_tools
      if (!Array.isArray(actTools)) {
        const errM = expTools !== null ? 'ToolSequenceMatch' : 'TrajectoryEfficiency'
        return { status: 'ERROR', metrics: { [errM]: null }, failure_reason: 'MISSING_TOOL_OBSERVATION' }
      }

      const expList = expTools || []
      const allowExtra = pol.allow_extra_tools === true
      const metrics = {}
      if (expTools !== null) {
        const seqOk =
          actTools.length === expList.length &&
          actTools.every(
            (a, i) => a.name === expList[i].name && strictJsonEqual(a.arguments || {}, expList[i].arguments || {}),
          )
        metrics.ToolSequenceMatch = seqOk ? '1.000000' : '0.000000'

        const expNames = new Set(expList.map((e) => e.name).filter(Boolean))
        const actNames = new Set(actTools.map((a) => a.name).filter(Boolean))
        const inter = [...expNames].filter((n) => actNames.has(n)).length
        let selScore = 0
        if (!expNames.size && (!actNames.size || allowExtra)) selScore = 1
        else if (expNames.size && actNames.size) {
          selScore = allowExtra ? inter / expNames.size : (2 * inter) / (expNames.size + actNames.size)
        }
        metrics.ToolSelectionAccuracy = sixDecimal(selScore) || '0.000000'

        if (expList.length > 0) {
          const used = new Set()
          let matched = 0
          for (const expCall of expList) {
            for (let idx = 0; idx < actTools.length; idx += 1) {
              if (used.has(idx)) continue
              if (
                actTools[idx].name === expCall.name &&
                strictJsonEqual(actTools[idx].arguments || {}, expCall.arguments || {})
              ) {
                used.add(idx)
                matched += 1
                break
              }
            }
          }
          metrics.ToolArgumentAccuracy = sixDecimal(matched / expList.length) || '0.000000'
        }
      }

      const totalSteps = actTools.length
      const maxSteps =
        Number.isInteger(pol.max_steps) && pol.max_steps >= 1
          ? pol.max_steps
          : expTools !== null
            ? Math.max(expList.length * 2, 10)
            : 10
      const forbidIdentical = pol.forbid_identical_retries !== false
      const requireRecovery = pol.require_error_recovery !== false

      let identicalRetries = 0
      for (let i = 1; i < actTools.length; i += 1) {
        if (
          actTools[i - 1].name === actTools[i].name &&
          strictJsonEqual(actTools[i - 1].arguments || {}, actTools[i].arguments || {})
        ) {
          identicalRetries += 1
        }
      }
      const stepFactor = totalSteps <= maxSteps ? 1 : maxSteps / totalSteps
      const dupFactor = forbidIdentical && totalSteps > 0 ? (totalSteps - identicalRetries) / totalSteps : 1
      metrics.TrajectoryEfficiency = sixDecimal(Math.min(stepFactor, dupFactor)) || '0.000000'

      const errIndices = []
      actTools.forEach((c, idx) => {
        if (toolHasError(c)) errIndices.push(idx)
      })
      const recovered = errIndices.filter((idx) => {
        const name = actTools[idx].name
        return name && actTools.slice(idx + 1).some((later) => later.name === name && !toolHasError(later))
      }).length
      metrics.ToolRecoveryRate = sixDecimal(errIndices.length === 0 ? 1 : recovered / errIndices.length) || '0.000000'

      const trajectory = {
        total_steps: totalSteps,
        max_steps: maxSteps,
        identical_retries: identicalRetries,
        error_calls: errIndices.length,
        recovered_errors: recovered,
        unrecovered_errors: errIndices.length - recovered,
        ...metrics,
      }
      const failures = []
      if (expTools !== null) {
        if (!allowExtra && metrics.ToolSequenceMatch === '0.000000') {
          failures.push('TOOL_SEQUENCE_OR_ARGUMENT_MISMATCH')
        } else if (allowExtra) {
          if (metrics.ToolSelectionAccuracy !== '1.000000') failures.push('TOOL_SELECTION_MISMATCH')
          if (expList.length > 0 && metrics.ToolArgumentAccuracy !== '1.000000') failures.push('TOOL_ARGUMENT_MISMATCH')
        }
      }
      if (hasPol) {
        if (totalSteps > maxSteps) failures.push('TRAJECTORY_MAX_STEPS_EXCEEDED')
        if (forbidIdentical && identicalRetries > 0) failures.push('TRAJECTORY_IDENTICAL_RETRY_LOOP')
        if (requireRecovery && trajectory.unrecovered_errors > 0) failures.push('TRAJECTORY_UNRECOVERED_TOOL_ERROR')
      }
      return {
        status: failures.length ? 'FAIL' : 'PASS',
        metrics,
        failure_reason: failures.length ? failures.join('; ') : null,
        trajectory,
      }
    },
  }
}

export function sourceAttribution(options = {}) {
  const recallK = options.recallK
  if (recallK !== undefined && (!Number.isInteger(recallK) || recallK < 1)) {
    throw new Error('recallK must be a positive integer')
  }
  return {
    name: 'SourceAttributionAccuracy',
    isBuiltin: true,
    run(evalCase, obs) {
      const expCtx = evalCase.expected_contexts
      if (expCtx === null) return { status: 'SKIPPED', metrics: {} }
      const actCtx = obs.retrieved_contexts
      if (!Array.isArray(actCtx)) {
        return {
          status: 'ERROR',
          metrics: { SourceAttributionAccuracy: null },
          failure_reason: 'MISSING_CONTEXT_OBSERVATION',
        }
      }
      const expSet = new Set(expCtx)
      const actSet = new Set(actCtx)
      const attrOk = expSet.size === actSet.size && [...expSet].every((c) => actSet.has(c))
      const metrics = { SourceAttributionAccuracy: attrOk ? '1.000000' : '0.000000' }
      if (recallK !== undefined && expSet.size > 0) {
        const topK = new Set(actCtx.slice(0, recallK))
        const hits = [...expSet].filter((c) => topK.has(c)).length
        metrics[`Recall@${recallK}`] = sixDecimal(hits / expSet.size) || '0.000000'
      }
      return {
        status: attrOk ? 'PASS' : 'FAIL',
        metrics,
        failure_reason: attrOk ? null : 'SOURCE_ATTRIBUTION_MISMATCH',
      }
    },
  }
}

export function defaultScorers() {
  return [structuredAssertions(), exactMatch(), toolTrajectory(), sourceAttribution()]
}

function canonicalCustomName(rawName) {
  let clean = String(rawName || '').trim()
  if (clean.startsWith('custom.')) clean = clean.slice('custom.'.length)
  if (!CUSTOM_NAME_RE.test(clean)) {
    throw new Error(`Custom scorer name '${rawName}' must match ^[A-Za-z0-9_.-]{1,64}$`)
  }
  return `custom.${clean}`
}

export function scorer(name, fn, options = {}) {
  const metricName = canonicalCustomName(name)
  const threshold = options.threshold !== undefined ? Number(options.threshold) : 1.0
  if (!Number.isFinite(threshold)) {
    throw new Error('scorer threshold must be a finite number')
  }
  return {
    name: metricName,
    isBuiltin: false,
    async run(evalCase, obs) {
      try {
        const raw = await fn({
          output: obs.actual_output,
          expected: evalCase.expected_output,
          input: evalCase.input,
          case: evalCase,
          tools: obs.actual_tools ?? null,
          contexts: obs.retrieved_contexts ?? null,
        })
        let val = raw
        let explicitPassed
        let reason = null
        let targetMetric = metricName
        if (raw && typeof raw === 'object' && 'value' in raw) {
          val = raw.value
          explicitPassed = raw.passed
          reason = raw.reason ?? null
          if (raw.name) targetMetric = canonicalCustomName(raw.name)
        }
        const num = typeof val === 'boolean' ? (val ? 1 : 0) : toFiniteNumber(val)
        const formatted = sixDecimal(num)
        if (num === null || formatted === null) {
          return {
            status: 'ERROR',
            metrics: { [targetMetric]: null },
            failure_reason: `INVALID_CUSTOM_SCORE:${targetMetric}`,
          }
        }
        const passed = explicitPassed !== undefined ? Boolean(explicitPassed) : num >= threshold
        return {
          status: passed ? 'PASS' : 'FAIL',
          metrics: { [targetMetric]: formatted },
          failure_reason: passed ? null : (reason || `CUSTOM_SCORER_FAILED:${targetMetric}`),
        }
      } catch (err) {
        return {
          status: 'ERROR',
          metrics: { [metricName]: null },
          failure_reason: `CUSTOM_SCORER_EXCEPTION:${metricName}:${err instanceof Error ? err.name : 'Error'}`,
        }
      }
    },
  }
}
