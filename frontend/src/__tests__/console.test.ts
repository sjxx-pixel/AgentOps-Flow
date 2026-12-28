import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia } from 'pinia'
import { nextTick } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import App from '../App.vue'
import Login from '../pages/Login.vue'
import Projects from '../pages/Projects.vue'
import Dashboard from '../pages/Dashboard.vue'
import WorkspaceRuns from '../pages/WorkspaceRuns.vue'
import { dark, locale } from '../i18n'

beforeEach(() => {
  locale.value = 'en-US'
  dark.value = false
  sessionStorage.clear()
  localStorage.removeItem('aof.sidebar')
  localStorage.removeItem('aof.activeProject')
})
afterEach(() => vi.unstubAllGlobals())

async function setup(path: string) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/login', component: Login },
      { path: '/projects', component: Projects, props: { viewMode: 'active' } },
      { path: '/archived-projects', component: Projects, props: { viewMode: 'archived' } },
      { path: '/runs', component: WorkspaceRuns },
      { path: '/runs/:id', component: { template: '<div />' } },
      { path: '/projects/:id/runs', component: { template: '<div />' } },
      { path: '/projects/:id/pipeline', component: { template: '<div />' } },
      { path: '/projects/:id/quality-gate', component: { template: '<div />' } },
      { path: '/projects/:id/evaluations', component: { template: '<div />' } },
      { path: '/projects/:id/comparison', component: { template: '<div />' } },
      { path: '/projects/:id/deployments', component: { template: '<div />' } },
      { path: '/projects/:id/diagnostics', component: { template: '<div />' } },
      { path: '/settings', component: { template: '<div />' } },
      { path: '/datasets', component: { template: '<div />' } },
      { path: '/evaluations', component: { template: '<div />' } },
      { path: '/quality-gates', component: { template: '<div />' } },
      { path: '/comparison', component: { template: '<div />' } },
      { path: '/deployments', component: { template: '<div />' } },
      { path: '/diagnostics', component: { template: '<div />' } },
      { path: '/projects/:id', component: { template: '<div />' } },
      { path: '/', component: path === '/' ? Dashboard : { template: '<h1>Signed in</h1>' } },
    ],
  })
  await router.push(path)
  const wrapper = mount(App, { global: { plugins: [createPinia(), router, ElementPlus] } })
  await flushPromises()
  return wrapper
}

describe('console states', () => {
  it('fills the bootstrap workspace, supports edits, and persists a successful sign-in', async () => {
    const fetcher = vi.fn(async (path: string, _options: RequestInit) => {
      if (path.endsWith('bootstrap-context')) return Response.json({ single_workspace_id: 'workspace-a' })
      return Response.json({ access_token: 'token-a', expires_at: '2099-01-01T00:00:00Z' })
    })
    vi.stubGlobal('fetch', fetcher)
    const wrapper = await setup('/login')
    const workspace = wrapper.get<HTMLInputElement>('input[name="workspace"]')
    expect(workspace.element.value).toBe('workspace-a')
    await workspace.setValue('workspace-b')
    await wrapper.get('input[name="subject"]').setValue('operator')
    await wrapper.get('input[name="password"]').setValue('proof')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(new Headers(fetcher.mock.calls[1][1].headers).get('X-Workspace-Id')).toBe('workspace-b')
    expect(sessionStorage.getItem('aof.token')).toBe('token-a')
    expect(sessionStorage.getItem('aof.workspace')).toBe('workspace-b')
    expect(wrapper.text()).toContain('Signed in')
    wrapper.unmount()
  })

  it('switches language and theme and translates the empty project list', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ items: [], total: 0, page: 1, page_size: 20 })))
    const wrapper = await setup('/projects')
    expect(wrapper.text()).toContain('No projects found')
    await wrapper.findAll('button').find(button => button.text() === '中文')!.trigger('click')
    await wrapper.findAll('button').find(button => button.text() === '深色')!.trigger('click')
    await nextTick()
    expect(wrapper.text()).toContain('未找到项目')
    expect(document.documentElement.lang).toBe('zh-CN')
    expect(document.documentElement.classList.contains('dark')).toBe(true)
    expect(localStorage.getItem('aof.theme')).toBe('dark')
    await wrapper.findAll('button').find(button => button.text() === 'English')!.trigger('click')
    expect(wrapper.text()).toContain('No projects found')
    wrapper.unmount()
  })

  it('submits the demo repository using the backend local Git provider value', async () => {
    const fetcher = vi.fn(async (_path: string, _options: RequestInit) =>
      Response.json({ items: [], total: 0, page: 1, page_size: 20 }))
    vi.stubGlobal('fetch', fetcher)
    const wrapper = await setup('/projects')
    await wrapper.findAll('button').find(button => button.text() === 'New Project')!.trigger('click')
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text() === 'Use demo repository')!.trigger('click')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const create = fetcher.mock.calls.find(([path, options]) => path === '/api/v1/projects' && options.method === 'POST')
    expect(JSON.parse(String(create?.[1].body))).toMatchObject({
      provider: 'local', repository_url: '/mnt/demo-repos/order-support-agent',
      slug: 'order-support-agent', default_branch: 'main', credential_id: null,
    })
    wrapper.unmount()
  })

  it('renders project rows from the response and surfaces a structured refresh failure', async () => {
    let projectCalls = 0
    const fetcher = vi.fn(async (url: string) => {
      if (url.includes('/local-workspace/')) return Response.json([])
      if (url.includes('/projects')) {
        projectCalls += 1
        if (projectCalls === 1) {
          return Response.json({ items: [{ id: 'p1', name: 'Order Support', slug: 'order-support',
            status: 'ACTIVE', provider: 'local', default_branch: 'main', repository_url: '/mnt/demo-repos/order-support-agent' }],
            total: 1, page: 1, page_size: 20 })
        }
        return Response.json({ error: {
          code: 'DEPENDENCY_UNAVAILABLE', message: 'Service unavailable', correlation_id: 'request-a',
        } }, { status: 503 })
      }
      return Response.json({ items: [], total: 0, page: 1, page_size: 20 })
    })
    vi.stubGlobal('fetch', fetcher)
    const wrapper = await setup('/projects')
    expect(wrapper.get('main a[href="/projects/p1"]').text()).toBe('Order Support')
    expect(wrapper.text()).toContain('ACTIVE')
    await wrapper.findAll('button').find(button => button.text() === 'Refresh')!.trigger('click')
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('DEPENDENCY_UNAVAILABLE')
    expect(wrapper.get('[role="alert"]').text()).toContain('request-a')
    wrapper.unmount()
  })
})

const projects = Array.from({ length: 23 }, (_, index) => ({
  id: 'p' + index, name: 'Project ' + index, slug: 'app-' + index, provider: 'local',
  default_branch: 'main', repository_url: '/repositories/index-' + index,
  status: index === 21 ? 'ARCHIVED' : 'ACTIVE', version_no: 3,
}))
function page(items: unknown[]) {
  return Response.json({ items, total: items.length, page: 1, page_size: 100 })
}

describe('workspace navigation', () => {
  it('filters active projects separately and lists archived projects on /archived-projects', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => page(projects)))
    const wrapper = await setup('/projects')
    try {
      const input = wrapper.get('.filters input')
      // Active view shows only 22 active projects (p21 is ARCHIVED and isolated to /archived-projects)
      expect(wrapper.findAll('.project-row')).toHaveLength(20)
      await wrapper.get('.pager button:last-child').trigger('click')
      expect(wrapper.findAll('.project-row')).toHaveLength(2)
      await input.setValue('Project 21')
      expect(wrapper.text()).toContain('No projects found')
      await wrapper.get('.empty button').trigger('click')
      expect(wrapper.findAll('.project-row')).toHaveLength(20)
      expect(wrapper.get('.project-row a').attributes('href')).toBe('/projects/p0')
    } finally { wrapper.unmount() }

    const archivedWrapper = await setup('/archived-projects')
    try {
      const input = archivedWrapper.get('.filters input')
      for (const query of ['INDEX-21', ' app-21 ', 'Project 21']) {
        await input.setValue(query)
        expect(archivedWrapper.findAll('.project-row')).toHaveLength(1)
        expect(archivedWrapper.get('.project-row a').attributes('href')).toBe('/projects/p21')
      }
    } finally { archivedWrapper.unmount() }
  })

  it('offers a slug without replacing a manual edit', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => page([])))
    const wrapper = await setup('/projects')
    try {
      await wrapper.get('.page-head button').trigger('click')
      await flushPromises()
      const [name, slug] = wrapper.findAll<HTMLInputElement>('form input')
      await name.setValue('Shared QA Service')
      expect(slug.element.value).toBe('shared-qa-service')
      await slug.setValue('manual-alias')
      await name.setValue('Updated name')
      expect(slug.element.value).toBe('manual-alias')
    } finally { wrapper.unmount() }
  })

  it('does not send an archive command until the project is confirmed', async () => {
    const fetcher = vi.fn(async (url: string, options: RequestInit) => {
      if (options.method === 'PATCH') return Response.json({})
      if (url.includes('/local-workspace/')) return Response.json([])
      return page([projects[0]])
    })
    vi.stubGlobal('fetch', fetcher)
    const wrapper = await setup('/projects')
    try {
      await wrapper.get('button[aria-label="Archive · Project 0"]').trigger('click')
      await flushPromises()
      expect(fetcher.mock.calls.filter(([, opts]) => opts?.method === 'PATCH')).toHaveLength(0)
      await wrapper.get('.el-dialog__footer .el-button--warning').trigger('click')
      await flushPromises()
      expect(fetcher).toHaveBeenCalledWith('/api/v1/projects/p0',
        expect.objectContaining({ method: 'PATCH', body: JSON.stringify({ version_no: 3, status: 'ARCHIVED' }) }))
    } finally { wrapper.unmount() }
  })

  it('navigates with the keyboard and persists the sidebar preference', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => page(projects)))
    const wrapper = await setup('/projects')
    try {
      await wrapper.get('.desktop-toggle').trigger('click')
      expect(localStorage.getItem('aof.sidebar')).toBe('compact')
      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'k', ctrlKey: true }))
      await flushPromises()
      const search = wrapper.get('.jump-input input')
      await search.setValue('index-2')
      await search.trigger('keydown', { key: 'ArrowDown', isComposing: true })
      await search.trigger('keydown', { key: 'Enter', isComposing: true })
      expect(search.attributes('aria-activedescendant')).toBe('jump-0')
      expect(wrapper.vm.$route.path).toBe('/projects')
      await search.trigger('keydown', { key: 'ArrowDown' })
      expect(search.attributes('aria-activedescendant')).toBe('jump-1')
      await search.trigger('keydown', { key: 'Enter' })
      await flushPromises()
      expect(wrapper.vm.$route.path).toBe('/projects/p20')
      expect(wrapper.find('.jump-input').exists()).toBe(false)
    } finally { wrapper.unmount() }
  })
})

function activityApi(path: string) {
  if (path.includes('/system/health')) return Response.json({ status: 'ok' })
  if (path.includes('/system/dependencies')) return Response.json({ items: [] })
  if (path.includes('/local-workspace/hosts') || path.includes('/local-workspace/projects/summary')) return Response.json([])
  if (path.includes('/runs?')) {
    const project = path.includes('/p1/') ? 1 : 0
    return page(Array.from({ length: 10 }, (_, index) => ({
      id: 'run-' + (index * 2 + project), project_id: 'p' + project, branch: 'main',
      status: project ? 'FAILED' : 'SUCCEEDED', trigger_type: 'MANUAL',
      created_at: new Date(Date.UTC(2026, 0, 1, 0, 0, 20 - index * 2 - project)).toISOString(),
    })))
  }
  return page(projects.slice(0, 2))
}

describe('recent pipeline activity', () => {
  it('merges workspace runs in order and lets the legend filter the same ten runs', async () => {
    const fetcher = vi.fn(async (path: string) => activityApi(path))
    vi.stubGlobal('fetch', fetcher)
    const wrapper = await setup('/')
    try {
      const urls = () => wrapper.findAll('.run-row').map(row => row.attributes('href'))
      expect(urls()).toEqual(Array.from({ length: 10 }, (_, index) => '/runs/run-' + index))
      const failed = wrapper.findAll('.legend button').find(button => button.text().includes('FAILED'))!
      await failed.trigger('click')
      expect(urls()).toEqual([1, 3, 5, 7, 9].map(index => '/runs/run-' + index))
      await failed.trigger('click')
      expect(urls()).toHaveLength(10)
      expect(fetcher).toHaveBeenCalledTimes(7)
    } finally { wrapper.unmount() }
  })

  it('opens project-scoped history from the latest twenty workspace runs', async () => {
    vi.stubGlobal('fetch', vi.fn(async (path: string) => activityApi(path)))
    const wrapper = await setup('/runs')
    try {
      expect(wrapper.findAll('.run-record')).toHaveLength(20)
      expect(wrapper.get('.run-link').attributes('href')).toBe('/runs/run-0')
      wrapper.getComponent(WorkspaceRuns).getComponent({ name: 'ElSelect' }).vm.$emit('change', 'p1')
      await flushPromises()
      expect(wrapper.vm.$route.path).toBe('/projects/p1/runs')
    } finally { wrapper.unmount() }
  })
})
