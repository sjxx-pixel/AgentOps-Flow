import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia } from 'pinia'
import { afterEach, expect, it, vi } from 'vitest'
import ComparisonResult from '../components/ComparisonResult.vue'
import RunDiagnostics from '../components/RunDiagnostics.vue'
import Deployments from '../pages/Deployments.vue'
import { locale } from '../i18n'

vi.mock('echarts/core', () => ({
  use: vi.fn(),
  init: () => ({ setOption: vi.fn(), resize: vi.fn(), dispose: vi.fn() }),
}))

const wrappers: VueWrapper[] = []
const global = () => ({ plugins: [createPinia(), ElementPlus], stubs: { RouterLink: true } })
const page = (items: unknown[]) => Response.json({ items, total: items.length, page: 1, page_size: 100 })

afterEach(() => {
  wrappers.splice(0).forEach(wrapper => wrapper.unmount())
  vi.unstubAllGlobals()
  locale.value = 'en-US'
})

it('hides deltas and warns against interpreting score differences for incompatible runs', async () => {
  vi.stubGlobal('ResizeObserver', class {
    observe() {}
    disconnect() {}
  })
  const wrapper = mount(ComparisonResult, {
    props: { comparison: {
      base_run_id: 'base', target_run_id: 'target', comparability: 'INCOMPATIBLE', reason: null,
      metrics: [{ name: 'accuracy', base: '0.1', target: '0.987654', delta: '0.887654' }],
    } },
    global: global(),
  })
  wrappers.push(wrapper)
  await flushPromises()
  expect(wrapper.get('.el-alert--error').text()).toContain('Score differences cannot establish capability gains or losses.')
  expect(wrapper.text()).toContain('0.987654')
  expect(wrapper.text()).not.toContain('Delta')
  expect(wrapper.text()).not.toContain('0.887654')
})

it('posts release approval and rollback with distinct keys and reuses the approval key after a timeout', async () => {
  const pending = { id: 'pending', status: 'PENDING_APPROVAL', version_no: 7 }
  const healthy = { id: 'healthy', status: 'HEALTHY', version_no: 9 }
  const fields = { environment_id: 'env', image_tag: 'image:commit', image_digest: 'sha256:digest', created_at: '2026-12-12T00:00:00Z' }
  const requests: { path: string; key: string | null; body: unknown }[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: string, options: RequestInit) => {
    const path = new URL(url, 'http://localhost').pathname
    if (options.method === 'POST') {
      requests.push({ path, key: new Headers(options.headers).get('Idempotency-Key'), body: JSON.parse(String(options.body)) })
      if (requests.length === 1) throw new TypeError('Network interrupted')
      return Response.json({ ...fields, id: path.endsWith('/rollback') ? 'restored' : 'pending', status: 'DEPLOYING' }, { status: 202 })
    }
    if (path.endsWith('/projects')) return page([{ id: 'project', name: 'Project' }])
    if (path.endsWith('/environments')) return page([{ id: 'env', name: 'Staging' }])
    if (path.endsWith('/releases')) return page([{ ...fields, ...pending }, { ...fields, ...healthy }])
    if (path.endsWith('/lineage')) return Response.json({ release: { ...fields, ...healthy, id: path.split('/').at(-2) } })
    throw new Error(path)
  }))
  const wrapper = mount(Deployments, { global: global() })
  wrappers.push(wrapper)
  await flushPromises()
  wrapper.getComponent({ name: 'ElSelect' }).vm.$emit('update:modelValue', 'project')
  await flushPromises()
  for (const label of ['Approve Release', 'Approve Release', 'Rollback']) {
    await wrapper.findAll('button').find(button => button.text() === label)!.trigger('click')
    await flushPromises()
  }
  expect(requests).toEqual([
    { path: '/api/v1/releases/pending/approve', key: expect.any(String), body: { version_no: 7 } },
    { path: '/api/v1/releases/pending/approve', key: requests[0].key, body: { version_no: 7 } },
    { path: '/api/v1/releases/healthy/rollback', key: expect.any(String), body: {} },
  ])
  expect(requests[0].key).toBeTruthy()
  expect(requests[2].key).toBeTruthy()
  expect(requests[2].key).not.toBe(requests[0].key)
})

it('keeps diagnostic facts and hypotheses in distinct sections and submits model opt-in and feedback explicitly', async () => {
  const report = {
    id: 'report', created_at: '2026-12-12T00:00:00Z', eval_run_id: null,
    facts_json: { failed_stage: 'lint', untrusted_console_tail: 'console claim' }, hypotheses_json: ['A configuration mismatch may explain the failure'],
    confidence: '0.75', root_cause_category: null, recommended_fixes_json: [], suggested_cases_json: [], feedback_status: 'UNRATED',
  }
  const fetcher = vi.fn(async (url: string, options: RequestInit) => {
    if (options.method === 'POST') return Response.json(report, { status: 201 })
    if (options.method === 'PATCH') return Response.json({ ...report, feedback_status: 'HELPFUL' })
    if (url.includes('/eval-runs?')) return page([])
    return page([report])
  })
  vi.stubGlobal('fetch', fetcher)
  const wrapper = mount(RunDiagnostics, { props: { runId: 'run' }, global: global() })
  wrappers.push(wrapper)
  await flushPromises()
  const facts = wrapper.get('[data-testid="diagnostic-facts"]').text()
  const hypotheses = wrapper.get('[data-testid="diagnostic-hypotheses"]').text()
  expect(facts).toContain('Verified Platform Facts')
  expect(facts).toContain('failed_stage')
  expect(facts).not.toContain('console claim')
  expect(wrapper.get('[data-testid="diagnostic-console"]').text()).toContain('console claim')
  expect(facts).not.toContain('configuration mismatch')
  expect(hypotheses).toContain('Model / Heuristic Hypotheses')
  expect(hypotheses).toContain('configuration mismatch')
  expect(hypotheses).toContain('0.75')
  expect(hypotheses).not.toContain('failed_stage')
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(fetcher).toHaveBeenCalledWith('/api/v1/runs/run/diagnostics', expect.objectContaining({ method: 'POST', body: '{"use_model":false}' }))
  await wrapper.get('input[type=checkbox]').setValue(true)
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(fetcher).toHaveBeenCalledWith('/api/v1/runs/run/diagnostics', expect.objectContaining({ method: 'POST', body: '{"use_model":true}' }))
  await wrapper.findAll('button').find(button => button.text() === 'Helpful')!.trigger('click')
  await flushPromises()
  expect(fetcher).toHaveBeenCalledWith('/api/v1/diagnostics/report/feedback', expect.objectContaining({ method: 'PATCH', body: '{"feedback_status":"HELPFUL"}' }))
  expect(wrapper.get('button[aria-pressed=true]').text()).toBe('Helpful')
})
