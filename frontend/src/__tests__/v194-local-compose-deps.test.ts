import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { locale } from '../i18n'
import LocalDevWorkspacePanel from '../components/LocalDevWorkspacePanel.vue'

const wrappers: VueWrapper[] = []
const overlay = {
  props: ['modelValue'],
  template: '<div v-if="modelValue"><slot /><slot name="footer" /></div>',
}
const globalOpts = () => ({
  plugins: [
    createPinia(),
    ElementPlus,
    createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }],
    }),
  ],
  stubs: { ElDialog: overlay, ElDrawer: overlay },
})

beforeEach(() => {
  locale.value = 'en-US'
})
afterEach(() => {
  wrappers.splice(0).forEach(w => w.unmount())
  vi.unstubAllGlobals()
  locale.value = 'en-US'
})

function mockApi(handle: (url: URL, request: RequestInit) => Response) {
  const fetcher = vi.fn(async (url: string, request: RequestInit = {}) =>
    handle(new URL(url, 'http://localhost'), request),
  )
  vi.stubGlobal('fetch', fetcher)
  return fetcher
}

describe('v1.9.4 Local Dev Workspace Docker Dependency Recognition & Auto-Start (1A + 2A)', () => {
  it('1A: inspects Compose services, auto-starts selected dependencies before service Start, keeps deps on service Stop, and persists Customize selection', async () => {
    const calls: Array<{ method: string; path: string; body?: unknown }> = []
    let depsStarted = false
    let appRunning = false
    let composeConfig: {
      auto_start: boolean
      compose_file: string | null
      selected_services: string[] | null
    } | null = null

    const buildInspection = () => ({
      mode: 'compose_deps_inspect',
      has_compose: true,
      compose_file: 'docker-compose.yml',
      available_compose_files: ['docker-compose.yml', 'docker-compose.dev.yml'],
      docker_status: 'READY',
      services: [
        {
          name: 'redis',
          role: 'INFRA',
          engine_kind: 'redis',
          engine_label: 'Redis / Valkey',
          image: 'redis:7-alpine',
          has_build: false,
          profiles: [],
          host_ports: [6379],
          target_ports: [6379],
          default_selected: true,
          selected: composeConfig?.selected_services ? composeConfig.selected_services.includes('redis') : true,
          reason_code: 'KNOWN_INFRA_IMAGE',
          runtime_status: 'RUNNING_COMPOSE',
          health: 'healthy',
          runtime_detail: null,
          warning_code: null,
        },
        {
          name: 'mysql',
          role: 'INFRA',
          engine_kind: 'mysql',
          engine_label: 'MySQL',
          image: 'mysql:8.0',
          has_build: false,
          profiles: [],
          host_ports: [3306],
          target_ports: [3306],
          default_selected: true,
          selected: composeConfig?.selected_services ? composeConfig.selected_services.includes('mysql') : true,
          reason_code: 'KNOWN_INFRA_IMAGE',
          runtime_status: 'SATISFIED_EXTERNAL',
          health: 'none',
          runtime_detail: "process 'mysqld.exe' on :3306",
          warning_code: null,
        },
        {
          name: 'qdrant',
          role: 'INFRA',
          engine_kind: 'qdrant',
          engine_label: 'Qdrant',
          image: 'qdrant/qdrant:v1.11.0',
          has_build: false,
          profiles: [],
          host_ports: [6333],
          target_ports: [6333],
          default_selected: true,
          selected: composeConfig?.selected_services ? composeConfig.selected_services.includes('qdrant') : true,
          reason_code: 'KNOWN_INFRA_IMAGE',
          runtime_status: depsStarted ? 'RUNNING_COMPOSE' : 'STOPPED',
          health: depsStarted ? 'healthy' : 'none',
          runtime_detail: null,
          warning_code: null,
        },
        {
          name: 'pgadmin',
          role: 'DEV_TOOL',
          engine_kind: null,
          engine_label: null,
          image: 'dpage/pgadmin4:8',
          has_build: false,
          profiles: [],
          host_ports: [5050],
          target_ports: [80],
          default_selected: false,
          selected: composeConfig?.selected_services ? composeConfig.selected_services.includes('pgadmin') : false,
          reason_code: 'DEV_ADMIN_UI',
          runtime_status: 'STOPPED',
          health: 'none',
          runtime_detail: null,
          warning_code: null,
        },
        {
          name: 'backend',
          role: 'APP',
          engine_kind: null,
          engine_label: null,
          image: null,
          has_build: true,
          profiles: [],
          host_ports: [8000],
          target_ports: [8000],
          default_selected: false,
          selected: false,
          reason_code: 'HAS_BUILD_DIRECTIVE',
          runtime_status: 'STOPPED',
          health: 'none',
          runtime_detail: null,
          warning_code: null,
        },
      ],
      code_dependencies: [],
      summary: {
        selected_count: 3,
        ready_count: depsStarted ? 3 : 2,
        to_start_count: depsStarted ? 0 : 1,
        conflict_count: 0,
        all_selected_ready: depsStarted,
      },
    })

    mockApi((url, req) => {
      const method = (req.method ?? 'GET').toUpperCase()
      const parsedBody = req.body ? JSON.parse(String(req.body)) : undefined
      calls.push({ method, path: url.pathname, body: parsedBody })

      if (url.pathname === '/api/v1/local-workspace/projects/proj-1a/workspace') {
        return Response.json({
          project_id: 'proj-1a',
          local_runtime_logs_enabled: true,
          summary: {
            project_id: 'proj-1a',
            host_name: 'win-dev',
            host_status: 'ONLINE',
            total_services: 1,
            confirmed_services: 1,
            running_services: appRunning ? 1 : 0,
            healthy_services: appRunning ? 1 : 0,
            unhealthy_services: 0,
            unknown_services: 0,
            overall_status: appRunning ? 'RUNNING' : 'STOPPED',
            active_endpoints: appRunning ? ['http://127.0.0.1:8000'] : [],
          },
          bindings: [
            {
              binding: {
                id: 'bind-1a',
                workspace_id: 'ws-1',
                version_no: 2,
                host_id: 'host-1',
                authorized_root_id: 'root-1',
                relative_path: 'ai-agent',
                project_id: 'proj-1a',
                discovery_digest: 'a'.repeat(64),
                local_stack_evidence_json: {
                  signals: ['HAS_DOCKER_COMPOSE'],
                  external_dependencies: [
                    { name: 'redis', kind: 'COMPOSE_SERVICE', source: 'docker-compose.yml' },
                    { name: 'qdrant', kind: 'COMPOSE_SERVICE', source: 'docker-compose.yml' },
                  ],
                },
                compose_deps_config_json: composeConfig,
              },
              host_name: 'win-dev',
              host_status: 'ONLINE',
              host_os_family: 'WINDOWS',
              root_display_label: 'Projects',
              root_revoked_at: null,
              services: [
                {
                  service: {
                    id: 'svc-api',
                    workspace_id: 'ws-1',
                    version_no: 1,
                    binding_id: 'bind-1a',
                    name: 'api',
                    service_kind: 'BACKEND',
                    relative_root: '.',
                    launch_profile_json: {
                      executable: 'python',
                      args: ['-m', 'uvicorn', 'main:app'],
                      port: 8000,
                      shell: false,
                    },
                    health_probe_json: { kind: 'HTTP', path: '/health', interval_seconds: 5, timeout_seconds: 2 },
                    confirmed_by: 'u-1',
                    confirmed_at: '2026-12-29T00:00:00Z',
                  },
                  latest_runtime: appRunning
                    ? {
                        id: 'rt-api-1',
                        workspace_id: 'ws-1',
                        version_no: 2,
                        service_id: 'svc-api',
                        host_id: 'host-1',
                        client_run_token: 'tok-1',
                        status: 'RUNNING',
                        health_status: 'HEALTHY',
                        os_pid: 9012,
                        process_started_at: '2026-12-29T01:00:00Z',
                        os_group_id: 'Local\\aof-1',
                        started_at: '2026-12-29T01:00:00Z',
                        finished_at: null,
                        failure_reason: null,
                        port_lease: { bind_address: '127.0.0.1', port: 8000, protocol: 'tcp' },
                      }
                    : null,
                },
              ],
            },
          ],
        })
      }

      if (url.pathname === '/api/v1/local-workspace/bindings/bind-1a/compose-deps/inspect') {
        return Response.json({ id: 'cmd-insp-1', status: 'SUCCEEDED', result_json: buildInspection() }, { status: 202 })
      }
      if (url.pathname === '/api/v1/local-workspace/bindings/bind-1a/compose-deps/start') {
        depsStarted = true
        return Response.json(
          {
            id: 'cmd-start-deps-1',
            status: 'SUCCEEDED',
            result_json: {
              action: 'START',
              started_services: ['qdrant'],
              already_running_services: ['redis'],
              skipped_external_services: ['mysql'],
              inspection: buildInspection(),
            },
          },
          { status: 202 },
        )
      }
      if (url.pathname === '/api/v1/local-workspace/bindings/bind-1a/compose-deps/stop') {
        depsStarted = false
        return Response.json(
          {
            id: 'cmd-stop-deps-1',
            status: 'SUCCEEDED',
            result_json: {
              action: 'STOP',
              stopped_services: ['redis', 'qdrant'],
              inspection: buildInspection(),
            },
          },
          { status: 202 },
        )
      }
      if (url.pathname === '/api/v1/local-workspace/bindings/bind-1a/compose-deps-config' && method === 'PATCH') {
        composeConfig = {
          auto_start: Boolean(parsedBody.auto_start),
          compose_file: parsedBody.compose_file ?? null,
          selected_services: parsedBody.selected_services ?? null,
        }
        return Response.json({
          id: 'bind-1a',
          workspace_id: 'ws-1',
          version_no: 3,
          host_id: 'host-1',
          authorized_root_id: 'root-1',
          relative_path: 'ai-agent',
          project_id: 'proj-1a',
          discovery_digest: 'a'.repeat(64),
          local_stack_evidence_json: { signals: ['HAS_DOCKER_COMPOSE'] },
          compose_deps_config_json: composeConfig,
        })
      }
      if (url.pathname === '/api/v1/local-workspace/services/svc-api/start') {
        appRunning = true
        return Response.json({ id: 'rt-api-1', status: 'RUNNING' }, { status: 202 })
      }
      if (url.pathname === '/api/v1/local-workspace/runtimes/rt-api-1/stop') {
        appRunning = false
        return Response.json({ id: 'rt-api-1', status: 'STOPPED' }, { status: 202 })
      }
      return Response.json({})
    })

    const w = mount(LocalDevWorkspacePanel, {
      props: { projectId: 'proj-1a' },
      global: globalOpts(),
    })
    wrappers.push(w)
    await flushPromises()

    const bar = w.find('[data-testid="external-deps-bar"]')
    expect(bar.exists()).toBe(true)
    expect(bar.text()).toContain('redis')
    expect(bar.text()).toContain('mysql')
    expect(bar.text()).toContain('qdrant')

    // Click Start on backend service -> auto-starts Compose deps BEFORE starting service!
    calls.length = 0
    const startSvcBtn = w.find('[data-testid="service-card-api"] button')
    await startSvcBtn.trigger('click')
    await flushPromises()

    const actionPaths = calls.filter(c => c.method === 'POST').map(c => c.path)
    const depsStartIdx = actionPaths.indexOf('/api/v1/local-workspace/bindings/bind-1a/compose-deps/start')
    const svcStartIdx = actionPaths.indexOf('/api/v1/local-workspace/services/svc-api/start')
    expect(depsStartIdx).toBeGreaterThanOrEqual(0)
    expect(svcStartIdx).toBeGreaterThan(depsStartIdx)

    // Stop app service -> keeps dependency containers running (does NOT call compose-deps/stop)
    calls.length = 0
    const stopSvcBtn = w.findAll('[data-testid="service-card-api"] button').find(b => b.text().includes('Stop'))!
    await stopSvcBtn.trigger('click')
    await flushPromises()
    expect(calls.some(c => c.path === '/api/v1/local-workspace/runtimes/rt-api-1/stop')).toBe(true)
    expect(calls.some(c => c.path.endsWith('/compose-deps/stop'))).toBe(false)

    // Explicit Stop Dependencies button stops Compose deps
    const stopDepsBtn = w.find('[data-testid="stop-compose-deps-btn"]')
    expect(stopDepsBtn.exists()).toBe(true)
    await stopDepsBtn.trigger('click')
    await flushPromises()
    expect(calls.some(c => c.path === '/api/v1/local-workspace/bindings/bind-1a/compose-deps/stop')).toBe(true)

    // Customize dialog opens, shows all Compose services, and saves selection
    await w.find('[data-testid="customize-compose-deps-btn"]').trigger('click')
    await flushPromises()
    const modal = w.find('[data-testid="compose-deps-customize-dialog"]')
    expect(modal.exists()).toBe(true)
    expect(modal.text()).toContain('pgadmin')
    expect(modal.text()).toContain('backend')

    await w.find('[data-testid="save-compose-deps-config-btn"]').trigger('click')
    await flushPromises()
    expect(calls.some(c => c.method === 'PATCH' && c.path === '/api/v1/local-workspace/bindings/bind-1a/compose-deps-config')).toBe(true)
  })

  it('2A: Compose-less project probes external ports and emits open-readiness CTA without modifying project files', async () => {
    mockApi((url) => {
      if (url.pathname === '/api/v1/local-workspace/projects/proj-2a/workspace') {
        return Response.json({
          project_id: 'proj-2a',
          local_runtime_logs_enabled: true,
          summary: {
            project_id: 'proj-2a',
            host_name: 'win-dev',
            host_status: 'ONLINE',
            total_services: 1,
            confirmed_services: 1,
            running_services: 0,
            healthy_services: 0,
            unhealthy_services: 0,
            unknown_services: 0,
            overall_status: 'STOPPED',
            active_endpoints: [],
          },
          bindings: [
            {
              binding: {
                id: 'bind-2a',
                workspace_id: 'ws-1',
                version_no: 1,
                host_id: 'host-1',
                authorized_root_id: 'root-1',
                relative_path: 'no-compose-app',
                project_id: 'proj-2a',
                discovery_digest: 'b'.repeat(64),
                local_stack_evidence_json: {
                  external_dependencies: [
                    { name: 'redis', kind: 'PYTHON_DEPENDENCY', source: 'requirements.txt' },
                    { name: 'kafka', kind: 'NODE_DEPENDENCY', source: 'package.json' },
                  ],
                },
                compose_deps_config_json: null,
              },
              host_name: 'win-dev',
              host_status: 'ONLINE',
              host_os_family: 'WINDOWS',
              root_display_label: 'Projects',
              root_revoked_at: null,
              services: [],
            },
          ],
        })
      }
      if (url.pathname === '/api/v1/local-workspace/bindings/bind-2a/compose-deps/inspect') {
        return Response.json(
          {
            id: 'cmd-insp-2a',
            status: 'SUCCEEDED',
            result_json: {
              mode: 'compose_deps_inspect',
              has_compose: false,
              compose_file: null,
              available_compose_files: [],
              docker_status: 'READY',
              services: [],
              code_dependencies: [
                {
                  name: 'redis',
                  engine_kind: 'redis',
                  engine_label: 'Redis / Valkey',
                  source: 'requirements.txt',
                  default_port: 6379,
                  runtime_status: 'SATISFIED_EXTERNAL',
                  runtime_detail: "container 'global-redis' on :6379",
                },
                {
                  name: 'kafka',
                  engine_kind: 'kafka',
                  engine_label: 'Kafka / Redpanda',
                  source: 'package.json',
                  default_port: 9092,
                  runtime_status: 'NOT_RUNNING',
                  runtime_detail: null,
                },
              ],
              summary: {
                selected_count: 0,
                ready_count: 0,
                to_start_count: 0,
                conflict_count: 0,
                all_selected_ready: true,
              },
            },
          },
          { status: 202 },
        )
      }
      return Response.json({})
    })

    const w = mount(LocalDevWorkspacePanel, {
      props: { projectId: 'proj-2a' },
      global: globalOpts(),
    })
    wrappers.push(w)
    await flushPromises()

    const bar = w.find('[data-testid="external-deps-bar"]')
    expect(bar.exists()).toBe(true)
    expect(bar.text()).toContain('Redis / Valkey')
    expect(bar.text()).toContain('Kafka / Redpanda')

    const genBtn = w.find('[data-testid="open-starter-compose-cta"]')
    expect(genBtn.exists()).toBe(true)
    await genBtn.trigger('click')
    expect(w.emitted('open-readiness')).toBeTruthy()
  })
})
