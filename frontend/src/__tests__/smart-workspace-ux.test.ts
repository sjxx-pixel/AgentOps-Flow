import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia } from 'pinia'
import { afterEach, describe, expect, it, vi } from 'vitest'
import LocalDevWorkspacePanel from '../components/LocalDevWorkspacePanel.vue'
import { locale } from '../i18n'
import {
  classifyBindAddress,
  diagnoseExitLogs,
  isValidBindIp,
  parseEnvVarsInput,
  parseExtraArgsInput,
} from '../localDiagnostics'

afterEach(() => {
  vi.unstubAllGlobals()
  locale.value = 'en-US'
})

describe('localDiagnostics helpers', () => {
  it('classifies local, Tailscale, LAN, and custom bind addresses accurately', () => {
    expect(classifyBindAddress('127.0.0.1', ['100.64.0.10']).scope).toBe('local')
    expect(classifyBindAddress('0.0.0.0', ['100.64.0.10']).scope).toBe('lan')
    const ts = classifyBindAddress('100.64.0.10', ['100.64.0.10'])
    expect(ts.scope).toBe('tailscale')
    expect(ts.tailscaleIp).toBe('100.64.0.10')
    expect(classifyBindAddress('192.168.1.20', ['100.64.0.10'])).toMatchObject({
      scope: 'custom',
      customIp: '192.168.1.20',
    })
    expect(isValidBindIp('100.64.0.10')).toBe(true)
    expect(isValidBindIp('0.0.0.0')).toBe(true)
    expect(isValidBindIp('224.0.0.1')).toBe(false)
    expect(isValidBindIp('bad-host')).toBe(false)
  })

  it('parses extra CLI args and KEY=VALUE env vars', () => {
    expect(parseExtraArgsInput('--config "configs/my app.yaml" --log-level debug')).toEqual([
      '--config',
      'configs/my app.yaml',
      '--log-level',
      'debug',
    ])
    expect(parseEnvVarsInput('LOG_LEVEL=debug\n# comment\nMODE=dev')).toEqual({
      envVars: { LOG_LEVEL: 'debug', MODE: 'dev' },
    })
    expect(parseEnvVarsInput('BAD_LINE_NO_EQUALS').invalidLine).toBe('BAD_LINE_NO_EQUALS')
  })

  it('diagnoses ModuleNotFoundError and recommends switching to detected project .venv', () => {
    const diag = diagnoseExitLogs(
      [{ seq: 1, ts: '2026-12-28T00:00:00Z', stream: 'stderr', text: "ModuleNotFoundError: No module named 'cv2'" }],
      {
        id: 'svc-1',
        workspace_id: 'ws-1',
        version_no: 1,
        binding_id: 'bind-1',
        name: 'demo_web-python',
        service_kind: 'BACKEND',
        relative_root: '.',
        launch_profile_json: {
          executable: 'python',
          args: ['-m', 'uvicorn', 'demo_web.app:create_app', '--factory'],
          port: 8080,
          shell: false,
          python_env: { kind: 'external_venv', venv_path: 'C:\\shared\\demo\\.venv' },
        },
        health_probe_json: { kind: 'TCP', interval_seconds: 5, timeout_seconds: 2 },
        confirmed_by: 'admin',
        confirmed_at: '2026-12-28T00:00:00Z',
      },
      [{ kind: 'project_venv', relative_dir: '.venv' }],
    )
    expect(diag).toEqual({
      kind: 'MISSING_MODULE',
      moduleName: 'cv2',
      action: 'SWITCH_PROJECT_VENV',
      suggestedVenvDir: '.venv',
    })
  })
})

describe('LocalDevWorkspacePanel smart UX', () => {
  it('offers 1-click quick-fix to project .venv on cv2 crash, saves Tailscale bind + reload, and re-detects', async () => {
    locale.value = 'en-US'
    const calls: Array<{ method: string; url: string; body?: unknown }> = []

    const workspacePayload = {
      project_id: 'proj-ai',
      local_runtime_logs_enabled: true,
      summary: {
        project_id: 'proj-ai',
        host_name: 'DESKTOP-local',
        host_status: 'ONLINE',
        overall_status: 'FAILED',
        total_services: 2,
        confirmed_services: 1,
        running_services: 0,
        healthy_services: 0,
        unhealthy_services: 0,
        unknown_services: 0,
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
            project_id: 'proj-ai',
            discovery_digest: null,
            local_stack_evidence_json: {
              python_envs_detected: [{ kind: 'project_venv', relative_dir: '.venv' }],
              host_environments: {
                conda_envs: ['ml-dev'],
                has_uv: true,
                has_node: true,
                package_managers: ['npm'],
                network_addresses: { tailscale_ips: ['100.64.0.10'], lan_ips: ['192.168.1.25'] },
              },
            },
          },
          host_name: 'DESKTOP-local',
          host_status: 'ONLINE',
          host_os_family: 'WINDOWS',
          root_display_label: 'Demo-App',
          root_revoked_at: null,
          services: [
            {
              service: {
                id: 'svc-be',
                workspace_id: 'ws-1',
                version_no: 2,
                created_at: '2026-12-28T00:00:00Z',
                binding_id: 'bind-1',
                name: 'demo_web-python',
                service_kind: 'BACKEND',
                relative_root: '.',
                launch_profile_json: {
                  executable: 'python',
                  args: ['-m', 'uvicorn', 'demo_web.app:create_app', '--factory'],
                  port: 20002,
                  shell: false,
                  python_env: { kind: 'external_venv', venv_path: 'C:\\shared\\demo\\.venv' },
                },
                health_probe_json: { kind: 'TCP', interval_seconds: 5, timeout_seconds: 2 },
                confirmed_by: 'admin',
                confirmed_at: '2026-12-28T00:00:00Z',
              },
              latest_runtime: {
                id: 'rt-crash',
                workspace_id: 'ws-1',
                version_no: 1,
                created_at: '2026-12-28T00:00:00Z',
                service_id: 'svc-be',
                host_id: 'host-1',
                client_run_token: 'tok-1',
                status: 'EXITED',
                health_status: 'UNKNOWN',
                os_pid: 1234,
                process_started_at: '2026-12-28T00:00:00Z',
                os_group_id: 'Local\\aof-test',
                started_at: '2026-12-28T00:00:00Z',
                finished_at: '2026-12-28T00:00:01Z',
                failure_reason: 'PROCESS_EXITED_NONZERO',
                port_lease: null,
              },
            },
            {
              service: {
                id: 'svc-fe',
                workspace_id: 'ws-1',
                version_no: 1,
                created_at: '2026-12-28T00:00:00Z',
                binding_id: 'bind-1',
                name: 'web-frontend',
                service_kind: 'FRONTEND',
                relative_root: 'web',
                launch_profile_json: {
                  kind: 'package_script',
                  executable: 'npm',
                  script_name: 'dev',
                  script_command: 'vite',
                  script_sha256: 'b16efac145e9242cfb05d739a8509ac7295f381108dce0f753e52a1aaf48e7a1',
                  port: 5173,
                  shell: false,
                },
                health_probe_json: { kind: 'TCP', interval_seconds: 5, timeout_seconds: 2 },
                confirmed_by: null,
                confirmed_at: null,
              },
              latest_runtime: null,
            },
          ],
        },
      ],
    }

    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      const method = (init?.method ?? 'GET').toUpperCase()
      const body = init?.body ? JSON.parse(String(init.body)) : undefined
      calls.push({ method, url, body })

      if (url.endsWith('/local-workspace/projects/proj-ai/workspace')) {
        return new Response(JSON.stringify(workspacePayload), { status: 200, headers: { 'content-type': 'application/json' } })
      }
      if (url.includes('/local-workspace/runtimes/rt-crash/logs')) {
        return new Response(
          JSON.stringify({
            runtime_id: 'rt-crash',
            status: 'EXITED',
            lines: [{ seq: 63, ts: '2026-12-28T00:00:01Z', stream: 'stderr', text: "ModuleNotFoundError: No module named 'cv2'" }],
            next_cursor: 63,
            first_seq: 63,
            total_retained_lines: 1,
            total_retained_bytes: 40,
            truncated: false,
            dropped_lines: 0,
            dropped_bytes: 0,
            max_lines: 500,
            max_bytes: 262144,
          }),
          { status: 200, headers: { 'content-type': 'application/json' } },
        )
      }
      if (url.endsWith('/local-workspace/services/svc-be/confirm')) {
        return new Response(
          JSON.stringify({
            ...workspacePayload.bindings[0].services[0].service,
            launch_profile_json: body.launch_profile_json ?? workspacePayload.bindings[0].services[0].service.launch_profile_json,
            version_no: 3,
          }),
          { status: 200, headers: { 'content-type': 'application/json' } },
        )
      }
      if (url.endsWith('/local-workspace/services/svc-fe/confirm')) {
        return new Response(
          JSON.stringify({
            ...workspacePayload.bindings[0].services[1].service,
            confirmed_by: 'admin',
            confirmed_at: '2026-12-28T00:01:00Z',
            version_no: 2,
          }),
          { status: 200, headers: { 'content-type': 'application/json' } },
        )
      }
      if (url.endsWith('/start')) {
        return new Response(
          JSON.stringify({
            id: 'rt-new',
            workspace_id: 'ws-1',
            version_no: 1,
            created_at: '2026-12-28T00:01:00Z',
            service_id: 'svc-be',
            host_id: 'host-1',
            client_run_token: 'tok-2',
            status: 'STARTING',
            health_status: 'UNKNOWN',
            os_pid: null,
            process_started_at: null,
            os_group_id: null,
            started_at: null,
            finished_at: null,
            failure_reason: null,
            port_lease: null,
          }),
          { status: 202, headers: { 'content-type': 'application/json' } },
        )
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'content-type': 'application/json' } })
    }))

    const wrapper = mount(LocalDevWorkspacePanel, {
      props: { projectId: 'proj-ai' },
      global: { plugins: [createPinia(), ElementPlus] },
    })
    try {
      await flushPromises()
      // 1. Quick-fix box detects cv2 + project .venv and switches + restarts in 1 click
      const fixBox = wrapper.get('[data-testid="exit-quick-fix-box"]')
      expect(fixBox.text()).toContain('cv2')
      await wrapper.get('[data-testid="quick-fix-venv-btn"]').trigger('click')
      await flushPromises()
      const confirmCall = calls.find(c => c.url.endsWith('/services/svc-be/confirm'))
      expect(confirmCall?.body).toMatchObject({
        launch_profile_json: {
          python_env: { kind: 'project_venv', relative_dir: '.venv' },
        },
      })
      expect(calls.some(c => c.url.endsWith('/services/svc-be/start'))).toBe(true)

      // 2. Unconfirmed frontend card offers 1-click Confirm & Start
      await wrapper.get('[data-testid="quick-confirm-start-btn"]').trigger('click')
      await flushPromises()
      expect(calls.some(c => c.url.endsWith('/services/svc-fe/confirm'))).toBe(true)
      expect(calls.some(c => c.url.endsWith('/services/svc-fe/start'))).toBe(true)

      // 3. Configure dialog saves Tailscale IP + reload + extra_args + env_vars
      const beCard = wrapper.get('[data-testid="service-card-demo_web-python"]')
      const cfgBtn = beCard.findAll('button').find(b => b.text().includes('Configure'))!
      await cfgBtn.trigger('click')
      await flushPromises()

      const vm = wrapper.vm as unknown as {
        svcForm: {
          bind_scope: string
          tailscale_ip: string
          uvicorn_reload: boolean
          extra_args_text: string
          env_vars_text: string
        }
      }
      vm.svcForm.bind_scope = 'tailscale'
      vm.svcForm.tailscale_ip = '100.64.0.10'
      vm.svcForm.uvicorn_reload = true
      vm.svcForm.extra_args_text = '--log-level debug'
      vm.svcForm.env_vars_text = 'MODE=mobile'
      await wrapper.get('form.form-stack').trigger('submit')
      await flushPromises()

      const lastConfirm = [...calls].reverse().find(c => c.url.endsWith('/services/svc-be/confirm'))
      expect(lastConfirm?.body).toMatchObject({
        launch_profile_json: {
          bind_address: '100.64.0.10',
          reload: true,
          extra_args: ['--log-level', 'debug'],
          env_vars: { MODE: 'mobile' },
        },
      })
    } finally {
      wrapper.unmount()
    }
  })

  it('disables live services in re-detect modal, preserves custom launch options on apply, and fills package_script & resets external_venv in single-service auto-detect (P0-08)', async () => {
    locale.value = 'en-US'
    const calls: Array<{ method: string; url: string; body?: unknown }> = []

    const workspacePayload = {
      project_id: 'proj-p08',
      local_runtime_logs_enabled: false,
      summary: {
        project_id: 'proj-p08',
        host_name: 'DESKTOP-local',
        host_status: 'ONLINE',
        overall_status: 'PARTIAL',
        total_services: 2,
        confirmed_services: 2,
        running_services: 1,
        healthy_services: 1,
        unhealthy_services: 0,
        unknown_services: 0,
        active_endpoints: ['http://127.0.0.1:5173'],
      },
      bindings: [
        {
          binding: {
            id: 'bind-1',
            workspace_id: 'ws-1',
            version_no: 1,
            host_id: 'host-1',
            authorized_root_id: 'root-1',
            relative_path: '.',
            project_id: 'proj-p08',
            discovery_digest: 'd'.repeat(64),
            local_stack_evidence_json: null,
          },
          host_name: 'DESKTOP-local',
          host_status: 'ONLINE',
          host_os_family: 'WINDOWS',
          root_display_label: 'Work',
          root_revoked_at: null,
          services: [
            {
              service: {
                id: 'svc-be',
                workspace_id: 'ws-1',
                version_no: 3,
                binding_id: 'bind-1',
                name: 'backend-api',
                service_kind: 'BACKEND',
                relative_root: '.',
                launch_profile_json: {
                  executable: 'python',
                  args: ['-m', 'uvicorn', 'app.main:app'],
                  port: 8000,
                  bind_address: '100.64.0.10',
                  shell: false,
                  python_env: { kind: 'external_venv', venv_path: 'C:\\shared\\.venv' },
                  reload: true,
                  extra_args: ['--log-level', 'debug'],
                  env_vars: { MODE: 'dev' },
                },
                health_probe_json: { kind: 'HTTP', path: '/health', interval_seconds: 5, timeout_seconds: 2 },
                confirmed_by: 'admin',
                confirmed_at: '2026-12-28T00:00:00Z',
              },
              latest_runtime: null,
            },
            {
              service: {
                id: 'svc-fe',
                workspace_id: 'ws-1',
                version_no: 2,
                binding_id: 'bind-1',
                name: 'web-frontend',
                service_kind: 'FRONTEND',
                relative_root: 'web',
                launch_profile_json: {
                  kind: 'package_script',
                  executable: 'npm',
                  script_name: 'dev',
                  script_command: 'vite',
                  script_sha256: 'a'.repeat(64),
                  port: 5173,
                  shell: false,
                },
                health_probe_json: { kind: 'TCP', interval_seconds: 5, timeout_seconds: 2 },
                confirmed_by: 'admin',
                confirmed_at: '2026-12-28T00:00:00Z',
              },
              latest_runtime: {
                id: 'rt-fe-live',
                workspace_id: 'ws-1',
                version_no: 1,
                service_id: 'svc-fe',
                host_id: 'host-1',
                client_run_token: 'tok-live',
                status: 'RUNNING',
                health_status: 'HEALTHY',
                os_pid: 9001,
                process_started_at: '2026-12-28T00:00:00Z',
                os_group_id: null,
                started_at: '2026-12-28T00:00:00Z',
                finished_at: null,
                failure_reason: null,
                port_lease: { id: 'l-fe', bind_address: '127.0.0.1', port: 5173, protocol: 'tcp', leased_until: '2026-12-28T01:00:00Z' },
              },
            },
          ],
        },
      ],
    }

    const detectedProject = {
      relative_path: '.',
      suggested_name: 'proj-p08',
      discovery_digest: 'e'.repeat(64),
      classification: 'APP_PROJECT',
      signals: [],
      recommended_selected: true,
      has_git: false,
      has_compose: false,
      has_env_file: false,
      has_env_example: false,
      languages: ['Python', 'TypeScript'],
      frameworks: ['FastAPI', 'Vite'],
      package_managers: ['pnpm'],
      python_envs_detected: [{ kind: 'project_venv', relative_dir: '.venv' }],
      external_dependencies: [],
      service_relations: [],
      evidence_paths: [],
      services: [
        {
          name: 'backend-api',
          service_kind: 'BACKEND',
          relative_root: '.',
          launch_profile_json: {
            executable: 'python',
            args: ['-m', 'uvicorn', 'app.main:app'],
            port: 8008,
            shell: false,
            python_env: { kind: 'project_venv', relative_dir: '.venv' },
          },
          health_probe_json: { kind: 'HTTP', path: '/health', interval_seconds: 5, timeout_seconds: 2 },
        },
        {
          name: 'web-frontend',
          service_kind: 'FRONTEND',
          relative_root: 'web',
          launch_profile_json: {
            kind: 'package_script',
            executable: 'pnpm',
            script_name: 'start:web',
            script_command: 'vite --host 0.0.0.0',
            script_sha256: 'c'.repeat(64),
            port: 5174,
            shell: false,
          },
          health_probe_json: { kind: 'TCP', interval_seconds: 5, timeout_seconds: 2 },
        },
      ],
    }

    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      const method = (init?.method ?? 'GET').toUpperCase()
      const body = init?.body ? JSON.parse(String(init.body)) : undefined
      calls.push({ method, url, body })

      if (url.endsWith('/local-workspace/projects/proj-p08/workspace')) {
        return Response.json(workspacePayload)
      }
      if (url.endsWith('/local-workspace/roots/root-1/discover')) {
        return Response.json({
          id: 'cmd-redetect',
          status: 'SUCCEEDED',
          result_json: { mode: 'inspect', project: detectedProject },
        }, { status: 202 })
      }
      if (url.endsWith('/local-workspace/bindings/bind-1/evidence')) {
        return Response.json({ id: 'bind-1', version_no: 2 })
      }
      if (url.includes('/local-workspace/services/') && url.endsWith('/confirm')) {
        return Response.json({ id: 'svc-ok', version_no: 4, confirmed_at: '2026-12-28T00:05:00Z' })
      }
      return Response.json({})
    }))

    const overlayStub = {
      props: ['modelValue'],
      emits: ['update:modelValue', 'close'],
      template: '<div v-if="modelValue"><slot /><slot name="footer" /></div>',
    }
    const wrapper = mount(LocalDevWorkspacePanel, {
      props: { projectId: 'proj-p08' },
      global: { plugins: [createPinia(), ElementPlus], stubs: { ElDialog: overlayStub, ElDrawer: overlayStub } },
    })
    try {
      await flushPromises()

      // 1. Batch Re-detect: running web-frontend is pre-unchecked, disabled, and tagged; stopped backend-api is checked
      await wrapper.get('[data-testid="redetect-services-btn"]').trigger('click')
      await flushPromises()

      const feRow = wrapper.get('[data-testid="redetect-item-web-frontend"]')
      const feCheckbox = feRow.get<HTMLInputElement>('input[type="checkbox"]')
      expect(feCheckbox.element.checked).toBe(false)
      expect(feCheckbox.element.disabled).toBe(true)
      expect(feRow.get('[data-testid="redetect-live-blocked-tag"]').text()).toContain('Stop service before applying')

      const beRow = wrapper.get('[data-testid="redetect-item-backend-api"]')
      const beCheckbox = beRow.get<HTMLInputElement>('input[type="checkbox"]')
      expect(beCheckbox.element.checked).toBe(true)
      expect(beCheckbox.element.disabled).toBe(false)

      // Applying only updates stopped backend-api (never live web-frontend) and preserves bind_address, extra_args, env_vars, reload
      await wrapper.get('[data-testid="apply-redetect-btn"]').trigger('click')
      await flushPromises()

      expect(calls.some(c => c.url.endsWith('/services/svc-fe/confirm'))).toBe(false)
      const beConfirm = calls.find(c => c.url.endsWith('/services/svc-be/confirm'))
      expect(beConfirm?.body).toMatchObject({
        launch_profile_json: {
          port: 8008,
          bind_address: '100.64.0.10',
          python_env: { kind: 'project_venv', relative_dir: '.venv' },
          reload: true,
          extra_args: ['--log-level', 'debug'],
          env_vars: { MODE: 'dev' },
        },
      })

      // 2. Single-service Auto-detect & Fill inside Configure dialog:
      // (a) Backend switching from external_venv -> project_venv resets external_venv_path cleanly
      const beCard = wrapper.get('[data-testid="service-card-backend-api"]')
      await beCard.findAll('button').find(b => b.text().includes('Configure'))!.trigger('click')
      await flushPromises()
      const vm = wrapper.vm as unknown as {
        svcForm: {
          runtime_mode: string
          python_env_kind: string
          external_venv_path: string
          package_manager: string
          script_name: string
          script_command: string
          port: number
        }
        openConfigureService: (svc: unknown) => void
      }
      expect(vm.svcForm.external_venv_path).toBe('C:\\shared\\.venv')
      await wrapper.get('[data-testid="dialog-redetect-btn"]').trigger('click')
      await flushPromises()
      expect(vm.svcForm.python_env_kind).toBe('project_venv')
      expect(vm.svcForm.external_venv_path).toBe('')
      expect(vm.svcForm.port).toBe(8008)

      // (b) Frontend package_script populates package_manager, script_name, and script_command so script_sha256 matches
      vm.openConfigureService(workspacePayload.bindings[0].services[1].service)
      await flushPromises()
      await wrapper.get('[data-testid="dialog-redetect-btn"]').trigger('click')
      await flushPromises()
      expect(vm.svcForm.runtime_mode).toBe('package_script')
      expect(vm.svcForm.package_manager).toBe('pnpm')
      expect(vm.svcForm.script_name).toBe('start:web')
      expect(vm.svcForm.script_command).toBe('vite --host 0.0.0.0')
      expect(vm.svcForm.port).toBe(5174)

      calls.length = 0
      await wrapper.get('form.form-stack').trigger('submit')
      await vi.waitFor(() => {
        expect(calls.find(c => c.url.endsWith('/services/svc-fe/confirm'))).toBeDefined()
      })
      const feSaved = calls.find(c => c.url.endsWith('/services/svc-fe/confirm'))
      expect(feSaved?.body).toMatchObject({
        launch_profile_json: {
          kind: 'package_script',
          executable: 'pnpm',
          script_name: 'start:web',
          script_command: 'vite --host 0.0.0.0',
          port: 5174,
        },
      })
      const savedSha = (feSaved?.body as { launch_profile_json: { script_sha256: string } }).launch_profile_json.script_sha256
      expect(savedSha).toMatch(/^[0-9a-f]{64}$/)
      expect(savedSha).not.toBe('a'.repeat(64))
    } finally {
      wrapper.unmount()
    }
  })

  it('matches discovered services strictly 1-to-1 during Re-detect so sibling backends never double-confirm the same existing service (STALE_VERSION)', async () => {
    const calls: Array<{ url: string; method: string; body: Record<string, unknown> }> = []
    let beVersion = 1
    let feVersion = 1
    const workspacePayload = {
      project_id: 'proj-multi-be',
      summary: {
        host_name: 'Desktop',
        host_status: 'ONLINE',
        overall_status: 'STOPPED',
        total_services: 2,
        running_services: 0,
        healthy_services: 0,
        active_ports: [],
        active_endpoints: [],
      },
      bindings: [
        {
          binding: {
            id: 'bind-1',
            workspace_id: 'ws-1',
            version_no: 1,
            created_at: '2026-12-29T00:00:00Z',
            project_id: 'proj-multi-be',
            host_id: 'host-1',
            authorized_root_id: 'root-1',
            relative_path: '.',
            discovery_digest: 'd1',
            local_stack_evidence_json: {},
            confirmed_at: '2026-12-29T00:00:00Z',
            confirmed_by: 'admin',
          },
          host_display_name: 'Desktop',
          host_status: 'ONLINE',
          root_display_label: 'demo',
          root_revoked_at: null,
          services: [
            {
              service: {
                id: 'svc-be',
                workspace_id: 'ws-1',
                version_no: beVersion,
                created_at: '2026-12-29T00:00:00Z',
                binding_id: 'bind-1',
                name: 'backend',
                service_kind: 'BACKEND',
                relative_root: '.',
                launch_profile_json: {
                  executable: 'python',
                  args: ['-m', 'uvicorn', 'app.server:app'],
                  port: 8000,
                  bind_address: '127.0.0.1',
                },
                health_probe_json: { kind: 'TCP', path: '/health', interval_seconds: 5, timeout_seconds: 2 },
                confirmed_by: 'admin',
                confirmed_at: '2026-12-29T00:00:00Z',
              },
              latest_runtime: null,
            },
            {
              service: {
                id: 'svc-fe',
                workspace_id: 'ws-1',
                version_no: feVersion,
                created_at: '2026-12-29T00:00:00Z',
                binding_id: 'bind-1',
                name: 'web-frontend',
                service_kind: 'FRONTEND',
                relative_root: 'web',
                launch_profile_json: {
                  kind: 'package_script',
                  executable: 'pnpm',
                  script_name: 'dev',
                  script_command: 'vite',
                  script_sha256: 'a'.repeat(64),
                  port: 5173,
                  bind_address: '127.0.0.1',
                },
                health_probe_json: { kind: 'TCP', path: '/', interval_seconds: 5, timeout_seconds: 2 },
                confirmed_by: 'admin',
                confirmed_at: '2026-12-29T00:00:00Z',
              },
              latest_runtime: null,
            },
          ],
        },
      ],
    }

    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      const method = init?.method ?? 'GET'
      const body = init?.body ? JSON.parse(String(init.body)) : {}
      calls.push({ url, method, body })

      if (url.endsWith('/local-workspace/projects/proj-multi-be/workspace')) {
        workspacePayload.bindings[0].services[0].service.version_no = beVersion
        workspacePayload.bindings[0].services[1].service.version_no = feVersion
        return new Response(JSON.stringify(workspacePayload), { status: 200, headers: { 'content-type': 'application/json' } })
      }
      if (url.includes('/local-workspace/hosts')) {
        return new Response(JSON.stringify({ items: [{ id: 'host-1', status: 'ONLINE', display_name: 'Desktop' }], total: 1, page: 1, page_size: 50 }), { status: 200, headers: { 'content-type': 'application/json' } })
      }
      if (url.endsWith('/local-workspace/roots/root-1/discover')) {
        return new Response(
          JSON.stringify({
            id: 'cmd-rd',
            status: 'SUCCEEDED',
            result_json: {
              project: {
                discovery_digest: 'd2',
                languages: ['Python', 'Node.js'],
                frameworks: ['FastAPI'],
                package_managers: ['pip', 'pnpm'],
                python_envs_detected: [],
                external_dependencies: [],
                service_relations: [],
                services: [
                  {
                    name: 'backend',
                    service_kind: 'BACKEND',
                    relative_root: '.',
                    launch_profile_json: { executable: 'python', args: ['-m', 'uvicorn', 'app.server:app'], port: 8000 },
                    health_probe_json: { kind: 'TCP', path: '/health', interval_seconds: 5, timeout_seconds: 2 },
                  },
                  {
                    name: 'backend-2',
                    service_kind: 'BACKEND',
                    relative_root: '.',
                    launch_profile_json: { executable: 'python', args: ['-m', 'uvicorn', 'src.api.server:app'], port: 8001 },
                    health_probe_json: { kind: 'TCP', path: '/health', interval_seconds: 5, timeout_seconds: 2 },
                  },
                  {
                    name: 'web-frontend',
                    service_kind: 'FRONTEND',
                    relative_root: 'web',
                    launch_profile_json: { kind: 'package_script', executable: 'pnpm', script_name: 'dev', script_command: 'vite', script_sha256: 'b'.repeat(64), port: 5173 },
                    health_probe_json: { kind: 'TCP', path: '/', interval_seconds: 5, timeout_seconds: 2 },
                  },
                ],
              },
            },
          }),
          { status: 200, headers: { 'content-type': 'application/json' } },
        )
      }
      if (url.endsWith('/local-workspace/bindings/bind-1/evidence')) {
        return new Response(JSON.stringify(workspacePayload.bindings[0].binding), { status: 200, headers: { 'content-type': 'application/json' } })
      }
      if (url.endsWith('/local-workspace/services/svc-be/confirm')) {
        if (body.version_no !== beVersion) {
          return new Response(JSON.stringify({ error: { code: 'STALE_VERSION', message: 'Stale' } }), { status: 409, headers: { 'content-type': 'application/json' } })
        }
        beVersion += 1
        return new Response(JSON.stringify({ ...workspacePayload.bindings[0].services[0].service, version_no: beVersion }), { status: 200, headers: { 'content-type': 'application/json' } })
      }
      if (url.endsWith('/local-workspace/services/svc-fe/confirm')) {
        if (body.version_no !== feVersion) {
          return new Response(JSON.stringify({ error: { code: 'STALE_VERSION', message: 'Stale' } }), { status: 409, headers: { 'content-type': 'application/json' } })
        }
        feVersion += 1
        return new Response(JSON.stringify({ ...workspacePayload.bindings[0].services[1].service, version_no: feVersion }), { status: 200, headers: { 'content-type': 'application/json' } })
      }
      if (url.endsWith('/local-workspace/bindings/bind-1/services') && method === 'POST') {
        return new Response(JSON.stringify({ id: 'svc-be-2', version_no: 1, name: 'backend-2', service_kind: 'BACKEND', relative_root: '.', launch_profile_json: body.launch_profile_json }), { status: 201, headers: { 'content-type': 'application/json' } })
      }
      if (url.endsWith('/local-workspace/services/svc-be-2/confirm')) {
        return new Response(JSON.stringify({ id: 'svc-be-2', version_no: 2, name: 'backend-2', service_kind: 'BACKEND', relative_root: '.', launch_profile_json: body.launch_profile_json }), { status: 200, headers: { 'content-type': 'application/json' } })
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'content-type': 'application/json' } })
    }))

    const wrapper = mount(LocalDevWorkspacePanel, {
      props: { projectId: 'proj-multi-be' },
      attachTo: document.body,
      global: { plugins: [createPinia(), ElementPlus] },
    })
    try {
      await flushPromises()
      await wrapper.get('[data-testid="redetect-services-btn"]').trigger('click')
      await flushPromises()

      const be1Row = document.body.querySelector('[data-testid="redetect-item-backend"]')!
      const be2Row = document.body.querySelector('[data-testid="redetect-item-backend-2"]')!
      const feRow = document.body.querySelector('[data-testid="redetect-item-web-frontend"]')!
      expect(be1Row.textContent).toContain('Update Existing')
      expect(be2Row.textContent).toContain('Add New')
      expect(feRow.textContent).toContain('Update Existing')

      ;(document.body.querySelector('[data-testid="apply-redetect-btn"]') as HTMLButtonElement).click()
      await vi.waitFor(() => {
        expect(calls.filter(c => c.url.endsWith('/services/svc-fe/confirm'))).toHaveLength(1)
      })
      await flushPromises()

      // svc-be confirmed ONCE (never double-confirmed), backend-2 created as new service
      expect(calls.filter(c => c.url.endsWith('/services/svc-be/confirm'))).toHaveLength(1)
      expect(calls.filter(c => c.url.endsWith('/bindings/bind-1/services') && c.method === 'POST')).toHaveLength(1)
      expect(calls.filter(c => c.url.endsWith('/services/svc-be-2/confirm'))).toHaveLength(1)
      expect(calls.filter(c => c.url.endsWith('/services/svc-fe/confirm'))).toHaveLength(1)
    } finally {
      wrapper.unmount()
    }
  })

  it('folds secondary toolbar actions into More dropdown, uses honest Re-detect Services copy, and avoids duplicate View Logs buttons', async () => {
    const workspacePayload = {
      project_id: 'proj-clean-ui',
      local_runtime_logs_enabled: true,
      summary: {
        project_id: 'proj-clean-ui',
        host_name: 'dev-host',
        host_status: 'ONLINE',
        total_services: 1,
        confirmed_services: 1,
        running_services: 0,
        healthy_services: 0,
        unhealthy_services: 0,
        unknown_services: 0,
        overall_status: 'FAILED',
        active_endpoints: [],
      },
      bindings: [
        {
          binding: {
            id: 'bind-clean',
            workspace_id: 'ws-1',
            version_no: 1,
            host_id: 'host-1',
            authorized_root_id: 'root-1',
            relative_path: 'demo',
            project_id: 'proj-clean-ui',
            discovery_digest: 'd'.repeat(64),
            local_stack_evidence_json: { python_envs_detected: [] },
          },
          host_name: 'dev-host',
          host_status: 'ONLINE',
          host_os_family: 'WINDOWS',
          root_display_label: 'Work',
          root_revoked_at: null,
          services: [
            {
              service: {
                id: 'svc-be',
                workspace_id: 'ws-1',
                version_no: 2,
                binding_id: 'bind-clean',
                name: 'backend',
                service_kind: 'BACKEND',
                relative_root: '.',
                launch_profile_json: {
                  executable: 'python',
                  args: ['-m', 'uvicorn', 'src.api.server:app'],
                  port: 8018,
                  shell: false,
                  python_env: { kind: 'external_venv', venv_path: 'C:\\shared\\.venv' },
                },
                health_probe_json: { kind: 'HTTP', path: '/health', interval_seconds: 5, timeout_seconds: 2 },
                confirmed_by: 'admin',
                confirmed_at: '2026-12-29T00:00:00Z',
              },
              latest_runtime: {
                id: 'rt-fail',
                workspace_id: 'ws-1',
                service_id: 'svc-be',
                status: 'EXITED',
                health_status: 'UNHEALTHY',
                configured_port: 8018,
                target_port: 8018,
                is_temporary_port: false,
                failure_reason: 'PROCESS_EXITED_NONZERO',
                version_no: 1,
              },
            },
          ],
        },
      ],
    }

    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.endsWith('/local-workspace/projects/proj-clean-ui/workspace')) {
        return Response.json(workspacePayload)
      }
      if (url.includes('/local-workspace/runtimes/rt-fail/logs')) {
        return Response.json({
          runtime_id: 'rt-fail',
          status: 'EXITED',
          lines: [{ seq: 1, ts: '2026-12-29T00:00:01Z', stream: 'stderr', text: "ModuleNotFoundError: No module named 'fastapi'" }],
          next_cursor: 1,
          total_retained_lines: 1,
          max_lines: 2000,
          dropped_lines: 0,
          truncated: false,
        })
      }
      return Response.json({})
    }))

    const wrapper = mount(LocalDevWorkspacePanel, {
      props: { projectId: 'proj-clean-ui', showSnapshotCta: true },
      global: { plugins: [createPinia(), ElementPlus] },
    })
    try {
      await flushPromises()
      // Toolbar stays compact: Snapshot & Run CI, Start All, More dropdown trigger, and icon-only Refresh
      const topButtons = wrapper.find('.section-head > .toolbar').findAll(':scope > button, :scope > .el-dropdown > button')
      expect(topButtons.length).toBeLessThanOrEqual(4)
      expect(wrapper.find('[data-testid="workspace-more-actions-btn"]').exists()).toBe(true)
      expect(wrapper.find('[data-testid="redetect-services-btn"]').exists()).toBe(true)
      expect(wrapper.find('[data-testid="unbind-directory-btn"]').exists()).toBe(true)

      // Diagnosis box uses honest wording (never "Re-detect & Fix"), offers AI Root-Cause Diagnosis, and avoids duplicate View Logs
      const card = wrapper.get('[data-testid="service-card-backend"]')
      const diagBox = card.get('[data-testid="exit-quick-fix-box"]')
      expect(diagBox.text()).toContain('Last run exited with missing Python package "fastapi"')
      expect(diagBox.get('[data-testid="quick-fix-ai-diagnose-btn"]').text()).toContain('AI Root-Cause Diagnosis')
      expect(diagBox.text()).not.toContain('Re-detect & Fix')
      const viewLogBtns = card.findAll('button').filter(b => b.text().includes('View Logs'))
      expect(viewLogBtns).toHaveLength(1)
    } finally {
      wrapper.unmount()
    }
  })
})
