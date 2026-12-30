import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { nextTick } from 'vue'
import ElementPlus from 'element-plus'
import ProjectReadinessPanel from '../components/ProjectReadinessPanel.vue'
import UserGuideDrawer from '../components/UserGuideDrawer.vue'
import Deployments from '../pages/Deployments.vue'
import type {
  ComposeManifestServicesResponse,
  DeploymentEnvironment,
  ProjectReadinessView,
  StarterComposePreviewRequest,
} from '../contracts'
import { locale, t } from '../i18n'
import { useSession } from '../session'

const mockRouter = { push: vi.fn(), replace: vi.fn() }
vi.mock('vue-router', () => ({
  useRoute: () => ({ path: '/projects/p1/deployments', params: { id: 'p1' }, query: {} }),
  useRouter: () => mockRouter,
}))

vi.mock('../projectContext', () => ({
  useProjectContext: () => ({
    resolvedId: 'p1',
    activeProjects: [{ id: 'p1', name: 'Demo Service', slug: 'demo-service', status: 'ACTIVE' }],
    loadProjects: vi.fn().mockResolvedValue([{ id: 'p1', name: 'Demo Service', slug: 'demo-service', status: 'ACTIVE' }]),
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

function makeReadinessReport(): ProjectReadinessView {
  return {
    schema_version: 1,
    checked_at: '2026-12-29T00:00:00Z',
    project_id: 'p1',
    project_slug: 'demo-service',
    project_name: 'Demo Service',
    source_kind: 'GIT_BOUND',
    target: 'cd_local_compose',
    enable_eval: false,
    enable_repair: false,
    overall_status: 'NEEDS_ATTENTION',
    commit_sha: 'a'.repeat(40),
    repo_scan_status: 'SCANNED',
    selected_environment_id: null,
    selected_environment_name: null,
    summary: {
      total: 1,
      passed: 0,
      warnings: 1,
      blocked: 0,
      agent_auto_fix_count: 1,
      user_input_count: 0,
      user_ui_action_count: 0,
    },
    checks: [
      {
        id: 'compose_manifest',
        category: 'cd',
        title: 'Compose Manifest',
        status: 'WARNING',
        action_owner: 'AGENT_AUTO_FIX',
        sensitive: false,
        summary: 'docker-compose.yml missing; starter template available.',
        details: {},
        console_path: null,
        console_action: null,
      },
    ],
    action_groups: { agent_auto_fix: [], user_input_in_chat: [], user_action_in_ui: [] },
    missing_sensitive_items: [],
    recommended_templates: [
      {
        path: 'docker-compose.yml',
        reason: 'Starter multi-container Compose file',
        content: 'services:\n  backend:\n    build: .\n',
      },
      {
        path: 'Dockerfile',
        reason: 'Application container image',
        content: 'FROM python:3.12-slim\n',
      },
    ],
    next_steps: [],
  }
}

describe('v1.9.4 First-Deploy Compose Customizer & Per-Environment Compose Options UI', () => {
  it('pre-selects detected deps, toggles COMPOSE vs EXTERNAL, customizes image version, calls POST /starter-compose-preview, and renders updated YAML + env_bundle keys', async () => {
    const pinia = createPinia()
    useSession(pinia).token = 'tok-1'

    const previewRequests: StarterComposePreviewRequest[] = []
    const manifestPayload: ComposeManifestServicesResponse = {
      compose_file: 'docker-compose.yml',
      exists: false,
      services: [],
      available_profiles: [],
      detected_dependencies: [
        {
          kind: 'postgres',
          label: 'PostgreSQL',
          default_service_name: 'postgres',
          default_image: 'postgres:16-alpine',
          recommended_images: ['postgres:17-alpine', 'postgres:16-alpine', 'postgres:15-alpine', 'pgvector/pgvector:pg16'],
          detected: true,
          detected_from: 'requirements.txt',
          env_keys: ['DATABASE_URL', 'POSTGRES_PASSWORD'],
        },
        {
          kind: 'redis',
          label: 'Redis',
          default_service_name: 'redis',
          default_image: 'redis:7-alpine',
          recommended_images: ['redis:7.4-alpine', 'redis:7-alpine'],
          detected: true,
          detected_from: 'pyproject.toml',
          env_keys: ['REDIS_URL'],
        },
        {
          kind: 'qdrant',
          label: 'Qdrant',
          default_service_name: 'qdrant',
          default_image: 'qdrant/qdrant:v1.12.5',
          recommended_images: ['qdrant/qdrant:v1.12.5', 'qdrant/qdrant:v1.11.5'],
          detected: false,
          detected_from: null,
          env_keys: ['QDRANT_URL'],
        },
      ],
    }

    vi.stubGlobal('fetch', vi.fn(async (input: string | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString()
      if (url.includes('/projects/p1/readiness')) {
        return Response.json(makeReadinessReport())
      }
      if (url.includes('/projects/p1/compose-manifest-services')) {
        return Response.json(manifestPayload)
      }
      if (url.endsWith('/projects/p1/starter-compose-preview') && init?.method === 'POST') {
        const body = JSON.parse(String(init.body)) as StarterComposePreviewRequest
        previewRequests.push(body)
        return Response.json({
          compose_yaml: [
            'services:',
            '  postgres:',
            '    image: postgres:15-alpine',
            '  qdrant:',
            '    image: qdrant/qdrant:v1.12.5',
            '  backend:',
            '    build: .',
            '    ports:',
            '      - "127.0.0.1:8000:8000"',
          ].join('\n'),
          dotenv_example: 'POSTGRES_PASSWORD=change-me\nREDIS_URL=redis://external-cache:6379/0\n',
          env_bundle_required_keys: ['POSTGRES_PASSWORD', 'REDIS_URL'],
        })
      }
      return page([])
    }))

    const wrapper = mount(ProjectReadinessPanel, {
      props: { projectId: 'p1', projectName: 'Demo Service' },
      attachTo: document.body,
      global: { plugins: [pinia, ElementPlus] },
    })
    wrappers.push(wrapper)
    await flushPromises()

    const customizer = wrapper.find('[data-testid="starter-compose-customizer"]')
    expect(customizer.exists()).toBe(true)

    // Detected badges shown for postgres & redis, and all 8 catalog dependencies rendered
    expect(wrapper.get('[data-testid="dep-detected-badge-postgres"]').text()).toBe('Detected in requirements.txt')
    expect(wrapper.get('[data-testid="dep-detected-badge-redis"]').text()).toBe('Detected in pyproject.toml')
    for (const kind of ['postgres', 'mysql', 'mariadb', 'redis', 'mongodb', 'minio', 'qdrant', 'rabbitmq']) {
      expect(wrapper.find(`[data-testid="dep-card-${kind}"]`).exists()).toBe(true)
    }

    // Pre-selected: postgres & redis enabled; qdrant initially disabled
    const pgCheck = wrapper.get('[data-testid="dep-toggle-postgres"] input').element as HTMLInputElement
    const redisCheck = wrapper.get('[data-testid="dep-toggle-redis"] input').element as HTMLInputElement
    const qdrantCheck = wrapper.get('[data-testid="dep-toggle-qdrant"] input').element as HTMLInputElement
    expect(pgCheck.checked).toBe(true)
    expect(redisCheck.checked).toBe(true)
    expect(qdrantCheck.checked).toBe(false)

    // Enable qdrant, switch redis to EXTERNAL mode, and customize postgres image version to postgres:15-alpine
    await wrapper.get('[data-testid="dep-toggle-qdrant"] input').setValue(true)
    await wrapper.get('[data-testid="dep-mode-external-redis"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="dep-image-input-redis"]').exists()).toBe(false)

    const pgImgInput = wrapper.find('input[data-testid="dep-image-input-postgres"]').exists()
      ? wrapper.get('input[data-testid="dep-image-input-postgres"]')
      : wrapper.get('[data-testid="dep-image-input-postgres"] input')
    await pgImgInput.setValue('postgres:15-alpine')

    // Click Generate Custom Compose & .env Template
    await wrapper.get('[data-testid="preview-starter-compose-btn"]').trigger('click')
    await flushPromises()

    expect(previewRequests).toHaveLength(1)
    expect(previewRequests[0]).toEqual({
      entry_service: 'backend',
      port: 8000,
      protection_level: 'STANDARD',
      dependencies: [
        { kind: 'postgres', mode: 'COMPOSE', service_name: 'postgres', image: 'postgres:15-alpine' },
        { kind: 'redis', mode: 'EXTERNAL' },
        { kind: 'qdrant', mode: 'COMPOSE', service_name: 'qdrant', image: 'qdrant/qdrant:v1.12.5' },
      ],
    })

    // Updated docker-compose.yml & .env.example template previews + env_bundle_required_keys hint tags rendered
    expect(wrapper.get('[data-testid="template-card-docker-compose.yml"]').text()).toContain('image: postgres:15-alpine')
    expect(wrapper.get('[data-testid="template-card-docker-compose.yml"]').text()).toContain('image: qdrant/qdrant:v1.12.5')
    expect(wrapper.get('[data-testid="template-card-.env.example"]').text()).toContain('REDIS_URL=redis://external-cache:6379/0')
    // Existing Dockerfile starter template is preserved
    expect(wrapper.find('[data-testid="template-card-Dockerfile"]').exists()).toBe(true)

    const envKeysBar = wrapper.get('[data-testid="starter-env-bundle-keys"]')
    expect(envKeysBar.text()).toContain('POSTGRES_PASSWORD')
    expect(envKeysBar.text()).toContain('REDIS_URL')
  })

  it('allows expanding Starter Compose Customizer anytime even when docker-compose.yml already exists', async () => {
    const pinia = createPinia()
    useSession(pinia).token = 'tok-1'
    let manifestCalls = 0

    vi.stubGlobal('fetch', vi.fn(async (input: string | URL) => {
      const url = typeof input === 'string' ? input : input.toString()
      if (url.includes('/projects/p1/readiness')) {
        return Response.json({
          ...makeReadinessReport(),
          overall_status: 'READY',
          recommended_templates: [],
        })
      }
      if (url.includes('/projects/p1/compose-manifest-services')) {
        manifestCalls += 1
        return Response.json({
          compose_file: 'docker-compose.yml',
          exists: true,
          services: [{ name: 'backend', image: null, has_build: true, is_infra: false, profiles: [], ports: ['8000:8000'] }],
          available_profiles: [],
          detected_dependencies: [
            {
              kind: 'mysql',
              label: 'MySQL',
              default_service_name: 'mysql',
              default_image: 'mysql:8.4',
              recommended_images: ['mysql:8.4', 'mysql:8.0'],
              detected: true,
              detected_from: 'requirements.txt',
              env_keys: ['DATABASE_URL', 'MYSQL_PASSWORD'],
            },
          ],
        })
      }
      return page([])
    }))

    const wrapper = mount(ProjectReadinessPanel, {
      props: { projectId: 'p1', projectName: 'Demo Service' },
      global: { plugins: [pinia, ElementPlus] },
    })
    wrappers.push(wrapper)
    await flushPromises()

    // Lazy-loaded when project already has docker-compose.yml: 0 extra calls before expanding
    expect(manifestCalls).toBe(0)
    const detailsEl = wrapper.get('[data-testid="readiness-templates"]').element as HTMLDetailsElement
    detailsEl.open = true
    detailsEl.dispatchEvent(new Event('toggle'))
    await flushPromises()

    expect(manifestCalls).toBe(1)
    expect(wrapper.find('[data-testid="starter-compose-customizer"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="dep-detected-badge-mysql"]').text()).toBe('Detected in requirements.txt')
  })

  it('supports REPO_COMPOSE environment create & edit with compose_options, enforces PROTECTED @sha256 digest hint/validation, and renders environment badges', async () => {
    const pinia = createPinia()
    useSession(pinia).token = 'tok-admin'

    const validDigest = 'redis:7.4-alpine@sha256:' + 'e'.repeat(64)
    const apiWrites: Array<{ method: string; path: string; body: Record<string, unknown> }> = []
    let storedEnvs: DeploymentEnvironment[] = []

    const manifestServices: ComposeManifestServicesResponse = {
      compose_file: 'docker-compose.yml',
      exists: true,
      services: [
        { name: 'postgres', image: 'postgres:16-alpine', has_build: false, is_infra: true, profiles: [], ports: ['5432:5432'] },
        { name: 'redis', image: 'redis:7-alpine', has_build: false, is_infra: true, profiles: [], ports: ['6379:6379'] },
        { name: 'backend', image: null, has_build: true, is_infra: false, profiles: [], ports: ['8000:8000'] },
        { name: 'worker', image: 'demo/worker:1.0', has_build: false, is_infra: false, profiles: ['full'], ports: [] },
      ],
      available_profiles: ['full'],
      detected_dependencies: [],
    }

    vi.stubGlobal('fetch', vi.fn(async (input: string | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString()
      const parsed = new URL(url, 'http://localhost')
      const path = parsed.pathname
      const method = init?.method ?? 'GET'

      if (path.endsWith('/auth/me')) return Response.json({ role: 'admin' })
      if (path.endsWith('/projects/p1/stack-profile')) {
        return Response.json({
          effective: {
            compose_files: ['docker-compose.yml'],
            compose_services: ['postgres', 'redis', 'backend', 'worker'],
            entry_service: 'backend',
            container_port: 8000,
          },
        })
      }
      if (path.endsWith('/projects/p1/compose-manifest-services')) {
        return Response.json({
          ...manifestServices,
          compose_file: parsed.searchParams.get('compose_file') ?? 'docker-compose.yml',
        })
      }
      if (method === 'POST' && path === '/api/v1/projects/p1/environments') {
        const body = JSON.parse(String(init?.body)) as Record<string, unknown>
        apiWrites.push({ method, path, body })
        const created: DeploymentEnvironment = {
          id: 'env-stage-1',
          name: String(body.name),
          compose_project_name: 'aof-p1-staging',
          require_manual_approval: Boolean(body.require_manual_approval),
          protection_level: (body.protection_level as 'STANDARD' | 'PROTECTED') ?? 'STANDARD',
          deploy_mode: 'REPO_COMPOSE',
          target_type: 'LOCAL_COMPOSE',
          compose_file: String(body.compose_file ?? 'docker-compose.yml'),
          entry_service: String(body.entry_service ?? 'backend'),
          container_port: Number(body.container_port ?? 8000),
          probe_mode: 'HTTP',
          health_path: '/health',
          compose_options: body.compose_options as DeploymentEnvironment['compose_options'],
          locked_by_release_id: null,
          current_healthy_release_id: null,
          version_no: 1,
        }
        storedEnvs = [created]
        return Response.json(created, { status: 201 })
      }
      if (method === 'PATCH' && path === '/api/v1/environments/env-stage-1') {
        const body = JSON.parse(String(init?.body)) as Record<string, unknown>
        apiWrites.push({ method, path, body })
        storedEnvs = [{
          ...storedEnvs[0],
          protection_level: (body.protection_level as 'STANDARD' | 'PROTECTED') ?? storedEnvs[0].protection_level,
          compose_options: body.compose_options as DeploymentEnvironment['compose_options'],
          version_no: (storedEnvs[0].version_no ?? 1) + 1,
        }]
        return Response.json(storedEnvs[0])
      }
      if (path.endsWith('/projects/p1/environments')) return page(storedEnvs)
      if (path.endsWith('/projects/p1/releases')) return page([])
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

    // 1. Open New Environment dialog -> loads compose-manifest-services and renders Compose Services section
    const newBtn = wrapper.findAll('button').find(b => b.text().includes('New Environment'))!
    await newBtn.trigger('click')
    await flushPromises()

    const section = document.body.querySelector('[data-testid="env-compose-options-section"]')
    expect(section).not.toBeNull()

    // Entry service (backend) is checked & locked disabled; postgres & redis checked; profile-gated worker unchecked
    const pgBox = document.body.querySelector('[data-testid="env-service-check-postgres"] input') as HTMLInputElement
    const redisBox = document.body.querySelector('[data-testid="env-service-check-redis"] input') as HTMLInputElement
    const backendBox = document.body.querySelector('[data-testid="env-service-check-backend"] input') as HTMLInputElement
    const workerBox = document.body.querySelector('[data-testid="env-service-check-worker"] input') as HTMLInputElement
    expect(pgBox.checked).toBe(true)
    expect(redisBox.checked).toBe(true)
    expect(backendBox.checked).toBe(true)
    expect(backendBox.disabled).toBe(true)
    expect(workerBox.checked).toBe(false)

    // Fill name = 'staging', uncheck local postgres (external RDS), enable profile 'full', override redis image
    const nameInput = document.body.querySelector('.el-dialog input[placeholder="staging / production"]') as HTMLInputElement
    nameInput.value = 'staging'
    nameInput.dispatchEvent(new Event('input', { bubbles: true }))

    pgBox.click()
    await flushPromises()
    expect(pgBox.checked).toBe(false)

    const fullProfBox = document.body.querySelector('[data-testid="env-profile-check-full"] input') as HTMLInputElement
    fullProfBox.click()
    await flushPromises()
    expect(fullProfBox.checked).toBe(true)
    expect(workerBox.checked).toBe(true)

    const redisOverride = (document.body.querySelector('input[data-testid="env-image-override-redis"]')
      ?? document.body.querySelector('[data-testid="env-image-override-redis"] input')) as HTMLInputElement
    redisOverride.value = 'redis:7.4-alpine'
    redisOverride.dispatchEvent(new Event('input', { bubbles: true }))
    await flushPromises()

    const createForm = document.body.querySelector('.el-dialog form') as HTMLFormElement
    createForm.dispatchEvent(new Event('submit', { cancelable: true }))
    await flushPromises()

    expect(apiWrites).toHaveLength(1)
    expect(apiWrites[0].method).toBe('POST')
    expect(apiWrites[0].body.compose_options).toEqual({
      selected_services: ['redis', 'backend', 'worker'],
      compose_profiles: ['full'],
      image_overrides: { redis: 'redis:7.4-alpine' },
    })

    // 2. Environment table row renders active compose_options badges
    expect(wrapper.find('[data-testid="env-compose-options-badges"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="env-badge-selected-services"]').text()).toContain('3 service(s)')
    expect(wrapper.get('[data-testid="env-badge-compose-profiles"]').text()).toContain('Profiles: full')
    expect(wrapper.get('[data-testid="env-badge-override-redis"]').text()).toContain('redis → redis:7.4-alpine')

    // 3. Open Edit on saved environment -> populates unchecked postgres, active profile 'full', and redis override
    const editBtn = wrapper.findAll('button').find(b => b.text() === 'Edit')!
    await editBtn.trigger('click')
    await flushPromises()

    const pgBoxEdit = document.body.querySelector('[data-testid="env-service-check-postgres"] input') as HTMLInputElement
    const fullProfEdit = document.body.querySelector('[data-testid="env-profile-check-full"] input') as HTMLInputElement
    const redisOverrideEdit = (document.body.querySelector('input[data-testid="env-image-override-redis"]')
      ?? document.body.querySelector('[data-testid="env-image-override-redis"] input')) as HTMLInputElement
    expect(pgBoxEdit.checked).toBe(false)
    expect(fullProfEdit.checked).toBe(true)
    expect(redisOverrideEdit.value).toBe('redis:7.4-alpine')

    // 4. Switch protection_level to PROTECTED -> shows @sha256 validation hint and blocks non-digest override submit
    const selects = wrapper.findAllComponents({ name: 'ElSelect' })
    const protSelect = selects.find(s => s.attributes('data-testid') === 'env-protection-level-select')!
    protSelect.vm.$emit('update:modelValue', 'PROTECTED')
    await flushPromises()

    const digestHint = document.body.querySelector('[data-testid="env-protected-digest-hint"]')
    expect(digestHint).not.toBeNull()
    expect(digestHint!.textContent).toContain('@sha256')
    expect(digestHint!.textContent).toContain('redis')

    const editForm = document.body.querySelector('.el-dialog form') as HTMLFormElement
    editForm.dispatchEvent(new Event('submit', { cancelable: true }))
    await flushPromises()
    // Blocked client-side because 'redis:7.4-alpine' lacks @sha256:<64-hex>
    expect(apiWrites).toHaveLength(1)

    // Update redis override to valid @sha256 digest -> PATCH succeeds cleanly
    redisOverrideEdit.value = validDigest
    redisOverrideEdit.dispatchEvent(new Event('input', { bubbles: true }))
    await flushPromises()

    editForm.dispatchEvent(new Event('submit', { cancelable: true }))
    await flushPromises()

    expect(apiWrites).toHaveLength(2)
    expect(apiWrites[1]).toMatchObject({
      method: 'PATCH',
      path: '/api/v1/environments/env-stage-1',
      body: {
        version_no: 1,
        protection_level: 'PROTECTED',
        compose_options: {
          selected_services: ['redis', 'backend', 'worker'],
          compose_profiles: ['full'],
          image_overrides: { redis: validDigest },
        },
      },
    })
  })

  it('renders UserGuideDrawer Compose customization FAQ in en-US and zh-CN', async () => {
    const wrapper = mount(UserGuideDrawer, {
      props: { open: true, chapter: 'troubleshooting', inDesktop: false, ciRunning: false },
      global: {
        plugins: [createPinia(), ElementPlus],
        stubs: {
          ElDrawer: {
            props: ['modelValue'],
            template: '<div v-if="modelValue"><slot /></div>',
          },
        },
      },
    })
    wrappers.push(wrapper)
    await flushPromises()

    const faqEn = wrapper.get('[data-testid="faq-cd-compose-customization"]').text()
    expect(faqEn).toContain('Starter Compose Customizer')
    expect(faqEn).toContain('REPO_COMPOSE')

    locale.value = 'zh-CN'
    await nextTick()
    expect(t('First-Deploy Dependencies & Versions')).toBe('首次部署依赖组件与版本定制')
    expect(t('Compose Services & Dependency Versions')).toBe('Compose 部署服务勾选与依赖版本覆盖')
    const faqZh = wrapper.get('[data-testid="faq-cd-compose-customization"]').text()
    expect(faqZh).toContain('首次部署依赖与版本定制器')
    expect(faqZh).toContain('按环境勾选服务与覆盖镜像版本')
  })
})
