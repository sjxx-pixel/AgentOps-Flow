import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia } from 'pinia'
import { afterEach, expect, it, vi } from 'vitest'
import GateDecisionCard from '../components/GateDecisionCard.vue'
import { gateVerdicts, type GateEvidence } from '../contracts'
import { parseDatasetCases } from '../evaluation'
import EvaluationDetail from '../pages/EvaluationDetail.vue'

const mounted: VueWrapper[] = []
afterEach(() => {
  mounted.splice(0).forEach(wrapper => wrapper.unmount())
  vi.unstubAllGlobals()
})
const plugins = () => [createPinia(), ElementPlus]

it('parses JSON arrays and JSONL with blank lines, CRLF and a BOM', () => {
  const first = { case_key: 'one', input_json: { query: 'first' } }
  const second = { case_key: 'two', input_json: { query: 'second' } }
  const expected = [first, second]
  expect(parseDatasetCases(JSON.stringify(expected, null, 2))).toEqual(expected)
  expect(parseDatasetCases(JSON.stringify({ version_tag: 'v1', cases: expected }, null, 2))).toEqual(expected)
  expect(parseDatasetCases('\uFEFF' + JSON.stringify(first) + '\r\n\r\n' + JSON.stringify(second))).toEqual(expected)
  expect(parseDatasetCases('[]')).toEqual([])
  expect(() => parseDatasetCases('{"case_key":"one"}\n[1]')).toThrow()
})

it('renders every gate verdict and submits an idempotent waiver for FAIL', async () => {
  const fetcher = vi.fn(async () => Response.json({ actor_id: 'admin', reason: 'Approved', created_at: '2026-12-12T00:00:00Z' }, { status: 201 }))
  vi.stubGlobal('fetch', fetcher)
  const evidence: GateEvidence = { decision: { verdict: 'PASS', comparability: 'DIRECT', error_classification: null, rule_results_json: [] }, waiver: null }
  const wrapper = mount(GateDecisionCard, { props: { runId: 'run-1', evidence }, global: { plugins: plugins() } })
  mounted.push(wrapper)
  for (const verdict of gateVerdicts) {
    await wrapper.setProps({ evidence: { ...evidence, decision: { ...evidence.decision, verdict } } })
    expect(wrapper.get('[data-verdict]').text()).toBe(verdict)
    expect(wrapper.get('[data-testid="approve-waiver"]').attributes('disabled') !== undefined).toBe(!['FAIL', 'WARNING'].includes(verdict))
  }
  expect(wrapper.text()).toContain('ERROR requires corrected evidence in a new Pipeline Run')
  await wrapper.get('[data-testid="approve-waiver"]').trigger('click')
  expect(fetcher).not.toHaveBeenCalled()
  await wrapper.setProps({ evidence: { ...evidence, decision: { ...evidence.decision, verdict: 'FAIL' } } })
  await wrapper.get('[data-testid="approve-waiver"]').trigger('click')
  await wrapper.get('textarea').setValue('  Approved  ')
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(fetcher).toHaveBeenCalledWith('/api/v1/runs/run-1/gate-waiver', expect.objectContaining({ method: 'POST', body: '{"reason":"Approved"}' }))
  const options = (fetcher.mock.calls as unknown as [string, RequestInit][])[0][1]
  expect(new Headers(options.headers).get('Idempotency-Key')).toBeTruthy()
  expect(wrapper.emitted('waived')).toHaveLength(1)
})

it('promotes selected Case Result IDs with the chosen dataset, base and new tags', async () => {
  const page = (items: unknown[]) => Response.json({ items, total: items.length, page: 1, page_size: 20 })
  const requests: { url: string; options: RequestInit }[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: string, options: RequestInit) => {
    requests.push({ url, options })
    if (url.endsWith('/promote-failures')) return Response.json({ version_tag: 'regression-v2' }, { status: 201 })
    if (url.includes('/cases?')) return page([
      { case_key: 'failed-case', result: { id: 'result-1', case_id: 'case-1', status: 'FAIL', review_status: 'UNREVIEWED' } },
      { case_key: 'passed-case', result: { id: 'result-2', case_id: 'case-2', status: 'PASS', review_status: 'UNREVIEWED' } },
    ])
    if (url.includes('/versions?')) return page([{ id: 'ver-1', version_tag: 'regression-v1' }])
    if (url.includes('/datasets?')) return page([{ id: 'ds-1', name: 'Regression' }])
    return Response.json({ project_id: 'project-1', pipeline_run_id: 'pipeline-1', status: 'COMPLETED', metrics_json: null })
  }))
  const wrapper = mount(EvaluationDetail, { props: { id: 'eval-1' }, global: {
    plugins: plugins(), stubs: { RouterLink: true, EvalMetricsChart: true },
  } })
  mounted.push(wrapper)
  await flushPromises()
  expect(wrapper.findAll('input[type="checkbox"]')).toHaveLength(1)
  await wrapper.get('input[type="checkbox"]').setValue(true)
  await wrapper.findAll('button').find(button => button.text().startsWith('Promote Selected'))!.trigger('click')
  await flushPromises()
  const selects = wrapper.findAllComponents({ name: 'ElSelect' }).slice(-2)
  selects[0].vm.$emit('update:modelValue', 'ds-1')
  await flushPromises()
  selects[1].vm.$emit('update:modelValue', 'regression-v1')
  await wrapper.get('form input[maxlength="80"]').setValue(' regression-v2 ')
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  const request = requests.find(item => item.url.endsWith('/eval-runs/eval-1/promote-failures'))!
  expect(request.options.method).toBe('POST')
  expect(JSON.parse(String(request.options.body))).toEqual({
    case_result_ids: ['result-1'], dataset_id: 'ds-1', base_version_tag: 'regression-v1', version_tag: 'regression-v2',
  })
  expect(new Headers(request.options.headers).get('Idempotency-Key')).toBeTruthy()
})
