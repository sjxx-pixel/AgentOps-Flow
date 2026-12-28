import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElOption, ElSelect } from 'element-plus'
import { createPinia } from 'pinia'
import { effectScope, nextTick, ref } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import DiagnosticCard from '../components/DiagnosticCard.vue'
import ReleaseLineage from '../components/ReleaseLineage.vue'
import { useLatest } from '../evaluation'
import { locale } from '../i18n'
import Datasets from '../pages/Datasets.vue'
import Deployments from '../pages/Deployments.vue'
import Diagnostics from '../pages/Diagnostics.vue'
import Settings from '../pages/Settings.vue'
import WorkspaceRuns from '../pages/WorkspaceRuns.vue'

const overlay = { props: ['modelValue'], template: '<div v-if="modelValue"><slot /></div>' }
const project = { id: 'p1', name: 'Project One' }
const run = { id: 'run1', project_id: project.id, status: 'FAILED', branch: 'main', trigger_type: 'MANUAL', created_at: '2026-12-10T12:00:00Z' }
const page = (items: unknown[]) => Response.json({ items, total: items.length, page: 1, page_size: 100 })
let wrapper: VueWrapper
function options() {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }],
  })
  return { plugins: [router, createPinia(), ElementPlus], stubs: { ElDrawer: overlay, ElDialog: overlay } }
}

function mockApi(load: (path: string) => Response | Promise<Response>) {
  vi.stubGlobal('fetch', async (url: string) => {
    const path = new URL(url, 'http://localhost').pathname
    return path.endsWith('/projects') ? page([project]) : load(path)
  })
}

function button(label: string) {
  const result = wrapper.findAll<HTMLButtonElement>('button').find(item => item.text() === label)
  if (!result) throw new Error('Missing button ' + label)
  return result
}

beforeEach(() => { locale.value = 'en-US' })
afterEach(() => {
  wrapper?.unmount()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

it('retains same-project data only, ignoring superseded responses and keeping default clearing', async () => {
  const scope = effectScope()
  const projectId = ref('a'), refresh = ref(0)
  const source = () => [projectId.value, refresh.value] as const
  const pending: ((value: string) => void)[] = []
  const load = () => new Promise<string>(resolve => pending.push(resolve))
  const latest = scope.run(() => useLatest(source, load, {
    keepPrevious: (next, previous) => next[0] === previous?.[0],
  }))!
  let resolveDefault!: (value: string) => void
  const ordinary = scope.run(() => useLatest(source, () => new Promise<string>(resolve => { resolveDefault = resolve })))!
  try {
    pending[0]('first')
    resolveDefault('a')
    await flushPromises()
    expect(ordinary.data.value).toBe('a')
    refresh.value++
    await nextTick()
    expect(ordinary.data.value).toBeUndefined()
    expect(latest.data.value).toBe('first')
    expect(latest.busy.value).toBe(true)
    projectId.value = 'b'
    await nextTick()
    expect(latest.data.value).toBeUndefined()
    pending[1]('stale')
    await flushPromises()
    expect(latest.data.value).toBeUndefined()
    expect(latest.busy.value).toBe(true)
    pending[2]('second')
    await flushPromises()
    expect(latest.data.value).toBe('second')
    expect(latest.busy.value).toBe(false)
  } finally {
    scope.stop()
  }
})

it('polls active releases silently and keeps the selected lineage step mounted through manual refresh', async () => {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
  const release = { id: 'release1', environment_id: 'stage', status: 'DEPLOYING', image_tag: 'app:v1', commit_sha: 'abc' }
  const requests: string[] = []
  let wait: Promise<void> | undefined, resume!: () => void
  mockApi(async path => {
    requests.push(path)
    await wait
    if (path.endsWith('/environments')) return page([{ id: 'stage', name: 'Staging' }])
    if (path.endsWith('/releases')) return page([release])
    if (path.endsWith('/lineage')) return Response.json({ release })
    return Response.json({ effective: {} })
  })
  wrapper = mount(Deployments, { props: { initialProject: project.id }, global: options() })
  await flushPromises()
  await button('Lineage & Health').trigger('click')
  await flushPromises()
  const instance = wrapper.getComponent(ReleaseLineage).vm.$.uid
  expect(wrapper.get('.lineage-footer').text()).toContain('1 / 6')
  expect(wrapper.find('.lineage-body .panel .toolbar').exists()).toBe(false)
  await button('Next').trigger('click')
  const assertStep = () => {
    expect(wrapper.getComponent(ReleaseLineage).vm.$.uid).toBe(instance)
    expect(wrapper.get('.lineage-steps [aria-current="step"]').text()).toBe('Source Revision')
    expect(wrapper.get('.lineage-footer').text()).toContain('2 / 6')
  }
  const assertRows = () => {
    const tables = wrapper.findAll('.el-table')
    expect(tables[0].text()).toContain('Staging')
    expect(tables[1].text()).toContain('app:v1')
    expect(button('New Release').element.disabled).toBe(false)
  }
  assertStep()
  // Element Plus leaves the initial mask in the DOM during its exit transition.
  await vi.waitFor(() => expect(wrapper.find('.el-table .el-loading-mask').exists()).toBe(false))
  requests.length = 0
  wait = new Promise(resolve => { resume = resolve })
  await vi.advanceTimersByTimeAsync(5000)
  expect(requests.map(path => path.split('/').pop()).sort()).toEqual(['environments', 'lineage', 'releases'])
  assertRows()
  assertStep()
  expect(wrapper.find('.el-table .el-loading-mask').exists()).toBe(false)
  expect(wrapper.find('.is-loading').exists()).toBe(false)
  release.commit_sha = 'updated'
  resume()
  await flushPromises()
  assertStep()
  expect(wrapper.get('.lineage-meta').text()).toContain('updated')

  wait = new Promise(resolve => { resume = resolve })
  await wrapper.get('.drawer-toolbar button').trigger('click')
  await wrapper.get('.page-head button').trigger('click')
  expect(wrapper.get('.drawer-toolbar button').classes()).toContain('is-loading')
  expect(wrapper.get('.page-head button').classes()).toContain('is-loading')
  assertRows()
  assertStep()
  resume()
  await flushPromises()
  assertStep()
  expect(wrapper.find('.is-loading').exists()).toBe(false)
})

it('clears the selected import file and re-enables pasted JSON without closing the dialog', async () => {
  mockApi(path => page(path.endsWith('/datasets') ? [{ id: 'd1', project_id: project.id, name: 'Dataset One', sensitivity_level: 'INTERNAL' }] : []))
  wrapper = mount(Datasets, { global: options() })
  await flushPromises()
  await button('View Versions').trigger('click')
  await button('Import Version').trigger('click')
  const input = wrapper.get<HTMLInputElement>('input[type=file][accept=".json,.jsonl"]')
  const textarea = wrapper.get<HTMLTextAreaElement>('textarea')
  await textarea.setValue('[{}]')
  Object.defineProperty(input.element, 'files', { value: [new File(['{}'], 'cases.jsonl')] })
  Object.defineProperty(input.element, 'value', { writable: true, value: 'cases.jsonl' })
  await input.trigger('change')
  expect(wrapper.get('.file-picker').text()).toContain('cases.jsonl')
  expect(textarea.element.disabled).toBe(true)
  await button('Clear').trigger('click')
  expect(input.element.value).toBe('')
  expect(wrapper.get('.file-picker').text()).not.toContain('cases.jsonl')
  expect(textarea.element.disabled).toBe(false)
  expect(textarea.element.value).toBe('[{}]')
  await button('Cancel').trigger('click')
  expect(wrapper.find('.file-picker').exists()).toBe(false)
})

it('spaces the run link and keeps all diagnostic sections in distinct panels', async () => {
  const global = options()
  const router = global.plugins[0] as ReturnType<typeof createRouter>
  await router.push({ path: '/diagnostics', query: { project_id: project.id, run_id: run.id } })
  mockApi(path => {
    if (path.endsWith('/runs')) return page([run])
    if (path.endsWith('/diagnostics')) return page([{
      id: 'report', facts_json: { untrusted_console_tail: 'console excerpt', stage: 'lint' },
      hypotheses_json: ['hypothesis'], confidence: 0.75, root_cause_category: 'CI',
    }])
    if (path.endsWith('/auth/me')) return Response.json({ role: 'viewer' })
    return page([])
  })
  wrapper = mount(Diagnostics, { global })
  await flushPromises()
  expect(wrapper.get('div.section-gap > a').text()).toBe('Run Detail')
  const card = wrapper.getComponent(DiagnosticCard)
  expect(card.findAll('.grid > section.panel')).toHaveLength(5)
  expect(card.get('[data-testid=diagnostic-console]').text()).toContain('console excerpt')
  expect(card.get('[data-testid=diagnostic-facts]').text()).not.toContain('console excerpt')
  expect(card.get('[data-testid=diagnostic-hypotheses] .meta + pre').text()).toContain('hypothesis')
  expect(card.findAll('button').map(item => item.text())).toEqual(['Helpful', 'Unhelpful'])
})

it('groups model options and keeps the profile removal action distinct from Save', async () => {
  mockApi(path => {
    if (path.endsWith('/settings/models')) return Response.json({ profiles: [] })
    if (path.endsWith('/settings/jenkins')) return Response.json({ url: null, credential_id: null })
    return page([])
  })
  wrapper = mount(Settings, { global: options() })
  await flushPromises()
  expect(button('Refresh').find('svg').exists()).toBe(true)
  await button('Models').trigger('click')
  await button('Add Model Profile').trigger('click')
  const fields = wrapper.get('[data-testid=model-settings] fieldset.profile-fields')
  expect(fields.findAll('.profile-options input[type=checkbox]')).toHaveLength(2)
  expect(fields.get('button.el-button--danger.is-plain').text()).toBe('Remove Model Profile')
})

it('deduplicates workspace status options and filters the visible runs', async () => {
  mockApi(() => page([run, { ...run, id: 'run2' }, { ...run, id: 'run3', status: 'SUCCEEDED' }]))
  wrapper = mount(WorkspaceRuns, { global: options() })
  await flushPromises()
  const filter = wrapper.findAllComponents(ElSelect)[1]
  expect(filter.findAllComponents(ElOption).map(option => option.props('value')).sort()).toEqual(['FAILED', 'SUCCEEDED'])
  filter.vm.$emit('update:modelValue', 'SUCCEEDED')
  await nextTick()
  expect(wrapper.findAll('.run-record')).toHaveLength(1)
  expect(wrapper.get('.run-record').text()).toContain('SUCCEEDED')
})
