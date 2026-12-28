import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus, { ElOption, ElSelect } from 'element-plus'
import { createPinia } from 'pinia'
import { nextTick } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import NewProjectDialog from '../components/NewProjectDialog.vue'
import ProjectIcon from '../components/ProjectIcon.vue'
import ReleaseLineage from '../components/ReleaseLineage.vue'
import { isSshGitUrl, type Provider, type SourceSnapshot } from '../contracts'
import { locale, t } from '../i18n'
import Comparison from '../pages/Comparison.vue'
import Deployments from '../pages/Deployments.vue'
import Pipeline from '../pages/Pipeline.vue'
import ProjectDetail from '../pages/ProjectDetail.vue'
import Projects from '../pages/Projects.vue'
import RunDetail from '../pages/RunDetail.vue'
import Runs from '../pages/Runs.vue'
import Settings from '../pages/Settings.vue'
import { useSession } from '../session'

const wrappers: VueWrapper[] = []
const overlay = {
  props: ['modelValue', 'title'],
  emits: ['update:modelValue', 'close'],
  template: '<div v-if="modelValue"><slot /><slot name="footer" /></div>',
}

function page(items: unknown[]) {
  return Response.json({ items, total: items.length, page: 1, page_size: 100 })
}

function makeRouter(initialPath = '/projects') {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/projects', component: { template: '<div />' } },
      { path: '/archived-projects', component: { template: '<div />' } },
      { path: '/projects/:id', component: { template: '<div />' } },
      { path: '/projects/:id/pipeline', component: { template: '<div />' } },
      { path: '/projects/:id/quality-gate', component: { template: '<div />' } },
      { path: '/projects/:id/runs', component: { template: '<div />' } },
      { path: '/projects/:id/evaluations', component: { template: '<div />' } },
      { path: '/projects/:id/comparison', component: { template: '<div />' } },
      { path: '/projects/:id/deployments', component: { template: '<div />' } },
      { path: '/projects/:id/diagnostics', component: { template: '<div />' } },
      { path: '/runs/:runId', component: { template: '<div />' } },
      { path: '/runs', component: { template: '<div />' } },
      { path: '/settings', component: { template: '<div />' } },
      { path: '/deployments', component: { template: '<div />' } },
    ],
  })
  void router.push(initialPath)
  return router
}

function mountOpts(router = makeRouter()) {
  const pinia = createPinia()
  useSession(pinia).start('tok-v19', 'ws-1', '2099-01-01T00:00:00Z')
  return {
    pinia,
    router,
    global: {
      plugins: [pinia, router, ElementPlus],
      stubs: { ElDialog: overlay, ElDrawer: overlay, EvalMetricsChart: true },
    },
  }
}

const sampleSnapshot: SourceSnapshot = {
  id: 'snap-11111111-1111-1111-1111-111111111111',
  project_id: 'proj-local',
  origin: 'HOSTD_LOCAL',
  content_sha256: 'a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90',
  size_bytes: 1_258_291,
  file_count: 42,
  label: 'pre-ci',
  created_at: '2026-12-27T12:00:00Z',
}

beforeEach(() => {
  locale.value = 'en-US'
  localStorage.clear()
  sessionStorage.clear()
  delete window.__TAURI__
})

afterEach(() => {
  wrappers.splice(0).forEach(w => w.unmount())
  delete window.__TAURI__
  vi.useRealTimers()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  locale.value = 'en-US'
})

describe('v1.9 Private / Self-Hosted Git & Immutable Source Snapshots UX', () => {
  it('supports 2-way Git vs Local/Snapshot creation and dynamic HTTP(S) vs git_ssh credential filtering', async () => {
    expect(isSshGitUrl('https://gitlab.corp.internal/org/repo.git')).toBe(false)
    expect(isSshGitUrl('git@gitlab.corp.internal:org/repo.git')).toBe(true)
    expect(isSshGitUrl('ssh://git@git.corp.internal:2222/org/repo.git')).toBe(true)

    const posted: Record<string, unknown>[] = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.includes('/credentials')) {
        return page([
          { id: 'c-gitlab', name: 'Corp GitLab PAT', kind: 'gitlab', mask: '********' },
          { id: 'c-gitea', name: 'Corp Gitea Token', kind: 'gitea', mask: '********' },
          { id: 'c-gitssh', name: 'Git Repo Deploy Key', kind: 'git_ssh', mask: '********' },
          { id: 'c-deploy-ssh', name: 'Prod Server SSH Key', kind: 'ssh', mask: '********' },
        ])
      }
      if (url.endsWith('/projects') && init?.method === 'POST') {
        const body = JSON.parse(String(init.body))
        posted.push(body)
        return Response.json({ id: 'p-new', version_no: 1, status: 'ACTIVE', ...body }, { status: 201 })
      }
      return page([])
    }))

    const opts = mountOpts()
    await opts.router.isReady()
    const wrapper = mount(NewProjectDialog, {
      props: { modelValue: true },
      global: opts.global,
    })
    wrappers.push(wrapper)
    await flushPromises()

    // 1. Git Repository mode: lists gitlab, gitea, generic_git; HTTP filters exclude git_ssh and deploy ssh
    const providerSelect = wrapper.getComponent('[data-testid="git-provider-select"]') as unknown as VueWrapper
    const providerValues = providerSelect.findAllComponents(ElOption).map(o => o.props('value'))
    expect(providerValues).toEqual(['github', 'gitee', 'gitlab', 'gitea', 'generic_git', 'local'])

    const repoInput = wrapper.get('input[data-testid="git-repo-url-input"]')
    expect(repoInput.attributes('placeholder')).toBe('https://github.com/org/repo.git')

    const credSelect = () => wrapper.getComponent('[data-testid="git-credential-select"]') as unknown as VueWrapper
    expect(credSelect().findAllComponents(ElOption).map(o => o.props('value'))).toEqual(['c-gitlab', 'c-gitea'])

    // Typing an SSH URL on a REST provider (github/gitlab/gitea/gitee) warns and offers 1-click switch to generic_git
    await repoInput.setValue('git@gitlab.corp.internal:team/agent.git')
    await nextTick()
    expect(wrapper.find('[data-testid="git-ssh-provider-warning"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="git-ssh-mode-tag"]').exists()).toBe(false)
    expect(credSelect().findAllComponents(ElOption).map(o => o.props('value'))).toEqual(['c-gitlab', 'c-gitea'])

    // Clicking 1-click Switch to Generic Git switches provider -> generic_git, enables SSH · git_ssh mode & strict git_ssh filter (NOT deploy ssh)
    await wrapper.get('[data-testid="switch-to-generic-git-btn"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="git-ssh-provider-warning"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="git-ssh-mode-tag"]').exists()).toBe(true)
    expect(credSelect().findAllComponents(ElOption).map(o => o.props('value'))).toEqual(['c-gitssh'])
    expect(wrapper.get('[data-testid="git-settings-inline-link"]').attributes('href')).toContain('/settings?section=git')

    // 2. Switch to Local / Snapshot Project mode -> asks ONLY Name + Slug and posts minimal LOCAL_ONLY body
    await wrapper.get('[data-testid="new-project-mode-local"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="git-source-fields"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="new-project-local-callout"]').exists()).toBe(true)
    const [nameInput, slugInput] = wrapper.findAll<HTMLInputElement>('form input')
    await nameInput.setValue('Novel Agent')
    expect(slugInput.element.value).toBe('novel-agent')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(posted).toEqual([{ name: 'Novel Agent', slug: 'novel-agent' }])
  })

  it('renders distinct ProjectIcon styles for gitlab, gitea, generic_git and provider-specific webhooks in ProjectDetail', async () => {
    for (const provider of ['gitlab', 'gitea', 'generic_git', 'github', 'gitee', 'local', null] as Array<Provider | null>) {
      const iconW = mount(ProjectIcon, { props: { provider } })
      expect(iconW.get('.provider-icon').classes()).toContain(provider ?? 'local-only')
      iconW.unmount()
    }

    for (const [provider, expectedUrl, expectGenericNote] of [
      ['gitlab', '/api/v1/webhooks/gitlab/p-git', false],
      ['gitea', '/api/v1/webhooks/gitea/p-git', false],
      ['generic_git', '', true],
    ] as const) {
      vi.stubGlobal('fetch', vi.fn(async (url: string) => {
        if (url.endsWith('/projects/p-git')) {
          return Response.json({
            id: 'p-git', slug: 'corp-repo', name: 'Corp Repo', provider,
            repository_url: 'https://git.corp.internal/org/repo.git', default_branch: 'main',
            credential_id: null, version_no: 1, status: 'ACTIVE', source_kind: 'GIT_BOUND',
          })
        }
        if (url.endsWith('/stack-profile')) return Response.json({ effective: {} })
        if (url.includes('/local-workspace/')) return Response.json({ bindings: [] })
        return page([])
      }))
      const opts = mountOpts(makeRouter('/projects/p-git'))
      await opts.router.isReady()
      const detail = mount(ProjectDetail, { props: { id: 'p-git' }, global: opts.global })
      wrappers.push(detail)
      await flushPromises()

      const hookDetails = detail.get('[data-testid="webhook-settings-details"]')
      if (expectGenericNote) {
        expect(hookDetails.find('[data-testid="generic-git-webhook-note"]').exists()).toBe(true)
        expect(hookDetails.find('[data-testid="provider-webhook-info"]').exists()).toBe(false)
      } else {
        expect(hookDetails.get('[data-testid="provider-webhook-info"]').text()).toContain(expectedUrl)
      }
      detail.unmount()
    }
  })

  it('manages Settings -> Git & Network policy with SSRF denylist note and exposes gitlab/gitea/git_ssh in Credentials Vault', async () => {
    let savedGitPolicy: Record<string, unknown> | undefined
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/settings/jenkins')) return Response.json({ url: null, credential_id: null })
      if (url.endsWith('/settings/models')) return Response.json({ endpoint: null, model: null, credential_id: null, profiles: [] })
      if (url.endsWith('/settings/observability')) return Response.json({ provider: 'none', enabled: false })
      if (url.endsWith('/system/dependencies')) return Response.json({ items: [] })
      if (url.endsWith('/settings/git')) {
        if (init?.method === 'PUT') {
          savedGitPolicy = JSON.parse(String(init.body))
          return Response.json(savedGitPolicy)
        }
        return Response.json({
          allowed_hosts: ['gitlab.corp.internal'],
          allow_insecure_http_hosts: [],
          ssh_known_hosts: 'gitlab.corp.internal ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA',
          ca_bundle_pem: null,
        })
      }
      return page([])
    }))

    const opts = mountOpts(makeRouter('/settings?section=git'))
    await opts.router.isReady()
    const wrapper = mount(Settings, { global: opts.global })
    wrappers.push(wrapper)
    await flushPromises()

    expect(wrapper.get('[data-testid="git-ssrf-denylist-note"]').text()).toContain('169.254.169.254')
    expect(wrapper.get('[data-testid="git-ssrf-denylist-note"]').text()).toContain('100.100.100.200')

    await wrapper.get('textarea[data-testid="git-allowed-hosts-input"]').setValue('gitlab.corp.internal\n10.20.0.0/24')
    await wrapper.get('textarea[data-testid="git-insecure-http-hosts-input"]').setValue('10.20.0.0/24')
    await wrapper.get('textarea[data-testid="git-ca-bundle-input"]').setValue('-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----')
    await wrapper.get('[data-testid="git-settings-form"]').trigger('submit')
    await flushPromises()

    expect(savedGitPolicy).toEqual({
      allowed_hosts: ['gitlab.corp.internal', '10.20.0.0/24'],
      allow_insecure_http_hosts: ['10.20.0.0/24'],
      ssh_known_hosts: 'gitlab.corp.internal ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA',
      ca_bundle_pem: '-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----',
    })

    // Credentials Vault includes gitlab, gitea, git_ssh and renders textarea for git_ssh
    const credTab = wrapper.findAll('nav.section-nav button').find(b => b.text().includes('Credentials'))!
    await credTab.trigger('click')
    await flushPromises()
    await wrapper.findAll('button').find(b => b.text().includes('New Credential'))!.trigger('click')
    await flushPromises()
    const kindOptions = wrapper.findAllComponents(ElOption).map(o => o.props('value'))
    expect(kindOptions).toContain('gitlab')
    expect(kindOptions).toContain('gitea')
    expect(kindOptions).toContain('git_ssh')

    const kindSelect = wrapper.findAllComponents(ElSelect).at(-1)!
    kindSelect.vm.$emit('update:modelValue', 'git_ssh')
    await nextTick()
    expect(wrapper.find('textarea[placeholder*="Git checkout"]').exists()).toBe(true)
  })

  it('delivers 1-2 click Capture Snapshot & Run CI, Archive Upload (incl. 422 SECRET_FILE_DETECTED), Detect Stack, and Desktop CI Engine trigger on LOCAL_ONLY ProjectDetail', async () => {
    const snapshotsState: SourceSnapshot[] = [sampleSnapshot]
    let detectBody: Record<string, unknown> | undefined
    let triggerRunBody: Record<string, unknown> | undefined
    let uploadRejectSecret = false
    const openCiEvents = vi.fn()
    window.addEventListener('aof:open-ci-engine', openCiEvents)

    // Mock Desktop runtime with CI stack STOPPED so Start Built-in CI Engine CTA renders
    window.__TAURI__ = {
      core: {
        invoke: vi.fn(async (cmd: string, args?: Record<string, unknown>) => {
          if (cmd === 'desktop_get_status') {
            return {
              pipe_path: '\\\\.\\pipe\\aof-test', data_dir: 'C:\\data', workspace_id: 'ws-1',
              host_id: 'h1', hostd_running: true, sidecar_mode: 'bundled',
              http_url: null, ci_stack_running: false, desktop_exe: null,
            }
          }
          if (cmd === 'desktop_api_request') {
            const p = String(args?.path ?? '')
            const method = String(args?.method ?? 'GET')
            const okJson = (data: unknown, status = 200) => ({
              status,
              headers: { 'content-type': 'application/json' },
              body_b64: btoa(unescape(encodeURIComponent(JSON.stringify(data)))),
            })
            if (p === '/api/v1/projects/proj-local') {
              return okJson({
                id: 'proj-local', slug: 'novel-agent', name: 'Novel Agent',
                provider: null, repository_url: null, default_branch: null,
                credential_id: null, version_no: 2, status: 'ACTIVE', source_kind: 'LOCAL_ONLY',
              })
            }
            if (p.startsWith('/api/v1/projects/proj-local/snapshots/capture-local') && method === 'POST') {
              const fresh: SourceSnapshot = {
                ...sampleSnapshot,
                id: 'snap-22222222-2222-2222-2222-222222222222',
                content_sha256: 'f'.repeat(64),
                label: 'fresh-ci',
              }
              snapshotsState.unshift(fresh)
              return okJson({
                command_id: 'cmd-snap-1', project_id: 'proj-local', binding_id: 'b1',
                host_id: 'h1', client_run_token: 'tok', status: 'PENDING', expires_at: '2099-01-01T00:00:00Z',
              }, 202)
            }
            if (p === '/api/v1/local-workspace/commands/cmd-snap-1') {
              return okJson({
                id: 'cmd-snap-1', status: 'SUCCEEDED',
                result_json: { snapshot_id: 'snap-22222222-2222-2222-2222-222222222222' },
              })
            }
            if (p.startsWith('/api/v1/projects/proj-local/snapshots/upload') && method === 'POST') {
              if (uploadRejectSecret) {
                return okJson({ error: { code: 'SECRET_FILE_DETECTED', message: 'Found .env' } }, 422)
              }
              const uploaded: SourceSnapshot = {
                ...sampleSnapshot,
                id: 'snap-upload-1',
                origin: 'ARCHIVE_UPLOAD',
                content_sha256: 'c'.repeat(64),
                label: 'archive-v1',
              }
              snapshotsState.unshift(uploaded)
              return okJson(uploaded, 201)
            }
            if (p.startsWith('/api/v1/projects/proj-local/snapshots')) {
              return okJson({ items: snapshotsState, total: snapshotsState.length, page: 1, page_size: 50 })
            }
            if (p === '/api/v1/projects/proj-local/detect-stack' && method === 'POST') {
              detectBody = JSON.parse(decodeURIComponent(escape(atob(String(args?.bodyB64 || '')))))
              return okJson({
                commit_sha: sampleSnapshot.content_sha256,
                detected: { languages: ['Python'], frameworks: ['FastAPI'], package_managers: [], test_runners: [], container_manifests: [], compose_files: [], compose_services: [], evidence: [], truncated: false },
                effective: { languages: ['Python'], frameworks: ['FastAPI'], package_managers: [], test_runners: [], container_manifests: [], compose_files: [], compose_services: [], container_port: 8000 },
                overrides: {},
                version_no: 3,
              })
            }
            if (p === '/api/v1/projects/proj-local/runs' && method === 'POST') {
              triggerRunBody = JSON.parse(decodeURIComponent(escape(atob(String(args?.bodyB64 || '')))))
              return okJson({ id: 'run-snap-99', project_id: 'proj-local', status: 'QUEUED' }, 202)
            }
            if (p === '/api/v1/projects/proj-local/pipeline-blueprints?page=1&page_size=100') {
              return okJson({
                items: [{
                  id: 'bp-1', revision: 1, existing_jenkinsfile_mode: 'GENERATED',
                  stage_config_json: { stages: [{ key: 'checkout', enabled: true, parameters: {} }, { key: 'eval', enabled: true, parameters: {} }] },
                }],
                total: 1, page: 1, page_size: 100,
              })
            }
            if (p === '/api/v1/local-workspace/projects/proj-local/workspace') {
              return okJson({
                project_id: 'proj-local', local_runtime_logs_enabled: true,
                summary: { project_id: 'proj-local', host_name: 'win-box', host_status: 'ONLINE', total_services: 0, confirmed_services: 0, running_services: 0, healthy_services: 0, unhealthy_services: 0, unknown_services: 0, overall_status: 'STOPPED', active_endpoints: [] },
                bindings: [{
                  binding: { id: 'b1', workspace_id: 'ws-1', version_no: 1, host_id: 'h1', authorized_root_id: 'r1', relative_path: 'novel-agent', project_id: 'proj-local', discovery_digest: null, local_stack_evidence_json: null },
                  host_name: 'win-box', host_status: 'ONLINE', host_os_family: 'WINDOWS',
                  root_display_label: 'Work', root_revoked_at: null, services: [],
                }],
              })
            }
            if (p.startsWith('/api/v1/projects/proj-local/readiness')) {
              return okJson({
                schema_version: 1, checked_at: '2026-12-27T12:00:00Z', project_id: 'proj-local',
                project_slug: 'novel-agent', project_name: 'Novel Agent', source_kind: 'LOCAL_ONLY',
                target: 'cd_local_compose', enable_eval: false, enable_repair: false,
                overall_status: 'READY', commit_sha: sampleSnapshot.content_sha256, repo_scan_status: 'SNAPSHOT_SCANNED',
                selected_environment_id: null, selected_environment_name: null,
                summary: { total: 1, passed: 1, warnings: 0, blocked: 0, agent_auto_fix_count: 0, user_input_count: 0, user_ui_action_count: 0 },
                checks: [], action_groups: { agent_auto_fix: [], user_input_in_chat: [], user_action_in_ui: [] },
                missing_sensitive_items: [], recommended_templates: [], next_steps: [],
              })
            }
            return okJson({ items: [], total: 0, page: 1, page_size: 100 })
          }
          return null
        }) as never,
      },
    }

    const opts = mountOpts(makeRouter('/projects/proj-local'))
    await opts.router.isReady()
    const wrapper = mount(ProjectDetail, { props: { id: 'proj-local' }, global: opts.global })
    wrappers.push(wrapper)
    await flushPromises()

    // Shows Source & Snapshots card, latest snapshot pill, unlocked readiness panel, and Start Built-in CI Engine button
    expect(wrapper.get('[data-testid="source-snapshots-card"]').text()).toContain('Source & Snapshots')
    expect(wrapper.get('[data-testid="latest-snapshot-pill"]').text()).toContain('snap a1b2c3d4')
    expect(wrapper.get('[data-testid="latest-snapshot-pill"]').text()).toContain('42 files')
    expect(wrapper.find('[data-testid="readiness-panel"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="readiness-scan-status"]').text()).toBe('Snapshot Scanned')

    // Start Built-in CI Engine fires aof:open-ci-engine
    await wrapper.get('[data-testid="start-builtin-ci-engine-btn"]').trigger('click')
    expect(openCiEvents).toHaveBeenCalledTimes(1)
    window.removeEventListener('aof:open-ci-engine', openCiEvents)

    // Detect Stack passes source_snapshot_id
    await wrapper.get('[data-testid="detect-stack-btn"]').trigger('click')
    await flushPromises()
    expect(detectBody).toEqual({ version_no: 2, source_snapshot_id: sampleSnapshot.id })

    // Upload Archive fails fast with 413 DESKTOP_UPLOAD_TOO_LARGE in Desktop mode for archives > 11 MiB
    await wrapper.get('[data-testid="upload-snapshot-archive-btn"]').trigger('click')
    await nextTick()
    const fileInput = wrapper.get<HTMLInputElement>('[data-testid="upload-snapshot-file-input"]')
    const hugeFile = new File(['x'], 'huge.tar.gz')
    Object.defineProperty(hugeFile, 'size', { value: 12 * 1024 * 1024 })
    Object.defineProperty(fileInput.element, 'files', { configurable: true, value: [hugeFile] })
    await fileInput.trigger('change')
    await wrapper.get('[data-testid="upload-snapshot-form"]').trigger('submit')
    await flushPromises()
    expect(wrapper.text()).toContain('DESKTOP_UPLOAD_TOO_LARGE')

    // Upload Archive surfaces 422 SECRET_FILE_DETECTED cleanly
    uploadRejectSecret = true
    Object.defineProperty(fileInput.element, 'files', { configurable: true, value: [new File(['dummy'], 'app.tar.gz')] })
    await fileInput.trigger('change')
    await wrapper.get('[data-testid="upload-snapshot-form"]').trigger('submit')
    await flushPromises()
    expect(wrapper.text()).toContain('SECRET_FILE_DETECTED')

    // 1-2 Click Capture Snapshot & Run CI -> captures fresh snapshot, posts /runs with source_snapshot_id, routes to /runs/run-snap-99
    await wrapper.get('[data-testid="capture-snapshot-run-ci-btn"]').trigger('click')
    await nextTick()
    await wrapper.get('[data-testid="snapshot-run-dialog"]').trigger('submit')
    await flushPromises()
    expect(triggerRunBody).toEqual({
      blueprint_id: 'bp-1',
      source_snapshot_id: 'snap-22222222-2222-2222-2222-222222222222',
    })
    expect(opts.router.currentRoute.value.path).toBe('/runs/run-snap-99')
  })

  it('wires Snapshot selector & lineage across Pipeline, Runs, RunDetail, ReleaseLineage, Projects, Deployments, Comparison, and zh-CN/en-US i18n', async () => {
    const localProject = {
      id: 'proj-local', slug: 'local-app', name: 'Local Snapshot App',
      provider: null, repository_url: null, default_branch: null,
      credential_id: null, version_no: 1, status: 'ACTIVE' as const, source_kind: 'LOCAL_ONLY' as const,
    }
    const snapshotRun = {
      id: 'run-s1', project_id: 'proj-local', status: 'SUCCEEDED' as const, blueprint_id: 'bp-1',
      version_no: 1, branch: 'local-snapshot', commit_sha: sampleSnapshot.content_sha256,
      source_snapshot_id: sampleSnapshot.id, source_kind: 'SNAPSHOT' as const,
      trigger_type: 'MANUAL', created_at: '2026-12-27T12:05:00Z',
      started_at: '2026-12-27T12:05:01Z', finished_at: '2026-12-27T12:05:10Z', cancel_requested_at: null,
    }

    // 1. Pipeline.vue on LOCAL_ONLY: shows Source Snapshot selector, hides SCM poll cron, sends source_snapshot_id
    vi.useFakeTimers()
    const previewBodies: Record<string, unknown>[] = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/projects/proj-local')) return Response.json(localProject)
      if (url.includes('/snapshots')) return page([sampleSnapshot])
      if (url.includes('/local-workspace/')) return Response.json({ bindings: [] })
      if (url.includes('/pipeline-blueprints/preview')) {
        previewBodies.push(JSON.parse(String(init?.body)))
        return Response.json({ rendered_jenkinsfile: 'pipeline {}', template_version: 'v1', source_snapshot_id: sampleSnapshot.id })
      }
      if (url.includes('/pipeline-blueprints')) return page([])
      return page([])
    }))
    const pipeOpts = mountOpts(makeRouter('/projects/proj-local/pipeline'))
    await pipeOpts.router.isReady()
    const pipeW = mount(Pipeline, { props: { id: 'proj-local' }, global: pipeOpts.global })
    wrappers.push(pipeW)
    await flushPromises()
    vi.advanceTimersByTime(500)
    await flushPromises()
    expect(pipeW.find('[data-testid="pipeline-snapshot-select"]').exists()).toBe(true)
    expect(pipeW.text()).not.toContain('SCM poll cron')
    expect(previewBodies.at(-1)?.source_snapshot_id).toBe(sampleSnapshot.id)
    pipeW.unmount()
    vi.useRealTimers()

    // 2. Runs.vue on LOCAL_ONLY: displays Snapshot badge in RunTable and submits source_snapshot_id in Trigger Run
    let postedRun: Record<string, unknown> | undefined
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/projects/proj-local')) return Response.json(localProject)
      if (url.includes('/snapshots')) return page([sampleSnapshot])
      if (url.includes('/local-workspace/')) return Response.json({ bindings: [] })
      if (url.includes('/pipeline-blueprints')) return page([{ id: 'bp-1', revision: 1, existing_jenkinsfile_mode: 'GENERATED', stage_config_json: { stages: [] } }])
      if (url.includes('/runs') && init?.method === 'POST') {
        postedRun = JSON.parse(String(init.body))
        return Response.json({ ...snapshotRun, id: 'run-s2' }, { status: 202 })
      }
      if (url.includes('/runs')) return page([snapshotRun])
      return page([])
    }))
    const runsOpts = mountOpts(makeRouter('/projects/proj-local/runs'))
    await runsOpts.router.isReady()
    const runsW = mount(Runs, { props: { id: 'proj-local' }, global: runsOpts.global })
    wrappers.push(runsW)
    await flushPromises()
    expect(runsW.get('[data-testid="run-snapshot-badge"]').text()).toContain('Snapshot · a1b2c3d4e5f6')
    await runsW.findAll('button').find(b => b.text().includes('Trigger Run'))!.trigger('click')
    await flushPromises()
    expect(runsW.find('[data-testid="trigger-snapshot-select"]').exists()).toBe(true)
    await runsW.get('form').trigger('submit')
    await flushPromises()
    expect(postedRun?.source_snapshot_id).toBe(sampleSnapshot.id)
    runsW.unmount()

    // 3. RunDetail.vue: renders Snapshot badge & enables Retry Run
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.includes('/logs/stream')) return new Response(null, { status: 204 })
      if (url.endsWith('/tests')) return Response.json({ summary: null })
      if (url.endsWith('/gate-decision')) return new Response(null, { status: 404 })
      if (url.includes('/eval-runs')) return page([])
      return Response.json({ run: snapshotRun, stages: [] })
    }))
    const rdOpts = mountOpts(makeRouter('/runs/run-s1'))
    await rdOpts.router.isReady()
    const rdW = mount(RunDetail, { props: { runId: 'run-s1' }, global: rdOpts.global })
    wrappers.push(rdW)
    await flushPromises()
    expect(rdW.get('[data-testid="run-detail-snapshot-badge"]').text()).toContain('Snapshot · a1b2c3d4e5f6')
    expect(rdW.findAll('button').some(b => b.text().includes('Retry Run'))).toBe(true)
    rdW.unmount()

    // 4. ReleaseLineage.vue: Step 2 Source Revision renders Source Snapshot details
    const linW = mount(ReleaseLineage, {
      props: {
        lineage: {
          release: {
            id: 'rel-1', environment_id: 'env-1', pipeline_run_id: 'run-s1',
            commit_sha: sampleSnapshot.content_sha256, image_tag: 'repo-compose:a1b2c3d4',
            image_digest: 'sha256:' + '0'.repeat(64), version_no: 1, status: 'HEALTHY',
            created_at: '2026-12-27T12:10:00Z', is_rollback: false,
            rollback_target_release_id: null, rollback_of_release_id: null, health_check_json: null,
          },
          source_snapshot: sampleSnapshot,
          pipeline_run: snapshotRun,
          gate_decision: null,
          eval_run: null,
          dataset_version: null,
        },
      },
      global: mountOpts().global,
    })
    wrappers.push(linW)
    const stepBtns = linW.findAll('.lineage-steps button')
    expect(stepBtns[1].text()).toBe('Source Revision')
    await stepBtns[1].trigger('click')
    const revText = linW.get('[data-testid="lineage-source-revision"]').text()
    expect(revText).toContain('Source Snapshot')
    expect(revText).toContain(sampleSnapshot.content_sha256)
    expect(revText).toContain('42')
    linW.unmount()

    // 5. Projects.vue unlocks View runs & Pipeline Designer on LOCAL_ONLY rows
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.includes('/projects')) return page([localProject])
      return Response.json([])
    }))
    const projsOpts = mountOpts(makeRouter('/projects'))
    await projsOpts.router.isReady()
    const projsW = mount(Projects, { global: projsOpts.global })
    wrappers.push(projsW)
    await flushPromises()
    const row = projsW.get('[data-testid="project-row-local-app"]')
    expect(row.text()).toContain('Open Local Workbench')
    expect(row.text()).toContain('View runs')
    expect(row.find('a[href="/projects/proj-local/pipeline"]').exists()).toBe(true)
    projsW.unmount()

    // 6. Deployments.vue auto-selects LOCAL_ONLY project & Comparison.vue labels Snapshot SHA
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.includes('/projects?')) return page([localProject])
      if (url.includes('/eval-runs')) return page([{ id: 'ev-1', project_id: 'proj-local', pipeline_run_id: 'run-s1', commit_sha: sampleSnapshot.content_sha256, evaluator_type: 'deterministic', status: 'COMPLETED', metrics_json: null, p95_latency_ms: null, prompt_tokens: null, completion_tokens: null, estimated_cost_usd: null, failure_reason: null }])
      if (url.includes('/environments')) return page([{ id: 'env-1', name: 'staging', deploy_mode: 'REPO_COMPOSE', target_type: 'LOCAL_COMPOSE', require_manual_approval: false }])
      if (url.includes('/runs')) return page([snapshotRun])
      return page([])
    }))
    const depOpts = mountOpts(makeRouter('/deployments'))
    await depOpts.router.isReady()
    const depW = mount(Deployments, { global: depOpts.global })
    wrappers.push(depW)
    await flushPromises()
    expect(depOpts.router.currentRoute.value.path).toBe('/projects/proj-local/deployments')
    depW.unmount()

    const cmpOpts = mountOpts(makeRouter('/projects/proj-local/comparison'))
    await cmpOpts.router.isReady()
    const cmpW = mount(Comparison, { props: { id: 'proj-local' }, global: cmpOpts.global })
    wrappers.push(cmpW)
    await flushPromises()
    const cmpLabels = cmpW.findAllComponents(ElOption).map(o => String(o.props('label')))
    expect(cmpLabels.some(l => l.includes('Snapshot a1b2c3d4e5f6'))).toBe(true)
    cmpW.unmount()

    // 7. i18n parity check (zh-CN & en-US)
    locale.value = 'zh-CN'
    expect(t('Git & Network')).toBe('Git 与网络')
    expect(t('Source & Snapshots')).toBe('源码与快照')
    expect(t('git_ssh')).toBe('Git SSH 私钥')
    expect(t('HOST_NOT_ALLOWED')).toContain('白名单')
    expect(t('SECRET_FILE_DETECTED')).toContain('.env')
    expect(t('SOURCE_SNAPSHOT_REQUIRED')).toContain('源码快照')
    expect(t('SNAPSHOT_ARCHIVE_UNAVAILABLE')).toContain('归档')
    expect(t('LOCAL_BINDING_REQUIRED')).toContain('本地')
    expect(t('ALREADY_GIT_BOUND')).toContain('Git')
    expect(t('DESKTOP_UPLOAD_TOO_LARGE')).toContain('11 MiB')
    locale.value = 'en-US'
    expect(t('gitlab')).toBe('GitLab (Self-Hosted / Cloud)')
    expect(t('gitea')).toBe('Gitea / Forgejo')
    expect(t('generic_git')).toBe('Generic Git (HTTPS / SSH)')
    expect(t('git_ssh')).toBe('Git SSH Private Key')
    expect(t('SOURCE_SNAPSHOT_REQUIRED')).toContain('Source Snapshot')
    expect(t('DESKTOP_UPLOAD_TOO_LARGE')).toContain('11 MiB')
  })
})
