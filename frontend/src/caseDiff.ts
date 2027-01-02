import type { ToolCallItem } from './contracts'

export interface SideBySideDiffRow {
  leftLineNo: number | null
  leftText: string
  leftKind: 'same' | 'remove' | 'empty'
  rightLineNo: number | null
  rightText: string
  rightKind: 'same' | 'add' | 'empty'
}

export interface SideBySideDiffResult {
  identical: boolean
  truncated: boolean
  rows: SideBySideDiffRow[]
  addedCount: number
  removedCount: number
}

export interface ToolStepDiffRow {
  index: number
  status: 'same' | 'args_changed' | 'tool_changed' | 'added' | 'removed'
  baseTool: ToolCallItem | null
  targetTool: ToolCallItem | null
  expectedTool: ToolCallItem | null
}

function canonicalizeValue(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(canonicalizeValue)
  if (value && typeof value === 'object') {
    const out: Record<string, unknown> = {}
    for (const key of Object.keys(value as Record<string, unknown>).sort()) {
      out[key] = canonicalizeValue((value as Record<string, unknown>)[key])
    }
    return out
  }
  return value
}

export function formatDiffText(value: unknown): string {
  if (value === undefined || value === null) return ''
  if (typeof value === 'string') return value.replace(/\r\n/g, '\n')
  try {
    return JSON.stringify(canonicalizeValue(value), null, 2)
  } catch {
    return String(value)
  }
}

type RawOp =
  | { kind: 'same'; leftLineNo: number; rightLineNo: number; text: string }
  | { kind: 'remove'; leftLineNo: number; text: string }
  | { kind: 'add'; rightLineNo: number; text: string }

function computeLcsOps(left: string[], right: string[]): RawOp[] {
  const n = left.length
  const m = right.length
  const dp = Array.from({ length: n + 1 }, () => new Int32Array(m + 1))
  for (let i = n - 1; i >= 0; i--) {
    for (let j = m - 1; j >= 0; j--) {
      dp[i][j] = left[i] === right[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1])
    }
  }
  const ops: RawOp[] = []
  let i = 0
  let j = 0
  while (i < n && j < m) {
    if (left[i] === right[j]) {
      ops.push({ kind: 'same', leftLineNo: i + 1, rightLineNo: j + 1, text: left[i] })
      i++
      j++
    } else if (dp[i + 1][j] >= dp[i][j + 1]) {
      ops.push({ kind: 'remove', leftLineNo: i + 1, text: left[i] })
      i++
    } else {
      ops.push({ kind: 'add', rightLineNo: j + 1, text: right[j] })
      j++
    }
  }
  while (i < n) {
    ops.push({ kind: 'remove', leftLineNo: i + 1, text: left[i] })
    i++
  }
  while (j < m) {
    ops.push({ kind: 'add', rightLineNo: j + 1, text: right[j] })
    j++
  }
  return ops
}

export function computeSideBySideDiff(
  baseValue: unknown,
  targetValue: unknown,
  maxLines = 300,
): SideBySideDiffResult {
  const baseText = formatDiffText(baseValue)
  const targetText = formatDiffText(targetValue)
  if (baseText === targetText) {
    const lines = baseText ? baseText.split('\n') : ['']
    const truncated = lines.length > maxLines
    const sliced = lines.slice(0, maxLines)
    return {
      identical: true,
      truncated,
      addedCount: 0,
      removedCount: 0,
      rows: sliced.map((text, idx) => ({
        leftLineNo: baseText ? idx + 1 : null,
        leftText: text,
        leftKind: 'same',
        rightLineNo: targetText ? idx + 1 : null,
        rightText: text,
        rightKind: 'same',
      })),
    }
  }

  const rawLeft = baseText ? baseText.split('\n') : []
  const rawRight = targetText ? targetText.split('\n') : []
  const truncated = rawLeft.length > maxLines || rawRight.length > maxLines
  const left = rawLeft.slice(0, maxLines)
  const right = rawRight.slice(0, maxLines)

  const ops = computeLcsOps(left, right)
  const rows: SideBySideDiffRow[] = []
  let addedCount = 0
  let removedCount = 0
  let idx = 0

  while (idx < ops.length) {
    const op = ops[idx]
    if (op.kind === 'same') {
      rows.push({
        leftLineNo: op.leftLineNo,
        leftText: op.text,
        leftKind: 'same',
        rightLineNo: op.rightLineNo,
        rightText: op.text,
        rightKind: 'same',
      })
      idx++
      continue
    }
    const removes: Extract<RawOp, { kind: 'remove' }>[] = []
    const adds: Extract<RawOp, { kind: 'add' }>[] = []
    while (idx < ops.length && ops[idx].kind !== 'same') {
      const cur = ops[idx]
      if (cur.kind === 'remove') removes.push(cur)
      else if (cur.kind === 'add') adds.push(cur)
      idx++
    }
    removedCount += removes.length
    addedCount += adds.length
    const span = Math.max(removes.length, adds.length)
    for (let k = 0; k < span; k++) {
      const rem = removes[k]
      const add = adds[k]
      rows.push({
        leftLineNo: rem ? rem.leftLineNo : null,
        leftText: rem ? rem.text : '',
        leftKind: rem ? 'remove' : 'empty',
        rightLineNo: add ? add.rightLineNo : null,
        rightText: add ? add.text : '',
        rightKind: add ? 'add' : 'empty',
      })
    }
  }

  return { identical: false, truncated, rows, addedCount, removedCount }
}

export function computeToolStepDiffs(
  baseTools?: ToolCallItem[] | null,
  targetTools?: ToolCallItem[] | null,
  expectedTools?: ToolCallItem[] | null,
): ToolStepDiffRow[] {
  const bList = Array.isArray(baseTools) ? baseTools : []
  const tList = Array.isArray(targetTools) ? targetTools : []
  const eList = Array.isArray(expectedTools) ? expectedTools : []
  const maxLen = Math.max(bList.length, tList.length, eList.length)
  const out: ToolStepDiffRow[] = []

  for (let i = 0; i < maxLen; i++) {
    const b = bList[i] ?? null
    const t = tList[i] ?? null
    const e = eList[i] ?? null
    let status: ToolStepDiffRow['status'] = 'same'
    if (!b && t) {
      status = 'added'
    } else if (b && !t) {
      status = 'removed'
    } else if (b && t) {
      const bName = String(b.name ?? '')
      const tName = String(t.name ?? '')
      if (bName !== tName) {
        status = 'tool_changed'
      } else if (formatDiffText(b.arguments ?? b) !== formatDiffText(t.arguments ?? t)) {
        status = 'args_changed'
      }
    }
    out.push({ index: i + 1, status, baseTool: b, targetTool: t, expectedTool: e })
  }
  return out
}

export function classifyDeltaPolarity(
  delta: string | number | null | undefined,
  higherIsBetter = true,
): 'improved' | 'regressed' | 'neutral' {
  if (delta === null || delta === undefined || delta === '') return 'neutral'
  const num = Number(delta)
  if (!Number.isFinite(num) || Math.abs(num) < 1e-9) return 'neutral'
  if (higherIsBetter) return num > 0 ? 'improved' : 'regressed'
  return num < 0 ? 'improved' : 'regressed'
}

export function formatSignedDelta(
  delta: string | number | null | undefined,
  maxFractionDigits = 4,
): string {
  if (delta === null || delta === undefined || delta === '') return '—'
  const num = Number(delta)
  if (!Number.isFinite(num)) return '—'
  const formatted = new Intl.NumberFormat('en-US', {
    minimumFractionDigits: 0,
    maximumFractionDigits: maxFractionDigits,
  }).format(Math.abs(num))
  if (Math.abs(num) < 1e-9) return '0'
  return (num > 0 ? '+' : '-') + formatted
}
