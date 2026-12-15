import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, expect, it, vi } from 'vitest'
import RunDetail from '../pages/RunDetail.vue'
import { useSession } from '../session'

afterEach(() => vi.unstubAllGlobals())

function sse(content: string) {
  return new Response(new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(new TextEncoder().encode(content))
      controller.close()
    },
  }))
}

it('reconnects with the last consumed cursor, updates the timeline, and renders imported counts', async () => {
  const first = 'id: 1\nevent: log_chunk\ndata: {"text":"执行中"}\n\n'
  const calls: number[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: string, options: RequestInit) => {
    if (url.includes('/eval-runs?')) return Response.json({ items: [], total: 0 })
    if (url.includes('/logs/stream')) {
      const headers = new Headers(options.headers)
      expect(headers.get('Authorization')).toBe('Bearer stream-token')
      expect(headers.get('X-Workspace-Id')).toBe('workspace-a')
      const cursor = Number(url.split('offset=')[1])
      calls.push(cursor)
      if (cursor === 0) return sse(first)
      return sse(first + 'id: 2\nevent: stage_update\ndata: {"stage_key":"unit_tests","status":"RUNNING","started_at":null,"finished_at":null}\n\n' +
        'id: 3\nevent: log_chunk\ndata: {"text":" done"}\n\n' +
        'id: 4\nevent: done\ndata: {"status":"SUCCEEDED"}\n\n')
    }
    if (url.endsWith('/tests')) {
      return Response.json({ summary: calls.length > 1 ? { passed: 3, failed: 1, skipped: 0, errors: 0, duration_ms: '45.2' } : null })
    }
    return Response.json({ run: { id: 'run-a', project_id: 'project-a', status: calls.length > 1 ? 'SUCCEEDED' : 'RUNNING',
      branch: 'main', commit_sha: 'a'.repeat(40), version_no: 1 }, stages: calls.length > 1 ?
      [{ stage_key: 'unit_tests', status: 'RUNNING', started_at: null, finished_at: null }] : [] })
  }))
  const pinia = createPinia()
  useSession(pinia).start('stream-token', 'workspace-a', '2099-01-01T00:00:00Z')
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/runs/:runId', component: RunDetail },
    { path: '/projects/:id/runs', component: { template: '<div />' } },
  ] })
  await router.push('/runs/run-a')
  const wrapper = mount(RunDetail, { props: { runId: 'run-a' }, global: { plugins: [pinia, router, ElementPlus] } })
  try {
    await flushPromises()
    expect(wrapper.text()).toContain('No test report imported yet')
    await vi.waitFor(() => expect(wrapper.text()).toContain('Complete'), { timeout: 3000 })
    expect(calls).toEqual([0, 1])
    expect(wrapper.get('pre').text()).toBe('执行中 done')
    expect(wrapper.get('.timeline').text()).toContain('Unit tests')
    expect(wrapper.get('.stats').text()).toContain('Passed3')
    expect(wrapper.get('.stats').text()).toContain('Failed1')
  } finally {
    wrapper.unmount()
    useSession(pinia).end()
  }
})

it('refreshes the run and tests after done even when the initial requests are pending', async () => {
  let finishRun!: (response: Response) => void, finishTests!: (response: Response) => void
  const pendingRun = new Promise<Response>(resolve => { finishRun = resolve })
  const pendingTests = new Promise<Response>(resolve => { finishTests = resolve })
  let details = 0, tests = 0
  const run = (status: string) => Response.json({ run: {
    id: 'run-a', project_id: 'project-a', status, branch: 'main', commit_sha: null, version_no: 1,
  }, stages: [] })
  const fetcher = vi.fn(async (url: string) => {
    if (url.includes('/eval-runs?')) return Response.json({ items: [], total: 0 })
    if (url.includes('/logs/stream')) return sse('id: 1\nevent: done\ndata: {"status":"SUCCEEDED"}\n\n')
    if (url.endsWith('/tests')) return ++tests === 1 ? pendingTests : Response.json({
      summary: { passed: 7, failed: 0, skipped: 0, errors: 0, duration_ms: null },
    })
    if (url.endsWith('/test-report')) return new Response('<testsuite tests="7"/>', {
      headers: { 'Content-Type': 'application/xml' },
    })
    if (url.endsWith('/gate-decision')) return new Response(null, { status: 404 })
    return ++details === 1 ? pendingRun : run('SUCCEEDED')
  })
  vi.stubGlobal('fetch', fetcher)
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/runs/:runId', component: RunDetail },
    { path: '/projects/:id/runs', component: { template: '<div />' } },
  ] })
  await router.push('/runs/run-a')
  const wrapper = mount(RunDetail, { props: { runId: 'run-a' }, global: { plugins: [createPinia(), router, ElementPlus] } })
  try {
    await flushPromises()
    expect(wrapper.text()).toContain('Complete')
    finishRun(run('RUNNING'))
    finishTests(Response.json({ summary: null }))
    await flushPromises()
    expect([details, tests]).toEqual([2, 2])
    expect(wrapper.text()).toContain('SUCCEEDED')
    expect(wrapper.get('.stats').text()).toContain('Passed7')
    await wrapper.findAll('button').find(button => button.text() === 'View Sanitized JUnit Report')!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('<testsuite tests="7"/>')
    expect(wrapper.find('testsuite').exists()).toBe(false)
  } finally { wrapper.unmount() }
})

it('strips Jenkins console notes and shows skipped eval message instead of release-blocked error on upstream failure', async () => {
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    if (url.includes('/eval-runs?')) return Response.json({ items: [], total: 0 })
    if (url.includes('/logs/stream')) {
      return sse(
        'id: 1\nevent: log_chunk\ndata: {"text":"\\u001b[8mha:////4Akup4w9AAAA=\\u001b[0mFAILED test_monitor.py"}\n\n'
        + 'id: 2\nevent: done\ndata: {"status":"FAILED"}\n\n',
      )
    }
    if (url.endsWith('/tests')) {
      return Response.json({ summary: { passed: 595, failed: 1, skipped: 0, errors: 0, duration_ms: '35247' } })
    }
    if (url.endsWith('/gate-decision')) return new Response(null, { status: 404 })
    return Response.json({
      run: { id: 'run-fail', project_id: 'project-a', status: 'FAILED', branch: 'main', commit_sha: 'a'.repeat(40), version_no: 2 },
      stages: [
        { stage_key: 'unit_tests', status: 'FAILED', started_at: null, finished_at: null },
        { stage_key: 'eval', status: 'SKIPPED', started_at: null, finished_at: null },
      ],
    })
  }))
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/runs/:runId', component: RunDetail },
    { path: '/projects/:id/runs', component: { template: '<div />' } },
  ] })
  await router.push('/runs/run-fail')
  const wrapper = mount(RunDetail, { props: { runId: 'run-fail' }, global: { plugins: [createPinia(), router, ElementPlus] } })
  try {
    await flushPromises()
    expect(wrapper.get('pre').text()).toBe('FAILED test_monitor.py')
    expect(wrapper.get('pre').text()).not.toContain('ha:////')
    const evalPanel = wrapper.get('[data-testid="ai-evaluation"]')
    expect(evalPanel.text()).toContain('AI evaluation skipped due to earlier stage failure')
    expect(evalPanel.text()).not.toContain('Not Evaluated · Release Blocked')
  } finally { wrapper.unmount() }
})

it('shows eval-disabled message when run succeeds with intentionally skipped AI evaluation', async () => {
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    if (url.includes('/eval-runs?')) return Response.json({ items: [], total: 0 })
    if (url.includes('/logs/stream')) return sse('id: 1\nevent: done\ndata: {"status":"SUCCEEDED"}\n\n')
    if (url.endsWith('/tests')) return Response.json({ summary: { passed: 596, failed: 0, skipped: 0, errors: 0, duration_ms: '30000' } })
    if (url.endsWith('/gate-decision')) {
      return Response.json({
        decision: {
          verdict: 'SKIPPED',
          comparability: 'NO_BASELINE',
          error_classification: null,
          eval_run_id: null,
          rule_results_json: [
            { id: 'unit-zero', observed: '0', threshold: '0', outcome: 'PASS', reason: 'Threshold met' },
            { id: 'critical-pass', observed: null, threshold: '1', outcome: 'SKIPPED', reason: 'EVAL_SKIPPED' },
          ],
        },
        waiver: null,
      })
    }
    return Response.json({
      run: { id: 'run-skip', project_id: 'project-a', status: 'SUCCEEDED', branch: 'main', commit_sha: 'b'.repeat(40), version_no: 2 },
      stages: [
        { stage_key: 'unit_tests', status: 'SUCCEEDED', started_at: null, finished_at: null },
        { stage_key: 'eval', status: 'SKIPPED', started_at: null, finished_at: null },
      ],
    })
  }))
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/runs/:runId', component: RunDetail },
    { path: '/projects/:id/runs', component: { template: '<div />' } },
  ] })
  await router.push('/runs/run-skip')
  const wrapper = mount(RunDetail, { props: { runId: 'run-skip' }, global: { plugins: [createPinia(), router, ElementPlus] } })
  try {
    await flushPromises()
    const evalPanel = wrapper.get('[data-testid="ai-evaluation"]')
    expect(evalPanel.text()).toContain('AI evaluation was disabled for this run')
    expect(evalPanel.text()).not.toContain('Not Evaluated · Release Blocked')
  } finally { wrapper.unmount() }
})
