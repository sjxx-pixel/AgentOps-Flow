import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElSwitch } from 'element-plus'
import { createPinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, expect, it, vi } from 'vitest'
import QualityGates from '../pages/QualityGates.vue'
import Runs from '../pages/Runs.vue'
import { locale } from '../i18n'

afterEach(() => {
  vi.unstubAllGlobals()
  locale.value = 'en-US'
})

it('persists allow_skipped_eval from QualityGates admin toggle', async () => {
  locale.value = 'en-US'
  let savedBody: Record<string, unknown> | undefined
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    if (url.includes('/auth/me')) return Response.json({ role: 'admin' })
    if (url.includes('/quality-gate-policy')) {
      if (init?.method === 'PUT') {
        savedBody = JSON.parse(String(init.body))
        return Response.json({
          revision: 2,
          enabled: true,
          block_warning: false,
          allow_skipped_eval: Boolean(savedBody?.allow_skipped_eval),
          rules_json: savedBody?.rules ?? [],
        })
      }
      return Response.json({
        revision: 1,
        enabled: true,
        block_warning: false,
        allow_skipped_eval: false,
        rules_json: [
          { id: 'unit-tests', source: 'TEST', metric: 'failed', comparison: 'LE', threshold: '0', severity: 'BLOCK' },
          { id: 'critical', source: 'EVAL', metric: 'CriticalCasePassRate', comparison: 'GE', threshold: '1', severity: 'BLOCK' },
        ],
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
    const switches = wrapper.findAllComponents(ElSwitch)
    const allowSwitch = switches.find(sw => sw.props('activeText') === 'Allow Skipping AI Evaluation')
    expect(allowSwitch).toBeDefined()
    allowSwitch!.vm.$emit('update:modelValue', true)
    await flushPromises()
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(savedBody?.allow_skipped_eval).toBe(true)
  } finally {
    wrapper.unmount()
  }
})

it('lets operators toggle AI evaluation off in Runs trigger dialog and warns when policy requires eval', async () => {
  locale.value = 'en-US'
  let triggerBody: Record<string, unknown> | undefined
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith('/projects/proj-1')) {
      return Response.json({ id: 'proj-1', name: 'Demo', status: 'ACTIVE', default_branch: 'main' })
    }
    if (url.includes('/pipeline-blueprints')) {
      return Response.json({
        items: [{
          id: 'bp-1',
          revision: 7,
          existing_jenkinsfile_mode: 'GENERATED',
          stage_config_json: {
            stages: [
              { key: 'checkout', enabled: true, parameters: {} },
              { key: 'unit_tests', enabled: true, parameters: {} },
              { key: 'eval', enabled: true, parameters: {} },
            ],
          },
        }],
        total: 1,
      })
    }
    if (url.includes('/branches')) return Response.json({ items: [{ name: 'main', head_sha: 'a'.repeat(40) }], total: 1 })
    if (url.includes('/commits')) return Response.json({ items: [], total: 0 })
    if (url.includes('/quality-gate-policy')) {
      return Response.json({
        revision: 4,
        enabled: true,
        block_warning: false,
        allow_skipped_eval: false,
        rules_json: [
          { id: 'critical', source: 'EVAL', metric: 'CriticalCasePassRate', comparison: 'GE', threshold: '1', severity: 'BLOCK' },
        ],
      })
    }
    if (url.endsWith('/projects/proj-1/runs') && init?.method === 'POST') {
      triggerBody = JSON.parse(String(init.body))
      return Response.json({ id: 'run-new' }, { status: 202 })
    }
    return Response.json({ items: [], total: 0 })
  }))
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/projects/:id', component: { template: '<div />' } },
      { path: '/projects/:id/pipeline', component: { template: '<div />' } },
      { path: '/projects/:id/runs', component: Runs, props: true },
      { path: '/projects/:id/quality-gate', component: { template: '<div />' } },
      { path: '/evaluations', component: { template: '<div />' } },
      { path: '/deployments', component: { template: '<div />' } },
      { path: '/runs/:runId', component: { template: '<div />' } },
      { path: '/runs', component: { template: '<div />' } },
    ],
  })
  await router.push('/projects/proj-1/runs')
  const wrapper = mount(Runs, {
    props: { id: 'proj-1' },
    global: {
      plugins: [createPinia(), router, ElementPlus],
      stubs: { ElDialog: { props: ['modelValue'], template: '<div v-if="modelValue"><slot /></div>' } },
    },
  })
  try {
    await flushPromises()
    const triggerBtn = wrapper.findAll('button').find(btn => btn.text().includes('Trigger Run'))
    expect(triggerBtn).toBeDefined()
    await triggerBtn!.trigger('click')
    await flushPromises()

    const evalSwitch = wrapper.findAllComponents(ElSwitch).find(sw => sw.props('activeText') === 'Run AI Evaluation')
    expect(evalSwitch).toBeDefined()
    expect(evalSwitch!.props('modelValue')).toBe(true)
    evalSwitch!.vm.$emit('update:modelValue', false)
    await flushPromises()

    expect(wrapper.text()).toContain('Quality Gate currently requires AI evaluation rules')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(triggerBody?.run_eval).toBe(false)
  } finally {
    wrapper.unmount()
  }
})
