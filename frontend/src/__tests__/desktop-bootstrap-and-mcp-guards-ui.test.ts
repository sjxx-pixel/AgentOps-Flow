import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { setUnauthorizedHandler, useApi } from '../api'
import {
  desktopFetch,
  setDesktopAutoLogin,
} from '../desktop'
import { locale } from '../i18n'
import { makeRouter } from '../router'
import { useSession } from '../session'
import App from '../App.vue'
import AccountLoginPanel from '../components/AccountLoginPanel.vue'
import AgentTokensPanel from '../components/AgentTokensPanel.vue'
import LocalDiscoveryDialog from '../components/LocalDiscoveryDialog.vue'
import LocalHostsPanel from '../components/LocalHostsPanel.vue'
import NewProjectDialog from '../components/NewProjectDialog.vue'
import ProjectContextDrawer from '../components/ProjectContextDrawer.vue'
import Knowledge from '../pages/Knowledge.vue'
import Login from '../pages/Login.vue'
import ProjectDetail from '../pages/ProjectDetail.vue'
import Settings from '../pages/Settings.vue'

function toB64(text: string): string {
  return btoa(unescape(encodeURIComponent(text)))
}

const overlayStub = {
  props: ['modelValue'],
  emits: ['update:modelValue', 'close'],
  template: '<div v-if="modelValue"><slot /><slot name="footer" /></div>',
}

const wrappers: VueWrapper[] = []

function walkVueFiles(dir: string): string[] {
  const out: string[] = []
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name)
    if (entry.isDirectory()) out.push(...walkVueFiles(full))
    else if (entry.isFile() && entry.name.endsWith('.vue')) out.push(full)
  }
  return out
}

function kebabToPascal(tag: string): string {
  return tag
    .split('-')
    .map(part => part.slice(0, 1).toUpperCase() + part.slice(1))
    .join('')
}

beforeEach(() => {
  locale.value = 'en-US'
  localStorage.clear()
  sessionStorage.clear()
  delete window.__TAURI__
  setUnauthorizedHandler(null)
})

afterEach(() => {
  wrappers.splice(0).forEach(w => w.unmount())
  delete window.__TAURI__
  localStorage.clear()
  sessionStorage.clear()
  setUnauthorizedHandler(null)
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('v1.8 Frontend Bugfix Regression Suite (#6 / #11)', () => {
  it('P0 guard: every <el-*> tag used in any Vue template is registered in main.ts or imported locally', () => {
    const srcRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
    const mainSrc = fs.readFileSync(path.join(srcRoot, 'main.ts'), 'utf8')
    const arrayMatch = mainSrc.match(/for\s*\(\s*const\s+component\s+of\s*\[([\s\S]*?)\]\s*\)/)
    expect(arrayMatch).toBeTruthy()
    const globalComponents = new Set(
      arrayMatch![1]
        .split(/[\s,]+/)
        .map(s => s.trim())
        .filter(Boolean),
    )

    const missing: string[] = []
    for (const file of walkVueFiles(srcRoot)) {
      const content = fs.readFileSync(file, 'utf8')
      const templateMatch = content.match(/<template[^>]*>([\s\S]*)<\/template>/)
      if (!templateMatch) continue
      const scriptMatch = content.match(/<script[^>]*>([\s\S]*?)<\/script>/)
      const script = scriptMatch?.[1] ?? ''
      const tags = new Set(Array.from(templateMatch[1].matchAll(/<(el-[a-z0-9-]+)\b/g), m => m[1]))
      for (const tag of tags) {
        const pascal = kebabToPascal(tag)
        const locallyImported = new RegExp(`\\b${pascal}\\b`).test(script)
        if (!globalComponents.has(pascal) && !locallyImported) {
          missing.push(`${path.relative(srcRoot, file)}: <${tag}> (${pascal})`)
        }
      }
    }
    expect(missing).toEqual([])
  })

  it('P1: handles Desktop SSE HTTP 204 without hanging and avoids opening orphaned SSE streams on early abort', async () => {
    const listeners = new Map<string, (ev: { payload: unknown }) => void>()
    const pendingRef: { resolve: ((unlisten: () => void) => void) | null } = { resolve: null }
    const unlistenSpy = vi.fn()
    const invoke = vi.fn(async (cmd: string, args?: Record<string, unknown>) => {
      if (cmd === 'desktop_sse_open') {
        const sid = String(args?.streamId)
        const emit = listeners.get(`aof-sse-${sid}`)
        queueMicrotask(() => {
          emit?.({ payload: { type: 'headers', status: 204, headers: {} } })
        })
      }
      return null
    })

    let listenCount = 0
    window.__TAURI__ = {
      core: { invoke: invoke as never },
      event: {
        listen: async (event, handler) => {
          listenCount += 1
          if (listenCount === 1) {
            listeners.set(event, handler as (ev: { payload: unknown }) => void)
            return () => { listeners.delete(event) }
          }
          return await new Promise<() => void>(resolve => {
            pendingRef.resolve = resolve
          })
        },
      },
    }

    // 1. HTTP 204 resolves cleanly with null body (never throws Response 204 TypeError)
    const resp = await desktopFetch('/api/v1/runs/r-done/logs/stream', {
      method: 'GET',
      headers: new Headers({ Accept: 'text/event-stream' }),
    })
    expect(resp.status).toBe(204)
    expect(resp.body).toBeNull()

    // 2. Abort while event.listen is pending -> rejects with AbortError, immediately unlistens, never calls desktop_sse_open
    invoke.mockClear()
    const ac = new AbortController()
    const pending = desktopFetch('/api/v1/runs/r-abort/logs/stream', {
      method: 'GET',
      headers: new Headers({ Accept: 'text/event-stream' }),
      signal: ac.signal,
    })
    await Promise.resolve()
    ac.abort()
    await expect(pending).rejects.toMatchObject({ name: 'AbortError' })
    pendingRef.resolve?.(unlistenSpy)
    await flushPromises()
    expect(unlistenSpy).toHaveBeenCalledTimes(1)
    expect(invoke).not.toHaveBeenCalledWith('desktop_sse_open', expect.anything())
  })

  it('P1: intercepts HTTP 401 to end session & redirect to /login in Web mode, and deduplicates auto-login refresh in Desktop mode', async () => {
    // Web mode 401 -> session.end() + router.replace('/login?next=...')
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ error: { code: 'UNAUTHENTICATED', message: 'Expired' } }, { status: 401 })))
    const pinia = createPinia()
    useSession(pinia).start('expired-jwt', 'ws-1', '2099-01-01T00:00:00Z')
    const router = makeRouter(pinia)
    await router.push('/datasets')
    await router.isReady()

    await expect(useApi().json('/datasets')).rejects.toMatchObject({ status: 401, code: 'UNAUTHENTICATED' })
    await flushPromises()
    expect(useSession(pinia).token).toBe('')
    expect(router.currentRoute.value.path).toBe('/login')
    expect(router.currentRoute.value.query.next).toBe('/datasets')

    // Desktop mode with auto-login ON -> deduplicates concurrent 401 refreshes into 1 bootstrap call & retries cleanly
    let bootstrapCalls = 0
    const invoke = vi.fn(async (cmd: string, args?: Record<string, unknown>) => {
      if (cmd === 'desktop_bootstrap_session') {
        bootstrapCalls += 1
        return { workspace_id: 'ws-desk', access_token: 'fresh-jwt', expires_at: '2099-01-01T00:00:00Z' }
      }
      if (cmd === 'desktop_api_request') {
        const hdrs = (args?.headers ?? {}) as Record<string, string>
        const auth = hdrs.authorization ?? hdrs.Authorization ?? ''
        if (auth === 'Bearer fresh-jwt') {
          return { status: 200, headers: { 'content-type': 'application/json' }, body_b64: toB64('{"ok":true}') }
        }
        return {
          status: 401,
          headers: { 'content-type': 'application/json' },
          body_b64: toB64(JSON.stringify({ error: { code: 'UNAUTHENTICATED', message: 'Expired' } })),
        }
      }
      return null
    })
    window.__TAURI__ = { core: { invoke: invoke as never } }
    setDesktopAutoLogin(true)
    const pinia2 = createPinia()
    useSession(pinia2).start('stale-jwt', 'ws-desk', '2099-01-01T00:00:00Z')
    makeRouter(pinia2)

    const api2 = useApi()
    const [r1, r2] = await Promise.all([
      api2.json<{ ok: boolean }>('/system/dependencies'),
      api2.json<{ ok: boolean }>('/local-workspace/hosts'),
    ])
    expect(r1).toEqual({ ok: true })
    expect(r2).toEqual({ ok: true })
    expect(bootstrapCalls).toBe(1)
    expect(useSession(pinia2).token).toBe('fresh-jwt')

    // Wrong current_password on POST /auth/password keeps user signed in & shows in-form error (no logout/refresh)
    let authPasswordCalls = 0
    vi.stubGlobal('fetch', vi.fn(async () => {
      authPasswordCalls += 1
      return Response.json(
        { error: { code: 'UNAUTHENTICATED', message: 'Current password is incorrect' } },
        { status: 401 },
      )
    }))
    delete window.__TAURI__
    const pinia3 = createPinia()
    useSession(pinia3).start('valid-jwt', 'ws-1', '2099-01-01T00:00:00Z')
    const router3 = makeRouter(pinia3)
    await router3.push('/settings?section=account')
    await router3.isReady()

    const acctView = mount(AccountLoginPanel, { global: { plugins: [pinia3, router3, ElementPlus] } })
    wrappers.push(acctView)
    await flushPromises()
    const pwInputs = acctView.findAll('input[type="password"]')
    await pwInputs[0].setValue('WrongCurrentPass')
    await pwInputs[1].setValue('NewStrongPass!2026')
    await pwInputs[2].setValue('NewStrongPass!2026')
    await acctView.get('[data-testid="change-password-form"]').trigger('submit')
    await flushPromises()

    expect(authPasswordCalls).toBe(1)
    expect(useSession(pinia3).token).toBe('valid-jwt')
    expect(router3.currentRoute.value.path).toBe('/settings')
    expect(acctView.get('[role="alert"]').text()).toContain('Current password is incorrect')
  })

  it('P1: opens Port Conflict Resolver automatically when Start returns PORT_IN_USE_EXTERNAL', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: string | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString()
      if (url.endsWith('/projects/proj-pc')) {
        return Response.json({
          id: 'proj-pc', slug: 'proj-pc', name: 'Port Auto Proj',
          provider: null, repository_url: null, default_branch: null,
          credential_id: null, version_no: 1, status: 'ACTIVE', source_kind: 'LOCAL_ONLY',
        })
      }
      if (url.endsWith('/local-workspace/projects/proj-pc/workspace')) {
        return Response.json({
          project_id: 'proj-pc',
          local_runtime_logs_enabled: true,
          summary: {
            project_id: 'proj-pc', host_name: 'win-dev', host_status: 'ONLINE',
            total_services: 1, confirmed_services: 1, running_services: 0,
            healthy_services: 0, unhealthy_services: 0, unknown_services: 0,
            overall_status: 'STOPPED', active_endpoints: [],
          },
          bindings: [{
            binding: { id: 'b1', workspace_id: 'ws-1', version_no: 1, host_id: 'h1', authorized_root_id: 'r1', relative_path: 'app', project_id: 'proj-pc', discovery_digest: 'd'.repeat(64), local_stack_evidence_json: null },
            host_name: 'win-dev', host_status: 'ONLINE', host_os_family: 'WINDOWS',
            root_display_label: 'Work', root_revoked_at: null,
            services: [{
              service: {
                id: 'svc-1', workspace_id: 'ws-1', version_no: 1, binding_id: 'b1',
                name: 'api-svc', service_kind: 'BACKEND', relative_root: '.',
                launch_profile_json: { executable: 'python', args: ['-m', 'uvicorn', 'app:app'], port: 8000, shell: false },
                health_probe_json: { kind: 'HTTP', path: '/health', interval_seconds: 5, timeout_seconds: 2 },
                confirmed_by: 'admin', confirmed_at: '2026-12-26T00:00:00Z',
              },
              latest_runtime: null,
              port_override: { mode: 'CLI_FLAG', supported: true, reason_code: 'PORT_OVERRIDE_CLI_UVICORN', downstream_impact_hint: true },
            }],
          }],
        })
      }
      if (url.endsWith('/local-workspace/services/svc-1/start') && init?.method === 'POST') {
        return Response.json({ error: { code: 'PORT_IN_USE_EXTERNAL', message: 'Port 8000 occupied' } }, { status: 409 })
      }
      if (url.endsWith('/local-workspace/projects/proj-pc/check-ports') && init?.method === 'POST') {
        return Response.json([{
          id: 'cmd-1', status: 'SUCCEEDED',
          result_json: { mode: 'check_ports', bind_address: '127.0.0.1', ports: { '8000': { available: false, owner_kind: 'EXTERNAL', pid: 4321, process_name: 'nginx.exe', recommended_port: 8001 } } },
        }], { status: 202 })
      }
      return Response.json({ items: [], total: 0, page: 1, page_size: 100 })
    }))

    const pinia = createPinia()
    useSession(pinia).start('tok', 'ws-1', '2099-01-01T00:00:00Z')
    const router = makeRouter(pinia)
    await router.push('/projects/proj-pc')
    await router.isReady()

    const wrapper = mount(ProjectDetail, {
      props: { id: 'proj-pc' },
      global: { plugins: [pinia, router, ElementPlus], stubs: { ElDialog: overlayStub, ElDrawer: overlayStub } },
    })
    wrappers.push(wrapper)
    await flushPromises()

    // v1.9: LOCAL_ONLY readiness panel is unlocked directly for Source Snapshot pre-flight checks
    expect(wrapper.find('[data-testid="readiness-panel"]').exists()).toBe(true)

    // Clicking Start WITHOUT prior Check Ports receives 409 PORT_IN_USE_EXTERNAL -> auto-opens conflict resolver!
    const card = wrapper.get('[data-testid="service-card-api-svc"]')
    await card.findAll('button').find(b => b.text().includes('Start'))!.trigger('click')
    await flushPromises()

    const dlg = wrapper.get('[data-testid="port-conflict-dialog"]')
    expect(dlg.text()).toContain('nginx.exe')
    expect(dlg.text()).toContain(':8001')
  })

  it('P1/P2: guards Desktop 0-port URLs, surfaces MCP install errors, triggers desktop_ensure_hostd_ready, and distinguishes bootstrap errors', async () => {
    let bootstrapErr: string | null = 'Desktop auto-login failed with status 429'
    const invoke = vi.fn(async (cmd: string, args?: Record<string, unknown>) => {
      if (cmd === 'desktop_bootstrap_session') {
        if (bootstrapErr) throw bootstrapErr
        return { workspace_id: 'ws-desk', access_token: 'jwt-auto', expires_at: '2099-01-01T00:00:00Z' }
      }
      if (cmd === 'desktop_ensure_hostd_ready') return 'host-desktop-1'
      if (cmd === 'desktop_install_mcp_config') throw 'Malformed mcp_config.json at line 1'
      if (cmd === 'desktop_api_request') {
        const p = String(args?.path ?? '')
        if (p === '/api/v1/auth/bootstrap-context') {
          return { status: 200, headers: { 'content-type': 'application/json' }, body_b64: toB64('{"single_workspace_id":"ws-desk"}') }
        }
        if (p === '/api/v1/auth/login') {
          return { status: 200, headers: { 'content-type': 'application/json' }, body_b64: toB64('{"access_token":"jwt-pw","expires_at":"2099-01-01T00:00:00Z"}') }
        }
        if (p === '/api/v1/agent-tokens' && args?.method === 'GET') {
          return { status: 200, headers: { 'content-type': 'application/json' }, body_b64: toB64('[]') }
        }
        if (p === '/api/v1/agent-tokens' && args?.method === 'POST') {
          return {
            status: 201,
            headers: { 'content-type': 'application/json' },
            body_b64: toB64(JSON.stringify({
              id: 't1', created_at: '2026-12-26T00:00:00Z', workspace_id: 'ws-desk',
              created_by_user_id: 'u1', name: 'Cursor', role: 'operator',
              token_prefix: 'aof_tok_1234', expires_at: null, last_used_at: null,
              revoked_at: null, token: 'aof_tok_secret',
            })),
          }
        }
        if (p === '/api/v1/projects/p-git') {
          return {
            status: 200,
            headers: { 'content-type': 'application/json' },
            body_b64: toB64(JSON.stringify({
              id: 'p-git', slug: 'p-git', name: 'Git App', provider: 'github',
              repository_url: 'https://github.com/org/repo', default_branch: 'main',
              credential_id: null, version_no: 1, status: 'ACTIVE', source_kind: 'GIT_BOUND',
            })),
          }
        }
        if (p === '/api/v1/projects/p-git/stack-profile') {
          return {
            status: 200,
            headers: { 'content-type': 'application/json' },
            body_b64: toB64(JSON.stringify({
              commit_sha: null,
              detected: null,
              effective: {
                languages: [], frameworks: [], package_managers: [], test_runners: [],
                container_manifests: [], compose_files: [], compose_services: [],
              },
              overrides: {},
              version_no: 1,
            })),
          }
        }
        if (p === '/api/v1/local-workspace/projects/p-git/workspace') {
          return {
            status: 200,
            headers: { 'content-type': 'application/json' },
            body_b64: toB64(JSON.stringify({
              project_id: 'p-git', local_runtime_logs_enabled: true, bindings: [],
              summary: {
                project_id: 'p-git', host_name: null, host_status: null,
                total_services: 0, confirmed_services: 0, running_services: 0,
                healthy_services: 0, unhealthy_services: 0, unknown_services: 0,
                overall_status: 'UNCONFIGURED', active_endpoints: [],
              },
            })),
          }
        }
        return { status: 200, headers: { 'content-type': 'application/json' }, body_b64: toB64('{"items":[],"total":0,"page":1,"page_size":100}') }
      }
      return null
    })
    window.__TAURI__ = { core: { invoke: invoke as never } }

    // 1. Login.vue: 429 does NOT blame custom password; password login calls desktop_ensure_hostd_ready
    const pinia = createPinia()
    const router = makeRouter(pinia)
    await router.push('/login')
    await router.isReady()
    const loginView = mount(Login, { global: { plugins: [pinia, router, ElementPlus] } })
    wrappers.push(loginView)
    await flushPromises()

    await loginView.get('[data-testid="desktop-passwordless-btn"]').trigger('click')
    await flushPromises()
    expect(loginView.get('[data-testid="desktop-passwordless-note"]').text()).toContain('Too many sign-in attempts')
    expect(loginView.get('[data-testid="desktop-passwordless-note"]').text()).not.toContain('Custom password')

    await loginView.get('input[name="subject"]').setValue('admin')
    await loginView.get('input[name="password"]').setValue('CustomPass!2026')
    await loginView.get('form').trigger('submit')
    await flushPromises()
    expect(invoke).toHaveBeenCalledWith('desktop_ensure_hostd_ready', {
      accessToken: 'jwt-pw',
      workspaceId: 'ws-desk',
    })

    // 2. AccountLoginPanel blocks enabling Auto sign-in when custom password (401) is active
    bootstrapErr = 'Desktop auto-login failed with status 401'
    const acct = mount(AccountLoginPanel, { global: { plugins: [pinia, router, ElementPlus] } })
    wrappers.push(acct)
    await flushPromises()
    acct.getComponent({ name: 'ElSwitch' }).vm.$emit('change', true)
    await flushPromises()
    expect(acct.get('[data-testid="desktop-auto-login-notice"]').text()).toContain('Custom password is active')
    expect(localStorage.getItem('aof.desktop.auto_login')).toBeNull()

    // 3. AgentTokensPanel in Desktop mode: hides HTTP /mcp snippets, shows aof-sidecar.exe, surfaces install error
    const mcpPanel = mount(AgentTokensPanel, {
      global: { plugins: [pinia, router, ElementPlus], stubs: { ElDialog: overlayStub } },
    })
    wrappers.push(mcpPanel)
    await flushPromises()
    expect(mcpPanel.text()).toContain('aof-sidecar.exe mcp --pipe auto')
    expect(mcpPanel.text()).not.toContain('tauri.localhost')

    await mcpPanel.findAll('button').find(b => b.text().includes('New Agent Token'))!.trigger('click')
    await flushPromises()
    await mcpPanel.find('input').setValue('Cursor')
    await mcpPanel.get('[data-testid="agent-token-form"]').trigger('submit')
    await flushPromises()

    expect(mcpPanel.find('[data-testid="mcp-http-claude-block"]').exists()).toBe(false)
    expect(mcpPanel.find('[data-testid="mcp-http-json-block"]').exists()).toBe(false)
    await mcpPanel.findAll('button').find(b => b.text().includes('Install into Cursor'))!.trigger('click')
    await flushPromises()
    const installAlerts = mcpPanel.findAll('.failure')
    expect(installAlerts).toHaveLength(1)
    expect(installAlerts[0].text()).toContain('Malformed mcp_config.json')

    // Closing the issued token alert clears stale install error state
    mcpPanel.getComponent({ name: 'ElAlert' }).vm.$emit('close')
    await nextTick()
    expect(mcpPanel.findAll('.failure')).toHaveLength(0)

    // 4. ProjectDetail in Desktop mode hides bogus tauri.localhost webhook URLs
    const detail = mount(ProjectDetail, {
      props: { id: 'p-git' },
      global: { plugins: [pinia, router, ElementPlus], stubs: { ElDialog: overlayStub, ProjectReadinessPanel: true } },
    })
    wrappers.push(detail)
    await flushPromises()
    expect(detail.find('[data-testid="desktop-webhook-zero-port-note"]').exists()).toBe(true)
    expect(detail.text()).not.toContain('tauri.localhost')
  })

  it('P2/P3: enforces Knowledge RESTRICTED lock & dialog Failure, Desktop root guard & revoke confirm, Chinese slug fallback, browse auto-select, Settings sync & Ollama 127.0.0.1, and App tray CI sync', async () => {
    const trayRef: { handler: ((ev: { payload: { running: boolean } }) => void) | null } = { handler: null }
    const invoke = vi.fn(async (cmd: string, args?: Record<string, unknown>) => {
      if (cmd === 'desktop_get_status') {
        return {
          pipe_path: '\\\\.\\pipe\\aof-test', data_dir: 'C:\\data', workspace_id: 'ws-1',
          host_id: 'host-desk', hostd_running: true, sidecar_mode: 'bundled',
          http_url: null, ci_stack_running: false, desktop_exe: null,
        }
      }
      if (cmd === 'desktop_api_request') {
        const p = String(args?.path ?? '')
        if (p === '/api/v1/local-workspace/hosts') {
          return {
            status: 200,
            headers: { 'content-type': 'application/json' },
            body_b64: toB64(JSON.stringify([
              { id: 'host-desk', name: 'WIN-desk', os_family: 'WINDOWS', status: 'ONLINE', version_no: 1 },
              { id: 'host-old', name: 'OLD-revoked', os_family: 'WINDOWS', status: 'REVOKED', version_no: 2 },
            ])),
          }
        }
        if (p === '/api/v1/local-workspace/hosts/host-desk/roots') {
          return {
            status: 200,
            headers: { 'content-type': 'application/json' },
            body_b64: toB64(JSON.stringify([
              { id: 'r-ok', host_id: 'host-desk', opaque_root_key: 'work', display_label: 'Work', revoked_at: null, version_no: 1 },
              { id: 'r-rev', host_id: 'host-desk', opaque_root_key: 'old', display_label: 'OldRoot', revoked_at: '2026-12-20T00:00:00Z', version_no: 2 },
            ])),
          }
        }
        if (p === '/api/v1/local-workspace/roots/r-ok/discover') {
          const body = JSON.parse(decodeURIComponent(escape(atob(String(args?.bodyB64 || '')))))
          if (body.mode === 'inspect') {
            return {
              status: 202,
              headers: { 'content-type': 'application/json' },
              body_b64: toB64(JSON.stringify({
                id: 'cmd-insp', status: 'SUCCEEDED',
                result_json: {
                  mode: 'inspect',
                  project: {
                    relative_path: 'misc-tool', suggested_name: 'misc-tool', discovery_digest: 'a'.repeat(64),
                    classification: 'UNCERTAIN', signals: [], recommended_selected: false,
                    has_git: false, has_compose: false, has_env_file: false, has_env_example: false,
                    languages: ['Python'], frameworks: [], package_managers: [],
                    python_envs_detected: [], external_dependencies: [], service_relations: [], evidence_paths: [],
                    services: [{ name: 'worker', service_kind: 'WORKER', relative_root: '.', launch_profile_json: { executable: 'python', args: ['run.py'], port: 8100, shell: false } }],
                  },
                },
              })),
            }
          }
          return {
            status: 202,
            headers: { 'content-type': 'application/json' },
            body_b64: toB64(JSON.stringify({
              id: 'cmd-browse', status: 'SUCCEEDED',
              result_json: {
                mode: 'browse', relative_path: '.', truncated: false,
                current_markers: { has_git: false, has_package_json: false, has_pyproject: false, has_compose: false, has_venv: false },
                entries: [{ name: 'misc-tool', relative_path: 'misc-tool', has_git: false, has_package_json: false, has_pyproject: true, has_compose: false, has_venv: false, is_excluded: false, has_children: false }],
              },
            })),
          }
        }
        if (p === '/api/v1/local-workspace/roots/r-ok/check-conflicts') {
          return { status: 200, headers: { 'content-type': 'application/json' }, body_b64: toB64('{"statuses":{}}') }
        }
        if (p === '/api/v1/knowledge/sources' && args?.method === 'POST') {
          return { status: 422, headers: { 'content-type': 'application/json' }, body_b64: toB64(JSON.stringify({ error: { code: 'INVALID_SOURCE', message: 'Invalid knowledge path' } })) }
        }
        if (p === '/api/v1/knowledge/sources' || p === '/api/v1/knowledge/snapshots') {
          return { status: 200, headers: { 'content-type': 'application/json' }, body_b64: toB64('[]') }
        }
        if (p === '/api/v1/projects/p1/context') {
          return {
            status: 200,
            headers: { 'content-type': 'application/json' },
            body_b64: toB64(JSON.stringify({
              schema_version: 1, consumer_role: 'local_dev_workspace',
              projection: {
                identity: { project_id: 'p1', slug: 'p1', name: 'P1', status: 'ACTIVE', source_kind: 'LOCAL_ONLY', provider: null, repository_url: null, default_branch: null, has_git_credential: false },
                stack: { commit_sha: null, languages: [], frameworks: [], package_managers: [], test_runners: [], container_manifests: [], compose_files: [], compose_services: [], container_port: null, entry_service: null },
                local_workspace_summary: { overall_status: 'STOPPED', total_services: 0, confirmed_services: 0, running_services: 0, healthy_services: 0, unhealthy_services: 0, unknown_services: 0, active_endpoints: [] },
                local_bindings: [],
                capabilities: { local_runtime_logs: 'BOUNDED_REDACTED' },
              },
              provenance: { digest_sha256: 'a'.repeat(64), project_version_no: 1, stack_commit_sha: null, binding_digests: [], generated_at: '2026-12-26T00:00:00Z' },
              effective_egress: { external_llm_allowed: false, reason: 'NO_EGRESS_AUTHORIZATION', dataset_count: 0, restricted_dataset_count: 0 },
            })),
          }
        }
        if (p === '/api/v1/projects/p1/context-notes') {
          return { status: 200, headers: { 'content-type': 'application/json' }, body_b64: toB64('[]') }
        }
        if (p === '/api/v1/settings/jenkins') {
          return { status: 200, headers: { 'content-type': 'application/json' }, body_b64: toB64('{"url":null,"credential_id":null}') }
        }
        if (p === '/api/v1/settings/models') {
          return { status: 200, headers: { 'content-type': 'application/json' }, body_b64: toB64('{"endpoint":null,"model":null,"credential_id":null,"profiles":[]}') }
        }
        if (p === '/api/v1/settings/observability') {
          return { status: 200, headers: { 'content-type': 'application/json' }, body_b64: toB64('{"provider":"none","enabled":false,"base_url":null,"credential_id":null,"project_slug":null,"emit_eval_scores":true,"enable_trace_import":false}') }
        }
        if (p === '/api/v1/system/dependencies') {
          return { status: 200, headers: { 'content-type': 'application/json' }, body_b64: toB64('{"items":[]}') }
        }
        return { status: 200, headers: { 'content-type': 'application/json' }, body_b64: toB64('{"items":[],"total":0,"page":1,"page_size":100}') }
      }
      return null
    })
    window.__TAURI__ = {
      core: { invoke: invoke as never },
      event: {
        listen: async (event, handler) => {
          if (event === 'aof-ci-stack-changed') {
            trayRef.handler = handler as unknown as (ev: { payload: { running: boolean } }) => void
          }
          return () => {}
        },
      },
    }

    const pinia = createPinia()
    useSession(pinia).start('jwt-desk', 'ws-1', '2099-01-01T00:00:00Z')
    const router = makeRouter(pinia)
    await router.push('/settings')
    await router.isReady()

    // 1. Knowledge.vue: RESTRICTED locks allow_external_llm, revoked hosts filtered, dialog renders <Failure>
    const kb = mount(Knowledge, { global: { plugins: [pinia, router, ElementPlus], stubs: { ElDialog: overlayStub } } })
    wrappers.push(kb)
    await flushPromises()
    await kb.get('[data-testid="add-knowledge-source-btn"]').trigger('click')
    await flushPromises()
    const kbVm = kb.vm as unknown as {
      form: { name: string; sensitivity_level: string; allow_external_llm: boolean }
      activeHosts: { id: string }[]
      onSensitivityChange: () => void
    }
    expect(kbVm.activeHosts.map(h => h.id)).toEqual(['host-desk'])
    kbVm.form.allow_external_llm = true
    kbVm.form.sensitivity_level = 'RESTRICTED'
    kbVm.onSensitivityChange()
    await nextTick()
    expect(kbVm.form.allow_external_llm).toBe(false)
    expect((kb.get('[data-testid="knowledge-allow-external-llm"] input').element as HTMLInputElement).disabled).toBe(true)
    kbVm.form.name = 'Bad Source'
    await nextTick()
    await kb.findAll('button').find(b => b.text() === 'Save')!.trigger('click')
    await flushPromises()
    expect(kb.find('[role="alert"]').text()).toContain('INVALID_SOURCE')

    // 2. LocalHostsPanel: collapses manual pair on Desktop, requires folder on built-in host, confirms Revoke Host
    const lh = mount(LocalHostsPanel, { global: { plugins: [pinia, router, ElementPlus], stubs: { ElDialog: overlayStub } } })
    wrappers.push(lh)
    await flushPromises()
    expect(lh.find('[data-testid="desktop-manual-pair-details"]').exists()).toBe(true)
    await lh.findAll('button').find(b => b.text().includes('Add Authorized Directory'))!.trigger('click')
    await flushPromises()
    expect((lh.get('[data-testid="save-authorized-root-btn"]').element as HTMLButtonElement).disabled).toBe(true)
    await lh.get('[data-testid="revoke-host-btn-WIN-desk"]').trigger('click')
    await flushPromises()
    expect(lh.find('[data-testid="revoke-builtin-warning"]').exists()).toBe(true)

    // 3. NewProjectDialog: hides demo repo preset in Desktop mode & produces ASCII slug for Chinese name
    const np = mount(NewProjectDialog, {
      props: { modelValue: true },
      global: { plugins: [pinia, router, ElementPlus], stubs: { ElDialog: overlayStub } },
    })
    wrappers.push(np)
    await flushPromises()
    expect(np.text()).not.toContain('Use demo repository')
    expect(np.find('[data-testid="desktop-new-project-hint"]').exists()).toBe(true)
    const [nameInput, slugInput] = np.findAll<HTMLInputElement>('form input')
    await nameInput.setValue('我的智能体项目')
    expect(slugInput.element.value).toMatch(/^proj-[a-z0-9]+$/)

    // 4. LocalDiscoveryDialog: Browse single-pick auto-selects non-recommended folder with services
    localStorage.setItem('aof.discoveryMode', 'browse')
    const disc = mount(LocalDiscoveryDialog, {
      props: { modelValue: true, existingProjects: [] },
      global: { plugins: [pinia, router, ElementPlus], stubs: { ElDialog: overlayStub } },
    })
    wrappers.push(disc)
    await flushPromises()
    await disc.findAll('button').find(b => b.text().includes('Use This Folder'))!.trigger('click')
    await flushPromises()
    const regBtn = disc.findAll('button').find(b => b.text().includes('Register Project & Services'))
    expect((regBtn!.element as HTMLButtonElement).disabled).toBe(false)

    // 5. ProjectContextDrawer omits stale LOCAL_LOGS_DISABLED badge when logs are BOUNDED_REDACTED
    const pcd = mount(ProjectContextDrawer, {
      props: { modelValue: true, projectId: 'p1' },
      global: { plugins: [pinia, router, ElementPlus], stubs: { ElDialog: overlayStub } },
    })
    wrappers.push(pcd)
    await flushPromises()
    expect(pcd.text()).not.toContain('LOCAL_LOGS_DISABLED')

    // 6. Settings: tab click syncs ?section= query & Desktop Ollama preset uses 127.0.0.1
    const settings = mount(Settings, { global: { plugins: [pinia, router, ElementPlus], stubs: { ElDialog: overlayStub } } })
    wrappers.push(settings)
    await flushPromises()
    await settings.findAll('nav.section-nav button').find(b => b.text().includes('Models'))!.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query.section).toBe('models')
    await settings.findAll('button').find(b => b.text().includes('Add Model Profile'))!.trigger('click')
    await flushPromises()
    const settingsVm = settings.vm as unknown as {
      applyPreset: (vendor: string) => void
      currentProfile: { endpoint: string }
    }
    settingsVm.applyPreset('ollama')
    expect(settingsVm.currentProfile.endpoint).toBe('http://127.0.0.1:11434/v1')

    // 7. App.vue updates topbar CI Engine pill when tray emits aof-ci-stack-changed
    const appWrapper = mount(App, {
      global: { plugins: [pinia, router, ElementPlus], stubs: { ElDrawer: overlayStub, ElDialog: overlayStub } },
    })
    wrappers.push(appWrapper)
    await flushPromises()
    expect(appWrapper.get('[data-testid="desktop-ci-toggle"]').text()).toContain('Start CI Engine')
    trayRef.handler?.({ payload: { running: true } })
    await nextTick()
    expect(appWrapper.get('[data-testid="desktop-ci-toggle"]').text()).toContain('CI Engine: Running')
  })

  it('P1: silently refreshes expired passwordless Desktop sessions in-place on route nav & API calls (even with auto-login OFF) and slides password sessions via /auth/refresh', async () => {
    let bootstrapCount = 0
    let refreshCount = 0
    const invoke = vi.fn(async (cmd: string, args?: Record<string, unknown>) => {
      if (cmd === 'desktop_bootstrap_session') {
        bootstrapCount += 1
        return {
          workspace_id: 'ws-1',
          access_token: `pwless-tok-${bootstrapCount}`,
          expires_at: '2099-01-01T00:00:00Z',
        }
      }
      if (cmd === 'desktop_api_request') {
        const p = String(args?.path ?? '')
        if (p === '/api/v1/auth/refresh' && args?.method === 'POST') {
          refreshCount += 1
          return {
            status: 200,
            headers: { 'content-type': 'application/json' },
            body_b64: toB64(JSON.stringify({
              access_token: `slid-tok-${refreshCount}`,
              expires_at: '2099-01-01T00:00:00Z',
            })),
          }
        }
        if (p === '/api/v1/projects') {
          const authHeader = (args?.headers as Record<string, string> | undefined)?.authorization
            ?? (args?.headers as Record<string, string> | undefined)?.Authorization
          if (authHeader === 'Bearer expired-pwless') {
            return { status: 401, headers: { 'content-type': 'application/json' }, body_b64: toB64('{"error":{"code":"UNAUTHENTICATED"}}') }
          }
          return { status: 200, headers: { 'content-type': 'application/json' }, body_b64: toB64('{"items":[],"total":0,"page":1,"page_size":100}') }
        }
      }
      return { status: 200, headers: {}, body_b64: '' }
    })
    window.__TAURI__ = { core: { invoke: invoke as never } }

    const pinia = createPinia()
    setActivePinia(pinia)
    const router = makeRouter(pinia)
    const session = useSession(pinia)

    // 1. Active passwordless session with cold-launch Auto-Login OFF (default), token expired after 30 min idle
    localStorage.removeItem('aof.desktop.auto_login')
    sessionStorage.setItem('aof.desktop.passwordless_session', '1')
    session.start('expired-pwless', 'ws-1', '2020-01-01T00:00:00Z')

    // Route navigation silently refreshes IN-PLACE without redirecting to /login!
    await router.push('/settings')
    await router.isReady()
    expect(router.currentRoute.value.path).toBe('/settings')
    expect(session.token).toBe('pwless-tok-1')
    expect(bootstrapCount).toBe(1)

    // 2. Expired passwordless session calling api.json() proactively refreshes BEFORE sending /projects!
    session.start('expired-pwless', 'ws-1', '2020-01-01T00:00:00Z')
    const api = useApi()
    const projRes = await api.json<{ items: unknown[] }>('/projects')
    expect(projRes.items).toEqual([])
    expect(session.token).toBe('pwless-tok-2')
    expect(bootstrapCount).toBe(2)

    // 3. Password-authenticated session (passwordless_session OFF) near expiry (<10 min) slides via POST /auth/refresh
    sessionStorage.removeItem('aof.desktop.passwordless_session')
    const soonIso = new Date(Date.now() + 3 * 60 * 1000).toISOString()
    session.start('pw-tok-old', 'ws-1', soonIso)
    await api.json('/projects')
    await flushPromises()
    expect(refreshCount).toBe(1)
    expect(session.token).toBe('slid-tok-1')

    // 4. After explicit Sign Out, expired/cleared session routes cleanly to /login (no unwanted auto-login)
    sessionStorage.setItem('aof.desktop.manual_signout', '1')
    session.end()
    await router.push('/projects')
    expect(router.currentRoute.value.path).toBe('/login')
  })
})
