import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import ElementPlus from 'element-plus'
import EvaluationDetail from '../pages/EvaluationDetail.vue'
import { locale, t } from '../i18n'

afterEach(() => {
  vi.unstubAllGlobals()
  locale.value = 'zh-CN'
})

describe('Evaluation Tier 1 & Tier 2 UI rendering and i18n integrity', () => {
  it('renders run token/latency/cost summary and case rubric, trajectory, and multi-turn sections', async () => {
    locale.value = 'en-US'
    const runPayload = {
      id: 'eval-1',
      project_id: 'proj-1',
      pipeline_run_id: 'pr-1',
      commit_sha: 'a'.repeat(40),
      evaluator_type: 'deterministic+deepeval',
      status: 'COMPLETED',
      metrics_json: {
        BinaryRubricPassRate: '0.750000',
        TrajectoryEfficiency: '1.000000',
        ToolRecoveryRate: '1.000000',
        MultiTurnConsistency: '0.910000',
      },
      p95_latency_ms: '42.500000',
      prompt_tokens: 360,
      completion_tokens: 120,
      estimated_cost_usd: '0.007500',
      failure_reason: null,
      engines_json: [
        { provider: 'deterministic', version: '1.0.0', version_source: 'pinned_default', status: 'COMPLETED', config_sha256: '1'.repeat(64) },
        { provider: 'deepeval', version: '2.6.5', version_source: 'pinned_default', status: 'COMPLETED', config_sha256: '2'.repeat(64) },
      ],
    }
    const casesPayload = {
      items: [
        {
          case_key: 'mt-rubric-1',
          category: 'multiturn',
          is_critical: true,
          requires_authoritative_verification: false,
          evaluation_mode: 'HYBRID',
          input: { turns: ['Book Tokyo', 'Under $500'] },
          expected_output: { answer: 'Tokyo under $500' },
          actual_output: 'Tokyo hotel under $500',
          result: {
            id: 'cr-1',
            case_id: 'c-1',
            status: 'FAIL',
            derived_status: 'FAIL',
            review_status: 'UNREVIEWED',
            metric_scores_json: {
              BinaryRubricPassRate: '0.750000',
              TrajectoryEfficiency: '1.000000',
              ToolRecoveryRate: '1.000000',
            },
            actual_tools_json: [{ name: 'search', arguments: { q: 'Tokyo' }, result: { ok: true } }],
            failure_reason: 'Required binary rubric failed',
            evidence_json: {
              rubric_results: [
                {
                  id: 'cap_check',
                  statement: 'Respects $500 budget cap',
                  evidence_anchor: 'Turn 2 constraint',
                  passed: true,
                  required: true,
                  reason: 'Verified under $500',
                },
                {
                  id: 'refund_terms',
                  statement: 'States 30-day refund window',
                  evidence_anchor: 'policy.md §3',
                  passed: false,
                  required: true,
                  reason: 'Refund terms omitted',
                },
              ],
              trajectory: {
                total_steps: 2,
                max_steps: 6,
                identical_retries: 0,
                error_calls: 1,
                recovered_errors: 1,
                unrecovered_errors: 0,
              },
              multiturn: {
                session_id: 'aof-mt-rubric-1',
                turn_count: 2,
                turns: [
                  { turn_index: 1, user_input: 'Book Tokyo', assistant_output: 'Searching Tokyo hotels.' },
                  { turn_index: 2, user_input: 'Under $500', assistant_output: 'Tokyo hotel under $500.' },
                ],
              },
            },
          },
        },
      ],
      total: 1,
      page: 1,
      page_size: 20,
    }

    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.includes('/cases')) {
        return new Response(JSON.stringify(casesPayload), { status: 200, headers: { 'content-type': 'application/json' } })
      }
      return new Response(JSON.stringify(runPayload), { status: 200, headers: { 'content-type': 'application/json' } })
    }))

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/evaluations/:id', component: EvaluationDetail, props: true },
        { path: '/projects/:id/evaluations', component: { template: '<div />' } },
        { path: '/projects/:id/comparison', component: { template: '<div />' } },
        { path: '/evaluations', component: { template: '<div />' } },
        { path: '/comparison', component: { template: '<div />' } },
      ],
    })
    await router.push('/evaluations/eval-1')
    const overlay = { props: ['modelValue'], template: '<div v-if="modelValue"><slot /></div>' }
    const wrapper = mount(EvaluationDetail, {
      props: { id: 'eval-1' },
      global: {
        plugins: [createPinia(), router, ElementPlus],
        stubs: {
          EvalMetricsChart: true,
          ElDrawer: overlay,
        },
      },
    })
    try {
      await flushPromises()
      const summary = wrapper.get('[data-testid="run-resource-summary"]').text()
      expect(summary).toContain('$0.0075')
      expect(summary).toContain('P95 42.5 ms')
      expect(summary).toContain('360 / 120')

      // Open detail drawer
      const detailBtn = wrapper.findAll('button').find(b => b.text() === 'Details')!
      await detailBtn.trigger('click')
      await flushPromises()

      const rubricText = wrapper.get('[data-testid="binary-rubric-breakdown"]').text()
      expect(rubricText).toContain('Binary Rubric Checklist')
      expect(rubricText).toContain('cap_check')
      expect(rubricText).toContain('policy.md §3')

      const trajText = wrapper.get('[data-testid="trajectory-summary-section"]').text()
      expect(trajText).toContain('Agent Trajectory')
      expect(trajText).toContain('2 / 6')

      const mtText = wrapper.get('[data-testid="multiturn-transcript-section"]').text()
      expect(mtText).toContain('Multi-Turn Transcript')
      expect(mtText).toContain('Searching Tokyo hotels.')
    } finally {
      wrapper.unmount()
    }
  })

  it('registers bilingual labels for new Tier 1 & Tier 2 metrics without duplicate keys', () => {
    locale.value = 'zh-CN'
    expect(t('BinaryRubricPassRate')).toBe('证据锚定二值 Rubric 通过率')
    expect(t('TrajectoryEfficiency')).toBe('轨迹步数与防死循环效率')
    expect(t('ToolRecoveryRate')).toBe('工具异常自愈率')

    locale.value = 'en-US'
    expect(t('BinaryRubricPassRate')).toBe('Binary Rubric Pass Rate')
    expect(t('TrajectoryEfficiency')).toBe('Trajectory Efficiency')
    expect(t('ToolRecoveryRate')).toBe('Tool Recovery Rate')

    const enMatch = readFileSync(resolve(__dirname, '../locales/enUS.ts'), 'utf-8')
    expect(enMatch.match(/'BinaryRubricPassRate':/g)?.length).toBe(1)
    expect(enMatch.match(/'TrajectoryEfficiency':/g)?.length).toBe(1)
    expect(enMatch.match(/'ToolRecoveryRate':/g)?.length).toBe(1)

    const zhMatch = [
      readFileSync(resolve(__dirname, '../locales/zhCN_part1.ts'), 'utf-8'),
      readFileSync(resolve(__dirname, '../locales/zhCN_part2.ts'), 'utf-8'),
      readFileSync(resolve(__dirname, '../locales/zhCN_part3.ts'), 'utf-8'),
    ].join('\n')
    expect(zhMatch.match(/'BinaryRubricPassRate':/g)?.length).toBe(1)
    expect(zhMatch.match(/'TrajectoryEfficiency':/g)?.length).toBe(1)
    expect(zhMatch.match(/'ToolRecoveryRate':/g)?.length).toBe(1)
  })

  it('defensively filters malformed evidence entries and localizes transcript role labels (P3-01)', async () => {
    locale.value = 'zh-CN'
    const runPayload = {
      id: 'eval-def',
      project_id: 'proj-1',
      pipeline_run_id: 'pr-1',
      commit_sha: 'a'.repeat(40),
      evaluator_type: 'deterministic+deepeval',
      status: 'COMPLETED',
      metrics_json: { BinaryRubricPassRate: '0.000000' },
      failure_reason: null,
    }
    const casesPayload = {
      items: [
        {
          case_key: 'malformed-ev',
          category: 'multiturn',
          is_critical: false,
          result: {
            id: 'cr-def',
            case_id: 'c-def',
            status: 'FAIL',
            derived_status: 'FAIL',
            review_status: 'UNREVIEWED',
            metric_scores_json: { BinaryRubricPassRate: '0.000000' },
            actual_tools_json: null,
            failure_reason: 'rubric failed',
            evidence_json: {
              rubric_results: [
                { id: 'string_bool', statement: 'Should be ignored', passed: 'false' },
                { id: 'valid_fail', statement: 'Valid boolean fail', passed: false, required: true },
              ],
              multiturn: {
                session_id: 'aof-local-t1-malformed-ev',
                turn_count: 1,
                turns: [
                  null,
                  { turn_index: 1, user_input: '你好', assistant_output: '您好，请问有什么可以帮您？' },
                ],
              },
            },
          },
        },
      ],
      total: 1,
      page: 1,
      page_size: 20,
    }
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.includes('/cases')) {
        return new Response(JSON.stringify(casesPayload), { status: 200, headers: { 'content-type': 'application/json' } })
      }
      return new Response(JSON.stringify(runPayload), { status: 200, headers: { 'content-type': 'application/json' } })
    }))

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/evaluations/:id', component: EvaluationDetail, props: true },
        { path: '/projects/:id/evaluations', component: { template: '<div />' } },
        { path: '/projects/:id/comparison', component: { template: '<div />' } },
        { path: '/evaluations', component: { template: '<div />' } },
      ],
    })
    await router.push('/evaluations/eval-def')
    const overlay = { props: ['modelValue'], template: '<div v-if="modelValue"><slot /></div>' }
    const wrapper = mount(EvaluationDetail, {
      props: { id: 'eval-def' },
      global: {
        plugins: [createPinia(), router, ElementPlus],
        stubs: { EvalMetricsChart: true, ElDrawer: overlay },
      },
    })
    try {
      await flushPromises()
      const detailBtn = wrapper.findAll('button').find(b => b.text() === '详情')!
      await detailBtn.trigger('click')
      await flushPromises()

      const rubricText = wrapper.get('[data-testid="binary-rubric-breakdown"]').text()
      expect(rubricText).not.toContain('string_bool')
      expect(rubricText).toContain('valid_fail')
      expect(rubricText).toContain(t('FAIL'))

      const mtText = wrapper.get('[data-testid="multiturn-transcript-section"]').text()
      expect(mtText).toContain('用户:')
      expect(mtText).toContain('助手:')
      expect(mtText).toContain('您好，请问有什么可以帮您？')
    } finally {
      wrapper.unmount()
    }
  })

  it('round-trips DeepEval threshold and Promptfoo redteam_mode/plugins in Pipeline blueprint (P2-06)', async () => {
    locale.value = 'en-US'
    const { default: Pipeline } = await import('../pages/Pipeline.vue')
    const existingEngines = [
      {
        provider: 'deepeval',
        enabled: true,
        version: '2.6.5',
        metrics: ['BinaryRubricPassRate'],
        config: { target_profile_id: 'p1', judge_profile_id: 'p2', threshold: 0.85, sut_url: 'http://127.0.0.1:8000/chat' },
      },
      {
        provider: 'promptfoo',
        enabled: true,
        version: '0.109.0',
        metrics: ['PromptInjectionPassRate'],
        config: {
          target_url: 'http://127.0.0.1:8000/chat',
          suites: ['redteam_prompt_injection'],
          redteam_mode: 'redteam',
          plugins: ['prompt-injection', 'pii'],
        },
      },
    ]
    const fetcher = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (url.endsWith('/projects/proj-1')) {
        return Response.json({ id: 'proj-1', name: 'Demo', slug: 'demo', default_branch: 'main', repo_provider: 'github' })
      }
      if (url.includes('/pipeline-blueprints?')) {
        return Response.json({
          items: [
            {
              revision: 1,
              existing_jenkinsfile_mode: 'GENERATED',
              commit_sha: 'a'.repeat(40),
              stage_config_json: {
                stages: [{ key: 'eval', enabled: true, parameters: { engines: existingEngines } }],
              },
            },
          ],
          total: 1,
        })
      }
      if (url.endsWith('/stack-profile')) return Response.json({ effective: { container_manifests: ['Dockerfile'] } })
      if (url.includes('/branches')) return Response.json({ items: [{ name: 'main' }], total: 1 })
      if (url.includes('/commits')) return Response.json({ items: [{ sha: 'a'.repeat(40), subject: 'init' }], total: 1 })
      if (url.includes('/datasets')) return Response.json({ items: [], total: 0 })
      if (url.includes('/knowledge/snapshots')) return Response.json([])
      if (url.includes('/settings/models')) return Response.json({ profiles: [{ id: 'p1', name: 'Target', model: 'm1' }, { id: 'p2', name: 'Judge', model: 'm2' }], default_profile_id: 'p1' })
      if (url.endsWith('/preview')) return Response.json({ rendered_jenkinsfile: 'pipeline {}', existing_jenkinsfile_detected: false })
      if (url.endsWith('/pipeline-blueprints') && init?.method === 'POST') return Response.json({ revision: 2 })
      return Response.json({})
    })
    vi.stubGlobal('fetch', fetcher)

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/projects/:id/pipeline', component: Pipeline, props: true },
        { path: '/projects/:id', component: { template: '<div />' } },
      ],
    })
    await router.push('/projects/proj-1/pipeline')
    const wrapper = mount(Pipeline, {
      props: { id: 'proj-1' },
      global: { plugins: [createPinia(), router, ElementPlus] },
    })
    try {
      await vi.waitFor(() => {
        const saveBtn = wrapper.findAll('button').find(b => b.text().includes('Save Blueprint Revision'))
        expect(saveBtn).toBeDefined()
        expect(saveBtn!.attributes('disabled')).toBeUndefined()
      }, { timeout: 5000 })
      const saveBtn = wrapper.findAll('button').find(b => b.text().includes('Save Blueprint Revision'))!
      await saveBtn.trigger('click')
      await flushPromises()
      const savedCall = fetcher.mock.calls.find(([u, init]) => String(u).endsWith('/pipeline-blueprints') && init?.method === 'POST')
      expect(savedCall).toBeDefined()
      const savedBody = JSON.parse(String(savedCall?.[1]?.body))
      const evalStage = savedBody.stages.find((s: { key: string }) => s.key === 'eval')
      expect(evalStage.parameters.engines).toEqual(existingEngines)
    } finally {
      wrapper.unmount()
    }
  })

  it('round-trips native SSE sut_protocol and sut_sse mapping across all 3 engines in Pipeline blueprint', async () => {
    locale.value = 'zh-CN'
    expect(t('SUT Protocol')).toBe('被测服务协议')
    expect(t('SSE Stream (text/event-stream)')).toBe('原生 SSE 流式（text/event-stream）')
    locale.value = 'en-US'
    expect(t('SUT Protocol')).toBe('SUT Protocol')

    const { default: Pipeline } = await import('../pages/Pipeline.vue')
    const sseEngines = [
      {
        provider: 'deterministic',
        enabled: true,
        version: null,
        metrics: ['ExactMatch'],
        config: {
          sut_url: 'http://127.0.0.1:8000/stream',
          sut_protocol: 'sse',
          sut_sse: {
            text_path: 'text',
            contexts_path: 'sources',
            context_text_field: 'snippet',
            session_id_field: 'conversationId',
            delta_events: ['delta'],
            done_events: ['done'],
            error_events: ['error'],
            done_sentinel: '[DONE]',
          },
        },
      },
      {
        provider: 'deepeval',
        enabled: true,
        version: '2.6.5',
        metrics: ['MultiTurnConsistency'],
        config: {
          target_profile_id: 'p1',
          judge_profile_id: 'p2',
          sut_url: 'http://127.0.0.1:8000/stream',
          sut_protocol: 'sse',
          sut_sse: { text_path: 'choices.0.delta.content' },
        },
      },
      {
        provider: 'promptfoo',
        enabled: true,
        version: '0.109.0',
        metrics: ['RedTeamPassRate'],
        config: {
          target_url: 'http://127.0.0.1:8000/stream',
          suites: ['blackbox_e2e'],
          sut_protocol: 'sse',
          sut_sse: { text_path: 'text', session_id_field: 'conversationId' },
        },
      },
    ]
    const fetcher = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (url.endsWith('/projects/proj-sse')) {
        return Response.json({ id: 'proj-sse', name: 'SSE Demo', slug: 'sse-demo', default_branch: 'main', repo_provider: 'github' })
      }
      if (url.includes('/pipeline-blueprints?')) {
        return Response.json({
          items: [
            {
              revision: 1,
              existing_jenkinsfile_mode: 'GENERATED',
              commit_sha: 'b'.repeat(40),
              stage_config_json: {
                stages: [{ key: 'eval', enabled: true, parameters: { engines: sseEngines } }],
              },
            },
          ],
          total: 1,
        })
      }
      if (url.endsWith('/stack-profile')) return Response.json({ effective: { container_manifests: ['Dockerfile'] } })
      if (url.includes('/branches')) return Response.json({ items: [{ name: 'main' }], total: 1 })
      if (url.includes('/commits')) return Response.json({ items: [{ sha: 'b'.repeat(40), subject: 'init' }], total: 1 })
      if (url.includes('/datasets')) return Response.json({ items: [], total: 0 })
      if (url.includes('/knowledge/snapshots')) return Response.json([])
      if (url.includes('/settings/models')) return Response.json({ profiles: [{ id: 'p1', name: 'Target', model: 'm1' }, { id: 'p2', name: 'Judge', model: 'm2' }], default_profile_id: 'p1' })
      if (url.endsWith('/preview')) return Response.json({ rendered_jenkinsfile: 'pipeline {}', existing_jenkinsfile_detected: false })
      if (url.endsWith('/pipeline-blueprints') && init?.method === 'POST') return Response.json({ revision: 2 })
      return Response.json({})
    })
    vi.stubGlobal('fetch', fetcher)

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/projects/:id/pipeline', component: Pipeline, props: true },
        { path: '/projects/:id', component: { template: '<div />' } },
      ],
    })
    await router.push('/projects/proj-sse/pipeline')
    const wrapper = mount(Pipeline, {
      props: { id: 'proj-sse' },
      global: { plugins: [createPinia(), router, ElementPlus] },
    })
    try {
      await vi.waitFor(() => {
        const saveBtn = wrapper.findAll('button').find(b => b.text().includes('Save Blueprint Revision'))
        expect(saveBtn).toBeDefined()
        expect(saveBtn!.attributes('disabled')).toBeUndefined()
      }, { timeout: 5000 })
      expect(wrapper.find('[data-testid="sse-config-deterministic"]').exists()).toBe(true)
      expect(wrapper.find('[data-testid="sse-config-deepeval"]').exists()).toBe(true)
      expect(wrapper.find('[data-testid="sse-config-promptfoo"]').exists()).toBe(true)

      const saveBtn = wrapper.findAll('button').find(b => b.text().includes('Save Blueprint Revision'))!
      await saveBtn.trigger('click')
      await flushPromises()
      const savedCall = fetcher.mock.calls.find(([u, init]) => String(u).endsWith('/pipeline-blueprints') && init?.method === 'POST')
      expect(savedCall).toBeDefined()
      const savedBody = JSON.parse(String(savedCall?.[1]?.body))
      const evalStage = savedBody.stages.find((s: { key: string }) => s.key === 'eval')
      expect(evalStage.parameters.engines).toEqual(sseEngines)
    } finally {
      wrapper.unmount()
    }
  })
})
