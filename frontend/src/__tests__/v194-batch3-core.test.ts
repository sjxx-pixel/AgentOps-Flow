import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia } from 'pinia'
import ts from 'typescript'
import { nextTick } from 'vue'
import { createMemoryHistory, createRouter, type RouteRecordRaw } from 'vue-router'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '../api'
import LocalDevWorkspacePanel from '../components/LocalDevWorkspacePanel.vue'
import LocalDiscoveryDialog from '../components/LocalDiscoveryDialog.vue'
import ProjectContextDrawer from '../components/ProjectContextDrawer.vue'
import Status from '../components/Status.vue'
import { formatApiError, formatErrorCode } from '../errorFormat'
import { locale, t } from '../i18n'
import ProjectDetail from '../pages/ProjectDetail.vue'
import { useProjectContext } from '../projectContext'
import type { Project } from '../contracts'

const wrappers: VueWrapper[] = []
const overlay = {
  props: ['modelValue', 'title'],
  emits: ['update:modelValue', 'close'],
  template: '<div v-if="modelValue" class="test-overlay"><slot /><slot name="footer" /></div>',
}
const page = (items: unknown[]) =>
  Response.json({ items, total: items.length, page: 1, page_size: 100 })

afterEach(() => {
  wrappers.splice(0).forEach(w => w.unmount())
  document.body.innerHTML = ''
  localStorage.clear()
  vi.useRealTimers()
  vi.unstubAllGlobals()
  locale.value = 'en-US'
})

function makeRouter(routes: RouteRecordRaw[] = []) {
  return createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/projects', component: { template: '<div />' } },
      { path: '/projects/:id', component: ProjectDetail, props: true },
      { path: '/projects/:id/pipeline', component: { template: '<div />' } },
      { path: '/projects/:id/runs', component: { template: '<div />' } },
      { path: '/projects/:id/datasets', component: { template: '<div />' } },
      { path: '/projects/:id/quality-gate', component: { template: '<div />' } },
      { path: '/projects/:id/deployments', component: { template: '<div />' } },
      { path: '/settings', component: { template: '<div />' } },
      ...routes,
    ],
  })
}

describe('P0-14 LocalDiscoveryDialog container inspect, pin/merge re-inspect, & fixed-port/profile preservation', () => {
  it('allows explicit Use This Folder / Inspect Anyway on non-conflicted CONTAINER entries and populates real services', async () => {
    const discoverPayloads: Array<Record<string, unknown>> = []
    const curationPayloads: Array<Record<string, unknown>> = []

    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/local-workspace/hosts')) {
        return Response.json([{ id: 'host-1', workspace_id: 'ws-1', version_no: 1, name: 'dev-box', os_family: 'WINDOWS', status: 'ONLINE', host_fingerprint: null, device_key_id: null, last_seen_at: null }])
      }
      if (url.endsWith('/local-workspace/hosts/host-1/roots')) {
        return Response.json([{ id: 'root-1', workspace_id: 'ws-1', version_no: 1, host_id: 'host-1', opaque_root_key: 'ws', display_label: 'Workspace', revoked_at: null, discovery_curation_json: { excluded_paths: [], pinned_roots: [], merged_groups: {} } }])
      }
      if (url.endsWith('/local-workspace/roots/root-1/curation') && init?.method === 'PUT') {
        const body = JSON.parse(String(init.body))
        curationPayloads.push(body)
        return Response.json({ id: 'root-1', workspace_id: 'ws-1', version_no: 2, host_id: 'host-1', opaque_root_key: 'ws', display_label: 'Workspace', revoked_at: null, discovery_curation_json: { excluded_paths: body.excluded_paths, pinned_roots: body.pinned_roots, merged_groups: body.merged_groups } })
      }
      if (url.endsWith('/local-workspace/roots/root-1/discover') && init?.method === 'POST') {
        const body = JSON.parse(String(init.body))
        discoverPayloads.push(body)
        if (body.mode === 'browse') {
          return Response.json({
            id: 'cmd-browse',
            status: 'SUCCEEDED',
            result_json: {
              mode: 'browse',
              relative_path: '.',
              truncated: false,
              directory_role: 'CONTAINER',
              classification: 'CONTAINER',
              current_markers: { has_git: false, has_package_json: false, has_pyproject: false, has_compose: false, has_venv: false },
              entries: [
                { name: 'app-root', relative_path: 'app-root', has_git: false, has_package_json: false, has_pyproject: false, has_compose: false, has_venv: false, is_excluded: false, has_children: true, directory_role: 'CONTAINER', classification: 'CONTAINER' },
              ],
            },
          })
        }
        return Response.json({
          id: 'cmd-inspect-1',
          status: 'SUCCEEDED',
          result_json: {
            mode: 'inspect',
            project: {
              relative_path: body.relative_path,
              suggested_name: 'single-app',
              discovery_digest: 'sha-single',
              directory_role: 'PROJECT_ROOT',
              classification: 'APP_PROJECT',
              signals: ['USER_PINNED'],
              recommended_selected: true,
              has_git: false,
              has_compose: false,
              has_env_file: false,
              has_env_example: false,
              languages: ['Python'],
              frameworks: ['FastAPI'],
              package_managers: [],
              python_envs_detected: [],
              external_dependencies: [],
              service_relations: [],
              services: [
                { name: 'api', service_kind: 'BACKEND', relative_root: '.', launch_profile_json: { executable: 'python', args: ['main.py'], port: 8000, shell: false } },
              ],
              evidence_paths: ['main.py'],
            },
          },
        })
      }
      if (url.endsWith('/check-conflicts')) {
        const body = JSON.parse(String(init?.body))
        const statuses: Record<string, unknown> = {}
        for (const p of body.relative_paths) statuses[p] = { relative_path: p, status: 'UNBOUND', conflicts: [] }
        return Response.json({ statuses })
      }
      return Response.json({})
    }))

    const router = makeRouter()
    await router.push('/projects')
    const wrapper = mount(LocalDiscoveryDialog, {
      props: { modelValue: true, existingProjects: [] },
      global: { plugins: [createPinia(), router, ElementPlus], stubs: { ElDialog: overlay } },
    })
    wrappers.push(wrapper)
    await flushPromises()

    // Non-conflicted CONTAINER current dir and child entry both expose explicit inspect anyway CTA
    expect(wrapper.find('[data-testid="browse-current-inspect-anyway-btn"]').exists()).toBe(true)
    const entryBtn = wrapper.get('[data-testid="entry-inspect-anyway-btn"]')
    await entryBtn.trigger('click')
    await flushPromises()

    expect(curationPayloads.at(-1)?.pinned_roots).toContain('app-root')
    expect(discoverPayloads.some(p => p.mode === 'inspect' && p.relative_path === 'app-root')).toBe(true)
    expect(wrapper.find('[data-testid="browse-selected-card"]').exists()).toBe(true)
    const nameInput = wrapper.get('[data-testid="browse-selected-card"] .name-inline input')
    expect((nameInput.element as HTMLInputElement).value).toBe('single-app')
    expect(wrapper.text()).toContain('api')
  })

  it('re-runs inspect inside pinProjectRoot and mergeCardInto, preserves fixed package_script ports and full launch_profile_json fields', async () => {
    const batchPayloads: Array<Record<string, unknown>> = []
    const inspectPaths: string[] = []
    let cmdSeq = 0

    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/local-workspace/hosts')) {
        return Response.json([{ id: 'host-1', workspace_id: 'ws-1', version_no: 1, name: 'dev-box', os_family: 'WINDOWS', status: 'ONLINE', host_fingerprint: null, device_key_id: null, last_seen_at: null }])
      }
      if (url.endsWith('/local-workspace/hosts/host-1/roots')) {
        return Response.json([{ id: 'root-1', workspace_id: 'ws-1', version_no: 1, host_id: 'host-1', opaque_root_key: 'ws', display_label: 'Workspace', revoked_at: null, discovery_curation_json: { excluded_paths: [], pinned_roots: [], merged_groups: {} } }])
      }
      if (url.endsWith('/local-workspace/roots/root-1/curation') && init?.method === 'PUT') {
        const body = JSON.parse(String(init.body))
        return Response.json({ id: 'root-1', workspace_id: 'ws-1', version_no: 2, host_id: 'host-1', opaque_root_key: 'ws', display_label: 'Workspace', revoked_at: null, discovery_curation_json: { excluded_paths: body.excluded_paths, pinned_roots: body.pinned_roots, merged_groups: body.merged_groups } })
      }
      if (url.endsWith('/local-workspace/roots/root-1/discover') && init?.method === 'POST') {
        const body = JSON.parse(String(init.body))
        cmdSeq += 1
        if (body.mode === 'projects') {
          return Response.json({
            id: `cmd-projects-${cmdSeq}`,
            status: 'SUCCEEDED',
            result_json: {
              mode: 'projects',
              discovery_digest: 'dig-batch',
              truncated: false,
              candidates: [],
              projects: [
                {
                  relative_path: 'suite/backend',
                  suggested_name: 'backend',
                  discovery_digest: 'dig-be',
                  directory_role: 'PROJECT_ROOT',
                  classification: 'APP_PROJECT',
                  signals: [],
                  recommended_selected: true,
                  has_git: false, has_compose: false, has_env_file: false, has_env_example: false,
                  languages: ['Python'], frameworks: ['FastAPI'], package_managers: [], python_envs_detected: [], external_dependencies: [], service_relations: [], evidence_paths: [],
                  services: [
                    {
                      name: 'api',
                      service_kind: 'BACKEND',
                      relative_root: '.',
                      launch_profile_json: {
                        executable: 'python',
                        args: ['-m', 'uvicorn', 'app.main:app'],
                        port: 5173,
                        bind_address: '0.0.0.0',
                        reload: true,
                        extra_args: ['--log-level', 'debug'],
                        env_vars: { APP_MODE: 'dev' },
                        shell: false,
                      },
                    },
                  ],
                },
                {
                  relative_path: 'suite/frontend',
                  suggested_name: 'frontend',
                  discovery_digest: 'dig-fe',
                  directory_role: 'PROJECT_ROOT',
                  classification: 'APP_PROJECT',
                  signals: [],
                  recommended_selected: true,
                  has_git: false, has_compose: false, has_env_file: false, has_env_example: false,
                  languages: ['TypeScript'], frameworks: ['Vue'], package_managers: ['npm'], python_envs_detected: [], external_dependencies: [], service_relations: [], evidence_paths: [],
                  services: [
                    {
                      name: 'web',
                      service_kind: 'FRONTEND',
                      relative_root: '.',
                      launch_profile_json: {
                        kind: 'package_script',
                        executable: 'npm',
                        script_name: 'dev',
                        script_command: 'vite --port 5173',
                        script_sha256: 'a'.repeat(64),
                        port: 5173,
                        bind_address: '0.0.0.0',
                        extra_args: ['--open'],
                        env_vars: { VITE_ENV: 'local' },
                        shell: false,
                      },
                    },
                  ],
                },
              ],
            },
          })
        }
        if (body.mode === 'inspect') {
          inspectPaths.push(body.relative_path)
          return Response.json({
            id: `cmd-inspect-${cmdSeq}`,
            status: 'SUCCEEDED',
            result_json: {
              mode: 'inspect',
              project: {
                relative_path: body.relative_path,
                suggested_name: 'suite',
                discovery_digest: `dig-inspect-${body.relative_path}`,
                directory_role: 'PROJECT_ROOT',
                classification: 'APP_PROJECT',
                signals: ['USER_PINNED'],
                recommended_selected: true,
                has_git: false, has_compose: false, has_env_file: false, has_env_example: false,
                languages: ['Python', 'TypeScript'], frameworks: [], package_managers: [], python_envs_detected: [], external_dependencies: [], service_relations: [], evidence_paths: [],
                services: [
                  { name: 'pinned-api', service_kind: 'BACKEND', relative_root: '.', launch_profile_json: { executable: 'python', args: ['main.py'], port: 8000, shell: false } },
                ],
              },
            },
          })
        }
        return Response.json({ id: `cmd-browse-${cmdSeq}`, status: 'SUCCEEDED', result_json: { mode: 'browse', relative_path: '.', truncated: false, current_markers: {}, entries: [] } })
      }
      if (url.endsWith('/check-conflicts')) {
        const body = JSON.parse(String(init?.body))
        const statuses: Record<string, unknown> = {}
        for (const p of body.relative_paths) statuses[p] = { relative_path: p, status: 'UNBOUND', conflicts: [] }
        return Response.json({ statuses })
      }
      if (url.endsWith('/local-workspace/bindings/batch') && init?.method === 'POST') {
        batchPayloads.push(JSON.parse(String(init.body)))
        return Response.json({ registered: [{ project_id: 'proj-suite' }] })
      }
      return Response.json({})
    }))

    localStorage.setItem('aof.discoveryMode', 'batch')
    const router = makeRouter()
    await router.push('/projects')
    const wrapper = mount(LocalDiscoveryDialog, {
      props: { modelValue: true, existingProjects: [] },
      global: { plugins: [createPinia(), router, ElementPlus], stubs: { ElDialog: overlay } },
    })
    wrappers.push(wrapper)
    await flushPromises()

    await wrapper.get('[data-testid="start-batch-scan"]').trigger('click')
    await flushPromises()

    const vm = wrapper.vm as unknown as {
      batchCards: Array<{ key: string; commandId?: string; project: { relative_path: string }; services: unknown[] }>
      mergeTargetByCard: Record<string, string>
      mergeCardInto: (key: string) => Promise<void>
      pinProjectRoot: (card: unknown) => Promise<void>
      registerProjects: () => Promise<void>
    }

    // Merge suite/frontend into suite/backend -> rebases to 'suite' and re-runs inspect on 'suite'
    vm.mergeTargetByCard['suite/frontend'] = 'suite/backend'
    await vm.mergeCardInto('suite/frontend')
    await flushPromises()

    expect(inspectPaths).toContain('suite')
    expect(vm.batchCards).toHaveLength(1)
    expect(vm.batchCards[0].project.relative_path).toBe('suite')
    expect(vm.batchCards[0].commandId).toMatch(/^cmd-inspect-/)

    // Register merged project: fixed-port package_script stays 5173, bumpable uvicorn moves to 5174, full profile fields preserved!
    await vm.registerProjects()
    await flushPromises()

    expect(batchPayloads).toHaveLength(1)
    const item = (batchPayloads[0].items as Array<Record<string, unknown>>)[0]
    expect(item.discovery_command_id).toBe(vm.batchCards[0].commandId)
    const services = item.services as Array<{ name: string; launch_profile_json: Record<string, unknown> }>
    const apiSvc = services.find(s => s.name === 'api')!
    const webSvc = services.find(s => s.name === 'web')!
    expect(webSvc.launch_profile_json.port).toBe(5173)
    expect(webSvc.launch_profile_json.bind_address).toBe('0.0.0.0')
    expect(webSvc.launch_profile_json.extra_args).toEqual(['--open'])
    expect(webSvc.launch_profile_json.env_vars).toEqual({ VITE_ENV: 'local' })
    expect(apiSvc.launch_profile_json.port).toBe(5174)
    expect(apiSvc.launch_profile_json.bind_address).toBe('0.0.0.0')
    expect(apiSvc.launch_profile_json.reload).toBe(true)
    expect(apiSvc.launch_profile_json.extra_args).toEqual(['--log-level', 'debug'])
    expect(apiSvc.launch_profile_json.env_vars).toEqual({ APP_MODE: 'dev' })

    // Verify pinProjectRoot also re-runs inspect and populates real services
    const unpinnedCard = {
      key: 'loose-dir',
      project: { relative_path: 'loose-dir', suggested_name: 'loose', discovery_digest: 'old', classification: 'CONTAINER', directory_role: 'CONTAINER', signals: [], recommended_selected: false, has_git: false, has_compose: false, has_env_file: false, has_env_example: false, languages: [], frameworks: [], package_managers: [], python_envs_detected: [], external_dependencies: [], service_relations: [], services: [], evidence_paths: [] },
      selected: false,
      confirmZeroServices: false,
      mode: 'new',
      project_id: '',
      name: 'loose',
      slug: 'loose',
      services: [],
    }
    await vm.pinProjectRoot(unpinnedCard)
    await flushPromises()
    expect(inspectPaths).toContain('loose-dir')
    expect(unpinnedCard.services).toHaveLength(1)
  })
})

describe('P1-6 ProjectDetail version sync, 0-blueprint Snapshot & Run CI guidance, and local-capture unavailable hint', () => {
  it('syncs project.version_no after detectStack and saveOverrides so Attach Git never hits 409 STALE_VERSION', async () => {
    const attachBodies: Array<Record<string, unknown>> = []
    let serverVersion = 1

    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/projects/proj-local') && !init?.method) {
        return Response.json({ id: 'proj-local', slug: 'proj-local', name: 'LocalApp', source_kind: 'LOCAL_ONLY', provider: null, repository_url: null, default_branch: null, credential_id: null, version_no: serverVersion, status: 'ACTIVE' })
      }
      if (url.endsWith('/projects/proj-local/stack-profile') && !init?.method) {
        return Response.json({ commit_sha: 'a'.repeat(40), detected: { languages: ['Python'], frameworks: [], package_managers: [], test_runners: [], container_manifests: [], compose_files: [], compose_services: [], evidence: [], truncated: false }, effective: { languages: ['Python'], frameworks: [], package_managers: [], test_runners: [], container_manifests: [], compose_files: [], compose_services: [], container_port: 8000 }, overrides: {}, version_no: serverVersion })
      }
      if (url.endsWith('/projects/proj-local/detect-stack') && init?.method === 'POST') {
        serverVersion += 1
        return Response.json({ commit_sha: 'a'.repeat(40), detected: { languages: ['Python'], frameworks: ['FastAPI'], package_managers: [], test_runners: [], container_manifests: [], compose_files: [], compose_services: [], evidence: [], truncated: false }, effective: { languages: ['Python'], frameworks: ['FastAPI'], package_managers: [], test_runners: [], container_manifests: [], compose_files: [], compose_services: [], container_port: 8000 }, overrides: {}, version_no: serverVersion })
      }
      if (url.endsWith('/projects/proj-local/stack-profile') && init?.method === 'PUT') {
        serverVersion += 1
        return Response.json({ commit_sha: 'a'.repeat(40), detected: null, effective: { languages: ['Python'], frameworks: [], package_managers: [], test_runners: [], container_manifests: [], compose_files: [], compose_services: [], container_port: 9000 }, overrides: { container_port: 9000 }, version_no: serverVersion })
      }
      if (url.endsWith('/projects/proj-local/attach-git') && init?.method === 'POST') {
        const body = JSON.parse(String(init.body))
        attachBodies.push(body)
        return Response.json({ id: 'proj-local', slug: 'proj-local', name: 'LocalApp', source_kind: 'GIT_BOUND', provider: 'local', repository_url: body.repository_url, default_branch: 'main', credential_id: null, version_no: serverVersion + 1, status: 'ACTIVE' })
      }
      if (url.includes('/source-snapshots')) return page([{ id: 'snap-1', project_id: 'proj-local', origin: 'ARCHIVE_UPLOAD', content_sha256: 'a'.repeat(64), size_bytes: 120, file_count: 2, label: null, created_at: '2026-12-28T00:00:00Z' }])
      if (url.includes('/local-workspace/projects/proj-local/workspace')) return Response.json({ project_id: 'proj-local', local_runtime_logs_enabled: true, summary: { project_id: 'proj-local', host_name: null, host_status: null, total_services: 0, confirmed_services: 0, running_services: 0, healthy_services: 0, unhealthy_services: 0, unknown_services: 0, overall_status: 'UNCONFIGURED', active_endpoints: [] }, bindings: [] })
      if (url.includes('/readiness')) return Response.json({ overall_status: 'READY', checks: [], missing_secret_keys: [], starter_templates: [] })
      return page([])
    }))

    const router = makeRouter()
    await router.push('/projects/proj-local')
    const wrapper = mount(ProjectDetail, {
      props: { id: 'proj-local' },
      global: { plugins: [createPinia(), router, ElementPlus], stubs: { ElDialog: overlay, ProjectReadinessPanel: { template: '<div />' } } },
    })
    wrappers.push(wrapper)
    await flushPromises()

    // No local binding -> inline hint must explain why capture is unavailable
    expect(wrapper.find('[data-testid="local-capture-unavailable-hint"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="local-capture-bind-link"]').exists()).toBe(true)

    const vm = wrapper.vm as unknown as {
      detectStack: () => Promise<void>
      edit: () => void
      saveOverrides: () => Promise<void>
      attachForm: { provider: string; repository_url: string; default_branch: string }
      attachGitRepo: () => Promise<void>
      openSnapshotRunModal: () => void
    }

    // 0 blueprints: clicking Snapshot & Run CI shows clear Pipeline Designer guidance modal
    vm.openSnapshotRunModal()
    await flushPromises()
    expect(wrapper.find('[data-testid="no-blueprint-guidance"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="go-pipeline-designer-btn"]').exists()).toBe(true)

    // detectStack bumps version_no to 2; saveOverrides bumps version_no to 3
    await vm.detectStack()
    await flushPromises()
    vm.edit()
    await vm.saveOverrides()
    await flushPromises()

    vm.attachForm.provider = 'local'
    vm.attachForm.repository_url = '/repos/demo'
    await vm.attachGitRepo()
    await flushPromises()

    expect(attachBodies).toHaveLength(1)
    expect(attachBodies[0].version_no).toBe(3)
  })
})

describe('P1-7 LocalDevWorkspacePanel bind_address port checks, observed-port fix, exit log retry, restart timeout, & startAll finally', () => {
  function workspaceWithService(serviceOverrides: Record<string, unknown> = {}, runtimeOverrides: Record<string, unknown> | null = null) {
    return {
      project_id: 'proj-ws',
      local_runtime_logs_enabled: true,
      summary: {
        project_id: 'proj-ws',
        host_name: 'dev-host',
        host_status: 'ONLINE',
        total_services: 1,
        confirmed_services: 1,
        running_services: runtimeOverrides?.status === 'RUNNING' ? 1 : 0,
        healthy_services: 0,
        unhealthy_services: 0,
        unknown_services: 0,
        overall_status: 'STOPPED',
        active_endpoints: [],
      },
      bindings: [
        {
          binding: {
            id: 'bind-1', workspace_id: 'ws-1', version_no: 1, host_id: 'host-1', authorized_root_id: 'root-1',
            relative_path: '.', project_id: 'proj-ws', discovery_digest: null,
            local_stack_evidence_json: { python_envs_detected: [{ kind: 'project_venv', relative_dir: '.venv' }] },
          },
          host_name: 'dev-host',
          host_status: 'ONLINE',
          host_os_family: 'WINDOWS',
          root_display_label: 'Root',
          root_revoked_at: null,
          services: [
            {
              service: {
                id: 'svc-1',
                workspace_id: 'ws-1',
                version_no: 2,
                binding_id: 'bind-1',
                name: 'api',
                service_kind: 'BACKEND',
                relative_root: '.',
                launch_profile_json: {
                  executable: 'python',
                  args: ['-m', 'uvicorn', 'app.main:app'],
                  port: 8000,
                  bind_address: '0.0.0.0',
                  shell: false,
                },
                health_probe_json: { kind: 'TCP', interval_seconds: 5, timeout_seconds: 2 },
                confirmed_by: 'admin',
                confirmed_at: '2026-12-28T00:00:00Z',
                ...serviceOverrides,
              },
              latest_runtime: runtimeOverrides,
            },
          ],
        },
      ],
    }
  }

  it('checks ports using per-service bind_address and displays actual bind_address in conflictDialog', async () => {
    const checkPortBodies: Array<Record<string, unknown>> = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/workspace')) return Response.json(workspaceWithService())
      if (url.endsWith('/check-ports') && init?.method === 'POST') {
        const body = JSON.parse(String(init.body))
        checkPortBodies.push(body)
        return Response.json([{
          id: 'cmd-cp-1',
          status: 'SUCCEEDED',
          result_json: {
            mode: 'check_ports',
            bind_address: body.bind_address,
            ports: { '8000': { available: false, owner_kind: 'EXTERNAL', pid: 4321, process_name: 'python.exe', recommended_port: 8001 } },
          },
        }])
      }
      return Response.json({})
    }))

    const wrapper = mount(LocalDevWorkspacePanel, {
      props: { projectId: 'proj-ws' },
      global: { plugins: [createPinia(), ElementPlus], stubs: { ElDialog: overlay, ElDrawer: overlay, ProjectContextDrawer: { template: '<div />' } } },
    })
    wrappers.push(wrapper)
    await flushPromises()

    const vm = wrapper.vm as unknown as { checkPorts: () => Promise<void> }
    await vm.checkPorts()
    await flushPromises()

    expect(checkPortBodies).toHaveLength(1)
    expect(checkPortBodies[0].bind_address).toBe('0.0.0.0')

    await wrapper.get('[data-testid="resolve-port-conflict-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="conflict-port-address"]').text()).toBe('0.0.0.0:8000')
  })

  it('offers 1-click Use observed port :XXXX & Restart on LISTENING_PORT_MISMATCH', async () => {
    const calls: Array<{ url: string; body?: Record<string, unknown> }> = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/workspace')) {
        return Response.json(workspaceWithService({}, {
          id: 'rt-mismatch', workspace_id: 'ws-1', version_no: 1, service_id: 'svc-1', host_id: 'host-1',
          client_run_token: 'tok', status: 'FAILED', health_status: 'UNHEALTHY', os_pid: null,
          process_started_at: null, os_group_id: null, started_at: null, finished_at: null,
          failure_reason: 'LISTENING_PORT_MISMATCH', configured_port: 8000, target_port: 8000,
          observed_port: 9123, is_temporary_port: false, port_lease: null,
        }))
      }
      if (url.endsWith('/services/svc-1/confirm') && init?.method === 'POST') {
        const body = JSON.parse(String(init.body))
        calls.push({ url, body })
        return Response.json({ id: 'svc-1', version_no: 3, launch_profile_json: body.launch_profile_json })
      }
      if (url.endsWith('/services/svc-1/start') && init?.method === 'POST') {
        const body = JSON.parse(String(init.body))
        calls.push({ url, body })
        return Response.json({ id: 'rt-new', status: 'STARTING' })
      }
      return Response.json({})
    }))

    const wrapper = mount(LocalDevWorkspacePanel, {
      props: { projectId: 'proj-ws' },
      global: { plugins: [createPinia(), ElementPlus], stubs: { ElDialog: overlay, ElDrawer: overlay, ProjectContextDrawer: { template: '<div />' } } },
    })
    wrappers.push(wrapper)
    await flushPromises()

    const btn = wrapper.get('[data-testid="use-observed-port-btn"]')
    expect(btn.text()).toContain(':9123')
    await btn.trigger('click')
    await flushPromises()

    const confirmCall = calls.find(c => c.url.endsWith('/confirm'))
    const startCall = calls.find(c => c.url.endsWith('/start'))
    expect((confirmCall?.body?.launch_profile_json as { port?: number })?.port).toBe(9123)
    expect(startCall?.body?.bind_address).toBe('0.0.0.0')
  })

  it('retries an empty exit log probe once to catch late-flushed logs and stops after 1 retry', async () => {
    vi.useFakeTimers()
    let logCalls = 0
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.endsWith('/workspace')) {
        return Response.json(workspaceWithService({}, {
          id: 'rt-exit', workspace_id: 'ws-1', version_no: 1, service_id: 'svc-1', host_id: 'host-1',
          client_run_token: 'tok', status: 'EXITED', health_status: 'UNHEALTHY', os_pid: null,
          process_started_at: null, os_group_id: null, started_at: null, finished_at: null,
          failure_reason: 'PROCESS_EXITED_NONZERO', port_lease: null,
        }))
      }
      if (url.includes('/runtimes/rt-exit/logs')) {
        logCalls += 1
        if (logCalls === 1) {
          return Response.json({ runtime_id: 'rt-exit', status: 'EXITED', lines: [], next_cursor: 0, total_retained_lines: 0, max_lines: 500, dropped_lines: 0, truncated: false })
        }
        return Response.json({
          runtime_id: 'rt-exit',
          status: 'EXITED',
          lines: [{ seq: 1, ts: '2026-12-28T00:00:00Z', stream: 'stderr', text: "ModuleNotFoundError: No module named 'fastapi'" }],
          next_cursor: 1, total_retained_lines: 1, max_lines: 500, dropped_lines: 0, truncated: false,
        })
      }
      return Response.json({})
    }))

    const wrapper = mount(LocalDevWorkspacePanel, {
      props: { projectId: 'proj-ws' },
      global: { plugins: [createPinia(), ElementPlus], stubs: { ElDialog: overlay, ElDrawer: overlay, ProjectContextDrawer: { template: '<div />' } } },
    })
    wrappers.push(wrapper)
    await flushPromises()
    expect(logCalls).toBe(1)
    expect(wrapper.find('[data-testid="exit-quick-fix-box"]').exists()).toBe(false)

    vi.advanceTimersByTime(1300)
    await flushPromises()
    expect(logCalls).toBe(2)
    expect(wrapper.find('[data-testid="exit-quick-fix-box"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="quick-fix-venv-btn"]').exists()).toBe(true)
  })

  it('aborts restartOne cleanly on stop-wait timeout without firing /restart and refreshes state in startAll finally', async () => {
    vi.useFakeTimers()
    let restartFired = false
    let workspaceLoads = 0

    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/workspace')) {
        workspaceLoads += 1
        return Response.json(workspaceWithService({}, {
          id: 'rt-live', workspace_id: 'ws-1', version_no: 1, service_id: 'svc-1', host_id: 'host-1',
          client_run_token: 'tok', status: 'RUNNING', health_status: 'HEALTHY', os_pid: 999,
          process_started_at: null, os_group_id: null, started_at: null, finished_at: null,
          failure_reason: null, port_lease: { id: 'lease-1', bind_address: '0.0.0.0', port: 8000, protocol: 'tcp', leased_until: '2099-01-01T00:00:00Z' },
        }))
      }
      if (url.endsWith('/runtimes/rt-live/stop') && init?.method === 'POST') {
        return Response.json({ id: 'rt-live', status: 'STOPPING' })
      }
      if (url.endsWith('/runtimes/rt-live') && !init?.method) {
        return Response.json({ id: 'rt-live', status: 'STOPPING' })
      }
      if (url.endsWith('/restart')) {
        restartFired = true
        return Response.json({ error: { code: 'RUNTIME_ACTIVE', message: 'active' } }, { status: 409 })
      }
      return Response.json({})
    }))

    const wrapper = mount(LocalDevWorkspacePanel, {
      props: { projectId: 'proj-ws' },
      global: { plugins: [createPinia(), ElementPlus], stubs: { ElDialog: overlay, ElDrawer: overlay, ProjectContextDrawer: { template: '<div />' } } },
    })
    wrappers.push(wrapper)
    await flushPromises()

    const vm = wrapper.vm as unknown as {
      allItems: Array<{ item: unknown }>
      restartOne: (item: unknown) => Promise<void>
    }
    const restartPromise = vm.restartOne(vm.allItems[0].item)
    await vi.advanceTimersByTimeAsync(16_000)
    await restartPromise
    await flushPromises()

    expect(restartFired).toBe(false)
    expect(wrapper.text()).toContain('RESTART_STOP_TIMEOUT')

    // Now test startAll refreshing workspace in finally even when 2nd service fails
    vi.useRealTimers()
    wrapper.unmount()
    workspaceLoads = 0
    let startCount = 0
    const twoServicesWs = workspaceWithService()
    twoServicesWs.bindings[0].services.push({
      service: {
        ...twoServicesWs.bindings[0].services[0].service,
        id: 'svc-2',
        name: 'worker',
      },
      latest_runtime: null,
    })

    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/workspace')) {
        workspaceLoads += 1
        return Response.json(twoServicesWs)
      }
      if (url.endsWith('/start') && init?.method === 'POST') {
        startCount += 1
        if (startCount === 2) {
          return Response.json({ error: { code: 'PORT_IN_USE_EXTERNAL', message: 'busy' } }, { status: 409 })
        }
        return Response.json({ id: 'rt-1', status: 'STARTING' })
      }
      return Response.json({})
    }))

    const wrapper2 = mount(LocalDevWorkspacePanel, {
      props: { projectId: 'proj-ws' },
      global: { plugins: [createPinia(), ElementPlus], stubs: { ElDialog: overlay, ElDrawer: overlay, ProjectContextDrawer: { template: '<div />' } } },
    })
    wrappers.push(wrapper2)
    await flushPromises()
    const beforeLoads = workspaceLoads
    const vm2 = wrapper2.vm as unknown as { startAll: () => Promise<void> }
    await vm2.startAll()
    await flushPromises()
    expect(startCount).toBe(2)
    expect(workspaceLoads).toBeGreaterThan(beforeLoads)
  })
})

describe('P1-10 ProjectContextDrawer IO_CONTRACT template/validation, edit PATCH, and delete confirmation', () => {
  it('prefills IO_CONTRACT JSON template, validates JSON client-side, patches edits, and confirms deletion', async () => {
    const requests: Array<{ method: string; url: string; body?: unknown }> = []
    const sampleNotes = [
      {
        id: 'note-1',
        created_at: '2026-12-28T00:00:00Z',
        workspace_id: 'ws-1',
        project_id: 'proj-ctx',
        version_no: 2,
        kind: 'RULE',
        title: 'Latency Budget',
        body_json: { summary: 'Keep p95 under 2s' },
        source_refs_json: [],
        sensitivity_level: 'INTERNAL',
        allow_external_llm: false,
        content_sha256: 'b'.repeat(64),
        review_status: 'APPROVED',
      },
    ]

    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      const method = init?.method ?? 'GET'
      const body = init?.body ? JSON.parse(String(init.body)) : undefined
      requests.push({ method, url, body })
      if (url.endsWith('/context')) {
        return Response.json({
          schema_version: 1,
          consumer_role: 'local_dev_workspace',
          provenance: { generated_at: '2026-12-28T00:00:00Z', digest_sha256: 'c'.repeat(64) },
          effective_egress: { external_llm_allowed: false, reason: 'NO_EGRESS_AUTHORIZATION' },
          projection: {
            identity: { project_id: 'proj-ctx', slug: 'proj-ctx', name: 'Ctx', status: 'ACTIVE', source_kind: 'LOCAL_ONLY', provider: null, repository_url: null, default_branch: null, has_git_credential: false },
            local_workspace_summary: { overall_status: 'STOPPED', total_services: 0, confirmed_services: 0, running_services: 0, healthy_services: 0, unhealthy_services: 0, unknown_services: 0, active_endpoints: [] },
            local_bindings: [],
          },
        })
      }
      if (url.endsWith('/context-notes') && method === 'GET') {
        return Response.json(sampleNotes)
      }
      if (url.endsWith('/context-notes/note-1') && method === 'PATCH') {
        return Response.json({ ...sampleNotes[0], version_no: 3, title: body.title, body_json: body.body_json, review_status: 'DRAFT' })
      }
      if (url.endsWith('/context-notes/note-1') && method === 'DELETE') {
        return new Response(null, { status: 204 })
      }
      return Response.json({})
    }))

    const wrapper = mount(ProjectContextDrawer, {
      props: { modelValue: true, projectId: 'proj-ctx' },
      global: { plugins: [createPinia(), ElementPlus], stubs: { ElDialog: overlay } },
    })
    wrappers.push(wrapper)
    await flushPromises()

    // 1. Create form -> select IO_CONTRACT -> auto-fills valid template
    await wrapper.get('[data-testid="new-context-note-btn"]').trigger('click')
    await flushPromises()
    const vm = wrapper.vm as unknown as {
      noteForm: { kind: string; title: string; summary: string }
      onNoteKindChange: (kind: string) => void
      saveNote: () => Promise<void>
    }
    vm.noteForm.kind = 'IO_CONTRACT'
    vm.onNoteKindChange('IO_CONTRACT')
    await nextTick()
    expect(JSON.parse(vm.noteForm.summary)).toMatchObject({
      endpoint_path: '/invoke',
      question_path: 'question',
      answer_path: 'answer',
    })

    // Invalid JSON -> friendly INVALID_JSON validation error, no POST sent
    vm.noteForm.title = 'Broken Contract'
    vm.noteForm.summary = 'not valid json'
    await nextTick()
    expect(wrapper.find('[data-testid="io-contract-validation-error"]').exists()).toBe(true)
    await vm.saveNote()
    await flushPromises()
    expect(requests.some(r => r.method === 'POST' && r.url.endsWith('/context-notes'))).toBe(false)
    expect(wrapper.text()).toContain('INVALID_JSON')

    // 2. Edit existing note -> calls PATCH /context-notes/note-1 with version_no
    await wrapper.get('[data-testid="edit-context-note-btn-note-1"]').trigger('click')
    await flushPromises()
    vm.noteForm.title = 'Updated Latency Budget'
    vm.noteForm.summary = 'Keep p95 under 1.5s'
    await wrapper.get('[data-testid="save-context-note-btn"]').trigger('click')
    await flushPromises()

    const patchReq = requests.find(r => r.method === 'PATCH' && r.url.endsWith('/context-notes/note-1'))
    expect(patchReq).toBeDefined()
    expect(patchReq?.body).toMatchObject({
      version_no: 2,
      title: 'Updated Latency Budget',
      body_json: { summary: 'Keep p95 under 1.5s' },
    })

    // 3. Delete note -> requires confirmation dialog before firing DELETE
    await wrapper.get('[data-testid="delete-context-note-btn-note-1"]').trigger('click')
    await flushPromises()
    expect(requests.some(r => r.method === 'DELETE')).toBe(false)
    expect(wrapper.find('[data-testid="delete-context-note-dialog"]').exists()).toBe(true)

    await wrapper.get('[data-testid="confirm-delete-context-note-btn"]').trigger('click')
    await flushPromises()
    expect(requests.some(r => r.method === 'DELETE' && r.url.endsWith('/context-notes/note-1'))).toBe(true)
  })
})

describe('P1-12 projectContext cache races, errorFormat catalog & Pydantic errors, Status tones, and i18n zero-duplicate audit', () => {
  it('merges rememberProject during inflight loadProjects and isolates per-caller AbortSignal', async () => {
    const pinia = createPinia()
    const store = useProjectContext(pinia)

    let resolveAll!: (rows: Project[]) => void
    const allPromise = new Promise<Project[]>(resolve => { resolveAll = resolve })
    const fakeApi = {
      all: vi.fn((_path: string, signal?: AbortSignal) => {
        // Shared request must NOT receive a caller's AbortSignal
        expect(signal).toBeUndefined()
        return allPromise
      }),
    } as never

    const quickJumpAbort = new AbortController()
    const callerA = store.loadProjects(fakeApi, { signal: quickJumpAbort.signal })
    const callerB = store.loadProjects(fakeApi)

    // Caller A (QuickJump) aborts on Esc -> Caller A rejects, Caller B stays healthy
    quickJumpAbort.abort()
    await expect(callerA).rejects.toThrow()

    // Concurrent ProjectDetail remembers a fresher version of p1 while /projects is still in flight
    store.rememberProject({ id: 'p1', slug: 'p1', name: 'P1 Fresh', provider: null, repository_url: null, default_branch: null, credential_id: null, version_no: 3, status: 'ACTIVE' })

    // Now /projects resolves with full list (including stale p1 v1, plus p2 and p3)
    resolveAll([
      { id: 'p1', slug: 'p1', name: 'P1 Stale', provider: null, repository_url: null, default_branch: null, credential_id: null, version_no: 1, status: 'ACTIVE' },
      { id: 'p2', slug: 'p2', name: 'P2', provider: null, repository_url: null, default_branch: null, credential_id: null, version_no: 1, status: 'ACTIVE' },
      { id: 'p3', slug: 'p3', name: 'P3', provider: null, repository_url: null, default_branch: null, credential_id: null, version_no: 1, status: 'ACTIVE' },
    ])

    const listB = await callerB
    expect(store.loaded).toBe(true)
    expect(listB.map(p => p.id)).toEqual(['p1', 'p2', 'p3'])
    expect(listB.find(p => p.id === 'p1')?.name).toBe('P1 Fresh')
    expect(listB.find(p => p.id === 'p1')?.version_no).toBe(3)
  })

  it('formats updated INVALID_ADDRESS, new error catalog entries, and structured Pydantic details.errors', () => {
    locale.value = 'en-US'
    const invalidAddrEn = formatErrorCode('INVALID_ADDRESS')
    expect(invalidAddrEn?.title).toContain('0.0.0.0')
    expect(invalidAddrEn?.title).toContain('Tailscale')
    expect(invalidAddrEn?.title.toLowerCase()).not.toContain('must bind to a loopback')

    locale.value = 'zh-CN'
    const invalidAddrZh = formatErrorCode('INVALID_ADDRESS')
    expect(invalidAddrZh?.title).toContain('0.0.0.0')
    expect(invalidAddrZh?.title).toContain('Tailscale')
    expect(invalidAddrZh?.title).not.toContain('仅允许绑定本机回环')

    for (const code of ['PAYLOAD_TOO_LARGE', 'BIND_FAILED', 'PERSISTENCE_FAILED', 'COMMAND_FAILED']) {
      const zh = formatErrorCode(code)
      expect(zh?.title).toBeTruthy()
      expect(zh?.title).not.toBe(code)
    }

    const pydanticErr = new ApiError(
      422,
      'VALIDATION_ERROR',
      "Invalid request: slug — String should match pattern '^[a-z0-9_-]+$'",
      'corr-422',
      {
        errors: [
          { field: 'slug', loc: ['body', 'slug'], message: "String should match pattern '^[a-z0-9_-]+$'", type: 'string_pattern_mismatch' },
          { field: 'profiles.0.endpoint', loc: ['body', 'profiles', 0, 'endpoint'], message: 'Field required', type: 'missing' },
        ],
      },
    )
    const formattedZh = formatApiError(pydanticErr)
    expect(formattedZh?.title).toBe('参数校验未通过')
    expect(formattedZh?.detail).toContain('slug')
    expect(formattedZh?.detail).toContain('profiles.0.endpoint')
    expect(formattedZh?.detail).not.toContain('Invalid request:')

    locale.value = 'en-US'
    const formattedEn = formatApiError(pydanticErr)
    expect(formattedEn?.title).toBe('Validation failed')
    expect(formattedEn?.detail).toContain('slug: String should match pattern')
    expect(formattedEn?.detail).toContain('profiles.0.endpoint: Field required')
  })

  it('assigns semantic tones in Status.vue for verification, approval, and decommissioning states', () => {
    const cases: Array<[string, string]> = [
      ['VERIFIED_PASS', 'good'],
      ['APPROVED', 'good'],
      ['VERIFIED_BLOCKED', 'bad'],
      ['REJECTED', 'bad'],
      ['VERIFYING', 'pending'],
      ['DECOMMISSIONING', 'pending'],
      ['DECOMMISSIONED', 'neutral'],
    ]
    for (const [value, expectedTone] of cases) {
      const wrapper = mount(Status, { props: { value } })
      expect(wrapper.get('.status').classes()).toContain(expectedTone)
      wrapper.unmount()
    }
  })

  it('has ZERO duplicate keys in i18n.ts (chinese and english) and includes all required Chinese translations', () => {
    const __dirname = path.dirname(fileURLToPath(import.meta.url))
    const i18nPath = path.resolve(__dirname, '../i18n.ts')
    const src = fs.readFileSync(i18nPath, 'utf8')
    const sf = ts.createSourceFile('i18n.ts', src, ts.ScriptTarget.Latest, true)

    const chineseSeen = new Set<string>()
    const chineseDuplicates: string[] = []
    const englishSeen = new Set<string>()
    const englishDuplicates: string[] = []

    const visit = (node: ts.Node) => {
      if (ts.isVariableDeclaration(node) && node.name.getText(sf) === 'chinese' && node.initializer) {
        const findTpl = (n: ts.Node) => {
          if (ts.isNoSubstitutionTemplateLiteral(n)) {
            for (const row of n.text.trim().split('\n')) {
              const idx = row.indexOf('|')
              if (idx < 0) continue
              const k = row.slice(0, idx)
              if (chineseSeen.has(k)) chineseDuplicates.push(k)
              else chineseSeen.add(k)
            }
          }
          ts.forEachChild(n, findTpl)
        }
        findTpl(node.initializer)
      }
      if (
        ts.isCallExpression(node)
        && node.expression.getText(sf) === 'Object.assign'
        && node.arguments.length >= 2
        && node.arguments[0].getText(sf) === 'chinese'
      ) {
        for (let i = 1; i < node.arguments.length; i++) {
          const arg = node.arguments[i]
          if (!ts.isObjectLiteralExpression(arg)) continue
          for (const prop of arg.properties) {
            if (!ts.isPropertyAssignment(prop)) continue
            const k = ts.isStringLiteral(prop.name) ? prop.name.text : prop.name.getText(sf)
            if (chineseSeen.has(k)) chineseDuplicates.push(k)
            else chineseSeen.add(k)
          }
        }
      }
      if (
        ts.isVariableDeclaration(node)
        && node.name.getText(sf) === 'english'
        && node.initializer
        && ts.isObjectLiteralExpression(node.initializer)
      ) {
        for (const prop of node.initializer.properties) {
          if (!ts.isPropertyAssignment(prop)) continue
          const k = ts.isStringLiteral(prop.name) ? prop.name.text : prop.name.getText(sf)
          if (englishSeen.has(k)) englishDuplicates.push(k)
          else englishSeen.add(k)
        }
      }
      ts.forEachChild(node, visit)
    }
    visit(sf)

    expect(chineseDuplicates).toEqual([])
    expect(englishDuplicates).toEqual([])

    locale.value = 'zh-CN'
    // Verify fixed collision canonical meanings
    expect(t('artifacts')).toBe('制品存储')
    expect(t('ACTIVE')).toBe('活跃')
    expect(t('Source')).toBe('来源')

    // Verify all required Batch 3 Chinese keys resolve to Chinese
    const requiredKeys = [
      'APPROVED', 'REJECTED', 'Reject', 'Available', 'Delta', 'Target', 'Trial',
      'Host offline', 'REMEDIATION', 'DECOMMISSIONING', 'DECOMMISSIONED',
      'VERIFIED', 'APPLIED', 'SUPERSEDED', 'Published', 'Gate Human Reviews',
      'Test Model Connection', 'Edit Knowledge Source', 'Confirm Delete',
    ]
    for (const key of requiredKeys) {
      expect(t(key), `Missing ZH translation for "${key}"`).not.toBe(key)
    }
  })
})
