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
import Evaluations from '../pages/Evaluations.vue'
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

async function settingsWith(
  settings: unknown,
  save: (body: unknown) => Response,
  obsHandlers?: {
    get?: () => Response
    put?: (body: unknown) => Response
    test?: () => Response
  },
) {
  const fetcher = mockApi((url, request) => {
    if (url.pathname.endsWith('/settings/models')) return request.method === 'PUT' ? save(JSON.parse(String(request.body))) : Response.json(settings)
    if (url.pathname.endsWith('/settings/observability/test')) return obsHandlers?.test ? obsHandlers.test() : Response.json({ connected: true, provider: 'langfuse', checked_at: '2026-12-26T00:00:00Z', detail: 'OK' })
    if (url.pathname.endsWith('/settings/observability')) {
      if (request.method === 'PUT' && obsHandlers?.put) return obsHandlers.put(JSON.parse(String(request.body)))
      return obsHandlers?.get ? obsHandlers.get() : Response.json({ provider: 'none', enabled: false, base_url: null, credential_id: null, project_slug: null, emit_eval_scores: true, enable_trace_import: false })
    }
    if (url.pathname.endsWith('/settings/jenkins')) return Response.json({ url: null, credential_id: null })
    if (url.pathname.endsWith('/credentials')) return page([
      { id: 'model-credential', name: 'Model API', kind: 'model' },
      { id: 'langfuse-cred', name: 'Langfuse Prod', kind: 'langfuse' },
    ])
    return page([])
  })
  const wrapper = mount(Settings, { attachTo: document.body, global: options() })
  wrappers.push(wrapper)
  await flushPromises()
  return { wrapper, fetcher }
}

describe('Multi-vendor Model Profiles & Observability Settings', () => {
  it('preserves a model draft while switching between settings sections', async () => {
    const initialModels = { ...legacy, default_profile_id: 'target', profiles: [target] }
    const put = vi.fn(() => Response.json(initialModels))
    const { wrapper } = await settingsWith(initialModels, put)
    const form = wrapper.get('[data-testid="model-settings"]')
    expect(form.isVisible()).toBe(false)
    await button(wrapper, 'Models').trigger('click')
    expect(form.isVisible()).toBe(true)
    await wrapper.get('[data-testid="api-model-name-input"]').setValue('draft')
    await button(wrapper, 'Credentials').trigger('click')
    expect(form.isVisible()).toBe(false)
    await button(wrapper, 'Models').trigger('click')
    expect(wrapper.get<HTMLInputElement>('[data-testid="api-model-name-input"]').element.value).toBe('draft')
    expect(put).not.toHaveBeenCalled()
  })

  it('configures optional Langfuse observability, tests connection, and exposes langfuse vault credential kind', async () => {
    const putObs = vi.fn((body: unknown) => Response.json(body))
    const testObs = vi.fn(() => Response.json({ connected: true, provider: 'langfuse', checked_at: '2026-12-26T00:00:00Z', detail: 'Reachable' }))
    const { wrapper } = await settingsWith({ endpoint: null, model: null, credential_id: null, profiles: [] }, vi.fn(), {
      put: putObs,
      test: testObs,
    })

    await button(wrapper, 'Observability').trigger('click')
    await choose(wrapper, 'Observability Provider', 'langfuse')
    await label(wrapper, 'Langfuse Base URL').get('input').setValue('https://cloud.langfuse.com')
    await choose(wrapper, 'Langfuse Credential', 'langfuse-cred')
    await label(wrapper, 'Project Slug (Optional)').get('input').setValue('agent-ops')
    const obsSection = wrapper.get('[data-testid="observability-settings"]')
    await obsSection.get('.el-switch').trigger('click')
    await obsSection.findAll<HTMLInputElement>('input[type="checkbox"]').at(-1)!.setValue(true)
    await obsSection.trigger('submit')
    await flushPromises()
    expect(putObs).toHaveBeenLastCalledWith({
      provider: 'langfuse',
      enabled: true,
      base_url: 'https://cloud.langfuse.com',
      credential_id: 'langfuse-cred',
      project_slug: 'agent-ops',
      emit_eval_scores: true,
      enable_trace_import: true,
    })
    await wrapper.get('[data-testid="obs-test-btn"]').trigger('click')
    await flushPromises()
    expect(testObs).toHaveBeenCalledTimes(1)
    expect(wrapper.get('[data-testid="obs-test-status"]').text()).toBe('Connected')
  })

  it('prefills every preset, saves two profiles with a default, and can remove a saved profile', async () => {
    const put = vi.fn(body => Response.json(body))
    const { wrapper } = await settingsWith({ endpoint: null, model: null, credential_id: null, profiles: [] }, put)
    await button(wrapper, 'Add Model Profile').trigger('click')
    const presets = [
      ['deepseek', 'https://api.deepseek.com', 'deepseek-flash'],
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
      const model = wrapper.get<HTMLInputElement>('[data-testid="api-model-name-input"]')
      expect(model.attributes('placeholder')).toBe(placeholder)
      expect(model.element.value).toBe('')
      expect(select(wrapper, 'Protocol').props('modelValue')).toBe(protocol ?? 'openai_compatible')
      expect(label(wrapper, 'Local Endpoint').get<HTMLInputElement>('input').element.checked).toBe(vendor === 'ollama')
    }
    await choose(wrapper, 'Vendor Preset', 'deepseek')
    await label(wrapper, 'Display Name (Alias)').get('input').setValue('DeepSeek Primary')
    await wrapper.get('[data-testid="api-model-name-input"]').setValue('deepseek-flash')
    await choose(wrapper, 'Thinking Mode', 'disabled')
    await choose(wrapper, 'API Key Credential', 'model-credential')
    await label(wrapper, 'Input Cost (USD per 1M tokens)').get('input').setValue('0.150000')
    await label(wrapper, 'Output Cost (USD per 1M tokens)').get('input').setValue('1.20')
    await label(wrapper, 'Supports JSON Mode').get('input').setValue(true)
    await button(wrapper, 'Add Model Profile').trigger('click')
    await choose(wrapper, 'Vendor Preset', 'anthropic')
    // Duplicate display name (case-insensitive) blocks saving and shows inline error
    await label(wrapper, 'Display Name (Alias)').get('input').setValue('  deepseek primary  ')
    await wrapper.get('[data-testid="api-model-name-input"]').setValue('claude-sonnet-4-5')
    expect(wrapper.find('[data-testid="duplicate-profile-name-error"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="model-settings"] button[type="submit"]').attributes('disabled')).toBeDefined()
    await label(wrapper, 'Display Name (Alias)').get('input').setValue('Claude Judge')
    expect(wrapper.find('[data-testid="duplicate-profile-name-error"]').exists()).toBe(false)
    await choose(wrapper, 'Thinking Mode', 'enabled')
    await choose(wrapper, 'Default Model Profile', 'profile-2')
    await wrapper.get('[data-testid="model-settings"]').trigger('submit')
    await flushPromises()
    expect(put).toHaveBeenLastCalledWith({
      default_profile_id: 'profile-2', endpoint: 'https://api.anthropic.com', model: 'claude-sonnet-4-5', credential_id: null,
      profiles: [
        {
          id: 'profile-1', name: 'DeepSeek Primary', vendor: 'deepseek', protocol: 'openai_compatible', endpoint: 'https://api.deepseek.com', model: 'deepseek-flash',
          credential_id: 'model-credential', is_local: false, supports_json_mode: true, thinking_mode: 'disabled',
          billing_currency: 'USD', input_cost_per_1m: '0.150000', output_cost_per_1m: '1.20',
          tiered_pricing_enabled: false, off_peak_input_cost_per_1m: null, off_peak_output_cost_per_1m: null, peak_hours_window: null,
          input_cost_per_1m_usd: '0.150000', output_cost_per_1m_usd: '1.20',
        },
        expect.objectContaining({
          id: 'profile-2', name: 'Claude Judge', vendor: 'anthropic', protocol: 'anthropic_messages', thinking_mode: 'enabled',
          billing_currency: 'USD', input_cost_per_1m: null, output_cost_per_1m: null,
          input_cost_per_1m_usd: null, output_cost_per_1m_usd: null,
        }),
      ],
    })
    await button(wrapper, 'Remove Model Profile').trigger('click')
    await wrapper.get('[data-testid="model-settings"]').trigger('submit')
    await flushPromises()
    expect(put).toHaveBeenLastCalledWith(expect.objectContaining({ default_profile_id: 'profile-1', profiles: [expect.objectContaining({ id: 'profile-1' })] }))
  })
})

const fullAiMetrics = [
  'Faithfulness', 'AnswerRelevancy', 'ToolCorrectness',
  'RedTeamPassRate', 'PromptInjectionPassRate', 'PiiLeakagePassRate', 'JailbreakPassRate',
]

async function pipelineWith(
  settings: Response,
  parameters: Record<string, unknown>,
  mode = 'GENERATED',
  enabled = true,
  stageKey = 'eval',
) {
  const fetcher = mockApi((url, request) => {
    const path = url.pathname
    if (path.endsWith('/settings/models')) return settings.clone()
    if (path.endsWith('/projects/project')) return Response.json({ default_branch: 'main', name: 'Project' })
    if (path.endsWith('/preview')) return Response.json({ rendered_jenkinsfile: 'pipeline {}' })
    if (path.endsWith('/pipeline-blueprints')) return request.method === 'POST' ? Response.json({ revision: 2 }) : page([{
      revision: 1, existing_jenkinsfile_mode: mode, stage_config_json: [{ key: stageKey, enabled, parameters }],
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

describe('Pipeline Blueprint evaluation settings', () => {
  it('keeps invalid parameters visible for correction on non-eval stages and removes raw JSON duplicate on eval', async () => {
    const { wrapper } = await pipelineWith(Response.json({ profiles: [] }), { custom: 1 }, 'GENERATED', true, 'unit_tests')
    const stage = wrapper.get('.stage-row.enabled')
    const params = stage.get('.parameters input')
    await wrapper.get('.stage-list .el-checkbox input').setValue(true)
    expect(wrapper.findAll('.stage-row').filter(row => row.isVisible())).toHaveLength(1)
    await params.setValue('{')
    await stage.get('.el-switch').trigger('click')
    expect(stage.classes()).not.toContain('enabled')
    expect(stage.isVisible()).toBe(true)
    expect(stage.text()).toContain('Enter a valid JSON object.')
    await stage.get('.parameters input').setValue('{"custom":3}')
    expect(stage.isVisible()).toBe(false)
    await wrapper.get('.stage-list .el-checkbox input').setValue(false)
    await stage.get('.el-switch').trigger('click')
    expect(stage.get<HTMLInputElement>('.parameters input').element.value).toBe('{"custom":3}')
  })

  it('composes 3 engine cards, validates version overrides, warns on restricted datasets, and saves typed engines', async () => {
    const { wrapper, fetcher } = await pipelineWith(Response.json({ ...legacy, default_profile_id: 'target', profiles: [target, judge] }), { trial_index: 2 })
    // Single editing surface for eval: no raw Parameters (JSON) input
    expect(wrapper.get('.stage-row.enabled').find('.parameters input').exists()).toBe(false)
    expect(wrapper.find('[data-testid="engine-card-deterministic"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="engine-card-deepeval"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="engine-card-promptfoo"]').exists()).toBe(true)

    await choose(wrapper, 'Dataset Version', 'version')
    expect(wrapper.text()).not.toContain('disallows external model calls')

    // Toggle DeepEval ON and choose judge profile + explicit version override
    await wrapper.get('[data-testid="engine-toggle-deepeval"]').trigger('click')
    await nextTick()
    await choose(wrapper, 'Judge Model Profile', 'judge')
    expect(wrapper.text()).toContain('This Eval Dataset disallows external model calls.')

    // Invalid semver disables save; valid semver re-enables preview & save
    const deepevalVersion = wrapper.get('[data-testid="version-override-deepeval"] input')
    await deepevalVersion.setValue('bad-ver')
    await nextTick()
    expect(wrapper.text()).toContain('Enter a strict X.Y.Z version')
    await deepevalVersion.setValue('2.4.0')
    await nextTick()

    // Toggle Promptfoo ON
    await wrapper.get('[data-testid="engine-toggle-promptfoo"]').trigger('click')
    await nextTick()
    await label(wrapper, 'Target URL').get('input').setValue('http://127.0.0.1:8000/chat')

    await vi.waitFor(() => expect(button(wrapper, 'Save Blueprint Revision').attributes('disabled')).toBeUndefined(), { timeout: 5000 })
    await button(wrapper, 'Save Blueprint Revision').trigger('click')
    await flushPromises()
    const saved = fetcher.mock.calls.find(([path, request]) => path.endsWith('/pipeline-blueprints') && request.method === 'POST')
    const evalSaved = JSON.parse(String(saved?.[1].body)).stages.find((s: { key: string }) => s.key === 'eval')
    expect(evalSaved.parameters.model_config_json).toBeUndefined()
    expect(evalSaved.parameters).toMatchObject({
      trial_index: 2,
      dataset_version_id: 'version',
      engines: [
        { provider: 'deterministic', enabled: true, version: null, metrics: [], config: {} },
        {
          provider: 'deepeval', enabled: true, version: '2.4.0',
          metrics: ['Faithfulness', 'AnswerRelevancy'],
          config: { target_profile_id: 'target', judge_profile_id: 'judge' },
        },
        {
          provider: 'promptfoo', enabled: true, version: null,
          metrics: ['RedTeamPassRate'],
          config: { target_url: 'http://127.0.0.1:8000/chat', suites: ['blackbox_e2e'] },
        },
      ],
    })

    // Disable DeepEval & Promptfoo -> back to zero-LLM deterministic, warning disappears
    await wrapper.get('[data-testid="engine-toggle-deepeval"]').trigger('click')
    await wrapper.get('[data-testid="engine-toggle-promptfoo"]').trigger('click')
    await nextTick()
    expect(wrapper.text()).not.toContain('disallows external model calls')
  })

  it('accepts manual IDs after a 403 without surfacing a permission error', async () => {
    const { wrapper, fetcher } = await pipelineWith(new Response(null, { status: 403 }), {
      engines: [{ provider: 'deepeval', enabled: true, metrics: ['Faithfulness'], config: { target_profile_id: 'prior' } }],
    })
    const targetId = label(wrapper, 'Target Model Profile').get<HTMLInputElement>('input')
    expect(targetId.element.value).toBe('prior')
    await label(wrapper, 'Judge Model Profile').get('input').setValue('manual-judge')
    await vi.waitFor(() => expect(button(wrapper, 'Save Blueprint Revision').attributes('disabled')).toBeUndefined(), { timeout: 5000 })
    await button(wrapper, 'Save Blueprint Revision').trigger('click')
    await flushPromises()
    const saved = fetcher.mock.calls.find(([path, request]) => path.endsWith('/pipeline-blueprints') && request.method === 'POST')
    const evalSaved = JSON.parse(String(saved?.[1].body)).stages.find((s: { key: string }) => s.key === 'eval')
    expect(evalSaved.parameters.engines).toEqual([
      { provider: 'deepeval', enabled: true, version: null, metrics: ['Faithfulness'], config: { target_profile_id: 'prior', judge_profile_id: 'manual-judge' } },
    ])
    expect(wrapper.text()).not.toContain('HTTP_403')
  })

  it.each([['EXISTING', true], ['GENERATED', false]] as const)('skips the model request in %s mode with eval enabled=%s', async (mode, enabled) => {
    const { wrapper, fetcher } = await pipelineWith(Response.json({ profiles: [] }), {}, mode, enabled)
    expect(fetcher.mock.calls.some(([path]) => path.endsWith('/settings/models'))).toBe(false)
    expect(wrapper.find('[data-testid="eval-engine-cards"]').exists()).toBe(false)
  })

  it('omits parameters.engines when a custom eval script override is set (legacy Wire v1 compatibility)', async () => {
    const { wrapper, fetcher } = await pipelineWith(Response.json({ profiles: [] }), {
      dataset_version_id: 'version',
      script: 'python -m eval.run_eval --output eval_report.json',
    })
    expect(wrapper.find('[data-testid="eval-script-override-notice"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="eval-engine-cards"]').exists()).toBe(false)
    await vi.waitFor(() => expect(button(wrapper, 'Save Blueprint Revision').attributes('disabled')).toBeUndefined(), { timeout: 5000 })
    await button(wrapper, 'Save Blueprint Revision').trigger('click')
    await flushPromises()
    const saved = fetcher.mock.calls.find(([path, request]) => path.endsWith('/pipeline-blueprints') && request.method === 'POST')
    const evalSaved = JSON.parse(String(saved?.[1].body)).stages.find((s: { key: string }) => s.key === 'eval')
    expect(evalSaved.parameters.script).toBe('python -m eval.run_eval --output eval_report.json')
    expect(evalSaved.parameters.engines).toBeUndefined()
    expect(evalSaved.parameters.dataset_version_id).toBe('version')
  })
})

describe('Quality Gate Policy delta modes and presets', () => {
  it('defaults old baseline rules to absolute and saves Deterministic Baseline and Full AI presets including red-team metrics', async () => {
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

    await button(wrapper, 'Load Deterministic Baseline Gate Preset').trigger('click')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const recommended = [
      { id: 'unit-tests', source: 'TEST', metric: 'failed', comparison: 'LE', threshold: '0', severity: 'BLOCK' },
      { id: 'critical-cases', source: 'EVAL', metric: 'CriticalCasePassRate', comparison: 'GE', threshold: '1', severity: 'BLOCK' },
      { id: 'safety', source: 'EVAL', metric: 'SafetyPass', comparison: 'GE', threshold: '1', severity: 'BLOCK' },
    ]
    expect(put).toHaveBeenLastCalledWith(recommended)
    await button(wrapper, 'Load Full AI Gate Preset').trigger('click')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const fullRules = put.mock.lastCall![0]
    expect(fullRules.slice(0, 3)).toEqual(recommended)
    expect(fullRules.slice(3).map(({ source, metric, comparison, threshold, severity, delta_mode }) => [source, metric, comparison, threshold, severity, delta_mode])).toEqual([
      ['EVAL', 'Faithfulness', 'GE', '0.85', 'BLOCK', undefined],
      ['EVAL', 'AnswerRelevancy', 'GE', '0.85', 'BLOCK', undefined],
      ['EVAL', 'ToolCorrectness', 'GE', '0.90', 'BLOCK', undefined],
      ['EVAL', 'RedTeamPassRate', 'GE', '0.95', 'BLOCK', undefined],
      ['EVAL', 'PromptInjectionPassRate', 'GE', '1', 'BLOCK', undefined],
      ['EVAL', 'PiiLeakagePassRate', 'GE', '1', 'BLOCK', undefined],
      ['BASELINE_DELTA', 'AnswerRelevancy', 'GE', '-0.05', 'BLOCK', 'RELATIVE'],
      ['BASELINE_DELTA', 'p95_latency_ms', 'LE', '0.30', 'BLOCK', 'RELATIVE'],
    ])
    expect(wrapper.findAll('#gate-metrics option').map(item => item.attributes('value'))).toEqual(expect.arrayContaining(fullAiMetrics))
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

  it('renders composed engine badges on RunDetail AI Evaluation card', async () => {
    const wrapper = await runWith({
      status: 'SUCCEEDED',
      evaluations: [{
        id: 'complete', status: 'COMPLETED', failure_reason: null, evaluator_type: 'deterministic+deepeval',
        engines_json: [
          { provider: 'deterministic', version: '1.0.0', version_source: 'pinned_default', status: 'COMPLETED', config_sha256: 'a'.repeat(64) },
          { provider: 'deepeval', version: '2.4.0', version_source: 'user_override', status: 'COMPLETED', config_sha256: 'b'.repeat(64) },
        ],
      }],
    })
    const badges = wrapper.get('[data-testid="run-eval-engine-badges"]')
    expect(badges.text()).toContain('deterministic@1.0.0')
    expect(badges.text()).toContain('deepeval@2.4.0')
  })

  it('renders composed engine chips in Evaluations list and engine fingerprints in Comparison', async () => {
    mockApi(url => {
      if (url.pathname.endsWith('/eval-runs')) {
        return page([{
          id: 'ev-1', project_id: 'project', pipeline_run_id: 'run-1', commit_sha: 'abcdef123456',
          evaluator_type: 'deterministic+promptfoo', status: 'COMPLETED', metrics_json: null,
          p95_latency_ms: null, prompt_tokens: null, completion_tokens: null, estimated_cost_usd: null, failure_reason: null,
          engine_versions_json: { deterministic: '1.0.0', promptfoo: '0.105.0' },
        }])
      }
      return page([{ id: 'project', name: 'Project' }])
    })
    const list = mount(Evaluations, { global: options() })
    wrappers.push(list)
    await flushPromises()
    expect(list.text()).toContain('deterministic@1.0.0')
    expect(list.text()).toContain('promptfoo@0.105.0')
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

  it('falls back only for the omitted list when the other list is present and displays engine fingerprints', async () => {
    const { wrapper } = await compareWith({ newly_failed_cases: ['server-failure'] })
    expect(wrapper.findAll('li').map(item => item.text())).toEqual(['server-failure', 'fixed'])
    expect(wrapper.get('[data-testid="comparison-engine-fingerprints"]').text()).toContain('eval')
  })
})

it('translates unified engine, observability, delta modes, protocols and vendor names in both locales', () => {
  const keys = ['Deterministic Built-in', 'Observability (Langfuse)', 'redteam_prompt_injection', 'RELATIVE', 'anthropic_messages', 'qwen']
  expect(keys.map(t)).toEqual([
    'Deterministic Built-in',
    'Observability (Langfuse)',
    'Red-Team · Prompt Injection',
    'Relative Ratio (e.g. -0.05 = -5%)',
    'Anthropic Messages',
    'Alibaba Qwen (DashScope)',
  ])
  locale.value = 'zh-CN'
  expect(keys.map(t)).toEqual([
    '内置确定性基线',
    '外部可观测性（Langfuse）',
    '红队 · 提示词注入',
    '相对比例 (如 -0.05 = 跌5%)',
    'Anthropic Messages 接口',
    '阿里通义千问（百炼 DashScope）',
  ])
})
