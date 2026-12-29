import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import App from '../App.vue'
import Deployments from '../pages/Deployments.vue'
import QualityGates from '../pages/QualityGates.vue'
import { locale } from '../i18n'
import { activeProjectSection, activeSection, projectSections, projectSectionsFor } from '../navigation'
import { useProjectContext } from '../projectContext'

const projects = [
  { id: 'p1', name: 'Order Support Agent', slug: 'order-support-agent', status: 'ACTIVE', provider: 'local', default_branch: 'main', repository_url: '/mnt/demo-repos/order-support-agent', version_no: 1, credential_id: null },
  { id: 'p2', name: 'Grounded QA Agent', slug: 'grounded-qa-agent', status: 'ACTIVE', provider: 'local', default_branch: 'main', repository_url: '/mnt/demo-repos/grounded-qa-agent', version_no: 1, credential_id: null },
]
const page = (items: unknown[]) => Response.json({ items, total: items.length, page: 1, page_size: 100 })
let wrapper: VueWrapper | undefined

beforeEach(() => {
  locale.value = 'en-US'
  localStorage.removeItem('aof.activeProject')
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
  vi.unstubAllGlobals()
})

describe('Scheme A workspace + project pipeline workbench navigation', () => {
  it('maps every project workflow path to its exact pipeline step without highlighting workspace items', () => {
    expect(projectSections.map(item => item.key)).toEqual([
      'overview', 'pipeline', 'quality-gate', 'runs', 'evaluations', 'comparison', 'deployments', 'diagnostics',
    ])
    expect(activeSection('/projects')).toBe('/projects')
    expect(activeProjectSection('/projects')).toBeNull()
    expect(activeSection('/projects/p1')).toBe('')
    expect(activeProjectSection('/projects/p1')).toBe('overview')
    expect(activeProjectSection('/projects/p1/pipeline')).toBe('pipeline')
    expect(activeProjectSection('/projects/p1/quality-gate')).toBe('quality-gate')
    expect(activeProjectSection('/projects/p1/runs')).toBe('runs')
    expect(activeProjectSection('/projects/p1/evaluations')).toBe('evaluations')
    expect(activeProjectSection('/projects/p1/comparison')).toBe('comparison')
    expect(activeProjectSection('/projects/p1/deployments')).toBe('deployments')
    expect(activeProjectSection('/projects/p1/diagnostics')).toBe('diagnostics')
    expect(activeProjectSection('/runs/r1')).toBe('runs')
    expect(activeProjectSection('/evaluations/e1')).toBe('evaluations')
    expect(projectSectionsFor({
      id: 'p-local', slug: 'local', name: 'Local Snapshot App', provider: null,
      repository_url: null, default_branch: null, credential_id: null, version_no: 1,
      status: 'ACTIVE', source_kind: 'LOCAL_ONLY',
    }).map(item => item.key)).toEqual([
      'overview', 'pipeline', 'quality-gate', 'runs', 'evaluations', 'comparison', 'deployments', 'diagnostics',
    ])
  })

  it('keeps sidebar highlighted on the active pipeline step, shows top-left All Projects back button, and switches projects in-place', async () => {
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      const path = new URL(url, 'http://localhost').pathname
      if (path.endsWith('/projects')) return page(projects)
      if (path.endsWith('/projects/p1')) return Response.json(projects[0])
      if (path.endsWith('/projects/p2')) return Response.json(projects[1])
      if (path.endsWith('/auth/me')) return Response.json({ role: 'admin' })
      if (path.endsWith('/quality-gate-policy')) return Response.json({ id: 'pol1', revision: 1, enabled: true, block_warning: false, rules_json: [] })
      if (path.endsWith('/environments')) return page([{ id: 'env1', name: 'staging', deploy_mode: 'REPO_COMPOSE', target_type: 'LOCAL_COMPOSE', require_manual_approval: false }])
      if (path.endsWith('/releases')) return page([{ id: 'rel1', environment_id: 'env1', status: 'HEALTHY', image_tag: 'repo-compose:abc', created_at: '2026-12-15T10:00:00Z' }])
      if (path.endsWith('/stack-profile')) return Response.json({ effective: {} })
      return page([])
    }))

    const pinia = createPinia()
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/', component: { template: '<div />' } },
        { path: '/projects', component: { template: '<h1>Projects</h1>' } },
        { path: '/runs', component: { template: '<div />' } },
        { path: '/datasets', component: { template: '<div />' } },
        { path: '/settings', component: { template: '<div />' } },
        { path: '/projects/:id', component: { template: '<div />' } },
        { path: '/projects/:id/pipeline', component: { template: '<div />' } },
        { path: '/projects/:id/quality-gate', component: QualityGates, props: true },
        { path: '/projects/:id/runs', component: { template: '<div />' } },
        { path: '/projects/:id/evaluations', component: { template: '<div />' } },
        { path: '/projects/:id/comparison', component: { template: '<div />' } },
        { path: '/projects/:id/deployments', component: Deployments, props: route => ({ id: String(route.params.id), initialProject: String(route.params.id) }) },
        { path: '/projects/:id/diagnostics', component: { template: '<div />' } },
      ],
    })
    await router.push('/projects/p1/deployments')
    wrapper = mount(App, { global: { plugins: [pinia, router, ElementPlus] } })
    await flushPromises()

    // Sidebar highlights ONLY step 7 (Deployments) inside Current Project workbench.
    const selectedSidebarLinks = wrapper.findAll('.desktop-sidebar a.selected')
    expect(selectedSidebarLinks).toHaveLength(1)
    expect(selectedSidebarLinks[0].attributes('href')).toBe('/projects/p1/deployments')

    // Top-left back button returns to All Projects, and all 8 workflow tabs render in order.
    const backBtn = wrapper.get('main .page-head-start a.nav-btn--back')
    expect(backBtn.attributes('href')).toBe('/projects')
    expect(backBtn.text()).toContain('All Projects')
    const flowTabs = wrapper.findAll('main .project-flow-nav a')
    expect(flowTabs).toHaveLength(8)
    expect(flowTabs[6].classes()).toContain('current')

    // Deployments table action buttons use consistent plain buttons rather than bare link text.
    const actionButtons = wrapper.findAll('main .el-table__body button.el-button--small.is-plain')
    expect(actionButtons.map(item => item.text())).toEqual(['Edit', 'Data Bootstrap', 'Lineage & Health', 'Rollback'])

    // Switching project via sidebar stays on the same pipeline step (/deployments) for p2.
    const ctx = useProjectContext(pinia)
    expect(ctx.resolvedId).toBe('p1')
    wrapper.getComponent({ name: 'ElSelect' }).vm.$emit('change', 'p2')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/projects/p2/deployments')
    expect(ctx.resolvedId).toBe('p2')

    // Navigating to Quality Gates keeps project context and all 8 workflow tabs intact.
    await router.push('/projects/p2/quality-gate')
    await flushPromises()
    expect(wrapper.get('.desktop-sidebar a.selected').attributes('href')).toBe('/projects/p2/quality-gate')
    expect(wrapper.get('main .page-head-start a.nav-btn--back').attributes('href')).toBe('/projects')
    expect(wrapper.findAll('main .project-flow-nav a')[2].classes()).toContain('current')
  })
})
