import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElSelect } from 'element-plus'
import { createPinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, expect, it, vi } from 'vitest'
import QualityGates from '../pages/QualityGates.vue'
import EvaluationDetail from '../pages/EvaluationDetail.vue'
import RunDetail from '../pages/RunDetail.vue'
import { locale } from '../i18n'

afterEach(() => {
  vi.unstubAllGlobals()
  locale.value = 'en-US'
})

it('saves selected risk_tier in QualityGates without requesting retired judge calibrations', async () => {
  locale.value = 'en-US'
  let savedBody: Record<string, unknown> | undefined
  const seenUrls: string[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    seenUrls.push(url)
    if (url.includes('/auth/me')) return Response.json({ role: 'admin' })
    if (url.includes('/quality-gate-policy')) {
      if (init?.method === 'PUT') {
        savedBody = JSON.parse(String(init.body))
        return Response.json({ revision: 2, enabled: true, block_warning: false, risk_tier: savedBody?.risk_tier, rules_json: savedBody?.rules ?? [] })
      }
      return Response.json({
        revision: 1, enabled: true, block_warning: false, allow_skipped_eval: false,
        risk_tier: 'STANDARD_PRODUCTION', human_review_timeout_minutes: 1440,
        rules_json: [{ id: 'unit-tests', source: 'TEST', metric: 'failed', comparison: 'LE', threshold: '0', severity: 'BLOCK' }],
      })
    }
    if (url.endsWith('/projects/proj-1')) return Response.json({ id: 'proj-1', name: 'Demo', baseline_eval_run_id: null })
    return Response.json({ items: [], total: 0 })
  }))

  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/projects/:id/quality-gate', component: QualityGates, props: true },
      { path: '/projects/:id', component: { template: '<div />' } },
    ],
  })
  await router.push('/projects/proj-1/quality-gate')
  const wrapper = mount(QualityGates, {
    props: { id: 'proj-1' },
    global: { plugins: [createPinia(), router, ElementPlus] },
  })
  try {
    await flushPromises()
    expect(wrapper.find('[data-testid="judge-calibrations"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="active-preset-summary"]').exists()).toBe(false)
    expect(seenUrls.some(url => url.includes('/judge-calibrations'))).toBe(false)
    const tierSelect = wrapper.findAllComponents(ElSelect).find(s => s.props('modelValue') === 'STANDARD_PRODUCTION')
    expect(tierSelect).toBeDefined()
    tierSelect!.vm.$emit('update:modelValue', 'HIGH_RISK_PRODUCTION')
    await flushPromises()
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(savedBody?.risk_tier).toBe('HIGH_RISK_PRODUCTION')
  } finally {
    wrapper.unmount()
  }
})

it('renders engine chips, per-engine breakdown, safe Open Trace link, artifact digest, and derived_status in EvaluationDetail', async () => {
  locale.value = 'en-US'
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    if (url.includes('/eval-runs/ev-1/cases')) {
      return Response.json({
        items: [
          {
            case_key: 'crit-1',
            is_critical: true,
            result: {
              id: 'cr-1', case_id: 'c-1', status: 'PASS', derived_status: 'FAIL',
              metric_scores_json: { SafetyPass: '0', Faithfulness: '0.40' }, actual_tools_json: null,
              failure_reason: null, review_status: 'UNREVIEWED',
              external_trace_id: 'trace-123',
              external_trace_url: 'https://cloud.langfuse.com/project/demo/traces/trace-123',
              engine_results_json: {
                deterministic: { status: 'FAIL', metrics: { SafetyPass: '0' }, failure_reason: 'Safety check failed' },
                deepeval: { status: 'FAIL', metrics: { Faithfulness: '0.40' } },
              },
            },
          },
          {
            case_key: 'no-trace-case',
            result: {
              id: 'cr-2', case_id: 'c-2', status: 'PASS',
              metric_scores_json: { SafetyPass: '1' }, actual_tools_json: null,
              failure_reason: null, review_status: 'UNREVIEWED',
              external_trace_url: null,
            },
          },
          {
            case_key: 'unsafe-trace-case',
            result: {
              id: 'cr-3', case_id: 'c-3', status: 'PASS',
              metric_scores_json: { SafetyPass: '1' }, actual_tools_json: null,
              failure_reason: null, review_status: 'UNREVIEWED',
              external_trace_url: 'javascript:alert(1)',
            },
          },
        ],
        total: 3,
      })
    }
    if (url.endsWith('/eval-runs/ev-1')) {
      return Response.json({
        id: 'ev-1', project_id: 'proj-1', pipeline_run_id: 'run-1', commit_sha: 'a'.repeat(40),
        evaluator_type: 'deterministic+deepeval', status: 'COMPLETED',
        metrics_json: { CriticalCasePassRate: '0.000000' },
        p95_latency_ms: '120.000000', prompt_tokens: 50, completion_tokens: 20,
        estimated_cost_usd: '0.001000', failure_reason: null,
        sut_artifact_sha256: 'deadbeef12345678'.repeat(4),
        engines_json: [
          { provider: 'deterministic', version: '1.0.0', version_source: 'pinned_default', status: 'COMPLETED', config_sha256: 'a'.repeat(64) },
          { provider: 'deepeval', version: '2.4.0', version_source: 'user_override', status: 'COMPLETED', config_sha256: 'b'.repeat(64) },
        ],
      })
    }
    return Response.json({ items: [], total: 0 })
  }))

  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/evaluations/:id', component: EvaluationDetail, props: true },
      { path: '/evaluations', component: { template: '<div />' } },
      { path: '/comparison', component: { template: '<div />' } },
      { path: '/runs/:runId', component: { template: '<div />' } },
    ],
  })
  await router.push('/evaluations/ev-1')
  const overlay = { props: ['modelValue'], template: '<div v-if="modelValue"><slot /></div>' }
  const wrapper = mount(EvaluationDetail, {
    props: { id: 'ev-1' },
    global: {
      plugins: [createPinia(), router, ElementPlus],
      stubs: { EvalMetricsChart: true, ElDrawer: overlay },
    },
  })
  try {
    await flushPromises()
    expect(wrapper.get('[data-testid="eval-engine-chips"]').text()).toContain('deterministic@1.0.0')
    expect(wrapper.get('[data-testid="eval-engine-chips"]').text()).toContain('deepeval@2.4.0')
    expect(wrapper.get('[data-testid="sut-artifact-digest"]').text()).toContain('deadbeef12345678')
    expect(wrapper.find('[data-testid="raw-vs-hybrid"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="citation-triplet-summary"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="derived-status-tag"]').text()).toContain('FAIL')
    // F30: Derived FAIL with reported PASS must still expose the candidate staging checkbox.
    expect(wrapper.find('input[type="checkbox"]').exists()).toBe(true)

    const detailButtons = wrapper.findAll('button').filter(b => b.text() === 'Details')
    await detailButtons[0].trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="engine-results-breakdown"]').text()).toContain('deterministic')
    expect(wrapper.get('[data-testid="engine-results-breakdown"]').text()).toContain('deepeval')
    const traceLink = wrapper.get('[data-testid="open-trace-link"]')
    expect(traceLink.attributes('href')).toBe('https://cloud.langfuse.com/project/demo/traces/trace-123')

    // Case without external_trace_url hides Open Trace link
    await detailButtons[1].trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="open-trace-link"]').exists()).toBe(false)

    // Unsafe javascript: external_trace_url is also rejected
    await detailButtons[2].trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="open-trace-link"]').exists()).toBe(false)
  } finally {
    wrapper.unmount()
  }
})

it('renders pending GATE_EVALUATING human review and lets admin adjudicate in RunDetail', async () => {
  locale.value = 'en-US'
  let adjudicatedBody: Record<string, unknown> | undefined
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    if (url.includes('/logs/stream')) return new Response(null, { status: 204 })
    if (url.includes('/auth/me')) return Response.json({ role: 'admin' })
    if (url.includes('/gate-review/adjudicate') && init?.method === 'POST') {
      adjudicatedBody = JSON.parse(String(init.body))
      return Response.json({ run_status: 'SUCCEEDED' })
    }
    if (url.endsWith('/runs/run-1/gate-review')) {
      return Response.json({
        id: 'rev-1', pipeline_run_id: 'run-1', version_no: 1, status: 'PENDING',
        trigger_reasons_json: ['LOW_CONFIDENCE', 'HIGH_RISK_MANDATORY_REVIEW'],
        pending_cases_json: [{ case_key: 'q1', reasons: ['LOW_CONFIDENCE'] }],
        due_at: '2026-12-15T00:00:00Z', decided_by: null, decided_at: null, decision_note: null,
      })
    }
    if (url.endsWith('/runs/run-1/gate-decision')) return new Response(null, { status: 404 })
    if (url.endsWith('/runs/run-1/tests')) return Response.json({ summary: null })
    if (url.endsWith('/runs/run-1')) {
      return Response.json({
        run: {
          id: 'run-1', project_id: 'proj-1', status: 'GATE_EVALUATING', blueprint_id: 'bp-1',
          version_no: 2, branch: 'main', commit_sha: 'a'.repeat(40), trigger_type: 'MANUAL',
          created_at: '2026-12-14T00:00:00Z', started_at: '2026-12-14T00:00:00Z', finished_at: null, cancel_requested_at: null,
        },
        stages: [],
      })
    }
    return Response.json({ items: [], total: 0 })
  }))

  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/runs/:runId', component: RunDetail, props: true },
      { path: '/projects/:id/runs', component: { template: '<div />' } },
      { path: '/diagnostics', component: { template: '<div />' } },
    ],
  })
    await router.push('/runs/run-1')
    await router.isReady()
    const wrapper = mount(RunDetail, {
      props: { runId: 'run-1' },
      global: { plugins: [createPinia(), router, ElementPlus] },
    })
  try {
    await flushPromises()
    const panel = wrapper.get('[data-testid="gate-human-review"]')
    expect(panel.text()).toContain('LOW_CONFIDENCE')
    const input = panel.get('input')
    await input.setValue('Manually verified low-confidence case')
    const approveBtn = panel.findAll('button').find(b => b.text().includes('Approve Gate Review'))
    expect(approveBtn).toBeDefined()
    await approveBtn!.trigger('click')
    await flushPromises()
    expect(adjudicatedBody).toEqual({
      decision: 'APPROVE',
      note: 'Manually verified low-confidence case',
      version_no: 1,
    })
  } finally {
    wrapper.unmount()
  }
})

it('surfaces gate-review API failures instead of silent empty states (F31)', async () => {
  locale.value = 'en-US'
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    if (url.includes('/auth/me')) return Response.json({ role: 'admin' })
    if (url.includes('/logs/stream')) return new Response(null, { status: 204 })
    if (url.endsWith('/runs/run-err/gate-review')) {
      return Response.json({ error: { code: 'INTERNAL', message: 'Review lookup failed' } }, { status: 500 })
    }
    if (url.endsWith('/runs/run-err/gate-decision')) return new Response(null, { status: 404 })
    if (url.endsWith('/runs/run-err/tests')) return Response.json({ summary: null })
    if (url.endsWith('/runs/run-err')) {
      return Response.json({
        run: {
          id: 'run-err', project_id: 'proj-1', status: 'GATE_EVALUATING', blueprint_id: 'bp-1',
          version_no: 2, branch: 'main', commit_sha: 'a'.repeat(40), trigger_type: 'MANUAL',
          created_at: '2026-12-14T00:00:00Z', started_at: '2026-12-14T00:00:00Z', finished_at: null, cancel_requested_at: null,
        },
        stages: [],
      })
    }
    return Response.json({ items: [], total: 0 })
  }))

  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/runs/:runId', component: RunDetail, props: true },
      { path: '/projects/:id/runs', component: { template: '<div />' } },
      { path: '/diagnostics', component: { template: '<div />' } },
    ],
  })

  await router.push('/runs/run-err')
  await router.isReady()
  const rd = mount(RunDetail, {
    props: { runId: 'run-err' },
    global: { plugins: [createPinia(), router, ElementPlus] },
  })
  try {
    await flushPromises()
    expect(rd.text()).toContain('Review lookup failed')
  } finally {
    rd.unmount()
  }
})
