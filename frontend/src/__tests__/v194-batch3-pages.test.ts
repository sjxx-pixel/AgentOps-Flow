import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import ComparisonResult from '../components/ComparisonResult.vue'
import GateDecisionCard from '../components/GateDecisionCard.vue'
import { locale } from '../i18n'
import Comparison from '../pages/Comparison.vue'
import Datasets from '../pages/Datasets.vue'
import EvaluationDetail from '../pages/EvaluationDetail.vue'
import Knowledge from '../pages/Knowledge.vue'
import QualityGates from '../pages/QualityGates.vue'
import RunDetail from '../pages/RunDetail.vue'
import Settings from '../pages/Settings.vue'
import { useProjectContext } from '../projectContext'
import { useSession } from '../session'

const chartOptions: Record<string, unknown>[] = []
vi.mock('echarts/core', () => ({
  use: vi.fn(),
  init: () => ({
    setOption: vi.fn((opt: Record<string, unknown>) => {
      chartOptions.push(opt)
    }),
    resize: vi.fn(),
    dispose: vi.fn(),
  }),
}))

const overlay = {
  props: ['modelValue', 'title'],
  template: '<div v-if="modelValue"><slot /><slot name="footer" /></div>',
}

const page = (items: unknown[]) =>
  Response.json({ items, total: items.length, page: 1, page_size: 100 })

const wrappers: VueWrapper[] = []

beforeEach(() => {
  locale.value = 'en-US'
  localStorage.clear()
  chartOptions.splice(0)
  vi.stubGlobal('ResizeObserver', class {
    observe() {}
    disconnect() {}
  })
})

afterEach(() => {
  wrappers.splice(0).forEach(w => w.unmount())
  document.body.innerHTML = ''
  vi.unstubAllGlobals()
  locale.value = 'en-US'
})

describe('Task 1: Datasets P0-13 & P1-15', () => {
  it('badges published candidates, disables Edit/Reject on published & SUPERSEDED, includes T3 runtime snapshots, and supports HYBRID HUMAN_REVIEW when LLM is off', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    useSession(pinia).start('tok', 'ws-1', '2099-01-01T00:00:00Z')
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/', component: { template: '<div />' } },
        { path: '/datasets', component: Datasets },
      ],
    })
    await router.push('/datasets')

    const reviewBodies: Record<string, unknown>[] = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.includes('/projects')) {
        return page([{ id: 'proj-1', name: 'Demo', status: 'ACTIVE', source_kind: 'GIT_BOUND' }])
      }
      if (url.includes('/playbooks')) return Response.json([])
      if (url.includes('/settings/models')) return Response.json({ endpoint: null, model: null, credential_id: null, profiles: [] })
      if (url.includes('/settings/observability')) return Response.json({ provider: 'none', enabled: false })
      if (url.includes('/knowledge/snapshots')) {
        return Response.json([
          {
            id: 'snap-t3', created_at: '2026-12-28T00:00:00Z', workspace_id: 'ws-1', source_id: 'src-3',
            project_id: 'proj-1', ownership_scope: 'PROJECT_EXCLUSIVE', connector_kind: 'HTTP_API',
            authority_tier: 'T3', sensitivity_level: 'INTERNAL', allow_external_llm: false,
            version_strength: 'OBSERVED_HASH', coverage_status: 'COMPLETE', observed_total_items: 4,
            captured_item_count: 4, captured_bytes: 512, truncated: false, source_version_label: 'v1',
            retrieval_config_json: {}, retrieval_config_sha256: 'a'.repeat(64), content_sha256: '3'.repeat(64),
            limitation_badges_json: [], provenance_json: {},
          },
          {
            id: 'snap-t4', created_at: '2026-12-28T00:00:00Z', workspace_id: 'ws-1', source_id: 'src-4',
            project_id: 'proj-1', ownership_scope: 'PROJECT_EXCLUSIVE', connector_kind: 'MILVUS_REST',
            authority_tier: 'T4', sensitivity_level: 'INTERNAL', allow_external_llm: false,
            version_strength: 'OBSERVED_HASH', coverage_status: 'SAMPLED', observed_total_items: 2,
            captured_item_count: 2, captured_bytes: 256, truncated: false, source_version_label: 'v1',
            retrieval_config_json: {}, retrieval_config_sha256: 'b'.repeat(64), content_sha256: '4'.repeat(64),
            limitation_badges_json: [], provenance_json: {},
          },
        ])
      }
      if (url.includes('/datasets?') && (!init?.method || init.method === 'GET')) {
        return page([{ id: 'ds-1', project_id: 'proj-1', name: 'Local Suite', sensitivity_level: 'RESTRICTED', allow_external_llm: false }])
      }
      if (url.endsWith('/datasets/ds-1/versions')) return page([])
      if (url.endsWith('/datasets/ds-1/generation-runs')) return Response.json([])
      if (url.includes('/datasets/ds-1/candidates')) {
        return Response.json([
          {
            id: 'cand-pub', created_at: '2026-12-28T00:00:00Z', workspace_id: 'ws-1', project_id: 'proj-1',
            dataset_id: 'ds-1', generation_run_id: null, version_no: 2, case_key: 'published-case',
            case_json: { case_key: 'published-case', category: 'core', tags_json: [], is_critical: true, input_json: { q: 'hi' }, expected_output_json: { ok: true }, expected_tools_json: null, expected_contexts_json: null },
            provenance_json: {}, content_sha256: 'a'.repeat(64), approval_status: 'APPROVED',
            approved_content_sha256: 'a'.repeat(64), approved_by: 'admin', reviewed_at: '2026-12-28T00:00:00Z',
            review_reason: null, published_dataset_version_id: 'ver-published-1',
          },
          {
            id: 'cand-sup', created_at: '2026-12-28T00:00:00Z', workspace_id: 'ws-1', project_id: 'proj-1',
            dataset_id: 'ds-1', generation_run_id: null, version_no: 2, case_key: 'superseded-case',
            case_json: { case_key: 'superseded-case', category: 'core', tags_json: [], is_critical: false, input_json: { q: 'old' }, expected_output_json: { ok: true }, expected_tools_json: null, expected_contexts_json: null },
            provenance_json: {}, content_sha256: 'b'.repeat(64), approval_status: 'SUPERSEDED',
            approved_content_sha256: null, approved_by: null, reviewed_at: null, review_reason: null,
            published_dataset_version_id: null,
          },
          {
            id: 'cand-scope', created_at: '2026-12-28T00:00:00Z', workspace_id: 'ws-1', project_id: 'proj-1',
            dataset_id: 'ds-1', generation_run_id: null, version_no: 1, case_key: 'scope-case',
            case_json: { case_key: 'scope-case', category: 'core', tags_json: [], is_critical: true, input_json: { q: 'check' }, expected_output_json: { ok: true }, expected_tools_json: null, expected_contexts_json: null },
            provenance_json: { test_design: { requires_scope_decision: true } }, content_sha256: 'c'.repeat(64),
            approval_status: 'DRAFT', approved_content_sha256: null, approved_by: null, reviewed_at: null,
            review_reason: null, published_dataset_version_id: null,
          },
        ])
      }
      if (url.endsWith('/candidates/cand-scope/review') && init?.method === 'POST') {
        reviewBodies.push(JSON.parse(String(init.body)))
        return Response.json({ id: 'cand-scope', approval_status: 'APPROVED', version_no: 2 })
      }
      return Response.json([])
    }))

    const wrapper = mount(Datasets, {
      global: { plugins: [pinia, router, ElementPlus], stubs: { ElDialog: overlay, ElDrawer: overlay } },
    })
    wrappers.push(wrapper)
    await flushPromises()

    await wrapper.get('[data-testid="open-candidates-btn"]').trigger('click')
    await flushPromises()

    // Published badge & disabled Edit/Reject for published and SUPERSEDED candidates
    expect(wrapper.get('[data-testid="published-candidate-published-case"]').text()).toBe('Published')
    expect((wrapper.get('[data-testid="edit-candidate-published-case"]').element as HTMLButtonElement).disabled).toBe(true)
    expect((wrapper.get('[data-testid="reject-candidate-published-case"]').element as HTMLButtonElement).disabled).toBe(true)
    expect((wrapper.get('[data-testid="edit-candidate-superseded-case"]').element as HTMLButtonElement).disabled).toBe(true)
    expect((wrapper.get('[data-testid="reject-candidate-superseded-case"]').element as HTMLButtonElement).disabled).toBe(true)
    expect((wrapper.get('[data-testid="edit-candidate-scope-case"]').element as HTMLButtonElement).disabled).toBe(false)

    // T3 included alongside T4 in runtimeSnapshots
    const vm = wrapper.vm as unknown as { runtimeSnapshots: { id: string; authority_tier: string }[] }
    expect(vm.runtimeSnapshots.map(s => s.authority_tier)).toEqual(['T3', 'T4'])

    // HYBRID defaults to HUMAN_REVIEW when LLM is off (allow_external_llm: false and no local profile)
    await wrapper.get('[data-testid="choose-hybrid-scope-case"] input').setValue(true)
    await flushPromises()
    expect(wrapper.find('[data-testid="semantic-verifier-scope-case"]').exists()).toBe(true)
    await wrapper.get('[data-testid="approve-candidate-scope-case"]').trigger('click')
    await flushPromises()
    expect(reviewBodies).toHaveLength(1)
    expect(reviewBodies[0]).toMatchObject({
      decision: 'APPROVED',
      evaluation_mode: 'HYBRID',
      semantic_verifier: 'HUMAN_REVIEW',
    })
  })
})

describe('Task 2: QualityGates, GateDecisionCard, & RunDetail', () => {
  it('renders Gate Human Reviews queue, blocks 0-rule enabled policy & invalid TEST metric, and updates projectContext on baseline pin', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    const projectContext = useProjectContext(pinia)

    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/auth/me')) return Response.json({ role: 'admin' })
      if (url.includes('/projects?')) return page([{ id: 'proj-1', name: 'Demo', status: 'ACTIVE', baseline_eval_run_id: null, version_no: 1 }])
      if (url.endsWith('/projects/proj-1') && (!init?.method || init.method === 'GET')) {
        return Response.json({ id: 'proj-1', name: 'Demo', status: 'ACTIVE', baseline_eval_run_id: null, version_no: 1 })
      }
      if (url.endsWith('/projects/proj-1') && init?.method === 'PATCH') {
        const body = JSON.parse(String(init.body))
        return Response.json({ id: 'proj-1', name: 'Demo', status: 'ACTIVE', baseline_eval_run_id: body.baseline_eval_run_id, version_no: 2 })
      }
      if (url.endsWith('/quality-gate-policy')) {
        return Response.json({
          revision: 1, enabled: true, block_warning: false, allow_skipped_eval: false,
          risk_tier: 'STANDARD_PRODUCTION', human_review_timeout_minutes: 1440, rules_json: [],
        })
      }
      if (url.includes('/gate-reviews')) {
        return page([{
          id: 'rev-1', pipeline_run_id: 'run-pending-1', eval_run_id: 'eval-1', version_no: 1,
          status: 'PENDING', trigger_reasons_json: ['UNKNOWN_REQUIRED_CASES'],
          pending_cases_json: [{ case_key: 'case-1', derived_status: 'UNKNOWN', reasons: ['SEMANTIC_VERIFICATION_PENDING'] }],
          due_at: '2026-12-29T12:00:00Z', decided_by: null, decided_at: null, decision_note: null,
        }])
      }
      if (url.includes('/eval-runs?')) {
        return page([
          { id: 'eval-ok', project_id: 'proj-1', status: 'COMPLETED', origin: 'PLATFORM_RUNNER', trust_level: 'ATTESTED', commit_sha: 'a'.repeat(40), evaluator_type: 'deterministic' },
          { id: 'eval-manual', project_id: 'proj-1', status: 'COMPLETED', origin: 'MANUAL_IMPORT', trust_level: 'UNVERIFIED', commit_sha: 'b'.repeat(40), evaluator_type: 'manual' },
        ])
      }
      return page([])
    }))

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/projects/:id/quality-gate', component: QualityGates, props: true },
        { path: '/runs/:runId', component: { template: '<div />' } },
        { path: '/projects/:id', component: { template: '<div />' } },
      ],
    })
    await router.push('/projects/proj-1/quality-gate')

    const wrapper = mount(QualityGates, {
      props: { id: 'proj-1' },
      global: { plugins: [pinia, router, ElementPlus] },
    })
    wrappers.push(wrapper)
    await flushPromises()

    // Gate Human Reviews queue visible with run deep-link
    const reviewPanel = wrapper.get('[data-testid="gate-human-reviews-panel"]')
    expect(reviewPanel.text()).toContain('PENDING')
    expect(reviewPanel.text()).toContain('UNKNOWN_REQUIRED_CASES')
    expect(wrapper.get('[data-testid="gate-review-run-link-run-pending-1"]').attributes('href')).toBe('/runs/run-pending-1')

    // 0-rule enabled policy blocked
    expect(wrapper.find('[data-testid="empty-enabled-policy-alert"]').exists()).toBe(true)
    const saveBtn = wrapper.findAll('button').find(b => b.text() === 'Save')!
    expect((saveBtn.element as HTMLButtonElement).disabled).toBe(true)

    // TEST datalist exposes exact canonical JUnit metrics & rejects pass_rate
    const testOptions = wrapper.findAll('#gate-metrics-test option').map(o => o.attributes('value'))
    expect(testOptions).toEqual(['passed', 'failed', 'skipped', 'errors', 'duration_ms'])

    const vm = wrapper.vm as unknown as {
      policy: { rules_json: { id: string; source: string; metric: string; comparison: string; threshold: string; severity: string }[] }
      baseline: string | null
      persistBaseline: () => Promise<void>
    }
    vm.policy.rules_json.push({ id: 'bad-test', source: 'TEST', metric: 'pass_rate', comparison: 'GE', threshold: '0.9', severity: 'BLOCK' })
    await flushPromises()
    expect(wrapper.find('[data-testid="invalid-test-metric-alert"]').exists()).toBe(true)
    expect((saveBtn.element as HTMLButtonElement).disabled).toBe(true)

    // Pinning baseline updates projectContext.rememberProject()
    vm.baseline = 'eval-ok'
    await vm.persistBaseline()
    await flushPromises()
    expect(projectContext.projects.find(p => p.id === 'proj-1')?.baseline_eval_run_id).toBe('eval-ok')
  })

  it('strictly gates Approve Gate Waiver in GateDecisionCard and shows contextual ERROR guidance', async () => {
    const pinia = createPinia()
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/projects/:id/quality-gate', component: { template: '<div />' } },
        { path: '/projects/:id/pipeline', component: { template: '<div />' } },
        { path: '/settings', component: { template: '<div />' } },
        { path: '/datasets', component: { template: '<div />' } },
      ],
    })
    const baseEvidence = {
      decision: { verdict: 'FAIL' as const, comparability: 'DIRECT' as const, error_classification: null, rule_results_json: [] },
      waiver: null,
    }
    const wrapper = mount(GateDecisionCard, {
      props: {
        runId: 'run-1', projectId: 'proj-1', evidence: baseEvidence,
        isAdmin: false, runStatus: 'GATE_BLOCKED', triggerType: 'MANUAL', gateReviewStatus: null,
      },
      global: { plugins: [pinia, router, ElementPlus] },
    })
    wrappers.push(wrapper)

    // Non-admin cannot waive
    expect((wrapper.get('[data-testid="approve-waiver"]').element as HTMLButtonElement).disabled).toBe(true)
    // Non-blocking status (SUCCEEDED with WARNING) cannot waive
    await wrapper.setProps({ isAdmin: true, runStatus: 'SUCCEEDED' })
    expect((wrapper.get('[data-testid="approve-waiver"]').element as HTMLButtonElement).disabled).toBe(true)
    // REMEDIATION run cannot waive
    await wrapper.setProps({ runStatus: 'GATE_BLOCKED', triggerType: 'REMEDIATION' })
    expect((wrapper.get('[data-testid="approve-waiver"]').element as HTMLButtonElement).disabled).toBe(true)
    // Rejected human review cannot waive
    await wrapper.setProps({ triggerType: 'MANUAL', gateReviewStatus: 'REJECTED' })
    expect((wrapper.get('[data-testid="approve-waiver"]').element as HTMLButtonElement).disabled).toBe(true)
    // Admin + GATE_BLOCKED + MANUAL + APPROVED review CAN waive
    await wrapper.setProps({ gateReviewStatus: 'APPROVED' })
    expect((wrapper.get('[data-testid="approve-waiver"]').element as HTMLButtonElement).disabled).toBe(false)

    // Non-baseline ERROR shows contextual guidance & Quality Gates link
    await wrapper.setProps({
      evidence: {
        decision: { verdict: 'ERROR', comparability: 'DIRECT', error_classification: 'UNCOMPUTABLE_METRIC', rule_results_json: [] },
        waiver: null,
      },
    })
    const errAlert = wrapper.get('[data-testid="gate-error-guidance"]')
    expect(errAlert.text()).toContain('UNCOMPUTABLE_METRIC')
    expect(errAlert.text()).toContain('Open Quality Gates')
  })

  it('renders settled gate reviews + pending_cases_json links, hides Cancel in GATE_EVALUATING, and hides Retry on REMEDIATION runs', async () => {
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.includes('/logs/stream')) return new Response(null, { status: 204 })
      if (url.endsWith('/tests')) return Response.json({ summary: null })
      if (url.includes('/eval-runs?')) return page([{ id: 'eval-9', status: 'COMPLETED' }])
      if (url.endsWith('/gate-decision')) {
        return Response.json({
          decision: { verdict: 'FAIL', comparability: 'DIRECT', error_classification: null, eval_run_id: 'eval-9', rule_results_json: [] },
          waiver: null,
        })
      }
      if (url.endsWith('/gate-review')) {
        return Response.json({
          id: 'rev-settled', pipeline_run_id: 'run-rem', eval_run_id: 'eval-9', version_no: 2,
          status: 'REJECTED', trigger_reasons_json: ['UNKNOWN_REQUIRED_CASES'],
          pending_cases_json: [{ case_key: 'case-alpha', derived_status: 'UNKNOWN', reasons: ['SEMANTIC_VERIFICATION_PENDING'] }],
          due_at: '2026-12-29T00:00:00Z', decided_by: 'admin-1', decided_at: '2026-12-28T20:00:00Z', decision_note: 'Needs fix',
        })
      }
      if (url.endsWith('/auth/me')) return Response.json({ role: 'admin' })
      return Response.json({
        run: {
          id: 'run-rem', project_id: 'proj-1', status: 'GATE_BLOCKED', trigger_type: 'REMEDIATION',
          branch: 'fix/1', commit_sha: 'a'.repeat(40), version_no: 3, created_at: '2026-12-28T00:00:00Z',
        },
        stages: [],
      })
    }))

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/runs/:runId', component: RunDetail, props: true },
        { path: '/projects/:id/runs', component: { template: '<div />' } },
        { path: '/evaluations/:id', component: { template: '<div />' } },
      ],
    })
    await router.push('/runs/run-rem')
    const wrapper = mount(RunDetail, {
      props: { runId: 'run-rem' },
      global: { plugins: [createPinia(), router, ElementPlus] },
    })
    wrappers.push(wrapper)
    await flushPromises()

    // Settled REJECTED review & pending_cases_json rendered with link to EvaluationDetail
    const reviewPanel = wrapper.get('[data-testid="gate-human-review"]')
    expect(reviewPanel.text()).toContain('REJECTED')
    expect(reviewPanel.text()).toContain('admin-1')
    expect(reviewPanel.text()).toContain('Needs fix')
    const pendingBox = wrapper.get('[data-testid="gate-review-pending-cases"]')
    expect(pendingBox.text()).toContain('case-alpha')
    expect(pendingBox.find('a').attributes('href')).toContain('/evaluations/eval-9')
    // Retry hidden on REMEDIATION run, waiver disabled on REMEDIATION + REJECTED review
    expect(wrapper.findAll('button').some(b => b.text().includes('Retry Run'))).toBe(false)
    expect((wrapper.get('[data-testid="approve-waiver"]').element as HTMLButtonElement).disabled).toBe(true)

    // GATE_EVALUATING hides Cancel Run
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.includes('/logs/stream')) return new Response(null, { status: 204 })
      if (url.endsWith('/tests')) return Response.json({ summary: null })
      if (url.includes('/eval-runs?')) return page([])
      if (url.endsWith('/gate-decision') || url.endsWith('/gate-review')) return new Response(null, { status: 404 })
      return Response.json({
        run: { id: 'run-eval', project_id: 'proj-1', status: 'GATE_EVALUATING', trigger_type: 'MANUAL', branch: 'main', commit_sha: 'a'.repeat(40), version_no: 2, created_at: '2026-12-28T00:00:00Z' },
        stages: [],
      })
    }))
    const w2 = mount(RunDetail, {
      props: { runId: 'run-eval' },
      global: { plugins: [createPinia(), router, ElementPlus] },
    })
    wrappers.push(w2)
    await flushPromises()
    expect(w2.findAll('button').some(b => b.text().includes('Cancel Run'))).toBe(false)
  })
})

describe('Task 3: Comparison Split Charts & Actions', () => {
  it('splits 0..1 quality metrics and resource metrics into separate properly scaled charts', async () => {
    const wrapper = mount(ComparisonResult, {
      props: {
        comparison: {
          base_run_id: 'base-1', target_run_id: 'target-1', comparability: 'DIRECT', reason: null,
          metrics: [
            { name: 'Faithfulness', base: '0.82', target: '0.91', delta: '0.09' },
            { name: 'p95_latency_ms', base: '1420', target: '1180', delta: '-240' },
            { name: 'prompt_tokens', base: '2400', target: '2600', delta: '200' },
          ],
        },
      },
      global: { plugins: [createPinia(), ElementPlus] },
    })
    wrappers.push(wrapper)
    await flushPromises()

    expect(wrapper.find('[data-testid="comparison-quality-chart"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="comparison-resource-chart"]').exists()).toBe(true)
    expect(chartOptions).toHaveLength(2)
    expect(chartOptions[0].xAxis).toEqual({ type: 'value', min: 0, max: 1 })
    expect(chartOptions[1].xAxis).toEqual({ type: 'value' })
  })

  it('links Base/Target EvaluationDetail, clickable newly_failed_cases, and pins Target as baseline on INCOMPATIBLE', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    const projectContext = useProjectContext(pinia)
    const patchCalls: Record<string, unknown>[] = []

    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/auth/me')) return Response.json({ role: 'admin' })
      if (url.includes('/projects?')) return page([{ id: 'proj-1', name: 'Demo', status: 'ACTIVE', baseline_eval_run_id: 'base-1', version_no: 2 }])
      if (url.endsWith('/projects/proj-1') && (!init?.method || init.method === 'GET')) {
        return Response.json({ id: 'proj-1', name: 'Demo', status: 'ACTIVE', baseline_eval_run_id: 'base-1', version_no: 2 })
      }
      if (url.endsWith('/projects/proj-1') && init?.method === 'PATCH') {
        const body = JSON.parse(String(init.body))
        patchCalls.push(body)
        return Response.json({ id: 'proj-1', name: 'Demo', status: 'ACTIVE', baseline_eval_run_id: body.baseline_eval_run_id, version_no: 3 })
      }
      if (url.includes('/eval-runs?')) {
        return page([
          { id: 'base-1', project_id: 'proj-1', status: 'COMPLETED', evaluator_type: 'deterministic', commit_sha: 'a'.repeat(40) },
          { id: 'target-2', project_id: 'proj-1', status: 'COMPLETED', evaluator_type: 'deterministic', commit_sha: 'b'.repeat(40) },
        ])
      }
      if (url.includes('/compare?')) {
        return Response.json({
          base_run_id: 'base-1', target_run_id: 'target-2', comparability: 'LIMITED',
          reason: 'Evaluator versions differ', metrics: [], newly_failed_cases: ['reg-case-1'], fixed_cases: [],
        })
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
    const wrapper = mount(Comparison, {
      props: { id: 'proj-1', initialTarget: 'target-2' },
      global: { plugins: [pinia, router, ElementPlus], stubs: { ComparisonResult: true } },
    })
    wrappers.push(wrapper)
    await flushPromises()

    const vm = wrapper.vm as unknown as { base: string; target: string }
    vm.base = 'base-1'
    vm.target = 'target-2'
    await flushPromises()

    expect(wrapper.get('[data-testid="base-eval-link"]').attributes('href')).toBe('/evaluations/base-1')
    expect(wrapper.get('[data-testid="target-eval-link"]').attributes('href')).toBe('/evaluations/target-2')
    expect(wrapper.get('[data-testid="case-change-link-reg-case-1"]').attributes('href')).toBe('/evaluations/target-2?case_key=reg-case-1')
    await wrapper.get('[data-testid="pin-target-baseline-btn"]').trigger('click')
    await flushPromises()
    expect(patchCalls).toEqual([{ baseline_eval_run_id: 'target-2', version_no: 2 }])
    expect(projectContext.projects.find(p => p.id === 'proj-1')?.baseline_eval_run_id).toBe('target-2')
  })
})

describe('Task 4: EvaluationDetail P1-16', () => {
  it('supports UNKNOWN & review_status filters, renders case IO in drawer, provenance badges, and links stagedNotice to /datasets', async () => {
    const seenUrls: string[] = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      seenUrls.push(url)
      if (url.endsWith('/eval-runs/ev-16')) {
        return Response.json({
          id: 'ev-16', project_id: 'proj-1', pipeline_run_id: 'run-1', commit_sha: 'a'.repeat(40),
          evaluator_type: 'deterministic', status: 'COMPLETED', metrics_json: { SafetyPass: '1' },
          origin: 'PLATFORM_RUNNER', trust_level: 'ATTESTED', integrity_status: 'VERIFIED',
        })
      }
      if (url.includes('/eval-runs/ev-16/cases')) {
        return page([{
          case_key: 'case-unk-1',
          input: { query: 'Explain refund policy' },
          expected_output: { decision: 'ALLOW', days: 7 },
          actual_output: { decision: 'ALLOW', explanation: 'Refund within 7 days' },
          output_truncated: true,
          result: {
            id: 'res-1', case_id: 'c-1', status: 'PASS', derived_status: 'UNKNOWN',
            metric_scores_json: { SafetyPass: '1' }, actual_tools_json: null,
            failure_reason: null, review_status: 'UNREVIEWED',
          },
        }])
      }
      if (url.includes('/datasets?')) return page([{ id: 'ds-1', name: 'Suite A' }])
      if (url.endsWith('/datasets/ds-1/candidates/stage-from-failure') && init?.method === 'POST') {
        return Response.json({ candidates: [{ id: 'cand-1' }], rejected: [] }, { status: 201 })
      }
      return page([])
    }))

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/evaluations/:id', component: EvaluationDetail, props: true },
        { path: '/projects/:id/evaluations', component: { template: '<div />' } },
        { path: '/projects/:id/comparison', component: { template: '<div />' } },
        { path: '/runs/:runId', component: { template: '<div />' } },
        { path: '/datasets', component: { template: '<div />' } },
      ],
    })
    await router.push('/evaluations/ev-16')

    const wrapper = mount(EvaluationDetail, {
      props: { id: 'ev-16' },
      global: {
        plugins: [createPinia(), router, ElementPlus],
        stubs: { EvalMetricsChart: true, ElDrawer: overlay, ElDialog: overlay },
      },
    })
    wrappers.push(wrapper)
    await flushPromises()

    // Provenance badges rendered
    const prov = wrapper.get('[data-testid="eval-provenance-badges"]').text()
    expect(prov).toContain('ATTESTED')
    expect(prov).toContain('VERIFIED')
    expect(prov).toContain('PLATFORM_RUNNER')

    // Filter by UNKNOWN + UNREVIEWED
    const vm = wrapper.vm as unknown as { filter: string; reviewFilter: string; dataset: string; selected: Set<string>; stageAsCandidates: () => Promise<void> }
    vm.filter = 'UNKNOWN'
    vm.reviewFilter = 'UNREVIEWED'
    await flushPromises()
    expect(seenUrls.some(u => u.includes('status=UNKNOWN') && u.includes('review_status=UNREVIEWED'))).toBe(true)

    // Drawer displays input, expected_output, actual_output, and truncation note
    const detailsBtn = wrapper.findAll('button').find(b => b.text() === 'Details')!
    await detailsBtn.trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="case-input-block"]').text()).toContain('Explain refund policy')
    expect(wrapper.get('[data-testid="case-expected-output-block"]').text()).toContain('ALLOW')
    expect(wrapper.get('[data-testid="case-actual-output-block"]').text()).toContain('Refund within 7 days')
    expect(wrapper.text()).toContain('Output truncated for display.')

    // Staging displays stagedNotice linked to /datasets
    vm.selected.add('res-1')
    vm.dataset = 'ds-1'
    await vm.stageAsCandidates()
    await flushPromises()
    expect(wrapper.get('[data-testid="staged-notice-datasets-link"]').attributes('href')).toContain('/datasets?project_id=proj-1')
  })
})

describe('Task 5: Knowledge Edit, Enable/Disable, Delete Confirmation, & Default Host Root', () => {
  it('defaults LOCAL_FILE to HOST_COMPANION_ROOT when online host exists, edits & disables via PATCH, and confirms delete', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    useSession(pinia).start('tok', 'ws-1', '2099-01-01T00:00:00Z')
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/knowledge', component: Knowledge },
        { path: '/datasets', component: { template: '<div />' } },
      ],
    })
    await router.push('/knowledge')

    const patchCalls: { url: string; body: Record<string, unknown> }[] = []
    const deleteCalls: string[] = []
    let currentStatus: 'ACTIVE' | 'DISABLED' = 'ACTIVE'

    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.includes('/projects')) return page([])
      if (url.includes('/credentials')) return page([])
      if (url.endsWith('/local-workspace/hosts')) {
        return Response.json([{ id: 'host-1', name: 'Workstation', status: 'ONLINE', os_family: 'WINDOWS', version_no: 1 }])
      }
      if (url.includes('/local-workspace/hosts/host-1/roots')) {
        return Response.json([{ id: 'root-1', host_id: 'host-1', display_label: 'Docs', opaque_root_key: 'docs', revoked_at: null, version_no: 1 }])
      }
      if (url.endsWith('/knowledge/sources') && (!init?.method || init.method === 'GET')) {
        return Response.json([{
          id: 'src-1', created_at: '2026-12-28T00:00:00Z', workspace_id: 'ws-1', project_id: null,
          ownership_scope: 'WORKSPACE_SHARED', version_no: 3, name: 'Policy Docs',
          connector_kind: 'LOCAL_FILE', authority_tier: 'T1', sensitivity_level: 'INTERNAL',
          allow_external_llm: false, credential_id: null,
          config_json: { file_boundary_kind: 'CONTROL_PLANE_ROOT', relative_path: 'docs' },
          enabled_capabilities_json: ['READ_ITEMS'], effective_capabilities: ['READ_ITEMS'],
          read_budget_json: { max_items: 50, max_bytes: 524288, max_item_bytes: 32768, timeout_seconds: 10 },
          status: currentStatus,
        }])
      }
      if (url.endsWith('/knowledge/sources/src-1') && init?.method === 'PATCH') {
        const body = JSON.parse(String(init.body))
        patchCalls.push({ url, body })
        if (body.status) currentStatus = body.status
        return Response.json({ id: 'src-1', version_no: 4, status: currentStatus })
      }
      if (url.endsWith('/knowledge/sources/src-1') && init?.method === 'DELETE') {
        deleteCalls.push(url)
        return Response.json({ deleted: true })
      }
      if (url.endsWith('/knowledge/snapshots')) return Response.json([])
      return Response.json([])
    }))

    const wrapper = mount(Knowledge, {
      global: { plugins: [pinia, router, ElementPlus], stubs: { ElDialog: overlay } },
    })
    wrappers.push(wrapper)
    await flushPromises()

    // Add dialog defaults to HOST_COMPANION_ROOT with online host selected
    await wrapper.get('[data-testid="add-knowledge-source-btn"]').trigger('click')
    await flushPromises()
    const vm = wrapper.vm as unknown as {
      form: { file_boundary_kind: string; host_id: string; name: string }
      createOpen: boolean
    }
    expect(vm.form.file_boundary_kind).toBe('HOST_COMPANION_ROOT')
    expect(vm.form.host_id).toBe('host-1')
    vm.createOpen = false
    await flushPromises()

    // Edit source calls PATCH with version_no
    await wrapper.get('[data-testid="edit-knowledge-source-Policy Docs"]').trigger('click')
    await flushPromises()
    vm.form.name = 'Policy Docs v2'
    await wrapper.get('[data-testid="save-knowledge-source-btn"]').trigger('click')
    await flushPromises()
    expect(patchCalls[0].body).toMatchObject({ version_no: 3, name: 'Policy Docs v2' })

    // Disable toggle calls PATCH status=DISABLED
    await wrapper.get('[data-testid="toggle-knowledge-source-Policy Docs"]').trigger('click')
    await flushPromises()
    expect(patchCalls[1].body).toEqual({ version_no: 3, status: 'DISABLED' })
    expect(wrapper.find('[data-testid="knowledge-status-disabled-Policy Docs"]').exists()).toBe(true)

    // Delete requires confirmation before firing DELETE
    await wrapper.get('[data-testid="delete-knowledge-source-Policy Docs"]').trigger('click')
    await flushPromises()
    expect(deleteCalls).toHaveLength(0)
    await wrapper.get('[data-testid="confirm-delete-knowledge-source-btn"]').trigger('click')
    await flushPromises()
    expect(deleteCalls).toHaveLength(1)
  })
})

describe('Task 6: Settings Model Test Connection P1-9', () => {
  it('tests both saved profiles and unsaved draft profiles via POST /api/v1/settings/models/test and renders feedback', async () => {
    const testCalls: Record<string, unknown>[] = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/settings/jenkins')) return Response.json({ url: null, credential_id: null })
      if (url.endsWith('/settings/observability')) return Response.json({ provider: 'none', enabled: false })
      if (url.endsWith('/system/dependencies')) return Response.json({ items: [] })
      if (url.includes('/credentials')) return page([])
      if (url.includes('/audit-entries')) return page([])
      if (url.endsWith('/settings/models') && (!init?.method || init.method === 'GET')) {
        return Response.json({
          endpoint: 'http://127.0.0.1:11434/v1',
          model: 'qwen2.5:7b',
          credential_id: null,
          default_profile_id: 'ollama-local',
          profiles: [{
            id: 'ollama-local', name: 'Local Ollama', vendor: 'ollama', protocol: 'openai_compatible',
            endpoint: 'http://127.0.0.1:11434/v1', model: 'qwen2.5:7b', credential_id: null, is_local: true,
          }],
        })
      }
      if (url.endsWith('/settings/models/test') && init?.method === 'POST') {
        const body = JSON.parse(String(init.body))
        testCalls.push(body)
        if (body.profile_id === 'ollama-local') {
          return Response.json({
            ok: true, status_code: 200, latency_ms: 42,
            message: 'Model endpoint reachable', resolved_endpoint: 'http://127.0.0.1:11434/v1/models',
          })
        }
        return Response.json({
          ok: false, status_code: 401, latency_ms: 88,
          message: 'Unauthorized API key', resolved_endpoint: 'https://api.example.com/v1/models',
        })
      }
      return page([])
    }))

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/settings', component: Settings }],
    })
    await router.push('/settings?section=models')
    const wrapper = mount(Settings, {
      global: { plugins: [createPinia(), router, ElementPlus] },
    })
    wrappers.push(wrapper)
    await flushPromises()

    // Test saved profile (includes profile_id)
    await wrapper.get('[data-testid="model-test-btn"]').trigger('click')
    await flushPromises()
    expect(testCalls[0]).toMatchObject({
      profile_id: 'ollama-local',
      endpoint: 'http://127.0.0.1:11434/v1',
      is_local: true,
    })
    const res1 = wrapper.get('[data-testid="model-test-result"]').text()
    expect(res1).toContain('Connection OK')
    expect(res1).toContain('42 ms')
    expect(res1).toContain('200')

    // Add unsaved draft profile and test (omits profile_id)
    const addBtn = wrapper.findAll('button').find(b => b.text() === 'Add Model Profile')!
    await addBtn.trigger('click')
    await flushPromises()
    const vm = wrapper.vm as unknown as { currentProfile: { endpoint: string; model: string } }
    vm.currentProfile.endpoint = 'https://api.example.com/v1'
    vm.currentProfile.model = 'gpt-4.1'
    await flushPromises()

    await wrapper.get('[data-testid="model-test-btn"]').trigger('click')
    await flushPromises()
    expect(testCalls[1]).not.toHaveProperty('profile_id')
    expect(testCalls[1]).toMatchObject({
      endpoint: 'https://api.example.com/v1',
      model: 'gpt-4.1',
    })
    const res2 = wrapper.get('[data-testid="model-test-result"]').text()
    expect(res2).toContain('Connection Failed')
    expect(res2).toContain('Unauthorized API key')
    expect(res2).toContain('88 ms')
  })
})
