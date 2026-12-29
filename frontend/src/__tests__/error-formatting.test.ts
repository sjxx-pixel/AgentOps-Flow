import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia } from 'pinia'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '../api'
import Failure from '../components/Failure.vue'
import LocalDevWorkspacePanel from '../components/LocalDevWorkspacePanel.vue'
import { formatApiError, formatFailureReason } from '../errorFormat'
import { locale } from '../i18n'

afterEach(() => {
  vi.unstubAllGlobals()
  delete (window as { __TAURI__?: unknown }).__TAURI__
  locale.value = 'en-US'
})

describe('bilingual error formatting and Failure component', () => {
  it('renders clear localized Chinese and English messages without raw code clutter in the headline', () => {
    const err = new ApiError(
      422,
      'INVALID_LAUNCH_PROFILE',
      'External virtualenv path is required',
      'corr-1234',
    )

    locale.value = 'zh-CN'
    const zhWrapper = mount(Failure, {
      props: { error: err },
      global: { plugins: [ElementPlus] },
    })
    const zhTitle = zhWrapper.get('.el-alert__title').text()
    expect(zhTitle).toBe('服务启动配置无效')
    expect(zhTitle).not.toContain('INVALID_LAUNCH_PROFILE')
    expect(zhWrapper.text()).toContain('请填写或点击「浏览目录」选择外部共享虚拟环境的绝对路径')
    expect(zhWrapper.text()).not.toContain('Expected a direct')
    expect(zhWrapper.get('.failure-meta').text()).toContain('INVALID_LAUNCH_PROFILE')
    expect(zhWrapper.get('.failure-meta').text()).toContain('corr-1234')
    zhWrapper.unmount()

    locale.value = 'en-US'
    const enWrapper = mount(Failure, {
      props: { error: err },
      global: { plugins: [ElementPlus] },
    })
    const enTitle = enWrapper.get('.el-alert__title').text()
    expect(enTitle).toBe('Invalid launch profile')
    expect(enTitle).not.toContain('INVALID_LAUNCH_PROFILE')
    expect(enWrapper.text()).toContain('Enter or browse for the absolute path of the external shared virtualenv.')
    expect(enWrapper.get('.failure-meta').text()).toContain('Error Code')
    expect(enWrapper.get('.failure-meta').text()).toContain('INVALID_LAUNCH_PROFILE')
    enWrapper.unmount()
  })

  it('suppresses generic English boilerplate in Chinese mode and strips raw Python tracebacks', () => {
    locale.value = 'zh-CN'
    const generic = formatApiError(
      new ApiError(422, 'INVALID_LAUNCH_PROFILE', 'Expected a direct, shell-free launch profile'),
    )
    expect(generic?.title).toContain('服务启动配置无效')
    expect(generic?.detail).toBeUndefined()
    expect(generic?.title).not.toContain('Expected a direct')

    const tracebackErr = formatApiError(
      new ApiError(500, 'UNSAFE_ROOT', 'Traceback (most recent call last):\n  File "a.py", line 1\nValueError: UNSAFE_ROOT'),
    )
    expect(tracebackErr?.title).toContain('不能直接授权整个磁盘根目录')
    expect(tracebackErr?.detail).toBeUndefined()
  })

  it('localizes directory conflicts and hostd failure reasons in both languages', () => {
    const conflictErr = new ApiError(409, 'DIRECTORY_ALREADY_BOUND', 'Directory already bound', 'cid-9', {
      conflicts: [{ project_name: 'demo-app', project_status: 'ARCHIVED', relative_path: 'apps/demo' }],
    })
    locale.value = 'zh-CN'
    const zhConflict = formatApiError(conflictErr)
    expect(zhConflict?.title).toContain('该目录已被项目绑定')
    expect(zhConflict?.detail).toContain('demo-app')
    expect(zhConflict?.detail).toContain('已归档')

    const zhFail = formatFailureReason('PROCESS_EXITED_NONZERO')
    expect(zhFail?.title).toContain('服务进程异常退出')
    expect(zhFail?.code).toBe('PROCESS_EXITED_NONZERO')

    locale.value = 'en-US'
    const enFail = formatFailureReason('PORT_IN_USE_EXTERNAL')
    expect(enFail?.title).toContain('Port is already in use by an external process')
    expect(enFail?.code).toBe('PORT_IN_USE_EXTERNAL')
  })

  it('blocks empty external_venv path client-side with clear localized message and generic placeholder', async () => {
    locale.value = 'zh-CN'
    let confirmCalls = 0
    const workspacePayload = {
      project_id: 'proj-1',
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
            project_id: 'proj-1',
            discovery_digest: null,
            local_stack_evidence_json: null,
          },
          host_name: 'DESKTOP-local',
          host_status: 'ONLINE',
          root_display_label: 'demo',
          root_revoked_at: null,
          services: [
            {
              service: {
                id: 'svc-1',
                workspace_id: 'ws-1',
                version_no: 1,
                created_at: '2026-12-28T00:00:00Z',
                binding_id: 'bind-1',
                name: 'backend',
                service_kind: 'BACKEND',
                relative_root: '.',
                launch_profile_json: {
                  executable: 'python',
                  args: ['-m', 'uvicorn', 'app.server:app'],
                  port: 20000,
                  shell: false,
                },
                health_probe_json: { kind: 'HTTP', path: '/health', interval_seconds: 5, timeout_seconds: 2 },
                confirmed_by: 'admin',
                confirmed_at: '2026-12-28T00:00:00Z',
              },
              latest_runtime: null,
            },
          ],
        },
      ],
    }

    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.includes('/workspace')) return Response.json(workspacePayload)
      if (url.includes('/confirm')) {
        confirmCalls += 1
        return Response.json({})
      }
      return Response.json({})
    }))

    const wrapper = mount(LocalDevWorkspacePanel, {
      props: { projectId: 'proj-1' },
      global: { plugins: [createPinia(), ElementPlus] },
    })
    try {
      await flushPromises()
      const card = wrapper.get('[data-testid="service-card-backend"]')
      const configBtn = card.findAll('button').find(btn => btn.text().includes('配置'))!
      await configBtn.trigger('click')
      await flushPromises()

      const vm = wrapper.vm as unknown as { svcForm: { python_env_kind: string; external_venv_path: string } }
      vm.svcForm.python_env_kind = 'external_venv'
      vm.svcForm.external_venv_path = ''
      await flushPromises()

      const input = wrapper.get('input[data-testid="external-venv-path-input"]')
      expect(input.attributes('placeholder') ?? '').not.toContain('playground')

      await wrapper.get('form.form-stack').trigger('submit')
      await flushPromises()

      expect(confirmCalls).toBe(0)
      const alertText = wrapper.get('[role="alert"]').text()
      expect(alertText).toContain('服务启动配置无效')
      expect(alertText).toContain('请填写或点击「浏览目录」选择外部共享虚拟环境的绝对路径')
      expect(alertText).not.toContain('Expected a direct')
    } finally {
      wrapper.unmount()
    }
  })

  it('shows clear unhealthy probe guidance and supports uvicorn --factory & python -m launch profiles', async () => {
    locale.value = 'zh-CN'
    const saved: Array<Record<string, unknown>> = []
    const workspacePayload = {
      project_id: 'proj-ai',
      local_runtime_logs_enabled: true,
      summary: {
        overall_status: 'DEGRADED',
        host_status: 'ONLINE',
        total_services: 1,
        confirmed_services: 1,
        running_services: 1,
        healthy_services: 0,
        active_endpoints: ['http://127.0.0.1:20001'],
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
            project_id: 'proj-ai',
            discovery_digest: null,
            local_stack_evidence_json: null,
          },
          host_name: 'DESKTOP-local',
          host_status: 'ONLINE',
          root_display_label: 'demo-app',
          root_revoked_at: null,
          services: [
            {
              service: {
                id: 'svc-1',
                workspace_id: 'ws-1',
                version_no: 1,
                created_at: '2026-12-28T00:00:00Z',
                binding_id: 'bind-1',
                name: 'demo_web-python',
                service_kind: 'BACKEND',
                relative_root: '.',
                launch_profile_json: {
                  executable: 'python',
                  args: ['-m', 'uvicorn', 'demo_web.app:create_app', '--factory'],
                  port: 8080,
                  shell: false,
                  python_env: { kind: 'project_venv', relative_dir: '.venv' },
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
                status: 'RUNNING',
                health_status: 'UNHEALTHY',
                os_pid: 81452,
                target_port: 8080,
                observed_port: 8080,
                is_temporary_port: false,
                started_at: '2026-12-28T10:00:00Z',
                finished_at: null,
                failure_reason: null,
                port_lease: { id: 'l1', workspace_id: 'ws-1', version_no: 1, created_at: '2026-12-28T10:00:00Z', bind_address: '127.0.0.1', port: 8080, protocol: 'TCP', leased_until: '2099-01-01T00:00:00Z' },
              },
            },
          ],
        },
      ],
    }

    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.includes('/workspace')) return Response.json(workspacePayload)
      if (url.includes('/confirm')) {
        saved.push(JSON.parse(String(init?.body ?? '{}')))
        return Response.json({ ...workspacePayload.bindings[0].services[0].service, version_no: 2 })
      }
      return Response.json({})
    }))

    const wrapper = mount(LocalDevWorkspacePanel, {
      props: { projectId: 'proj-ai' },
      global: { plugins: [createPinia(), ElementPlus] },
    })
    try {
      await flushPromises()
      expect(wrapper.text()).toContain('健康检查异常')
      expect(wrapper.text()).toContain('健康检查未通过')
      const hint = wrapper.get('[data-testid="unhealthy-probe-hint"]').text()
      expect(hint).toContain('HTTP /health')
      expect(hint).toContain('TCP')

      // Verify openConfigureService detects uvicorn --factory and saves python_module cleanly
      const vm = wrapper.vm as unknown as {
        openConfigureService: (svc: unknown) => void
        svcForm: { runtime_mode: string; entrypoint: string; uvicorn_factory: boolean }
      }
      vm.openConfigureService(workspacePayload.bindings[0].services[0].service)
      await flushPromises()
      expect(vm.svcForm.runtime_mode).toBe('uvicorn')
      expect(vm.svcForm.entrypoint).toBe('demo_web.app:create_app')
      expect(vm.svcForm.uvicorn_factory).toBe(true)

      await wrapper.get('form.form-stack').trigger('submit')
      await flushPromises()
      expect(saved[0].launch_profile_json).toMatchObject({
        args: ['-m', 'uvicorn', 'demo_web.app:create_app', '--factory'],
      })

      vm.openConfigureService(workspacePayload.bindings[0].services[0].service)
      await flushPromises()
      vm.svcForm.runtime_mode = 'python_module'
      vm.svcForm.entrypoint = 'demo_web'
      await flushPromises()
      await wrapper.get('form.form-stack').trigger('submit')
      await flushPromises()
      expect(saved[1].launch_profile_json).toMatchObject({
        args: ['-m', 'demo_web'],
      })
    } finally {
      wrapper.unmount()
    }
  })
})
