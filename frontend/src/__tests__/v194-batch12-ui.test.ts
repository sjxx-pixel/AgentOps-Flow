import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia } from 'pinia'
import { nextTick } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, describe, expect, it, vi } from 'vitest'
import CiEngineDialog from '../components/CiEngineDialog.vue'
import LocalDevWorkspacePanel from '../components/LocalDevWorkspacePanel.vue'
import { locale, t } from '../i18n'
import Deployments from '../pages/Deployments.vue'
import Pipeline from '../pages/Pipeline.vue'
import RunDetail from '../pages/RunDetail.vue'
import { useSession } from '../session'

const wrappers: VueWrapper[] = []
const page = (items: unknown[]) =>
  Response.json({ items, total: items.length, page: 1, page_size: 100 })

afterEach(() => {
  wrappers.splice(0).forEach(w => w.unmount())
  document.body.innerHTML = ''
  delete window.__TAURI__
  vi.useRealTimers()
  vi.unstubAllGlobals()
  locale.value = 'en-US'
})

describe('P0-01 Pipeline.vue build_image script override and container manifest guard', () => {
  it('keeps build_image default-disabled with warning when no container manifest exists and exposes script override', async () => {
    vi.useFakeTimers()
    const previewPayloads: Array<{ stages: Array<{ key: string; enabled: boolean; parameters: Record<string, unknown> }> }> = []

    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/projects/proj-no-docker')) {
        return Response.json({ id: 'proj-no-docker', name: 'NoDocker', status: 'ACTIVE', default_branch: 'main' })
      }
      if (url.endsWith('/stack-profile')) {
        return Response.json({
          commit_sha: 'a'.repeat(40),
          detected: { languages: ['Python'], frameworks: [], package_managers: ['pip'], test_runners: ['Pytest'], container_manifests: [], compose_files: [], compose_services: [], evidence: [], truncated: false },
          effective: { languages: ['Python'], frameworks: [], package_managers: ['pip'], test_runners: ['Pytest'], container_manifests: [], compose_files: [], compose_services: [] },
          overrides: {},
          version_no: 1,
        })
      }
      if (url.includes('/pipeline-blueprints/preview')) {
        previewPayloads.push(JSON.parse(String(init?.body)))
        return Response.json({ rendered_jenkinsfile: 'pipeline { agent any }', template_version: 'v1' })
      }
      if (url.includes('/pipeline-blueprints')) return page([])
      if (url.includes('/branches')) return page([{ name: 'main', head_sha: 'a'.repeat(40) }])
      if (url.includes('/commits')) return page([{ sha: 'a'.repeat(40), subject: 'init', committed_at: '2026-12-28T00:00:00Z' }])
      return page([])
    }))

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/projects/:id/pipeline', component: Pipeline, props: true },
        { path: '/projects', component: { template: '<div />' } },
        { path: '/projects/:id', component: { template: '<div />' } },
        { path: '/projects/:id/runs', component: { template: '<div />' } },
        { path: '/projects/:id/datasets', component: { template: '<div />' } },
        { path: '/projects/:id/quality-gate', component: { template: '<div />' } },
        { path: '/projects/:id/deployments', component: { template: '<div />' } },
      ],
    })
    await router.push('/projects/proj-no-docker/pipeline')

    const wrapper = mount(Pipeline, {
      props: { id: 'proj-no-docker' },
      global: { plugins: [createPinia(), router, ElementPlus] },
    })
    wrappers.push(wrapper)

    await flushPromises()
    vi.advanceTimersByTime(500)
    await flushPromises()

    // Default-disabled when no container manifest exists, with no-Dockerfile tag shown.
    expect(wrapper.find('[data-testid="build-image-no-manifest-tag"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="stage-script-build_image"]').exists()).toBe(false)
    expect(previewPayloads.at(-1)?.stages.find(s => s.key === 'build_image')?.enabled).toBe(false)

    // Enabling build_image displays the warning AND exposes the script override input.
    await wrapper.get('[data-testid="stage-switch-build_image"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="build-image-no-manifest-warning"]').exists()).toBe(true)
    const scriptInput = wrapper.get('[data-testid="stage-script-build_image"] input, input[data-testid="stage-script-build_image"]')
    await scriptInput.setValue('docker build -t demo:latest .')
    vi.advanceTimersByTime(500)
    await flushPromises()

    const buildStage = previewPayloads.at(-1)?.stages.find(s => s.key === 'build_image')
    expect(buildStage?.enabled).toBe(true)
    expect(buildStage?.parameters.script).toBe('docker build -t demo:latest .')
  })

  it('omits no-Dockerfile warning when container manifest exists and loads saved build_image script override', async () => {
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.endsWith('/projects/proj-docker')) {
        return Response.json({ id: 'proj-docker', name: 'WithDocker', status: 'ACTIVE', default_branch: 'main' })
      }
      if (url.endsWith('/stack-profile')) {
        return Response.json({
          commit_sha: 'a'.repeat(40),
          detected: { languages: ['Python'], frameworks: [], package_managers: ['pip'], test_runners: ['Pytest'], container_manifests: ['Dockerfile'], compose_files: [], compose_services: [], evidence: [], truncated: false },
          effective: { languages: ['Python'], frameworks: [], package_managers: ['pip'], test_runners: ['Pytest'], container_manifests: ['Dockerfile'], compose_files: [], compose_services: [] },
          overrides: {},
          version_no: 1,
        })
      }
      if (url.includes('/pipeline-blueprints/preview')) {
        return Response.json({ rendered_jenkinsfile: 'pipeline { agent any }', template_version: 'v1' })
      }
      if (url.includes('/pipeline-blueprints')) {
        return page([{
          id: 'bp-1',
          revision: 2,
          existing_jenkinsfile_mode: 'GENERATED',
          schedule_cron: null,
          poll_scm_cron: null,
          commit_sha: 'a'.repeat(40),
          stage_config_json: {
            stages: [
              { key: 'checkout', enabled: true, parameters: {} },
              { key: 'build_image', enabled: true, parameters: { script: 'docker build -f Dockerfile .' } },
            ],
          },
        }])
      }
      if (url.includes('/branches')) return page([{ name: 'main', head_sha: 'a'.repeat(40) }])
      if (url.includes('/commits')) return page([{ sha: 'a'.repeat(40), subject: 'init', committed_at: '2026-12-28T00:00:00Z' }])
      return page([])
    }))

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/projects/:id/pipeline', component: Pipeline, props: true },
        { path: '/projects', component: { template: '<div />' } },
        { path: '/projects/:id', component: { template: '<div />' } },
        { path: '/projects/:id/runs', component: { template: '<div />' } },
        { path: '/projects/:id/datasets', component: { template: '<div />' } },
        { path: '/projects/:id/quality-gate', component: { template: '<div />' } },
        { path: '/projects/:id/deployments', component: { template: '<div />' } },
      ],
    })
    await router.push('/projects/proj-docker/pipeline')

    const wrapper = mount(Pipeline, {
      props: { id: 'proj-docker' },
      global: { plugins: [createPinia(), router, ElementPlus] },
    })
    wrappers.push(wrapper)

    await flushPromises()
    expect(wrapper.find('[data-testid="build-image-no-manifest-tag"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="build-image-no-manifest-warning"]').exists()).toBe(false)
    const scriptInput = wrapper.get('[data-testid="stage-script-build_image"] input, input[data-testid="stage-script-build_image"]')
    expect((scriptInput.element as HTMLInputElement).value).toBe('docker build -f Dockerfile .')
  })
})

describe('P0-02 RunDetail.vue redacted pre-dispatch failure reason', () => {
  it('surfaces redacted pre-dispatch failure_reason alert when run fails before execution', async () => {
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.includes('/eval-runs?')) return page([])
      if (url.includes('/logs/stream')) return new Response(null, { status: 204 })
      if (url.endsWith('/tests')) return Response.json({ summary: null })
      if (url.endsWith('/gate-decision')) return new Response(null, { status: 404 })
      return Response.json({
        run: {
          id: 'run-rejected',
          project_id: 'proj-1',
          status: 'FAILED',
          branch: 'main',
          commit_sha: 'b'.repeat(40),
          version_no: 2,
          failure_reason: 'DispatchRejected: Evaluation binding changed before submission',
        },
        stages: [],
      })
    }))

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/runs/:runId', component: RunDetail },
        { path: '/projects/:id/runs', component: { template: '<div />' } },
      ],
    })
    await router.push('/runs/run-rejected')
    const wrapper = mount(RunDetail, {
      props: { runId: 'run-rejected' },
      global: { plugins: [createPinia(), router, ElementPlus] },
    })
    wrappers.push(wrapper)

    await flushPromises()
    const alert = wrapper.get('[data-testid="run-failure-reason"]')
    expect(alert.text()).toContain('Run Failure Reason')
    expect(alert.text()).toContain('Evaluation binding changed before submission')
  })

  it('hides failure_reason alert when run has no pre-dispatch failure_reason', async () => {
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.includes('/eval-runs?')) return page([])
      if (url.includes('/logs/stream')) return new Response(null, { status: 204 })
      if (url.endsWith('/tests')) return Response.json({ summary: null })
      if (url.endsWith('/gate-decision')) return new Response(null, { status: 404 })
      return Response.json({
        run: {
          id: 'run-ok',
          project_id: 'proj-1',
          status: 'SUCCEEDED',
          branch: 'main',
          commit_sha: 'b'.repeat(40),
          version_no: 2,
          failure_reason: null,
        },
        stages: [],
      })
    }))

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/runs/:runId', component: RunDetail },
        { path: '/projects/:id/runs', component: { template: '<div />' } },
      ],
    })
    await router.push('/runs/run-ok')
    const wrapper = mount(RunDetail, {
      props: { runId: 'run-ok' },
      global: { plugins: [createPinia(), router, ElementPlus] },
    })
    wrappers.push(wrapper)

    await flushPromises()
    expect(wrapper.find('[data-testid="run-failure-reason"]').exists()).toBe(false)
  })
})

describe('P0-04 CiEngineDialog.vue opt-in Trusted CD Agent (--profile cd)', () => {
  it('displays live trusted-cd-1 status and passes enableCd on start and restart', async () => {
    let cdRunning = false
    let stackRunning = false
    const controlCalls: Array<Record<string, unknown>> = []

    const invoke = vi.fn(async (cmd: string, args?: Record<string, unknown>) => {
      if (cmd === 'desktop_ci_preflight') {
        return {
          docker_installed: true,
          docker_version: 'Docker 29.0',
          docker_running: true,
          docker_desktop_exe: 'C:\\Program Files\\Docker\\Docker Desktop.exe',
          winget_available: true,
          ci_stack_running: stackRunning,
          jenkins_healthy: stackRunning,
          jenkins_url: 'http://127.0.0.1:18080',
          cd_agent_running: cdRunning,
          cd_profile_active: cdRunning,
          cd_agent_name: 'trusted-cd-1',
          cd_agent_status: cdRunning ? 'RUNNING' : 'STOPPED',
          state: stackRunning ? 'RUNNING_HEALTHY' : 'READY_TO_START',
          detail: 'ok',
        }
      }
      if (cmd === 'desktop_control_ci_stack') {
        controlCalls.push(args ?? {})
        if (args?.action === 'start') {
          stackRunning = true
          cdRunning = Boolean(args.enableCd)
        } else if (args?.action === 'restart') {
          stackRunning = true
          cdRunning = Boolean(args.enableCd)
        } else if (args?.action === 'stop') {
          stackRunning = false
          cdRunning = false
        }
        return {
          running: stackRunning,
          healthy: stackRunning,
          auto_configured: true,
          jenkins_url: 'http://127.0.0.1:18080',
          cd_agent_running: cdRunning,
          cd_profile_active: cdRunning,
          cd_agent_name: 'trusted-cd-1',
          cd_agent_status: cdRunning ? 'RUNNING' : 'STOPPED',
          message: 'ok',
        }
      }
      return null
    })
    window.__TAURI__ = { core: { invoke: invoke as never } }

    const pinia = createPinia()
    useSession(pinia).start('tok-cd', 'ws-cd', '2099-01-01T00:00:00Z')
    const wrapper = mount(CiEngineDialog, {
      props: { open: true },
      global: { plugins: [pinia, ElementPlus] },
    })
    wrappers.push(wrapper)

    await flushPromises()
    expect(wrapper.get('[data-testid="ci-check-cd-agent"]').text()).toContain('trusted-cd-1')
    expect(wrapper.get('[data-testid="ci-cd-agent-status-badge"]').text()).toBe('STOPPED')

    // Start CI with default opt-in OFF -> enableCd: false
    await wrapper.get('[data-testid="ci-start-btn"]').trigger('click')
    await flushPromises()
    expect(controlCalls.at(-1)).toMatchObject({ action: 'start', enableCd: false })
    expect(wrapper.get('[data-testid="ci-cd-agent-status-badge"]').text()).toBe('STOPPED')

    // Flip toggle ON while running -> Start Trusted CD Agent button appears and calls start with enableCd: true
    await wrapper.get('[data-testid="ci-enable-cd-switch"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="ci-apply-cd-btn"]').trigger('click')
    await flushPromises()
    expect(controlCalls.at(-1)).toMatchObject({ action: 'start', enableCd: true })
    expect(wrapper.get('[data-testid="ci-cd-agent-status-badge"]').text()).toBe('RUNNING')

    // Flip toggle OFF while running with CD -> Restart Without Trusted CD Agent calls restart with enableCd: false
    await wrapper.get('[data-testid="ci-enable-cd-switch"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="ci-restart-without-cd-btn"]').trigger('click')
    await flushPromises()
    expect(controlCalls.at(-1)).toMatchObject({ action: 'restart', enableCd: false })
    expect(wrapper.get('[data-testid="ci-cd-agent-status-badge"]').text()).toBe('STOPPED')
  })
})

describe('P0-07, P0-08, P0-09 Deployments.vue protection_level, env_bundle merge/remove, and release cancel', () => {
  it('supports explicit STANDARD protection_level with manual approval, key-level env_bundle merge/remove, and admin release cancel', async () => {
    const requests: Array<{ method: string; path: string; body: unknown; idempotencyKey: string | null }> = []
    let envs = [
      {
        id: 'env-staging',
        name: 'staging',
        compose_project_name: 'aof-demo-staging',
        deploy_mode: 'REPO_COMPOSE',
        target_type: 'LOCAL_COMPOSE',
        compose_file: 'docker-compose.yml',
        entry_service: 'app',
        container_port: 8080,
        probe_mode: 'HTTP',
        health_path: '/health',
        require_manual_approval: true,
        protection_level: 'STANDARD',
        env_keys: ['API_KEY', 'DB_PASSWORD', 'OBSOLETE_KEY'],
        allowed_bind_prefixes_json: [],
        locked_by_release_id: null,
        current_healthy_release_id: null,
        version_no: 3,
      },
    ]
    let releases = [
      {
        id: 'rel-pending-123456',
        environment_id: 'env-staging',
        pipeline_run_id: 'run-1',
        commit_sha: 'a'.repeat(40),
        image_tag: 'repo-compose:abc123',
        image_digest: '',
        status: 'PENDING_APPROVAL',
        created_at: '2026-12-28T10:00:00Z',
        is_rollback: false,
        rollback_target_release_id: null,
        rollback_of_release_id: null,
        health_check_json: null,
        version_no: 2,
      },
    ]

    vi.stubGlobal('fetch', vi.fn(async (url: string, options?: RequestInit) => {
      const path = new URL(url, 'http://localhost').pathname
      const method = options?.method ?? 'GET'
      const headers = new Headers(options?.headers)
      if (method === 'POST' && path === '/api/v1/projects/proj-1/environments') {
        const body = JSON.parse(String(options?.body))
        requests.push({ method, path, body, idempotencyKey: headers.get('Idempotency-Key') })
        return Response.json({ id: 'env-new', compose_project_name: 'aof-new', ...body, version_no: 1 }, { status: 201 })
      }
      if (method === 'PATCH' && path === '/api/v1/environments/env-staging') {
        const body = JSON.parse(String(options?.body))
        requests.push({ method, path, body, idempotencyKey: headers.get('Idempotency-Key') })
        envs = [{
          ...envs[0],
          env_keys: ['API_KEY', 'DB_PASSWORD', 'ENV_FILE'],
          version_no: envs[0].version_no + 1,
        }]
        return Response.json(envs[0])
      }
      if (method === 'POST' && path === '/api/v1/releases/rel-pending-123456/cancel') {
        const body = JSON.parse(String(options?.body))
        requests.push({ method, path, body, idempotencyKey: headers.get('Idempotency-Key') })
        releases = [{
          ...releases[0],
          status: 'FAILED',
          health_check_json: { recovery: 'CANCELLED: env port updated' } as unknown as null,
          version_no: releases[0].version_no + 1,
        }]
        return Response.json(releases[0])
      }
      if (path.endsWith('/auth/me')) return Response.json({ role: 'admin' })
      if (path.endsWith('/projects')) return page([{ id: 'proj-1', name: 'Demo App' }])
      if (path.endsWith('/environments')) return page(envs)
      if (path.endsWith('/releases')) return page(releases)
      if (path.endsWith('/stack-profile')) return Response.json({ effective: { compose_files: ['docker-compose.yml'], compose_services: ['app'], entry_service: 'app', container_port: 8080 } })
      return page([])
    }))

    const wrapper = mount(Deployments, {
      props: { initialProject: 'proj-1' },
      global: { plugins: [createPinia(), ElementPlus], stubs: { RouterLink: true } },
      attachTo: document.body,
    })
    wrappers.push(wrapper)
    await flushPromises()

    // P0-07: Environments table displays explicit protection badge (STANDARD) alongside Manual Approval.
    expect(wrapper.get('[data-testid="env-protection-badge"]').text()).toBe('STANDARD')

    // Open New Environment -> check Require Manual Approval -> protection_level remains STANDARD!
    const newEnvBtn = wrapper.findAll('button').find(b => b.text().includes('New Environment'))!
    await newEnvBtn.trigger('click')
    await flushPromises()

    const nameInput = document.body.querySelector('.el-dialog input[placeholder="staging / production"]') as HTMLInputElement
    nameInput.value = 'qa-compose'
    nameInput.dispatchEvent(new Event('input'))
    const manualCheckbox = document.body.querySelector('[data-testid="env-manual-approval-checkbox"] input[type="checkbox"]') as HTMLInputElement
    manualCheckbox.click()
    await flushPromises()
    expect(document.body.querySelector('[data-testid="protection-level-hint"]')?.textContent).toContain('STANDARD')

    const form = document.body.querySelector('.el-dialog form') as HTMLFormElement
    form.dispatchEvent(new Event('submit', { cancelable: true }))
    await flushPromises()
    expect(requests.at(-1)).toMatchObject({
      method: 'POST',
      path: '/api/v1/projects/proj-1/environments',
      body: {
        name: 'qa-compose',
        require_manual_approval: true,
        protection_level: 'STANDARD',
      },
    })

    // P0-08: Edit staging -> shows masked keys with Remove/Keep toggles, merges ENV_FILE, removes OBSOLETE_KEY
    const editBtn = wrapper.findAll('button').find(b => b.text() === 'Edit')!
    await editBtn.trigger('click')
    await flushPromises()

    expect(document.body.querySelector('[data-testid="existing-env-keys-list"]')?.textContent).toContain('API_KEY=********')
    expect(document.body.querySelector('[data-testid="existing-env-keys-list"]')?.textContent).toContain('DB_PASSWORD=********')

    const removeBtn = document.body.querySelector('[data-testid="env-key-toggle-OBSOLETE_KEY"]') as HTMLButtonElement
    removeBtn.click()
    await flushPromises()
    expect(document.body.querySelector('[data-testid="env-remove-count"]')?.textContent).toContain('1')

    const envTextarea = document.body.querySelector('textarea[data-testid="env-vars-textarea"], [data-testid="env-vars-textarea"] textarea') as HTMLTextAreaElement
    envTextarea.value = 'ENV_FILE=.aof.env'
    envTextarea.dispatchEvent(new Event('input'))
    await flushPromises()

    const editForm = document.body.querySelector('.el-dialog form') as HTMLFormElement
    editForm.dispatchEvent(new Event('submit', { cancelable: true }))
    await flushPromises()

    expect(requests.at(-1)).toMatchObject({
      method: 'PATCH',
      path: '/api/v1/environments/env-staging',
      body: {
        version_no: 3,
        protection_level: 'STANDARD',
        env_vars: { ENV_FILE: '.aof.env' },
        env_vars_mode: 'MERGE',
        remove_env_keys: ['OBSOLETE_KEY'],
      },
    })

    // P0-09: Admin cancels PENDING_APPROVAL release with optional reason & Idempotency-Key
    const cancelBtn = wrapper.get('[data-testid="cancel-release-btn"]')
    await cancelBtn.trigger('click')
    await flushPromises()

    const reasonBox = document.body.querySelector('textarea[data-testid="cancel-release-reason-input"], [data-testid="cancel-release-reason-input"] textarea') as HTMLTextAreaElement
    reasonBox.value = 'env port updated'
    reasonBox.dispatchEvent(new Event('input'))
    await flushPromises()

    const confirmCancel = document.body.querySelector('[data-testid="confirm-cancel-release-btn"]') as HTMLButtonElement
    confirmCancel.click()
    await flushPromises()

    const cancelReq = requests.at(-1)!
    expect(cancelReq.method).toBe('POST')
    expect(cancelReq.path).toBe('/api/v1/releases/rel-pending-123456/cancel')
    expect(cancelReq.body).toEqual({ version_no: 2, reason: 'env port updated' })
    expect(cancelReq.idempotencyKey).toBeTruthy()
    expect(wrapper.find('[data-testid="cancel-release-btn"]').exists()).toBe(false)
  })

  it('enforces PROTECTED on prod names, blocks simultaneous update+remove on same env key, and hides release cancel from non-admin', async () => {
    const patchCalls: unknown[] = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, options?: RequestInit) => {
      const path = new URL(url, 'http://localhost').pathname
      if (options?.method === 'PATCH') {
        patchCalls.push(JSON.parse(String(options.body)))
        return Response.json({})
      }
      if (path.endsWith('/auth/me')) return Response.json({ role: 'operator' })
      if (path.endsWith('/projects')) return page([{ id: 'proj-1', name: 'Demo App' }])
      if (path.endsWith('/environments')) {
        return page([{
          id: 'env-1',
          name: 'staging',
          compose_project_name: 'aof-staging',
          deploy_mode: 'REPO_COMPOSE',
          target_type: 'LOCAL_COMPOSE',
          entry_service: 'app',
          require_manual_approval: false,
          protection_level: 'STANDARD',
          env_keys: ['SECRET_A'],
          version_no: 1,
        }])
      }
      if (path.endsWith('/releases')) {
        return page([{
          id: 'rel-pending-op',
          environment_id: 'env-1',
          image_tag: 'app:v1',
          status: 'PENDING_APPROVAL',
          created_at: '2026-12-28T10:00:00Z',
          version_no: 1,
        }])
      }
      if (path.endsWith('/stack-profile')) return Response.json({ effective: {} })
      return page([])
    }))

    const wrapper = mount(Deployments, {
      props: { initialProject: 'proj-1' },
      global: { plugins: [createPinia(), ElementPlus], stubs: { RouterLink: true } },
      attachTo: document.body,
    })
    wrappers.push(wrapper)
    await flushPromises()

    // Non-admin does not see Cancel / Reject button
    expect(wrapper.find('[data-testid="cancel-release-btn"]').exists()).toBe(false)

    // Naming a new env 'prod' automatically displays PROTECTED digest-locked guidance
    const newEnvBtn = wrapper.findAll('button').find(b => b.text().includes('New Environment'))!
    await newEnvBtn.trigger('click')
    await flushPromises()
    const nameInput = document.body.querySelector('.el-dialog input[placeholder="staging / production"]') as HTMLInputElement
    nameInput.value = 'prod'
    nameInput.dispatchEvent(new Event('input'))
    await flushPromises()
    expect(document.body.querySelector('[data-testid="protection-level-hint"]')?.textContent).toContain('@sha256')
    const closeBtn = document.body.querySelector('.el-dialog .el-dialog__headerbtn') as HTMLButtonElement
    closeBtn.click()
    await flushPromises()

    // Marking SECRET_A for removal AND entering SECRET_A=new blocks submit client-side
    const editBtn = wrapper.findAll('button').find(b => b.text() === 'Edit')!
    await editBtn.trigger('click')
    await flushPromises()
    ;(document.body.querySelector('[data-testid="env-key-toggle-SECRET_A"]') as HTMLButtonElement).click()
    const envTextarea = document.body.querySelector('textarea[data-testid="env-vars-textarea"], [data-testid="env-vars-textarea"] textarea') as HTMLTextAreaElement
    envTextarea.value = 'SECRET_A=new'
    envTextarea.dispatchEvent(new Event('input'))
    await flushPromises()
    const form = document.body.querySelector('.el-dialog form') as HTMLFormElement
    form.dispatchEvent(new Event('submit', { cancelable: true }))
    await flushPromises()
    expect(patchCalls).toHaveLength(0)
    expect(document.body.textContent).toContain('SECRET_A')
  })
})

describe('P0-10 LocalDevWorkspacePanel.vue Force Mark Exited & Release Lease', () => {
  it('allows operator/admin to force-release UNKNOWN runtime on offline host and hides action from viewer', async () => {
    const forceCalls: Array<{ path: string; body: unknown }> = []
    let runtimeStatus = 'UNKNOWN'
    let currentRole = 'operator'

    vi.stubGlobal('fetch', vi.fn(async (url: string, options?: RequestInit) => {
      const path = new URL(url, 'http://localhost').pathname
      if (path.endsWith('/auth/me')) return Response.json({ role: currentRole })
      if (options?.method === 'POST' && path === '/api/v1/local-workspace/runtimes/rt-unknown-1/force-release') {
        const body = JSON.parse(String(options.body))
        forceCalls.push({ path, body })
        runtimeStatus = 'EXITED'
        return Response.json({
          id: 'rt-unknown-1',
          workspace_id: 'ws-1',
          version_no: 5,
          service_id: 'svc-1',
          host_id: 'host-1',
          client_run_token: 'tok-1',
          status: 'EXITED',
          health_status: 'UNKNOWN',
          os_pid: null,
          process_started_at: null,
          os_group_id: null,
          started_at: '2026-12-28T09:00:00Z',
          finished_at: '2026-12-28T10:00:00Z',
          failure_reason: 'FORCE_RELEASED_BY_OPERATOR',
          port_lease: null,
        })
      }
      if (path.endsWith('/workspace')) {
        return Response.json({
          project_id: 'proj-1',
          local_runtime_logs_enabled: false,
          summary: {
            project_id: 'proj-1',
            host_name: 'dev-laptop',
            host_status: 'OFFLINE',
            total_services: 1,
            confirmed_services: 1,
            running_services: 0,
            healthy_services: 0,
            unhealthy_services: 0,
            unknown_services: runtimeStatus === 'UNKNOWN' ? 1 : 0,
            overall_status: runtimeStatus === 'UNKNOWN' ? 'UNKNOWN' : 'STOPPED',
            active_endpoints: [],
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
                project_id: 'proj-1',
                discovery_digest: 'abc',
                local_stack_evidence_json: null,
              },
              host_name: 'dev-laptop',
              host_status: 'OFFLINE',
              host_os_family: 'WINDOWS',
              root_display_label: 'Work',
              root_revoked_at: null,
              services: [
                {
                  service: {
                    id: 'svc-1',
                    workspace_id: 'ws-1',
                    version_no: 1,
                    binding_id: 'bind-1',
                    name: 'api-server',
                    service_kind: 'BACKEND',
                    relative_root: '.',
                    launch_profile_json: { executable: 'python', args: ['main.py'], port: 8000, shell: false },
                    health_probe_json: { kind: 'TCP', interval_seconds: 5, timeout_seconds: 2 },
                    confirmed_by: 'user-1',
                    confirmed_at: '2026-12-28T08:00:00Z',
                  },
                  latest_runtime: {
                    id: 'rt-unknown-1',
                    workspace_id: 'ws-1',
                    version_no: 4,
                    service_id: 'svc-1',
                    host_id: 'host-1',
                    client_run_token: 'tok-1',
                    status: runtimeStatus,
                    health_status: 'UNKNOWN',
                    os_pid: 1234,
                    process_started_at: '2026-12-28T09:00:00Z',
                    os_group_id: null,
                    started_at: '2026-12-28T09:00:00Z',
                    finished_at: runtimeStatus === 'EXITED' ? '2026-12-28T10:00:00Z' : null,
                    failure_reason: runtimeStatus === 'EXITED' ? 'FORCE_RELEASED_BY_OPERATOR' : null,
                    port_lease: runtimeStatus === 'UNKNOWN'
                      ? { id: 'lease-1', bind_address: '127.0.0.1', port: 8000, protocol: 'TCP', leased_until: '2026-12-28T11:00:00Z' }
                      : null,
                  },
                },
              ],
            },
          ],
        })
      }
      return Response.json({})
    }))

    // Viewer cannot see Force Release button
    currentRole = 'viewer'
    const viewerWrapper = mount(LocalDevWorkspacePanel, {
      props: { projectId: 'proj-1' },
      global: { plugins: [createPinia(), ElementPlus] },
      attachTo: document.body,
    })
    wrappers.push(viewerWrapper)
    await flushPromises()
    expect(viewerWrapper.find('[data-testid="force-release-runtime-btn"]').exists()).toBe(false)
    viewerWrapper.unmount()

    // Operator can open dialog, confirm, and force-release
    currentRole = 'operator'
    const opWrapper = mount(LocalDevWorkspacePanel, {
      props: { projectId: 'proj-1' },
      global: { plugins: [createPinia(), ElementPlus] },
      attachTo: document.body,
    })
    wrappers.push(opWrapper)
    await flushPromises()

    const forceBtn = opWrapper.get('[data-testid="force-release-runtime-btn"]')
    await forceBtn.trigger('click')
    await flushPromises()

    const confirmBtn = () =>
      document.body.querySelector('[data-testid="confirm-force-release-btn"]') as HTMLButtonElement
    expect(confirmBtn().disabled).toBe(true)

    const reasonInput = document.body.querySelector(
      'textarea[data-testid="force-release-reason-input"], [data-testid="force-release-reason-input"] textarea',
    ) as HTMLTextAreaElement
    // Short (<3 chars) reason keeps submit disabled even after checkbox is ticked
    reasonInput.value = 'ab'
    reasonInput.dispatchEvent(new Event('input'))
    const checkbox = document.body.querySelector(
      '[data-testid="force-release-confirm-checkbox"] input[type="checkbox"]',
    ) as HTMLInputElement
    checkbox.click()
    await flushPromises()
    expect(confirmBtn().disabled).toBe(true)

    reasonInput.value = 'Host permanently offline'
    reasonInput.dispatchEvent(new Event('input'))
    await flushPromises()
    expect(confirmBtn().disabled).toBe(false)

    confirmBtn().click()
    await flushPromises()

    expect(forceCalls).toEqual([
      {
        path: '/api/v1/local-workspace/runtimes/rt-unknown-1/force-release',
        body: { version_no: 4, reason: 'Host permanently offline' },
      },
    ])
    expect(opWrapper.find('[data-testid="force-release-runtime-btn"]').exists()).toBe(false)
  })
})

describe('i18n EN/ZH coverage for Batch 1 + Batch 2 UI additions', () => {
  it('translates key Batch 1 + Batch 2 strings cleanly in zh-CN and en-US', async () => {
    locale.value = 'zh-CN'
    await nextTick()
    expect(t('No Dockerfile detected')).toBe('未检测到 Dockerfile')
    expect(t('Run Failure Reason')).toBe('运行失败原因')
    expect(t('Enable Trusted CD Agent (--profile cd)')).toBe('启用受信任 CD 代理（--profile cd）')
    expect(t('Protection Level')).toBe('环境保护级别')
    expect(t('Cancel / Reject')).toBe('取消 / 拒绝')
    expect(t('Force Mark Exited & Release Lease')).toBe('强制标记退出并释放租约')

    locale.value = 'en-US'
    await nextTick()
    expect(t('Protection Level')).toBe('Protection Level')
    expect(t('Force Mark Exited & Release Lease')).toBe('Force Mark Exited & Release Lease')
  })
})
