import { flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { afterEach, describe, expect, it, vi } from 'vitest'
import ElementPlus from 'element-plus'
import { makeRouter } from '../router'
import { useSession } from '../session'
import ProjectReadinessPanel from '../components/ProjectReadinessPanel.vue'
import type { ProjectReadinessView } from '../contracts'

function mockResponse(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

function makeReport(opts: { enableEval: boolean; enableRepair: boolean }): ProjectReadinessView {
  return {
    schema_version: 1,
    checked_at: '2026-12-25T11:30:00Z',
    project_id: 'proj-1',
    project_slug: 'demo',
    project_name: 'Demo Agent',
    source_kind: 'GIT_BOUND',
    target: 'cd_local_compose',
    enable_eval: opts.enableEval,
    enable_repair: opts.enableRepair,
    overall_status: 'BLOCKED',
    commit_sha: 'a'.repeat(40),
    repo_scan_status: 'SCANNED',
    selected_environment_id: 'env-1',
    selected_environment_name: 'staging',
    summary: {
      total: opts.enableEval ? 3 : 2,
      passed: 1,
      warnings: 0,
      blocked: opts.enableEval ? 2 : 1,
      agent_auto_fix_count: 0,
      user_input_count: 0,
      user_ui_action_count: opts.enableEval ? 2 : 1,
    },
    checks: [
      {
        id: 'compose_guard',
        category: 'security',
        title: 'Compose Security Guard Dry-Run',
        status: 'PASS',
        action_owner: 'NONE',
        sensitive: false,
        summary: 'Passed compose_guard.',
        details: {},
        console_path: null,
        console_action: null,
      },
      {
        id: 'env_bundle_keys',
        category: 'security',
        title: 'Runtime Environment Secrets (env_bundle)',
        status: 'BLOCKED',
        action_owner: 'USER_ACTION_IN_UI',
        sensitive: true,
        summary: "Missing required variable key(s): API_SECRET.",
        details: { missing_env_keys: ['API_SECRET'] },
        console_path: '/projects/proj-1/deployments',
        console_action: 'Fill API_SECRET in Deployments.',
      },
      ...(opts.enableEval
        ? [
            {
              id: 'eval_dataset',
              category: 'eval' as const,
              title: 'Published Evaluation Dataset Version',
              status: 'BLOCKED' as const,
              action_owner: 'USER_ACTION_IN_UI' as const,
              sensitive: false,
              summary: 'No published Dataset Version found.',
              details: {},
              console_path: '/datasets',
              console_action: 'Publish a dataset version.',
            },
          ]
        : []),
      ...(opts.enableRepair
        ? [
            {
              id: 'repair_guardrails',
              category: 'repair' as const,
              title: 'Bounded Repair Agent Guardrails',
              status: 'PASS' as const,
              action_owner: 'NONE' as const,
              sensitive: false,
              summary: 'Max 1 bounded repair pass; forbidden to edit frozen datasets.',
              details: {},
              console_path: null,
              console_action: null,
            },
          ]
        : []),
    ],
    action_groups: {
      agent_auto_fix: [],
      user_input_in_chat: [],
      user_action_in_ui: [],
    },
    missing_sensitive_items: [
      {
        id: 'env_bundle_keys',
        kind: 'env_bundle',
        title: "Missing env_bundle Keys in 'staging'",
        missing_keys: ['API_SECRET'],
        console_path: '/projects/proj-1/deployments',
        instruction: 'Open Deployments and fill API_SECRET.',
      },
    ],
    recommended_templates: [
      {
        path: 'Dockerfile',
        reason: 'Container packaging',
        content: 'FROM python:3.12-slim\nEXPOSE 8000\n',
      },
    ],
    next_steps: ['Fill API_SECRET in Deployments.'],
  }
}

describe('v1.7 ProjectReadinessPanel onboarding card', () => {
  afterEach(() => {
    vi.restoreAllMocks()
    localStorage.clear()
  })

  it('displays missing sensitive keys with console link and re-queries when Eval/Repair switches toggle', async () => {
    localStorage.setItem('aof.locale', 'en-US')
    const calls: string[] = []
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
      calls.push(url)
      const parsed = new URL(url, 'http://127.0.0.1:15173')
      const enableEval = parsed.searchParams.get('enable_eval') === 'true'
      const enableRepair = parsed.searchParams.get('enable_repair') === 'true'
      return mockResponse(makeReport({ enableEval, enableRepair }))
    })

    const pinia = createPinia()
    const router = makeRouter(pinia)
    useSession(pinia).start('jwt-1', 'ws-1', '2099-01-01T00:00:00Z')
    await router.push('/projects/proj-1')
    await router.isReady()

    const wrapper = mount(ProjectReadinessPanel, {
      props: { projectId: 'proj-1', projectName: 'Demo Agent', environments: [] },
      global: { plugins: [pinia, router, ElementPlus] },
    })
    await flushPromises()

    expect(calls[0]).toContain('/api/v1/projects/proj-1/readiness')
    expect(calls[0]).toContain('enable_eval=false')
    expect(calls[0]).toContain('enable_repair=false')
    expect(wrapper.get('[data-testid="readiness-sensitive-box"]').text()).toContain('API_SECRET')
    expect(wrapper.find('[data-testid="readiness-check-eval_dataset"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="readiness-templates"]').exists()).toBe(true)

    // Toggle Eval Agent & Repair Agent switches
    await wrapper.get('[data-testid="readiness-eval-switch"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="readiness-repair-switch"]').trigger('click')
    await flushPromises()

    expect(calls.some((u) => u.includes('enable_eval=true') && u.includes('enable_repair=true'))).toBe(true)
    expect(wrapper.find('[data-testid="readiness-check-eval_dataset"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="readiness-check-repair_guardrails"]').exists()).toBe(true)

    // Clicking Open Console Page navigates straight to the exact deployments route
    const pushSpy = vi.spyOn(router, 'push').mockResolvedValue(undefined)
    const openBtn = wrapper.findAll('button').find((b) => b.text().includes('Open Console Page'))
    expect(openBtn).toBeDefined()
    await openBtn!.trigger('click')
    await flushPromises()
    expect(pushSpy).toHaveBeenCalledWith('/projects/proj-1/deployments')
  })

  it('passes source_snapshot_id and renders SNAPSHOT_SCANNED / HOST_NOT_ALLOWED status with Git & Network shortcut', async () => {
    localStorage.setItem('aof.locale', 'en-US')
    const calls: string[] = []
    let scanStatus: ProjectReadinessView['repo_scan_status'] = 'SNAPSHOT_SCANNED'
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
      calls.push(url)
      return mockResponse({
        ...makeReport({ enableEval: false, enableRepair: false }),
        source_kind: scanStatus === 'SNAPSHOT_SCANNED' ? 'LOCAL_ONLY' : 'GIT_BOUND',
        repo_scan_status: scanStatus,
      })
    })

    const pinia = createPinia()
    const router = makeRouter(pinia)
    useSession(pinia).start('jwt-1', 'ws-1', '2099-01-01T00:00:00Z')
    await router.push('/projects/proj-1')
    await router.isReady()

    const wrapper = mount(ProjectReadinessPanel, {
      props: { projectId: 'proj-1', projectName: 'Local Agent', environments: [], sourceSnapshotId: 'snap-123' },
      global: { plugins: [pinia, router, ElementPlus] },
    })
    await flushPromises()

    expect(calls[0]).toContain('source_snapshot_id=snap-123')
    expect(wrapper.get('[data-testid="readiness-scan-status"]').text()).toBe('Snapshot Scanned')

    scanStatus = 'HOST_NOT_ALLOWED'
    await wrapper.findAll('button').find((b) => b.text().includes('Re-check'))!.trigger('click')
    await flushPromises()

    const pushSpy = vi.spyOn(router, 'push').mockResolvedValue(undefined)
    expect(wrapper.get('[data-testid="readiness-scan-status"]').text()).toContain('not allowlisted')
    await wrapper.get('[data-testid="readiness-open-git-settings"]').trigger('click')
    expect(pushSpy).toHaveBeenCalledWith('/settings?section=git')
  })
})
