<script setup lang="ts">
import { ElInputNumber, ElTable, ElTableColumn } from 'element-plus'
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { useApi, type ApiError } from '../api'
import { useAction } from '../async'
import {
  formatBytes,
  isLocalOnlyProject,
  projectPath,
  runPath,
  stackFields,
  type Blueprint,
  type Branch,
  type Commit,
  type Credential,
  type DeploymentEnvironment,
  type LocalBindingRuntime,
  type Page,
  type Project,
  type ProjectLocalWorkspace,
  type Provider,
  type Run,
  type SourceSnapshot,
  type StackArrayKey,
  type StackProfile,
} from '../contracts'
import { desktopGetStatus, isDesktopRuntime } from '../desktop'
import { t, time } from '../i18n'
import {
  captureLocalProjectSnapshot,
  listProjectSnapshots,
  snapshotShortLabel,
  uploadProjectSnapshot,
} from '../snapshots'
import Failure from '../components/Failure.vue'
import GitSourceFields from '../components/GitSourceFields.vue'
import LocalDevWorkspacePanel from '../components/LocalDevWorkspacePanel.vue'
import ProjectContextDrawer from '../components/ProjectContextDrawer.vue'
import ProjectDeleteDialog from '../components/ProjectDeleteDialog.vue'
import ProjectHeader from '../components/ProjectHeader.vue'
import ProjectReadinessPanel from '../components/ProjectReadinessPanel.vue'
import Status from '../components/Status.vue'
import { useProjectContext } from '../projectContext'
import {
  Archive, ArchiveRestore, Camera, Container, FileCode2, GitBranch, Play, PlugZap,
  RefreshCw, ScanSearch, Trash2, Upload, Workflow,
} from 'lucide-vue-next'

const props = defineProps<{ id: string }>()
const path = projectPath(props.id)
const api = useApi()
const router = useRouter()
const projectContext = useProjectContext()
const info = useAction(), refs = useAction(), profile = useAction(), connection = useAction()
const detect = useAction(), save = useAction(), webhookSave = useAction(), attachSave = useAction(), restoreAction = useAction()
const snapshotList = useAction(), snapshotCapture = useAction(), snapshotUpload = useAction(), snapshotRun = useAction()

const project = ref<Project>(), stack = ref<StackProfile>()
const snapshots = ref<SourceSnapshot[]>([])
const localBindings = ref<LocalBindingRuntime[]>([])
const hasLocalBindings = ref(false), contextDrawerOpen = ref(false), attachOpen = ref(false), deleteOpen = ref(false)
const uploadOpen = ref(false), snapshotRunOpen = ref(false)
const uploadFile = ref<File | null>(null), uploadLabel = ref(''), uploadInputRef = ref<HTMLInputElement>()
const inDesktop = isDesktopRuntime()
const desktopCiRunning = ref(true)

const attachForm = reactive<{ provider: Provider; repository_url: string; default_branch: string; credential_id: string | null }>({
  provider: 'github', repository_url: '', default_branch: 'main', credential_id: null,
})
const snapshotRunForm = reactive({ blueprint_id: '', label: '', run_eval: true })

const localOnly = computed(() => isLocalOnlyProject(project.value))
const showLocalWorkspace = computed(() => localOnly.value || hasLocalBindings.value)
const latestSnapshot = computed(() => snapshots.value[0] ?? null)
const primaryBinding = computed(() =>
  localBindings.value.find(b => b.host_status === 'ONLINE' && !b.root_revoked_at) ?? localBindings.value[0] ?? null,
)
const canCaptureLocal = computed(() =>
  Boolean(localOnly.value && project.value?.status === 'ACTIVE' && primaryBinding.value?.host_status === 'ONLINE' && !primaryBinding.value?.root_revoked_at),
)
const branches = ref<Branch[]>([]), commits = ref<Commit[]>()
const credentials = ref<Credential[]>([]), blueprints = ref<Blueprint[]>([]), environments = ref<DeploymentEnvironment[]>([])
const branch = ref(''), showAllCommits = ref(false)
const reachable = ref<string>(), overrides = ref(false), webhookSaved = ref(false)
const draft = reactive(
  Object.fromEntries(stackFields.map(key => [key, { enabled: false, text: '' }])) as Record<StackArrayKey, { enabled: boolean; text: string }>,
)
const portOverride = reactive({ enabled: false, port: 8080 })
const entryOverride = reactive({ enabled: false, service: '' })
const webhookForm = reactive({
  webhook_credential_id: null as string | null,
  webhook_branch_filter: '',
  webhook_blueprint_id: null as string | null,
  auto_deploy_environment_id: null as string | null,
})
const commitError = ref<ApiError>()
const commitBusy = ref(false)

const isZeroPortOrigin = computed(() =>
  inDesktop || (typeof window !== 'undefined' && window.location.hostname.endsWith('tauri.localhost')),
)
const origin = computed(() => (isZeroPortOrigin.value || typeof window === 'undefined' ? '' : window.location.origin))
const branchOptions = computed(() => [...new Set([project.value?.default_branch ?? '', ...branches.value.map(row => row.name)])].filter(Boolean))

const webhookInfo = computed<{ label: string; url: string; hint: string } | null>(() => {
  if (!origin.value || !project.value?.provider) return null
  switch (project.value.provider) {
    case 'github':
      return {
        label: t('GitHub Webhook URL'),
        url: `${origin.value}/api/v1/webhooks/github/${props.id}`,
        hint: t('Configure HMAC-SHA256 secret (X-Hub-Signature-256) matching the Webhook Secret Credential below.'),
      }
    case 'gitee':
      return {
        label: t('Gitee Webhook URL'),
        url: `${origin.value}/api/v1/webhooks/gitee/${props.id}`,
        hint: t('Configure Gitee WebHook token/signature matching the Webhook Secret Credential below.'),
      }
    case 'gitlab':
      return {
        label: t('GitLab Webhook URL'),
        url: `${origin.value}/api/v1/webhooks/gitlab/${props.id}`,
        hint: t('Configure Secret Token (X-Gitlab-Token) matching the Webhook Secret Credential below. AgentOpsFlow also verifies live branch head before triggering.'),
      }
    case 'gitea':
      return {
        label: t('Gitea Webhook URL'),
        url: `${origin.value}/api/v1/webhooks/gitea/${props.id}`,
        hint: t('Configure HMAC-SHA256 secret (X-Gitea-Signature) matching the Webhook Secret Credential below.'),
      }
    default:
      return null
  }
})

const selectedSnapshotRunBlueprint = computed(() => blueprints.value.find(b => b.id === snapshotRunForm.blueprint_id))
const snapshotRunCanToggleEval = computed(() => {
  const bp = selectedSnapshotRunBlueprint.value
  if (!bp || bp.existing_jenkinsfile_mode !== 'GENERATED') return false
  const configured = Array.isArray(bp.stage_config_json) ? bp.stage_config_json : bp.stage_config_json.stages
  return configured?.some(stage => stage.key === 'eval' && stage.enabled) ?? false
})

watch(branch, async (value, _, cleanup) => {
  const controller = new AbortController()
  cleanup(() => controller.abort())
  showAllCommits.value = false
  commits.value = undefined
  commitError.value = undefined
  if (!value) return
  commitBusy.value = true
  try {
    commits.value = (await api.json<Page<Commit>>(path + '/commits?' + new URLSearchParams({ branch: value, page_size: '20' }), { signal: controller.signal })).items
  } catch (error) {
    if (!controller.signal.aborted) commitError.value = error as ApiError
  } finally { if (!controller.signal.aborted) commitBusy.value = false }
})

function syncWebhookForm(p: Project) {
  webhookForm.webhook_credential_id = p.webhook_credential_id ?? null
  webhookForm.webhook_branch_filter = p.webhook_branch_filter ?? ''
  webhookForm.webhook_blueprint_id = p.webhook_blueprint_id ?? null
  webhookForm.auto_deploy_environment_id = p.auto_deploy_environment_id ?? null
}

function loadStackProfile() {
  return profile.run(async () => {
    const data = await api.json<Partial<StackProfile>>(path + '/stack-profile')
    stack.value = data && data.effective
      ? ({ ...data, overrides: data.overrides ?? {} } as StackProfile)
      : undefined
  })
}

function loadSnapshots() {
  return snapshotList.run(async () => {
    snapshots.value = await listProjectSnapshots(api, props.id)
  })
}

function refreshDesktopCiStatus() {
  if (!inDesktop) return
  void desktopGetStatus().then(status => {
    if (status) desktopCiRunning.value = Boolean(status.ci_stack_running)
  })
}

function openDesktopCiEngine() {
  window.dispatchEvent(new CustomEvent('aof:open-ci-engine'))
}

function scrollToReadinessPanel() {
  const el = document.getElementById('project-readiness-anchor')
  el?.scrollIntoView({ behavior: 'smooth', block: 'start' })
}

onMounted(() => {
  refreshDesktopCiStatus()
  window.addEventListener('aof:ci-status-changed', refreshDesktopCiStatus)
  void info.run(async () => {
    project.value = await api.json<Project>(path)
    projectContext.rememberProject(project.value)
    syncWebhookForm(project.value)
    void loadStackProfile()
    if (isLocalOnlyProject(project.value)) {
      void loadSnapshots()
    } else {
      branch.value = project.value.default_branch ?? ''
      void refs.run(async () => { branches.value = await api.all<Branch>(path + '/branches') })
      void api.json<ProjectLocalWorkspace>(`/local-workspace/projects/${encodeURIComponent(props.id)}/workspace`)
        .then(wsView => {
          localBindings.value = Array.isArray(wsView?.bindings) ? wsView.bindings : []
          hasLocalBindings.value = localBindings.value.length > 0
        })
        .catch(() => {})
    }
  })
  void api.all<Credential>('/credentials').then(rows => { credentials.value = rows }).catch(() => {})
  void api.all<Blueprint>(path + '/pipeline-blueprints').then(rows => { blueprints.value = rows }).catch(() => {})
  void api.all<DeploymentEnvironment>(path + '/environments').then(rows => { environments.value = rows }).catch(() => {})
})

onBeforeUnmount(() => {
  window.removeEventListener('aof:ci-status-changed', refreshDesktopCiStatus)
})

function onLocalWorkspaceLoaded(wsView: ProjectLocalWorkspace) {
  localBindings.value = Array.isArray(wsView?.bindings) ? wsView.bindings : []
  hasLocalBindings.value = localBindings.value.length > 0
}

function restoreArchivedProject() {
  if (!project.value) return
  return restoreAction.run(async () => {
    project.value = await api.json<Project>(path, {
      method: 'PATCH',
      body: { version_no: project.value!.version_no, status: 'ACTIVE' },
    })
    projectContext.rememberProject(project.value)
  })
}

function onProjectDeleted() {
  void router.push('/projects')
}

function openAttachDialog() {
  attachSave.error.value = undefined
  attachOpen.value = true
}

function attachGitRepo() {
  return attachSave.run(async () => {
    if (!project.value) return
    project.value = await api.json<Project>(path + '/attach-git', {
      method: 'POST',
      body: {
        version_no: project.value.version_no,
        provider: attachForm.provider,
        repository_url: attachForm.repository_url.trim(),
        default_branch: attachForm.default_branch.trim() || 'main',
        credential_id: attachForm.provider === 'local' ? null : (attachForm.credential_id || null),
      },
    })
    projectContext.rememberProject(project.value)
    attachOpen.value = false
    branch.value = project.value.default_branch ?? ''
    void refs.run(async () => { branches.value = await api.all<Branch>(path + '/branches') })
    void loadStackProfile()
  })
}

function testConnection() {
  return connection.run(async () => {
    reachable.value = undefined
    const result = await api.json<{ reachable: true; checked_at: string }>(path + '/test-connection', { method: 'POST', body: {} })
    reachable.value = result.checked_at
  })
}

function detectStack(snapshotId?: string) {
  return detect.run(async () => {
    const current = await api.json<Project>(path)
    project.value = current
    const body = isLocalOnlyProject(current)
      ? { version_no: current.version_no, source_snapshot_id: snapshotId ?? latestSnapshot.value?.id ?? undefined }
      : { version_no: current.version_no, branch: branch.value || undefined }
    const data = await api.json<Partial<StackProfile>>(path + '/detect-stack', { method: 'POST', body })
    if (data && data.effective) stack.value = data as StackProfile
    if (typeof data?.version_no === 'number' && project.value) {
      project.value = { ...project.value, version_no: data.version_no }
      projectContext.rememberProject(project.value)
    }
  })
}

function captureLocalSnapshot() {
  return snapshotCapture.run(async () => {
    const captured = await captureLocalProjectSnapshot(api, props.id, {
      bindingId: primaryBinding.value?.binding.id ?? null,
    })
    snapshots.value = [captured, ...snapshots.value.filter(s => s.id !== captured.id)]
    await detectStack(captured.id).catch(() => {})
  })
}

function openUploadDialog() {
  uploadFile.value = null
  uploadLabel.value = ''
  snapshotUpload.error.value = undefined
  if (uploadInputRef.value) uploadInputRef.value.value = ''
  uploadOpen.value = true
}

function onUploadFileChange(event: Event) {
  const input = event.target as HTMLInputElement
  uploadFile.value = input.files?.[0] ?? null
}

function submitUploadSnapshot() {
  if (!uploadFile.value) return
  return snapshotUpload.run(async () => {
    const uploaded = await uploadProjectSnapshot(api, props.id, uploadFile.value!, {
      label: uploadLabel.value,
    })
    snapshots.value = [uploaded, ...snapshots.value.filter(s => s.id !== uploaded.id)]
    uploadOpen.value = false
    uploadFile.value = null
    uploadLabel.value = ''
    await detectStack(uploaded.id).catch(() => {})
  })
}

function openSnapshotRunModal() {
  snapshotRunForm.blueprint_id = blueprints.value[0]?.id ?? ''
  snapshotRunForm.label = ''
  snapshotRunForm.run_eval = true
  snapshotRun.error.value = undefined
  snapshotRunOpen.value = true
}

function goPipelineDesignerFromModal() {
  snapshotRunOpen.value = false
  void router.push(path + '/pipeline')
}

async function captureSnapshotOnlyFromModal() {
  await captureLocalSnapshot()
  if (!snapshotCapture.error.value) {
    snapshotRunOpen.value = false
  }
}

function executeCaptureAndRun() {
  if (!snapshotRunForm.blueprint_id) return
  return snapshotRun.run(async () => {
    const captured = await captureLocalProjectSnapshot(api, props.id, {
      bindingId: primaryBinding.value?.binding.id ?? null,
      label: snapshotRunForm.label,
    })
    snapshots.value = [captured, ...snapshots.value.filter(s => s.id !== captured.id)]
    const body: Record<string, unknown> = {
      blueprint_id: snapshotRunForm.blueprint_id,
      source_snapshot_id: captured.id,
      ...(snapshotRunCanToggleEval.value && !snapshotRunForm.run_eval ? { run_eval: false } : {}),
    }
    const run = await api.json<Run>(path + '/runs', {
      method: 'POST',
      body,
      idempotencyKey: crypto.randomUUID(),
    })
    snapshotRunOpen.value = false
    await router.push(runPath(run.id))
  })
}

function edit() {
  for (const key of stackFields) {
    const value = stack.value?.overrides[key]
    Object.assign(draft[key], { enabled: value !== undefined, text: value?.join(', ') ?? '' })
  }
  portOverride.enabled = stack.value?.overrides.container_port !== undefined
  portOverride.port = stack.value?.overrides.container_port ?? stack.value?.effective.container_port ?? 8080
  entryOverride.enabled = stack.value?.overrides.entry_service !== undefined
  entryOverride.service = stack.value?.overrides.entry_service ?? stack.value?.effective.entry_service ?? ''
  save.error.value = undefined
  overrides.value = true
}

function saveOverrides() {
  return save.run(async () => {
    if (!stack.value) return
    const changes: Record<string, unknown> = Object.fromEntries(
      stackFields
        .filter(key => draft[key].enabled)
        .map(key => [key, draft[key].text.split(',').map(value => value.trim()).filter(Boolean)]),
    )
    if (portOverride.enabled) changes.container_port = Number(portOverride.port)
    if (entryOverride.enabled && entryOverride.service.trim()) changes.entry_service = entryOverride.service.trim()
    stack.value = await api.json<StackProfile>(path + '/stack-profile', {
      method: 'PUT', body: { version_no: stack.value.version_no, overrides: changes },
    })
    if (project.value && typeof stack.value.version_no === 'number') {
      project.value = { ...project.value, version_no: stack.value.version_no }
      projectContext.rememberProject(project.value)
    }
    overrides.value = false
  })
}

function saveWebhookSettings() {
  return webhookSave.run(async () => {
    const current = await api.json<Project>(path)
    webhookSaved.value = false
    project.value = await api.json<Project>(path, {
      method: 'PATCH',
      body: {
        version_no: current.version_no,
        webhook_credential_id: webhookForm.webhook_credential_id || null,
        webhook_branch_filter: webhookForm.webhook_branch_filter.trim() || null,
        webhook_blueprint_id: webhookForm.webhook_blueprint_id || null,
        auto_deploy_environment_id: webhookForm.auto_deploy_environment_id || null,
      },
    })
    syncWebhookForm(project.value)
    if (stack.value) stack.value.version_no = project.value.version_no
    webhookSaved.value = true
  })
}
</script>

<template>
  <section class="page">
    <ProjectHeader :project-id="id" :project-name="project?.name" section="overview" fallback-title="Project Overview">
      <template #actions>
        <el-button
          v-if="project?.status === 'ARCHIVED'"
          type="primary"
          size="small"
          :loading="restoreAction.busy.value"
          @click="restoreArchivedProject"
        >
          <ArchiveRestore v-if="!restoreAction.busy.value" :size="14" />{{ t('Restore Project') }}
        </el-button>
        <el-button
          v-if="project"
          type="danger"
          plain
          size="small"
          @click="deleteOpen = true"
        >
          <Trash2 :size="14" />{{ t('Delete Project') }}
        </el-button>
      </template>
    </ProjectHeader>

    <el-alert
      v-if="project?.status === 'ARCHIVED'"
      type="warning"
      :closable="false"
      show-icon
      :title="t('This project is archived (read-only). Restore it to resume operations.')"
    />
    <Failure :error="restoreAction.error.value" />

    <LocalDevWorkspacePanel
      v-if="showLocalWorkspace"
      :project-id="id"
      :is-archived="project?.status === 'ARCHIVED'"
      :show-snapshot-cta="localOnly"
      @loaded="onLocalWorkspaceLoaded"
      @snapshot-run-ci="openSnapshotRunModal"
      @open-readiness="scrollToReadinessPanel"
    />

    <!-- Source & Snapshots (LOCAL_ONLY) or Repository (GIT_BOUND) -->
    <section
      class="panel"
      :data-testid="localOnly ? 'source-snapshots-card' : 'git-repository-card'"
      v-loading="info.busy.value && !project"
    >
      <div class="section-head">
        <h2>{{ t(localOnly ? 'Source & Snapshots' : 'Repository') }}</h2>
        <div class="toolbar">
          <el-button v-if="!showLocalWorkspace" size="small" @click="contextDrawerOpen = true">
            <FileCode2 :size="15" />{{ t('Project Context') }}
          </el-button>
          <el-button
            v-if="localOnly && inDesktop && !desktopCiRunning && project?.status === 'ACTIVE'"
            size="small"
            type="warning"
            plain
            data-testid="start-builtin-ci-engine-btn"
            @click="openDesktopCiEngine"
          >
            <Container :size="14" />{{ t('Start Built-in CI Engine') }}
          </el-button>
          <el-button
            v-if="localOnly"
            size="small"
            plain
            data-testid="attach-git-btn"
            :disabled="!project || project.status === 'ARCHIVED'"
            @click="openAttachDialog"
          >
            <GitBranch :size="15" />{{ t('Attach Git Repository') }}
          </el-button>
          <el-button
            v-else
            :disabled="!project || project.status === 'ARCHIVED'"
            :loading="connection.busy.value"
            @click="testConnection"
          >
            <PlugZap v-if="!connection.busy.value" :size="16" />{{ t('Test Connection') }}
          </el-button>
        </div>
      </div>

      <Failure :error="info.error.value || connection.error.value || snapshotList.error.value || snapshotCapture.error.value" />

      <template v-if="project">
        <div v-if="localOnly" class="form-stack">
          <div class="badge-row">
            <Status :value="project.status" />
            <el-tag size="small">{{ t('LOCAL_ONLY') }}</el-tag>
            <code>{{ project.slug }}</code>
            <el-tag
              v-if="primaryBinding"
              size="small"
              :type="primaryBinding.host_status === 'ONLINE' && !primaryBinding.root_revoked_at ? 'success' : 'warning'"
              effect="plain"
            >
              {{ primaryBinding.host_name }} ({{ t(primaryBinding.host_status) }}) · {{ primaryBinding.root_display_label }}/{{ primaryBinding.binding.relative_path }}
            </el-tag>
          </div>

          <div v-if="latestSnapshot" class="snapshot-pill" data-testid="latest-snapshot-pill">
            <Archive :size="16" />
            <strong>{{ snapshotShortLabel(latestSnapshot) }}</strong>
            <el-tag size="small" effect="plain">{{ t(latestSnapshot.origin) }}</el-tag>
            <span class="meta">{{ time(latestSnapshot.created_at) }}</span>
          </div>
          <p v-else class="meta" data-testid="no-snapshot-hint">
            {{ t('No Source Snapshot captured yet. Capture from your bound local folder or upload a .tar.gz / .zip archive to run CI, AI Eval, Quality Gates, and Compose deployments without Git.') }}
          </p>

          <div v-if="project.status === 'ACTIVE'" class="toolbar" data-testid="snapshot-actions-bar">
            <template v-if="canCaptureLocal">
              <el-button
                v-if="blueprints.length > 0"
                type="primary"
                data-testid="capture-snapshot-run-ci-btn"
                :loading="snapshotRun.busy.value"
                :disabled="snapshotCapture.busy.value"
                @click="openSnapshotRunModal"
              >
                <Play v-if="!snapshotRun.busy.value" :size="15" />{{ t('Capture Snapshot & Run CI') }}
              </el-button>
              <el-button
                :type="blueprints.length > 0 ? 'default' : 'primary'"
                data-testid="capture-local-snapshot-btn"
                :loading="snapshotCapture.busy.value"
                :disabled="snapshotRun.busy.value"
                @click="captureLocalSnapshot"
              >
                <Camera v-if="!snapshotCapture.busy.value" :size="15" />{{ t('Capture Local Snapshot') }}
              </el-button>
            </template>
            <el-button
              data-testid="upload-snapshot-archive-btn"
              :disabled="snapshotCapture.busy.value || snapshotRun.busy.value"
              @click="openUploadDialog"
            >
              <Upload :size="15" />{{ t('Upload Archive (.tar.gz / .zip)') }}
            </el-button>
            <RouterLink
              v-if="latestSnapshot && !blueprints.length"
              :to="path + '/pipeline'"
              class="nav-btn nav-btn--subtle nav-btn--sm"
              data-testid="snapshot-configure-pipeline-link"
            >
              <Workflow :size="14" />{{ t('Pipeline Designer') }}
            </RouterLink>
            <el-button size="small" text :loading="snapshotList.busy.value" @click="loadSnapshots">
              <RefreshCw v-if="!snapshotList.busy.value" :size="14" />{{ t('Refresh') }}
            </el-button>
          </div>

          <el-alert
            v-if="project.status === 'ACTIVE' && !canCaptureLocal"
            type="info"
            show-icon
            :closable="false"
            data-testid="local-capture-unavailable-hint"
            :title="
              !primaryBinding
                ? t('Local folder snapshot capture is unavailable because no local directory is bound yet. Upload an archive above, or discover and attach your local folder.')
                : primaryBinding.root_revoked_at
                  ? t('Local folder snapshot capture is unavailable because the authorized directory was revoked. Re-authorize it in Local Hosts settings or upload an archive.')
                  : t('Local folder snapshot capture is unavailable while the bound host is offline. Start the Desktop app or local host companion (aof-hostd), or upload an archive.')
            "
          >
            <div class="toolbar" style="margin-top: 6px">
              <RouterLink
                v-if="!primaryBinding"
                to="/projects"
                class="nav-btn nav-btn--subtle nav-btn--sm"
                data-testid="local-capture-bind-link"
              >
                {{ t('Discover Local Projects') }}
              </RouterLink>
              <RouterLink
                :to="{ path: '/settings', query: { section: 'local-hosts' } }"
                class="nav-btn nav-btn--subtle nav-btn--sm"
                data-testid="local-capture-hosts-link"
              >
                {{ t('Go to Local Hosts Settings') }}
              </RouterLink>
            </div>
          </el-alert>

          <details v-if="snapshots.length > 1" class="section-gap">
            <summary>{{ t('Recent Source Snapshots') }} ({{ snapshots.length }})</summary>
            <el-table class="section-gap" :data="snapshots.slice(0, 5)" size="small">
              <el-table-column :label="t('Snapshot SHA-256')" width="150">
                <template #default="{ row }"><code class="sha" :title="row.content_sha256">{{ row.content_sha256.slice(0, 12) }}</code></template>
              </el-table-column>
              <el-table-column :label="t('Origin')" width="155">
                <template #default="{ row }">{{ t(row.origin) }}</template>
              </el-table-column>
              <el-table-column :label="t('Files')" width="140">
                <template #default="{ row }">{{ row.file_count }} · {{ formatBytes(row.size_bytes) }}</template>
              </el-table-column>
              <el-table-column :label="t('Label')" min-width="120">
                <template #default="{ row }">{{ row.label || '—' }}</template>
              </el-table-column>
              <el-table-column :label="t('Created at')" width="190">
                <template #default="{ row }">{{ time(row.created_at) }}</template>
              </el-table-column>
            </el-table>
          </details>
        </div>

        <div v-else class="badge-row">
          <Status :value="project.status" />
          <span>{{ t(project.provider ?? 'local') }}</span>
          <code>{{ project.repository_url }}</code>
          <span class="meta">{{ t('Default branch') }} · {{ project.default_branch }}</span>
        </div>
      </template>

      <p v-if="reachable" class="section-gap">{{ t('Repository reachable') }} · {{ time(reachable) }}</p>
    </section>

    <div id="project-readiness-anchor">
      <ProjectReadinessPanel
        v-if="project && project.status !== 'ARCHIVED'"
        :project-id="id"
        :project-name="project.name"
        :environments="environments"
        :source-snapshot-id="localOnly ? (latestSnapshot?.id ?? null) : null"
      />
    </div>

    <section v-if="!localOnly" class="panel" v-loading="commitBusy && !commits">
      <div class="section-head">
        <h2>{{ t('Recent commits') }}</h2>
        <div class="filters">
          <el-select v-model="branch" filterable :loading="refs.busy.value" :aria-label="t('Branch')" :no-data-text="t('No branches found')">
            <el-option v-for="name in branchOptions" :key="name" :label="name" :value="name" />
          </el-select>
        </div>
      </div>
      <Failure :error="refs.error.value" />
      <Failure :error="commitError" />
      <el-table v-if="commits" :data="showAllCommits ? commits : commits.slice(0, 5)" :empty-text="t('No commits found')" size="small">
        <el-table-column :label="t('Commit')" width="130"><template #default="{ row }"><code class="sha" :title="row.sha">{{ row.sha.slice(0, 10) }}</code></template></el-table-column>
        <el-table-column :label="t('Commit message')" min-width="170" prop="subject" />
        <el-table-column :label="t('Time')" width="200"><template #default="{ row }">{{ time(row.committed_at) }}</template></el-table-column>
      </el-table>
      <el-button v-if="commits && commits.length > 5" link type="primary" class="section-gap"
        :aria-expanded="showAllCommits" @click="showAllCommits = !showAllCommits">
        {{ t(showAllCommits ? 'Show less' : 'Show more') }}
      </el-button>
    </section>

    <section class="panel" data-testid="tech-stack-profile-panel" v-loading="profile.busy.value && !stack">
      <div class="section-head">
        <h2>{{ t('Tech Stack Profile') }}</h2>
        <div class="toolbar">
          <el-button
            data-testid="detect-stack-btn"
            :disabled="!project || project.status === 'ARCHIVED' || overrides || (localOnly && !latestSnapshot)"
            :loading="detect.busy.value"
            @click="detectStack()"
          >
            <ScanSearch v-if="!detect.busy.value" :size="16" />{{ t('Detect Stack') }}
          </el-button>
          <el-button :disabled="!stack || detect.busy.value" @click="edit">{{ t('Edit Overrides') }}</el-button>
        </div>
      </div>
      <Failure :error="profile.error.value || detect.error.value" />
      <template v-if="stack">
        <p v-if="stack.commit_sha" class="meta">{{ t(localOnly ? 'Detection snapshot' : 'Detection commit') }} · <code>{{ stack.commit_sha }}</code></p>
        <div class="badge-row section-gap">
          <el-tag type="info">{{ t('Container Port') }} · {{ stack.effective.container_port ?? 8080 }}</el-tag>
          <el-tag v-if="stack.effective.entry_service" type="success">{{ t('Entry Service') }} · {{ stack.effective.entry_service }}</el-tag>
        </div>
        <div v-if="stack.detected" class="badge-row section-gap">
          <span class="meta">{{ t('Detected stack') }}</span>
          <template v-for="key in stackFields" :key="key">
            <el-tag v-for="value in stack.detected[key] ?? []" :key="key + value" :title="t(key)">{{ value }}</el-tag>
          </template>
        </div>
        <div v-if="Object.keys(stack.overrides ?? {}).length" class="badge-row section-gap">
          <span class="meta">{{ t('Effective stack') }}</span>
          <template v-for="key in stackFields" :key="key">
            <el-tag v-for="value in stack.effective[key] ?? []" :key="'eff-' + key + value" :title="t(key)">{{ value }}</el-tag>
          </template>
        </div>
        <el-alert v-if="stack.detected?.truncated" class="section-gap" :title="t('Detection evidence was truncated.')" type="info" :closable="false" />
        <details v-if="stack.detected?.evidence?.length" class="section-gap">
          <summary>{{ t('Detection evidence') }} ({{ stack.detected.evidence.length }})</summary>
          <el-table class="section-gap" :data="stack.detected.evidence" size="small">
            <el-table-column :label="t('Path')" prop="path" />
            <el-table-column :label="t('Finding')"><template #default="{ row }">{{ t(row.field) }} · {{ row.value }}</template></el-table-column>
          </el-table>
        </details>
        <p v-else class="section-gap meta">{{ t('No detection evidence') }}</p>
      </template>
      <p v-else-if="localOnly && !latestSnapshot" class="meta">
        {{ t('Capture or upload a Source Snapshot first to detect stack manifests automatically.') }}
      </p>
    </section>

    <details v-if="project && !localOnly" class="panel" data-testid="webhook-settings-details">
      <summary>{{ t('Webhook & Auto-Deploy') }}</summary>
      <Failure :error="webhookSave.error.value" />
      <div v-if="isZeroPortOrigin" class="form-stack" data-testid="desktop-webhook-zero-port-note">
        <p class="meta">{{ t('0-Port Desktop mode does not expose an inbound HTTP port for external Git webhooks. Run CI pipelines manually/on schedule here, or expose the Web/Server control plane to receive GitHub/Gitee/GitLab/Gitea webhooks.') }}</p>
      </div>
      <div v-else-if="webhookInfo" class="form-stack" data-testid="provider-webhook-info">
        <p class="meta">{{ webhookInfo.label }} · <code>{{ webhookInfo.url }}</code></p>
        <p class="meta">{{ webhookInfo.hint }}</p>
      </div>
      <div v-else class="form-stack" data-testid="generic-git-webhook-note">
        <p class="meta">{{ t('This Git provider does not use a standardized inbound webhook endpoint. Trigger pipelines manually or configure Schedule / SCM poll cron in Pipeline Designer.') }}</p>
      </div>
      <form class="grid form-stack section-gap" @submit.prevent="saveWebhookSettings" @input="webhookSaved = false">
        <label>{{ t('Webhook Secret Credential') }}
          <el-select v-model="webhookForm.webhook_credential_id" :placeholder="t('None')" clearable :value-on-clear="null" @change="webhookSaved = false">
            <el-option v-for="c in credentials.filter(item => item.kind === 'webhook')" :key="c.id" :label="c.name" :value="c.id" />
          </el-select>
        </label>
        <label>{{ t('Webhook Branch Filter') }}
          <el-input v-model="webhookForm.webhook_branch_filter" :placeholder="project.default_branch ?? 'main'" />
        </label>
        <label>{{ t('Webhook Blueprint') }}
          <el-select v-model="webhookForm.webhook_blueprint_id" :placeholder="t('None')" clearable :value-on-clear="null" @change="webhookSaved = false">
            <el-option v-for="bp in blueprints" :key="bp.id" :label="`${t('Revision')} #${bp.revision} (${bp.existing_jenkinsfile_mode})`" :value="bp.id" />
          </el-select>
        </label>
        <label>{{ t('Auto-Deploy Environment (REPO_COMPOSE)') }}
          <el-select v-model="webhookForm.auto_deploy_environment_id" :placeholder="t('None')" clearable :value-on-clear="null" @change="webhookSaved = false">
            <el-option v-for="env in environments.filter(e => e.deploy_mode === 'REPO_COMPOSE')" :key="env.id" :label="env.name" :value="env.id" />
          </el-select>
        </label>
        <div class="toolbar">
          <el-button native-type="submit" type="primary" :loading="webhookSave.busy.value">{{ t('Save') }}</el-button>
          <span v-if="webhookSaved" role="status">{{ t('Saved') }}</span>
        </div>
      </form>
    </details>

    <!-- Edit Stack Overrides Dialog -->
    <el-dialog v-model="overrides" :title="t('Edit Overrides')" width="540">
      <Failure :error="save.error.value" />
      <form class="form-stack" @submit.prevent="saveOverrides">
        <div class="override-row">
          <el-checkbox v-model="portOverride.enabled" :label="t('Override Container Port')" />
          <el-input-number v-model="portOverride.port" :min="1" :max="65535" :disabled="!portOverride.enabled" />
        </div>
        <div class="override-row">
          <el-checkbox v-model="entryOverride.enabled" :label="t('Override Entry Service')" />
          <el-input v-model="entryOverride.service" :placeholder="stack?.detected?.entry_service ?? 'nginx / backend'" :disabled="!entryOverride.enabled" />
        </div>
        <div v-for="key in stackFields" :key="key" class="override-row">
          <el-checkbox v-model="draft[key].enabled" :label="t(key)" />
          <el-input v-model="draft[key].text" :aria-label="t(key)" :placeholder="t('Comma-separated values')" :disabled="!draft[key].enabled" />
        </div>
        <div class="toolbar dialog-footer">
          <el-button :disabled="save.busy.value" @click="overrides = false">{{ t('Cancel') }}</el-button>
          <el-button native-type="submit" type="primary" :loading="save.busy.value">{{ t('Save') }}</el-button>
        </div>
      </form>
    </el-dialog>

    <!-- Attach Git Repository Dialog -->
    <el-dialog v-model="attachOpen" :title="t('Attach Git Repository')" width="560px" :close-on-click-modal="false">
      <Failure :error="attachSave.error.value" />
      <form class="form-stack" @submit.prevent="attachGitRepo">
        <GitSourceFields
          v-model:provider="attachForm.provider"
          v-model:repository-url="attachForm.repository_url"
          v-model:default-branch="attachForm.default_branch"
          v-model:credential-id="attachForm.credential_id"
          :credentials="credentials"
          :in-desktop="inDesktop"
          :disabled="attachSave.busy.value"
          @navigate-settings="attachOpen = false"
        />
        <div class="toolbar dialog-footer">
          <el-button :disabled="attachSave.busy.value" @click="attachOpen = false">{{ t('Cancel') }}</el-button>
          <el-button type="primary" native-type="submit" :loading="attachSave.busy.value">{{ t('Save') }}</el-button>
        </div>
      </form>
    </el-dialog>

    <!-- Upload Source Snapshot Archive Dialog -->
    <el-dialog v-model="uploadOpen" :title="t('Upload Archive (.tar.gz / .zip)')" width="500px" :close-on-click-modal="false">
      <Failure :error="snapshotUpload.error.value" />
      <form class="form-stack" data-testid="upload-snapshot-form" @submit.prevent="submitUploadSnapshot">
        <el-alert
          type="info"
          :closable="false"
          :title="t('Max 50 MiB compressed / 200 MiB uncompressed / 10,000 files. Secret files (.env*, *.pem, *.key, id_rsa) are rejected (422 SECRET_FILE_DETECTED) — store runtime secrets in encrypted env_bundle credentials.')"
        />
        <label>{{ t('Archive File') }}
          <input
            ref="uploadInputRef"
            type="file"
            accept=".tar.gz,.tgz,.zip"
            data-testid="upload-snapshot-file-input"
            @change="onUploadFileChange"
          >
        </label>
        <label>{{ t('Label (Optional)') }}
          <el-input v-model="uploadLabel" maxlength="160" :placeholder="t('e.g. pre-release-check')" />
        </label>
        <div class="toolbar dialog-footer">
          <el-button :disabled="snapshotUpload.busy.value" @click="uploadOpen = false">{{ t('Cancel') }}</el-button>
          <el-button type="primary" native-type="submit" data-testid="confirm-upload-snapshot-btn" :disabled="!uploadFile" :loading="snapshotUpload.busy.value">
            <Upload v-if="!snapshotUpload.busy.value" :size="14" />{{ t('Upload Snapshot') }}
          </el-button>
        </div>
      </form>
    </el-dialog>

    <!-- 1-2 Click Capture Snapshot & Run CI Confirm Modal -->
    <el-dialog v-model="snapshotRunOpen" :title="t('Capture Snapshot & Run CI')" width="500px" :close-on-click-modal="false">
      <Failure :error="snapshotRun.error.value" />
      <el-alert
        v-if="inDesktop && !desktopCiRunning"
        type="warning"
        show-icon
        :closable="false"
        class="failure"
        :title="t('Built-in CI Engine is currently stopped')"
      >
        <el-button size="small" type="warning" plain @click="openDesktopCiEngine">
          <Container :size="14" />{{ t('Start Built-in CI Engine') }}
        </el-button>
      </el-alert>
      <div v-if="!blueprints.length" class="form-stack" data-testid="no-blueprint-guidance">
        <el-alert
          type="info"
          show-icon
          :closable="false"
          :title="t('No Pipeline Blueprint configured yet')"
          :description="t('Create and save a Pipeline Blueprint in Pipeline Designer before triggering Snapshot & Run CI, or capture a local snapshot first to detect your stack.')"
        />
        <div class="toolbar dialog-footer">
          <el-button :disabled="snapshotCapture.busy.value" @click="snapshotRunOpen = false">{{ t('Cancel') }}</el-button>
          <el-button
            v-if="canCaptureLocal"
            data-testid="capture-snapshot-only-btn"
            :loading="snapshotCapture.busy.value"
            @click="captureSnapshotOnlyFromModal"
          >
            <Camera v-if="!snapshotCapture.busy.value" :size="14" />{{ t('Capture Local Snapshot') }}
          </el-button>
          <el-button
            type="primary"
            data-testid="go-pipeline-designer-btn"
            @click="goPipelineDesignerFromModal"
          >
            <Workflow :size="14" />{{ t('Open Pipeline Designer') }}
          </el-button>
        </div>
      </div>
      <form v-else class="form-stack" data-testid="snapshot-run-dialog" @submit.prevent="executeCaptureAndRun">
        <p class="meta">
          {{ t('Captures a fresh immutable Source Snapshot from your bound local folder (auto-excluding .git/, .venv/, node_modules/, .env*, and keys) and triggers a CI Pipeline Run immediately.') }}
        </p>
        <label>{{ t('Pipeline Blueprint') }}
          <el-select v-model="snapshotRunForm.blueprint_id" :placeholder="t('Select a Blueprint revision')">
            <el-option v-for="bp in blueprints" :key="bp.id" :label="'#' + bp.revision + ' · ' + t(bp.existing_jenkinsfile_mode)" :value="bp.id" />
          </el-select>
        </label>
        <label>{{ t('Snapshot Label (Optional)') }}
          <el-input v-model="snapshotRunForm.label" maxlength="160" :placeholder="t('e.g. local-ci-check')" />
        </label>
        <el-switch v-if="snapshotRunCanToggleEval" v-model="snapshotRunForm.run_eval" :active-text="t('Run AI Evaluation')" />
        <div class="toolbar dialog-footer">
          <el-button :disabled="snapshotRun.busy.value" @click="snapshotRunOpen = false">{{ t('Cancel') }}</el-button>
          <el-button
            type="primary"
            native-type="submit"
            data-testid="confirm-capture-and-run-btn"
            :disabled="!snapshotRunForm.blueprint_id"
            :loading="snapshotRun.busy.value"
          >
            <Play v-if="!snapshotRun.busy.value" :size="14" />{{ t('Capture & Run') }}
          </el-button>
        </div>
      </form>
    </el-dialog>

    <ProjectContextDrawer v-model="contextDrawerOpen" :project-id="id" />
    <ProjectDeleteDialog v-model="deleteOpen" :project="project ?? null" @deleted="onProjectDeleted" />
  </section>
</template>

<style scoped>
.snapshot-pill {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  padding: 9px 13px;
  border-radius: 10px;
  background: var(--subtle);
  border: 1px solid color-mix(in srgb, var(--accent) 26%, var(--border));
  font-size: 13px;
}
.snapshot-pill svg { color: var(--accent); }
.override-row { display: grid; grid-template-columns: minmax(0, 1fr); gap: 6px; }
summary { cursor: pointer; font-weight: 600; color: var(--accent); }
summary:hover { text-decoration: underline; }
.panel > summary { font-size: 16px; color: var(--ink); }
details[open] > summary { margin-bottom: 15px; }
</style>
