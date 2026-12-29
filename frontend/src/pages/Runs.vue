<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, shallowRef, watch } from 'vue'
import { Camera, Container, Play, RefreshCw, Upload } from 'lucide-vue-next'
import ProjectHeader from '../components/ProjectHeader.vue'
import { useProjectContext } from '../projectContext'
import { useRouter } from 'vue-router'
import { ApiError, useApi } from '../api'
import { parseParameters, useAction } from '../async'
import {
  isLocalOnlyProject,
  projectPath,
  runPath,
  runStatuses,
  type Blueprint,
  type Branch,
  type Commit,
  type GatePolicy,
  type Page,
  type Project,
  type ProjectLocalWorkspace,
  type Run,
  type SourceSnapshot,
} from '../contracts'
import { desktopGetStatus, isDesktopRuntime } from '../desktop'
import { t } from '../i18n'
import {
  captureLocalProjectSnapshot,
  listProjectSnapshots,
  snapshotOptionLabel,
  uploadProjectSnapshot,
} from '../snapshots'
import Failure from '../components/Failure.vue'
import Pager from '../components/Pager.vue'
import RunTable from '../components/RunTable.vue'

const props = defineProps<{ id: string }>()
const path = projectPath(props.id)
const router = useRouter()
const api = useApi()
const projectContext = useProjectContext()
const info = useAction(), revisions = useAction(), refs = useAction(), trigger = useAction(), snapshotAct = useAction()
const listBusy = ref(false), listError = shallowRef<ApiError>()
let listController: AbortController | null = null
let listSeq = 0
const result = ref<Page<Run>>(), project = ref<Project>(), gatePolicy = ref<GatePolicy>()
const blueprints = ref<Blueprint[]>([]), branches = ref<Branch[]>([]), commits = ref<Commit[]>([])
const snapshots = ref<SourceSnapshot[]>([]), canCaptureLocal = ref(false)
const snapshotFileInput = ref<HTMLInputElement>()
const inDesktop = isDesktopRuntime()
const desktopCiRunning = ref(true)
const page = ref(1), size = 20
const status = ref(''), branch = ref('')
const dialog = ref(false), commitBusy = ref(false), commitError = ref<ApiError>()
const form = reactive({ blueprint_id: '', branch: '', commit_sha: '', source_snapshot_id: '', json: '{}', run_eval: true })

const localOnly = computed(() => isLocalOnlyProject(project.value))
const selectedBlueprint = computed(() => blueprints.value.find(row => row.id === form.blueprint_id))
const branchOptions = computed(() => [...new Set([project.value?.default_branch ?? '', ...branches.value.map(row => row.name)])].filter(Boolean))
const pinned = computed(() => {
  const item = selectedBlueprint.value
  if (item?.existing_jenkinsfile_mode !== 'EXISTING') return undefined
  return item.commit_sha ?? (Array.isArray(item.stage_config_json) ? undefined : item.stage_config_json.commit_sha)
})
const canToggleEval = computed(() => {
  const bp = selectedBlueprint.value
  if (!bp || bp.existing_jenkinsfile_mode !== 'GENERATED') return false
  const configured = Array.isArray(bp.stage_config_json) ? bp.stage_config_json : bp.stage_config_json.stages
  return configured?.some(stage => stage.key === 'eval' && stage.enabled) ?? false
})
const policyRequiresEval = computed(() => {
  const policy = gatePolicy.value
  if (!policy?.enabled || policy.allow_skipped_eval) return false
  return policy.rules_json.some(rule => rule.source === 'EVAL' || rule.source === 'BASELINE_DELTA')
})
let pending: { signature: string; key: string } | undefined

function refreshDesktopCiStatus() {
  if (!inDesktop) return
  void desktopGetStatus().then(s => {
    if (s) desktopCiRunning.value = Boolean(s.ci_stack_running)
  })
}
function openDesktopCiEngine() {
  window.dispatchEvent(new CustomEvent('aof:open-ci-engine'))
}

async function load() {
  listController?.abort()
  const controller = new AbortController()
  listController = controller
  const seq = ++listSeq
  listBusy.value = true
  listError.value = undefined
  try {
    const query = new URLSearchParams({ page: String(page.value), page_size: String(size) })
    if (status.value) query.set('status', status.value)
    if (branch.value && !localOnly.value) query.set('branch', branch.value)
    const next = await api.json<Page<Run>>(path + '/runs?' + query, { signal: controller.signal })
    if (controller.signal.aborted || seq !== listSeq) return
    result.value = next
  } catch (cause) {
    if (controller.signal.aborted || seq !== listSeq) return
    listError.value = cause instanceof ApiError
      ? cause
      : new ApiError(0, 'CLIENT_ERROR', cause instanceof Error ? cause.message : typeof cause === 'string' ? cause : '')
  } finally {
    if (seq === listSeq) listBusy.value = false
  }
}
function go(next: number) { page.value = next; void load() }

onMounted(() => {
  refreshDesktopCiStatus()
  window.addEventListener('aof:ci-status-changed', refreshDesktopCiStatus)
  void load()
  void info.run(async () => {
    project.value = await api.json<Project>(path)
    projectContext.rememberProject(project.value)
    if (isLocalOnlyProject(project.value)) {
      const [snaps, wsView] = await Promise.all([
        listProjectSnapshots(api, props.id).catch(() => [] as SourceSnapshot[]),
        api.json<ProjectLocalWorkspace>(`/local-workspace/projects/${encodeURIComponent(props.id)}/workspace`).catch(() => null),
      ])
      snapshots.value = snaps
      canCaptureLocal.value = Boolean(wsView?.bindings?.some(b => b.host_status === 'ONLINE' && !b.root_revoked_at))
    } else {
      void refs.run(async () => { branches.value = await api.all<Branch>(path + '/branches') })
    }
  })
  void revisions.run(async () => { blueprints.value = await api.all<Blueprint>(path + '/pipeline-blueprints') })
  void api.json<GatePolicy>(path + '/quality-gate-policy').then(policy => { gatePolicy.value = policy }).catch(() => {})
})

onBeforeUnmount(() => {
  window.removeEventListener('aof:ci-status-changed', refreshDesktopCiStatus)
  listController?.abort()
  listController = null
})

watch([status, branch], () => go(1))
watch(() => form.branch, async (value, _, cleanup) => {
  const controller = new AbortController()
  cleanup(() => controller.abort())
  commits.value = []
  form.commit_sha = ''
  commitError.value = undefined
  if (!value || localOnly.value) return
  commitBusy.value = true
  try {
    commits.value = (await api.json<Page<Commit>>(path + '/commits?' + new URLSearchParams({ branch: value, page_size: '50' }), { signal: controller.signal })).items
  } catch (error) {
    if (!controller.signal.aborted) commitError.value = error as ApiError
  } finally { if (!controller.signal.aborted) commitBusy.value = false }
})

function open() {
  form.blueprint_id ||= blueprints.value[0]?.id ?? ''
  if (localOnly.value) {
    form.source_snapshot_id ||= snapshots.value[0]?.id ?? ''
  } else {
    form.branch = branch.value || project.value?.default_branch || ''
  }
  form.run_eval = true
  trigger.error.value = undefined
  snapshotAct.error.value = undefined
  dialog.value = true
}

function captureFreshSnapshot() {
  return snapshotAct.run(async () => {
    const captured = await captureLocalProjectSnapshot(api, props.id)
    snapshots.value = [captured, ...snapshots.value.filter(s => s.id !== captured.id)]
    form.source_snapshot_id = captured.id
  })
}

function onInlineUploadFile(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) return
  void snapshotAct.run(async () => {
    const uploaded = await uploadProjectSnapshot(api, props.id, file)
    snapshots.value = [uploaded, ...snapshots.value.filter(s => s.id !== uploaded.id)]
    form.source_snapshot_id = uploaded.id
  })
}

function submit() {
  return trigger.run(async () => {
    const body = localOnly.value
      ? {
          blueprint_id: form.blueprint_id,
          source_snapshot_id: form.source_snapshot_id || undefined,
          parameters: parseParameters(form.json),
          ...(canToggleEval.value && !form.run_eval ? { run_eval: false } : {}),
        }
      : {
          blueprint_id: form.blueprint_id,
          branch: form.branch || undefined,
          commit_sha: pinned.value || form.commit_sha || undefined,
          parameters: parseParameters(form.json),
          ...(canToggleEval.value && !form.run_eval ? { run_eval: false } : {}),
        }
    const signature = JSON.stringify(body)
    if (pending?.signature !== signature) pending = { signature, key: crypto.randomUUID() }
    let run: Run
    try {
      run = await api.json<Run>(path + '/runs', { method: 'POST', body, idempotencyKey: pending.key })
    } catch (error) {
      if (error instanceof ApiError && error.status >= 400 && error.status < 500) pending = undefined
      throw error
    }
    pending = undefined
    dialog.value = false
    await router.push(runPath(run.id))
  })
}
</script>

<template>
  <section class="page">
    <ProjectHeader :project-id="id" :project-name="project?.name" section="runs" fallback-title="Pipeline Runs">
      <template #actions>
        <el-button type="primary" :disabled="project?.status !== 'ACTIVE' || !blueprints.length"
          :loading="revisions.busy.value || info.busy.value" @click="open">
          <Play v-if="!revisions.busy.value && !info.busy.value" :size="16" />{{ t('Trigger Run') }}
        </el-button>
      </template>
    </ProjectHeader>
    <el-alert v-if="project?.status === 'ARCHIVED'" :title="t('Restore this project before starting a run.')" type="info" show-icon :closable="false" />
    <el-alert v-else-if="project && !revisions.busy.value && !revisions.error.value && !blueprints.length"
      :title="t('Save a blueprint revision before starting a run.')" type="info" show-icon :closable="false">
      <RouterLink :to="path + '/pipeline'" class="nav-btn nav-btn--subtle nav-btn--sm">{{ t('Configure pipeline') }}</RouterLink>
    </el-alert>
    <section class="panel" v-loading="listBusy && !result">
      <div class="section-head">
        <div class="filters">
          <el-select v-model="status" :placeholder="t('All statuses')" :aria-label="t('Status')">
            <el-option :label="t('All statuses')" value="" />
            <el-option v-for="item in runStatuses" :key="item" :label="t(item)" :value="item" />
          </el-select>
          <el-select v-if="!localOnly" v-model="branch" filterable :aria-label="t('Branch')" clearable :value-on-clear="''" :loading="refs.busy.value" :placeholder="t('Branch')" :no-data-text="t('No branches found')">
            <el-option v-for="row in branches" :key="row.name" :label="row.name" :value="row.name" />
          </el-select>
        </div>
        <div class="toolbar">
          <el-button v-if="status || branch" link type="primary" @click="status = ''; branch = ''">{{ t('Clear filters') }}</el-button>
          <el-button :loading="listBusy" @click="load"><RefreshCw v-if="!listBusy" :size="15" />{{ t('Refresh') }}</el-button>
        </div>
      </div>
      <Failure :error="listError || info.error.value || revisions.error.value || refs.error.value" />
      <RunTable v-if="result" :rows="result.items" :blueprints="blueprints" :filtered="!!(branch || status)" />
      <Pager :page="page" :size="size" :total="result?.total ?? 0" :busy="listBusy" @change="go" />
    </section>

    <el-dialog v-model="dialog" :title="t('Trigger Run')" width="530">
      <Failure :error="trigger.error.value || commitError || snapshotAct.error.value" />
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
      <form class="form-stack" @submit.prevent="submit">
        <label>{{ t('Pipeline Blueprint') }}
          <el-select v-model="form.blueprint_id" :placeholder="t('Select a Blueprint revision')">
            <el-option v-for="item in blueprints" :key="item.id" :label="'#' + item.revision + ' · ' + t(item.existing_jenkinsfile_mode)" :value="item.id" />
          </el-select>
        </label>

        <template v-if="localOnly">
          <label>{{ t('Source Snapshot') }}
            <el-select
              v-model="form.source_snapshot_id"
              filterable
              :loading="snapshotAct.busy.value"
              :placeholder="t('Select a Source Snapshot')"
              :no-data-text="t('No Source Snapshots yet')"
              data-testid="trigger-snapshot-select"
            >
              <el-option v-for="snap in snapshots" :key="snap.id" :label="snapshotOptionLabel(snap)" :value="snap.id" />
            </el-select>
          </label>
          <div class="toolbar">
            <el-button
              v-if="canCaptureLocal"
              size="small"
              :loading="snapshotAct.busy.value"
              data-testid="trigger-capture-fresh-snapshot-btn"
              @click="captureFreshSnapshot"
            >
              <Camera v-if="!snapshotAct.busy.value" :size="14" />{{ t('+ Capture Fresh Local Snapshot') }}
            </el-button>
            <el-button
              size="small"
              :disabled="snapshotAct.busy.value"
              data-testid="trigger-upload-snapshot-btn"
              @click="snapshotFileInput?.click()"
            >
              <Upload :size="14" />{{ t('+ Upload Archive') }}
            </el-button>
            <input ref="snapshotFileInput" type="file" accept=".tar.gz,.tgz,.zip" class="visually-hidden" @change="onInlineUploadFile">
          </div>
        </template>
        <template v-else>
          <label>{{ t('Branch') }}
            <el-select v-model="form.branch" filterable :no-data-text="t('No branches found')">
              <el-option v-for="name in branchOptions" :key="name" :label="name" :value="name" />
            </el-select>
          </label>
          <label v-if="pinned">{{ t('Commit') }}<el-input :model-value="pinned" readonly /></label>
          <label v-else>{{ t('Commit') }}
            <el-select v-model="form.commit_sha" filterable clearable :value-on-clear="''" :loading="commitBusy" :placeholder="t('Use branch head')" :no-data-text="t('No commits found')">
              <el-option v-for="row in commits" :key="row.sha" :label="row.sha.slice(0, 10) + ' · ' + row.subject" :value="row.sha" />
            </el-select>
          </label>
        </template>

        <div v-if="canToggleEval" class="form-stack">
          <el-switch v-model="form.run_eval" :active-text="t('Run AI Evaluation')" />
          <el-alert v-if="!form.run_eval && policyRequiresEval" type="warning" show-icon :closable="false"
            :title="t('Quality Gate currently requires AI evaluation rules')">
            {{ t('Skipping AI evaluation on this run will cause the Quality Gate to report MISSING_REPORT unless you enable Allow Skipping AI Evaluation in Quality Gates.') }}
            <RouterLink :to="path + '/quality-gate'">{{ t('Quality Gates') }}</RouterLink>
          </el-alert>
          <el-alert v-else-if="!form.run_eval" type="info" show-icon :closable="false"
            :title="t('AI evaluation will be skipped for this run. Traditional lint and unit tests still run; protected environments still require AI evaluation evidence.')" />
        </div>
        <label>{{ t('Parameters (JSON)') }}<el-input v-model="form.json" type="textarea" :rows="3" /></label>
        <div class="toolbar dialog-footer">
          <el-button :disabled="trigger.busy.value" @click="dialog = false">{{ t('Cancel') }}</el-button>
          <el-button
            type="primary"
            native-type="submit"
            :disabled="!form.blueprint_id || (localOnly && !form.source_snapshot_id)"
            :loading="trigger.busy.value"
          >
            {{ t('Trigger Run') }}
          </el-button>
        </div>
      </form>
    </el-dialog>
  </section>
</template>
