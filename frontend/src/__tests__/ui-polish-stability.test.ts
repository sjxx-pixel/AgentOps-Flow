import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia } from 'pinia'
import { nextTick } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import App from '../App.vue'
import LocalDevWorkspacePanel from '../components/LocalDevWorkspacePanel.vue'
import ProjectContextDrawer from '../components/ProjectContextDrawer.vue'
import ProjectReadinessPanel from '../components/ProjectReadinessPanel.vue'
import { locale } from '../i18n'
import Pipeline from '../pages/Pipeline.vue'
import Runs from '../pages/Runs.vue'
import Settings from '../pages/Settings.vue'
import { useSession } from '../session'

const overlayStub = {
  props: ['modelValue'],
  emits: ['update:modelValue', 'close'],
  template: '<div v-if="modelValue"><slot /><slot name="footer" /></div>',
}

const wrappers: VueWrapper[] = []

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

function walkSourceFiles(dir: string): string[] {
  const out: string[] = []
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name)
    if (entry.isDirectory()) {
      if (entry.name === '__tests__') continue
      out.push(...walkSourceFiles(full))
    } else if (entry.isFile() && (entry.name.endsWith('.vue') || entry.name.endsWith('.css'))) {
      out.push(full)
    }
  }
  return out
}

beforeEach(() => {
  locale.value = 'en-US'
  localStorage.clear()
  sessionStorage.clear()
})

afterEach(() => {
  wrappers.splice(0).forEach(w => w.unmount())
  vi.useRealTimers()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('UI polish, motion, and state stability regressions', () => {
  it('keeps Settings mounted across ?section= tab switches without redundant refetches or losing edits', async () => {
    let jenkinsFetches = 0
    let modelsFetches = 0
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString()
      const pathname = new URL(url, 'http://localhost').pathname
      if (pathname === '/api/v1/settings/jenkins') {
        jenkinsFetches += 1
        return Response.json({ url: 'http://jenkins.local:8080', credential_id: null })
      }
      if (pathname === '/api/v1/settings/models') {
        modelsFetches += 1
        return Response.json({ endpoint: null, model: null, credential_id: null, profiles: [] })
      }
      if (pathname === '/api/v1/settings/observability') {
        return Response.json({ provider: 'none', enabled: false })
      }
      if (pathname === '/api/v1/settings/git') {
        return Response.json({ allowed_hosts: [], allow_insecure_http_hosts: [], ssh_known_hosts: null, ca_bundle_pem: null })
      }
      if (pathname === '/api/v1/system/dependencies') return Response.json({ items: [] })
      return Response.json({ items: [], total: 0, page: 1, page_size: 100 })
    }))

    const pinia = createPinia()
    useSession(pinia).start('tok', 'ws-1', '2099-01-01T00:00:00Z')
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/settings', component: Settings },
        { path: '/:pathMatch(.*)*', component: { template: '<div />' } },
      ],
    })
    await router.push('/settings?section=jenkins')
    await router.isReady()

    const app = mount(App, {
      global: { plugins: [pinia, router, ElementPlus], stubs: { ElDrawer: overlayStub, ElDialog: overlayStub } },
    })
    wrappers.push(app)
    await flushPromises()

    const initialUid = app.getComponent(Settings).vm.$.uid
    expect(jenkinsFetches).toBe(1)
    expect(modelsFetches).toBe(1)

    // Edit Jenkins URL without saving, then switch tabs to Models -> Git & Network -> Jenkins
    const urlInput = app.get<HTMLInputElement>('section.jenkins input[type="url"]')
    await urlInput.setValue('http://jenkins-edited.local:8080')

    const navButtons = app.findAll('nav.section-nav button')
    await navButtons.find(b => b.text().includes('Models'))!.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query.section).toBe('models')
    expect(app.getComponent(Settings).vm.$.uid).toBe(initialUid)

    await navButtons.find(b => b.text().includes('Git & Network'))!.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query.section).toBe('git')
    expect(app.getComponent(Settings).vm.$.uid).toBe(initialUid)

    await navButtons.find(b => b.text().includes('Jenkins'))!.trigger('click')
    await flushPromises()
    expect(app.getComponent(Settings).vm.$.uid).toBe(initialUid)
    expect(jenkinsFetches).toBe(1)
    expect(modelsFetches).toBe(1)
    expect(app.get<HTMLInputElement>('section.jenkins input[type="url"]').element.value).toBe('http://jenkins-edited.local:8080')
  })

  it('deduplicates unchanged 2s silent polling in LocalDevWorkspacePanel and avoids overlapping polls or loading-mask flicker', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    let pollCount = 0
    let pendingGate: ReturnType<typeof deferred<void>> | null = null
    let runningStatus = 'STARTING'

    const makeWorkspace = () => ({
      project_id: 'proj-poll',
      local_runtime_logs_enabled: true,
      summary: {
        project_id: 'proj-poll',
        host_name: 'win-dev',
        host_status: 'ONLINE',
        overall_status: runningStatus,
        total_services: 1,
        confirmed_services: 1,
        running_services: runningStatus === 'RUNNING' ? 1 : 0,
        healthy_services: runningStatus === 'RUNNING' ? 1 : 0,
        unhealthy_services: 0,
        unknown_services: 0,
        active_endpoints: runningStatus === 'RUNNING' ? ['http://127.0.0.1:8000'] : [],
      },
      bindings: [{
        binding: {
          id: 'b1', workspace_id: 'ws-1', version_no: 1, host_id: 'h1', authorized_root_id: 'r1',
          relative_path: '.', project_id: 'proj-poll', discovery_digest: null, local_stack_evidence_json: null,
        },
        host_name: 'win-dev', host_status: 'ONLINE', host_os_family: 'WINDOWS',
        root_display_label: 'Work', root_revoked_at: null,
        services: [{
          service: {
            id: 'svc-1', workspace_id: 'ws-1', version_no: 1, binding_id: 'b1',
            name: 'api', service_kind: 'BACKEND', relative_root: '.',
            launch_profile_json: { executable: 'python', args: ['main.py'], port: 8000, shell: false },
            health_probe_json: { kind: 'TCP', interval_seconds: 5, timeout_seconds: 2 },
            confirmed_by: 'admin', confirmed_at: '2026-12-28T00:00:00Z',
          },
          latest_runtime: {
            id: 'rt-1', workspace_id: 'ws-1', version_no: 1, service_id: 'svc-1', host_id: 'h1',
            client_run_token: 'tok', status: runningStatus, health_status: runningStatus === 'RUNNING' ? 'HEALTHY' : 'UNKNOWN',
            os_pid: 4242, process_started_at: '2026-12-28T00:00:00Z', os_group_id: null,
            started_at: '2026-12-28T00:00:00Z', finished_at: null, failure_reason: null,
            port_lease: { id: 'l1', bind_address: '127.0.0.1', port: 8000, protocol: 'tcp', leased_until: '2026-12-28T01:00:00Z' },
          },
        }],
      }],
    })

    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString()
      if (url.endsWith('/stop')) {
        runningStatus = 'STOPPED'
        return Response.json({ id: 'rt-1', status: 'STOPPED' })
      }
      pollCount += 1
      const currentCall = pollCount
      if (pendingGate && currentCall === 3) {
        const snapshot = makeWorkspace()
        await pendingGate.promise
        return Response.json(snapshot)
      }
      return Response.json(makeWorkspace())
    }))

    const wrapper = mount(LocalDevWorkspacePanel, {
      props: { projectId: 'proj-poll' },
      global: { plugins: [createPinia(), ElementPlus], stubs: { ElDialog: overlayStub, ElDrawer: overlayStub } },
    })
    wrappers.push(wrapper)
    await flushPromises()

    expect(pollCount).toBe(1)
    expect(wrapper.emitted('loaded')).toHaveLength(1)
    // Wait for Element Plus initial loading mask exit transition to finish before testing silent poll.
    await vi.waitFor(() => expect(wrapper.find('.el-loading-mask').exists()).toBe(false))

    // Unchanged silent poll at +2s must NOT re-emit `loaded` or show loading mask
    await vi.advanceTimersByTimeAsync(2000)
    await flushPromises()
    expect(pollCount).toBe(2)
    expect(wrapper.emitted('loaded')).toHaveLength(1)
    expect(wrapper.find('.el-loading-mask').exists()).toBe(false)

    // Slow in-flight timer poll blocks overlapping +4s/+6s ticks until resolved
    pendingGate = deferred<void>()
    await vi.advanceTimersByTimeAsync(2000)
    expect(pollCount).toBe(3)
    await vi.advanceTimersByTimeAsync(4000)
    expect(pollCount).toBe(3)

    // A user mutation (Stop) finishing while the slow 2s poll #3 is still in flight MUST NOT drop post-mutation load(true),
    // and its newer response (#4) must win even after the stale pre-mutation timer poll (#3) resolves late.
    const stopBtn = wrapper.findAll('button').find(b => b.text().trim() === 'Stop')!
    expect(stopBtn).toBeDefined()
    await stopBtn.trigger('click')
    await flushPromises()
    expect(pollCount).toBe(4)
    expect(wrapper.emitted('loaded')).toHaveLength(2)
    expect(wrapper.text()).toContain('STOPPED')

    // Now resolve the stale pre-mutation timer poll #3 (which captured STARTING) -> must be ignored!
    pendingGate.resolve()
    pendingGate = null
    await flushPromises()
    expect(wrapper.emitted('loaded')).toHaveLength(2)
    expect(wrapper.text()).toContain('STOPPED')
    expect(wrapper.text()).not.toContain('STARTING')
  })

  it('prevents dropped or out-of-order updates on rapid toggle switches in ProjectReadinessPanel', async () => {
    const first = deferred<Response>()
    const second = deferred<Response>()
    const third = deferred<Response>()
    const calls: string[] = []

    const makeReport = (enableEval: boolean, enableRepair: boolean) => ({
      schema_version: 1,
      checked_at: '2026-12-28T00:00:00Z',
      project_id: 'proj-1',
      project_slug: 'demo',
      project_name: 'Demo',
      source_kind: 'GIT_BOUND',
      target: 'cd_local_compose',
      enable_eval: enableEval,
      enable_repair: enableRepair,
      overall_status: 'READY',
      commit_sha: 'a'.repeat(40),
      repo_scan_status: 'SCANNED',
      selected_environment_id: null,
      selected_environment_name: null,
      summary: { total: 1, passed: 1, warnings: 0, blocked: 0, agent_auto_fix_count: 0, user_input_count: 0, user_ui_action_count: 0 },
      checks: [
        ...(enableEval ? [{ id: 'eval_only', category: 'eval', title: 'Eval Check', status: 'PASS', action_owner: 'NONE', sensitive: false, summary: 'ok', details: {}, console_path: null, console_action: null }] : []),
        ...(enableRepair ? [{ id: 'repair_only', category: 'repair', title: 'Repair Check', status: 'PASS', action_owner: 'NONE', sensitive: false, summary: 'ok', details: {}, console_path: null, console_action: null }] : []),
      ],
      action_groups: { agent_auto_fix: [], user_input_in_chat: [], user_action_in_ui: [] },
      missing_sensitive_items: [],
      recommended_templates: [],
      next_steps: [],
    })

    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString()
      calls.push(url)
      if (calls.length === 1) return first.promise
      if (calls.length === 2) return second.promise
      return third.promise
    }))

    const pinia = createPinia()
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }],
    })
    const wrapper = mount(ProjectReadinessPanel, {
      props: { projectId: 'proj-1', projectName: 'Demo', environments: [] },
      global: { plugins: [pinia, router, ElementPlus] },
    })
    wrappers.push(wrapper)

    first.resolve(Response.json(makeReport(false, false)))
    await flushPromises()

    // Rapidly toggle Eval and Repair before request #2 resolves
    await wrapper.get('[data-testid="readiness-eval-switch"]').trigger('click')
    await nextTick()
    await wrapper.get('[data-testid="readiness-repair-switch"]').trigger('click')
    await nextTick()

    expect(calls).toHaveLength(3)
    expect(calls[2]).toContain('enable_eval=true')
    expect(calls[2]).toContain('enable_repair=true')

    // Resolve request #3 first, then resolve stale request #2 late -> latest (#3) must win
    third.resolve(Response.json(makeReport(true, true)))
    await flushPromises()
    second.resolve(Response.json(makeReport(true, false)))
    await flushPromises()

    expect(wrapper.find('[data-testid="readiness-check-eval_only"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="readiness-check-repair_only"]').exists()).toBe(true)
  })

  it('aborts superseded role fetches in ProjectContextDrawer without dropping rapid role switches', async () => {
    const contextCalls: string[] = []
    const gates: Record<string, ReturnType<typeof deferred<Response>>> = {}

    const makeCtx = (role: string) => ({
      schema_version: 1,
      consumer_role: role,
      projection: {
        identity: { project_id: 'p1', slug: 'p1', name: 'P1', status: 'ACTIVE', source_kind: 'LOCAL_ONLY', provider: null, repository_url: null, default_branch: null, has_git_credential: false },
        stack: { commit_sha: null, languages: [], frameworks: [], package_managers: [], test_runners: [], container_manifests: [], compose_files: [], compose_services: [], container_port: null, entry_service: null },
        local_workspace_summary: { overall_status: 'STOPPED', total_services: 0, confirmed_services: 0, running_services: 0, healthy_services: 0, unhealthy_services: 0, unknown_services: 0, active_endpoints: [] },
        local_bindings: [],
      },
      provenance: { digest_sha256: 'a'.repeat(64), project_version_no: 1, stack_commit_sha: null, binding_digests: [], generated_at: '2026-12-28T00:00:00Z' },
      effective_egress: { external_llm_allowed: false, reason: 'NO_EGRESS_AUTHORIZATION', dataset_count: 0, restricted_dataset_count: 0 },
    })

    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString()
      if (url.includes('/context-notes')) return Promise.resolve(Response.json([]))
      contextCalls.push(url)
      const parsed = new URL(url, 'http://localhost')
      const role = parsed.searchParams.get('role') ?? 'local_dev_workspace'
      if (role === 'local_dev_workspace') return Promise.resolve(Response.json(makeCtx(role)))
      gates[role] = deferred<Response>()
      return gates[role].promise
    }))

    const wrapper = mount(ProjectContextDrawer, {
      props: { modelValue: true, projectId: 'p1' },
      global: { plugins: [createPinia(), ElementPlus], stubs: { ElDialog: overlayStub } },
    })
    wrappers.push(wrapper)
    await flushPromises()
    expect(wrapper.text()).toContain('local_dev_workspace')

    const select = wrapper.getComponent({ name: 'ElSelect' })
    select.vm.$emit('update:modelValue', 'test_design')
    await nextTick()
    select.vm.$emit('update:modelValue', 'diagnostics')
    await nextTick()

    expect(contextCalls.some(u => u.includes('role=test_design'))).toBe(true)
    expect(contextCalls.some(u => u.includes('role=diagnostics'))).toBe(true)

    // Latest ('diagnostics') resolves first; stale ('test_design') resolves late and must be ignored
    gates.diagnostics.resolve(Response.json(makeCtx('diagnostics')))
    await flushPromises()
    gates.test_design.resolve(Response.json(makeCtx('test_design')))
    await flushPromises()

    expect(wrapper.get('[data-testid="project-context-json"]').text()).toContain('"consumer_role": "diagnostics"')
  })

  it('keeps the previous Jenkinsfile preview mounted during debounce in Pipeline Designer and disables Save until fresh preview arrives', async () => {
    vi.useFakeTimers()
    let previewCall = 0
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString()
      if (url.endsWith('/projects/proj-1')) {
        return Response.json({ id: 'proj-1', name: 'Demo', status: 'ACTIVE', default_branch: 'main' })
      }
      if (url.includes('/pipeline-blueprints/preview')) {
        previewCall += 1
        return Response.json({ rendered_jenkinsfile: `pipeline { /* rev ${previewCall} */ }`, template_version: 'v1' })
      }
      if (url.includes('/pipeline-blueprints')) {
        return Response.json({
          items: [{
            id: 'bp-1', revision: 1, existing_jenkinsfile_mode: 'GENERATED',
            schedule_cron: null, poll_scm_cron: null, commit_sha: 'abc1234',
            stage_config_json: { stages: [{ key: 'checkout', enabled: true, parameters: {} }] },
          }],
          total: 1,
        })
      }
      if (url.includes('/branches')) return Response.json({ items: [{ name: 'main', head_sha: 'abc1234' }], total: 1 })
      if (url.includes('/commits')) return Response.json({ items: [{ sha: 'abc1234', subject: 'init', committed_at: '2026-12-28T00:00:00Z' }], total: 1 })
      return Response.json({ items: [], total: 0 })
    }))

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }],
    })
    const wrapper = mount(Pipeline, {
      props: { id: 'proj-1' },
      global: { plugins: [createPinia(), router, ElementPlus] },
    })
    wrappers.push(wrapper)
    await flushPromises()
    vi.advanceTimersByTime(500)
    await flushPromises()

    expect(wrapper.get('.preview pre.code-block').text()).toContain('rev 1')
    const saveBtn = wrapper.findAll('button').find(b => b.text().includes('Save Blueprint Revision'))!
    expect((saveBtn.element as HTMLButtonElement).disabled).toBe(false)

    // Edit cron -> preview MUST stay mounted (dimmed) with no height collapse, while Save is disabled
    const cronInput = wrapper.get<HTMLInputElement>('input[placeholder="H 2 * * *"]')
    await cronInput.setValue('H 3 * * *')
    await nextTick()
    expect(wrapper.get('.preview pre.code-block').text()).toContain('rev 1')
    expect(wrapper.get('.preview pre.code-block').classes()).toContain('is-refreshing')
    expect((saveBtn.element as HTMLButtonElement).disabled).toBe(true)

    // After debounce resolves, preview updates to rev 2 and Save re-enables
    vi.advanceTimersByTime(500)
    await flushPromises()
    expect(wrapper.get('.preview pre.code-block').text()).toContain('rev 2')
    expect(wrapper.get('.preview pre.code-block').classes()).not.toContain('is-refreshing')
    expect((saveBtn.element as HTMLButtonElement).disabled).toBe(false)
  })

  it('handles rapid filter changes in Runs without dropping the latest query or masking existing rows', async () => {
    const runCalls: string[] = []
    const gates: Record<string, ReturnType<typeof deferred<Response>>> = {}
    const makeRun = (id: string, status: string) => ({
      id, project_id: 'proj-1', blueprint_id: 'bp-1', branch: 'main', commit_sha: 'abcdef1234',
      status, trigger_type: 'MANUAL', created_at: '2026-12-28T00:00:00Z',
    })

    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString()
      if (url.endsWith('/projects/proj-1')) {
        return Promise.resolve(Response.json({ id: 'proj-1', name: 'Demo', status: 'ACTIVE', default_branch: 'main' }))
      }
      if (url.includes('/projects/proj-1/runs?')) {
        runCalls.push(url)
        const st = new URL(url, 'http://localhost').searchParams.get('status') ?? ''
        if (!st) return Promise.resolve(Response.json({ items: [makeRun('r-all', 'SUCCEEDED')], total: 1, page: 1, page_size: 20 }))
        gates[st] = deferred<Response>()
        return gates[st].promise
      }
      return Promise.resolve(Response.json({ items: [], total: 0, page: 1, page_size: 100 }))
    }))

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }],
    })
    const wrapper = mount(Runs, {
      props: { id: 'proj-1' },
      global: { plugins: [createPinia(), router, ElementPlus], stubs: { ElDialog: overlayStub } },
    })
    wrappers.push(wrapper)
    await flushPromises()
    expect(wrapper.text()).toContain('r-all')

    const statusSelect = wrapper.get('.filters').findAllComponents({ name: 'ElSelect' })[0]
    expect(statusSelect).toBeDefined()
    statusSelect.vm.$emit('update:modelValue', 'FAILED')
    await nextTick()
    statusSelect.vm.$emit('update:modelValue', 'SUCCEEDED')
    await nextTick()

    expect(runCalls.some(u => u.includes('status=FAILED'))).toBe(true)
    expect(runCalls.some(u => u.includes('status=SUCCEEDED'))).toBe(true)

    // Latest query wins even when earlier query resolves later
    gates.SUCCEEDED.resolve(Response.json({ items: [makeRun('r-ok', 'SUCCEEDED')], total: 1, page: 1, page_size: 20 }))
    await flushPromises()
    gates.FAILED.resolve(Response.json({ items: [makeRun('r-fail', 'FAILED')], total: 1, page: 1, page_size: 20 }))
    await flushPromises()

    expect(wrapper.text()).toContain('r-ok')
    expect(wrapper.text()).not.toContain('r-fail')
  })

  it('enforces theme token hygiene, viewport-bounded dialogs, and prefers-reduced-motion rules across frontend/src', () => {
    const srcRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
    const offenders: string[] = []
    for (const file of walkSourceFiles(srcRoot)) {
      const content = fs.readFileSync(file, 'utf8')
      if (/var\(--(primary|line|surface-alt)\b/.test(content)) {
        offenders.push(path.relative(srcRoot, file))
      }
    }
    expect(offenders).toEqual([])

    const styleCss = fs.readFileSync(path.join(srcRoot, 'style.css'), 'utf8')
    expect(styleCss).toContain('prefers-reduced-motion: reduce')
    expect(styleCss).toContain('max-height: calc(100dvh')
    expect(styleCss).toContain('overflow-y: auto')
    expect(styleCss).toContain('--el-color-success-dark-2')
  })
})
