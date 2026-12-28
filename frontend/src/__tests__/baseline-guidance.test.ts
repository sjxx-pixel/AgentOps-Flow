import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, expect, it, vi } from 'vitest'
import GateDecisionCard from '../components/GateDecisionCard.vue'
import QualityGates from '../pages/QualityGates.vue'
import { locale } from '../i18n'

afterEach(() => {
  vi.unstubAllGlobals()
  locale.value = 'en-US'
})

it('shows distinct baseline guidance for NO_BASELINE / INCOMPATIBLE / LIMITED and pins baseline on click', async () => {
  locale.value = 'en-US'
  const patchCalls: Array<{ url: string; body: Record<string, unknown> }> = []
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith('/projects/proj-1') && (!init?.method || init.method === 'GET')) {
      return Response.json({ id: 'proj-1', name: 'Demo', baseline_eval_run_id: null, version_no: 4 })
    }
    if (url.endsWith('/projects/proj-1') && init?.method === 'PATCH') {
      const body = JSON.parse(String(init.body))
      patchCalls.push({ url, body })
      return Response.json({ id: 'proj-1', name: 'Demo', baseline_eval_run_id: body.baseline_eval_run_id, version_no: 5 })
    }
    return new Response(null, { status: 404 })
  }))

  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/projects/:id/quality-gate', component: { template: '<div />' } }],
  })
  const wrapper = mount(GateDecisionCard, {
    props: {
      runId: 'run-1',
      projectId: 'proj-1',
      evalRunId: 'eval-99',
      evalRunStatus: 'COMPLETED',
      isAdmin: true,
      currentBaselineId: null,
      evidence: {
        decision: {
          verdict: 'ERROR',
          comparability: 'NO_BASELINE',
          error_classification: 'INCOMPATIBLE_BASELINE',
          eval_run_id: 'eval-99',
          rule_results_json: [
            { id: 'answer-relevancy-regression', observed: null, threshold: '-0.05', outcome: 'ERROR', reason: 'INCOMPATIBLE_BASELINE' },
          ],
        },
        waiver: null,
      },
    },
    global: { plugins: [createPinia(), router, ElementPlus] },
  })
  try {
    expect(wrapper.get('[data-testid="baseline-guidance"]').text()).toContain('No baseline evaluation is pinned yet')
    expect(wrapper.get('[data-testid="baseline-guidance"]').text()).toContain('INCOMPATIBLE_BASELINE')
    await wrapper.get('[data-testid="set-run-as-baseline"]').trigger('click')
    await flushPromises()
    expect(patchCalls).toEqual([
      { url: '/api/v1/projects/proj-1', body: { baseline_eval_run_id: 'eval-99', version_no: 4 } },
    ])
    expect(wrapper.emitted('baselineUpdated')).toEqual([['eval-99']])

    await wrapper.setProps({
      currentBaselineId: 'eval-99',
      evidence: {
        decision: {
          verdict: 'ERROR',
          comparability: 'INCOMPATIBLE',
          error_classification: 'INCOMPATIBLE_BASELINE',
          eval_run_id: 'eval-99',
          rule_results_json: [],
        },
        waiver: null,
      },
    })
    expect(wrapper.get('[data-testid="baseline-guidance"]').text()).toContain('Dataset version changed')
    expect(wrapper.find('[data-testid="baseline-pinned-badge"]').exists()).toBe(true)

    await wrapper.setProps({
      evidence: {
        decision: {
          verdict: 'ERROR',
          comparability: 'LIMITED',
          error_classification: 'INCOMPATIBLE_BASELINE',
          eval_run_id: 'eval-99',
          rule_results_json: [],
        },
        waiver: null,
      },
    })
    expect(wrapper.get('[data-testid="baseline-guidance"]').text()).toContain('Evaluator settings or engine versions differ')
  } finally {
    wrapper.unmount()
  }
})

it('shows no-baseline delta hint on QualityGates when Full AI preset is loaded without a baseline', async () => {
  locale.value = 'en-US'
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    if (url.endsWith('/auth/me')) return Response.json({ role: 'admin' })
    if (url.includes('/projects?')) return Response.json({ items: [{ id: 'proj-1', name: 'Demo', status: 'ACTIVE', baseline_eval_run_id: null }], total: 1 })
    if (url.endsWith('/projects/proj-1')) return Response.json({ id: 'proj-1', name: 'Demo', status: 'ACTIVE', baseline_eval_run_id: null, version_no: 1 })
    if (url.endsWith('/quality-gate-policy')) {
      return Response.json({
        revision: 1,
        enabled: false,
        block_warning: false,
        allow_skipped_eval: false,
        risk_tier: 'STANDARD_PRODUCTION',
        human_review_timeout_minutes: 1440,
        rules_json: [],
      })
    }
    if (url.includes('/eval-runs?')) return Response.json({ items: [], total: 0 })
    return new Response(null, { status: 404 })
  }))
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/projects/:id/quality-gate', component: QualityGates }],
  })
  await router.push('/projects/proj-1/quality-gate')
  const wrapper = mount(QualityGates, {
    props: { id: 'proj-1' },
    global: { plugins: [createPinia(), router, ElementPlus] },
  })
  try {
    await flushPromises()
    expect(wrapper.find('[data-testid="no-baseline-delta-hint"]').exists()).toBe(false)
    const fullAiBtn = wrapper.findAll('button').find(btn => btn.text().includes('Load Full AI Gate Preset'))!
    await fullAiBtn.trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="no-baseline-delta-hint"]').text()).toContain(
      'Baseline delta rules require a pinned Baseline Eval Run',
    )
  } finally {
    wrapper.unmount()
  }
})
