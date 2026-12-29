import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { createPinia } from 'pinia'
import ElementPlus from 'element-plus'
import ProjectReadinessPanel from '../components/ProjectReadinessPanel.vue'
import Deployments from '../pages/Deployments.vue'
import { locale } from '../i18n'
import { useSession } from '../session'

const mockRouter = { push: vi.fn(), replace: vi.fn() }
vi.mock('vue-router', () => ({
  useRoute: () => ({ path: '/projects/p1/deployments', params: { id: 'p1' }, query: {} }),
  useRouter: () => mockRouter,
}))

vi.mock('../projectContext', () => ({
  useProjectContext: () => ({
    resolvedId: 'p1',
    activeProjects: [{ id: 'p1', name: 'Demo', slug: 'demo', status: 'ACTIVE' }],
    loadProjects: vi.fn().mockResolvedValue([{ id: 'p1', name: 'Demo', slug: 'demo', status: 'ACTIVE' }]),
    rememberProject: vi.fn(),
  }),
}))

const wrappers: VueWrapper[] = []
const page = (items: unknown[]) =>
  Response.json({ items, total: items.length, page: 1, page_size: 100 })

afterEach(() => {
  wrappers.splice(0).forEach(w => w.unmount())
  document.body.innerHTML = ''
  vi.unstubAllGlobals()
  locale.value = 'en-US'
})

describe('v1.9.4 3-Layer CD Data Persistence & Migration UI', () => {
  it('renders Layer 1 state_profile summary badges in ProjectReadinessPanel', async () => {
    const pinia = createPinia()
    useSession(pinia).token = 'tok'

    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.includes('/projects/p1/readiness')) {
        return Response.json({
          schema_version: 1,
          checked_at: '2026-12-28T00:00:00Z',
          project_id: 'p1',
          project_slug: 'demo',
          project_name: 'Demo',
          source_kind: 'LOCAL_ONLY',
          target: 'cd_local_compose',
          enable_eval: false,
          enable_repair: false,
          overall_status: 'NEEDS_ATTENTION',
          commit_sha: 'a'.repeat(40),
          repo_scan_status: 'SNAPSHOT_SCANNED',
          selected_environment_id: null,
          selected_environment_name: null,
          summary: { total: 1, passed: 0, warnings: 1, blocked: 0, agent_auto_fix_count: 0, user_input_count: 0, user_ui_action_count: 1 },
          checks: [{ id: 'state_persistence_profile', category: 'cd', title: 'Data Persistence & State Profile', status: 'WARNING', action_owner: 'USER_ACTION_IN_UI', sensitive: false, summary: 'Topology: HYBRID_STATE' }],
          action_groups: { agent_auto_fix: [], user_input_in_chat: [], user_action_in_ui: [] },
          missing_sensitive_items: [],
          recommended_templates: [],
          next_steps: [],
          state_profile: {
            topology: 'HYBRID_STATE',
            embedded_engines: ['sqlite'],
            external_engines: ['mysql'],
            migration_tools: ['alembic'],
            heavy_asset_signals: ['gitignore_model_assets'],
            cross_engine_upgrade_detected: true,
            cross_engine_pair: 'sqlite -> mysql',
            embedded_state_unmounted: false,
            recommended_migration_commands: [['alembic', 'upgrade', 'head']],
          },
        })
      }
      return page([])
    }))

    const wrapper = mount(ProjectReadinessPanel, {
      props: { projectId: 'p1', projectName: 'Demo' },
      global: { plugins: [pinia, ElementPlus] },
    })
    wrappers.push(wrapper)
    await flushPromises()

    const box = wrapper.find('[data-testid="readiness-state-profile"]')
    expect(box.exists()).toBe(true)
    expect(box.text()).toContain('sqlite')
    expect(box.text()).toContain('mysql')
    expect(box.text()).toContain('alembic')
    expect(box.text()).toContain('sqlite -> mysql')
  })

  it('shows multi-step scripts/migrate.py popover hint, warns on chained && migration commands, and opens Data Bootstrap dialog', async () => {
    const pinia = createPinia()
    useSession(pinia).token = 'tok'
    const envRow = {
      id: 'e1',
      name: 'staging',
      compose_project_name: 'aof-target-11111111-22222222-staging',
      require_manual_approval: false,
      protection_level: 'STANDARD',
      deploy_mode: 'REPO_COMPOSE',
      target_type: 'LOCAL_COMPOSE',
      compose_file: 'docker-compose.yml',
      entry_service: 'backend',
      container_port: 8000,
      probe_mode: 'HTTP',
      health_path: '/health',
      locked_by_release_id: null,
      locked_by_bootstrap_job_id: null,
      current_healthy_release_id: null,
      version_no: 1,
    }
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.endsWith('/auth/me')) return Response.json({ role: 'admin' })
      if (url.includes('/projects/p1/environments')) return page([envRow])
      if (url.includes('/projects/p1/releases')) return page([])
      if (url.includes('/environments/e1/data-bootstrap')) return page([])
      if (url.includes('/projects/p1/stack-profile')) {
        return Response.json({ effective: { compose_files: ['docker-compose.yml'], compose_services: ['backend'], entry_service: 'backend', container_port: 8000 } })
      }
      return page([])
    }))

    const wrapper = mount(Deployments, {
      props: { id: 'p1' },
      attachTo: document.body,
      global: {
        plugins: [pinia, ElementPlus],
        stubs: {
          ProjectHeader: { template: '<div />' },
          ProjectChoices: { template: '<div />' },
          ReleaseLineage: { template: '<div />' },
        },
      },
    })
    wrappers.push(wrapper)
    await flushPromises()

    // Open Edit Environment dialog
    const editBtn = wrapper.findAll('button').find(b => b.text().includes('Edit') || b.text().includes('编辑'))
    expect(editBtn).toBeTruthy()
    await editBtn!.trigger('click')
    await flushPromises()

    // Help popover button exists in document body for multi-step scripts/migrate.py guidance
    expect(document.body.querySelector('[data-testid="migration-script-help-btn"]')).not.toBeNull()

    // Enable pre-deploy migration and type chained shell syntax -> warning appears mentioning scripts/migrate.py
    const migCheckbox = document.body.querySelector('[data-testid="migration-enabled-checkbox"] input') as HTMLInputElement
    expect(migCheckbox).not.toBeNull()
    migCheckbox.click()
    await flushPromises()
    const cmdInput = (document.body.querySelector('input[data-testid="migration-command-input"]') ?? document.body.querySelector('[data-testid="migration-command-input"] input')) as HTMLInputElement
    expect(cmdInput).not.toBeNull()
    cmdInput.value = 'alembic upgrade head && python seed.py'
    cmdInput.dispatchEvent(new Event('input', { bubbles: true }))
    await flushPromises()
    const warn = document.body.querySelector('[data-testid="migration-command-warning"]')
    expect(warn).not.toBeNull()
    expect(warn!.textContent).toContain('scripts/migrate.py')

    // Valid single argv clears warning
    cmdInput.value = 'python scripts/migrate.py'
    cmdInput.dispatchEvent(new Event('input', { bubbles: true }))
    await flushPromises()
    expect(document.body.querySelector('[data-testid="migration-command-warning"]')).toBeNull()

    // Open Data Bootstrap dialog
    const bsBtn = wrapper.find('[data-testid="data-bootstrap-btn"]')
    expect(bsBtn.exists()).toBe(true)
    await bsBtn.trigger('click')
    await flushPromises()
    expect(document.body.querySelector('[data-testid="data-bootstrap-dialog"]')).not.toBeNull()
  })
})
