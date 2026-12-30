import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import LocalDiscoveryDialog from '../components/LocalDiscoveryDialog.vue'
import ProjectDeleteDialog from '../components/ProjectDeleteDialog.vue'
import Sidebar from '../components/Sidebar.vue'
import { locale } from '../i18n'
import Dashboard from '../pages/Dashboard.vue'
import Projects from '../pages/Projects.vue'
import WorkspaceRuns from '../pages/WorkspaceRuns.vue'
import { useProjectContext } from '../projectContext'
import { useSession } from '../session'

const overlay = { props: ['modelValue', 'title'], template: '<div v-if="modelValue"><slot /><slot name="footer" /></div>' }

function makeRouter(initialPath = '/projects') {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/', component: { template: '<div />' } },
      { path: '/projects', component: Projects, props: { viewMode: 'active' } },
      { path: '/archived-projects', component: Projects, props: { viewMode: 'archived' } },
      { path: '/projects/:id', component: { template: '<div />' } },
      { path: '/projects/:id/runs', component: { template: '<div />' } },
      { path: '/projects/:id/pipeline', component: { template: '<div />' } },
      { path: '/runs', component: WorkspaceRuns },
      { path: '/datasets', component: { template: '<div />' } },
      { path: '/settings', component: { template: '<div />' } },
    ],
  })
  void router.push(initialPath)
  return router
}

describe('v1.5 closure — archived isolation, permanent deletion, WorkspaceRuns CI/CD, and discovery UX', () => {
  const wrappers: VueWrapper[] = []

  beforeEach(() => {
    locale.value = 'zh-CN'
    localStorage.clear()
    sessionStorage.clear()
  })

  afterEach(() => {
    while (wrappers.length) wrappers.pop()?.unmount()
    vi.unstubAllGlobals()
  })

  it('strictly excludes archived projects from Sidebar and clears selection when all projects are archived', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    const session = useSession(pinia)
    session.start('tok', 'ws-1', '2099-01-01T00:00:00Z')
    const ctx = useProjectContext(pinia)
    ctx.rememberProjects([
      {
        id: 'p-arch', slug: 'arch', name: 'Archived Only', status: 'ARCHIVED',
        provider: null, repository_url: null, default_branch: null, credential_id: null,
        version_no: 2, source_kind: 'LOCAL_ONLY',
      },
    ])

    const router = makeRouter('/archived-projects')
    await router.isReady()
    const wrapper = mount(Sidebar, {
      global: { plugins: [pinia, router, ElementPlus] },
    })
    wrappers.push(wrapper)
    await flushPromises()

    expect(ctx.resolvedId).toBe('')
    expect(wrapper.text()).toContain('已归档项目')
    expect(wrapper.text()).toContain('全局流水线运行（CI/CD）')
    expect(wrapper.text()).toContain('新建或发现项目')
    expect(wrapper.text()).not.toContain('Archived Only')

    // Trying to setActive on an archived project must be ignored
    ctx.setActive('p-arch')
    expect(ctx.resolvedId).toBe('')
  })

  it('includes LOCAL_ONLY snapshot projects in WorkspaceRuns (CI/CD) and keeps archived Git history labeled', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    useSession(pinia).start('tok', 'ws-1', '2099-01-01T00:00:00Z')
    const router = makeRouter('/runs')
    await router.isReady()

    // Case 1: Active LOCAL_ONLY snapshot project is now included in WorkspaceRuns & fetches its snapshot runs
    const fetcher1 = vi.fn(async (url: string) => {
      if (url.includes('/p-local/runs')) {
        return Response.json({
          items: [{
            id: 'run-snap-1', project_id: 'p-local', status: 'SUCCEEDED', blueprint_id: 'bp-1',
            version_no: 1, branch: 'local-snapshot', commit_sha: 'abcdef1234567890'.repeat(4),
            source_snapshot_id: 'snap-1', source_kind: 'SNAPSHOT', trigger_type: 'MANUAL',
            created_at: '2026-12-27T10:00:00Z', started_at: null, finished_at: null, cancel_requested_at: null,
          }],
          total: 1, page: 1, page_size: 20,
        })
      }
      if (url.includes('/projects')) {
        return Response.json({
          items: [{
            id: 'p-local', slug: 'local-app', name: 'Local App', status: 'ACTIVE',
            provider: null, repository_url: null, default_branch: null, credential_id: null,
            version_no: 1, source_kind: 'LOCAL_ONLY',
          }],
          total: 1, page: 1, page_size: 100,
        })
      }
      return Response.json({ items: [], total: 0, page: 1, page_size: 20 })
    })
    vi.stubGlobal('fetch', fetcher1)

    const w1 = mount(WorkspaceRuns, { global: { plugins: [pinia, router, ElementPlus] } })
    wrappers.push(w1)
    await flushPromises()
    expect(w1.text()).toContain('全局流水线运行（CI/CD）')
    expect(fetcher1).toHaveBeenCalledWith(expect.stringContaining('/p-local/runs'), expect.anything())
    expect(w1.get('[data-testid="run-snapshot-badge"]').text()).toContain('快照 · abcdef123456')

    // Case 2: Archived Git project still shows historical runs with 已归档 badge
    const pinia2 = createPinia()
    setActivePinia(pinia2)
    useSession(pinia2).start('tok', 'ws-1', '2099-01-01T00:00:00Z')
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.includes('/projects?')) {
        return Response.json({
          items: [{
            id: 'p-git-arch', slug: 'git-arch', name: 'Old CI App', status: 'ARCHIVED',
            provider: 'github', repository_url: 'https://github.com/org/old', default_branch: 'main',
            credential_id: null, version_no: 2, source_kind: 'GIT_BOUND',
          }],
          total: 1, page: 1, page_size: 100,
        })
      }
      if (url.includes('/p-git-arch/runs')) {
        return Response.json({
          items: [{
            id: 'run-hist-1', project_id: 'p-git-arch', status: 'SUCCEEDED', blueprint_id: 'bp-1',
            version_no: 1, branch: 'main', commit_sha: 'abcdef123456', trigger_type: 'MANUAL',
            created_at: '2026-12-10T10:00:00Z', started_at: null, finished_at: null, cancel_requested_at: null,
          }],
          total: 1, page: 1, page_size: 20,
        })
      }
      return Response.json({ items: [], total: 0, page: 1, page_size: 20 })
    }))

    const w2 = mount(WorkspaceRuns, { global: { plugins: [pinia2, router, ElementPlus] } })
    wrappers.push(w2)
    await flushPromises()
    expect(w2.text()).toContain('Old CI App')
    expect(w2.text()).toContain('已归档')
  })

  it('enforces exact project name strong confirmation in ProjectDeleteDialog when business history exists', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    useSession(pinia).start('tok', 'ws-1', '2099-01-01T00:00:00Z')

    const deleteCalls: unknown[] = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/deletion-preview')) {
        return Response.json({
          project_id: 'p1', project_name: 'Core Agent', project_slug: 'core-agent',
          project_status: 'ARCHIVED', version_no: 3, can_delete: true,
          has_business_history: true, confirmation_mode: 'PROJECT_NAME',
          impact_digest: 'a'.repeat(64),
          counts: { pipeline_runs: 4, eval_datasets: 1 },
          preserved_shared_resources: ['credentials', 'host_source_files'],
          blockers: [], warnings: [],
        })
      }
      if (init?.method === 'DELETE') {
        deleteCalls.push(JSON.parse(String(init.body)))
        return Response.json({
          deleted: true, project_id: 'p1', project_slug: 'core-agent', project_name: 'Core Agent',
          has_business_history: true, deleted_counts: { projects: 1 },
          artifact_cleanup: { cleaned: 0, shared_preserved: 0, already_missing: 0, failed: 0, deferred: 0 },
        })
      }
      return Response.json({})
    }))

    const wrapper = mount(ProjectDeleteDialog, {
      props: {
        modelValue: true,
        project: {
          id: 'p1', slug: 'core-agent', name: 'Core Agent', status: 'ARCHIVED',
          provider: 'github', repository_url: 'https://github.com/org/core', default_branch: 'main',
          credential_id: null, version_no: 3,
        },
      },
      global: { plugins: [pinia, ElementPlus], stubs: { ElDialog: overlay } },
    })
    wrappers.push(wrapper)
    await flushPromises()

    const confirmBtn = wrapper.get('[data-testid="confirm-delete-project-btn"]')
    expect(confirmBtn.attributes('disabled')).toBeDefined()

    const nameInput = wrapper.get('input[data-testid="confirm-delete-project-name"]')
    await nameInput.setValue('Core Agent')
    await flushPromises()
    expect(confirmBtn.attributes('disabled')).toBeUndefined()

    await confirmBtn.trigger('click')
    await flushPromises()
    expect(deleteCalls).toHaveLength(1)
    expect(deleteCalls[0]).toMatchObject({
      version_no: 3, confirmed: true, confirm_project_name: 'Core Agent', impact_digest: 'a'.repeat(64),
    })
  })

  it('shows container guidance, conflict badges, and zero-service confirmation in LocalDiscoveryDialog', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    useSession(pinia).start('tok', 'ws-1', '2099-01-01T00:00:00Z')
    const router = makeRouter('/projects')
    await router.isReady()

    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/local-workspace/hosts')) {
        return Response.json([{ id: 'h1', name: 'win-dev', status: 'ONLINE', os_family: 'WINDOWS', version_no: 1 }])
      }
      if (url.endsWith('/hosts/h1/roots')) {
        return Response.json([{ id: 'r1', host_id: 'h1', opaque_root_key: 'course', display_label: 'Course', revoked_at: null, version_no: 1 }])
      }
      if (url.endsWith('/roots/r1/discover')) {
        const body = JSON.parse(String(init?.body))
        if (body.mode === 'browse') {
          return Response.json({
            id: 'cmd-b1', status: 'SUCCEEDED',
            result_json: {
              mode: 'browse', relative_path: '.', truncated: false,
              is_authorized_root: true, directory_role: 'CONTAINER', classification: 'CONTAINER',
              signals: ['AUTHORIZED_ROOT', 'MULTI_PROJECT_CONTAINER'], recommended_selected: false, has_children: true,
              current_markers: { has_git: false, has_package_json: false, has_pyproject: false, has_compose: false, has_venv: false },
              entries: [
                {
                  name: 'week4', relative_path: 'week4', has_git: false, has_package_json: false,
                  has_pyproject: false, has_compose: false, has_venv: false, is_excluded: false,
                  has_children: true, directory_role: 'CONTAINER', classification: 'CONTAINER',
                },
                {
                  name: 'notes_only', relative_path: 'notes_only', has_git: true, has_package_json: false,
                  has_pyproject: false, has_compose: false, has_venv: false, is_excluded: false,
                  has_children: true, directory_role: 'PROJECT_ROOT', classification: 'APP_PROJECT',
                },
                {
                  name: 'archived_app', relative_path: 'archived_app', has_git: true, has_package_json: true,
                  has_pyproject: false, has_compose: false, has_venv: false, is_excluded: false,
                  has_children: true, directory_role: 'PROJECT_ROOT', classification: 'APP_PROJECT',
                },
              ],
            },
          })
        }
        if (body.mode === 'inspect') {
          return Response.json({
            id: 'cmd-i1', status: 'SUCCEEDED',
            result_json: {
              mode: 'inspect',
              project: {
                relative_path: 'notes_only', suggested_name: 'notes_only', discovery_digest: '1'.repeat(64),
                directory_role: 'PROJECT_ROOT', classification: 'LIBRARY_OR_CLI',
                signals: ['GIT_BOUNDARY', 'NO_RUNNABLE_SERVICE'], recommended_selected: false, has_children: true,
                has_git: true, has_compose: false, has_env_file: false, has_env_example: false,
                languages: [], frameworks: [], package_managers: [], python_envs_detected: [],
                external_dependencies: [], service_relations: [], services: [], evidence_paths: [],
              },
            },
          })
        }
      }
      if (url.endsWith('/roots/r1/check-conflicts')) {
        return Response.json({
          statuses: {
            '.': { relative_path: '.', status: 'CONTAINS_BOUND_CHILD', conflicts: [{ binding_id: 'b1', project_id: 'p-arch', project_name: 'Archived App', project_status: 'ARCHIVED', authorized_root_id: 'r1', relative_path: 'archived_app', relation: 'CONTAINS_BOUND_CHILD' }] },
            week4: { relative_path: 'week4', status: 'UNBOUND', conflicts: [] },
            notes_only: { relative_path: 'notes_only', status: 'UNBOUND', conflicts: [] },
            archived_app: { relative_path: 'archived_app', status: 'BOUND_ARCHIVED', conflicts: [{ binding_id: 'b1', project_id: 'p-arch', project_name: 'Archived App', project_status: 'ARCHIVED', authorized_root_id: 'r1', relative_path: 'archived_app', relation: 'EXACT' }] },
          },
        })
      }
      return Response.json({})
    }))

    const wrapper = mount(LocalDiscoveryDialog, {
      props: { modelValue: true, existingProjects: [] },
      global: { plugins: [pinia, router, ElementPlus], stubs: { ElDialog: overlay } },
    })
    wrappers.push(wrapper)
    await flushPromises()

    // Browse shows CONTAINER tag + Scan This Folder for week4, and Restore Project for archived_app
    expect(wrapper.text()).toContain('多项目容器目录')
    expect(wrapper.text()).toContain('扫描此目录')
    expect(wrapper.text()).toContain('已归档（可恢复）')
    expect(wrapper.text()).toContain('恢复项目')

    // Inspect notes_only (0 services): does NOT override to APP_PROJECT, shows zero-service guidance and unchecked by default
    const useBtn = wrapper.findAll('button').find(b => b.text().includes('接入此文件夹'))
    expect(useBtn).toBeDefined()
    await useBtn!.trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="zero-services-guidance"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('纯库 / CLI')
    expect(wrapper.text()).not.toContain('注册项目与服务')

    // Checking explicit zero-service confirmation enables registration
    await wrapper.get('[data-testid="confirm-zero-services"] input').setValue(true)
    await flushPromises()
    expect(wrapper.text()).toContain('注册项目与服务')
  })

  it('keeps scoped Scan This Folder inline inside Pick a Project Folder tab without switching to Batch tab', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    useSession(pinia).start('tok', 'ws-1', '2099-01-01T00:00:00Z')
    const router = makeRouter('/projects')
    await router.isReady()

    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/local-workspace/hosts')) {
        return Response.json([{ id: 'h1', name: 'win-dev', status: 'ONLINE', os_family: 'WINDOWS', version_no: 1 }])
      }
      if (url.endsWith('/hosts/h1/roots')) {
        return Response.json([{ id: 'r1', host_id: 'h1', opaque_root_key: 'course', display_label: 'Course', revoked_at: null, version_no: 1 }])
      }
      if (url.endsWith('/roots/r1/discover')) {
        const body = JSON.parse(String(init?.body))
        if (body.mode === 'browse') {
          return Response.json({
            id: 'cmd-b1', status: 'SUCCEEDED',
            result_json: {
              mode: 'browse', relative_path: '.', truncated: false,
              is_authorized_root: true, directory_role: 'CONTAINER', classification: 'CONTAINER',
              signals: ['AUTHORIZED_ROOT'], recommended_selected: false, has_children: true,
              current_markers: { has_git: false, has_package_json: false, has_pyproject: false, has_compose: false, has_venv: false },
              entries: [
                {
                  name: 'week4', relative_path: 'week4', has_git: false, has_package_json: false,
                  has_pyproject: false, has_compose: false, has_venv: false, is_excluded: false,
                  has_children: true, directory_role: 'CONTAINER', classification: 'CONTAINER',
                },
              ],
            },
          })
        }
        if (body.mode === 'projects' && body.relative_path === 'week4') {
          return Response.json({
            id: 'cmd-s1', status: 'SUCCEEDED',
            result_json: {
              mode: 'projects', truncated: false,
              projects: [
                {
                  relative_path: 'week4/demo_app', suggested_name: 'demo_app', discovery_digest: '2'.repeat(64),
                  directory_role: 'PROJECT_ROOT', classification: 'APP_PROJECT',
                  signals: ['PACKAGE_JSON'], recommended_selected: true, has_children: true,
                  has_git: true, has_compose: false, has_env_file: false, has_env_example: false,
                  languages: ['TypeScript'], frameworks: ['Vue'], package_managers: ['npm'],
                  python_envs_detected: [], external_dependencies: [], service_relations: [],
                  services: [{
                    name: 'web', service_kind: 'FRONTEND', relative_root: '.',
                    launch_profile_json: { executable: 'npm', args: ['run', 'dev'], port: 5173, shell: false },
                    health_probe_json: { kind: 'TCP', interval_seconds: 5, timeout_seconds: 2 },
                  }],
                  evidence_paths: ['package.json'],
                },
              ],
            },
          })
        }
      }
      if (url.endsWith('/roots/r1/check-conflicts')) {
        return Response.json({
          statuses: {
            '.': { relative_path: '.', status: 'UNBOUND', conflicts: [] },
            week4: { relative_path: 'week4', status: 'UNBOUND', conflicts: [] },
            'week4/demo_app': { relative_path: 'week4/demo_app', status: 'UNBOUND', conflicts: [] },
          },
        })
      }
      return Response.json({})
    }))

    const wrapper = mount(LocalDiscoveryDialog, {
      props: { modelValue: true, existingProjects: [] },
      global: { plugins: [pinia, router, ElementPlus], stubs: { ElDialog: overlay } },
    })
    wrappers.push(wrapper)
    await flushPromises()

    // Click "扫描此目录" on week4 row
    const rowScanBtn = wrapper.find('[data-testid="browse-folder-list"]').findAll('button').find(b => b.text().includes('扫描此目录'))
    expect(rowScanBtn).toBeDefined()
    await rowScanBtn!.trigger('click')
    await flushPromises()

    // Must remain on Pick a Project Folder tab and show scoped results inline
    expect(wrapper.get('[data-testid="tab-browse"]').attributes('aria-selected')).toBe('true')
    expect(wrapper.get('[data-testid="tab-batch"]').attributes('aria-selected')).toBe('false')
    expect(localStorage.getItem('aof.discoveryMode')).not.toBe('batch')
    expect(wrapper.find('[data-testid="browse-scoped-scan-bar"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="browse-scoped-results"]').text()).toContain('demo_app')

    // Select & Preview opens browse-selected-card inline and Back returns to scan results
    const pickBtn = wrapper.find('[data-testid="browse-scoped-results"]').findAll('button').find(b => b.text().includes('选择并预览'))
    expect(pickBtn).toBeDefined()
    await pickBtn!.trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="browse-selected-card"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('返回扫描结果')
  })

  it('places New Project and Discover Local Projects side by side in Dashboard empty welcome card', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    useSession(pinia).start('tok', 'ws-1', '2099-01-01T00:00:00Z')
    const router = makeRouter('/')
    await router.isReady()

    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.includes('/projects')) return Response.json({ items: [], total: 0, page: 1, page_size: 100 })
      if (url.includes('/system/health')) return Response.json({ status: 'ok' })
      if (url.includes('/system/dependencies')) return Response.json({ items: [] })
      if (url.includes('/local-workspace/hosts')) {
        return Response.json([{ id: 'h1', name: 'windows-dev-host', status: 'ONLINE', os_family: 'WINDOWS', version_no: 1 }])
      }
      if (url.includes('/local-workspace/projects/summary')) return Response.json([])
      return Response.json([])
    }))

    const wrapper = mount(Dashboard, {
      global: { plugins: [pinia, router, ElementPlus], stubs: { ElDialog: overlay } },
    })
    wrappers.push(wrapper)
    await flushPromises()

    const welcome = wrapper.get('[data-testid="dashboard-empty-welcome"]')
    expect(welcome.text()).toContain('新建项目')
    expect(welcome.text()).toContain('发现本地项目')
    const cockpit = wrapper.get('[data-testid="local-cockpit-summary"]')
    expect(cockpit.text()).not.toContain('发现本地项目')
  })
})
