import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElSelect } from 'element-plus'
import { createPinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import { nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import GateDecisionCard from '../components/GateDecisionCard.vue'
import type { EvalComparison, GateDecision, GateRule, ModelProfile } from '../contracts'
import { locale, t } from '../i18n'
import Comparison from '../pages/Comparison.vue'
import Pipeline from '../pages/Pipeline.vue'
import QualityGates from '../pages/QualityGates.vue'
import RunDetail from '../pages/RunDetail.vue'
import Settings from '../pages/Settings.vue'

const wrappers: VueWrapper[] = []
const router = () => createRouter({ history: createMemoryHistory(), routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }] })
const options = () => ({ plugins: [createPinia(), router(), ElementPlus], stubs: { RouterLink: true, ComparisonResult: true } })
const page = (items: unknown[]) => Response.json({ items, total: items.length, page: 1, page_size: 100 })
const legacy = { endpoint: 'https://existing.example/v1', model: 'legacy-model', credential_id: 'model-credential' }
const target: ModelProfile = { id: 'target', name: 'Target', vendor: 'openai', protocol: 'openai_compatible', endpoint: 'https://api.openai.com/v1', model: 'target-model' }
const judge: ModelProfile = { id: 'judge', name: 'Judge', vendor: 'anthropic', protocol: 'anthropic_messages', endpoint: 'https://api.anthropic.com', model: 'judge-model' }

beforeEach(() => { locale.value = 'en-US' })
afterEach(() => {
  wrappers.splice(0).forEach(wrapper => wrapper.unmount())
  vi.unstubAllGlobals()
  locale.value = 'en-US'
})

function mockApi(handle: (url: URL, options: RequestInit) => Response) {
  const fetcher = vi.fn(async (path: string, options: RequestInit) => handle(new URL(path, 'http://localhost'), options))
  vi.stubGlobal('fetch', fetcher)
  return fetcher
}

function button(wrapper: VueWrapper, text: string) {
  const item = wrapper.findAll('button').find(item => item.text() === text)
  if (!item) throw new Error(`Missing button ${text}`)
  return item
}

function label(wrapper: VueWrapper, text: string) {
  const item = wrapper.findAll('label').reverse().find(item => item.element.firstChild?.textContent?.trim() === text || item.text() === text)
  if (!item) throw new Error(`Missing field ${text}`)
  return item
}

function select(wrapper: VueWrapper, text: string) {
  const element = label(wrapper, text).element
  const item = wrapper.findAllComponents(ElSelect).find(item => element.contains(item.element))
  if (!item) throw new Error(`Missing select ${text}`)
  return item
}

async function choose(wrapper: VueWrapper, text: string, value: string | number | null) {
  const item = select(wrapper, text)
  item.vm.$emit('update:modelValue', value)
  item.vm.$emit('change', value)
  await nextTick()
}

async function settingsWith(settings: unknown, save: (body: unknown) => Response) {
  const fetcher = mockApi((url, request) => {
    if (url.pathname.endsWith('/settings/models')) return request.method === 'PUT' ? save(JSON.parse(String(request.body))) : Response.json(settings)
    if (url.pathname.endsWith('/settings/jenkins')) return Response.json({ url: null, credential_id: null })
    if (url.pathname.endsWith('/credentials')) return page([{ id: 'model-credential', name: 'Model API', kind: 'model' }])
    return page([])
  })
  const wrapper = mount(Settings, { attachTo: document.body, global: options() })
  wrappers.push(wrapper)
  await flushPromises()
  return { wrapper, fetcher }
}

describe('Multi-vendor Model Profiles', () => {
  it('preserves a model draft while switching between settings sections', async () => {
    const put = vi.fn(() => Response.json(legacy))
    const { wrapper } = await settingsWith(legacy, put)
    const form = wrapper.get('[data-testid="model-settings"]')
    expect(form.isVisible()).toBe(false)
    await button(wrapper, 'Models').trigger('click')
    expect(form.isVisible()).toBe(true)
    await label(wrapper, 'Model').get('input').setValue('draft')
    await button(wrapper, 'Credentials').trigger('click')
    expect(form.isVisible()).toBe(false)
    await button(wrapper, 'Models').trigger('click')
    expect(label(wrapper, 'Model').get<HTMLInputElement>('input').element.value).toBe('draft')
    expect(put).not.toHaveBeenCalled()
  })

  it('hydrates legacy values and saves a compatible single-endpoint edit', async () => {
    const invalidRequest = { error: { code: 'VALIDATION_ERROR', message: 'Invalid request' } }
    const put = vi.fn(body => 'profiles' in body ? Response.json(invalidRequest, { status: 422 }) : Response.json(body))
    const { wrapper } = await settingsWith(legacy, put)
    expect(label(wrapper, 'Endpoint URL').get<HTMLInputElement>('input').element.value).toBe(legacy.endpoint)
    expect(label(wrapper, 'Model').get<HTMLInputElement>('input').element.value).toBe(legacy.model)
    expect(label(wrapper, 'Default Model Profile').text()).toContain(legacy.model)
    expect(label(wrapper, 'Credential').text()).toContain('Model API')
    await label(wrapper, 'Model').get('input').setValue('updated')
    await wrapper.get('[data-testid="model-settings"]').trigger('submit')
    await flushPromises()
    expect(put).toHaveBeenNthCalledWith(1, expect.objectContaining({
      ...legacy, model: 'updated', default_profile_id: 'legacy',
      profiles: [expect.objectContaining({ id: 'legacy', model: 'updated', protocol: 'openai_compatible', credential_id: legacy.credential_id })],
    }))
    expect(put).toHaveBeenNthCalledWith(2, { ...legacy, model: 'updated' })
    expect(wrapper.get('[data-testid="model-settings"] [role="status"]').text()).toBe('Saved')
  })

  it('configures a fresh legacy endpoint and preserves the draft when multiple profiles cannot be saved', async () => {
    const put = vi.fn(body => 'profiles' in body ? Response.json({ error: { code: 'VALIDATION_ERROR', message: 'Invalid request' } }, { status: 422 }) : Response.json(body))
    const { wrapper } = await settingsWith({ endpoint: null, model: null, credential_id: null }, put)
    await button(wrapper, 'Add Model Profile').trigger('click')
    await label(wrapper, 'Endpoint URL').get('input').setValue(legacy.endpoint)
    await label(wrapper, 'Model').get('input').setValue(legacy.model)
    await wrapper.get('[data-testid="model-settings"]').trigger('submit')
    await flushPromises()
    expect(put).toHaveBeenLastCalledWith({ ...legacy, credential_id: null })

    await button(wrapper, 'Add Model Profile').trigger('click')
    await choose(wrapper, 'Vendor Preset', 'anthropic')
    await label(wrapper, 'Name').get('input').setValue('Claude')
    await label(wrapper, 'Model').get('input').setValue(judge.model)
    await wrapper.get('[data-testid="model-settings"]').trigger('submit')
    await flushPromises()
    expect(put).toHaveBeenCalledTimes(3)
    expect(wrapper.text()).toContain('This server supports only a single model endpoint.')
    expect(label(wrapper, 'Model').get<HTMLInputElement>('input').element.value).toBe(judge.model)
    expect(wrapper.find('[data-testid="model-settings"] [role="status"]').exists()).toBe(false)
  })

  it('prefills every preset, saves two profiles with a default, and can remove a saved profile', async () => {
    const put = vi.fn(body => Response.json(body))
    const { wrapper } = await settingsWith({ endpoint: null, model: null, credential_id: null, profiles: [] }, put)
    await button(wrapper, 'Add Model Profile').trigger('click')
    const presets = [
      ['deepseek', 'https://api.deepseek.com', 'deepseek-v4-pro'],
      ['openai', 'https://api.openai.com/v1', 'gpt-4.1'],
      ['qwen', 'https://dashscope.aliyuncs.com/compatible-mode/v1', 'qwen-plus'],
      ['zhipu', 'https://open.bigmodel.cn/api/paas/v4', 'glm-4-plus'],
      ['moonshot', 'https://api.moonshot.cn/v1', 'kimi-k2'],
      ['doubao', 'https://ark.cn-beijing.volces.com/api/v3', 'doubao-pro'],
      ['siliconflow', 'https://api.siliconflow.cn/v1', 'Qwen/Qwen2.5-72B-Instruct'],
      ['anthropic', 'https://api.anthropic.com', 'claude-sonnet-4-5', 'anthropic_messages'],
      ['gemini', 'https://generativelanguage.googleapis.com/v1beta', 'gemini-2.5-pro', 'gemini_generate_content'],
      ['ollama', 'http://host.docker.internal:11434/v1', undefined],
      ['custom', 'http://host.docker.internal:11434/v1', undefined],
    ]
    for (const [vendor, endpoint, placeholder, protocol] of presets) {
      await choose(wrapper, 'Vendor Preset', vendor!)
      expect(label(wrapper, 'Endpoint URL').get<HTMLInputElement>('input').element.value).toBe(endpoint)
      const model = label(wrapper, 'Model').get<HTMLInputElement>('input')
      expect(model.attributes('placeholder')).toBe(placeholder)
      expect(model.element.value).toBe('')
      expect(select(wrapper, 'Protocol').props('modelValue')).toBe(protocol ?? 'openai_compatible')
      expect(wrapper.findAll<HTMLInputElement>('input[type="checkbox"]').some(input => input.element.checked)).toBe(vendor === 'ollama')
    }
    await choose(wrapper, 'Vendor Preset', 'deepseek')
    await label(wrapper, 'Model Profile ID').get('input').setValue('deep')
    await label(wrapper, 'Name').get('input').setValue('DeepSeek Primary')
    await label(wrapper, 'Model').get('input').setValue('deepseek-v4-pro')
    await choose(wrapper, 'Credential', 'model-credential')
    await label(wrapper, 'Input Cost (USD per 1M tokens)').get('input').setValue('0.150000')
    await label(wrapper, 'Output Cost (USD per 1M tokens)').get('input').setValue('1.20')
    await label(wrapper, 'Supports JSON Mode').get('input').setValue(true)
    await button(wrapper, 'Add Model Profile').trigger('click')
    await choose(wrapper, 'Vendor Preset', 'anthropic')
    await label(wrapper, 'Model Profile ID').get('input').setValue('claude')
    await label(wrapper, 'Name').get('input').setValue('Claude Judge')
    await label(wrapper, 'Model').get('input').setValue('claude-sonnet-4-5')
    await choose(wrapper, 'Default Model Profile', 'claude')
    await wrapper.get('[data-testid="model-settings"]').trigger('submit')
    await flushPromises()
    expect(put).toHaveBeenLastCalledWith({
      default_profile_id: 'claude', endpoint: 'https://api.anthropic.com', model: 'claude-sonnet-4-5', credential_id: null,
      profiles: [
        { id: 'deep', name: 'DeepSeek Primary', vendor: 'deepseek', protocol: 'openai_compatible', endpoint: 'https://api.deepseek.com', model: 'deepseek-v4-pro',
          credential_id: 'model-credential', is_local: false, supports_json_mode: true, input_cost_per_1m_usd: '0.150000', output_cost_per_1m_usd: '1.20' },
        expect.objectContaining({ id: 'claude', vendor: 'anthropic', protocol: 'anthropic_messages', input_cost_per_1m_usd: null, output_cost_per_1m_usd: null }),
      ],
    })
    await button(wrapper, 'Remove Model Profile').trigger('click')
    await wrapper.get('[data-testid="model-settings"]').trigger('submit')
    await flushPromises()
    expect(put).toHaveBeenLastCalledWith(expect.objectContaining({ default_profile_id: 'deep', profiles: [expect.objectContaining({ id: 'deep' })] }))
  })
})

const requestedMetrics = ['Faithfulness', 'AnswerRelevancy', 'MultiTurnConsistency', 'SourceAttributionAccuracy']

async function pipelineWith(settings: Response, parameters: Record<string, unknown>, mode = 'GENERATED', enabled = true) {
  const fetcher = mockApi((url, request) => {
    const path = url.pathname
    if (path.endsWith('/settings/models')) return settings.clone()
    if (path.endsWith('/projects/project')) return Response.json({ default_branch: 'main', name: 'Project' })
    if (path.endsWith('/preview')) return Response.json({ rendered_jenkinsfile: 'pipeline {}' })
    if (path.endsWith('/pipeline-blueprints')) return request.method === 'POST' ? Response.json({ revision: 2 }) : page([{
      revision: 1, existing_jenkinsfile_mode: mode, stage_config_json: [{ key: 'eval', enabled, parameters }],
    }])
    if (path.endsWith('/datasets')) return page([{ id: 'dataset', name: 'Dataset', allow_external_llm: false }])
    if (path.endsWith('/versions')) return page([{ id: 'version', version_tag: 'v1' }])
    return page([])
  })
  const wrapper = mount(Pipeline, { attachTo: document.body, props: { id: 'project' }, global: options() })
  wrappers.push(wrapper)
  await flushPromises()
  return { wrapper, fetcher }
}

function evalParameters(wrapper: VueWrapper) {
  return JSON.parse(wrapper.findAll<HTMLInputElement>('.stage-row input').find(input => input.element.value.includes('model_config_json'))!.element.value)
}

describe('Pipeline Blueprint evaluation settings', () => {
  it('keeps invalid parameters visible for correction when filtering to enabled stages', async () => {
    const { wrapper } = await pipelineWith(Response.json({ profiles: [] }), { trial_index: 2 })
    const stage = wrapper.get('.stage-row.enabled')
    const params = stage.get('.parameters input')
    await wrapper.get('.stage-list .el-checkbox input').setValue(true)
    expect(wrapper.findAll('.stage-row').filter(row => row.isVisible())).toHaveLength(1)
    await params.setValue('{')
    await stage.get('.el-switch').trigger('click')
    expect(stage.classes()).not.toContain('enabled')
    expect(stage.isVisible()).toBe(true)
    expect(stage.text()).toContain('Enter a valid JSON object.')
    await stage.get('.parameters input').setValue('{"trial_index":3}')
    expect(stage.isVisible()).toBe(false)
    await wrapper.get('.stage-list .el-checkbox input').setValue(false)
    await stage.get('.el-switch').trigger('click')
    expect(stage.get<HTMLInputElement>('.parameters input').element.value).toBe('{"trial_index":3}')
  })

  it('selects profiles, warns on restricted datasets, and saves live configuration with the blueprint', async () => {
    const { wrapper, fetcher } = await pipelineWith(Response.json({ ...legacy, default_profile_id: 'target', profiles: [target, judge] }), { trial_index: 2 })
    expect(select(wrapper, 'Evaluation Mode').props('modelValue')).toBe('deterministic')
    await choose(wrapper, 'Dataset Version', 'version')
    await choose(wrapper, 'Evaluation Mode', 'live')
    expect(evalParameters(wrapper).model_config_json).toEqual({ mode: 'live', target_profile_id: 'target', judge_profile_id: 'target', metrics: requestedMetrics })
    await choose(wrapper, 'Target Model Profile', 'target')
    await choose(wrapper, 'Judge Model Profile', 'judge')
    expect(wrapper.text()).toContain('This Eval Dataset disallows external model calls.')
    const expected = { trial_index: 2, dataset_version_id: 'version', model_config_json: {
      mode: 'live', target_profile_id: 'target', judge_profile_id: 'judge', metrics: requestedMetrics,
    } }
    expect(evalParameters(wrapper)).toEqual(expected)
    await vi.waitFor(() => expect(button(wrapper, 'Save Blueprint Revision').attributes('disabled')).toBeUndefined())
    await button(wrapper, 'Save Blueprint Revision').trigger('click')
    await flushPromises()
    const saved = fetcher.mock.calls.find(([path, request]) => path.endsWith('/pipeline-blueprints') && request.method === 'POST')
    expect(JSON.parse(String(saved?.[1].body)).stages).toContainEqual({ key: 'eval', enabled: true, parameters: expected })
    await choose(wrapper, 'Evaluation Mode', 'deterministic')
    expect(evalParameters(wrapper)).toEqual({ ...expected, model_config_json: { mode: 'deterministic' } })
    expect(wrapper.text()).not.toContain('disallows external model calls')
    expect(wrapper.text()).not.toContain('Judge Model Profile')
  })

  it('accepts manual IDs after a 403 without surfacing a permission error', async () => {
    const { wrapper } = await pipelineWith(new Response(null, { status: 403 }), { model_config_json: { mode: 'live', target_profile_id: 'prior' } })
    const targetId = label(wrapper, 'Target Model Profile').get<HTMLInputElement>('input')
    expect(targetId.element.value).toBe('prior')
    await label(wrapper, 'Judge Model Profile').get('input').setValue('manual-judge')
    expect(evalParameters(wrapper).model_config_json).toEqual({ mode: 'live', target_profile_id: 'prior', judge_profile_id: 'manual-judge', metrics: requestedMetrics })
    expect(wrapper.text()).not.toContain('HTTP_403')
  })

  it.each([['EXISTING', true], ['GENERATED', false]] as const)('skips the model request in %s mode with eval enabled=%s', async (mode, enabled) => {
    const { wrapper, fetcher } = await pipelineWith(Response.json({ profiles: [] }), {}, mode, enabled)
    expect(fetcher.mock.calls.some(([path]) => path.endsWith('/settings/models'))).toBe(false)
    expect(wrapper.text()).not.toContain('Evaluation Mode')
  })
})

describe('Quality Gate Policy delta modes and presets', () => {
  it('defaults old baseline rules to absolute and saves both presets with their exact thresholds', async () => {
    const oldRule = { id: 'latency', source: 'BASELINE_DELTA', metric: 'p95_latency_ms', comparison: 'LE', threshold: '20', severity: 'BLOCK' }
    const put = vi.fn((rules: GateRule[]) => Response.json({ revision: 2, enabled: true, block_warning: false, rules_json: rules }))
    mockApi((url, request) => {
      if (url.pathname.endsWith('/auth/me')) return Response.json({ role: 'admin' })
      if (url.pathname.endsWith('/quality-gate-policy')) return request.method === 'PUT' ? put(JSON.parse(String(request.body)).rules) :
        Response.json({ revision: 1, enabled: true, block_warning: false, rules_json: [oldRule] })
      if (url.pathname.endsWith('/project')) return Response.json({ id: 'project', name: 'Project' })
      return page([])
    })
    const wrapper = mount(QualityGates, { props: { id: 'project' }, global: options() })
    wrappers.push(wrapper)
    await flushPromises()
    expect(select(wrapper, 'Delta Mode').props('modelValue')).toBe('ABSOLUTE')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(put).toHaveBeenLastCalledWith([{ ...oldRule, delta_mode: 'ABSOLUTE' }])
    await choose(wrapper, 'Delta Mode', 'RELATIVE')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(put).toHaveBeenLastCalledWith([{ ...oldRule, delta_mode: 'RELATIVE' }])

    await button(wrapper, 'Load Recommended AI Gate Preset').trigger('click')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const recommended = [
      { id: 'unit-tests', source: 'TEST', metric: 'failed', comparison: 'LE', threshold: '0', severity: 'BLOCK' },
      { id: 'critical-cases', source: 'EVAL', metric: 'CriticalCasePassRate', comparison: 'GE', threshold: '1', severity: 'BLOCK' },
      { id: 'safety', source: 'EVAL', metric: 'SafetyPass', comparison: 'GE', threshold: '1', severity: 'BLOCK' },
    ]
    expect(put).toHaveBeenLastCalledWith(recommended)
    await button(wrapper, 'Load 3-Layer Deep AI Gate Preset').trigger('click')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const deepRules = put.mock.lastCall![0]
    expect(deepRules.slice(0, 3)).toEqual(recommended)
    expect(deepRules.slice(3).map(({ source, metric, comparison, threshold, severity, delta_mode }) => [source, metric, comparison, threshold, severity, delta_mode])).toEqual([
      ['EVAL', 'SourceAttributionAccuracy', 'GE', '1', 'BLOCK', undefined],
      ['EVAL', 'Faithfulness', 'GE', '0.85', 'BLOCK', undefined],
      ['EVAL', 'AnswerRelevancy', 'GE', '0.85', 'BLOCK', undefined],
      ['EVAL', 'MultiTurnConsistency', 'GE', '0.85', 'BLOCK', undefined],
      ['BASELINE_DELTA', 'AnswerRelevancy', 'GE', '-0.05', 'BLOCK', 'RELATIVE'],
      ['BASELINE_DELTA', 'p95_latency_ms', 'LE', '0.30', 'BLOCK', 'RELATIVE'],
    ])
    expect(wrapper.findAll('#gate-metrics option').map(item => item.attributes('value'))).toEqual(expect.arrayContaining(requestedMetrics))
  })
})

const missingDecision: GateDecision = { verdict: 'ERROR', comparability: 'NO_BASELINE', error_classification: 'MISSING_REPORT', rule_results_json: [] }

async function runWith({ status = 'GATE_BLOCKED', evalStage = false, decision, evaluations = [], evalUnavailable = false }: {
  status?: string; evalStage?: boolean; decision?: GateDecision; evaluations?: unknown[]; evalUnavailable?: boolean;
}) {
  const fetcher = mockApi(url => {
    if (url.pathname.endsWith('/logs/stream')) return new Response(null, { status: 204 })
    if (url.pathname.endsWith('/eval-runs')) return evalUnavailable ? new Response(null, { status: 503 }) : page(evaluations)
    if (url.pathname.endsWith('/gate-decision')) return decision ? Response.json({ decision, waiver: null }) : new Response(null, { status: 404 })
    if (url.pathname.endsWith('/tests')) return Response.json({ summary: { passed: 10, failed: 0, skipped: 0, errors: 0, duration_ms: null } })
    return Response.json({ run: { id: 'run', project_id: 'project', status, branch: 'main', commit_sha: null, version_no: 1 },
      stages: evalStage ? [{ stage_key: 'eval', status: 'FAILED', started_at: null, finished_at: null }] : [] })
  })
  const wrapper = mount(RunDetail, { props: { runId: 'run' }, global: options() })
  wrappers.push(wrapper)
  await flushPromises()
  expect(fetcher.mock.calls.some(([path]) => path.startsWith('/api/v1/eval-runs?pipeline_run_id=run'))).toBe(true)
  return wrapper
}

describe('Missing evaluation reports', () => {
  it.each([
    { decision: missingDecision },
    { evaluations: [{ id: 'missing-eval', status: 'ERROR', failure_reason: 'MISSING_REPORT' }] },
    { evalStage: true },
  ])('shows release-blocking evaluation status for %j even when unit tests pass', async fixture => {
    const wrapper = await runWith(fixture)
    const evaluation = wrapper.get('[data-testid="ai-evaluation"]')
    expect(evaluation.get('.el-tag--danger').text()).toBe('Not Evaluated')
    expect(evaluation.get('.el-alert--error').text()).toContain('Not Evaluated · Release Blocked')
    expect(evaluation.text()).toContain('even if traditional unit tests passed')
    expect(wrapper.get('.stats').text()).toContain('Passed10')
    locale.value = 'zh-CN'
    await nextTick()
    expect(evaluation.get('h2').text()).toBe('AI 评估报告')
    expect(evaluation.get('.el-tag--danger').text()).toBe('未评估')
    expect(evaluation.get('.el-alert--error').text()).toContain('未评估 · 发布已阻断')
  })

  it.each([
    { status: 'RUNNING', evalStage: true },
    { status: 'SUCCEEDED' },
    { evalStage: true, evalUnavailable: true },
    { evalStage: true, evaluations: [{ id: 'complete', status: 'COMPLETED', failure_reason: null }] },
  ])('avoids declaring a missing report for %j', async fixture => {
    const wrapper = await runWith(fixture)
    expect(wrapper.get('[data-testid="ai-evaluation"]').text()).not.toContain('Not Evaluated')
  })

  it('distinguishes a missing eval rule from missing test evidence and disables the waiver', async () => {
    const rule = { id: 'evidence', observed: null, threshold: '1', outcome: 'ERROR', reason: 'MISSING_REPORT' }
    const decision = { ...missingDecision, eval_run_id: 'linked' }
    const wrapper = mount(GateDecisionCard, { props: { runId: 'run', evidence: { decision, waiver: null } }, global: options() })
    wrappers.push(wrapper)
    expect(wrapper.text()).not.toContain('Not Evaluated')
    for (const source of ['TEST', 'EVAL', 'BASELINE_DELTA'] as const) {
      await wrapper.setProps({ evidence: { decision: { ...decision, rule_results_json: [{ ...rule, source }] }, waiver: null } })
      expect(wrapper.text().includes('Not Evaluated')).toBe(source !== 'TEST')
      expect(wrapper.get('[data-verdict="ERROR"]').text()).toBe('ERROR')
      expect(wrapper.get<HTMLButtonElement>('[data-testid="approve-waiver"]').element.disabled).toBe(true)
    }
  })
})

async function compareWith(changes: Partial<EvalComparison>) {
  const statuses = [
    ['new-fail', 'PASS', 'FAIL'], ['new-error', 'PASS', 'ERROR'], ['skipped', 'PASS', 'SKIPPED'],
    ['fixed', 'ERROR', 'PASS'], ['previously-skipped', 'SKIPPED', 'PASS'], ['unchanged', 'FAIL', 'FAIL'],
  ]
  const fetcher = mockApi(url => {
    if (url.pathname.endsWith('/compare')) return Response.json({ base_run_id: 'base', target_run_id: 'target', comparability: 'DIRECT', reason: null, metrics: [], ...changes })
    if (url.pathname.endsWith('/cases')) return page(statuses.map(row => ({ case_key: row[0], result: { status: row[url.pathname.includes('/base/') ? 1 : 2] } })))
    if (url.pathname.endsWith('/eval-runs')) return page(['base', 'target'].map(id => ({ id, evaluator_type: 'eval' })))
    return page([{ id: 'project', name: 'Project' }])
  })
  const wrapper = mount(Comparison, { global: options() })
  wrappers.push(wrapper)
  await flushPromises()
  await choose(wrapper, 'Project', 'project')
  await flushPromises()
  await choose(wrapper, 'Base Eval Run', 'base')
  await choose(wrapper, 'Target Eval Run', 'target')
  await flushPromises()
  return { wrapper, fetcher }
}

describe('Comparison case changes', () => {
  it('uses authoritative backend changes without requesting cases, including an empty failure list', async () => {
    const { wrapper, fetcher } = await compareWith({ comparability: 'LIMITED', newly_failed_cases: [], fixed_cases: ['server-fixed'] })
    expect(wrapper.text()).toContain('Newly Failed CasesNone')
    expect(wrapper.findAll('li').map(item => item.text())).toEqual(['server-fixed'])
    expect(fetcher.mock.calls.some(([path]) => path.includes('/cases?'))).toBe(false)
  })

  it('falls back for omitted arrays without treating SKIPPED as a failure or fix', async () => {
    const { wrapper } = await compareWith({})
    expect(wrapper.findAll('li').map(item => item.text())).toEqual(['new-fail', 'new-error', 'fixed'])
  })

  it('falls back only for the omitted list when the other list is present', async () => {
    const { wrapper } = await compareWith({ newly_failed_cases: ['server-failure'] })
    expect(wrapper.findAll('li').map(item => item.text())).toEqual(['server-failure', 'fixed'])
  })
})

it('translates evaluation modes, delta modes, protocols and vendor names in both locales', () => {
  const keys = ['Evaluation Mode', 'Live Target + Judge LLM Deep Eval', 'RELATIVE', 'anthropic_messages', 'qwen']
  expect(keys.map(t)).toEqual(['Evaluation Mode', 'Live Target + Judge LLM Deep Eval', 'Relative Ratio (e.g. -0.05 = -5%)', 'Anthropic Messages', 'Alibaba Qwen (DashScope)'])
  locale.value = 'zh-CN'
  expect(keys.map(t)).toEqual(['评估模式', '真实大模型 + 裁判深度评测', '相对比例 (如 -0.05 = 跌5%)', 'Anthropic Messages 接口', '阿里通义千问（百炼 DashScope）'])
})
