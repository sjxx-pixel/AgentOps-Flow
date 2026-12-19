<script setup lang="ts">
import { ElInputNumber, ElTable, ElTableColumn } from 'element-plus'
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { useApi, type ApiError } from '../api'
import { useAction } from '../async'
import {
  isLocalOnlyProject,
  projectPath,
  stackFields,
  type Blueprint,
  type Branch,
  type Commit,
  type Credential,
  type DeploymentEnvironment,
  type Page,
  type Project,
  type ProjectLocalWorkspace,
  type Provider,
  type StackArrayKey,
  type StackProfile,
} from '../contracts'
import { t, time } from '../i18n'
import Failure from '../components/Failure.vue'
import LocalDevWorkspacePanel from '../components/LocalDevWorkspacePanel.vue'
import ProjectContextDrawer from '../components/ProjectContextDrawer.vue'
import ProjectDeleteDialog from '../components/ProjectDeleteDialog.vue'
import Status from '../components/Status.vue'
import ProjectHeader from '../components/ProjectHeader.vue'
import { useProjectContext } from '../projectContext'
import { ArchiveRestore, FileCode2, GitBranch, PlugZap, ScanSearch, Trash2 } from 'lucide-vue-next'

const props = defineProps<{ id: string }>()
const path = projectPath(props.id)
const api = useApi()
const router = useRouter()
const projectContext = useProjectContext()
const info = useAction(), refs = useAction(), profile = useAction(), connection = useAction(), detect = useAction(), save = useAction(), webhookSave = useAction(), attachSave = useAction(), restoreAction = useAction()
const project = ref<Project>(), stack = ref<StackProfile>()
const hasLocalBindings = ref(false), contextDrawerOpen = ref(false), attachOpen = ref(false), deleteOpen = ref(false)
const attachForm = reactive<{ provider: Provider; repository_url: string; default_branch: string; credential_id: string | null }>({
  provider: 'github', repository_url: '', default_branch: 'main', credential_id: null,
})
const localOnly = computed(() => isLocalOnlyProject(project.value))
const showLocalWorkspace = computed(() => localOnly.value || hasLocalBindings.value)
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

const origin = computed(() => (typeof window !== 'undefined' ? window.location.origin : ''))
const branchOptions = computed(() => [...new Set([project.value?.default_branch ?? '', ...branches.value.map(row => row.name)])].filter(Boolean))
const giteeHookUrl = computed(() => `${origin.value}/api/v1/webhooks/gitee/${props.id}`)
const githubHookUrl = computed(() => `${origin.value}/api/v1/webhooks/github/${props.id}`)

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

onMounted(() => {
  void info.run(async () => {
    project.value = await api.json<Project>(path)
    projectContext.rememberProject(project.value)
    syncWebhookForm(project.value)
    if (!isLocalOnlyProject(project.value)) {
      branch.value = project.value.default_branch ?? ''
      void refs.run(async () => { branches.value = await api.all<Branch>(path + '/branches') })
      void profile.run(async () => { stack.value = await api.json<StackProfile>(path + '/stack-profile') })
      void api.json<ProjectLocalWorkspace>(`/local-workspace/projects/${encodeURIComponent(props.id)}/workspace`)
        .then(wsView => { hasLocalBindings.value = wsView.bindings.length > 0 })
        .catch(() => {})
    }
  })
  void api.all<Credential>('/credentials').then(rows => { credentials.value = rows }).catch(() => {})
  void api.all<Blueprint>(path + '/pipeline-blueprints').then(rows => { blueprints.value = rows }).catch(() => {})
  void api.all<DeploymentEnvironment>(path + '/environments').then(rows => { environments.value = rows }).catch(() => {})
})

function onLocalWorkspaceLoaded(wsView: ProjectLocalWorkspace) {
  hasLocalBindings.value = wsView.bindings.length > 0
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
        credential_id: attachForm.credential_id || null,
      },
    })
    projectContext.rememberProject(project.value)
    attachOpen.value = false
    branch.value = project.value.default_branch ?? ''
    void refs.run(async () => { branches.value = await api.all<Branch>(path + '/branches') })
    void profile.run(async () => { stack.value = await api.json<StackProfile>(path + '/stack-profile') })
  })
}

function testConnection() {
  return connection.run(async () => {
    reachable.value = undefined
    const result = await api.json<{ reachable: true; checked_at: string }>(path + '/test-connection', { method: 'POST', body: {} })
    reachable.value = result.checked_at
  })
}
function detectStack() {
  return detect.run(async () => {
    const current = await api.json<Project>(path)
    project.value = current
    stack.value = await api.json<StackProfile>(path + '/detect-stack', {
      method: 'POST', body: { version_no: current.version_no, branch: branch.value || undefined },
    })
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
          <ArchiveRestore :size="14" />{{ t('Restore Project') }}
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
      @loaded="onLocalWorkspaceLoaded"
    />
    <section class="panel" v-loading="info.busy.value">
      <div class="section-head">
        <h2>{{ t(localOnly ? 'Local Project' : 'Repository') }}</h2>
        <div class="toolbar">
          <el-button v-if="!showLocalWorkspace" size="small" @click="contextDrawerOpen = true"><FileCode2 :size="15" />{{ t('Project Context') }}</el-button>
          <el-button v-if="localOnly" type="primary" plain :disabled="!project || project.status === 'ARCHIVED'" @click="attachOpen = true"><GitBranch :size="15" />{{ t('Attach Git Repository') }}</el-button>
          <el-button v-else :disabled="!project || project.status === 'ARCHIVED'" :loading="connection.busy.value" @click="testConnection"><PlugZap v-if="!connection.busy.value" :size="16" />{{ t('Test Connection') }}</el-button>
        </div>
      </div>
      <Failure :error="info.error.value || connection.error.value" />
      <template v-if="project">
        <div v-if="localOnly" class="form-stack">
          <div class="badge-row"><Status :value="project.status" /><el-tag size="small">{{ t('LOCAL_ONLY') }}</el-tag><code>{{ project.slug }}</code></div>
          <p class="meta">{{ t('This is a local-only project. Attach a Git repository anytime to enable CI/CD pipelines and deployments while keeping the same project ID.') }}</p>
        </div>
        <div v-else class="badge-row"><Status :value="project.status" /><span>{{ t(project.provider ?? 'local') }}</span><code>{{ project.repository_url }}</code><span class="meta">{{ t('Default branch') }} · {{ project.default_branch }}</span></div>
      </template>
      <p v-if="reachable" class="section-gap">{{ t('Repository reachable') }} · {{ time(reachable) }}</p>
    </section>
    <section v-if="!localOnly" class="panel" v-loading="commitBusy">
      <div class="section-head"><h2>{{ t('Recent commits') }}</h2><div class="filters"><el-select v-model="branch" filterable :loading="refs.busy.value" :aria-label="t('Branch')" :no-data-text="t('No branches found')"><el-option v-for="name in branchOptions" :key="name" :label="name" :value="name" /></el-select></div></div>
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
    <section v-if="!localOnly" class="panel" v-loading="profile.busy.value">
      <div class="section-head"><h2>{{ t('Tech Stack Profile') }}</h2><div class="toolbar">
        <el-button :disabled="!project || overrides" :loading="detect.busy.value" @click="detectStack"><ScanSearch v-if="!detect.busy.value" :size="16" />{{ t('Detect Stack') }}</el-button>
        <el-button :disabled="!stack || detect.busy.value" @click="edit">{{ t('Edit Overrides') }}</el-button>
      </div></div>
      <Failure :error="profile.error.value || detect.error.value" />
      <template v-if="stack">
        <p v-if="stack.commit_sha" class="meta">{{ t('Detection commit') }} · <code>{{ stack.commit_sha }}</code></p>
        <div class="badge-row section-gap">
          <el-tag type="info">{{ t('Container Port') }} · {{ stack.effective.container_port ?? 8080 }}</el-tag>
          <el-tag v-if="stack.effective.entry_service" type="success">{{ t('Entry Service') }} · {{ stack.effective.entry_service }}</el-tag>
        </div>
        <div v-if="stack.detected" class="badge-row section-gap"><span class="meta">{{ t('Detected stack') }}</span><template v-for="key in stackFields" :key="key"><el-tag v-for="value in stack.detected[key] ?? []" :key="key + value" :title="t(key)">{{ value }}</el-tag></template></div>
        <div v-if="Object.keys(stack.overrides).length" class="badge-row section-gap"><span class="meta">{{ t('Effective stack') }}</span><template v-for="key in stackFields" :key="key"><el-tag v-for="value in stack.effective[key] ?? []" :key="'eff-' + key + value" :title="t(key)">{{ value }}</el-tag></template></div>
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
    </section>
    <details v-if="project && !localOnly" class="panel">
      <summary>{{ t('Webhook & Auto-Deploy') }}</summary>
      <Failure :error="webhookSave.error.value" />
      <div class="form-stack">
        <p class="meta">{{ t('Gitee Webhook URL') }} · <code>{{ giteeHookUrl }}</code></p>
        <p class="meta">{{ t('GitHub Webhook URL') }} · <code>{{ githubHookUrl }}</code></p>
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
    <el-dialog v-model="attachOpen" :title="t('Attach Git Repository')" width="480px" :close-on-click-modal="false">
      <Failure :error="attachSave.error.value" />
      <form class="form-stack" @submit.prevent="attachGitRepo">
        <label>{{ t('Provider') }}
          <el-select v-model="attachForm.provider">
            <el-option value="github" :label="t('github')" />
            <el-option value="gitee" :label="t('gitee')" />
            <el-option value="local" :label="t('Local Git')" />
          </el-select>
        </label>
        <label>{{ t('Repository') }}
          <el-input v-model="attachForm.repository_url" placeholder="https://github.com/org/repo.git" required />
        </label>
        <label>{{ t('Default branch') }}
          <el-input v-model="attachForm.default_branch" placeholder="main" required />
        </label>
        <label>{{ t('Credential') }}
          <el-select v-model="attachForm.credential_id" :placeholder="t('None')" clearable :value-on-clear="null">
            <el-option v-for="c in credentials.filter(item => ['git', 'github', 'gitee'].includes(item.kind.toLowerCase()))" :key="c.id" :label="c.name" :value="c.id" />
          </el-select>
        </label>
        <div class="toolbar dialog-footer">
          <el-button :disabled="attachSave.busy.value" @click="attachOpen = false">{{ t('Cancel') }}</el-button>
          <el-button type="primary" native-type="submit" :loading="attachSave.busy.value">{{ t('Save') }}</el-button>
        </div>
      </form>
    </el-dialog>
    <ProjectContextDrawer v-model="contextDrawerOpen" :project-id="id" />
    <ProjectDeleteDialog v-model="deleteOpen" :project="project ?? null" @deleted="onProjectDeleted" />
  </section>
</template>

<style scoped>
.override-row { display: grid; grid-template-columns: minmax(0, 1fr); gap: 6px; }
summary { cursor: pointer; font-weight: 600; color: var(--accent); }
summary:hover { text-decoration: underline; }
.panel > summary { font-size: 16px; color: var(--ink); }
details[open] > summary { margin-bottom: 15px; }
</style>
