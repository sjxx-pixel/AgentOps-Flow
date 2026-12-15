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

it('renders judge calibrations and saves selected risk_tier in QualityGates', async () => {
  locale.value = 'en-US'
  let savedBody: Record<string, unknown> | undefined
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    if (url.includes('/auth/me')) return Response.json({ role: 'admin' })
    if (url.includes('/judge-calibrations')) {
      return Response.json({
        items: [{
          id: 'cal-1', project_id: 'proj-1', version_no: 1, risk_tier: 'STANDARD_PRODUCTION',
          status: 'QUALIFIED', judge_model: 'judge-pro', resolved_model_revision: 'r1',
          fingerprint_sha256: 'a'.repeat(64), independent_family_count: 349,
          human_fail_count: 299, false_pass_count: 0, raw_llm_agreement: '0.960000',
          hybrid_agreement: '0.990000', fpr_ci95_upper: '0.009969', critical_fpr_ci95_upper: '0.009969',
          created_at: '2026-12-14T00:00:00Z',
        }],
        total: 1,
      })
    }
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
    expect(wrapper.get('[data-testid="judge-calibrations"]').text()).toContain('judge-pro')
    expect(wrapper.get('[data-testid="judge-calibrations"]').text()).toContain('QUALIFIED')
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

it('renders Citation Triplet, raw-vs-hybrid pass rate, artifact digest, and derived_status in EvaluationDetail', async () => {
  locale.value = 'en-US'
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    if (url.includes('/eval-runs/ev-1/cases')) {
      return Response.json({
        items: [{
          case_key: 'crit-1',
          is_critical: true,
          result: {
            id: 'cr-1', case_id: 'c-1', status: 'PASS', derived_status: 'FAIL',
            metric_scores_json: { SafetyPass: '0' }, actual_tools_json: null,
            failure_reason: null, review_status: 'UNREVIEWED',
          },
        }],
        total: 1,
      })
    }
    if (url.endsWith('/eval-runs/ev-1')) {
      return Response.json({
        id: 'ev-1', project_id: 'proj-1', pipeline_run_id: 'run-1', commit_sha: 'a'.repeat(40),
        evaluator_type: 'platform-v2', status: 'COMPLETED',
        metrics_json: { CriticalCasePassRate: '0.000000' },
        p95_latency_ms: '120.000000', prompt_tokens: 50, completion_tokens: 20,
        estimated_cost_usd: '0.001000', failure_reason: null,
        sut_artifact_sha256: 'deadbeef12345678'.repeat(4),
        raw_llm_metrics_json: { evaluated_cases: 1, raw_llm_pass_rate: '1.000000', hybrid_pass_rate: '0.000000' },
        citation_summary_json: {
          cases_with_citations: 1, total_citations: 1,
          CitationExistenceRate: '1.000000', CitationIntegrityRate: '1.000000', CitationSupportRate: '0.000000',
          all_passed: false,
        },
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
  const wrapper = mount(EvaluationDetail, {
    props: { id: 'ev-1' },
    global: {
      plugins: [createPinia(), router, ElementPlus],
      stubs: { EvalMetricsChart: true },
    },
  })
  try {
    await flushPromises()
    expect(wrapper.get('[data-testid="sut-artifact-digest"]').text()).toContain('deadbeef12345678')
    expect(wrapper.get('[data-testid="raw-vs-hybrid"]').text()).toContain('1.000000 / 0.000000')
    expect(wrapper.get('[data-testid="citation-triplet-summary"]').text()).toContain('Citation Support: 0.000000')
    expect(wrapper.get('[data-testid="derived-status-tag"]').text()).toContain('FAIL')
    // F30: Derived FAIL with reported PASS must still expose the failure promotion checkbox.
    expect(wrapper.find('input[type="checkbox"]').exists()).toBe(true)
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

it('surfaces calibration and gate-review API failures instead of silent empty states (F31)', async () => {
  locale.value = 'en-US'
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    if (url.includes('/auth/me')) return Response.json({ role: 'admin' })
    if (url.includes('/judge-calibrations')) {
      return Response.json({ error: { code: 'INTERNAL', message: 'Calibration DB error' } }, { status: 500 })
    }
    if (url.includes('/quality-gate-policy')) {
      return Response.json({
        revision: 1, enabled: true, block_warning: false, allow_skipped_eval: false,
        risk_tier: 'STANDARD_PRODUCTION', human_review_timeout_minutes: 1440,
        calibration_preset_json: { min_confidence: '0.950000', max_fpr_ci95_upper: '0.050000', min_agreement: '0.900000' },
        rules_json: [{ id: 'unit-tests', source: 'TEST', metric: 'failed', comparison: 'LE', threshold: '0', severity: 'BLOCK' }],
      })
    }
    if (url.endsWith('/projects/proj-1')) return Response.json({ id: 'proj-1', name: 'Demo', baseline_eval_run_id: null })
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
      { path: '/projects/:id/quality-gate', component: QualityGates, props: true },
      { path: '/projects/:id', component: { template: '<div />' } },
      { path: '/runs/:runId', component: RunDetail, props: true },
      { path: '/projects/:id/runs', component: { template: '<div />' } },
      { path: '/diagnostics', component: { template: '<div />' } },
    ],
  })
  await router.push('/projects/proj-1/quality-gate')
  const qg = mount(QualityGates, {
    props: { id: 'proj-1' },
    global: { plugins: [createPinia(), router, ElementPlus] },
  })
  try {
    await flushPromises()
    expect(qg.get('[data-testid="active-preset-summary"]').text()).toContain('0.950000')
    const calPanel = qg.get('[data-testid="judge-calibrations"]')
    expect(calPanel.text()).toContain('Calibration DB error')
    expect(calPanel.text()).not.toContain('No judge calibrations recorded yet')
  } finally {
    qg.unmount()
  }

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
