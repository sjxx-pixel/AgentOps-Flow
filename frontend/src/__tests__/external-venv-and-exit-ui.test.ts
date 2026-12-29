import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia } from 'pinia'
import { afterEach, expect, it, vi } from 'vitest'
import LocalDevWorkspacePanel from '../components/LocalDevWorkspacePanel.vue'
import { locale } from '../i18n'

afterEach(() => {
  vi.unstubAllGlobals()
  delete (window as { __TAURI__?: unknown }).__TAURI__
  locale.value = 'en-US'
})

it('shows PROCESS_EXITED_NONZERO alert and configures external_venv with desktop folder picker', async () => {
  locale.value = 'en-US'
  const savedPayloads: Array<Record<string, unknown>> = []

  const workspacePayload = {
    project_id: 'proj-demo',
    local_runtime_logs_enabled: true,
    summary: {
      status: 'STOPPED',
      host_status: 'ONLINE',
      total_services: 1,
      confirmed_services: 1,
      running_services: 0,
      healthy_services: 0,
      active_endpoints: [],
    },
    bindings: [
      {
        binding: {
          id: 'bind-1',
          workspace_id: 'ws-1',
          version_no: 1,
          created_at: '2026-12-28T00:00:00Z',
          host_id: 'host-1',
          authorized_root_id: 'root-1',
          relative_path: '.',
          project_id: 'proj-demo',
          discovery_digest: null,
          local_stack_evidence_json: { host_environments: { conda_envs: ['ml-dev'] } },
        },
        host_name: 'DESKTOP-local',
        host_status: 'ONLINE',
        root_display_label: 'sample-support-agent',
        root_revoked_at: null,
        services: [
          {
            service: {
              id: 'svc-1',
              workspace_id: 'ws-1',
              version_no: 2,
              created_at: '2026-12-28T00:00:00Z',
              binding_id: 'bind-1',
              name: 'backend',
              service_kind: 'BACKEND',
              relative_root: '.',
              launch_profile_json: {
                executable: 'python',
                args: ['-m', 'uvicorn', 'app.server:app'],
                port: 8000,
                shell: false,
              },
              health_probe_json: { kind: 'HTTP', path: '/health', interval_seconds: 5, timeout_seconds: 2 },
              confirmed_by: 'admin',
              confirmed_at: '2026-12-28T00:00:00Z',
            },
            latest_runtime: {
              id: 'rt-1',
              workspace_id: 'ws-1',
              version_no: 1,
              created_at: '2026-12-28T00:00:00Z',
              service_id: 'svc-1',
              host_id: 'host-1',
              status: 'EXITED',
              health_status: 'UNKNOWN',
              os_pid: 46756,
              target_port: 8000,
              observed_port: null,
              is_temporary_port: false,
              started_at: '2026-12-28T08:09:07Z',
              finished_at: '2026-12-28T08:09:08Z',
              failure_reason: 'PROCESS_EXITED_NONZERO',
              port_lease: null,
            },
          },
        ],
      },
    ],
  }

  const encodeJson = (data: unknown) => ({
    status: 200,
    headers: { 'content-type': 'application/json' },
    body_b64: Buffer.from(JSON.stringify(data), 'utf-8').toString('base64'),
  })

  ;(window as { __TAURI__?: unknown }).__TAURI__ = {
    core: {
      invoke: vi.fn(async (cmd: string, args?: Record<string, unknown>) => {
        if (cmd === 'desktop_pick_folder') return 'C:\\SharedEnvs\\demo\\.venv'
        if (cmd === 'desktop_api_request') {
          const path = String(args?.path ?? '')
          const method = String(args?.method ?? 'GET')
          if (path.endsWith('/local-workspace/projects/proj-demo/workspace')) {
            return encodeJson(workspacePayload)
          }
          if (path.endsWith('/local-workspace/services/svc-1/confirm') && method === 'POST') {
            const rawBody = Buffer.from(String(args?.bodyB64 ?? ''), 'base64').toString('utf-8')
            const body = JSON.parse(rawBody)
            savedPayloads.push(body)
            return encodeJson({
              ...workspacePayload.bindings[0].services[0].service,
              launch_profile_json: body.launch_profile_json,
              version_no: 3,
            })
          }
          return { status: 404, headers: {}, body_b64: '' }
        }
        return null
      }),
    },
  }

  const wrapper = mount(LocalDevWorkspacePanel, {
    props: { projectId: 'proj-demo' },
    global: { plugins: [createPinia(), ElementPlus] },
  })
  try {
    await flushPromises()
    const card = wrapper.get('[data-testid="service-card-backend"]')
    expect(card.text()).toContain('PROCESS_EXITED_NONZERO')
    expect(card.text()).toContain('Process exited unexpectedly')

    const configBtn = card.findAll('button').find(btn => btn.text().includes('Configure'))!
    await configBtn.trigger('click')
    await flushPromises()

    const vm = wrapper.vm as unknown as { svcForm: { python_env_kind: string; external_venv_path: string } }
    vm.svcForm.python_env_kind = 'external_venv'
    await flushPromises()

    await wrapper.get('[data-testid="pick-external-venv-btn"]').trigger('click')
    await flushPromises()
    expect(vm.svcForm.external_venv_path).toBe('C:\\SharedEnvs\\demo\\.venv')

    await wrapper.get('form.form-stack').trigger('submit')
    await flushPromises()
    expect(savedPayloads).toHaveLength(1)
    expect(savedPayloads[0].launch_profile_json).toMatchObject({
      executable: 'python',
      args: ['-m', 'uvicorn', 'app.server:app'],
      port: 8000,
      python_env: { kind: 'external_venv', venv_path: 'C:\\SharedEnvs\\demo\\.venv' },
    })
  } finally {
    wrapper.unmount()
  }
})
