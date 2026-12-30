import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia } from 'pinia'
import { nextTick } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import App from '../App.vue'
import Dashboard from '../pages/Dashboard.vue'
import Projects from '../pages/Projects.vue'
import { locale } from '../i18n'
import { useSession } from '../session'
import {
  QUICK_START_DISMISSED_KEY,
  resetUserGuideState,
  userGuideOpen,
} from '../userGuide'

function toB64(text: string): string {
  return btoa(unescape(encodeURIComponent(text)))
}

const overlayStub = {
  props: ['modelValue'],
  emits: ['update:modelValue', 'close'],
  template: '<div v-if="modelValue"><slot /><slot name="footer" /></div>',
}

const wrappers: VueWrapper[] = []

function makeTestRouter() {
  return createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/login', component: { template: '<div>Login</div>' } },
      { path: '/', component: Dashboard },
      { path: '/projects', component: Projects, props: { viewMode: 'active' } },
      { path: '/archived-projects', component: { template: '<div>Archived</div>' } },
      { path: '/runs', component: { template: '<div>Runs</div>' } },
      { path: '/datasets', component: { template: '<div>Datasets</div>' } },
      { path: '/knowledge', component: { template: '<div>Knowledge</div>' } },
      { path: '/quality-gates', component: { template: '<div>Quality Gates</div>' } },
      { path: '/settings', component: { template: '<div>Settings</div>' } },
      { path: '/projects/:id', component: { template: '<div>Project</div>' } },
      { path: '/projects/:id/runs', component: { template: '<div>Project Runs</div>' } },
      { path: '/projects/:id/pipeline', component: { template: '<div>Pipeline</div>' } },
      { path: '/runs/:runId', component: { template: '<div>Run</div>' } },
    ],
  })
}

beforeEach(() => {
  locale.value = 'zh-CN'
  localStorage.clear()
  sessionStorage.clear()
  delete window.__TAURI__
  resetUserGuideState()
})

afterEach(() => {
  wrappers.splice(0).forEach(w => w.unmount())
  delete window.__TAURI__
  localStorage.clear()
  sessionStorage.clear()
  resetUserGuideState()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('v1.8 User Guide & Live Quick-Start Onboarding UX', () => {
  it('opens the interactive 5-chapter User Guide from topbar/sidebar in 1 click and jumps directly to target routes', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL) => {
      const url = typeof input === 'string' ? input : input.toString()
      if (url.includes('/system/health')) return Response.json({ status: 'ok' })
      if (url.includes('/system/dependencies')) return Response.json({ items: [] })
      if (url.includes('/local-workspace/hosts') || url.includes('/local-workspace/projects/summary')) return Response.json([])
      return Response.json({ items: [], total: 0, page: 1, page_size: 100 })
    }))

    const pinia = createPinia()
    useSession(pinia).start('tok-1', 'ws-1', '2099-01-01T00:00:00Z')
    const router = makeTestRouter()
    await router.push('/datasets')
    await router.isReady()

    const wrapper = mount(App, {
      global: {
        plugins: [pinia, router, ElementPlus],
        stubs: { ElDrawer: overlayStub, ElDialog: overlayStub },
      },
    })
    wrappers.push(wrapper)
    await flushPromises()

    // 1-click entry points visible in both topbar and sidebar with idiomatic zh-CN labels
    const topBtn = wrapper.get('[data-testid="topbar-user-guide-btn"]')
    const sideBtn = wrapper.get('[data-testid="sidebar-user-guide-btn"]')
    expect(topBtn.text()).toContain('使用指南')
    expect(sideBtn.text()).toContain('使用指南')
    expect(wrapper.find('[data-testid="user-guide-drawer"]').exists()).toBe(false)

    // Open guide via topbar button -> lands on Chapter 1 (Quick Start)
    await topBtn.trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="user-guide-drawer"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="guide-panel-quickstart"]').text()).toContain('本地优先')
    expect(wrapper.get('[data-testid="guide-panel-quickstart"]').text()).toContain('LLM 可选')
    expect(wrapper.get('[data-testid="guide-panel-quickstart"]').text()).toContain('Docker 可选')
    expect(wrapper.get('[data-testid="guide-panel-quickstart"]').text()).toContain('源码快照')
    expect(wrapper.get('[data-testid="guide-panel-quickstart"]').text()).toContain('GitLab')

    // Switch through Chapters 2-5 and verify real implemented guidance
    await wrapper.get('[data-testid="guide-tab-local-dev"]').trigger('click')
    expect(wrapper.get('[data-testid="guide-panel-local-dev"]').text()).toContain('UNSAFE_ROOT')
    expect(wrapper.get('[data-testid="guide-panel-local-dev"]').text()).toContain('UNSAFE_PATH')

    await wrapper.get('[data-testid="guide-tab-eval-gate"]').trigger('click')
    const evalPanel = wrapper.get('[data-testid="guide-panel-eval-gate"]').text()
    expect(evalPanel).toContain('DeepEval')
    expect(evalPanel).toContain('Promptfoo')
    expect(evalPanel).toContain('Langfuse')
    expect(evalPanel).toContain('PASS')
    expect(evalPanel).toContain('FAIL')
    expect(evalPanel).toContain('WARNING')
    expect(evalPanel).toContain('SKIPPED')
    expect(evalPanel).toContain('ERROR')

    await wrapper.get('[data-testid="guide-tab-ci-mcp"]').trigger('click')
    const ciMcpText = wrapper.get('[data-testid="guide-panel-ci-mcp"]').text()
    expect(ciMcpText).toContain('Antigravity')
    expect(ciMcpText).toContain('--pipe auto')

    // Action jump button closes drawer and routes directly to Settings -> Agent MCP
    await wrapper.get('[data-testid="guide-action-mcp-tokens"]').trigger('click')
    await flushPromises()
    expect(userGuideOpen.value).toBe(false)
    expect(router.currentRoute.value.path).toBe('/settings')
    expect(router.currentRoute.value.query.section).toBe('agent-tokens')

    // Open via sidebar button, jump to Troubleshooting FAQ, and test Account & Local Hosts actions
    await sideBtn.trigger('click')
    await nextTick()
    await wrapper.get('[data-testid="guide-tab-troubleshooting"]').trigger('click')
    const faqText = wrapper.get('[data-testid="guide-panel-troubleshooting"]').text()
    expect(faqText).toContain('PORT_IN_USE_EXTERNAL')
    expect(faqText).toContain('HOST_NOT_ALLOWED')
    expect(faqText).toContain('SECRET_FILE_DETECTED')
    expect(faqText).toContain('ssh_known_hosts')
    await wrapper.get('[data-testid="faq-action-git-network"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/settings')
    expect(router.currentRoute.value.query.section).toBe('git')

    await sideBtn.trigger('click')
    await nextTick()
    await wrapper.get('[data-testid="guide-tab-troubleshooting"]').trigger('click')
    await wrapper.get('[data-testid="faq-action-account"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/settings')
    expect(router.currentRoute.value.query.section).toBe('account')

    // Discover action from a non-Dashboard route pushes /projects?discover=1
    await topBtn.trigger('click')
    await nextTick()
    await wrapper.get('[data-testid="guide-tab-quickstart"]').trigger('click')
    await wrapper.get('[data-testid="guide-action-discover"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/projects')
    expect(router.currentRoute.value.query.discover).toBe('1')

    // English locale translation check
    locale.value = 'en-US'
    await nextTick()
    expect(topBtn.text()).toContain('User Guide')

    // Web mode CI Engine action navigates directly to Settings -> Jenkins
    await topBtn.trigger('click')
    await nextTick()
    await wrapper.get('[data-testid="guide-tab-ci-mcp"]').trigger('click')
    await wrapper.get('[data-testid="guide-action-ci-engine"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/settings')
    expect(router.currentRoute.value.query.section).toBe('jenkins')

    // Login page hides authenticated User Guide trigger
    await router.push('/login')
    await flushPromises()
    expect(wrapper.find('[data-testid="topbar-user-guide-btn"]').exists()).toBe(false)
  })

  it('opens LocalDiscoveryDialog and NewProjectDialog directly from QuickStartChecklist and Dashboard User Guide', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL) => {
      const url = typeof input === 'string' ? input : input.toString()
      if (url.includes('/system/health')) return Response.json({ status: 'ok' })
      if (url.includes('/system/dependencies')) return Response.json({ items: [] })
      if (url.includes('/local-workspace/hosts') || url.includes('/local-workspace/projects/summary')) return Response.json([])
      return Response.json({ items: [], total: 0, page: 1, page_size: 100 })
    }))

    const pinia = createPinia()
    useSession(pinia).start('tok-web', 'ws-web', '2099-01-01T00:00:00Z')
    const router = makeTestRouter()
    await router.push('/')
    await router.isReady()

    const wrapper = mount(App, {
      global: {
        plugins: [pinia, router, ElementPlus],
        stubs: { ElDrawer: overlayStub, ElDialog: overlayStub },
      },
    })
    wrappers.push(wrapper)
    await flushPromises()

    // Web mode with 0 hosts shows Step 1 as To Do and guides toward Local Hosts
    expect(wrapper.get('[data-testid="quickstart-step-1"]').text()).toContain('待完成')
    expect(wrapper.get('[data-testid="quickstart-step-1"]').text()).toContain('aof-hostd')

    // Clicking Step 2 New Project opens NewProjectDialog directly on Dashboard
    await wrapper.get('[data-testid="quickstart-step2-new-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('使用演示仓库')

    // Opening User Guide on Dashboard and clicking Discover opens LocalDiscoveryDialog in-place without leaving /
    await wrapper.get('[data-testid="topbar-user-guide-btn"]').trigger('click')
    await nextTick()
    await wrapper.get('[data-testid="guide-action-discover"]').trigger('click')
    await flushPromises()
    expect(userGuideOpen.value).toBe(false)
    expect(router.currentRoute.value.path).toBe('/')
    expect(wrapper.text()).toContain('前往配置本地宿主机')

    // Reopening discovery from User Guide while already on /projects?discover=1 (after dismissing dialog) works cleanly
    await router.push({ path: '/projects', query: { discover: '1' } })
    await flushPromises()
    expect(wrapper.text()).toContain('前往配置本地宿主机')
    wrapper.findComponent({ name: 'LocalDiscoveryDialog' }).vm.$emit('update:modelValue', false)
    await nextTick()
    expect(wrapper.text()).not.toContain('前往配置本地宿主机')
    await wrapper.get('[data-testid="topbar-user-guide-btn"]').trigger('click')
    await nextTick()
    await wrapper.get('[data-testid="guide-action-discover"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('前往配置本地宿主机')
  })

  it('reflects live Desktop workspace state in QuickStartChecklist, persists dismissal, and reopens via User Guide', async () => {
    let hasRoot = false
    let hasProject = false
    let ciRunning = false

    const invoke = vi.fn(async (cmd: string, args?: Record<string, unknown>) => {
      if (cmd === 'desktop_get_status') {
        return {
          pipe_path: '\\\\.\\pipe\\agentopsflow-test',
          data_dir: 'C:\\Users\\demo\\AppData\\Local\\AgentOpsFlow',
          workspace_id: 'ws-desktop',
          host_id: 'host-desktop-1',
          hostd_running: true,
          sidecar_mode: 'bundled',
          http_url: null,
          ci_stack_running: ciRunning,
          desktop_exe: 'C:\\Program Files\\AgentOpsFlow\\AgentOpsFlow.exe',
        }
      }
      if (cmd === 'desktop_ci_preflight') {
        return {
          docker_installed: true,
          docker_version: 'Docker 29.0',
          docker_running: true,
          docker_desktop_exe: null,
          winget_available: true,
          ci_stack_running: ciRunning,
          jenkins_healthy: ciRunning,
          jenkins_url: 'http://127.0.0.1:18080',
          state: ciRunning ? 'RUNNING_HEALTHY' : 'READY_TO_START',
          detail: 'ok',
        }
      }
      if (cmd === 'desktop_api_request') {
        const path = String(args?.path ?? '')
        if (path === '/api/v1/system/health') {
          return { status: 200, headers: { 'content-type': 'application/json' }, body_b64: toB64('{"status":"ok"}') }
        }
        if (path === '/api/v1/system/dependencies') {
          const items = [{ name: 'jenkins', status: ciRunning ? 'UP' : 'UNCONFIGURED', checked_at: '2026-12-26T00:00:00Z' }]
          return { status: 200, headers: { 'content-type': 'application/json' }, body_b64: toB64(JSON.stringify({ items })) }
        }
        if (path === '/api/v1/local-workspace/hosts') {
          const hosts = [{ id: 'host-desktop-1', name: 'WIN-desktop', os_family: 'WINDOWS', status: 'ONLINE', version_no: 1 }]
          return { status: 200, headers: { 'content-type': 'application/json' }, body_b64: toB64(JSON.stringify(hosts)) }
        }
        if (path === '/api/v1/local-workspace/hosts/host-desktop-1/roots') {
          const roots = hasRoot
            ? [{ id: 'root-1', host_id: 'host-desktop-1', opaque_root_key: 'work', display_label: 'Work', revoked_at: null, version_no: 1 }]
            : []
          return { status: 200, headers: { 'content-type': 'application/json' }, body_b64: toB64(JSON.stringify(roots)) }
        }
        if (path === '/api/v1/local-workspace/projects/summary') {
          const summaries = hasProject
            ? [{
                project_id: 'proj-1',
                host_name: 'WIN-desktop',
                host_status: 'ONLINE',
                total_services: 2,
                confirmed_services: 2,
                running_services: 1,
                healthy_services: 1,
                unhealthy_services: 0,
                unknown_services: 0,
                overall_status: 'PARTIAL',
                active_endpoints: ['http://127.0.0.1:5173'],
              }]
            : []
          return { status: 200, headers: { 'content-type': 'application/json' }, body_b64: toB64(JSON.stringify(summaries)) }
        }
        if (path.startsWith('/api/v1/projects')) {
          const items = hasProject
            ? [{
                id: 'proj-1',
                slug: 'my-local-app',
                name: 'My Local App',
                provider: null,
                repository_url: null,
                default_branch: null,
                credential_id: null,
                source_kind: 'LOCAL_ONLY',
                status: 'ACTIVE',
                version_no: 1,
              }]
            : []
          return {
            status: 200,
            headers: { 'content-type': 'application/json' },
            body_b64: toB64(JSON.stringify({ items, total: items.length, page: 1, page_size: 100 })),
          }
        }
      }
      return { status: 200, headers: {}, body_b64: '' }
    })
    window.__TAURI__ = { core: { invoke: invoke as never } }

    const pinia = createPinia()
    useSession(pinia).start('jwt-desktop', 'ws-desktop', '2099-01-01T00:00:00Z')
    const router = makeTestRouter()
    await router.push('/')
    await router.isReady()

    const wrapper = mount(App, {
      global: {
        plugins: [pinia, router, ElementPlus],
        stubs: { ElDrawer: overlayStub, ElDialog: overlayStub },
      },
    })
    wrappers.push(wrapper)
    await flushPromises()

    // Fresh Desktop state: host ONLINE, 0 roots, 0 projects -> 0/2, Host Ready, Optional step 3
    expect(wrapper.get('[data-testid="quickstart-progress"]').text()).toBe('0/2')
    expect(wrapper.get('[data-testid="quickstart-step-1"]').text()).toContain('宿主就绪')
    expect(wrapper.get('[data-testid="quickstart-step-2"]').text()).toContain('待完成')
    expect(wrapper.get('[data-testid="quickstart-step-3"]').text()).toContain('按需可选')
    expect(wrapper.get('[data-testid="quickstart-mental-model"]').text()).toContain('无需 Docker')

    // Clicking Step 3 CI button on Desktop opens CiEngineDialog directly
    await wrapper.get('[data-testid="quickstart-step3-ci-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="ci-engine-dialog"]').exists()).toBe(true)

    // Dismiss Quick-Start checklist -> persisted to localStorage and removed from Dashboard
    await wrapper.get('[data-testid="quickstart-dismiss-btn"]').trigger('click')
    await nextTick()
    expect(localStorage.getItem(QUICK_START_DISMISSED_KEY)).toBe('1')
    expect(wrapper.find('[data-testid="quickstart-checklist"]').exists()).toBe(false)

    // Open User Guide -> shows restore banner -> click restores checklist live!
    await wrapper.get('[data-testid="topbar-user-guide-btn"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="guide-restore-quickstart-banner"]').exists()).toBe(true)
    await wrapper.get('[data-testid="guide-restore-quickstart-btn"]').trigger('click')
    await nextTick()
    expect(userGuideOpen.value).toBe(false)
    expect(localStorage.getItem(QUICK_START_DISMISSED_KEY)).toBeNull()
    expect(wrapper.find('[data-testid="quickstart-checklist"]').exists()).toBe(true)

    // Now simulate live workspace completion: 1 authorized root + 1 active local project + CI running
    hasRoot = true
    hasProject = true
    ciRunning = true
    window.dispatchEvent(new CustomEvent('aof:ci-status-changed'))
    await flushPromises()
    await wrapper.findAll('button').find(b => b.text().includes('刷新'))!.trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-testid="quickstart-progress"]').text()).toBe('2/2')
    expect(wrapper.get('[data-testid="quickstart-step-1"]').text()).toContain('已完成')
    expect(wrapper.get('[data-testid="quickstart-step-1"]').text()).toContain('1 个授权目录')
    expect(wrapper.get('[data-testid="quickstart-step-2"]').text()).toContain('已完成')
    expect(wrapper.get('[data-testid="quickstart-step-2"]').text()).toContain('1 个活跃项目')
    expect(wrapper.get('[data-testid="quickstart-step-3"]').text()).toContain('已启用')
  })
})
