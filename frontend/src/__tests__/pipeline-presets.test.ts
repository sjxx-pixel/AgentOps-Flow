import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, expect, it, vi } from 'vitest'
import Pipeline from '../pages/Pipeline.vue'
import { locale } from '../i18n'

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
  locale.value = 'en-US'
})

it('applies one-click CI and AI CI blueprint presets while preserving custom stage parameters', async () => {
  vi.useFakeTimers()
  locale.value = 'en-US'
  const previewPayloads: Array<{ existing_jenkinsfile_mode: string; stages: Array<{ key: string; enabled: boolean; parameters: Record<string, unknown> }> }> = []

  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith('/projects/proj-1')) {
      return Response.json({ id: 'proj-1', name: 'Demo', status: 'ACTIVE', default_branch: 'main' })
    }
    if (url.includes('/pipeline-blueprints/preview')) {
      const body = JSON.parse(String(init?.body))
      previewPayloads.push(body)
      return Response.json({ rendered_jenkinsfile: 'pipeline { agent any }', template_version: 'v1' })
    }
    if (url.includes('/pipeline-blueprints')) {
      return Response.json({
        items: [{
          id: 'bp-1',
          revision: 1,
          existing_jenkinsfile_mode: 'EXISTING',
          schedule_cron: null,
          poll_scm_cron: null,
          commit_sha: 'abc1234567',
          stage_config_json: {
            stages: [
              { key: 'checkout', enabled: true, parameters: {} },
              { key: 'unit_tests', enabled: false, parameters: { script: 'pytest -q' } },
              { key: 'eval', enabled: false, parameters: { dataset_version_id: 'dv-1' } },
            ],
          },
        }],
        total: 1,
      })
    }
    if (url.includes('/branches')) return Response.json({ items: [{ name: 'main', head_sha: 'abc1234567' }], total: 1 })
    if (url.includes('/commits')) return Response.json({ items: [{ sha: 'abc1234567', subject: 'init', committed_at: '2026-12-14T00:00:00Z' }], total: 1 })
    if (url.includes('/datasets')) return Response.json({ items: [], total: 0 })
    if (url.includes('/settings/models')) return Response.json({ profiles: [], default_profile_id: null })
    return Response.json({ items: [], total: 0 })
  }))

  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/projects/:id/pipeline', component: Pipeline, props: true },
      { path: '/projects', component: { template: '<div />' } },
      { path: '/projects/:id', component: { template: '<div />' } },
      { path: '/projects/:id/runs', component: { template: '<div />' } },
      { path: '/projects/:id/datasets', component: { template: '<div />' } },
      { path: '/projects/:id/quality-gate', component: { template: '<div />' } },
      { path: '/projects/:id/deployments', component: { template: '<div />' } },
    ],
  })
  await router.push('/projects/proj-1/pipeline')

  const wrapper = mount(Pipeline, {
    props: { id: 'proj-1' },
    global: { plugins: [createPinia(), router, ElementPlus] },
  })
  try {
    await flushPromises()
    vi.advanceTimersByTime(500)
    await flushPromises()

    const ciBtn = wrapper.findAll('button').find(btn => btn.text().includes('Load Recommended CI Preset'))
    const aiBtn = wrapper.findAll('button').find(btn => btn.text().includes('Load Recommended AI CI Preset'))
    expect(ciBtn).toBeDefined()
    expect(aiBtn).toBeDefined()

    // Click Recommended CI Preset: switches EXISTING -> GENERATED and enables 5 core CI stages
    await ciBtn!.trigger('click')
    vi.advanceTimersByTime(500)
    await flushPromises()

    const ciPreview = previewPayloads.at(-1)
    expect(ciPreview?.existing_jenkinsfile_mode).toBe('GENERATED')
    const ciEnabled = ciPreview?.stages.filter(s => s.enabled).map(s => s.key)
    expect(ciEnabled).toEqual(['checkout', 'dependency_setup', 'lint', 'unit_tests', 'gate'])
    expect(ciPreview?.stages.find(s => s.key === 'unit_tests')?.parameters.script).toBe('pytest -q')

    // Click Recommended AI CI Preset: enables 6 stages including eval while keeping dataset_version_id
    await aiBtn!.trigger('click')
    vi.advanceTimersByTime(500)
    await flushPromises()

    const aiPreview = previewPayloads.at(-1)
    expect(aiPreview?.existing_jenkinsfile_mode).toBe('GENERATED')
    const aiEnabled = aiPreview?.stages.filter(s => s.enabled).map(s => s.key)
    expect(aiEnabled).toEqual(['checkout', 'dependency_setup', 'lint', 'unit_tests', 'eval', 'gate'])
    const aiEval = aiPreview?.stages.find(s => s.key === 'eval')
    expect(aiEval?.parameters.dataset_version_id).toBe('dv-1')
    expect(aiEval?.parameters.model_config_json).toBeUndefined()
    expect(aiEval?.parameters.engines).toEqual([
      { provider: 'deterministic', enabled: true, version: null, metrics: [], config: {} },
    ])
  } finally {
    wrapper.unmount()
  }
})
