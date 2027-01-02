import crypto from 'node:crypto'

export const SDK_VERSION = '0.9.2'
export const DETERMINISTIC_ENGINE_VERSION = '1.0.0'
export const MAX_EXACT_NUMERIC = 999999.999999
export const MAX_INT32 = 2147483647
export const STATUS_RANK = { ERROR: 0, FAIL: 1, SKIPPED: 2, PASS: 3 }

export function canonicalJsonString(value) {
  if (value === null) return 'null'
  const t = typeof value
  if (t === 'boolean') return value ? 'true' : 'false'
  if (t === 'number') {
    if (!Number.isFinite(value)) {
      throw new Error('Non-finite number in canonical JSON')
    }
    return JSON.stringify(value)
  }
  if (t === 'string') return JSON.stringify(value)
  if (Array.isArray(value)) {
    return '[' + value.map((item) => canonicalJsonString(item === undefined ? null : item)).join(',') + ']'
  }
  if (t === 'object') {
    const keys = Object.keys(value).filter((k) => value[k] !== undefined).sort()
    const parts = keys.map((k) => `${JSON.stringify(k)}:${canonicalJsonString(value[k])}`)
    return '{' + parts.join(',') + '}'
  }
  throw new Error(`Unsupported value in canonical JSON: ${t}`)
}

export function sha256Canonical(value) {
  return crypto.createHash('sha256').update(canonicalJsonString(value), 'utf8').digest('hex')
}

export function toFiniteNumber(value) {
  if (value === null || value === undefined || typeof value === 'boolean') return null
  if (typeof value === 'number') return Number.isFinite(value) ? value : null
  if (typeof value === 'string' && value.trim() !== '') {
    const n = Number(value)
    return Number.isFinite(n) ? n : null
  }
  return null
}

export function sixDecimal(value) {
  const n = toFiniteNumber(value)
  if (n === null || n < 0 || n > MAX_EXACT_NUMERIC) return null
  return n.toFixed(6)
}

export function nonnegInt(value) {
  if (typeof value !== 'number' || !Number.isInteger(value) || value < 0 || value > MAX_INT32) {
    return null
  }
  return value
}

export function nearestRankPercentile(samples, pct) {
  if (!samples.length) return null
  const ordered = [...samples].sort((a, b) => a - b)
  const idx = Math.max(0, Math.min(ordered.length - 1, Math.ceil((pct / 100) * ordered.length) - 1))
  return sixDecimal(ordered[idx])
}

export function strictJsonEqual(left, right) {
  if (left === right) {
    if (typeof left === 'number') return Number.isFinite(left)
    return true
  }
  if (typeof left !== typeof right || left === null || right === null) return false
  if (typeof left === 'number') return false
  if (Array.isArray(left) || Array.isArray(right)) {
    if (!Array.isArray(left) || !Array.isArray(right) || left.length !== right.length) return false
    return left.every((item, idx) => strictJsonEqual(item, right[idx]))
  }
  if (typeof left === 'object') {
    const lKeys = Object.keys(left)
    const rKeys = Object.keys(right)
    if (lKeys.length !== rKeys.length) return false
    return lKeys.every((k) => Object.prototype.hasOwnProperty.call(right, k) && strictJsonEqual(left[k], right[k]))
  }
  return false
}

export function normalizeToolCalls(rawTools) {
  if (rawTools === undefined || rawTools === null) return null
  if (!Array.isArray(rawTools)) {
    throw new Error('tools must be an array')
  }
  return rawTools.map((item) => {
    if (!item || typeof item !== 'object') {
      throw new Error('Each tool call must be an object')
    }
    const fn = item.function && typeof item.function === 'object' ? item.function : null
    const name = String(fn?.name ?? item.name ?? item.tool ?? '')
    let args = fn ? fn.arguments : (item.arguments ?? item.args ?? item.tool_input ?? {})
    if (typeof args === 'string') {
      args = args.trim() ? JSON.parse(args) : {}
    }
    if (!name || !args || typeof args !== 'object' || Array.isArray(args)) {
      throw new Error("Tool call requires non-empty 'name' and object 'arguments'")
    }
    return {
      name,
      arguments: { ...args },
      result: item.result !== undefined ? item.result : (item.output ?? null),
    }
  })
}

export function normalizeEvalCase(raw, index = 1) {
  if (!raw || typeof raw !== 'object') {
    throw new Error(`Case #${index} must be an object`)
  }
  const key = String(raw.case_key || `case-${index}`).trim()
  const input = 'input_json' in raw ? raw.input_json : raw.input
  if (input === undefined || input === null) {
    throw new Error(`Case '${key}' requires 'input' (or 'input_json')`)
  }
  const expectedOutput =
    'expected_output_json' in raw ? raw.expected_output_json : (raw.expected_output ?? raw.expected ?? null)
  const expectedTools =
    'expected_tools_json' in raw ? raw.expected_tools_json : (raw.expected_tools ?? null)
  const expectedContexts =
    'expected_contexts_json' in raw ? raw.expected_contexts_json : (raw.expected_contexts ?? null)
  const tags = 'tags_json' in raw ? raw.tags_json : (raw.tags ?? [])
  const spec =
    'case_verification_spec_json' in raw ? raw.case_verification_spec_json : (raw.case_verification_spec ?? null)

  return {
    case_key: key,
    input,
    expected_output: expectedOutput,
    expected_tools: Array.isArray(expectedTools)
      ? expectedTools.map((t) => ({ name: String(t.name), arguments: { ...(t.arguments || {}) } }))
      : null,
    expected_contexts: Array.isArray(expectedContexts) ? expectedContexts.map(String) : null,
    category: String(raw.category || 'general').trim() || 'general',
    tags: [...new Set((tags || []).map(String))],
    is_critical: Boolean(raw.is_critical),
    requires_authoritative_verification: Boolean(raw.requires_authoritative_verification),
    evaluation_mode: raw.evaluation_mode ?? null,
    case_verification_spec: spec && typeof spec === 'object' ? { ...spec } : null,
  }
}

export function toDatasetCaseWire(c) {
  const doc = {
    case_key: c.case_key,
    category: c.category || 'general',
    tags_json: c.tags || [],
    is_critical: Boolean(c.is_critical),
    requires_authoritative_verification: Boolean(c.requires_authoritative_verification),
    input_json: c.input,
    expected_output_json: c.expected_output ?? null,
    expected_tools_json: c.expected_tools ?? null,
    expected_contexts_json: c.expected_contexts ?? null,
  }
  if (c.evaluation_mode) doc.evaluation_mode = c.evaluation_mode
  if (c.case_verification_spec) doc.case_verification_spec_json = c.case_verification_spec
  return doc
}
