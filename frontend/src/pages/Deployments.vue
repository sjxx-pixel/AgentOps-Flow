<script setup lang="ts">
import { ElInputNumber, ElTable, ElTableColumn } from 'element-plus'
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ApiError, useApi } from '../api'
import { useAction } from '../async'
import {
  environmentPath,
  isSnapshotRun,
  projectPath,
  releasePath,
  type Credential,
  type DeploymentEnvironment,
  type EnvironmentDecommissionRequest,
  type Project,
  type Release,
  type ReleaseLineage,
  type Run,
  type StackProfile,
} from '../contracts'
import { useLatest } from '../evaluation'
import { t, time } from '../i18n'
import { projectSectionPath } from '../navigation'
import { useProjectContext } from '../projectContext'
import { Plus, RefreshCw } from 'lucide-vue-next'
import ProjectChoices from '../components/ProjectChoices.vue'
import ProjectHeader from '../components/ProjectHeader.vue'
import Failure from '../components/Failure.vue'
import ReleaseLineageDrawer from '../components/ReleaseLineage.vue'
import Status from '../components/Status.vue'

const DeploymentEnvironmentColumn = ElTableColumn<DeploymentEnvironment>
const ReleaseColumn = ElTableColumn<Release>

const props = defineProps<{ id?: string; initialProject?: string }>()
const api = useApi()
const route = useRoute()
const router = useRouter()
const projectContext = useProjectContext()
const project = ref(props.id ?? props.initialProject ?? ''), revision = ref(0), lineageId = ref(''), lineageRevision = ref(0)
const environmentOpen = ref(false), releaseOpen = ref(false), drawerOpen = ref(false), decommissionOpen = ref(false)
const editingId = ref<string | null>(null), editingVersion = ref(1)
const decommissionTarget = ref<DeploymentEnvironment | null>(null)
const decommissionDraft = reactive({ reason: '', confirm_external_stopped: false })
const environment = reactive({
  name: '',
  require_manual_approval: false,
  deploy_mode: 'REPO_COMPOSE' as 'MANAGED_IMAGE' | 'REPO_COMPOSE',
  target_type: 'LOCAL_COMPOSE' as 'LOCAL_COMPOSE' | 'REMOTE_SSH_COMPOSE',
  compose_file: 'docker-compose.yml',
  entry_service: '',
  container_port: 8080,
  probe_mode: 'HTTP' as 'HTTP' | 'TCP',
  health_path: '/health',
  ready_path: '',
  env_text: '',
  existing_env_keys: [] as string[],
  bind_prefixes_text: '',
  ssh_host: '',
  ssh_port: 22,
  ssh_user: 'root',
  ssh_credential_id: null as string | null,
  ssh_known_hosts: '',
  remote_deploy_dir: '',
})
const draft = reactive({ environment_id: '', pipeline_run_id: '', image_tag: '', image_digest: '' })
const action = useAction()
const membership = useLatest(
  () => '',
  (_, signal) => api.json<{ role?: string }>('/auth/me', { signal }).catch(() => undefined),
)
const isAdmin = computed(() => membership.data.value?.role === 'admin')
const projects = useLatest(() => '', (_, signal) => projectContext.loadProjects(api, { signal }))
watch(projects.data, list => {
  if (!project.value && list?.length && route && route.path === '/deployments') {
    const active = projectContext.activeProjects
    const preferred = active.find(p => p.id === projectContext.resolvedId)?.id ?? active[0]?.id ?? ''
    if (!preferred) return
    project.value = preferred
    if (router) void router.replace(projectSectionPath(preferred, 'deployments'))
  }
})
const sshCredentials = useLatest(
  () => (environmentOpen.value ? 'vault' : ''),
  async (flag, signal) => (flag ? (await api.all<Credential>('/credentials', signal)).filter(c => c.kind === 'ssh') : []),
)
const stackInfo = useLatest(
  () => project.value,
  (id, signal) => (id ? api.json<StackProfile>(projectPath(id) + '/stack-profile', { signal }).catch(() => undefined) : Promise.resolve(undefined)),
)
const scope = () => [project.value, revision.value] as const
const sameProject = {
  keepPrevious: (next: ReturnType<typeof scope>, previous?: ReturnType<typeof scope>) => Boolean(previous && next[0] === previous[0]),
}
const environments = useLatest(scope,
  ([id], signal) => id ? api.all<DeploymentEnvironment>(projectPath(id) + '/environments', signal) : Promise.resolve([]), sameProject)
const releases = useLatest(scope,
  ([id], signal) => id ? api.all<Release>(projectPath(id) + '/releases', signal) : Promise.resolve([]), sameProject)
const runs = useLatest(() => releaseOpen.value ? project.value : '', async (id, signal) =>
  id ? (await api.all<Run>(projectPath(id) + '/runs', signal))
    .filter(item => item.trigger_type !== 'REMEDIATION' && item.commit_sha && (item.status === 'SUCCEEDED' || item.status === 'WAIVED')) : [])
const lineage = useLatest(() => [drawerOpen.value ? lineageId.value : '', lineageRevision.value] as const,
  ([id], signal) => id ? api.json<ReleaseLineage>(releasePath(id) + '/lineage', { signal }) : Promise.resolve(undefined),
  { keepPrevious: (next, previous) => Boolean(previous && next[0] && next[0] === previous[0]) })
const selectedRun = computed(() => runs.data.value?.find(run => run.id === draft.pipeline_run_id))
const environmentById = computed(() => new Map(environments.data.value?.map(item => [item.id, item])))
const selectedEnv = computed(() => environmentById.value.get(draft.environment_id))
const isRepoComposeRelease = computed(() => selectedEnv.value?.deploy_mode === 'REPO_COMPOSE')
const detectedServices = computed(() => stackInfo.data.value?.effective.compose_services ?? [])
const keys = new Map<string, string>()

function parseEnvLines(raw: string): Record<string, string> | undefined {
  const lines = raw.split(/\r?\n/).map(line => line.trim()).filter(line => line && !line.startsWith('#'))
  if (!lines.length) return undefined
  const out: Record<string, string> = {}
  for (const line of lines) {
    const eq = line.indexOf('=')
    if (eq <= 0) throw new ApiError(422, 'VALIDATION_ERROR', t('Invalid environment variable. Use KEY=VALUE on each line.'))
    const key = line.slice(0, eq).trim()
    let val = line.slice(eq + 1)
    if ((val.startsWith('"') && val.endsWith('"')) || (val.startsWith("'") && val.endsWith("'"))) {
      val = val.slice(1, -1)
    }
    out[key] = val
  }
  return out
}

const silentPoll = ref(false), silentLineage = ref(false)
const refreshing = computed(() => !silentPoll.value && (environments.busy.value || releases.busy.value))
function refreshLists(silent = false) {
  silentPoll.value = silent
  revision.value++
}
function refreshLineage() {
  silentLineage.value = false
  lineageRevision.value++
}
function showLineage(id: string) {
  lineageId.value = id
  refreshLineage()
  drawerOpen.value = true
}
function openEnvironment(existing?: DeploymentEnvironment) {
  action.error.value = undefined
  if (existing) {
    editingId.value = existing.id
    editingVersion.value = existing.version_no ?? 1
    Object.assign(environment, {
      name: existing.name,
      require_manual_approval: existing.require_manual_approval,
      deploy_mode: existing.deploy_mode ?? 'MANAGED_IMAGE',
      target_type: existing.target_type ?? 'LOCAL_COMPOSE',
      compose_file: existing.compose_file ?? 'docker-compose.yml',
      entry_service: existing.entry_service ?? '',
      container_port: existing.container_port ?? 8080,
      probe_mode: existing.probe_mode ?? 'HTTP',
      health_path: existing.health_path ?? '/health',
      ready_path: existing.ready_path ?? '',
      env_text: '',
      existing_env_keys: existing.env_keys ?? [],
      bind_prefixes_text: (existing.allowed_bind_prefixes_json ?? []).join('\n'),
      ssh_host: existing.ssh_host ?? '',
      ssh_port: existing.ssh_port ?? 22,
      ssh_user: existing.ssh_user ?? 'root',
      ssh_credential_id: existing.ssh_credential_id ?? null,
      ssh_known_hosts: '',
      remote_deploy_dir: existing.remote_deploy_dir ?? '',
    })
  } else {
    editingId.value = null
    const eff = stackInfo.data.value?.effective
    const hasCompose = (eff?.compose_files?.length ?? 0) > 0
    Object.assign(environment, {
      name: '',
      require_manual_approval: false,
      deploy_mode: hasCompose ? 'REPO_COMPOSE' : 'MANAGED_IMAGE',
      target_type: 'LOCAL_COMPOSE',
      compose_file: eff?.compose_files?.[0] ?? 'docker-compose.yml',
      entry_service: eff?.entry_service ?? eff?.compose_services?.[0] ?? '',
      container_port: eff?.container_port ?? 8080,
      probe_mode: 'HTTP',
      health_path: '/health',
      ready_path: hasCompose ? '' : '/ready',
      env_text: '',
      existing_env_keys: [],
      bind_prefixes_text: '',
      ssh_host: '',
      ssh_port: 22,
      ssh_user: 'root',
      ssh_credential_id: null,
      ssh_known_hosts: '',
      remote_deploy_dir: '',
    })
  }
  environmentOpen.value = true
}
function openRelease() {
  Object.assign(draft, { environment_id: '', pipeline_run_id: '', image_tag: '', image_digest: '' })
  action.error.value = undefined
  releaseOpen.value = true
}
function saveEnvironment() {
  if (!project.value || (!editingId.value && !environment.name.trim())) return
  return action.run(async () => {
    const envVars = parseEnvLines(environment.env_text)
    const prefixes = environment.bind_prefixes_text.split(/\r?\n/).map(s => s.trim()).filter(Boolean)
    const payload: Record<string, unknown> = {
      require_manual_approval: environment.require_manual_approval,
      deploy_mode: environment.deploy_mode,
      target_type: environment.target_type,
      compose_file: environment.compose_file.trim() || 'docker-compose.yml',
      entry_service: environment.deploy_mode === 'REPO_COMPOSE' ? environment.entry_service.trim() : null,
      container_port: Number(environment.container_port),
      probe_mode: environment.probe_mode,
      health_path: environment.health_path.trim() || '/health',
      ready_path: environment.ready_path.trim() || null,
      allowed_bind_prefixes: prefixes,
    }
    if (envVars) payload.env_vars = envVars
    if (environment.target_type === 'REMOTE_SSH_COMPOSE') {
      payload.ssh_host = environment.ssh_host.trim()
      payload.ssh_port = Number(environment.ssh_port)
      payload.ssh_user = environment.ssh_user.trim()
      payload.ssh_credential_id = environment.ssh_credential_id
      if (environment.ssh_known_hosts.trim()) payload.ssh_known_hosts = environment.ssh_known_hosts.trim()
      payload.remote_deploy_dir = environment.remote_deploy_dir.trim() || null
    }
    if (editingId.value) {
      await api.json<DeploymentEnvironment>('/environments/' + encodeURIComponent(editingId.value), {
        method: 'PATCH',
        body: { version_no: editingVersion.value, ...payload },
      })
    } else {
      await api.json<DeploymentEnvironment>(projectPath(project.value) + '/environments', {
        method: 'POST',
        body: { name: environment.name.trim(), ...payload },
      })
    }
    environmentOpen.value = false
    refreshLists()
  })
}
async function postRelease(path: string, body: object) {
  const command = JSON.stringify([path, body])
  const key = keys.get(command) ?? crypto.randomUUID()
  keys.set(command, key)
  try {
    const result = await api.json<Release>(path, { method: 'POST', body, idempotencyKey: key })
    keys.delete(command)
    refreshLists()
    return result
  } catch (error) {
    if (error instanceof ApiError && error.status >= 400 && error.status < 500 && error.status !== 408 && error.status !== 429) keys.delete(command)
    throw error
  }
}
function createRelease() {
  if (!project.value || !selectedRun.value || !draft.environment_id) return
  if (!isRepoComposeRelease.value && (!draft.image_tag.trim() || !draft.image_digest.trim())) return
  return action.run(async () => {
    const body: Record<string, unknown> = {
      environment_id: draft.environment_id,
      pipeline_run_id: draft.pipeline_run_id,
    }
    if (!isRepoComposeRelease.value || draft.image_tag.trim()) body.image_tag = draft.image_tag.trim()
    if (!isRepoComposeRelease.value || draft.image_digest.trim()) body.image_digest = draft.image_digest.trim()
    const release = await postRelease(projectPath(project.value) + '/releases', body)
    releaseOpen.value = false
    showLineage(release.id)
  })
}
function releaseAction(release: Release, command: 'approve' | 'rollback') {
  return action.run(async () => {
    const result = await postRelease(releasePath(release.id) + '/' + command, command === 'approve' ? { version_no: release.version_no } : {})
    showLineage(result.id)
  })
}

function openDecommission(target: DeploymentEnvironment) {
  action.error.value = undefined
  decommissionTarget.value = target
  decommissionDraft.reason = ''
  decommissionDraft.confirm_external_stopped = false
  decommissionOpen.value = true
}
const canSubmitDecommission = computed(
  () =>
    Boolean(decommissionTarget.value) &&
    decommissionDraft.confirm_external_stopped &&
    decommissionDraft.reason.trim().length >= 3 &&
    !action.busy.value,
)
function submitDecommission() {
  const target = decommissionTarget.value
  const reason = decommissionDraft.reason.trim()
  if (!target || !decommissionDraft.confirm_external_stopped || reason.length < 3) return
  return action.run(async () => {
    const payload: EnvironmentDecommissionRequest = {
      version_no: target.version_no ?? 1,
      reason,
      confirm_external_stopped: true,
    }
    await api.json<DeploymentEnvironment>(environmentPath(target.id) + '/decommission', {
      method: 'POST',
      body: payload,
    })
    decommissionOpen.value = false
    decommissionTarget.value = null
    refreshLists()
  })
}

const inProgress = (release: Release) =>
  ['ACQUIRING_LOCK', 'DEPLOYING', 'VERIFYING_HEALTH', 'ROLLING_BACK'].includes(release.status)
const activeReleaseStatuses = new Set(['PENDING_APPROVAL', 'ACQUIRING_LOCK', 'DEPLOYING', 'VERIFYING_HEALTH', 'ROLLING_BACK'])
const hasActiveRelease = (envId: string) =>
  Boolean(releases.data.value?.some(item => item.environment_id === envId && activeReleaseStatuses.has(item.status)))

let poll: ReturnType<typeof setInterval>
onMounted(() => {
  poll = setInterval(() => {
    if (action.busy.value) return
    const active = releases.data.value?.filter(inProgress) ?? []
    if (!environments.busy.value && !releases.busy.value &&
      (active.length || environments.data.value?.some(item => item.locked_by_release_id))) {
      refreshLists(true)
    }
    if (drawerOpen.value && !lineage.busy.value &&
      (active.some(item => item.id === lineageId.value) || (lineage.data.value && inProgress(lineage.data.value.release)))) {
      silentLineage.value = true
      lineageRevision.value++
    }
  }, 5000)
})
onUnmounted(() => clearInterval(poll))
</script>

<template>
  <section class="page">
    <ProjectHeader :project-id="project" :projects="projects.data.value" section="deployments" fallback-title="Deployments"
      :disabled="action.busy.value" :route-scoped="Boolean(props.id)"
      @select="project = $event; drawerOpen = false; silentPoll = false; action.error.value = undefined">
      <template #actions>
        <el-button v-if="project" :loading="refreshing" @click="refreshLists()">
          <RefreshCw v-if="!refreshing" :size="15" />{{ t('Refresh') }}
        </el-button>
      </template>
    </ProjectHeader>
    <Failure :error="projects.error.value || (!environmentOpen && !releaseOpen && !decommissionOpen ? action.error.value : undefined)" />
    <ProjectChoices v-if="!project && projects.data.value?.length === 0" :projects="projects.data.value"
      hint="Choose a project to manage its deployment environments and releases." @select="project = $event" />
    <template v-if="project">
      <section class="panel">
        <div class="section-head"><h2>{{ t('Deployment Environments') }}</h2>
          <el-button :disabled="action.busy.value" @click="openEnvironment()"><Plus :size="16" />{{ t('New Environment') }}</el-button>
        </div>
        <Failure :error="environments.error.value" />
        <el-table v-loading="environments.busy.value && environments.data.value === undefined" :data="environments.data.value ?? []" :empty-text="t('No deployment environments yet')" size="small" row-key="id">
          <DeploymentEnvironmentColumn prop="name" :label="t('Name')" min-width="110" />
          <DeploymentEnvironmentColumn :label="t('Deploy Mode')" min-width="155"><template #default="{ row }">{{ t(row.deploy_mode ?? 'MANAGED_IMAGE') }}</template></DeploymentEnvironmentColumn>
          <DeploymentEnvironmentColumn :label="t('Target & Probe')" min-width="210"><template #default="{ row }">
            <span>{{ t(row.target_type ?? 'LOCAL_COMPOSE') }}</span>
            <span v-if="row.ssh_host" class="meta"> · {{ row.ssh_user }}@{{ row.ssh_host }}:{{ row.ssh_port ?? 22 }}</span>
            <div class="meta">
              <span v-if="row.entry_service">{{ row.entry_service }} · </span>:{{ row.container_port ?? 8080 }}{{ row.probe_mode === 'TCP' ? ' (TCP)' : (row.health_path ?? '/health') }}
            </div>
          </template></DeploymentEnvironmentColumn>
          <DeploymentEnvironmentColumn :label="t('Manual Approval')" min-width="120"><template #default="{ row }">{{ t(row.require_manual_approval ? 'Required' : 'Automatic') }}</template></DeploymentEnvironmentColumn>
          <DeploymentEnvironmentColumn :label="t('Deployment Lock')" min-width="120"><template #default="{ row }">
            <el-button v-if="row.locked_by_release_id" link @click="showLineage(row.locked_by_release_id)">
              <el-tag type="warning" :title="row.locked_by_release_id">{{ t('Locked') }}</el-tag>
            </el-button>
            <el-tag v-else type="success">{{ t('Available') }}</el-tag>
          </template></DeploymentEnvironmentColumn>
          <DeploymentEnvironmentColumn :label="t('Current Healthy Release')" min-width="155"><template #default="{ row }">
            <el-button v-if="row.current_healthy_release_id" link type="primary" :title="row.current_healthy_release_id"
              @click="showLineage(row.current_healthy_release_id)">{{ row.current_healthy_release_id.slice(0, 12) }}</el-button>
            <span v-else>—</span>
          </template></DeploymentEnvironmentColumn>
          <DeploymentEnvironmentColumn :label="t('Action')" min-width="235"><template #default="{ row }">
            <div class="toolbar">
              <el-button size="small" plain :disabled="!!row.locked_by_release_id" @click="openEnvironment(row)">{{ t('Edit') }}</el-button>
              <el-button
                v-if="isAdmin && row.current_healthy_release_id"
                size="small"
                type="danger"
                plain
                data-testid="decommission-env-btn"
                :disabled="!!row.locked_by_release_id || hasActiveRelease(row.id) || action.busy.value"
                @click="openDecommission(row)"
              >{{ t('Decommission Environment') }}</el-button>
            </div>
          </template></DeploymentEnvironmentColumn>
        </el-table>
      </section>
      <section class="panel">
        <div class="section-head"><h2>{{ t('Releases History') }}</h2>
          <el-button type="primary" :disabled="!environments.data.value?.length || action.busy.value" @click="openRelease">{{ t('New Release') }}</el-button>
        </div>
        <Failure :error="releases.error.value" />
        <el-table v-loading="releases.busy.value && releases.data.value === undefined" :data="releases.data.value ?? []" :empty-text="t('No releases yet')" size="small" row-key="id">
          <ReleaseColumn :label="t('Environment')" min-width="115"><template #default="{ row }">{{ environmentById.get(row.environment_id)?.name ?? row.environment_id }}</template></ReleaseColumn>
          <ReleaseColumn prop="image_tag" :label="t('Image Tag')" min-width="135" show-overflow-tooltip />
          <ReleaseColumn :label="t('Status')" min-width="115"><template #default="{ row }">
            <div class="badge-row"><Status :value="row.status" /><el-tag v-if="row.is_rollback" type="warning" size="small">{{ t('Rollback') }}</el-tag></div>
          </template></ReleaseColumn>
          <ReleaseColumn :label="t('Time')" min-width="138"><template #default="{ row }">{{ time(row.created_at) }}</template></ReleaseColumn>
          <ReleaseColumn :label="t('Action')" min-width="210"><template #default="{ row }">
            <div class="toolbar">
              <el-button size="small" type="primary" plain @click="showLineage(row.id)">{{ t('Lineage & Health') }}</el-button>
              <el-button v-if="row.status === 'PENDING_APPROVAL'" size="small" type="success" plain :disabled="action.busy.value"
                @click="releaseAction(row, 'approve')">{{ t('Approve Release') }}</el-button>
              <el-button v-if="row.status === 'HEALTHY' || row.status === 'DEGRADED'" size="small" type="warning" plain :disabled="action.busy.value"
                @click="releaseAction(row, 'rollback')">{{ t('Rollback') }}</el-button>
            </div>
          </template></ReleaseColumn>
        </el-table>
      </section>
    </template>

    <el-dialog v-model="environmentOpen" :close-on-click-modal="false"
      @closed="environment.env_text = ''; environment.ssh_known_hosts = ''" :title="t(editingId ? 'Edit Environment' : 'New Environment')" width="640px">
      <form class="form-stack" @submit.prevent="saveEnvironment">
        <label v-if="!editingId">{{ t('Name') }}<el-input v-model="environment.name" placeholder="staging / production" required /></label>
        <div class="grid form-stack">
          <label>{{ t('Deploy Mode') }}
            <el-select v-model="environment.deploy_mode">
              <el-option value="REPO_COMPOSE" :label="t('REPO_COMPOSE')" />
              <el-option value="MANAGED_IMAGE" :label="t('MANAGED_IMAGE')" />
            </el-select>
          </label>
          <label>{{ t('Target Type') }}
            <el-select v-model="environment.target_type">
              <el-option value="LOCAL_COMPOSE" :label="t('LOCAL_COMPOSE')" />
              <el-option value="REMOTE_SSH_COMPOSE" :label="t('REMOTE_SSH_COMPOSE')" />
            </el-select>
          </label>
        </div>

        <div v-if="environment.deploy_mode === 'REPO_COMPOSE'" class="grid form-stack">
          <label>{{ t('Compose File') }}<el-input v-model="environment.compose_file" placeholder="docker-compose.yml" required /></label>
          <label>{{ t('Entry Service') }}
            <el-select v-model="environment.entry_service" filterable allow-create default-first-option placeholder="nginx / backend">
              <el-option v-for="svc in detectedServices" :key="svc" :value="svc" :label="svc" />
            </el-select>
          </label>
        </div>

        <div class="grid form-stack">
          <label>{{ t('Container Port') }}<el-input-number v-model="environment.container_port" :min="1" :max="65535" /></label>
          <label>{{ t('Probe Mode') }}
            <el-select v-model="environment.probe_mode">
              <el-option value="HTTP" :label="t('HTTP')" />
              <el-option value="TCP" :label="t('TCP')" />
            </el-select>
          </label>
        </div>

        <div v-if="environment.probe_mode === 'HTTP'" class="grid form-stack">
          <label>{{ t('Health Path') }}<el-input v-model="environment.health_path" placeholder="/health" required /></label>
          <label>{{ t('Ready Path (Optional)') }}<el-input v-model="environment.ready_path" :placeholder="t('Leave blank to skip /ready')" /></label>
        </div>

        <template v-if="environment.target_type === 'REMOTE_SSH_COMPOSE'">
          <div class="grid form-stack">
            <label>{{ t('SSH Host') }}<el-input v-model="environment.ssh_host" placeholder="203.0.113.10" required /></label>
            <label>{{ t('SSH Port') }}<el-input-number v-model="environment.ssh_port" :min="1" :max="65535" /></label>
          </div>
          <div class="grid form-stack">
            <label>{{ t('SSH User') }}<el-input v-model="environment.ssh_user" placeholder="root / ubuntu" required /></label>
            <label>{{ t('SSH Private Key Credential') }}
              <el-select v-model="environment.ssh_credential_id" :loading="sshCredentials.busy.value">
                <el-option v-for="cred in sshCredentials.data.value" :key="cred.id" :value="cred.id" :label="cred.name" />
              </el-select>
            </label>
          </div>
          <label>{{ t('SSH Known Hosts Fingerprint') }}
            <el-input v-model="environment.ssh_known_hosts" type="textarea" :rows="2" :placeholder="t('Paste ssh-keyscan line(s) for StrictHostKeyChecking')" :required="!editingId" />
          </label>
          <label>{{ t('Remote Deploy Directory') }}<el-input v-model="environment.remote_deploy_dir" placeholder="/opt/agentopsflow/my-project" /></label>
        </template>

        <div v-if="environment.existing_env_keys.length" class="badge-row">
          <span class="meta">{{ t('Configured Env Keys') }}:</span>
          <el-tag v-for="key in environment.existing_env_keys" :key="key" size="small">{{ key }}=********</el-tag>
        </div>
        <label>{{ t('Encrypted Environment Variables (.env)') }}
          <el-input v-model="environment.env_text" type="textarea" :rows="3" :placeholder="t('One KEY=VALUE per line (encrypted via AES-GCM, auto-redacted in logs)')" />
        </label>
        <label>{{ t('Allowed Host Bind Prefixes') }}
          <el-input v-model="environment.bind_prefixes_text" type="textarea" :rows="2" :placeholder="t('One absolute Linux path per line (e.g. /data/models, /opt/storage)')" />
        </label>

        <el-checkbox v-model="environment.require_manual_approval">{{ t('Require Manual Approval') }}</el-checkbox>
        <Failure :error="action.error.value" />
        <div class="toolbar dialog-footer">
          <el-button :disabled="action.busy.value" @click="environmentOpen = false">{{ t('Cancel') }}</el-button>
          <el-button native-type="submit" type="primary" :loading="action.busy.value"
            :disabled="(!editingId && !environment.name.trim()) || (environment.deploy_mode === 'REPO_COMPOSE' && !environment.entry_service.trim())">
            {{ t(editingId ? 'Save' : 'Create') }}
          </el-button>
        </div>
      </form>
    </el-dialog>

    <el-dialog v-model="releaseOpen" :close-on-click-modal="false" :title="t('New Release')" width="520px">
      <form class="form-stack" @submit.prevent="createRelease">
        <label>{{ t('Environment') }}<el-select v-model="draft.environment_id" filterable>
          <el-option v-for="item in environments.data.value" :key="item.id" :value="item.id" :label="`${item.name} (${t(item.deploy_mode ?? 'MANAGED_IMAGE')})`" :disabled="!!item.locked_by_release_id" />
        </el-select></label>
        <label>{{ t('Pipeline Run') }}<el-select v-model="draft.pipeline_run_id" filterable :loading="runs.busy.value">
          <el-option v-for="item in runs.data.value" :key="item.id" :value="item.id"
            :label="[t(item.status), isSnapshotRun(item) ? t('Snapshot') : item.branch, item.commit_sha?.slice(0, 8) ?? '—', time(item.created_at)].join(' · ')" />
        </el-select></label>
        <code v-if="selectedRun" class="sha">{{ selectedRun.commit_sha }}</code>
        <el-alert v-if="isRepoComposeRelease" type="info" :closable="false" :title="t('Commit-Pinned Repository Compose Bundle')" />
        <template v-else>
          <label>{{ t('Commit-Tagged Image') }}<el-input v-model="draft.image_tag" required /></label>
          <label>{{ t('Image Digest') }}<el-input v-model="draft.image_digest" required /></label>
        </template>
        <Failure :error="runs.error.value || action.error.value" />
        <div class="toolbar dialog-footer">
          <el-button :disabled="action.busy.value" @click="releaseOpen = false">{{ t('Cancel') }}</el-button>
          <el-button native-type="submit" type="primary" :loading="action.busy.value"
            :disabled="!draft.environment_id || !selectedRun || (!isRepoComposeRelease && (!draft.image_tag.trim() || !draft.image_digest.trim()))">{{ t('Create') }}</el-button>
        </div>
      </form>
    </el-dialog>

    <el-dialog v-model="decommissionOpen" :close-on-click-modal="false"
      @closed="decommissionTarget = null; decommissionDraft.reason = ''; decommissionDraft.confirm_external_stopped = false"
      :title="t('Decommission Environment') + (decommissionTarget ? ` · ${decommissionTarget.name}` : '')" width="520px">
      <form class="form-stack" @submit.prevent="submitDecommission">
        <el-alert
          type="warning"
          :closable="false"
          show-icon
          :title="t('Decommissioning clears this environment\'s active healthy release pointer in AgentOpsFlow so the environment or project can be retired safely. Historical release records are preserved, and external containers or services are NEVER stopped automatically.')"
        />
        <div v-if="decommissionTarget?.current_healthy_release_id" class="meta">
          {{ t('Current Healthy Release') }}: <code>{{ decommissionTarget.current_healthy_release_id.slice(0, 12) }}</code>
        </div>
        <label>{{ t('Decommission Reason') }}
          <el-input
            v-model="decommissionDraft.reason"
            data-testid="decommission-reason-input"
            type="textarea"
            :rows="2"
            :maxlength="256"
            :placeholder="t('Describe how external containers/services were stopped or handed off')"
            required
          />
        </label>
        <el-checkbox v-model="decommissionDraft.confirm_external_stopped" data-testid="decommission-confirm-checkbox">
          {{ t('I confirm that external containers/services for this environment have been stopped or safely handed off.') }}
        </el-checkbox>
        <Failure :error="action.error.value" />
        <div class="toolbar dialog-footer">
          <el-button :disabled="action.busy.value" @click="decommissionOpen = false">{{ t('Cancel') }}</el-button>
          <el-button
            native-type="submit"
            type="danger"
            data-testid="confirm-decommission-btn"
            :loading="action.busy.value"
            :disabled="!canSubmitDecommission"
          >{{ t('Confirm Decommission') }}</el-button>
        </div>
      </form>
    </el-dialog>

    <el-drawer v-model="drawerOpen" :title="t('Release Lineage')" size="min(690px, 94vw)">
      <div class="section-head drawer-toolbar">
        <div class="badge-row">
          <code :title="lineageId">{{ lineageId.slice(0, 12) }}</code>
          <Status v-if="lineage.data.value" :value="lineage.data.value.release.status" />
        </div>
        <el-button size="small" :loading="lineage.busy.value && !silentLineage" @click="refreshLineage">
          <RefreshCw v-if="!(lineage.busy.value && !silentLineage)" :size="14" />{{ t('Refresh') }}
        </el-button>
      </div>
      <Failure :error="lineage.error.value" />
      <div v-loading="lineage.busy.value && !lineage.data.value" class="lineage-body">
        <ReleaseLineageDrawer v-if="lineage.data.value" :lineage="lineage.data.value" @release="showLineage" />
      </div>
    </el-drawer>
  </section>
</template>

<style scoped>
.lineage-body { min-height: 160px; }
</style>
