import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import type { EvalComparison, EvalRun } from '../contracts'
import { locale } from '../i18n'
import Comparison from '../pages/Comparison.vue'
import EvaluationDetail from '../pages/EvaluationDetail.vue'
import Evaluations from '../pages/Evaluations.vue'
import { useSession } from '../session'

vi.mock('echarts/core', () => ({
  use: vi.fn(),
  init: vi.fn(() => ({ setOption: vi.fn(), resize: vi.fn(), dispose: vi.fn() })),
}))
vi.mock('echarts/charts', () => ({ BarChart: {} }))
vi.mock('echarts/components', () => ({ GridComponent: {}, LegendComponent: {}, TooltipComponent: {} }))
vi.mock('echarts/renderers', () => ({ CanvasRenderer: {} }))

const wrappers: VueWrapper[] = []

class StubResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}
if (typeof globalThis.ResizeObserver === 'undefined') {
  globalThis.ResizeObserver = StubResizeObserver as unknown as typeof ResizeObserver
}

function jsonResponse(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

describe('LOCAL_SDK SELF_REPORTED Provenance & Workbench Deep-Link UI (P0 #2)', () => {
  afterEach(() => {
    while (wrappers.length) wrappers.pop()?.unmount()
    locale.value = 'en-US'
    vi.restoreAllMocks()
  })

  it('pre-selects base_run_id & target_run_id from deep-link, displays LOCAL_SDK banner, and withholds Baseline pinning', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    const session = useSession(pinia)
    session.workspace = '11111111-1111-4111-8111-111111111111'
    session.token = 'jwt-token'

    const baseRun: EvalRun = {
      id: 'run-base-ci',
      project_id: 'proj-1',
      pipeline_run_id: 'pipe-ci',
      commit_sha: '1111111111112222222222223333333333334444',
      evaluator_type: 'deterministic',
      status: 'COMPLETED',
      metrics_json: { StructuredAssertionPass: '1.000000' },
      p95_latency_ms: '14.000000',
      prompt_tokens: 40,
      completion_tokens: 20,
      estimated_cost_usd: '0.000100',
      failure_reason: null,
      origin: 'REPOSITORY_RUNNER',
      trust_level: 'SELF_REPORTED',
      integrity_status: 'VERIFIED',
    }
    const sdkRun: EvalRun = {
      id: 'run-target-sdk',
      project_id: 'proj-1',
      pipeline_run_id: 'pipe-sdk',
      commit_sha: null,
      evaluator_type: 'deterministic',
      status: 'COMPLETED',
      metrics_json: { StructuredAssertionPass: '0.500000' },
      p95_latency_ms: '10.000000',
      prompt_tokens: 40,
      completion_tokens: 20,
      estimated_cost_usd: '0.000100',
      failure_reason: null,
      origin: 'LOCAL_SDK',
      trust_level: 'SELF_REPORTED',
      integrity_status: 'VERIFIED',
    }
    const cmpPayload: EvalComparison = {
      base_run_id: baseRun.id,
      target_run_id: sdkRun.id,
      comparability: 'LIMITED',
      reason: 'Dataset versions differ',
      metrics: [{ name: 'StructuredAssertionPass', base: '1.000000', target: '0.500000', delta: null }],
    }

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input)
      if (url.includes('/auth/me')) return jsonResponse({ role: 'admin' })
      if (url.includes('/projects/proj-1/compare?')) return jsonResponse(cmpPayload)
      if (url.includes('/projects/proj-1/case-diff?')) {
        return jsonResponse({ items: [], total: 0, page: 1, page_size: 20 })
      }
      if (url.includes('/projects')) {
        return jsonResponse({
          items: [{ id: 'proj-1', slug: 'order-agent', name: 'Order Agent', status: 'ACTIVE', version_no: 1 }],
          total: 1,
          page: 1,
          page_size: 50,
        })
      }
      if (url.includes('/eval-runs?')) {
        return jsonResponse({ items: [sdkRun, baseRun], total: 2, page: 1, page_size: 50 })
      }
      return jsonResponse({})
    })

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        {
          path: '/projects/:id/comparison',
          component: Comparison,
          props: route => ({
            id: String(route.params.id),
            initialProject: String(route.params.id),
            initialBase: typeof route.query.base_run_id === 'string' ? route.query.base_run_id : '',
            initialTarget: typeof route.query.target_run_id === 'string' ? route.query.target_run_id : '',
          }),
        },
        { path: '/evaluations/:id', component: { template: '<div />' } },
        { path: '/projects/:id/evaluations', component: { template: '<div />' } },
      ],
    })
    await router.push('/projects/proj-1/comparison?base_run_id=run-base-ci&target_run_id=run-target-sdk')
    await router.isReady()

    const wrapper = mount(Comparison, {
      props: {
        id: 'proj-1',
        initialProject: 'proj-1',
        initialBase: 'run-base-ci',
        initialTarget: 'run-target-sdk',
      },
      global: { plugins: [pinia, router, ElementPlus] },
    })
    wrappers.push(wrapper)
    await flushPromises()

    expect(wrapper.find('[data-testid="local-sdk-provenance-banner"]').exists()).toBe(true)
    // Even though comparability is LIMITED and user is admin, LOCAL_SDK target CANNOT be pinned as Baseline!
    expect(wrapper.find('[data-testid="pin-target-baseline-btn"]').exists()).toBe(false)

    locale.value = 'zh-CN'
    await flushPromises()
    expect(locale.value).toBe('zh-CN')
    expect(wrapper.find('[data-testid="local-sdk-provenance-banner"]').text()).toContain('本地 SDK')
  })

  it('renders LOCAL_SDK badges on Evaluations list and EvaluationDetail page', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    const session = useSession(pinia)
    session.workspace = '11111111-1111-4111-8111-111111111111'
    session.token = 'jwt-token'

    const sdkRun: EvalRun = {
      id: 'eval-sdk-99',
      project_id: 'proj-1',
      pipeline_run_id: 'pipe-sdk-99',
      commit_sha: null,
      evaluator_type: 'deterministic',
      status: 'COMPLETED',
      metrics_json: { StructuredAssertionPass: '1.000000' },
      p95_latency_ms: '8.200000',
      prompt_tokens: 20,
      completion_tokens: 10,
      estimated_cost_usd: '0.000040',
      failure_reason: null,
      origin: 'LOCAL_SDK',
      trust_level: 'SELF_REPORTED',
      integrity_status: 'VERIFIED',
    }

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input)
      if (url.includes('/projects')) {
        return jsonResponse({
          items: [{ id: 'proj-1', slug: 'order-agent', name: 'Order Agent', status: 'ACTIVE', version_no: 1 }],
          total: 1,
          page: 1,
          page_size: 50,
        })
      }
      if (url.includes('/eval-runs/eval-sdk-99/cases')) {
        return jsonResponse({ items: [], total: 0, page: 1, page_size: 20 })
      }
      if (url.includes('/eval-runs/eval-sdk-99')) {
        return jsonResponse(sdkRun)
      }
      if (url.includes('/eval-runs?')) {
        return jsonResponse({ items: [sdkRun], total: 1, page: 1, page_size: 20 })
      }
      return jsonResponse({})
    })

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/projects/:id/evaluations', component: Evaluations, props: true },
        { path: '/evaluations/:id', component: EvaluationDetail, props: true },
        { path: '/projects/:id/comparison', component: { template: '<div />' } },
        { path: '/runs/:runId', component: { template: '<div />' } },
      ],
    })
    await router.push('/projects/proj-1/evaluations')
    await router.isReady()

    const listWrapper = mount(Evaluations, {
      props: { id: 'proj-1' },
      global: { plugins: [pinia, router, ElementPlus] },
    })
    wrappers.push(listWrapper)
    await flushPromises()
    expect(listWrapper.find('[data-testid="eval-list-local-sdk-tag"]').exists()).toBe(true)

    const detailWrapper = mount(EvaluationDetail, {
      props: { id: 'eval-sdk-99' },
      global: { plugins: [pinia, router, ElementPlus] },
    })
    wrappers.push(detailWrapper)
    await flushPromises()
    expect(detailWrapper.find('[data-testid="local-sdk-detail-banner"]').exists()).toBe(true)
    expect(detailWrapper.find('[data-testid="eval-provenance-badges"]').text()).toContain('Local SDK')
  })
})
