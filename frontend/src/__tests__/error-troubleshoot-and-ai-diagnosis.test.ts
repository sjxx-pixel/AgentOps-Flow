import ElementPlus from 'element-plus'
import { createPinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '../api'
import ErrorTroubleshootDialog from '../components/ErrorTroubleshootDialog.vue'
import Failure from '../components/Failure.vue'
import LocalDevWorkspacePanel from '../components/LocalDevWorkspacePanel.vue'
import UserGuideDrawer from '../components/UserGuideDrawer.vue'
import { locale } from '../i18n'
import { isRuntimeFailureSuperseded } from '../localDiagnostics'
import { useSession } from '../session'
import { closeTroubleshoot, openTroubleshoot, resetTroubleshootDedup, troubleshootOpen } from '../troubleshoot'

function makeRouter() {
  return createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/', component: { template: '<div />' } },
      { path: '/settings', component: { template: '<div />' } },
    ],
  })
}

const dialogStub = {
  props: ['modelValue', 'title'],
  emits: ['update:modelValue', 'close'],
  template: '<div v-if="modelValue" data-testid="stub-dialog"><slot /><slot name="footer" /></div>',
}

describe('Global Error Troubleshooting Dialog, AI Root-Cause Diagnosis & Stale-Error Clearing', () => {
  beforeEach(() => {
    locale.value = 'en-US'
    closeTroubleshoot()
    resetTroubleshootDedup()
  })

  afterEach(() => {
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
    closeTroubleshoot()
    resetTroubleshootDedup()
  })

  it('auto-opens unified troubleshooting dialog on Failure (Scheme B), shows unconfigured AI onboarding, and runs local & confirmed-cloud AI diagnosis', async () => {
    const pinia = createPinia()
    const router = makeRouter()
    const session = useSession(pinia)
    session.token = 'test-token'

    let readinessMode: 'UNCONFIGURED' | 'LOCAL_READY' | 'CLOUD_READY' = 'UNCONFIGURED'
    let externalAllowed = true
    const explainCalls: Array<Record<string, unknown>> = []

    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      const body = init?.body ? JSON.parse(String(init.body)) : undefined
      if (url.includes('/diagnostics/model-readiness')) {
        if (readinessMode === 'UNCONFIGURED') {
          return Response.json({
            status: 'UNCONFIGURED',
            recommended_profile: null,
            local_profiles: [],
            cloud_profiles: [],
            has_local_model: false,
            has_cloud_model: false,
            external_llm_allowed: true,
          })
        }
        if (readinessMode === 'LOCAL_READY') {
          const prof = { id: 'ollama-1', label: 'Local Ollama', vendor: 'ollama', model: 'qwen2.5-coder:7b', is_local: true }
          return Response.json({
            status: 'LOCAL_READY',
            recommended_profile: prof,
            local_profiles: [prof],
            cloud_profiles: [],
            has_local_model: true,
            has_cloud_model: false,
            external_llm_allowed: true,
          })
        }
        const prof = { id: 'cloud-1', label: 'Cloud GPT', vendor: 'openai', model: 'gpt-4o-mini', is_local: false }
        return Response.json({
          status: 'CLOUD_READY',
          recommended_profile: prof,
          local_profiles: [],
          cloud_profiles: [prof],
          has_local_model: false,
          has_cloud_model: true,
          external_llm_allowed: externalAllowed,
        })
      }
      if (url.endsWith('/diagnostics/explain-error')) {
        explainCalls.push(body)
        if (body.preview_only) {
          return Response.json({
            mode: 'PREVIEW',
            profile_id: 'cloud-1',
            profile_label: 'Cloud GPT',
            model: 'gpt-4o-mini',
            is_local: false,
            hypotheses: [],
            recommended_fixes: [],
            redacted_payload_preview: { facts: { path: '<HOST_PATH>' }, excerpts: ['No module named fastapi'] },
          })
        }
        return Response.json({
          mode: body.allow_cloud_send ? 'CLOUD_LLM' : 'LOCAL_LLM',
          profile_id: body.allow_cloud_send ? 'cloud-1' : 'ollama-1',
          profile_label: body.allow_cloud_send ? 'Cloud GPT' : 'Local Ollama',
          model: body.allow_cloud_send ? 'gpt-4o-mini' : 'qwen2.5-coder:7b',
          is_local: !body.allow_cloud_send,
          root_cause_category: 'MISSING_DEPENDENCY',
          confidence: '0.91',
          hypotheses: ['FastAPI is not installed in the active virtualenv.'],
          recommended_fixes: ['Run pip install fastapi in your virtual environment.'],
          redacted_payload_preview: { facts: { path: '<HOST_PATH>' } },
        })
      }
      return Response.json({})
    }))

    const dialogWrapper = mount(ErrorTroubleshootDialog, {
      global: { plugins: [pinia, router, ElementPlus], stubs: { ElDialog: dialogStub } },
    })
    const failureWrapper = mount(Failure, {
      props: { error: new ApiError(500, 'PROCESS_EXITED_NONZERO', 'Process exited') },
      global: { plugins: [pinia, router, ElementPlus] },
    })
    try {
      await flushPromises()
      // 1. Scheme B auto-popup opened + unconfigured AI onboarding prompt shown
      expect(troubleshootOpen.value).toBe(true)
      expect(dialogWrapper.find('[data-testid="ts-ai-unconfigured"]').exists()).toBe(true)
      expect(dialogWrapper.text()).toContain('Ollama')

      // 2. Local model ready -> direct local AI diagnosis without cloud confirmation
      readinessMode = 'LOCAL_READY'
      closeTroubleshoot()
      await flushPromises()
      openTroubleshoot({
        title: 'backend exited',
        code: 'PROCESS_EXITED_NONZERO',
        cause: 'Startup failure',
        steps: ['Check logs'],
        logLines: ["ModuleNotFoundError: No module named 'fastapi'"],
        source: 'local_runtime',
      })
      await flushPromises()
      await dialogWrapper.get('[data-testid="ts-run-ai-btn"]').trigger('click')
      await flushPromises()
      expect(dialogWrapper.get('[data-testid="ts-ai-result"]').text()).toContain('FastAPI is not installed')
      expect(explainCalls[0]).toMatchObject({ allow_cloud_send: false, preview_only: false })

      // 3. Cloud model ready -> preview first, then explicit confirm before sending
      readinessMode = 'CLOUD_READY'
      externalAllowed = true
      closeTroubleshoot()
      await flushPromises()
      openTroubleshoot({
        title: 'backend exited cloud',
        code: 'PROCESS_EXITED_NONZERO',
        cause: 'Startup failure',
        steps: ['Check logs'],
        source: 'local_runtime',
      })
      await flushPromises()
      await dialogWrapper.get('[data-testid="ts-preview-cloud-btn"]').trigger('click')
      await flushPromises()
      expect(dialogWrapper.get('[data-testid="ts-redacted-preview"]').text()).toContain('<HOST_PATH>')
      await dialogWrapper.get('[data-testid="ts-confirm-cloud-btn"]').trigger('click')
      await flushPromises()
      expect(dialogWrapper.get('[data-testid="ts-ai-result"]').text()).toContain('Cloud AI Analysis')
      expect(explainCalls[explainCalls.length - 1]).toMatchObject({ allow_cloud_send: true })

      // 4. Restricted project blocks cloud AI
      externalAllowed = false
      closeTroubleshoot()
      await flushPromises()
      openTroubleshoot({
        title: 'restricted err',
        code: 'PROCESS_EXITED_NONZERO',
        cause: 'Startup failure',
        steps: ['Check logs'],
        projectId: 'proj-r',
      })
      await flushPromises()
      expect(dialogWrapper.find('[data-testid="ts-egress-blocked-alert"]').exists()).toBe(true)
    } finally {
      failureWrapper.unmount()
      dialogWrapper.unmount()
    }
  })

  it('clears stale runtime crash banner after Re-detect Apply and supports Apply & Start', async () => {
    expect(
      isRuntimeFailureSuperseded(
        { confirmed_at: '2026-12-29T02:05:00Z' } as never,
        { id: 'rt-1', status: 'EXITED', failure_reason: 'PROCESS_EXITED_NONZERO', finished_at: '2026-12-29T02:00:00Z' } as never,
      ),
    ).toBe(true)

    let confirmedAt = '2026-12-29T01:00:00Z'
    let startedCount = 0
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      const method = (init?.method ?? 'GET').toUpperCase()
      if (url.endsWith('/local-workspace/projects/proj-stale/workspace')) {
        return Response.json({
          project_id: 'proj-stale',
          local_runtime_logs_enabled: true,
          summary: {
            project_id: 'proj-stale', host_name: 'dev-host', host_status: 'ONLINE',
            total_services: 1, confirmed_services: 1, running_services: 0,
            healthy_services: 0, unhealthy_services: 0, unknown_services: 0,
            overall_status: 'FAILED', active_endpoints: [],
          },
          bindings: [{
            binding: {
              id: 'bind-1', workspace_id: 'ws-1', version_no: 1, host_id: 'h-1',
              authorized_root_id: 'r-1', relative_path: 'demo', project_id: 'proj-stale',
              discovery_digest: 'd'.repeat(64), local_stack_evidence_json: null,
            },
            host_name: 'dev-host', host_status: 'ONLINE', host_os_family: 'WINDOWS',
            root_display_label: 'Work', root_revoked_at: null,
            services: [{
              service: {
                id: 'svc-be', workspace_id: 'ws-1', version_no: 2, binding_id: 'bind-1',
                name: 'backend', service_kind: 'BACKEND', relative_root: '.',
                launch_profile_json: { executable: 'python', args: ['-m', 'uvicorn', 'app.server:app'], port: 8000, shell: false },
                health_probe_json: { kind: 'TCP', interval_seconds: 5, timeout_seconds: 2 },
                confirmed_by: 'admin', confirmed_at: confirmedAt,
              },
              latest_runtime: {
                id: 'rt-old-fail', workspace_id: 'ws-1', version_no: 1, service_id: 'svc-be',
                host_id: 'h-1', client_run_token: 'tok', status: 'EXITED', health_status: 'UNHEALTHY',
                os_pid: null, process_started_at: null, os_group_id: null,
                started_at: '2026-12-29T01:01:00Z', finished_at: '2026-12-29T01:02:00Z',
                failure_reason: 'PROCESS_EXITED_NONZERO', port_lease: null,
              },
            }],
          }],
        })
      }
      if (url.includes('/local-workspace/runtimes/rt-old-fail/logs')) {
        return Response.json({ runtime_id: 'rt-old-fail', status: 'EXITED', lines: [], next_cursor: 0, total_retained_lines: 0, max_lines: 2000, dropped_lines: 0, truncated: false })
      }
      if (url.endsWith('/local-workspace/roots/r-1/discover')) {
        return Response.json({
          id: 'cmd-1',
          status: 'SUCCEEDED',
          result_json: {
            mode: 'inspect',
            project: {
              relative_path: 'demo',
              discovery_digest: 'e'.repeat(64),
              services: [{
                name: 'backend', service_kind: 'BACKEND', relative_root: '.',
                launch_profile_json: { executable: 'python', args: ['-m', 'uvicorn', 'src.api.server:app'], port: 8018, shell: false },
                health_probe_json: { kind: 'HTTP', path: '/health', interval_seconds: 5, timeout_seconds: 2 },
              }],
            },
          },
        }, { status: 202 })
      }
      if (url.endsWith('/local-workspace/bindings/bind-1/evidence')) {
        return Response.json({ id: 'bind-1', version_no: 2 })
      }
      if (url.endsWith('/local-workspace/services/svc-be/confirm')) {
        confirmedAt = '2026-12-29T02:00:00Z'
        return Response.json({
          id: 'svc-be', version_no: 3, name: 'backend', service_kind: 'BACKEND', relative_root: '.',
          launch_profile_json: { executable: 'python', args: ['-m', 'uvicorn', 'src.api.server:app'], port: 8018, shell: false },
          confirmed_at: confirmedAt,
        })
      }
      if (url.endsWith('/local-workspace/services/svc-be/start') && method === 'POST') {
        startedCount += 1
        return Response.json({ id: 'rt-new', status: 'STARTING' }, { status: 202 })
      }
      return Response.json({})
    }))

    const wrapper = mount(LocalDevWorkspacePanel, {
      props: { projectId: 'proj-stale' },
      global: { plugins: [createPinia(), ElementPlus], stubs: { ElDialog: dialogStub, ElDrawer: dialogStub } },
    })
    try {
      await flushPromises()
      expect(wrapper.find('[data-testid="config-updated-notice"]').exists()).toBe(false)
      expect(wrapper.text()).toContain('PROCESS_EXITED_NONZERO')

      await wrapper.get('[data-testid="redetect-services-btn"]').trigger('click')
      await flushPromises()
      await wrapper.get('[data-testid="apply-and-start-redetect-btn"]').trigger('click')
      await flushPromises()

      expect(startedCount).toBe(1)
      expect(wrapper.find('[data-testid="redetect-feedback-banner"]').exists()).toBe(true)
      expect(wrapper.find('[data-testid="config-updated-notice"]').exists()).toBe(true)
      expect(wrapper.text()).not.toContain('PROCESS_EXITED_NONZERO')
    } finally {
      wrapper.unmount()
    }
  })

  it('documents local Ollama vs cloud AI Root-Cause Diagnosis in the built-in User Guide', async () => {
    const router = makeRouter()
    const wrapper = mount(UserGuideDrawer, {
      props: { open: true, chapter: 'troubleshooting', inDesktop: true, ciRunning: false },
      global: { plugins: [createPinia(), router, ElementPlus], stubs: { ElDrawer: dialogStub } },
    })
    try {
      await flushPromises()
      const faq = wrapper.get('[data-testid="faq-ai-root-cause-diagnosis"]')
      expect(faq.text()).toContain('Ollama')
      expect(faq.text()).toContain('127.0.0.1:11434/v1')
      expect(faq.text()).toContain('<HOST_PATH>')
    } finally {
      wrapper.unmount()
    }
  })
})
