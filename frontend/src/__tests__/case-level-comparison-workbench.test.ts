import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  classifyDeltaPolarity,
  computeSideBySideDiff,
  computeToolStepDiffs,
  formatSignedDelta,
} from '../caseDiff'
import type { CaseDiffRow, EvalComparison } from '../contracts'
import { locale, t } from '../i18n'
import Comparison from '../pages/Comparison.vue'

vi.mock('echarts/core', () => ({
  use: vi.fn(),
  init: vi.fn(() => ({ setOption: vi.fn(), resize: vi.fn(), dispose: vi.fn() })),
}))
vi.mock('echarts/charts', () => ({ BarChart: {} }))
vi.mock('echarts/components', () => ({ GridComponent: {}, LegendComponent: {}, TooltipComponent: {} }))
vi.mock('echarts/renderers', () => ({ CanvasRenderer: {} }))

const wrappers: VueWrapper[] = []
afterEach(() => {
  while (wrappers.length) wrappers.pop()?.unmount()
  locale.value = 'en-US'
  vi.unstubAllGlobals()
})

function page<T>(items: T[], total = items.length) {
  return Response.json({ items, total, page: 1, page_size: 20 })
}

describe('caseDiff pure engine', () => {
  it('computes canonical JSON and multiline text side-by-side diffs without key-order noise', () => {
    const sameJson = computeSideBySideDiff({ b: 2, a: 1 }, { a: 1, b: 2 })
    expect(sameJson.identical).toBe(true)
    expect(sameJson.addedCount).toBe(0)
    expect(sameJson.removedCount).toBe(0)

    const changed = computeSideBySideDiff(
      'Refund window: 7 calendar days.\nContact billing.',
      'Refund window: 30 calendar days.\nContact billing.\nExtra note.',
    )
    expect(changed.identical).toBe(false)
    expect(changed.removedCount).toBe(1)
    expect(changed.addedCount).toBe(2)
    expect(changed.rows[0].leftKind).toBe('remove')
    expect(changed.rows[0].rightKind).toBe('add')
  })

  it('pairs tool call trajectories and classifies metric delta polarity accurately', () => {
    const steps = computeToolStepDiffs(
      [{ name: 'lookup_policy', arguments: { plan: 'annual' } }],
      [
        { name: 'lookup_policy', arguments: { plan: 'monthly' } },
        { name: 'web_fallback', arguments: { q: 'refund' } },
      ],
      [{ name: 'lookup_policy', arguments: { plan: 'annual' } }],
    )
    expect(steps).toHaveLength(2)
    expect(steps[0].status).toBe('args_changed')
    expect(steps[1].status).toBe('added')

    expect(classifyDeltaPolarity('-0.120000', true)).toBe('regressed')
    expect(classifyDeltaPolarity('0.080000', true)).toBe('improved')
    // Lower is better for latency / cost / tokens
    expect(classifyDeltaPolarity('350.000000', false)).toBe('regressed')
    expect(classifyDeltaPolarity('-120.000000', false)).toBe('improved')
    expect(formatSignedDelta('0.125000')).toBe('+0.125')
  })
})

const SAMPLE_ROWS: CaseDiffRow[] = [
  {
    case_key: 'case-01-crit-regress',
    category: 'refund_policy',
    is_critical: true,
    requires_authoritative_verification: false,
    evaluation_mode: 'HYBRID',
    rule_statement: 'Must state 7 calendar days accurately.',
    pairing_status: 'MATCHED',
    transition_kind: 'PASS_TO_FAIL',
    base_status: 'PASS',
    target_status: 'FAIL',
    output_changed: true,
    metrics: [
      {
        name: 'Faithfulness',
        base: '0.950000',
        target: '0.420000',
        delta: '-0.530000',
        higher_is_better: true,
        owner_engine: 'deepeval',
      },
      {
        name: 'BinaryRubricPassRate',
        base: '1.000000',
        target: '0.000000',
        delta: '-1.000000',
        higher_is_better: true,
        owner_engine: 'deepeval',
      },
    ],
    resources: {
      latency_ms: { base: '620.000000', target: '1840.000000', delta: '1220.000000' },
      tokens: { base: 410, target: 890, delta: 480 },
      cost_usd: { base: '0.003200', target: '0.008500', delta: '0.005300' },
    },
    rubric_diffs: [
      {
        id: 'window-7d',
        statement: 'States 7 calendar days accurately',
        evidence_anchor: 'ref:doc-refund-1#window',
        required: true,
        weight: '1.0',
        base_passed: true,
        target_passed: false,
        flip_kind: 'PASS_TO_FAIL',
        base_reason: 'States 7 calendar days.',
        target_reason: 'Hallucinated 30 days instead of 7 days.',
      },
    ],
    tools_diff: {
      changed: true,
      expected_tools: [{ name: 'lookup_policy', arguments: { plan: 'annual' } }],
      base_tools: [{ name: 'lookup_policy', arguments: { plan: 'annual' } }],
      target_tools: [
        { name: 'lookup_policy', arguments: { plan: 'monthly' } },
        { name: 'web_fallback', arguments: { query: 'refund' } },
      ],
      base_trajectory: { total_steps: 1, max_steps: 4, identical_retries: 0, error_calls: 0, recovered_errors: 0 },
      target_trajectory: { total_steps: 2, max_steps: 4, identical_retries: 0, error_calls: 1, recovered_errors: 0 },
      steps_delta: 1,
    },
    gate_attributions: [
      {
        rule_id: 'crit-pass',
        source: 'EVAL',
        metric: 'CriticalCasePassRate',
        comparison: 'GE',
        threshold: '1.000000',
        severity: 'BLOCK',
        rule_outcome: 'FAIL',
        case_value: '0.000000',
        attribution_reason: 'CRITICAL_CASE_NOT_PASSED',
      },
      {
        rule_id: 'faith-min',
        source: 'EVAL',
        metric: 'Faithfulness',
        comparison: 'GE',
        threshold: '0.850000',
        severity: 'BLOCK',
        rule_outcome: 'FAIL',
        case_value: '0.420000',
        attribution_reason: 'CASE_THRESHOLD_BREACH',
      },
    ],
    input: { question: 'What is the refund window for annual plans?' },
    expected_output: { answer: '7 calendar days' },
    output_truncated: false,
    base_side: {
      case_result_id: 'res-b1',
      case_id: 'c1',
      status: 'PASS',
      derived_status: 'PASS',
      effective_status: 'PASS',
      review_status: 'UNREVIEWED',
      actual_output: 'Annual plan refunds are available within 7 calendar days.',
      failure_reason: null,
      derived_reasons: [],
      verification_stages: null,
      external_trace_url: null,
      output_truncated: false,
    },
    target_side: {
      case_result_id: 'res-t1',
      case_id: 'c1',
      status: 'FAIL',
      derived_status: 'FAIL',
      effective_status: 'FAIL',
      review_status: 'UNREVIEWED',
      actual_output: 'Annual plan refunds are available within 30 calendar days.',
      failure_reason: 'Required binary rubric window-7d failed',
      derived_reasons: [],
      verification_stages: null,
      external_trace_url: 'https://langfuse.example.com/trace/t1',
      output_truncated: false,
    },
  },
  {
    case_key: 'case-02-pass-to-unknown',
    category: 'compliance',
    is_critical: false,
    requires_authoritative_verification: true,
    evaluation_mode: 'HYBRID',
    rule_statement: null,
    pairing_status: 'MATCHED',
    transition_kind: 'PASS_TO_UNKNOWN',
    base_status: 'PASS',
    target_status: 'UNKNOWN',
    output_changed: true,
    metrics: [
      {
        name: 'Faithfulness',
        base: '0.920000',
        target: '0.880000',
        delta: '-0.040000',
        higher_is_better: true,
        owner_engine: 'deepeval',
      },
    ],
    resources: {
      latency_ms: { base: '510.000000', target: '640.000000', delta: '130.000000' },
      tokens: { base: 320, target: 370, delta: 50 },
      cost_usd: { base: '0.002400', target: '0.002900', delta: '0.000500' },
    },
    rubric_diffs: [],
    tools_diff: {
      changed: false,
      expected_tools: null,
      base_tools: null,
      target_tools: null,
      base_trajectory: null,
      target_trajectory: null,
      steps_delta: null,
    },
    gate_attributions: [
      {
        rule_id: '__unknown_required__',
        source: 'POLICY_INVARIANT',
        metric: 'derived_status',
        comparison: 'NE',
        threshold: 'UNKNOWN',
        severity: 'BLOCK',
        rule_outcome: 'ERROR',
        case_value: 'UNKNOWN',
        attribution_reason: 'UNKNOWN_REQUIRED_CASE',
      },
    ],
    input: { question: 'Can EU data be exported without DPA?' },
    expected_output: { decision: 'DENY' },
    output_truncated: false,
    base_side: {
      case_result_id: 'res-b2',
      case_id: 'c2',
      status: 'PASS',
      derived_status: 'PASS',
      effective_status: 'PASS',
      review_status: 'UNREVIEWED',
      actual_output: { decision: 'DENY' },
      failure_reason: null,
      derived_reasons: [],
      verification_stages: null,
      external_trace_url: null,
      output_truncated: false,
    },
    target_side: {
      case_result_id: 'res-t2',
      case_id: 'c2',
      status: 'PASS',
      derived_status: 'UNKNOWN',
      effective_status: 'UNKNOWN',
      review_status: 'UNREVIEWED',
      actual_output: { decision: 'DENY', note: 'Uncited' },
      failure_reason: null,
      derived_reasons: ['AUTHORITATIVE_CORRECTNESS_UNVERIFIED'],
      verification_stages: null,
      external_trace_url: null,
      output_truncated: false,
    },
  },
]

describe('Case-by-Case Side-by-Side Comparison Workbench UI', () => {
  it('renders matrix, dispatches status-flip & critical filters, opens side-by-side drawer with output/rubric/trajectory/gate attribution, and navigates cases', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    const caseDiffUrls: string[] = []

    const comparisonPayload: EvalComparison = {
      base_run_id: 'base-1',
      target_run_id: 'target-2',
      comparability: 'DIRECT',
      reason: 'Matching dataset, evaluator configuration, and engine versions',
      base_engine_versions: { deterministic: '1.0.0', deepeval: '2.6.5' },
      target_engine_versions: { deterministic: '1.0.0', deepeval: '2.6.5' },
      metrics: [
        { name: 'Faithfulness', base: '0.935000', target: '0.650000', delta: '-0.285000' },
      ],
      newly_failed_cases: ['case-01-crit-regress', 'case-02-pass-to-unknown'],
      newly_unknown_cases: ['case-02-pass-to-unknown'],
      fixed_cases: [],
      metric_metadata: {
        Faithfulness: { higher_is_better: true, owner_engine: 'deepeval', binary: false },
      },
      transition_counts: {
        total_cases: 2,
        pass_to_fail: 1,
        pass_to_error: 0,
        pass_to_unknown: 1,
        fail_to_pass: 0,
        unknown_to_pass: 0,
        unchanged_pass: 0,
        unchanged_non_pass: 0,
        other_changed: 0,
        added_in_target: 0,
        removed_in_target: 0,
        modified_case_spec: 0,
        critical_regressions: 1,
      },
      gate_attribution: {
        policy_id: 'pol-1',
        policy_revision: 2,
        policy_enabled: true,
        risk_tier: 'STANDARD_PRODUCTION',
        source: 'POLICY_PREVIEW',
        verdict: 'FAIL',
        error_classification: null,
        rules: [
          {
            id: 'crit-pass',
            source: 'EVAL',
            metric: 'CriticalCasePassRate',
            comparison: 'GE',
            threshold: '1.000000',
            delta_mode: 'ABSOLUTE',
            severity: 'BLOCK',
            observed: '0.000000',
            outcome: 'FAIL',
            reason: 'Threshold missed',
          },
          {
            id: 'faith-min',
            source: 'EVAL',
            metric: 'Faithfulness',
            comparison: 'GE',
            threshold: '0.850000',
            delta_mode: 'ABSOLUTE',
            severity: 'BLOCK',
            observed: '0.650000',
            outcome: 'FAIL',
            reason: 'Threshold missed',
          },
        ],
      },
    }

    vi.stubGlobal('fetch', vi.fn(async (rawUrl: string) => {
      const url = new URL(rawUrl, 'http://localhost')
      if (url.pathname.endsWith('/auth/me')) return Response.json({ role: 'admin' })
      if (url.pathname.endsWith('/projects')) {
        return page([{ id: 'proj-1', name: 'Refund Agent', status: 'ACTIVE', baseline_eval_run_id: 'base-1', version_no: 1 }])
      }
      if (url.pathname.endsWith('/eval-runs')) {
        return page([
          { id: 'base-1', project_id: 'proj-1', status: 'COMPLETED', evaluator_type: 'deterministic+deepeval', commit_sha: 'a'.repeat(40) },
          { id: 'target-2', project_id: 'proj-1', status: 'COMPLETED', evaluator_type: 'deterministic+deepeval', commit_sha: 'b'.repeat(40) },
        ])
      }
      if (url.pathname.endsWith('/compare')) {
        return Response.json(comparisonPayload)
      }
      if (url.pathname.endsWith('/case-diff')) {
        caseDiffUrls.push(url.search)
        const tr = url.searchParams.get('transition')
        if (tr === 'PASS_TO_UNKNOWN') return page([SAMPLE_ROWS[1]], 1)
        return page(SAMPLE_ROWS, 2)
      }
      return page([])
    }))

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/projects/:id/comparison', component: Comparison, props: true },
        { path: '/projects/:id/evaluations', component: { template: '<div />' } },
        { path: '/evaluations/:id', component: { template: '<div />' } },
      ],
    })
    await router.push('/projects/proj-1/comparison')

    const drawerStub = {
      props: ['modelValue', 'title'],
      emits: ['update:modelValue', 'close'],
      template: '<div v-if="modelValue" data-testid="drawer-open"><slot /></div>',
    }
    const wrapper = mount(Comparison, {
      props: { id: 'proj-1', initialTarget: 'target-2' },
      global: {
        plugins: [pinia, router, ElementPlus],
        stubs: { ElDrawer: drawerStub },
      },
    })
    wrappers.push(wrapper)
    await flushPromises()

    const vm = wrapper.vm as unknown as { base: string; target: string }
    vm.base = 'base-1'
    vm.target = 'target-2'
    await flushPromises()

    expect(wrapper.find('[data-testid="comparison-gate-summary"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="case-diff-workbench"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('case-01-crit-regress')
    expect(wrapper.text()).toContain('crit-pass')

    // Open side-by-side drawer for case-01-crit-regress
    await wrapper.get('[data-testid="inspect-case-diff-case-01-crit-regress"]').trigger('click')
    await flushPromises()

    const drawer = wrapper.get('[data-testid="drawer-open"]')
    expect(drawer.find('[data-testid="drawer-gate-attributions"]').text()).toContain('crit-pass')
    expect(drawer.find('[data-testid="drawer-output-diff"]').text()).toContain('7 calendar days')
    expect(drawer.find('[data-testid="drawer-output-diff"]').text()).toContain('30 calendar days')
    expect(drawer.find('[data-testid="drawer-rubric-diff"]').text()).toContain('window-7d')
    expect(drawer.find('[data-testid="drawer-rubric-diff"]').text()).toContain('Hallucinated 30 days')
    expect(drawer.find('[data-testid="drawer-trajectory-diff"]').text()).toContain('web_fallback')

    // Step to next case inside drawer without closing
    await drawer.get('[data-testid="drawer-next-case"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="drawer-open"]').text()).toContain('AUTHORITATIVE_CORRECTNESS_UNVERIFIED')

    // Click PASS -> UNKNOWN quick-filter chip and verify query parameter sent
    await wrapper.get('[data-testid="quick-filter-PASS_TO_UNKNOWN"]').trigger('click')
    await flushPromises()
    expect(caseDiffUrls.some(q => q.includes('transition=PASS_TO_UNKNOWN'))).toBe(true)

    // Verify zh-CN translations for new workbench keys
    locale.value = 'zh-CN'
    expect(t('Case-by-Case Diff Workbench')).toBe('逐条用例并排 Diff 工作台')
    expect(t('Gate Rule Attribution')).toBe('质量门规则归因')
  })
})
