<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ApiError, useApi } from '../api'
import {
  projectPath,
  type ComposeManifestServicesResponse,
  type DeploymentEnvironment,
  type DetectedDependencyOption,
  type ProjectReadinessView,
  type ProtectionLevel,
  type ReadinessTarget,
  type StarterComposePreviewRequest,
  type StarterComposePreviewResponse,
  type StarterDependencySelection,
  type StarterTemplate,
} from '../contracts'
import { t } from '../i18n'
import Failure from './Failure.vue'
import { CheckCircle2, ClipboardCopy, ExternalLink, RefreshCw, ShieldAlert, Sparkles, Wrench } from 'lucide-vue-next'

const props = defineProps<{
  projectId: string
  projectName?: string
  environments?: DeploymentEnvironment[]
  sourceSnapshotId?: string | null
}>()

const api = useApi()
const router = useRouter()
const busy = ref(false)
const loadError = shallowRef<ApiError>()
let loadController: AbortController | null = null
let loadSeq = 0

const target = ref<ReadinessTarget>('cd_local_compose')
const enableEval = ref(false)
const enableRepair = ref(false)
const selectedEnvId = ref<string>('')
const report = ref<ProjectReadinessView | null>(null)
const copiedKey = ref('')

const DEFAULT_DEPENDENCY_CATALOG: DetectedDependencyOption[] = [
  {
    kind: 'postgres',
    label: 'PostgreSQL',
    default_service_name: 'postgres',
    default_image: 'postgres:16-alpine',
    recommended_images: ['postgres:17-alpine', 'postgres:16-alpine', 'postgres:15-alpine', 'pgvector/pgvector:pg16'],
    detected: false,
    detected_from: null,
    env_keys: ['DATABASE_URL', 'POSTGRES_PASSWORD'],
  },
  {
    kind: 'mysql',
    label: 'MySQL',
    default_service_name: 'mysql',
    default_image: 'mysql:8.4',
    recommended_images: ['mysql:8.4', 'mysql:8.0', 'mysql:9.1'],
    detected: false,
    detected_from: null,
    env_keys: ['DATABASE_URL', 'MYSQL_ROOT_PASSWORD', 'MYSQL_PASSWORD'],
  },
  {
    kind: 'mariadb',
    label: 'MariaDB',
    default_service_name: 'mariadb',
    default_image: 'mariadb:11.4',
    recommended_images: ['mariadb:11.4', 'mariadb:10.11'],
    detected: false,
    detected_from: null,
    env_keys: ['DATABASE_URL', 'MARIADB_ROOT_PASSWORD', 'MARIADB_PASSWORD'],
  },
  {
    kind: 'redis',
    label: 'Redis',
    default_service_name: 'redis',
    default_image: 'redis:7-alpine',
    recommended_images: ['redis:7.4-alpine', 'redis:7-alpine', 'redis:7.2-alpine'],
    detected: false,
    detected_from: null,
    env_keys: ['REDIS_URL'],
  },
  {
    kind: 'mongodb',
    label: 'MongoDB',
    default_service_name: 'mongodb',
    default_image: 'mongo:7',
    recommended_images: ['mongo:8.0', 'mongo:7', 'mongo:6'],
    detected: false,
    detected_from: null,
    env_keys: ['MONGODB_URI', 'MONGO_INITDB_ROOT_PASSWORD'],
  },
  {
    kind: 'minio',
    label: 'MinIO',
    default_service_name: 'minio',
    default_image: 'minio/minio:RELEASE.2024-11-07T00-52-20Z',
    recommended_images: ['minio/minio:RELEASE.2024-11-07T00-52-20Z', 'minio/minio:latest'],
    detected: false,
    detected_from: null,
    env_keys: ['MINIO_ROOT_USER', 'MINIO_ROOT_PASSWORD'],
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
  {
    kind: 'rabbitmq',
    label: 'RabbitMQ',
    default_service_name: 'rabbitmq',
    default_image: 'rabbitmq:3.13-management-alpine',
    recommended_images: ['rabbitmq:4.0-management-alpine', 'rabbitmq:3.13-management-alpine', 'rabbitmq:3.13-alpine'],
    detected: false,
    detected_from: null,
    env_keys: ['AMQP_URL', 'RABBITMQ_DEFAULT_PASS'],
  },
]

interface DependencyDraftItem {
  enabled: boolean
  mode: 'COMPOSE' | 'EXTERNAL'
  service_name: string
  image: string
}

const composeManifest = ref<ComposeManifestServicesResponse | null>(null)
const composeManifestScopeLoaded = ref('')
const customizerExpanded = ref(false)
const depDraft = ref<Record<string, DependencyDraftItem>>({})
const depDraftInitScope = ref('')
const previewEntryService = ref('backend')
const previewPort = ref(8000)
const previewProtectionLevel = ref<ProtectionLevel>('STANDARD')
const previewBusy = ref(false)
const previewError = shallowRef<ApiError>()
const previewResult = ref<StarterComposePreviewResponse | null>(null)

const isComposeTarget = computed(() => target.value !== 'ci_only')

const selectedEnvironment = computed(() =>
  props.environments?.find(env => env.id === (selectedEnvId.value || report.value?.selected_environment_id)) ?? null,
)

const catalogDependencies = computed<DetectedDependencyOption[]>(() => {
  const fromApi = composeManifest.value?.detected_dependencies ?? []
  const byKind = new Map<string, DetectedDependencyOption>()
  for (const item of fromApi) {
    if (item && typeof item.kind === 'string') byKind.set(item.kind, item)
  }
  for (const fallback of DEFAULT_DEPENDENCY_CATALOG) {
    if (!byKind.has(fallback.kind)) byKind.set(fallback.kind, fallback)
  }
  return Array.from(byKind.values())
})

const hasStarterComposeTemplate = computed(() =>
  Boolean(report.value?.recommended_templates.some(tpl => tpl.path.toLowerCase().includes('compose'))),
)

const showComposeCustomizer = computed(() =>
  isComposeTarget.value && (
    hasStarterComposeTemplate.value
    || composeManifest.value !== null
    || customizerExpanded.value
  ),
)

const shouldAutoOpenTemplates = computed(() =>
  isComposeTarget.value && (
    (composeManifest.value !== null && !composeManifest.value.exists)
    || hasStarterComposeTemplate.value
  ),
)

const displayedTemplates = computed<StarterTemplate[]>(() => {
  const base = [...(report.value?.recommended_templates ?? [])]
  if (!previewResult.value) return base
  const composePath = composeManifest.value?.compose_file || 'docker-compose.yml'
  const composeIdx = base.findIndex(item => item.path === composePath || item.path === 'docker-compose.yml')
  const composeCard: StarterTemplate = {
    path: composeIdx >= 0 ? base[composeIdx].path : composePath,
    reason: t('Customized First-Deploy Compose manifest (compose_guard compliant)'),
    content: previewResult.value.compose_yaml,
  }
  if (composeIdx >= 0) base[composeIdx] = composeCard
  else base.unshift(composeCard)

  if (previewResult.value.dotenv_example) {
    const envIdx = base.findIndex(item => item.path === '.env.example')
    const envCard: StarterTemplate = {
      path: '.env.example',
      reason: t('Environment variable template (never commit real secrets; fill values in Deployments env_bundle)'),
      content: previewResult.value.dotenv_example,
    }
    if (envIdx >= 0) base[envIdx] = envCard
    else base.splice(Math.min(1, base.length), 0, envCard)
  }
  return base
})

function syncDependencyDraftFromCatalog(items: DetectedDependencyOption[], forceReset = false) {
  const scopeKey = `${props.projectId}:${props.sourceSnapshotId ?? ''}`
  const shouldInit = forceReset || depDraftInitScope.value !== scopeKey
  const next: Record<string, DependencyDraftItem> = shouldInit ? {} : { ...depDraft.value }
  for (const dep of items) {
    const existing = next[dep.kind]
    if (!existing) {
      next[dep.kind] = {
        enabled: Boolean(dep.detected),
        mode: 'COMPOSE',
        service_name: dep.default_service_name,
        image: dep.default_image,
      }
    }
  }
  depDraft.value = next
  if (shouldInit) {
    depDraftInitScope.value = scopeKey
    const appSvc = composeManifest.value?.services.find(s => !s.is_infra)?.name
    previewEntryService.value = selectedEnvironment.value?.entry_service || appSvc || 'backend'
    previewPort.value = selectedEnvironment.value?.container_port || 8000
    previewProtectionLevel.value = selectedEnvironment.value?.protection_level || 'STANDARD'
  }
}

function getDepDraft(dep: DetectedDependencyOption): DependencyDraftItem {
  if (!depDraft.value[dep.kind]) {
    depDraft.value[dep.kind] = {
      enabled: Boolean(dep.detected),
      mode: 'COMPOSE',
      service_name: dep.default_service_name,
      image: dep.default_image,
    }
  }
  return depDraft.value[dep.kind]
}

async function generateStarterPreview() {
  previewBusy.value = true
  previewError.value = undefined
  try {
    const selections: StarterDependencySelection[] = []
    for (const dep of catalogDependencies.value) {
      const state = depDraft.value[dep.kind]
      if (!state?.enabled) continue
      if (state.mode === 'EXTERNAL') {
        selections.push({ kind: dep.kind, mode: 'EXTERNAL' })
      } else {
        selections.push({
          kind: dep.kind,
          mode: 'COMPOSE',
          service_name: state.service_name.trim() || dep.default_service_name,
          image: state.image.trim() || dep.default_image,
        })
      }
    }
    const reqBody: StarterComposePreviewRequest = {
      entry_service: previewEntryService.value.trim() || 'backend',
      port: Number(previewPort.value) || 8000,
      protection_level: previewProtectionLevel.value,
      dependencies: selections,
    }
    const res = await api.json<StarterComposePreviewResponse>(
      `${projectPath(props.projectId)}/starter-compose-preview`,
      { method: 'POST', body: reqBody },
    )
    if (res && typeof res.compose_yaml === 'string') {
      previewResult.value = {
        compose_yaml: res.compose_yaml,
        dotenv_example: typeof res.dotenv_example === 'string' ? res.dotenv_example : '',
        env_bundle_required_keys: Array.isArray(res.env_bundle_required_keys) ? res.env_bundle_required_keys : [],
      }
    }
  } catch (cause) {
    previewError.value = cause instanceof ApiError
      ? cause
      : new ApiError(0, 'CLIENT_ERROR', cause instanceof Error ? cause.message : typeof cause === 'string' ? cause : '')
  } finally {
    previewBusy.value = false
  }
}

const overallTagType = computed(() => {
  if (!report.value) return 'info'
  if (report.value.overall_status === 'READY') return 'success'
  if (report.value.overall_status === 'NEEDS_ATTENTION') return 'warning'
  return 'danger'
})

const aiPrompt = computed(() => {
  const name = props.projectName || props.projectId
  const snapArg = props.sourceSnapshotId ? `, source_snapshot_id="${props.sourceSnapshotId}"` : ''
  return [
    `Use the agentopsflow-onboarding skill to check and onboard project "${name}" (${props.projectId}).`,
    `Call get_project_readiness(project_id="${props.projectId}", target="${target.value}", enable_eval=${enableEval.value}, enable_repair=${enableRepair.value}${snapArg}).`,
    `Ask non-sensitive missing inputs in chat, list every missing_sensitive_items entry with its console path (never ask for plaintext secrets), prepare local repository gaps for review, and trigger CI once ready.`,
  ].join(' ')
})

async function loadComposeManifest(signal?: AbortSignal, force = false) {
  if (!isComposeTarget.value) {
    composeManifest.value = null
    return
  }
  const envCompose = selectedEnvironment.value?.compose_file || 'docker-compose.yml'
  const scopeKey = `${props.projectId}:${props.sourceSnapshotId ?? ''}:${envCompose}`
  if (!force && composeManifestScopeLoaded.value === scopeKey) return
  try {
    const mqs = new URLSearchParams()
    if (envCompose !== 'docker-compose.yml') mqs.set('compose_file', envCompose)
    if (props.sourceSnapshotId) mqs.set('source_snapshot_id', props.sourceSnapshotId)
    const suffix = mqs.toString() ? `?${mqs.toString()}` : ''
    const mData = await api.json<ComposeManifestServicesResponse>(
      `${projectPath(props.projectId)}/compose-manifest-services${suffix}`,
      signal ? { signal } : undefined,
    )
    if (signal?.aborted) return
    composeManifestScopeLoaded.value = scopeKey
    if (
      mData
      && typeof mData === 'object'
      && Array.isArray(mData.services)
      && Array.isArray(mData.detected_dependencies)
    ) {
      composeManifest.value = {
        compose_file: typeof mData.compose_file === 'string' ? mData.compose_file : envCompose,
        exists: Boolean(mData.exists),
        services: mData.services,
        available_profiles: Array.isArray(mData.available_profiles) ? mData.available_profiles : [],
        detected_dependencies: mData.detected_dependencies,
      }
      syncDependencyDraftFromCatalog(catalogDependencies.value)
    } else {
      composeManifest.value = null
      syncDependencyDraftFromCatalog(DEFAULT_DEPENDENCY_CATALOG)
    }
  } catch {
    if (signal?.aborted) return
    composeManifestScopeLoaded.value = scopeKey
    composeManifest.value = null
    syncDependencyDraftFromCatalog(DEFAULT_DEPENDENCY_CATALOG)
  }
}

function onTemplatesToggle(event: Event) {
  const details = event.target as HTMLDetailsElement | null
  const isOpen = Boolean(details?.open)
  customizerExpanded.value = isOpen
  if (isOpen && isComposeTarget.value) {
    void loadComposeManifest()
  }
}

async function loadReadiness(forceManifest = false) {
  loadController?.abort()
  const controller = new AbortController()
  loadController = controller
  const seq = ++loadSeq
  busy.value = true
  loadError.value = undefined
  try {
    const qs = new URLSearchParams({
      target: target.value,
      enable_eval: String(enableEval.value),
      enable_repair: String(enableRepair.value),
      include_templates: 'true',
    })
    if (selectedEnvId.value) qs.set('environment_id', selectedEnvId.value)
    if (props.sourceSnapshotId) qs.set('source_snapshot_id', props.sourceSnapshotId)
    const data = await api.json<ProjectReadinessView>(
      `${projectPath(props.projectId)}/readiness?${qs.toString()}`,
      { signal: controller.signal },
    )
    if (controller.signal.aborted || seq !== loadSeq) return
    report.value = data && data.summary && Array.isArray(data.checks) ? data : null

    if (isComposeTarget.value && (hasStarterComposeTemplate.value || customizerExpanded.value)) {
      await loadComposeManifest(controller.signal, forceManifest)
    } else if (!isComposeTarget.value) {
      composeManifest.value = null
    }
  } catch (cause) {
    if (controller.signal.aborted || seq !== loadSeq) return
    loadError.value = cause instanceof ApiError
      ? cause
      : new ApiError(0, 'CLIENT_ERROR', cause instanceof Error ? cause.message : typeof cause === 'string' ? cause : '')
  } finally {
    if (seq === loadSeq) busy.value = false
  }
}

watch(() => props.projectId, () => {
  previewResult.value = null
  previewError.value = undefined
  composeManifest.value = null
  composeManifestScopeLoaded.value = ''
  customizerExpanded.value = false
  depDraftInitScope.value = ''
  void loadReadiness()
})

watch(selectedEnvId, () => {
  if (selectedEnvironment.value) {
    if (selectedEnvironment.value.entry_service) previewEntryService.value = selectedEnvironment.value.entry_service
    if (selectedEnvironment.value.container_port) previewPort.value = selectedEnvironment.value.container_port
    if (selectedEnvironment.value.protection_level) previewProtectionLevel.value = selectedEnvironment.value.protection_level
  }
})

watch(target, () => {
  selectedEnvId.value = ''
})

watch([target, enableEval, enableRepair, selectedEnvId, () => props.sourceSnapshotId], () => {
  void loadReadiness()
})

onMounted(() => {
  void loadReadiness()
})

onBeforeUnmount(() => {
  loadController?.abort()
  loadController = null
})

async function copyText(key: string, text: string) {
  try {
    await navigator.clipboard.writeText(text)
    copiedKey.value = key
    setTimeout(() => {
      if (copiedKey.value === key) copiedKey.value = ''
    }, 1800)
  } catch {
    copiedKey.value = ''
  }
}

function go(path: string | null) {
  if (path) void router.push(path)
}

function statusTagType(status: 'PASS' | 'WARNING' | 'BLOCKED') {
  if (status === 'PASS') return 'success'
  if (status === 'WARNING') return 'warning'
  return 'danger'
}
</script>

<template>
  <section class="panel" data-testid="readiness-panel" v-loading="busy && !report">
    <div class="section-head">
      <div>
        <h2>{{ t('CI/CD Onboarding Readiness') }}</h2>
        <p class="meta">
          {{ t('Deterministic pre-flight check for first-time CI/CD, compose_guard compliance, missing sensitive env keys, and opt-in Eval/Repair switches.') }}
        </p>
      </div>
      <div class="toolbar">
        <el-button size="small" @click="copyText('ai-prompt', aiPrompt)">
          <ClipboardCopy :size="14" />{{ copiedKey === 'ai-prompt' ? t('Copied') : t('Copy AI Onboarding Prompt') }}
        </el-button>
        <el-button size="small" :loading="busy" @click="loadReadiness(true)">
          <RefreshCw v-if="!busy" :size="14" />{{ t('Re-check') }}
        </el-button>
      </div>
    </div>

    <div class="readiness-controls section-gap">
      <label class="control-item">
        <span class="meta">{{ t('Target Stage') }}</span>
        <el-select v-model="target" size="small" data-testid="readiness-target">
          <el-option value="ci_only" :label="t('CI Only (No Docker)')" />
          <el-option value="cd_local_compose" :label="t('CI + Local Compose CD')" />
          <el-option value="cd_remote_ssh" :label="t('CI + Remote SSH Compose CD')" />
        </el-select>
      </label>
      <label v-if="target !== 'ci_only' && (environments?.length ?? 0) > 0" class="control-item">
        <span class="meta">{{ t('Target Environment') }}</span>
        <el-select v-model="selectedEnvId" size="small" clearable :placeholder="t('Auto-select')">
          <el-option v-for="env in environments" :key="env.id" :value="env.id" :label="`${env.name} (${env.target_type})`" />
        </el-select>
      </label>
      <label class="switch-item">
        <el-switch v-model="enableEval" size="small" data-testid="readiness-eval-switch" />
        <span>{{ t('Enable Evaluation Agent') }}</span>
      </label>
      <label class="switch-item">
        <el-switch v-model="enableRepair" size="small" data-testid="readiness-repair-switch" />
        <span>{{ t('Enable Repair Agent (Bounded 1-Pass)') }}</span>
      </label>
    </div>

    <Failure :error="loadError" />

    <div v-if="report" class="readiness-body" :class="{ 'is-refreshing': busy }">
      <div class="badge-row section-gap">
        <el-tag :type="overallTagType" effect="dark" data-testid="readiness-overall-status">
          {{ t(report.overall_status) }}
        </el-tag>
        <el-tag
          size="small"
          effect="plain"
          :type="report.repo_scan_status === 'HOST_NOT_ALLOWED' || report.repo_scan_status === 'AUTH_REQUIRED' ? 'danger' : 'info'"
          data-testid="readiness-scan-status"
        >
          {{ t(report.repo_scan_status) }}
        </el-tag>
        <el-button
          v-if="report.repo_scan_status === 'HOST_NOT_ALLOWED'"
          size="small"
          link
          type="primary"
          data-testid="readiness-open-git-settings"
          @click="go('/settings?section=git')"
        >
          {{ t('Settings -> Git & Network') }} →
        </el-button>
        <el-tag type="success" size="small">{{ t('Passed') }} · {{ report.summary.passed }}</el-tag>
        <el-tag v-if="report.summary.warnings" type="warning" size="small">{{ t('Warnings') }} · {{ report.summary.warnings }}</el-tag>
        <el-tag v-if="report.summary.blocked" type="danger" size="small">{{ t('Blocked') }} · {{ report.summary.blocked }}</el-tag>
        <span class="meta">
          {{ t('Agent Auto-Fix') }}: {{ report.summary.agent_auto_fix_count }} ·
          {{ t('Chat Confirm') }}: {{ report.summary.user_input_count }} ·
          {{ t('Console Action') }}: {{ report.summary.user_ui_action_count }}
        </span>
      </div>

      <div v-if="report.state_profile" class="badge-row section-gap" data-testid="readiness-state-profile">
        <el-tag size="small" effect="plain" type="info">
          {{ t('State Topology') }}: {{ t(report.state_profile.topology) }}
        </el-tag>
        <el-tag v-for="eng in report.state_profile.embedded_engines" :key="'emb-' + eng" size="small" type="warning" effect="plain">
          {{ t('Embedded') }}: {{ eng }}
        </el-tag>
        <el-tag v-for="eng in report.state_profile.external_engines" :key="'ext-' + eng" size="small" type="success" effect="plain">
          {{ t('External') }}: {{ eng }}
        </el-tag>
        <el-tag v-for="tool in report.state_profile.migration_tools" :key="'mig-' + tool" size="small" effect="plain">
          {{ t('Migration Tool') }}: {{ tool }}
        </el-tag>
        <el-tag v-if="report.state_profile.cross_engine_upgrade_detected" size="small" type="warning">
          {{ t('Cross-Engine Upgrade') }}: {{ report.state_profile.cross_engine_pair }}
        </el-tag>
        <el-tag v-if="report.state_profile.heavy_asset_signals.length" size="small" type="info" effect="plain">
          {{ t('Heavy Local Assets Detected') }}
        </el-tag>
      </div>

      <div
        v-if="report.missing_sensitive_items.length"
        class="sensitive-callout section-gap"
        data-testid="readiness-sensitive-box"
      >
        <div class="callout-head">
          <ShieldAlert :size="16" />
          <strong>{{ t('Missing Sensitive Credentials & Secrets (Configure in Console — Never Paste in Chat)') }}</strong>
        </div>
        <ul class="sensitive-list">
          <li v-for="item in report.missing_sensitive_items" :key="item.id" class="sensitive-item">
            <div>
              <strong>{{ item.title }}</strong>
              <el-tag v-for="k in item.missing_keys" :key="k" size="small" type="danger" class="key-tag"><code>{{ k }}</code></el-tag>
              <p class="meta">{{ item.instruction }}</p>
            </div>
            <el-button size="small" type="primary" plain @click="go(item.console_path)">
              <ExternalLink :size="13" />{{ t('Open Console Page') }}
            </el-button>
          </li>
        </ul>
      </div>

      <div class="checks-list section-gap">
        <div v-for="chk in report.checks" :key="chk.id" class="check-row" :data-testid="`readiness-check-${chk.id}`">
          <div class="check-main">
            <div class="badge-row">
              <CheckCircle2 v-if="chk.status === 'PASS'" :size="15" class="pass-icon" />
              <Wrench v-else-if="chk.action_owner === 'AGENT_AUTO_FIX'" :size="15" class="warn-icon" />
              <ShieldAlert v-else :size="15" class="block-icon" />
              <strong>{{ chk.title }}</strong>
              <el-tag size="small" :type="statusTagType(chk.status)">{{ chk.status }}</el-tag>
              <el-tag v-if="chk.action_owner !== 'NONE'" size="small" type="info">{{ t(chk.action_owner) }}</el-tag>
            </div>
            <p class="meta">{{ chk.summary }}</p>
            <p v-if="chk.console_action && chk.status !== 'PASS'" class="meta action-hint">{{ chk.console_action }}</p>
          </div>
          <el-button
            v-if="chk.console_path && chk.status !== 'PASS'"
            size="small"
            link
            type="primary"
            @click="go(chk.console_path)"
          >
            {{ t('Configure') }} →
          </el-button>
        </div>
      </div>

      <details
        v-if="displayedTemplates.length || isComposeTarget"
        :open="shouldAutoOpenTemplates || undefined"
        class="section-gap"
        data-testid="readiness-templates"
        @toggle="onTemplatesToggle"
      >
        <summary>
          {{ displayedTemplates.length
            ? `${t('Recommended Starter Templates')} (${displayedTemplates.length})`
            : t('First-Deploy Dependencies & Versions') }}
          <span v-if="displayedTemplates.length && isComposeTarget" class="meta"> · {{ t('First-Deploy Dependencies & Versions') }}</span>
        </summary>

        <div
          v-if="showComposeCustomizer"
          class="compose-customizer section-gap"
          data-testid="starter-compose-customizer"
        >
          <div class="section-head">
            <div>
              <h3 class="customizer-title">
                <Sparkles :size="15" />{{ t('First-Deploy Dependencies & Versions') }}
              </h3>
              <p class="meta">
                {{ t('Select infrastructure dependencies for your first deployment, choose Compose container vs external cloud URL, and customize image version tags or @sha256 digests.') }}
              </p>
            </div>
            <el-button
              type="primary"
              size="small"
              :loading="previewBusy"
              data-testid="preview-starter-compose-btn"
              @click="generateStarterPreview"
            >
              {{ t('Generate Custom Compose & .env Template') }}
            </el-button>
          </div>

          <div class="customizer-base-row">
            <label class="control-item">
              <span class="meta">{{ t('Entry Service') }}</span>
              <el-input v-model="previewEntryService" size="small" style="width: 130px" data-testid="starter-entry-service-input" />
            </label>
            <label class="control-item">
              <span class="meta">{{ t('Container Port') }}</span>
              <el-input-number v-model="previewPort" size="small" :min="1" :max="65535" data-testid="starter-port-input" />
            </label>
            <label class="control-item">
              <span class="meta">{{ t('Protection Level') }}</span>
              <el-select v-model="previewProtectionLevel" size="small" style="width: 155px" data-testid="starter-protection-select">
                <el-option value="STANDARD" :label="t('STANDARD')" />
                <el-option value="PROTECTED" :label="t('PROTECTED')" />
              </el-select>
            </label>
          </div>

          <el-alert
            v-if="previewProtectionLevel === 'PROTECTED'"
            type="warning"
            :closable="false"
            show-icon
            data-testid="starter-protected-digest-hint"
            :title="t('PROTECTED mode requires digest-locked @sha256:<64-hex> image references on every Compose dependency.')"
          />

          <div class="dep-catalog-grid">
            <div
              v-for="dep in catalogDependencies"
              :key="dep.kind"
              class="dep-card"
              :class="{ 'is-selected': getDepDraft(dep).enabled }"
              :data-testid="`dep-card-${dep.kind}`"
            >
              <div class="dep-card-head">
                <el-checkbox
                  v-model="getDepDraft(dep).enabled"
                  :data-testid="`dep-toggle-${dep.kind}`"
                >
                  <strong>{{ dep.label }}</strong>
                </el-checkbox>
                <div class="badge-row">
                  <el-tag
                    v-if="dep.detected"
                    size="small"
                    type="success"
                    effect="plain"
                    :data-testid="`dep-detected-badge-${dep.kind}`"
                  >
                    {{ dep.detected_from ? t('Detected in {source}').replace('{source}', dep.detected_from) : t('Detected in project') }}
                  </el-tag>
                  <code v-for="ek in dep.env_keys" :key="ek" class="dep-env-code">{{ ek }}</code>
                </div>
              </div>

              <div v-if="getDepDraft(dep).enabled" class="dep-card-config">
                <div class="dep-mode-row" role="radiogroup" :data-testid="`dep-mode-${dep.kind}`">
                  <el-button
                    size="small"
                    :type="getDepDraft(dep).mode === 'COMPOSE' ? 'primary' : 'default'"
                    :plain="getDepDraft(dep).mode !== 'COMPOSE'"
                    :data-testid="`dep-mode-compose-${dep.kind}`"
                    @click="getDepDraft(dep).mode = 'COMPOSE'"
                  >
                    {{ t('Run in Compose (Auto-create volume & healthcheck)') }}
                  </el-button>
                  <el-button
                    size="small"
                    :type="getDepDraft(dep).mode === 'EXTERNAL' ? 'primary' : 'default'"
                    :plain="getDepDraft(dep).mode !== 'EXTERNAL'"
                    :data-testid="`dep-mode-external-${dep.kind}`"
                    @click="getDepDraft(dep).mode = 'EXTERNAL'"
                  >
                    {{ t('Use External / Cloud Service (env_bundle URL only)') }}
                  </el-button>
                </div>

                <div v-if="getDepDraft(dep).mode === 'COMPOSE'" class="dep-version-box">
                  <label class="dep-image-label">
                    <span class="meta">{{ t('Version / Image') }}</span>
                    <el-input
                      v-model="getDepDraft(dep).image"
                      size="small"
                      :placeholder="dep.default_image"
                      :data-testid="`dep-image-input-${dep.kind}`"
                    />
                  </label>
                  <div v-if="dep.recommended_images.length" class="dep-presets">
                    <span class="meta">{{ t('Presets') }}:</span>
                    <button
                      v-for="img in dep.recommended_images"
                      :key="img"
                      type="button"
                      class="preset-chip"
                      :class="{ active: getDepDraft(dep).image === img }"
                      :data-testid="`dep-preset-${dep.kind}-${img}`"
                      @click="getDepDraft(dep).image = img"
                    >
                      {{ img }}
                    </button>
                  </div>
                </div>
              </div>
            </div>
          </div>

          <Failure :error="previewError" />

          <div
            v-if="previewResult?.env_bundle_required_keys.length"
            class="env-required-bar"
            data-testid="starter-env-bundle-keys"
          >
            <span class="meta">{{ t('Required env_bundle secret keys in Deployments') }}:</span>
            <el-tag
              v-for="reqKey in previewResult.env_bundle_required_keys"
              :key="reqKey"
              size="small"
              type="warning"
              effect="plain"
            >
              <code>{{ reqKey }}</code>
            </el-tag>
          </div>
        </div>

        <div v-if="displayedTemplates.length" class="template-stack section-gap">
          <div v-for="tpl in displayedTemplates" :key="tpl.path" class="template-card" :data-testid="`template-card-${tpl.path}`">
            <div class="section-head">
              <div>
                <code>{{ tpl.path }}</code>
                <span class="meta"> · {{ tpl.reason }}</span>
              </div>
              <el-button size="small" @click="copyText(tpl.path, tpl.content)">
                <ClipboardCopy :size="13" />{{ copiedKey === tpl.path ? t('Copied') : t('Copy') }}
              </el-button>
            </div>
            <pre class="template-code">{{ tpl.content }}</pre>
          </div>
        </div>
      </details>
    </div>
  </section>
</template>

<style scoped>
.readiness-controls { display: flex; flex-wrap: wrap; align-items: center; gap: 12px 16px; }
.control-item { display: inline-flex; flex-wrap: wrap; align-items: center; gap: 8px; min-height: var(--el-component-size-small); }
.control-item .meta { white-space: nowrap; }
.switch-item { display: inline-flex; align-items: center; gap: 6px; min-height: var(--el-component-size-small); font-size: 13px; cursor: pointer; white-space: nowrap; }
.readiness-body { transition: opacity .16s var(--ease); }
.readiness-body.is-refreshing { opacity: .68; }
.sensitive-callout {
  border: 1px solid color-mix(in srgb, var(--warning) 36%, transparent);
  background: var(--warning-bg);
  border-radius: 10px;
  padding: 12px 14px;
}
.callout-head { display: flex; align-items: center; gap: 8px; color: var(--warning); margin-bottom: 8px; }
.sensitive-list { list-style: none; margin: 0; padding: 0; display: grid; gap: 10px; }
.sensitive-item { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; }
.sensitive-item > div { flex: 1 1 260px; min-width: 0; }
.key-tag { margin-left: 6px; }
.checks-list { display: grid; gap: 8px; }
.check-row {
  display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-start; gap: 10px 12px;
  padding: 10px 12px; border: 1px solid var(--border); border-radius: 8px;
}
.check-main { display: grid; gap: 4px; flex: 1 1 280px; min-width: 0; }
.action-hint { color: var(--accent); }
.pass-icon { color: var(--success); }
.warn-icon { color: var(--warning); }
.block-icon { color: var(--danger); }
.template-stack { display: grid; gap: 12px; }
.template-card { border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; }
.compose-customizer {
  display: grid; gap: 12px; padding: 12px 14px;
  border: 1px solid color-mix(in srgb, var(--accent) 30%, var(--border));
  border-radius: 10px; background: var(--subtle);
}
.customizer-title { display: inline-flex; align-items: center; gap: 6px; font-size: 14px; margin: 0; }
.customizer-base-row { display: flex; flex-wrap: wrap; align-items: center; gap: 10px 14px; }
.dep-catalog-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(290px, 1fr)); gap: 10px; align-items: stretch; }
.dep-card {
  display: flex; flex-direction: column; gap: 8px; padding: 10px 12px;
  border: 1px solid var(--border); border-radius: 8px; background: var(--surface);
}
.dep-card.is-selected { border-color: color-mix(in srgb, var(--accent) 45%, var(--border)); }
.dep-card-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; }
.dep-env-code { font-size: 11px; padding: 1px 5px; border-radius: 4px; background: var(--subtle); border: 1px solid var(--border); }
.dep-card-config { display: grid; gap: 8px; padding-top: 4px; border-top: 1px dashed var(--border); }
.dep-mode-row { display: flex; flex-wrap: wrap; gap: 6px; }
.dep-version-box { display: grid; gap: 6px; }
.dep-image-label { display: grid; gap: 4px; }
.dep-presets { display: flex; flex-wrap: wrap; align-items: center; gap: 5px; }
.preset-chip {
  padding: 2px 7px; border-radius: 999px; font-size: 11.5px; font-family: var(--mono);
  border: 1px solid var(--border); background: var(--subtle); color: var(--text); cursor: pointer;
}
.preset-chip.active { border-color: var(--accent); background: var(--active); color: var(--accent); font-weight: 600; }
.env-required-bar { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.template-code {
  margin: 8px 0 0; padding: 10px; border-radius: 6px;
  background: var(--subtle);
  border: 1px solid var(--border);
  font-size: 12px; overflow-x: auto; white-space: pre; scrollbar-width: thin;
}
</style>
