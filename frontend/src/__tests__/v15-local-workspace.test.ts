import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { locale } from '../i18n'
import ProjectDetail from '../pages/ProjectDetail.vue'
import Projects from '../pages/Projects.vue'
import Settings from '../pages/Settings.vue'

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

const page = (items: unknown[]) =>
  Response.json({ items, total: items.length, page: 1, page_size: 100 })

beforeEach(() => {
  locale.value = 'en-US'
  localStorage.removeItem('aof.discoveryMode')
})
afterEach(() => {
  wrappers.splice(0).forEach(w => w.unmount())
  vi.unstubAllGlobals()
  localStorage.removeItem('aof.discoveryMode')
  locale.value = 'en-US'
})

function mockApi(handle: (path: string, request: RequestInit) => Response) {
  const fetcher = vi.fn(async (url: string, request: RequestInit = {}) =>
    handle(new URL(url, 'http://localhost').pathname, request),
  )
  vi.stubGlobal('fetch', fetcher)
  return fetcher
}

describe('v1.5 / P10-C Local Dev Workspace UI & Project Context', () => {
  it('pairs local hosts and manages authorized directories in Settings -> Local Hosts', async () => {
    const hosts = [
      {
        id: 'host-1', workspace_id: 'ws-1', version_no: 1, name: 'win-dev-box',
        os_family: 'WINDOWS', host_fingerprint: 'a'.repeat(64), device_key_id: 'dk-1',
        status: 'ONLINE', last_seen_at: '2026-12-16T02:00:00Z',
      },
    ]
    const roots = [
      {
        id: 'root-1', workspace_id: 'ws-1', version_no: 1, host_id: 'host-1',
        opaque_root_key: 'my-projects', display_label: 'Dev Projects', revoked_at: null,
      },
    ]
    const fetcher = mockApi((path, req) => {
      if (path === '/api/v1/settings/jenkins') return Response.json({ url: null, credential_id: null })
      if (path === '/api/v1/settings/models') return Response.json({ endpoint: null, model: null, credential_id: null, profiles: [] })
      if (path === '/api/v1/system/dependencies') return Response.json({ items: [] })
      if (path === '/api/v1/credentials') return page([])
      if (path === '/api/v1/audit-entries') return page([])
      if (path === '/api/v1/local-workspace/hosts') return Response.json(hosts)
      if (path === '/api/v1/local-workspace/hosts/host-1/roots') return Response.json(roots)
      if (path === '/api/v1/local-workspace/hosts/pairing-token' && req.method === 'POST') {
        return Response.json({
          host_id: 'host-2', name: 'laptop-win', pairing_token: 'pair-secret-123',
          expires_at: '2026-12-16T02:10:00Z', version_no: 1,
        }, { status: 201 })
      }
      return Response.json({})
    })

    const wrapper = mount(Settings, { global: globalOpts() })
    wrappers.push(wrapper)
    await flushPromises()

    const tab = wrapper.findAll('button').find(b => b.text().includes('Local Hosts'))
    expect(tab).toBeTruthy()
    await tab!.trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('win-dev-box')
    expect(wrapper.text()).toContain('Dev Projects')

    const nameInput = wrapper.find('input[placeholder="win-dev-box"]')
    await nameInput.setValue('laptop-win')
    await wrapper.find('form.pair-form').trigger('submit')
    await flushPromises()

    expect(wrapper.find('[data-testid="pairing-token-callout"]').text()).toContain('pair-secret-123')
    expect(fetcher).toHaveBeenCalledWith(
      '/api/v1/local-workspace/hosts/pairing-token',
      expect.objectContaining({ method: 'POST' }),
    )
  })

  it('lists LOCAL_ONLY projects with live summary and registers discovered multi-service projects', async () => {
    const localProject = {
      id: 'proj-local', slug: 'demo-local', name: 'Demo Local',
      provider: null, repository_url: null, default_branch: null,
      credential_id: null, version_no: 1, status: 'ACTIVE', source_kind: 'LOCAL_ONLY',
    }
    const createdServices: unknown[] = []
    mockApi((path, req) => {
      if (path === '/api/v1/projects') return page([localProject])
      if (path === '/api/v1/local-workspace/projects/summary') {
        return Response.json([
          {
            project_id: 'proj-local', host_name: 'win-dev-box', host_status: 'ONLINE',
            total_services: 2, confirmed_services: 2, running_services: 2,
            healthy_services: 2, unhealthy_services: 0, unknown_services: 0,
            overall_status: 'RUNNING', active_endpoints: ['http://127.0.0.1:8101', 'http://127.0.0.1:8102'],
          },
        ])
      }
      if (path === '/api/v1/local-workspace/hosts') {
        return Response.json([{ id: 'host-1', name: 'win-dev-box', status: 'ONLINE', os_family: 'WINDOWS', version_no: 1 }])
      }
      if (path === '/api/v1/local-workspace/hosts/host-1/roots') {
        return Response.json([{ id: 'root-1', host_id: 'host-1', opaque_root_key: 'my-projects', display_label: 'Dev Projects', revoked_at: null, version_no: 1 }])
      }
      if (path === '/api/v1/local-workspace/roots/root-1/discover' && req.method === 'POST') {
        return Response.json({
          id: 'cmd-1', status: 'SUCCEEDED',
          result_json: {
            discovery_digest: 'd'.repeat(64), truncated: false,
            candidates: [
              {
                relative_path: 'demo-app/backend',
                services: [{ name: 'backend-api', service_kind: 'BACKEND', relative_root: '.', launch_profile_json: { executable: 'python', args: ['server.py'], port: 8101, shell: false } }],
              },
              {
                relative_path: 'demo-app/frontend',
                services: [{ name: 'frontend-web', service_kind: 'FRONTEND', relative_root: '.', launch_profile_json: { executable: 'node', args: ['index.js'], port: 8102, shell: false } }],
              },
            ],
          },
        }, { status: 202 })
      }
      if (path === '/api/v1/local-workspace/bindings' && req.method === 'POST') {
        return Response.json({ id: 'bind-1', project_id: 'proj-new', relative_path: 'demo-app' }, { status: 201 })
      }
      if (path === '/api/v1/local-workspace/bindings/bind-1/services' && req.method === 'POST') {
        createdServices.push(JSON.parse(String(req.body)))
        return Response.json({ id: `svc-${createdServices.length}` }, { status: 201 })
      }
      return Response.json({})
    })

    const wrapper = mount(Projects, { global: globalOpts() })
    wrappers.push(wrapper)
    await flushPromises()

    expect(wrapper.text()).toContain('Demo Local')
    expect(wrapper.text()).toContain('2/2')
    expect(wrapper.text()).toContain('http://127.0.0.1:8101')

    const discoverBtn = wrapper.findAll('button').find(b => b.text().includes('Discover Local Projects'))
    await discoverBtn!.trigger('click')
    await flushPromises()

    // Switch to Batch Scan tab (default is Pick a Project Folder)
    await wrapper.get('[data-testid="tab-batch"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="start-batch-scan"]').trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('backend-api')
    expect(wrapper.text()).toContain('frontend-web')

    const regBtn = wrapper.findAll('button').find(b => b.text().includes('Register Project & Services'))
    await regBtn!.trigger('click')
    await flushPromises()

    expect(createdServices).toHaveLength(2)
  })

  it('manages multi-service lifecycle, shows Project Context v1, and never renders local log viewers', async () => {
    let started = false
    const workspacePayload = () => ({
      project_id: 'proj-local',
      local_runtime_logs_enabled: false,
      summary: {
        project_id: 'proj-local', host_name: 'win-dev-box', host_status: 'ONLINE',
        total_services: 2, confirmed_services: 2, running_services: started ? 2 : 1,
        healthy_services: started ? 2 : 1, unhealthy_services: 0, unknown_services: 0,
        overall_status: started ? 'RUNNING' : 'PARTIAL',
        active_endpoints: started ? ['http://127.0.0.1:8101', 'http://127.0.0.1:8102'] : ['http://127.0.0.1:8101'],
      },
      bindings: [
        {
          binding: { id: 'bind-1', workspace_id: 'ws-1', version_no: 1, host_id: 'host-1', authorized_root_id: 'root-1', relative_path: 'demo-app', project_id: 'proj-local', discovery_digest: 'd'.repeat(64), local_stack_evidence_json: null },
          host_name: 'win-dev-box', host_status: 'ONLINE', host_os_family: 'WINDOWS',
          root_display_label: 'Dev Projects', root_revoked_at: null,
          services: [
            {
              service: { id: 'svc-fe', workspace_id: 'ws-1', version_no: 1, binding_id: 'bind-1', name: 'frontend-web', service_kind: 'FRONTEND', relative_root: 'frontend', launch_profile_json: { executable: 'node', args: ['index.js'], port: 8102, shell: false }, health_probe_json: { kind: 'HTTP', path: '/health', interval_seconds: 5, timeout_seconds: 2 }, confirmed_by: 'u1', confirmed_at: '2026-12-16T00:00:00Z' },
              latest_runtime: started
                ? { id: 'rt-fe', workspace_id: 'ws-1', version_no: 1, service_id: 'svc-fe', host_id: 'host-1', client_run_token: 'tok-fe', status: 'RUNNING', health_status: 'HEALTHY', os_pid: 4102, process_started_at: '2026-12-16T00:00:00Z', os_group_id: 'job-fe', started_at: '2026-12-16T00:00:00Z', finished_at: null, failure_reason: null, port_lease: { id: 'l-fe', bind_address: '127.0.0.1', port: 8102, protocol: 'tcp', leased_until: '2026-12-16T01:00:00Z' } }
                : { id: 'rt-fe-0', workspace_id: 'ws-1', version_no: 1, service_id: 'svc-fe', host_id: 'host-1', client_run_token: 'tok-fe0', status: 'FAILED', health_status: 'UNKNOWN', os_pid: null, process_started_at: null, os_group_id: null, started_at: null, finished_at: '2026-12-16T00:00:00Z', failure_reason: 'PORT_IN_USE_EXTERNAL', port_lease: null },
            },
            {
              service: { id: 'svc-be', workspace_id: 'ws-1', version_no: 1, binding_id: 'bind-1', name: 'backend-api', service_kind: 'BACKEND', relative_root: 'backend', launch_profile_json: { executable: 'python', args: ['server.py'], port: 8101, shell: false }, health_probe_json: { kind: 'HTTP', path: '/health', interval_seconds: 5, timeout_seconds: 2 }, confirmed_by: 'u1', confirmed_at: '2026-12-16T00:00:00Z' },
              latest_runtime: { id: 'rt-be', workspace_id: 'ws-1', version_no: 1, service_id: 'svc-be', host_id: 'host-1', client_run_token: 'tok-be', status: 'RUNNING', health_status: 'HEALTHY', os_pid: 4101, process_started_at: '2026-12-16T00:00:00Z', os_group_id: 'job-be', started_at: '2026-12-16T00:00:00Z', finished_at: null, failure_reason: null, port_lease: { id: 'l-be', bind_address: '127.0.0.1', port: 8101, protocol: 'tcp', leased_until: '2026-12-16T01:00:00Z' } },
            },
          ],
        },
      ],
    })

    const fetcher = mockApi((path, req) => {
      if (path === '/api/v1/projects/proj-local') {
        return Response.json({
          id: 'proj-local', slug: 'demo-local', name: 'Demo Local',
          provider: null, repository_url: null, default_branch: null,
          credential_id: null, version_no: 1, status: 'ACTIVE', source_kind: 'LOCAL_ONLY',
        })
      }
      if (path === '/api/v1/local-workspace/projects/proj-local/workspace') {
        return Response.json(workspacePayload())
      }
      if (path === '/api/v1/local-workspace/services/svc-fe/start' && req.method === 'POST') {
        started = true
        return Response.json({ id: 'rt-fe', status: 'STARTING' }, { status: 202 })
      }
      if (path === '/api/v1/projects/proj-local/context') {
        return Response.json({
          schema_version: 1,
          consumer_role: 'local_dev_workspace',
          projection: {
            identity: { project_id: 'proj-local', slug: 'demo-local', name: 'Demo Local', status: 'ACTIVE', source_kind: 'LOCAL_ONLY', provider: null, repository_url: null, default_branch: null, has_git_credential: false },
            stack: { commit_sha: null, languages: [], frameworks: [], package_managers: [], test_runners: [], container_manifests: [], compose_files: [], compose_services: [], container_port: null, entry_service: null },
            local_workspace_summary: workspacePayload().summary,
            local_bindings: [],
            capabilities: { local_runtime_logs: 'DISABLED' },
          },
          provenance: { digest_sha256: 'f'.repeat(64), project_version_no: 1, stack_commit_sha: null, binding_digests: ['d'.repeat(64)], generated_at: '2026-12-16T02:00:00Z' },
          effective_egress: { external_llm_allowed: false, reason: 'NO_EGRESS_AUTHORIZATION', dataset_count: 0, restricted_dataset_count: 0 },
        })
      }
      if (path.endsWith('/credentials') || path.endsWith('/pipeline-blueprints') || path.endsWith('/environments')) {
        return page([])
      }
      return Response.json({})
    })

    const wrapper = mount(ProjectDetail, { global: globalOpts(), props: { id: 'proj-local' } })
    wrappers.push(wrapper)
    await flushPromises()

    // Shows topology, live endpoint, friendly error, and honest disabled-logs note (zero log buttons!)
    expect(wrapper.find('[data-testid="service-topology"]').text()).toContain('frontend-web :8102')
    expect(wrapper.find('[data-testid="service-topology"]').text()).toContain('backend-api :8101')
    expect(wrapper.text()).toContain('PORT_IN_USE_EXTERNAL')
    expect(wrapper.text()).toContain('Local runtime logs are disabled')
    expect(wrapper.findAll('button').some(b => /log|console/i.test(b.text()))).toBe(false)

    // Start frontend service
    const feCard = wrapper.find('[data-testid="service-card-frontend-web"]')
    const startBtn = feCard.findAll('button').find(b => b.text().includes('Start'))
    await startBtn!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('http://127.0.0.1:8102')

    // Open Project Context drawer
    const ctxBtn = wrapper.findAll('button').find(b => b.text().includes('Project Context'))
    await ctxBtn!.trigger('click')
    await flushPromises()
    const jsonBox = wrapper.find('[data-testid="project-context-json"]')
    expect(jsonBox.text()).toContain('"schema_version": 1')
    expect(jsonBox.text()).toContain('"local_runtime_logs": "DISABLED"')
    expect(fetcher).toHaveBeenCalledWith('/api/v1/projects/proj-local/context', expect.anything())
  })

  it('supports project-grouped batch discovery, persisted exclusions, browse mode, and batch registration', async () => {
    let savedCuration: Record<string, unknown> | null = null
    let batchPayload: { items?: unknown[] } | null = null
    mockApi((path, req) => {
      if (path === '/api/v1/projects') return page([])
      if (path === '/api/v1/local-workspace/hosts') {
        return Response.json([{ id: 'host-1', name: 'win-dev', status: 'ONLINE', os_family: 'WINDOWS', version_no: 1 }])
      }
      if (path === '/api/v1/local-workspace/hosts/host-1/roots') {
        return Response.json([{
          id: 'root-1', host_id: 'host-1', opaque_root_key: 'dev', display_label: 'Work',
          revoked_at: null, version_no: 1, discovery_curation_json: savedCuration,
        }])
      }
      if (path === '/api/v1/local-workspace/roots/root-1/curation' && req.method === 'PUT') {
        const body = JSON.parse(String(req.body))
        savedCuration = { excluded_paths: body.excluded_paths, pinned_roots: body.pinned_roots, merged_groups: body.merged_groups }
        return Response.json({
          id: 'root-1', host_id: 'host-1', opaque_root_key: 'dev', display_label: 'Work',
          revoked_at: null, version_no: 2, discovery_curation_json: savedCuration,
        })
      }
      if (path === '/api/v1/local-workspace/roots/root-1/discover' && req.method === 'POST') {
        const body = JSON.parse(String(req.body))
        if (body.mode === 'browse') {
          return Response.json({
            id: 'cmd-browse', status: 'SUCCEEDED',
            result_json: {
              mode: 'browse', relative_path: '.', truncated: false,
              current_markers: { has_git: false, has_package_json: false, has_pyproject: false, has_compose: false, has_venv: false },
              entries: [{ name: 'portal', relative_path: 'portal', has_git: true, has_package_json: true, has_pyproject: true, has_compose: true, has_venv: true, is_excluded: false, has_children: true }],
            },
          }, { status: 202 })
        }
        if (body.mode === 'inspect') {
          return Response.json({
            id: 'cmd-inspect', status: 'SUCCEEDED',
            result_json: {
              mode: 'inspect',
              project: {
                relative_path: 'portal', suggested_name: 'portal', discovery_digest: '9'.repeat(64),
                classification: 'APP_PROJECT', signals: ['GIT_BOUNDARY'], recommended_selected: true,
                has_git: true, has_compose: false, has_env_file: false, has_env_example: false,
                languages: ['Python'], frameworks: ['FastAPI'], package_managers: ['pip'],
                python_envs_detected: [], external_dependencies: [], service_relations: [], evidence_paths: [],
                services: [{ name: 'portal-api', service_kind: 'BACKEND', relative_root: '.', launch_profile_json: { executable: 'python', args: ['-m', 'uvicorn', 'main:app'], port: 8000, shell: false } }],
              },
            },
          }, { status: 202 })
        }
        return Response.json({
          id: 'cmd-proj', status: 'SUCCEEDED',
          result_json: {
            mode: 'projects', discovery_digest: 'a'.repeat(64), truncated: false, candidates: [],
            host_environments: { conda_envs: ['py311'], has_uv: false, has_node: true, package_managers: ['npm'] },
            projects: [
              {
                relative_path: 'alpha', suggested_name: 'alpha', discovery_digest: '1'.repeat(64),
                classification: 'APP_PROJECT', signals: ['GIT_BOUNDARY'], recommended_selected: true,
                has_git: true, has_compose: true, has_env_file: true, has_env_example: true,
                languages: ['Python', 'JavaScript'], frameworks: ['FastAPI', 'Vite'], package_managers: ['pip', 'npm'],
                python_envs_detected: [{ kind: 'project_venv', relative_dir: '.venv' }],
                external_dependencies: [{ name: 'redis', kind: 'COMPOSE_SERVICE', source: 'docker-compose.yml' }],
                service_relations: [], evidence_paths: ['alpha/pyproject.toml'],
                services: [
                  { name: 'backend', service_kind: 'BACKEND', relative_root: '.', launch_profile_json: { executable: 'python', args: ['-m', 'uvicorn', 'api.main:app'], port: 8000, shell: false, python_env: { kind: 'project_venv', relative_dir: '.venv' } } },
                  { name: 'frontend', service_kind: 'FRONTEND', relative_root: 'frontend', launch_profile_json: { kind: 'package_script', executable: 'npm', script_name: 'dev', script_command: 'vite', script_sha256: 'b'.repeat(64), port: 5173, shell: false } },
                ],
              },
              {
                relative_path: 'beta', suggested_name: 'beta', discovery_digest: '2'.repeat(64),
                classification: 'APP_PROJECT', signals: ['GIT_BOUNDARY'], recommended_selected: true,
                has_git: true, has_compose: false, has_env_file: false, has_env_example: false,
                languages: ['Python'], frameworks: ['FastAPI'], package_managers: ['pip'],
                python_envs_detected: [], external_dependencies: [], service_relations: [], evidence_paths: [],
                services: [{ name: 'backend', service_kind: 'BACKEND', relative_root: '.', launch_profile_json: { executable: 'python', args: ['main.py'], port: 8000, shell: false } }],
              },
              {
                relative_path: 'refs/oss', suggested_name: 'oss', discovery_digest: '3'.repeat(64),
                classification: 'NESTED_REPO', signals: ['MULTI_REPO_CLUSTER'], recommended_selected: false,
                has_git: true, has_compose: false, has_env_file: false, has_env_example: false,
                languages: [], frameworks: [], package_managers: [],
                python_envs_detected: [], external_dependencies: [], service_relations: [], evidence_paths: [],
                services: [],
              },
            ],
          },
        }, { status: 202 })
      }
      if (path === '/api/v1/local-workspace/bindings/batch' && req.method === 'POST') {
        batchPayload = JSON.parse(String(req.body))
        return Response.json({ registered: [{ project_id: 'p-1' }, { project_id: 'p-2' }] }, { status: 201 })
      }
      return Response.json({})
    })

    const wrapper = mount(Projects, { global: globalOpts() })
    wrappers.push(wrapper)
    await flushPromises()

    await wrapper.findAll('button').find(b => b.text().includes('Discover Local Projects'))!.trigger('click')
    await flushPromises()

    // First-open defaults to Pick a Project Folder (browse mode) and loads folders automatically
    expect(wrapper.find('[data-testid="browse-folder-list"]').text()).toContain('portal')

    // Switch to batch discovery, scan, and persist mode in localStorage
    await wrapper.get('[data-testid="tab-batch"]').trigger('click')
    expect(localStorage.getItem('aof.discoveryMode')).toBe('batch')
    await wrapper.get('[data-testid="start-batch-scan"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="discovery-selection-summary"]').text()).toContain('2')

    // Switch back to Pick a Project Folder, pick 'portal' -> must stay isolated and NOT mix alpha/beta/refs
    await wrapper.get('[data-testid="tab-browse"]').trigger('click')
    await flushPromises()
    await wrapper.findAll('button').find(b => b.text().includes('Use This Folder'))!.trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="browse-selected-card"]').text()).toContain('portal-api')
    expect(wrapper.find('[data-testid="browse-selected-card"]').text()).not.toContain('refs/oss')
    expect(wrapper.get('[data-testid="discovery-selection-summary"]').text()).toContain('1')

    // Switch back to batch discovery: batch results remain intact and isolated
    await wrapper.get('[data-testid="tab-batch"]').trigger('click')
    await flushPromises()
    await wrapper.findAll('button').find(b => b.text().includes('Reference & Nested'))!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('refs/oss')
    const cardList = wrapper.get('[data-testid="discovered-project-list"]')
    await cardList.findAll('button').find(b => b.text().includes('Advanced Options'))!.trigger('click')
    await flushPromises()
    await cardList.findAll('button').find(b => b.text().includes('Exclude'))!.trigger('click')
    await flushPromises()
    expect(savedCuration).toMatchObject({ excluded_paths: ['refs/oss'] })

    // Register 2 recommended projects in batch
    await wrapper.findAll('button').find(b => b.text().includes('Register Selected Projects (2)'))!.trigger('click')
    await flushPromises()
    expect((batchPayload as { items?: unknown[] } | null)?.items).toHaveLength(2)
  })

  it('displays external dependencies, runs read-only port pre-check, and confirms package_script with sha256', async () => {
    let confirmBody: Record<string, unknown> | null = null
    mockApi((path, req) => {
      if (path === '/api/v1/projects/proj-s3') {
        return Response.json({
          id: 'proj-s3', slug: 'proj-s3', name: 'Proj S3',
          provider: null, repository_url: null, default_branch: null,
          credential_id: null, version_no: 1, status: 'ACTIVE', source_kind: 'LOCAL_ONLY',
        })
      }
      if (path === '/api/v1/local-workspace/projects/proj-s3/workspace') {
        return Response.json({
          project_id: 'proj-s3', local_runtime_logs_enabled: false,
          summary: {
            project_id: 'proj-s3', host_name: 'win-dev', host_status: 'ONLINE',
            total_services: 1, confirmed_services: 0, running_services: 0,
            healthy_services: 0, unhealthy_services: 0, unknown_services: 0,
            overall_status: 'NEEDS_CONFIRMATION', active_endpoints: [],
          },
          bindings: [{
            binding: {
              id: 'b-1', workspace_id: 'ws-1', version_no: 1, host_id: 'h-1',
              authorized_root_id: 'r-1', relative_path: 'portal', project_id: 'proj-s3',
              discovery_digest: 'd'.repeat(64),
              local_stack_evidence_json: {
                external_dependencies: [{ name: 'mysql', kind: 'COMPOSE_SERVICE', source: 'docker-compose.yml' }],
                host_environments: { conda_envs: ['langchain_env'], has_uv: false, has_node: true, package_managers: ['npm'] },
              },
            },
            host_name: 'win-dev', host_status: 'ONLINE', host_os_family: 'WINDOWS',
            root_display_label: 'Work', root_revoked_at: null,
            services: [{
              service: {
                id: 'svc-fe', workspace_id: 'ws-1', version_no: 1, binding_id: 'b-1',
                name: 'frontend', service_kind: 'FRONTEND', relative_root: 'frontend',
                launch_profile_json: {
                  kind: 'package_script', executable: 'npm', script_name: 'dev',
                  script_command: 'vite', script_sha256: 'a'.repeat(64), port: 5173, shell: false,
                },
                health_probe_json: { kind: 'TCP', interval_seconds: 5, timeout_seconds: 2 },
                confirmed_by: null, confirmed_at: null,
              },
              latest_runtime: null,
            }],
          }],
        })
      }
      if (path === '/api/v1/local-workspace/projects/proj-s3/check-ports' && req.method === 'POST') {
        return Response.json([{
          id: 'cmd-ports', status: 'SUCCEEDED',
          result_json: { mode: 'check_ports', bind_address: '127.0.0.1', ports: { '5173': { available: false } } },
        }], { status: 202 })
      }
      if (path === '/api/v1/local-workspace/services/svc-fe/confirm' && req.method === 'POST') {
        confirmBody = JSON.parse(String(req.body))
        return Response.json({ id: 'svc-fe', version_no: 2, confirmed_at: '2026-12-16T04:00:00Z' })
      }
      if (path.endsWith('/credentials') || path.endsWith('/pipeline-blueprints') || path.endsWith('/environments')) {
        return page([])
      }
      return Response.json({})
    })

    const wrapper = mount(ProjectDetail, { global: globalOpts(), props: { id: 'proj-s3' } })
    wrappers.push(wrapper)
    await flushPromises()

    expect(wrapper.find('[data-testid="external-deps-bar"]').text()).toContain('mysql')
    expect(wrapper.find('[data-testid="unconfirmed-onboarding-guide"]').exists()).toBe(true)
    await wrapper.findAll('button').find(b => b.text().includes('Check Ports'))!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('Port Occupied Externally')

    await wrapper.findAll('button').find(b => b.text().includes('Review & Confirm'))!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('not an OS sandbox')
    await wrapper.findAll('button').find(b => b.text().includes('Save & Confirm'))!.trigger('click')
    await flushPromises()
    const lp = (confirmBody as { launch_profile_json?: { kind?: string; script_sha256?: string } } | null)?.launch_profile_json
    expect(lp?.kind).toBe('package_script')
    expect(lp?.script_sha256).toMatch(/^[0-9a-f]{64}$/)
  })

  it('resolves port conflicts with recommended temporary port and shows backend impact / unsupported warnings', async () => {
    let startBody: Record<string, unknown> | null = null
    mockApi((path, req) => {
      if (path === '/api/v1/projects/proj-pc') {
        return Response.json({
          id: 'proj-pc', slug: 'proj-pc', name: 'Port Conflict Proj',
          provider: null, repository_url: null, default_branch: null,
          credential_id: null, version_no: 1, status: 'ACTIVE', source_kind: 'LOCAL_ONLY',
        })
      }
      if (path === '/api/v1/local-workspace/projects/proj-pc/workspace') {
        return Response.json({
          project_id: 'proj-pc', local_runtime_logs_enabled: false,
          summary: {
            project_id: 'proj-pc', host_name: 'win-dev', host_status: 'ONLINE',
            total_services: 2, confirmed_services: 2, running_services: 0,
            healthy_services: 0, unhealthy_services: 0, unknown_services: 0,
            overall_status: 'STOPPED', active_endpoints: [],
          },
          bindings: [{
            binding: { id: 'b-pc', workspace_id: 'ws-1', version_no: 1, host_id: 'h-1', authorized_root_id: 'r-1', relative_path: 'pc', project_id: 'proj-pc', discovery_digest: 'd'.repeat(64), local_stack_evidence_json: null },
            host_name: 'win-dev', host_status: 'ONLINE', host_os_family: 'WINDOWS',
            root_display_label: 'Work', root_revoked_at: null,
            services: [
              {
                service: {
                  id: 'svc-be', workspace_id: 'ws-1', version_no: 1, binding_id: 'b-pc',
                  name: 'backend', service_kind: 'BACKEND', relative_root: '.',
                  launch_profile_json: { executable: 'python', args: ['-m', 'uvicorn', 'api:app'], port: 8000, shell: false },
                  health_probe_json: { kind: 'HTTP', path: '/health', interval_seconds: 5, timeout_seconds: 2 },
                  confirmed_by: 'u1', confirmed_at: '2026-12-16T00:00:00Z',
                },
                latest_runtime: null,
                port_override: { mode: 'CLI_FLAG', supported: true, reason_code: 'PORT_OVERRIDE_CLI_UVICORN', downstream_impact_hint: true },
              },
              {
                service: {
                  id: 'svc-fixed', workspace_id: 'ws-1', version_no: 1, binding_id: 'b-pc',
                  name: 'fixed-fe', service_kind: 'FRONTEND', relative_root: 'web',
                  launch_profile_json: { kind: 'package_script', executable: 'npm', script_name: 'dev', script_command: 'vite --port "4100"', script_sha256: 'a'.repeat(64), port: 4100, shell: false },
                  health_probe_json: { kind: 'TCP', interval_seconds: 5, timeout_seconds: 2 },
                  confirmed_by: 'u1', confirmed_at: '2026-12-16T00:00:00Z',
                },
                latest_runtime: null,
                port_override: { mode: 'UNSUPPORTED', supported: false, reason_code: 'PORT_FIXED_IN_SCRIPT', downstream_impact_hint: false },
              },
            ],
          }],
        })
      }
      if (path === '/api/v1/local-workspace/projects/proj-pc/check-ports' && req.method === 'POST') {
        return Response.json([{
          id: 'cmd-pc', status: 'SUCCEEDED',
          result_json: {
            mode: 'check_ports', bind_address: '127.0.0.1',
            ports: {
              '8000': { available: false, owner_kind: 'EXTERNAL', pid: 9999, process_name: 'nginx.exe', recommended_port: 8001 },
              '4100': { available: false, owner_kind: 'EXTERNAL', pid: 8888, process_name: 'node.exe', recommended_port: 4101 },
            },
          },
        }], { status: 202 })
      }
      if (path === '/api/v1/local-workspace/services/svc-be/start' && req.method === 'POST') {
        startBody = JSON.parse(String(req.body))
        return Response.json({ id: 'rt-1', status: 'STARTING', configured_port: 8000, target_port: 8001, is_temporary_port: true }, { status: 202 })
      }
      if (path.endsWith('/credentials') || path.endsWith('/pipeline-blueprints') || path.endsWith('/environments')) {
        return page([])
      }
      return Response.json({})
    })

    const wrapper = mount(ProjectDetail, { global: globalOpts(), props: { id: 'proj-pc' } })
    wrappers.push(wrapper)
    await flushPromises()

    await wrapper.findAll('button').find(b => b.text().includes('Check Ports'))!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('nginx.exe')

    // Backend port conflict shows downstream impact warning & recommended port start
    const beCard = wrapper.find('[data-testid="service-card-backend"]')
    await beCard.get('[data-testid="resolve-port-conflict-btn"]').trigger('click')
    await flushPromises()
    const dlg = wrapper.get('[data-testid="port-conflict-dialog"]')
    expect(dlg.text()).toContain('CORS')
    expect(dlg.text()).toContain(':8001')
    await dlg.get('[data-testid="start-recommended-port-btn"]').trigger('click')
    await flushPromises()
    expect(startBody).toEqual({ bind_address: '127.0.0.1', override_port: 8001 })

    // Fixed-port Vite service shows unsupported notice and hides temporary override buttons
    const fixedCard = wrapper.find('[data-testid="service-card-fixed-fe"]')
    await fixedCard.get('[data-testid="resolve-port-conflict-btn"]').trigger('click')
    await flushPromises()
    const dlg2 = wrapper.get('[data-testid="port-conflict-dialog"]')
    expect(dlg2.text()).toContain('Dynamic Port Override Not Supported')
    expect(dlg2.find('[data-testid="start-recommended-port-btn"]').exists()).toBe(false)
  })
})
