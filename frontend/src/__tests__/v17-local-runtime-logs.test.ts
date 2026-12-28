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

describe('v1.7 Bounded Redacted Local Runtime Logs Drawer', () => {
  it('opens View Logs drawer, renders redacted stdout/stderr lines, supports cursor refresh and truncation alert', async () => {
    const requestedUrls: string[] = []
    mockApi((url) => {
      requestedUrls.push(url.pathname + url.search)
      if (url.pathname === '/api/v1/local-workspace/projects/proj-logs/workspace') {
        return Response.json({
          project_id: 'proj-logs',
          local_runtime_logs_enabled: true,
          summary: {
            project_id: 'proj-logs',
            host_name: 'ubuntu-wsl',
            host_status: 'ONLINE',
            total_services: 1,
            confirmed_services: 1,
            running_services: 1,
            healthy_services: 1,
            unhealthy_services: 0,
            unknown_services: 0,
            overall_status: 'RUNNING',
            active_endpoints: ['http://127.0.0.1:8101'],
          },
          bindings: [
            {
              binding: {
                id: 'bind-1',
                workspace_id: 'ws-1',
                version_no: 1,
                host_id: 'host-wsl',
                authorized_root_id: 'root-1',
                relative_path: 'demo-app',
                project_id: 'proj-logs',
                discovery_digest: 'd'.repeat(64),
                local_stack_evidence_json: null,
              },
              host_name: 'ubuntu-wsl',
              host_status: 'ONLINE',
              host_os_family: 'WSL2',
              root_display_label: 'Linux Projects',
              root_revoked_at: null,
              services: [
                {
                  service: {
                    id: 'svc-be',
                    workspace_id: 'ws-1',
                    version_no: 1,
                    binding_id: 'bind-1',
                    name: 'backend-api',
                    service_kind: 'BACKEND',
                    relative_root: 'backend',
                    launch_profile_json: {
                      executable: 'python',
                      args: ['server.py'],
                      port: 8101,
                      shell: false,
                    },
                    health_probe_json: {
                      kind: 'HTTP',
                      path: '/health',
                      interval_seconds: 5,
                      timeout_seconds: 2,
                    },
                    confirmed_by: 'u1',
                    confirmed_at: '2026-12-25T00:00:00Z',
                  },
                  latest_runtime: {
                    id: 'rt-be-1',
                    workspace_id: 'ws-1',
                    version_no: 1,
                    service_id: 'svc-be',
                    host_id: 'host-wsl',
                    client_run_token: 'tok-be-1',
                    status: 'RUNNING',
                    health_status: 'HEALTHY',
                    os_pid: 2201,
                    process_started_at: '2026-12-25T00:00:00Z',
                    os_group_id: 'pgid:2201',
                    started_at: '2026-12-25T00:00:00Z',
                    finished_at: null,
                    failure_reason: null,
                    port_lease: {
                      id: 'lease-1',
                      bind_address: '127.0.0.1',
                      port: 8101,
                      protocol: 'tcp',
                      leased_until: '2026-12-25T01:00:00Z',
                    },
                  },
                },
              ],
            },
          ],
        })
      }
      if (url.pathname === '/api/v1/local-workspace/runtimes/rt-be-1/logs') {
        if (url.searchParams.get('cursor') === '2') {
          return Response.json({
            runtime_id: 'rt-be-1',
            status: 'RUNNING',
            lines: [
              { seq: 3, ts: '2026-12-25T00:00:03Z', stream: 'stderr', text: 'warn retry token=********' },
            ],
            next_cursor: 3,
            first_seq: 1,
            total_retained_lines: 3,
            total_retained_bytes: 96,
            truncated: true,
            dropped_lines: 12,
            dropped_bytes: 1024,
            max_lines: 500,
            max_bytes: 262144,
          })
        }
        return Response.json({
          runtime_id: 'rt-be-1',
          status: 'RUNNING',
          lines: [
            { seq: 1, ts: '2026-12-25T00:00:01Z', stream: 'stdout', text: 'listening on 127.0.0.1:8101' },
            { seq: 2, ts: '2026-12-25T00:00:02Z', stream: 'stderr', text: '<script>alert(1)</script> redacted=********' },
          ],
          next_cursor: 2,
          first_seq: 1,
          total_retained_lines: 2,
          total_retained_bytes: 72,
          truncated: false,
          dropped_lines: 0,
          dropped_bytes: 0,
          max_lines: 500,
          max_bytes: 262144,
        })
      }
      return Response.json({})
    })

    const wrapper = mount(LocalDevWorkspacePanel, {
      global: globalOpts(),
      props: { projectId: 'proj-logs' },
    })
    wrappers.push(wrapper)
    await flushPromises()

    expect(wrapper.text()).toContain('bounded and automatically redacted')
    const viewLogsBtn = wrapper.get('[data-testid="view-logs-btn"]')
    expect(viewLogsBtn.text()).toContain('View Logs')

    await viewLogsBtn.trigger('click')
    await flushPromises()

    const consoleBox = wrapper.get('[data-testid="local-runtime-logs-console"]')
    expect(consoleBox.text()).toContain('listening on 127.0.0.1:8101')
    expect(consoleBox.text()).toContain('<script>alert(1)</script> redacted=********')
    expect(consoleBox.find('script').exists()).toBe(false)
    expect(requestedUrls).toContain('/api/v1/local-workspace/runtimes/rt-be-1/logs?tail=200')

    // Incremental cursor refresh appends line 3 and displays truncation warning + dropped count
    await wrapper.get('[data-testid="refresh-logs-btn"]').trigger('click')
    await flushPromises()
    expect(requestedUrls).toContain('/api/v1/local-workspace/runtimes/rt-be-1/logs?cursor=2&limit=200')
    expect(consoleBox.text()).toContain('warn retry token=********')
    expect(wrapper.find('[data-testid="logs-truncated-alert"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="logs-dropped-badge"]').text()).toContain('12')
  })
})
