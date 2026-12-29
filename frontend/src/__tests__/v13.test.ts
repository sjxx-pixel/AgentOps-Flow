import { flushPromises, mount, type DOMWrapper, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElOption, ElSelect } from 'element-plus'
import { createPinia } from 'pinia'
import { nextTick } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import RemediationPanel from '../components/RemediationPanel.vue'
import RunDiagnostics from '../components/RunDiagnostics.vue'
import type { BlueprintInput, DiagnosticReport, EvalRun, RemediationStatus } from '../contracts'
import { locale, time } from '../i18n'
import Deployments from '../pages/Deployments.vue'
import EvaluationDetail from '../pages/EvaluationDetail.vue'
import Evaluations from '../pages/Evaluations.vue'
import Pipeline from '../pages/Pipeline.vue'
import Settings from '../pages/Settings.vue'

const wrappers: VueWrapper[] = []
const overlay = { props: ['modelValue'], template: '<div v-if="modelValue"><slot /></div>' }
const options = () => ({
  plugins: [
    createPinia(), ElementPlus,
    createRouter({ history: createMemoryHistory(), routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }] }),
  ],
  stubs: { ElDialog: overlay, ElDrawer: overlay, EvalMetricsChart: true },
})
const page = (items: unknown[]) => Response.json({ items, total: items.length, page: 1, page_size: 100 })
const now = '2026-12-12T00:00:00Z'
const sha = '0123456789abcdef0123456789abcdef01234567'
const project = { id: 'project', slug: 'test-project', name: 'Test Project', provider: 'local', default_branch: 'main' }

beforeEach(() => { locale.value = 'en-US' })
afterEach(() => {
  wrappers.splice(0).forEach(wrapper => wrapper.unmount())
  vi.unstubAllGlobals()
  locale.value = 'en-US'
})

function mockApi(handle: (path: string, request: RequestInit) => Response) {
  const fetcher = vi.fn(async (url: string, request: RequestInit) => handle(new URL(url, 'http://localhost').pathname, request))
  vi.stubGlobal('fetch', fetcher)
  return fetcher
}

function button(wrapper: VueWrapper | DOMWrapper<Element>, text: string) {
  const item = wrapper.findAll<HTMLButtonElement>('button').find(item => item.text() === text)
  if (!item) throw new Error('Missing button ' + text)
  return item
}

function field(wrapper: VueWrapper, text: string) {
  const item = wrapper.findAll('label').find(label => label.element.firstChild?.textContent?.trim() === text)
  if (!item) throw new Error('Missing field ' + text)
  return item
}

function select(wrapper: VueWrapper, text: string) {
  const element = field(wrapper, text).element
  const item = wrapper.findAllComponents(ElSelect).find(item => element.contains(item.element))
  if (!item) throw new Error('Missing select ' + text)
  return item
}

async function choose(wrapper: VueWrapper, text: string, value: string | null) {
  const item = select(wrapper, text)
  item.vm.$emit('update:modelValue', value)
  item.vm.$emit('change', value)
  await nextTick()
}

it('lists only releasable runs using status, branch, abbreviated SHA, and local time', async () => {
  const run = { commit_sha: sha, created_at: now, branch: 'release/v1.3', status: 'SUCCEEDED' }
  mockApi(path => {
    if (path.endsWith('/projects')) return page([project])
    if (path.endsWith('/environments')) return page([{ id: 'env-1', name: 'Staging' }])
    if (path.endsWith('/runs')) return page([
      { ...run, id: 'normal', trigger_type: 'MANUAL' },
      { ...run, id: 'verification', trigger_type: 'REMEDIATION' },
      { ...run, id: 'failed', trigger_type: 'MANUAL', status: 'FAILED' },
    ])
    return page([])
  })
  const wrapper = mount(Deployments, { props: { initialProject: project.id }, global: options() })
  wrappers.push(wrapper)
  await flushPromises()
  await button(wrapper, 'New Release').trigger('click')
  await flushPromises()
  const runOptions = select(wrapper, 'Pipeline Run').findAllComponents(ElOption)
  expect(runOptions.map(item => [item.props('value'), item.props('label')])).toEqual([
    ['normal', 'SUCCEEDED · release/v1.3 · 01234567 · ' + time(now)],
  ])
  await choose(wrapper, 'Pipeline Run', 'normal')
  expect(wrapper.get('code.sha').text()).toBe(sha)
})

it('loads and persists evaluation controls while preserving unrelated stage parameters', async () => {
  let stored = { trial_index: 2 } as Record<string, unknown>
  const fetcher = mockApi((path, request) => {
    if (path.endsWith('/projects/project')) return Response.json(project)
    if (path.endsWith('/settings/models')) return Response.json({ default_profile_id: 'default' })
    if (path.endsWith('/preview')) return Response.json({ rendered_jenkinsfile: 'pipeline {}' })
    if (path.endsWith('/pipeline-blueprints')) {
      if (request.method === 'POST') {
        const input = JSON.parse(String(request.body)) as BlueprintInput
        stored = input.stages.find(stage => stage.key === 'eval')!.parameters
        return Response.json({ revision: 2 })
      }
      return page([{ revision: 1, existing_jenkinsfile_mode: 'GENERATED', stage_config_json: [{ key: 'eval', enabled: true, parameters: stored }] }])
    }
    return page([])
  })
  const wrapper = mount(Pipeline, { attachTo: document.body, props: { id: project.id }, global: options() })
  wrappers.push(wrapper)
  await flushPromises()
  const concurrency = field(wrapper, 'Evaluation Concurrency').get<HTMLInputElement>('input')
  const trials = field(wrapper, 'Statistical Trials').get<HTMLInputElement>('input')
  const cache = () => wrapper.get<HTMLInputElement>('[data-testid="eval-allow-cache"] input[type="checkbox"]')
  expect(concurrency.element.value).toBe('1')
  expect(trials.element.value).toBe('1')
  expect(cache().element.checked).toBe(false)
  await wrapper.get('[data-testid="engine-toggle-deepeval"]').trigger('click')
  await nextTick()
  expect(concurrency.element.value).toBe('4')
  await concurrency.setValue('6')
  await trials.setValue('3')
  await cache().setValue(true)
  await vi.waitFor(() => expect(button(wrapper, 'Save Blueprint Revision').element.disabled).toBe(false), { timeout: 5000 })
  await button(wrapper, 'Save Blueprint Revision').trigger('click')
  await flushPromises()
  expect(fetcher.mock.calls.some(([, request]) => request.method === 'POST')).toBe(true)
  expect(stored).toMatchObject({ trial_index: 2, eval_concurrency: 6, total_trials: 3, allow_cache: true })

  const reopened = mount(Pipeline, { props: { id: project.id }, global: options() })
  wrappers.push(reopened)
  await flushPromises()
  expect(field(reopened, 'Evaluation Concurrency').get<HTMLInputElement>('input').element.value).toBe('6')
  expect(field(reopened, 'Statistical Trials').get<HTMLInputElement>('input').element.value).toBe('3')
  expect(reopened.get<HTMLInputElement>('[data-testid="eval-allow-cache"] input[type="checkbox"]').element.checked).toBe(true)
})

it('saves and clears Diagnostic Routing and applies pricing only from explicit Pricing Preset selections', async () => {
  const fast = {
    id: 'fast', name: 'Fast', vendor: 'deepseek', protocol: 'openai_compatible', endpoint: 'https://api.deepseek.com',
    model: 'deepseek-flash', input_cost_per_1m_usd: '0.15', output_cost_per_1m_usd: '0.45',
  }
  const deep = { ...fast, id: 'deep', name: 'Deep', model: 'deepseek-flash' }
  const save = vi.fn((body: unknown) => Response.json(body))
  mockApi((path, request) => {
    if (path.endsWith('/settings/models')) return request.method === 'PUT' ? save(JSON.parse(String(request.body))) :
      Response.json({ default_profile_id: fast.id, profiles: [fast, deep] })
    if (path.endsWith('/settings/jenkins')) return Response.json({ url: null, credential_id: null })
    return page([])
  })
  const wrapper = mount(Settings, { global: options() })
  wrappers.push(wrapper)
  await flushPromises()
  await button(wrapper, 'Models').trigger('click')
  const readCosts = () => [
    wrapper.get<HTMLInputElement>('[data-testid=input-cost-input]').element.value,
    wrapper.get<HTMLInputElement>('[data-testid=output-cost-input]').element.value,
  ]
  const readOffPeakCosts = () => [
    wrapper.get<HTMLInputElement>('[data-testid=off-peak-input-cost-input]').element.value,
    wrapper.get<HTMLInputElement>('[data-testid=off-peak-output-cost-input]').element.value,
  ]
  await choose(wrapper, 'Vendor Preset', 'openai')
  expect(readCosts()).toEqual(['0.15', '0.45'])
  expect(wrapper.find('[data-testid=off-peak-input-cost-input]').exists()).toBe(false)

  // DeepSeek CNY peak/off-peak preset switches currency to CNY, enables tiered pricing, and preserves API Model Name
  await choose(wrapper, 'Pricing Preset', 'deepseek-flash (CNY)')
  expect(select(wrapper, 'Billing Currency').props('modelValue')).toBe('CNY')
  expect(readCosts()).toEqual(['2.00', '8.00'])
  expect(readOffPeakCosts()).toEqual(['1.00', '4.00'])
  expect(wrapper.text()).toContain('Peak Input Cost (CNY per 1M tokens)')
  expect(wrapper.text()).toContain('Off-Peak Output Cost (CNY per 1M tokens)')
  expect(wrapper.get<HTMLInputElement>('[data-testid=api-model-name-input]').element.value).toBe('deepseek-flash')

  // Save CNY tiered profile: USD-specific legacy fields must be null
  await choose(wrapper, 'Thinking Mode', 'disabled')
  await wrapper.get('[data-testid=model-settings]').trigger('submit')
  await flushPromises()
  expect(save).toHaveBeenLastCalledWith(expect.objectContaining({
    profiles: [
      expect.objectContaining({
        id: 'fast',
        thinking_mode: 'disabled',
        billing_currency: 'CNY',
        input_cost_per_1m: '2.00',
        output_cost_per_1m: '8.00',
        tiered_pricing_enabled: true,
        off_peak_input_cost_per_1m: '1.00',
        off_peak_output_cost_per_1m: '4.00',
        input_cost_per_1m_usd: null,
        output_cost_per_1m_usd: null,
      }),
      expect.objectContaining({ id: 'deep' }),
    ],
  }))

  // Single-tier presets disable tiered pricing cleanly
  await choose(wrapper, 'Pricing Preset', 'Local / Free')
  expect(wrapper.find('[data-testid=off-peak-input-cost-input]').exists()).toBe(false)
  expect(readCosts()).toEqual(['0', '0'])
  await choose(wrapper, 'Pricing Preset', 'gpt-4.1')
  expect(select(wrapper, 'Billing Currency').props('modelValue')).toBe('USD')
  await wrapper.get('[data-testid=input-cost-input]').setValue('0.88')
  await choose(wrapper, 'Vendor Preset', 'anthropic')
  expect(readCosts()).toEqual(['0.88', '8.00'])
  await choose(wrapper, 'Fast Diagnostic Profile', 'fast')
  await choose(wrapper, 'Deep Diagnostic Profile', 'deep')
  await wrapper.get('[data-testid=model-settings]').trigger('submit')
  await flushPromises()
  expect(save).toHaveBeenLastCalledWith(expect.objectContaining({
    diagnostic_routing: { fast_profile_id: 'fast', deep_profile_id: 'deep' },
    profiles: [
      expect.objectContaining({
        id: 'fast',
        billing_currency: 'USD',
        input_cost_per_1m: '0.88',
        output_cost_per_1m: '8.00',
        tiered_pricing_enabled: false,
        off_peak_input_cost_per_1m: null,
        off_peak_output_cost_per_1m: null,
        input_cost_per_1m_usd: '0.88',
        output_cost_per_1m_usd: '8.00',
      }),
      expect.objectContaining({ id: 'deep' }),
    ],
  }))
  expect(select(wrapper, 'Fast Diagnostic Profile').props('modelValue')).toBe('fast')
  expect(select(wrapper, 'Deep Diagnostic Profile').props('modelValue')).toBe('deep')
  await choose(wrapper, 'Fast Diagnostic Profile', null)
  await choose(wrapper, 'Deep Diagnostic Profile', null)
  await wrapper.get('[data-testid=model-settings]').trigger('submit')
  await flushPromises()
  expect(save).toHaveBeenLastCalledWith(expect.objectContaining({ diagnostic_routing: { fast_profile_id: null, deep_profile_id: null } }))
})

const evalRun: EvalRun = {
  id: 'eval', pipeline_run_id: 'run', project_id: 'project', commit_sha: sha,
  evaluator_type: 'deterministic', status: 'COMPLETED', metrics_json: null, p95_latency_ms: null,
  prompt_tokens: null, completion_tokens: null, estimated_cost_usd: null, failure_reason: null,
}
const cached: EvalRun = { ...evalRun, total_trials: 3, cache_status: 'HIT', cache_source_eval_run_id: 'source/run', estimated_cost_usd: '0.98' }

describe('Evaluation cost, cache and trial evidence', () => {
  it('labels cached, paid, free and unknown costs in the list', async () => {
    mockApi(path => path.endsWith('/eval-runs') ? page([
      cached, { ...evalRun, id: 'paid', estimated_cost_usd: '1.5' }, { ...evalRun, id: 'free', estimated_cost_usd: '0' }, { ...evalRun, id: 'unknown' },
    ]) : page([project]))
    const wrapper = mount(Evaluations, { global: options() })
    wrappers.push(wrapper)
    await flushPromises()
    const rows = wrapper.findAll('tbody tr')
    expect(rows[0].text()).toContain('3 trials')
    expect(rows[0].get('.el-tag--info').text()).toBe('Cached')
    expect(rows.map(row => row.findAll('td')[5].text())).toEqual(['Cached · No new inference', '$1.5', '$0', '—'])
    locale.value = 'zh-CN'
    await nextTick()
    expect(rows[0].text()).toContain('3 轮采样')
    expect(rows[0].get('.el-tag--info').text()).toBe('缓存命中')
  })

  it('links to the cache source and shows run and per-case statistics and trial evidence', async () => {
    const trialStats = { total_trials: 3, metrics: { Accuracy: { mean: '0.8', min: '0.6', max: 1, stddev: '0.2', count: 3 } } }
    mockApi(path => path.endsWith('/cases') ? page([{
      case_key: 'numeric-case',
      result: {
        id: 'result', case_id: 'case', status: 'PASS', review_status: 'UNREVIEWED',
        metric_scores_json: { Accuracy: '0.8' }, trial_stats_json: { ...trialStats, metrics: { CaseAccuracy: trialStats.metrics.Accuracy } },
        evidence_json: { aof_trials: [{ trial_index: 1, status: 'PASS', metric_scores_json: { Accuracy: 1 } },
          { trial_index: 2, status: 'FAIL', metric_scores_json: { Accuracy: 0 }, failure_reason: 'Evidence mismatch' }] },
      },
    }]) : Response.json({ ...cached, trial_stats_json: trialStats }))
    const wrapper = mount(EvaluationDetail, { props: { id: 'eval' }, global: options() })
    wrappers.push(wrapper)
    await flushPromises()
    expect(wrapper.get('a[href="/evaluations/source%2Frun"]').text()).toContain('Cached')
    expect(wrapper.text()).toContain('3 trials')
    expect(wrapper.text()).toContain('Cost (USD) · Cached · No new inference')
    expect(wrapper.text()).not.toContain('$0.98')
    const summary = wrapper.get('.section-gap')
    expect(summary.findAll('th').map(item => item.text()).filter(Boolean)).toEqual(['Metric', 'Mean', 'Min', 'Max', 'Stddev', 'Trials'])
    expect(summary.findAll('tbody td').map(item => item.text())).toEqual(['Accuracy', '0.8', '0.6', '1', '0.2', '3'])
    await button(wrapper, 'Details').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('CaseAccuracy')
    expect(wrapper.text()).toContain('Trial Evidence')
    expect(wrapper.text()).toContain('Trial 2')
    expect(wrapper.text()).toContain('Evidence mismatch')
  })

  it.each([[null, '—'], ['0', '$0'], ['1.5', '$1.5']])('shows a detail cost of %s as %s without a cache hit', async (cost, label) => {
    mockApi(path => path.endsWith('/cases') ? page([]) : Response.json({ ...evalRun, estimated_cost_usd: cost }))
    const wrapper = mount(EvaluationDetail, { props: { id: 'eval' }, global: options() })
    wrappers.push(wrapper)
    await flushPromises()
    expect(wrapper.text()).toContain('Cost (USD) · ' + label)
    expect(wrapper.text()).not.toContain('Trial Statistics')
  })
})

const report: DiagnosticReport = {
  id: 'report', created_at: now, eval_run_id: null, facts_json: { routing_tier: 'DEEP', selected_profile_id: 'diagnostic-deep' },
  hypotheses_json: [], confidence: null, root_cause_category: 'lint', recommended_fixes_json: [],
  suggested_cases_json: [], feedback_status: 'UNRATED',
}
const patchSha = 'a'.repeat(64)
const proposal = (id: string, status: RemediationStatus = 'PROPOSED') => ({
  id, project_id: project.id, status, routing_tier: 'DEEP', proposal_branch: 'remediation/' + id, patch_sha256: patchSha,
  summary: 'Trim unused imports', touched_files_json: ['src/check.py'], version_no: 2,
})
const posted = (fetcher: ReturnType<typeof mockApi>) => fetcher.mock.calls
  .filter(([, request]) => request.method === 'POST')
  .map(([url, request]) => ({
    path: new URL(url, 'http://localhost').pathname,
    body: JSON.parse(String(request.body)),
    key: new Headers(request.headers).get('Idempotency-Key'),
  }))

describe('Diagnostic routing and guarded remediation', () => {
  it('shows the selected routing tier and profile above the remediation panel', async () => {
    mockApi(path => path.endsWith('/diagnostics') ? page([report]) : path.endsWith('/auth/me') ? Response.json({ role: 'viewer' }) : page([]))
    const wrapper = mount(RunDiagnostics, { props: { runId: 'run' }, global: options() })
    wrappers.push(wrapper)
    await flushPromises()
    expect(wrapper.get('.el-tag').text()).toBe('DEEP · diagnostic-deep')
    expect(wrapper.getComponent(RemediationPanel).props('reports')).toEqual([report])
  })

  it('generates a proposal, escapes and downloads the diff, verifies with idempotency, and approves only a passing result', async () => {
    const diff = 'diff --git a/src/check.py b/src/check.py\n+<script>window.diffMarker = true</script>'
    const createUrl = vi.fn(() => 'blob:test-patch')
    vi.stubGlobal('URL', class extends URL {
      static createObjectURL = createUrl
      static revokeObjectURL = vi.fn()
    })
    const anchorClick = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    let verifyAttempts = 0
    const fetcher = mockApi((path, request) => {
      if (path.endsWith('/auth/me')) return Response.json({ role: 'admin' })
      if (path.endsWith('/projects/project')) return Response.json(project)
      if (path.endsWith('/runs/run/remediations')) return page([proposal('blocked', 'VERIFIED_BLOCKED')])
      if (path.endsWith('/diagnostics/report/remediations')) return Response.json(proposal('new'), { status: 201 })
      if (path.endsWith('/patch')) return new Response(diff)
      if (path.endsWith('/verify')) {
        if (++verifyAttempts === 1) throw new TypeError('Network interrupted')
        return Response.json({ ...proposal('new', 'VERIFIED_PASS'), verification_run_id: 'verification', version_no: 3 })
      }
      if (path.endsWith('/approve') && request.method === 'POST') return Response.json(proposal('new', 'APPROVED'))
      return new Response(null, { status: 404 })
    })
    const wrapper = mount(RemediationPanel, { props: { runId: 'run', reports: [report] }, global: options() })
    wrappers.push(wrapper)
    await flushPromises()
    expect(button(wrapper, 'Generate Proposal').element.disabled).toBe(true)
    await choose(wrapper, 'Diagnostic Report', 'report')
    await field(wrapper, 'Source Paths (one per line, up to 8)').get('textarea').setValue(' src/check.py\n\nsrc/config.py\nsrc/check.py ')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(posted(fetcher)[0]).toEqual({
      path: '/api/v1/diagnostics/report/remediations', body: { source_paths: ['src/check.py', 'src/config.py'] }, key: expect.any(String),
    })
    const [added, blocked] = wrapper.findAll('article')
    expect(added.text()).toContain('remediation/new')
    expect(added.text()).toContain('Trim unused imports')
    expect(added.text()).toContain('src/check.py')
    await blocked.get('textarea').setValue('Reviewed')
    expect(button(blocked, 'Approve').element.disabled).toBe(true)
    await button(blocked, 'Approve').trigger('click')
    expect(posted(fetcher)).toHaveLength(1)

    await button(added, 'Preview Diff').trigger('click')
    await flushPromises()
    expect(added.get('pre.code-block').text()).toBe(diff)
    expect(added.get('pre.code-block').html()).toContain('&lt;script&gt;')
    expect(added.find('script').exists()).toBe(false)
    await button(added, 'Download Patch').trigger('click')
    await flushPromises()
    expect(createUrl).toHaveBeenCalledWith(expect.any(Blob))
    expect((anchorClick.mock.contexts[0] as HTMLAnchorElement).download).toBe('remediation-new.patch')
    await button(added, 'Hide Diff').trigger('click')
    expect(added.find('pre.code-block').exists()).toBe(false)

    for (let attempt = 0; attempt < 2; attempt++) {
      await button(added, 'Verify in Isolated Sandbox').trigger('click')
      await flushPromises()
    }
    const [first, retry] = posted(fetcher).slice(1)
    expect(first).toEqual({ path: '/api/v1/remediations/new/verify', body: { version_no: 2 }, key: expect.any(String) })
    expect(retry).toEqual(first)
    expect(added.get('a[href="/runs/verification"]').text()).toBe('Verification Run')
    expect(button(added, 'Approve').element.disabled).toBe(true)
    await added.get('textarea').setValue('  Inspected the changes and verification results  ')
    expect(button(added, 'Approve').element.disabled).toBe(false)
    await button(added, 'Approve').trigger('click')
    await flushPromises()
    expect(posted(fetcher).at(-1)).toMatchObject({
      path: '/api/v1/remediations/new/approve',
      body: { version_no: 3, patch_sha256: patchSha, decision_note: 'Inspected the changes and verification results' },
    })
    expect(added.text()).toContain('APPROVED')
  })

  it.each(['github', 'local'])('requires explicit review-only consent on proposed %s changes', async provider => {
    const fetcher = mockApi((path, request) => {
      if (path.endsWith('/auth/me')) return Response.json({ role: 'admin' })
      if (path.endsWith('/projects/project')) return Response.json({ ...project, provider })
      if (request.method === 'POST') return Response.json(proposal('candidate', 'APPROVED'))
      return page([proposal('candidate')])
    })
    const wrapper = mount(RemediationPanel, { props: { runId: 'run', reports: [] }, global: options() })
    wrappers.push(wrapper)
    await flushPromises()
    await wrapper.get('textarea').setValue('For branch review')
    expect(button(wrapper, 'Approve').element.disabled).toBe(true)
    if (provider === 'local') {
      expect(wrapper.find('input[type="checkbox"]').exists()).toBe(false)
      expect(posted(fetcher)).toEqual([])
    } else {
      await wrapper.get('input[type="checkbox"]').setValue(true)
      expect(button(wrapper, 'Approve').element.disabled).toBe(false)
      await button(wrapper, 'Approve').trigger('click')
      await flushPromises()
      expect(posted(fetcher)).toEqual([{
        path: '/api/v1/remediations/candidate/approve', key: expect.any(String),
        body: { version_no: 2, patch_sha256: patchSha, decision_note: 'For branch review', review_only: true },
      }])
    }
  })

  it('requires a separate branch and a full commit SHA for remote verification', async () => {
    const candidate = { ...proposal('remote'), target_branch: 'release' }
    const fetcher = mockApi((path, request) => {
      if (path.endsWith('/auth/me')) return Response.json({ role: 'operator' })
      if (path.endsWith('/projects/project')) return Response.json({ ...project, provider: 'gitee' })
      if (request.method === 'POST') return Response.json({ ...candidate, status: 'VERIFYING' })
      return page([candidate])
    })
    const wrapper = mount(RemediationPanel, { props: { runId: 'run', reports: [] }, global: options() })
    wrappers.push(wrapper)
    await flushPromises()
    const verify = button(wrapper, 'Verify in Isolated Sandbox')
    await field(wrapper, 'Remote Verification Commit SHA').get('input').setValue(sha)
    await field(wrapper, 'Remote Verification Branch').get('input').setValue('release')
    expect(verify.element.disabled).toBe(true)
    await field(wrapper, 'Remote Verification Branch').get('input').setValue('remediation/remote')
    expect(verify.element.disabled).toBe(false)
    await verify.trigger('click')
    await flushPromises()
    expect(posted(fetcher)).toEqual([{
      path: '/api/v1/remediations/remote/verify', key: expect.any(String),
      body: { version_no: 2, branch: 'remediation/remote', commit_sha: sha },
    }])
  })

  it('gates Admin decisions and sends rejection notes and cancellation versions', async () => {
    let role = 'operator'
    const fetcher = mockApi((path, request) => {
      if (path.endsWith('/auth/me')) return Response.json({ role })
      if (request.method === 'POST') return Response.json(path.endsWith('/reject')
        ? proposal('blocked', 'REJECTED') : proposal('pending', 'CANCELLED'))
      return page([proposal('blocked', 'VERIFIED_BLOCKED'), proposal('pending', 'VERIFYING')])
    })
    const operator = mount(RemediationPanel, { props: { runId: 'run', reports: [] }, global: options() })
    wrappers.push(operator)
    await flushPromises()
    expect(operator.findAll('button').map(item => item.text()).filter(text => ['Approve', 'Reject', 'Cancel'].includes(text))).toEqual([])
    role = 'admin'
    const admin = mount(RemediationPanel, { props: { runId: 'run', reports: [] }, global: options() })
    wrappers.push(admin)
    await flushPromises()
    expect(button(admin, 'Reject').element.disabled).toBe(true)
    await admin.get('textarea').setValue('Validation failed')
    await button(admin, 'Reject').trigger('click')
    await flushPromises()
    await button(admin, 'Cancel').trigger('click')
    await flushPromises()
    expect(posted(fetcher)).toEqual([
      { path: '/api/v1/remediations/blocked/reject', key: expect.any(String), body: { version_no: 2, decision_note: 'Validation failed' } },
      { path: '/api/v1/remediations/pending/cancel', key: expect.any(String), body: { version_no: 2 } },
    ])
  })
})
