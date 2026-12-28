import { flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { afterEach, describe, expect, it, vi } from 'vitest'
import ElementPlus from 'element-plus'
import { useApi } from '../api'
import { desktopFetch, isDesktopRuntime } from '../desktop'
import { readFrames } from '../sse'
import { makeRouter } from '../router'
import { useSession } from '../session'
import AccountLoginPanel from '../components/AccountLoginPanel.vue'
import AgentTokensPanel from '../components/AgentTokensPanel.vue'
import CiEngineDialog from '../components/CiEngineDialog.vue'
import LocalDiscoveryDialog from '../components/LocalDiscoveryDialog.vue'
import LocalHostsPanel from '../components/LocalHostsPanel.vue'
import Login from '../pages/Login.vue'
import Settings from '../pages/Settings.vue'

function toB64(text: string): string {
  return btoa(unescape(encodeURIComponent(text)))
}

describe('v1.8 Tauri 2 zero-port Desktop Transport & UX', () => {
  afterEach(() => {
    delete window.__TAURI__
    sessionStorage.clear()
    localStorage.clear()
    vi.restoreAllMocks()
  })

  it('routes useApi() JSON requests and SSE streams over Tauri IPC with zero fetch() calls', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch')
    const listeners = new Map<string, (ev: { payload: unknown }) => void>()
    const invoke = vi.fn(async (cmd: string, args?: Record<string, unknown>) => {
      if (cmd === 'desktop_api_request') {
        expect(args?.path).toBe('/api/v1/system/health')
        return {
          status: 200,
          headers: { 'content-type': 'application/json' },
          body_b64: toB64(JSON.stringify({ status: 'ok' })),
        }
      }
      if (cmd === 'desktop_sse_open') {
        const sid = String(args?.streamId)
        const emit = listeners.get(`aof-sse-${sid}`)
        queueMicrotask(() => {
          emit?.({ payload: { type: 'headers', status: 200, headers: { 'content-type': 'text/event-stream' } } })
          emit?.({ payload: { type: 'chunk', data_b64: toB64('id: 1\nevent: log\ndata: {"line":"hello"}\n\n') } })
          emit?.({ payload: { type: 'end' } })
        })
        return null
      }
      return null
    })
    window.__TAURI__ = {
      core: { invoke: invoke as never },
      event: {
        listen: async (event, handler) => {
          listeners.set(event, handler as (ev: { payload: unknown }) => void)
          return () => listeners.delete(event)
        },
      },
    }

    expect(isDesktopRuntime()).toBe(true)
    const pinia = createPinia()
    useSession(pinia).start('tok-1', 'ws-1', '2099-01-01T00:00:00Z')
    const api = useApi()
    const health = await api.json<{ status: string }>('/system/health')
    expect(health).toEqual({ status: 'ok' })
    expect(fetchSpy).not.toHaveBeenCalled()

    const sseResp = await desktopFetch('/api/v1/runs/r1/logs/stream', {
      method: 'GET',
      headers: new Headers({ Accept: 'text/event-stream' }),
    })
    expect(sseResp.status).toBe(200)
    const frames = []
    for await (const frame of readFrames(sseResp.body!)) {
      frames.push(frame)
    }
    expect(frames).toHaveLength(1)
    expect(frames[0].id).toBe('1')
    expect(JSON.parse(frames[0].data)).toEqual({ line: 'hello' })
  })

  it('keeps Desktop auto-login OFF by default, supports opt-in passwordless/remember-user, AccountLoginPanel, and 1-click MCP install', async () => {
    localStorage.setItem('aof.locale', 'en-US')
    const invoke = vi.fn(async (cmd: string, args?: Record<string, unknown>) => {
      if (cmd === 'desktop_bootstrap_session') {
        return {
          workspace_id: 'ws-desktop',
          access_token: 'jwt-desktop',
          expires_at: '2099-01-01T00:00:00Z',
        }
      }
      if (cmd === 'desktop_api_request') {
        if (args?.method === 'GET' && args?.path === '/api/v1/auth/bootstrap-context') {
          return {
            status: 200,
            headers: { 'content-type': 'application/json' },
            body_b64: toB64(JSON.stringify({ single_workspace_id: 'ws-desktop', single_workspace_name: 'Default' })),
          }
        }
        if (args?.method === 'POST' && args?.path === '/api/v1/auth/password') {
          return { status: 200, headers: { 'content-type': 'application/json' }, body_b64: toB64('{"updated":true}') }
        }
        if (args?.method === 'GET' && args?.path === '/api/v1/agent-tokens') {
          return { status: 200, headers: { 'content-type': 'application/json' }, body_b64: toB64('[]') }
        }
        if (args?.method === 'POST' && args?.path === '/api/v1/agent-tokens') {
          return {
            status: 201,
            headers: { 'content-type': 'application/json' },
            body_b64: toB64(
              JSON.stringify({
                id: 't1',
                created_at: '2026-12-25T12:00:00Z',
                workspace_id: 'ws-desktop',
                created_by_user_id: 'u1',
                name: 'Antigravity',
                role: 'operator',
                token_prefix: 'aof_tok_1234',
                expires_at: null,
                last_used_at: null,
                revoked_at: null,
                token: 'aof_tok_zero_port_secret',
              }),
            ),
          }
        }
      }
      if (cmd === 'desktop_install_mcp_config') {
        return {
          client: String(args?.client),
          config_path: 'C:\\Users\\demo\\.gemini\\config\\mcp_config.json',
          pipe_path: '\\\\.\\pipe\\agentopsflow-test',
        }
      }
      return { status: 200, headers: {}, body_b64: '' }
    })
    window.__TAURI__ = { core: { invoke: invoke as never } }

    // 1. Fresh launch: auto-login is OFF by default -> stays on Login page!
    const pinia = createPinia()
    const router = makeRouter(pinia)
    await router.push('/login')
    await router.isReady()
    const pushSpy = vi.spyOn(router, 'replace').mockResolvedValue(undefined)

    const loginView = mount(Login, { global: { plugins: [pinia, router, ElementPlus] } })
    await flushPromises()
    expect(useSession(pinia).token).toBe('')
    expect(invoke).not.toHaveBeenCalledWith('desktop_bootstrap_session')

    // 2. User opts into Remember username + Auto sign-in on this PC and clicks Quick Passwordless Sign-In
    await loginView.get('[data-testid="remember-username-checkbox"] input').setValue(true)
    await loginView.get('[data-testid="desktop-auto-login-checkbox"] input').setValue(true)
    await loginView.get('[data-testid="desktop-passwordless-btn"]').trigger('click')
    await flushPromises()
    expect(useSession(pinia).token).toBe('jwt-desktop')
    expect(useSession(pinia).workspace).toBe('ws-desktop')
    expect(localStorage.getItem('aof.desktop.auto_login')).toBe('1')
    expect(localStorage.getItem('aof.login.saved_username')).toBe('admin')
    expect(pushSpy).toHaveBeenCalledWith('/')

    // 3. Subsequent launch WITH opt-in enabled auto-signs in cleanly
    const pinia2 = createPinia()
    const router2 = makeRouter(pinia2)
    await router2.push('/login')
    await router2.isReady()
    const pushSpy2 = vi.spyOn(router2, 'replace').mockResolvedValue(undefined)
    mount(Login, { global: { plugins: [pinia2, router2, ElementPlus] } })
    await flushPromises()
    expect(useSession(pinia2).token).toBe('jwt-desktop')
    expect(pushSpy2).toHaveBeenCalledWith('/')

    // 4. AccountLoginPanel changes password and automatically disables auto-login
    const acct = mount(AccountLoginPanel, { global: { plugins: [pinia, router, ElementPlus] } })
    await flushPromises()
    const pwInputs = acct.findAll('input[type="password"]')
    await pwInputs[1].setValue('CustomPass!2026')
    await pwInputs[2].setValue('CustomPass!2026')
    await acct.get('[data-testid="change-password-form"]').trigger('submit')
    await flushPromises()
    expect(acct.get('[data-testid="password-updated-banner"]').text()).toContain('Local admin password updated')
    expect(localStorage.getItem('aof.desktop.auto_login')).toBeNull()

    const panel = mount(AgentTokensPanel, { global: { plugins: [pinia, router, ElementPlus] } })
    await flushPromises()
    expect(panel.text()).toContain('--pipe auto')

    const newBtn = panel.findAll('button').find((b) => b.text().includes('New Agent Token'))
    await newBtn!.trigger('click')
    await flushPromises()
    const input = panel.find('input')
    await input.setValue('Antigravity')
    await panel.get('[data-testid="agent-token-form"]').trigger('submit')
    await flushPromises()

    expect(panel.find('[data-testid="desktop-mcp-oneclick"]').exists()).toBe(true)
    const agyBtn = panel.findAll('button').find((b) => b.text().includes('Install into Antigravity'))
    await agyBtn!.trigger('click')
    await flushPromises()
    expect(invoke).toHaveBeenCalledWith('desktop_install_mcp_config', {
      client: 'antigravity',
      token: 'aof_tok_zero_port_secret',
    })
    expect(panel.get('[data-testid="desktop-mcp-installed"]').text()).toContain('mcp_config.json')
  })

  it('picks a local folder via native dialog and auto-registers root on built-in Desktop host', async () => {
    localStorage.setItem('aof.locale', 'en-US')
    const hostsPayload = [
      {
        id: 'host-desktop-1',
        name: 'WIN-DEV-desktop',
        os_family: 'WINDOWS',
        status: 'ONLINE',
        last_seen_at: '2026-12-26T01:00:00Z',
        version_no: 1,
      },
    ]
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
          ci_stack_running: false,
          desktop_exe: 'C:\\Program Files\\AgentOpsFlow\\AgentOpsFlow.exe',
        }
      }
      if (cmd === 'desktop_pick_folder') {
        return 'D:\\Work\\My Sample App'
      }
      if (cmd === 'desktop_register_host_root') {
        return { key: String(args?.key), path: String(args?.path), hostd_restarted: true }
      }
      if (cmd === 'desktop_api_request') {
        if (args?.method === 'GET' && args?.path === '/api/v1/local-workspace/hosts') {
          return { status: 200, headers: { 'content-type': 'application/json' }, body_b64: toB64(JSON.stringify(hostsPayload)) }
        }
        if (args?.method === 'GET' && String(args?.path).endsWith('/roots')) {
          return { status: 200, headers: { 'content-type': 'application/json' }, body_b64: toB64('[]') }
        }
        if (args?.method === 'POST' && String(args?.path).endsWith('/roots')) {
          return {
            status: 201,
            headers: { 'content-type': 'application/json' },
            body_b64: toB64(
              JSON.stringify({
                id: 'root-1',
                host_id: 'host-desktop-1',
                opaque_root_key: 'my-sample-app',
                display_label: 'My Sample App',
                revoked_at: null,
                version_no: 1,
              }),
            ),
          }
        }
      }
      return { status: 200, headers: {}, body_b64: '' }
    })
    window.__TAURI__ = { core: { invoke: invoke as never } }

    const pinia = createPinia()
    useSession(pinia).start('jwt-desktop', 'ws-desktop', '2099-01-01T00:00:00Z')
    const router = makeRouter(pinia)
    const panel = mount(LocalHostsPanel, { global: { plugins: [pinia, router, ElementPlus] } })
    await flushPromises()

    expect(panel.find('[data-testid="desktop-builtin-host-tag"]').exists()).toBe(true)
    const addBtn = panel.findAll('button').find((b) => b.text().includes('Add Authorized Directory'))
    await addBtn!.trigger('click')
    await flushPromises()

    const browseBtn = panel.get('[data-testid="desktop-pick-folder-btn"]')
    await browseBtn.trigger('click')
    await flushPromises()

    expect(panel.get('[data-testid="desktop-picked-folder-path"]').text()).toBe('D:\\Work\\My Sample App')
    const form = panel.find('.el-dialog form')
    await form.trigger('submit')
    await flushPromises()

    expect(invoke).toHaveBeenCalledWith('desktop_register_host_root', {
      key: 'my-sample-app',
      path: 'D:\\Work\\My Sample App',
    })
    expect(panel.get('[data-testid="root-cli-callout"]').text()).toContain(
      'Authorized directory registered on built-in Desktop host',
    )
  })

  it('guides Docker setup and one-click starts/auto-configures built-in CI Engine in CiEngineDialog', async () => {
    localStorage.setItem('aof.locale', 'en-US')
    let preflightState: 'NO_DOCKER' | 'READY_TO_START' | 'RUNNING_HEALTHY' = 'NO_DOCKER'
    const invoke = vi.fn(async (cmd: string, args?: Record<string, unknown>) => {
      if (cmd === 'desktop_ci_preflight') {
        if (preflightState === 'NO_DOCKER') {
          return {
            docker_installed: false,
            docker_version: null,
            docker_running: false,
            docker_desktop_exe: null,
            winget_available: true,
            ci_stack_running: false,
            jenkins_healthy: false,
            jenkins_url: 'http://127.0.0.1:18080',
            state: 'NO_DOCKER',
            detail: 'Docker Desktop not installed',
          }
        }
        return {
          docker_installed: true,
          docker_version: 'Docker version 29.9.2',
          docker_running: true,
          docker_desktop_exe: 'C:\\Program Files\\Docker\\Docker\\Docker Desktop.exe',
          winget_available: true,
          ci_stack_running: preflightState === 'RUNNING_HEALTHY',
          jenkins_healthy: preflightState === 'RUNNING_HEALTHY',
          jenkins_url: 'http://127.0.0.1:18080',
          state: preflightState,
          detail: 'ok',
        }
      }
      if (cmd === 'desktop_install_docker_winget') {
        return 'Opened winget'
      }
      if (cmd === 'desktop_control_ci_stack') {
        expect(args?.action).toBe('start')
        expect(args?.accessToken).toBe('jwt-desktop')
        expect(args?.workspaceId).toBe('ws-desktop')
        preflightState = 'RUNNING_HEALTHY'
        return {
          running: true,
          healthy: true,
          auto_configured: true,
          jenkins_url: 'http://127.0.0.1:18080',
          message: 'started',
        }
      }
      return null
    })
    window.__TAURI__ = { core: { invoke: invoke as never } }

    const pinia = createPinia()
    useSession(pinia).start('jwt-desktop', 'ws-desktop', '2099-01-01T00:00:00Z')
    const wrapper = mount(CiEngineDialog, {
      props: { open: true },
      global: { plugins: [pinia, ElementPlus] },
    })
    await flushPromises()
    expect(wrapper.find('[data-testid="ci-install-winget-btn"]').exists()).toBe(true)
    await wrapper.get('[data-testid="ci-install-winget-btn"]').trigger('click')
    await flushPromises()
    expect(invoke).toHaveBeenCalledWith('desktop_install_docker_winget')

    preflightState = 'READY_TO_START'
    await wrapper.get('[data-testid="ci-recheck-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="ci-start-btn"]').exists()).toBe(true)

    await wrapper.get('[data-testid="ci-start-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="ci-feedback-banner"]').text()).toContain('auto-configured')
    expect(wrapper.find('[data-testid="ci-stop-btn"]').exists()).toBe(true)
  })

  it('allows adding a trusted folder directly inside LocalDiscoveryDialog when Desktop host has no roots yet', async () => {
    localStorage.setItem('aof.locale', 'en-US')
    localStorage.setItem('aof.discoveryMode', 'browse')
    const hostsPayload = [
      {
        id: 'host-desktop-1',
        name: 'WIN-DEV-desktop',
        os_family: 'WINDOWS',
        status: 'ONLINE',
        last_seen_at: '2026-12-26T01:00:00Z',
        version_no: 1,
      },
    ]
    const rootsState: Array<Record<string, unknown>> = [
      {
        id: 'root-old-revoked',
        host_id: 'host-desktop-1',
        opaque_root_key: 'local-root',
        display_label: 'Old Revoked',
        revoked_at: '2026-12-25T00:00:00Z',
        version_no: 2,
      },
    ]
    const callOrder: string[] = []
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
          ci_stack_running: false,
          desktop_exe: 'C:\\Program Files\\AgentOpsFlow\\AgentOpsFlow.exe',
        }
      }
      if (cmd === 'desktop_pick_folder') {
        callOrder.push('pick')
        return 'D:\\我的项目'
      }
      if (cmd === 'desktop_register_host_root') {
        callOrder.push(`hostd-add:${String(args?.key)}`)
        return { key: String(args?.key), path: String(args?.path), hostd_restarted: true }
      }
      if (cmd === 'desktop_api_request') {
        if (args?.method === 'GET' && args?.path === '/api/v1/local-workspace/hosts') {
          return { status: 200, headers: { 'content-type': 'application/json' }, body_b64: toB64(JSON.stringify(hostsPayload)) }
        }
        if (args?.method === 'GET' && args?.path === '/api/v1/local-workspace/hosts/host-desktop-1/roots') {
          return { status: 200, headers: { 'content-type': 'application/json' }, body_b64: toB64(JSON.stringify(rootsState)) }
        }
        if (args?.method === 'POST' && args?.path === '/api/v1/local-workspace/hosts/host-desktop-1/roots') {
          const decoded = JSON.parse(decodeURIComponent(escape(atob(String(args?.bodyB64 || '')))))
          callOrder.push(`cp-post:${decoded.opaque_root_key}`)
          const created = {
            id: 'root-new-1',
            host_id: 'host-desktop-1',
            opaque_root_key: decoded.opaque_root_key,
            display_label: decoded.display_label,
            revoked_at: null,
            version_no: 1,
          }
          rootsState.push(created)
          return { status: 201, headers: { 'content-type': 'application/json' }, body_b64: toB64(JSON.stringify(created)) }
        }
        if (args?.method === 'POST' && args?.path === '/api/v1/local-workspace/roots/root-new-1/discover') {
          return {
            status: 202,
            headers: { 'content-type': 'application/json' },
            body_b64: toB64(JSON.stringify({
              id: 'cmd-browse-1',
              status: 'SUCCEEDED',
              result_json: { relative_path: '.', directory_role: 'CONTAINER', entries: [{ name: 'demo-app', relative_path: 'demo-app', has_git: true, has_children: true }] },
            })),
          }
        }
        if (args?.method === 'POST' && args?.path === '/api/v1/local-workspace/roots/root-new-1/check-conflicts') {
          return { status: 200, headers: { 'content-type': 'application/json' }, body_b64: toB64(JSON.stringify({ statuses: {} })) }
        }
      }
      return { status: 200, headers: {}, body_b64: '' }
    })
    window.__TAURI__ = { core: { invoke: invoke as never } }

    const pinia = createPinia()
    useSession(pinia).start('jwt-desktop', 'ws-desktop', '2099-01-01T00:00:00Z')
    const router = makeRouter(pinia)
    const overlay = {
      props: ['modelValue'],
      template: '<div v-if="modelValue"><slot /><slot name="footer" /></div>',
    }
    const wrapper = mount(LocalDiscoveryDialog, {
      props: { modelValue: true, existingProjects: [] },
      global: { plugins: [pinia, router, ElementPlus], stubs: { ElDialog: overlay } },
    })
    await flushPromises()

    expect(wrapper.find('[data-testid="empty-roots-guidance"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="discovery-add-folder-btn"]').exists()).toBe(true)

    await wrapper.get('[data-testid="empty-add-folder-btn"]').trigger('click')
    await flushPromises()

    // Registers on hostd FIRST, avoids colliding with revoked 'local-root' -> uses 'local-root-2',
    // then creates CP root, auto-selects it, and immediately browses the newly authorized folder.
    expect(callOrder).toEqual(['pick', 'hostd-add:local-root-2', 'cp-post:local-root-2'])
    expect(wrapper.find('[data-testid="empty-roots-guidance"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('demo-app')
  })

  it('surfaces UNSAFE_ROOT without polluting Control Plane and rolls back hostd root on Control Plane failure', async () => {
    localStorage.setItem('aof.locale', 'en-US')
    const hostsPayload = [
      {
        id: 'host-desktop-1',
        name: 'WIN-DEV-desktop',
        os_family: 'WINDOWS',
        status: 'ONLINE',
        last_seen_at: '2026-12-26T01:00:00Z',
        version_no: 1,
      },
    ]
    let mode: 'unsafe' | 'cp-fail' = 'unsafe'
    let cpPostCalls = 0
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
          ci_stack_running: false,
          desktop_exe: 'C:\\Program Files\\AgentOpsFlow\\AgentOpsFlow.exe',
        }
      }
      if (cmd === 'desktop_pick_folder') {
        return mode === 'unsafe' ? 'D:\\' : 'D:\\Work\\DemoApp'
      }
      if (cmd === 'desktop_register_host_root') {
        if (mode === 'unsafe') {
          throw 'aof-hostd failed: Traceback...\nValueError: UNSAFE_ROOT'
        }
        return { key: String(args?.key), path: String(args?.path), hostd_restarted: true }
      }
      if (cmd === 'desktop_unregister_host_root') {
        return { key: String(args?.key), path: '', hostd_restarted: true }
      }
      if (cmd === 'desktop_api_request') {
        if (args?.method === 'GET' && args?.path === '/api/v1/local-workspace/hosts') {
          return { status: 200, headers: { 'content-type': 'application/json' }, body_b64: toB64(JSON.stringify(hostsPayload)) }
        }
        if (args?.method === 'GET' && String(args?.path).endsWith('/roots')) {
          return { status: 200, headers: { 'content-type': 'application/json' }, body_b64: toB64('[]') }
        }
        if (args?.method === 'POST' && String(args?.path).endsWith('/roots')) {
          cpPostCalls += 1
          return {
            status: 409,
            headers: { 'content-type': 'application/json' },
            body_b64: toB64(JSON.stringify({ error: { code: 'CONFLICT', message: 'Root key conflict' } })),
          }
        }
      }
      return { status: 200, headers: {}, body_b64: '' }
    })
    window.__TAURI__ = { core: { invoke: invoke as never } }

    const pinia = createPinia()
    useSession(pinia).start('jwt-desktop', 'ws-desktop', '2099-01-01T00:00:00Z')
    const router = makeRouter(pinia)
    const overlay = {
      props: ['modelValue'],
      template: '<div v-if="modelValue"><slot /><slot name="footer" /></div>',
    }
    const wrapper = mount(LocalDiscoveryDialog, {
      props: { modelValue: true, existingProjects: [] },
      global: { plugins: [pinia, router, ElementPlus], stubs: { ElDialog: overlay } },
    })
    await flushPromises()

    // Case 1: Picking drive root D:\ fails in hostd -> CP POST is never called, clear UNSAFE_ROOT shown
    await wrapper.get('[data-testid="empty-add-folder-btn"]').trigger('click')
    await flushPromises()
    expect(cpPostCalls).toBe(0)
    expect(wrapper.find('[role="alert"]').text()).toContain('UNSAFE_ROOT')

    // Case 2: hostd succeeds, CP POST returns 409 -> hostd root is rolled back via desktop_unregister_host_root
    mode = 'cp-fail'
    await wrapper.get('[data-testid="empty-add-folder-btn"]').trigger('click')
    await flushPromises()
    expect(cpPostCalls).toBe(1)
    expect(invoke).toHaveBeenCalledWith('desktop_unregister_host_root', { key: 'demoapp' })
    expect(wrapper.find('[role="alert"]').text()).toContain('CONFLICT')
  })

  it('guides Web users with empty roots directly to Settings?section=local-hosts and activates that section', async () => {
    localStorage.setItem('aof.locale', 'en-US')
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = typeof input === 'string' ? input : input.toString()
      if (url.endsWith('/api/v1/local-workspace/hosts')) {
        return Response.json([
          { id: 'host-web-1', name: 'remote-win', os_family: 'WINDOWS', status: 'ONLINE', last_seen_at: '2026-12-26T01:00:00Z', version_no: 1 },
        ])
      }
      if (url.endsWith('/api/v1/local-workspace/hosts/host-web-1/roots')) {
        return Response.json([])
      }
      if (url.endsWith('/api/v1/settings/jenkins')) return Response.json({ url: null, credential_id: null })
      if (url.endsWith('/api/v1/settings/models')) return Response.json({ endpoint: null, model: null, credential_id: null, profiles: [] })
      if (url.endsWith('/api/v1/system/dependencies')) return Response.json({ items: [] })
      if (url.includes('/api/v1/credentials')) return Response.json({ items: [], total: 0, page: 1, page_size: 100 })
      if (url.includes('/api/v1/audit-entries')) return Response.json({ items: [], total: 0, page: 1, page_size: 20 })
      return Response.json({})
    })

    const pinia = createPinia()
    useSession(pinia).start('jwt-web', 'ws-web', '2099-01-01T00:00:00Z')
    const router = makeRouter(pinia)
    await router.push('/projects')
    await router.isReady()
    const overlay = {
      props: ['modelValue'],
      template: '<div v-if="modelValue"><slot /><slot name="footer" /></div>',
    }
    const wrapper = mount(LocalDiscoveryDialog, {
      props: { modelValue: true, existingProjects: [] },
      global: { plugins: [pinia, router, ElementPlus], stubs: { ElDialog: overlay } },
    })
    await flushPromises()

    expect(wrapper.find('[data-testid="empty-roots-guidance"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="empty-add-folder-btn"]').exists()).toBe(false)
    await wrapper.get('[data-testid="empty-go-settings-btn"]').trigger('click')
    await flushPromises()

    expect(router.currentRoute.value.path).toBe('/settings')
    expect(router.currentRoute.value.query.section).toBe('local-hosts')

    const settings = mount(Settings, { global: { plugins: [pinia, router, ElementPlus] } })
    await flushPromises()
    expect(settings.find('.local-hosts').exists()).toBe(true)
    expect(fetchSpy).toHaveBeenCalled()
  })
})
