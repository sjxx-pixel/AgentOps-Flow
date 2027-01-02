#!/usr/bin/env node
import { execFileSync } from 'node:child_process'
import fs from 'node:fs/promises'
import path from 'node:path'
import { pathToFileURL } from 'node:url'
import { parseArgs } from 'node:util'

import { runEval } from './runner.mjs'
import { ControlPlaneClient } from './transport.mjs'

const HEX_SHA_RE = /^(?:[0-9a-f]{40}|[0-9a-f]{64})$/

function detectGitRevision(cwd) {
  let branch = 'local'
  let sha = null
  try {
    const br = execFileSync('git', ['rev-parse', '--abbrev-ref', 'HEAD'], {
      cwd,
      stdio: ['ignore', 'pipe', 'ignore'],
      encoding: 'utf8',
    }).trim()
    if (br && br !== 'HEAD') branch = br.slice(0, 255)
    const head = execFileSync('git', ['rev-parse', 'HEAD'], {
      cwd,
      stdio: ['ignore', 'pipe', 'ignore'],
      encoding: 'utf8',
    }).trim()
    if (HEX_SHA_RE.test(head)) sha = head
  } catch {
    // non-git directory
  }
  return { branch, sha }
}

function isSuiteShape(val) {
  return Boolean(val && typeof val === 'object' && typeof val.name === 'string' && typeof val.task === 'function' && 'data' in val)
}

async function loadTsEvalSuites(targetPath, suiteFilter) {
  const absPath = path.resolve(targetPath)
  const mod = await import(pathToFileURL(absPath).href)
  const suites = []
  const seen = new Set()
  for (const val of Object.values(mod)) {
    if (isSuiteShape(val) && !seen.has(val)) {
      seen.add(val)
      suites.push(val)
    } else if (Array.isArray(val)) {
      for (const item of val) {
        if (isSuiteShape(item) && !seen.has(item)) {
          seen.add(item)
          suites.push(item)
        }
      }
    }
  }
  const filtered = suiteFilter ? suites.filter((s) => s.name === suiteFilter) : suites
  if (!filtered.length) {
    throw new Error(`No defineEval(...) suite exported from '${targetPath}'`)
  }
  return filtered
}

function formatSuiteSummary(res, consoleUrl) {
  const runDoc = res.report.run
  const cases = res.report.cases
  const passCnt = cases.filter((c) => c.status === 'PASS').length
  const failCnt = cases.filter((c) => c.status === 'FAIL').length
  const errCnt = cases.filter((c) => c.status === 'ERROR').length
  const lines = [
    `=== AgentOpsFlow Local Eval (TS): ${res.suiteName} [SELF_REPORTED / LOCAL_SDK] ===`,
    `Cases: ${passCnt}/${cases.length} PASS | ${failCnt} FAIL | ${errCnt} ERROR (trials=${runDoc.total_trials})`,
  ]
  const metrics = runDoc.metrics_json || {}
  const mParts = Object.entries(metrics)
    .filter(([, v]) => v !== null)
    .sort(([a], [b]) => (a < b ? -1 : 1))
    .map(([k, v]) => `${k}=${v}`)
  if (mParts.length) lines.push(`Metrics: ${mParts.join('  ')}`)
  for (const c of cases) {
    if (c.status !== 'PASS') lines.push(`  [${c.status}] ${c.case_key}: ${c.failure_reason || ''}`)
  }
  if (res.submission) {
    const sub = res.submission
    const ev = sub.eval_run || {}
    const gp = sub.gate_preview || {}
    lines.push(`Control Plane: run_id=${ev.id} origin=${ev.origin} trust=${ev.trust_level}`)
    lines.push(`Gate Preview: ${gp.verdict || 'NONE'} (comparability=${sub.comparability || 'NO_BASELINE'})`)
    if (sub.workbench_path) {
      const base = (consoleUrl || '').replace(/\/+$/, '')
      lines.push(base ? `Workbench: ${base}${sub.workbench_path}` : `Workbench Path: ${sub.workbench_path}`)
    }
    lines.push(
      'Note: LOCAL_SDK runs are SELF_REPORTED inner-loop evidence and cannot pin protected Baselines or authorize Releases.',
    )
  }
  return lines.join('\n')
}

export async function runCli(argv, io = {}) {
  const writeOut = io.writeOut || ((s) => process.stdout.write(s))
  const writeErr = io.writeErr || ((s) => process.stderr.write(s))
  try {
    const cleaned = argv[0] === 'eval' ? argv.slice(1) : argv
    const { values, positionals } = parseArgs({
      args: cleaned,
      allowPositionals: true,
      options: {
        suite: { type: 'string' },
        project: { type: 'string' },
        push: { type: 'boolean', default: false },
        pipe: { type: 'string' },
        'api-url': { type: 'string' },
        token: { type: 'string' },
        'workspace-id': { type: 'string' },
        'console-url': { type: 'string' },
        output: { type: 'string' },
        trials: { type: 'string' },
        concurrency: { type: 'string' },
        branch: { type: 'string' },
        'commit-sha': { type: 'string' },
        'base-run-id': { type: 'string' },
        'allow-remote-control-plane': { type: 'boolean', default: false },
        'no-fail-on-gate': { type: 'boolean', default: false },
        help: { type: 'boolean', short: 'h', default: false },
      },
    })
    if (values.help || !positionals.length) {
      writeOut('Usage: aof-eval <file.ts|file.mjs> [--project SLUG] [--push] [--pipe auto|PATH] [--api-url URL]\n')
      return values.help ? 0 : 2
    }
    const target = positionals[0]
    const suites = await loadTsEvalSuites(target, values.suite)
    const gitRev = detectGitRevision(path.dirname(path.resolve(target)))
    const branch = values.branch || gitRev.branch
    const commitSha = values['commit-sha'] ?? gitRev.sha
    const project = values.project || process.env.AOF_PROJECT || undefined
    const consoleUrl = values['console-url'] || process.env.AOF_CONSOLE_URL || 'http://127.0.0.1:5173'

    const client = values.push
      ? new ControlPlaneClient({
          apiUrl: values['api-url'],
          pipe: values.pipe,
          token: values.token,
          workspaceId: values['workspace-id'],
          allowRemote: Boolean(values['allow-remote-control-plane']),
        })
      : null

    let anyFailed = false
    const results = []
    for (const suite of suites) {
      const res = await runEval(suite, {
        project,
        trials: values.trials ? Number(values.trials) : undefined,
        maxConcurrency: values.concurrency ? Number(values.concurrency) : undefined,
        commitSha,
      })
      if (client) {
        const sub = await client.submitLocalEval(res, {
          project,
          branch,
          commitSha,
          baseEvalRunId: values['base-run-id'] ?? null,
        })
        const verdict = sub?.gate_preview?.verdict
        if (!values['no-fail-on-gate'] && (verdict === 'FAIL' || verdict === 'ERROR')) {
          anyFailed = true
        }
      }
      if (!res.passed) anyFailed = true
      results.push(res)
      writeOut(formatSuiteSummary(res, consoleUrl) + '\n')
    }

    if (values.output) {
      const outPath = path.resolve(values.output)
      await fs.mkdir(path.dirname(outPath), { recursive: true })
      const doc = results.length === 1 ? results[0].report : results.map((r) => r.report)
      await fs.writeFile(outPath, JSON.stringify(doc, null, 2) + '\n', 'utf8')
    }
    return anyFailed ? 1 : 0
  } catch (err) {
    writeErr(`[aof-eval] ${err instanceof Error ? err.message : String(err)}\n`)
    return 2
  }
}

const isMain = process.argv[1] && path.resolve(process.argv[1]) === path.resolve(new URL(import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, '$1'))
if (isMain) {
  runCli(process.argv.slice(2)).then((code) => {
    process.exitCode = code
  })
}
