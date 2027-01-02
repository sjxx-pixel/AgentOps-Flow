import assert from 'node:assert/strict'
import http from 'node:http'
import net from 'node:net'
import fs from 'node:fs/promises'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'

import {
  ControlPlaneClient,
  defineEval,
  exactMatch,
  runEval,
  scorer,
  sha256Canonical,
  sourceAttribution,
  structuredAssertions,
  toolTrajectory,
} from '../src/index.mjs'
import { runCli } from '../src/cli.mjs'

test('TypeScript Eval SDK executes async tasks, built-in zero-LLM scorers, custom scorers, and strict-v1 multi-trial', async () => {
  assert.equal(
    sha256Canonical({ b: 2, a: [true, { y: 'z', x: 1 }] }),
    sha256Canonical({ a: [true, { x: 1, y: 'z' }], b: 2 }),
  )

  const conciseAnswer = scorer('concise_answer', ({ output }) => {
    const text = typeof output?.answer === 'string' ? output.answer : ''
    return text.length >= 5 && text.length <= 120 ? 1.0 : 0.0
  })

  const suite = defineEval({
    name: 'ts-order-support',
    project: 'order-support-agent',
    trials: 2,
    maxConcurrency: 2,
    data: [
      {
        case_key: 'order-1024',
        category: 'orders',
        is_critical: true,
        input: { query: 'order 1024' },
        expected_output: {
          $aof_assertions: {
            version: 1,
            all: [
              { op: 'eq', path: ['order_id'], value: '1024' },
              { op: 'length', path: ['answer'], min: 5, max: 120 },
              { op: 'set_eq', path: ['tags'], values: ['vip', 'shipped'] },
            ],
          },
        },
        expected_tools: [{ name: 'lookup_order', arguments: { order_id: '1024' } }],
        expected_contexts: ['doc:orders:1024'],
      },
      {
        case_key: 'faq-exact',
        category: 'faq',
        is_critical: false,
        input: { query: 'refund' },
        expected_output: { answer: 'Refunds within 30 days.' },
        expected_contexts: ['doc:policy:refund'],
      },
    ],
    task: async (inp) => {
      if (inp.query === 'order 1024') {
        return {
          output: {
            order_id: '1024',
            answer: 'Order 1024 shipped via express.',
            tags: ['shipped', 'vip'],
          },
          tools: [
            {
              name: 'lookup_order',
              arguments: { order_id: '1024' },
              result: { status: 'shipped' },
            },
          ],
          contexts: ['doc:orders:1024'],
          prompt_tokens: 25,
          completion_tokens: 15,
          cost_usd: '0.000080',
        }
      }
      return {
        output: { answer: 'Refunds within 30 days.' },
        tools: [],
        contexts: ['doc:policy:refund'],
        prompt_tokens: 15,
        completion_tokens: 10,
        cost_usd: '0.000040',
      }
    },
    scorers: [
      structuredAssertions(),
      exactMatch(),
      toolTrajectory(),
      sourceAttribution({ recallK: 1 }),
      conciseAnswer,
    ],
  })

  const res = await runEval(suite)
  assert.equal(res.passed, true)
  assert.equal(res.report.schema_version, 1)
  assert.equal(res.report.run.status, 'COMPLETED')
  assert.equal(res.report.run.total_trials, 2)
  assert.equal(res.report.run.metrics_json.StructuredAssertionPass, '1.000000')
  assert.equal(res.report.run.metrics_json.ExactMatch, '1.000000')
  assert.equal(res.report.run.metrics_json.ToolSequenceMatch, '1.000000')
  assert.equal(res.report.run.metrics_json.SourceAttributionAccuracy, '1.000000')
  assert.equal(res.report.run.metrics_json['Recall@1'], '1.000000')
  assert.equal(res.report.run.metrics_json['custom.concise_answer'], '1.000000')
  assert.equal(res.report.run.prompt_tokens, 80)
  assert.equal(res.report.run.completion_tokens, 50)
  assert.equal(res.report.run.estimated_cost_usd, '0.000240')
})

test('TypeScript Eval SDK fails closed on NaN/throwing custom scorer and enforces loopback API URL by default', async () => {
  const badScorer = scorer('bad_nan', () => Number.NaN)
  const suite = defineEval({
    name: 'ts-fail-closed',
    data: [{ case_key: 'c1', input: { q: 1 }, expected_output: { a: 1 } }],
    task: () => ({ output: { a: 1 } }),
    scorers: [exactMatch(), badScorer],
  })
  const res = await runEval(suite)
  assert.equal(res.passed, false)
  assert.equal(res.report.run.status, 'ERROR')
  assert.equal(res.report.cases[0].status, 'ERROR')

  assert.throws(
    () => new ControlPlaneClient({ apiUrl: 'https://remote.example.com', token: 'aof_tok_x' }),
    /loopback/i,
  )
})

test('TypeScript CLI pushes Wire v1 over loopback HTTP and IPC Named Pipe / UDS', async () => {
  const tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), 'aof-ts-sdk-'))
  const evalFile = path.join(tmpDir, 'agent.eval.mjs')
  await fs.writeFile(
    evalFile,
    `
import { defineEval, structuredAssertions } from ${JSON.stringify(new URL('../src/index.mjs', import.meta.url).href)}
export default defineEval({
  name: 'ts-cli-smoke',
  project: 'demo-proj',
  data: [{
    case_key: 'ping-1',
    is_critical: true,
    input: { ping: true },
    expected_output: { $aof_assertions: { version: 1, all: [{ op: 'eq', path: ['pong'], value: true }] } }
  }],
  task: () => ({ output: { pong: true } }),
  scorers: [structuredAssertions()],
})
`,
    'utf8',
  )

  let receivedPosts = 0
  const handleReq = (method, urlPath) => {
    if (method === 'GET' && urlPath === '/api/v1/auth/bootstrap-context') {
      return { status: 200, body: { single_workspace_id: '11111111-1111-4111-8111-111111111111' } }
    }
    if (method === 'GET' && urlPath.startsWith('/api/v1/projects')) {
      return { status: 200, body: { items: [{ id: '22222222-2222-4222-8222-222222222222', slug: 'demo-proj' }], total: 1 } }
    }
    if (method === 'POST' && urlPath.endsWith('/local-eval-runs')) {
      receivedPosts += 1
      return {
        status: 201,
        body: {
          eval_run: { id: '33333333-3333-4333-8333-333333333333', origin: 'LOCAL_SDK', trust_level: 'SELF_REPORTED' },
          comparability: 'DIRECT',
          gate_preview: { verdict: 'PASS' },
          workbench_path: '/projects/22222222-2222-4222-8222-222222222222/comparison?base_run_id=b1&target_run_id=t1',
        },
      }
    }
    return { status: 404, body: { error: { code: 'NOT_FOUND', message: urlPath } } }
  }

  // 1. Test HTTP transport
  const httpSrv = http.createServer((req, res) => {
    const chunks = []
    req.on('data', (c) => chunks.push(c))
    req.on('end', () => {
      const out = handleReq(req.method, req.url)
      const raw = JSON.stringify(out.body)
      res.writeHead(out.status, { 'Content-Type': 'application/json' })
      res.end(raw)
    })
  })
  await new Promise((resolve) => httpSrv.listen(0, '127.0.0.1', resolve))
  const port = httpSrv.address().port
  const logs = []
  try {
    const rcHttp = await runCli(
      [evalFile, '--push', '--api-url', `http://127.0.0.1:${port}`, '--token', 'aof_tok_test123456'],
      { writeOut: (s) => logs.push(s), writeErr: (s) => logs.push(s) },
    )
    assert.equal(rcHttp, 0, logs.join(''))
    assert.equal(receivedPosts, 1)
  } finally {
    await new Promise((resolve) => httpSrv.close(resolve))
  }

  // 2. Test Named Pipe / UDS length-prefixed IPC transport
  const pipePath =
    process.platform === 'win32'
      ? `\\\\.\\pipe\\aof-ts-ipc-${Date.now()}-${Math.random().toString(16).slice(2, 8)}`
      : path.join(tmpDir, 'aof-ts.sock')
  const ipcSrv = net.createServer((sock) => {
    let buf = Buffer.alloc(0)
    sock.on('data', (chunk) => {
      buf = Buffer.concat([buf, chunk])
      if (buf.length >= 4) {
        const len = buf.readUInt32BE(0)
        if (buf.length >= 4 + len) {
          const frame = JSON.parse(buf.subarray(4, 4 + len).toString('utf8'))
          const out = handleReq(frame.method, frame.path)
          const respFrame = Buffer.from(
            JSON.stringify({
              type: 'response',
              status: out.status,
              headers: { 'content-type': 'application/json' },
              body_b64: Buffer.from(JSON.stringify(out.body), 'utf8').toString('base64'),
            }),
            'utf8',
          )
          const hdr = Buffer.alloc(4)
          hdr.writeUInt32BE(respFrame.length, 0)
          sock.end(Buffer.concat([hdr, respFrame]))
        }
      }
    })
  })
  await new Promise((resolve) => ipcSrv.listen(pipePath, resolve))
  try {
    const rcPipe = await runCli(
      [evalFile, '--push', '--pipe', pipePath, '--token', 'aof_tok_test123456'],
      { writeOut: (s) => logs.push(s), writeErr: (s) => logs.push(s) },
    )
    assert.equal(rcPipe, 0)
    assert.equal(receivedPosts, 2)
  } finally {
    await new Promise((resolve) => ipcSrv.close(resolve))
  }
})
