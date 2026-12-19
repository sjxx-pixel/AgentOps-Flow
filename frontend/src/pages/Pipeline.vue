<script setup lang="ts">
import { ElInputNumber, ElRadioButton, ElRadioGroup } from 'element-plus'
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { ApiError, useApi } from '../api'
import { parseParameters, useAction } from '../async'
import { projectPath, stageKeys, type Blueprint, type BlueprintInput, type Branch, type Commit, type Dataset, type DatasetVersion, type ModelSettings, type Page, type Preview, type Project } from '../contracts'
import { datasetPath, useLatest } from '../evaluation'
import { t } from '../i18n'
import { Download, RefreshCw, Save } from 'lucide-vue-next'
import Failure from '../components/Failure.vue'
import ProjectHeader from '../components/ProjectHeader.vue'
import { useProjectContext } from '../projectContext'

const props = defineProps<{ id: string }>()
const path = projectPath(props.id), endpoint = path + '/pipeline-blueprints'
const api = useApi()
const projectContext = useProjectContext()
const initial = useAction(), refs = useAction(), save = useAction()
const project = ref<Project>(), revision = ref<number>(), branch = ref(''), commit = ref('')
const branches = ref<Branch[]>([]), commits = ref<Commit[]>([])
const mode = ref<BlueprintInput['existing_jenkinsfile_mode']>('GENERATED')
const cron = ref(''), poll = ref('')
const ready = ref(false), saved = ref(false)
const stages = reactive(stageKeys.map(key => ({ key, enabled: key === 'checkout', timeout: undefined as number | undefined, script: '', json: '{}' })))
const enabledOnly = ref(false)
const enabledCount = computed(() => stages.filter(stage => stage.enabled).length)
const invalidParameters = computed(() => new Set(stages.filter(stage => {
  try { parseParameters(stage.json); return false } catch { return true }
}).map(stage => stage.key)))
const evalStage = stages.find(row => row.key === 'eval')!
const datasetVersions = useLatest(() => ready.value && evalStage.enabled, async (enabled, signal) => {
  if (!enabled) return []
  const datasets = await api.all<Dataset>('/datasets?' + new URLSearchParams({ project_id: props.id }), signal)
  return Promise.all(datasets.map(async dataset => ({
    ...dataset, versions: await api.all<DatasetVersion>(datasetPath(dataset.id) + '/versions', signal),
  })))
})
const evalParameters = computed(() => {
  try { return parseParameters(evalStage.json) } catch { return undefined }
})
const selectedVersion = computed(() => typeof evalParameters.value?.dataset_version_id === 'string' ? evalParameters.value.dataset_version_id : '')
const selectedDataset = computed(() => datasetVersions.data.value?.find(dataset => dataset.versions.some(version => version.id === selectedVersion.value)))
const modelSettings = useLatest(() => ready.value && evalStage.enabled && mode.value === 'GENERATED', async (enabled, signal) => {
  if (!enabled) return
  try { return await api.json<ModelSettings>('/settings/models', { signal }) } catch (error) {
    if (!(error instanceof ApiError) || error.status !== 403) throw error
  }
})
const modelProfiles = computed(() => modelSettings.data.value?.profiles ?? [])
const defaultModelProfile = computed(() => modelSettings.data.value?.default_profile_id ?? null)
const liveMetrics = ['Faithfulness', 'AnswerRelevancy', 'MultiTurnConsistency', 'SourceAttributionAccuracy']
const profileFields = [
  { key: 'target_profile_id', label: 'Target Model Profile' },
  { key: 'judge_profile_id', label: 'Judge Model Profile' },
] as const
type ProfileField = typeof profileFields[number]['key']
type EvalMode = 'deterministic' | 'live'
const modelConfig = computed(() => {
  const config = evalParameters.value?.model_config_json
  return config && typeof config === 'object' && !Array.isArray(config) ? config as Record<string, unknown> : undefined
})
const evalMode = computed<EvalMode>(() => modelConfig.value?.mode === 'live' ? 'live' : 'deterministic')
const evalConcurrency = computed(() => typeof evalParameters.value?.eval_concurrency === 'number'
  ? evalParameters.value.eval_concurrency : evalMode.value === 'live' ? 4 : 1)
const totalTrials = computed(() => typeof evalParameters.value?.total_trials === 'number' ? evalParameters.value.total_trials : 1)
function setEvalOption(key: 'eval_concurrency' | 'total_trials' | 'allow_cache', value: number | boolean | undefined) {
  if (!evalParameters.value || value === undefined) return
  evalStage.json = JSON.stringify({ ...evalParameters.value, [key]: value })
}
function profileId(field: ProfileField) {
  const id = modelConfig.value?.[field]
  return typeof id === 'string' ? id : ''
}
function configureEval(nextMode: EvalMode, field?: ProfileField, id = '') {
  if (!evalParameters.value) return
  const config = nextMode === 'live' ? {
    mode: nextMode,
    target_profile_id: (field === 'target_profile_id' ? id : profileId('target_profile_id')).trim() || defaultModelProfile.value,
    judge_profile_id: (field === 'judge_profile_id' ? id : profileId('judge_profile_id')).trim() || defaultModelProfile.value,
    metrics: liveMetrics,
  } : { mode: nextMode }
  evalStage.json = JSON.stringify({ ...evalParameters.value, model_config_json: config })
}
function selectVersion(id: string) {
  if (!evalParameters.value) return
  const parameters = { ...evalParameters.value }
  if (id) parameters.dataset_version_id = id
  else delete parameters.dataset_version_id
  evalStage.json = JSON.stringify(parameters)
}
const preview = ref<Preview>(), previewError = ref<ApiError>(), previewBusy = ref(false), refresh = ref(0)
const scriptStages = new Set(['dependency_setup', 'lint', 'unit_tests', 'integration_tests', 'eval'])
const ciPresetStages = new Set(['checkout', 'dependency_setup', 'lint', 'unit_tests', 'gate'])
const aiCiPresetStages = new Set(['checkout', 'dependency_setup', 'lint', 'unit_tests', 'eval', 'gate'])
function applyPreset(enabledStages: Set<string>) {
  mode.value = 'GENERATED'
  for (const row of stages) {
    row.enabled = enabledStages.has(row.key)
  }
}
const detectedCommit = ref('')
const commitBusy = ref(false), commitError = ref<ApiError>()
const branchOptions = computed(() => [...new Set([project.value?.default_branch ?? '', ...branches.value.map(item => item.name)])].filter(Boolean))
function payload(): BlueprintInput {
  return {
    existing_jenkinsfile_mode: mode.value,
    schedule_cron: cron.value.trim() || null, poll_scm_cron: poll.value.trim() || null,
    commit_sha: commit.value || undefined,
    branch: branch.value || undefined,
    stages: stages.map(row => {
      const parameters = parseParameters(row.json)
      if (row.timeout !== undefined && row.timeout !== null) parameters.timeout_minutes = row.timeout
      if (row.script.trim()) parameters.script = row.script
      return { key: row.key, enabled: row.enabled, parameters }
    }),
  }
}
onMounted(() => {
  void initial.run(async () => {
    const [record, result] = await Promise.all([
      api.json<Project>(path), api.json<Page<Blueprint>>(endpoint + '?page_size=1'),
    ])
    project.value = record
    projectContext.rememberProject(record)
    branch.value = record.default_branch ?? ''
    const latest = result.items[0]
    revision.value = latest?.revision ?? 0
    if (latest) {
      mode.value = latest.existing_jenkinsfile_mode
      const config = latest.stage_config_json
      commit.value = latest.commit_sha ?? (Array.isArray(config) ? undefined : config.commit_sha) ?? ''
      cron.value = latest.schedule_cron ?? ''
      poll.value = latest.poll_scm_cron ?? ''
      const configured = Array.isArray(config) ? config : config.stages
      for (const row of stages) {
        const stage = configured?.find(value => value.key === row.key)
        row.enabled = stage?.enabled ?? false
        const { timeout_minutes, script, ...parameters } = stage?.parameters ?? {}
        row.timeout = typeof timeout_minutes === 'number' ? timeout_minutes : undefined
        row.script = typeof script === 'string' ? script : ''
        row.json = JSON.stringify(parameters)
      }
    }
    ready.value = true
  })
  void refs.run(async () => { branches.value = await api.all<Branch>(path + '/branches') })
})
watch(branch, async (value, previous, cleanup) => {
  const controller = new AbortController()
  cleanup(() => controller.abort())
  if (previous) commit.value = ''
  commits.value = []
  commitError.value = undefined
  if (!value) return
  commitBusy.value = true
  try {
    commits.value = (await api.json<Page<Commit>>(path + '/commits?' + new URLSearchParams({ branch: value, page_size: '50' }), { signal: controller.signal })).items
    if (!commit.value) commit.value = commits.value[0]?.sha ?? ''
  } catch (error) {
    if (!controller.signal.aborted) commitError.value = error as ApiError
  } finally { if (!controller.signal.aborted) commitBusy.value = false }
})
watch([ready, mode, cron, poll, branch, commit, stages, refresh], (_, __, cleanup) => {
  if (!ready.value) return
  saved.value = false
  preview.value = undefined
  previewError.value = undefined
  previewBusy.value = true
  const controller = new AbortController()
  const timer = setTimeout(async () => {
    try {
      const result = await api.json<Preview>(endpoint + '/preview', { method: 'POST', body: payload(), signal: controller.signal })
      if (controller.signal.aborted) return
      preview.value = result
      detectedCommit.value = result.existing_jenkinsfile_detected ? result.commit_sha ?? commit.value : ''
    } catch (error) {
      if (!controller.signal.aborted) previewError.value = error as ApiError
    } finally { if (!controller.signal.aborted) previewBusy.value = false }
  }, 400)
  cleanup(() => { clearTimeout(timer); controller.abort() })
}, { deep: true })
function persist() {
  return save.run(async () => {
    if (!preview.value || !ready.value || saved.value) return
    const submitted = preview.value
    const result = await api.json<Blueprint>(endpoint, { method: 'POST', body: { ...payload(), expected_revision: revision.value } })
    revision.value = result.revision
    saved.value = submitted === preview.value
  })
}
function download() {
  if (!preview.value) return
  const url = URL.createObjectURL(new Blob([preview.value.rendered_jenkinsfile], { type: 'text/plain;charset=utf-8' }))
  const link = document.createElement('a')
  link.href = url
  link.download = 'Jenkinsfile'
  link.click()
  setTimeout(() => URL.revokeObjectURL(url), 0)
}
</script>
<template>
  <section class="page">
    <ProjectHeader :project-id="id" :project-name="project?.name" section="pipeline" fallback-title="Pipeline Designer" />
    <Failure :error="initial.error.value" />
    <section class="panel" v-loading="initial.busy.value">
      <div class="section-head">
        <h2>{{ t('Pipeline Blueprint') }} <span v-if="revision" class="meta">#{{ revision }}</span></h2>
        <div v-if="ready" class="toolbar">
          <el-button size="small" :disabled="save.busy.value" @click="applyPreset(ciPresetStages)">{{ t('Load Recommended CI Preset') }}</el-button>
          <el-button size="small" :disabled="save.busy.value" @click="applyPreset(aiCiPresetStages)">{{ t('Load Recommended AI CI Preset') }}</el-button>
        </div>
      </div>
      <Failure :error="refs.error.value || commitError" />
      <div v-if="ready" class="form-stack">
        <div class="grid">
          <label>{{ t('Branch') }}<el-select v-model="branch" filterable :loading="refs.busy.value"><el-option v-for="name in branchOptions" :key="name" :label="name" :value="name" /></el-select></label>
          <label>{{ t('Commit') }}<el-select v-model="commit" filterable :loading="commitBusy" :placeholder="t('Select a commit')" :no-data-text="t('No commits found')">
            <el-option v-if="commit && !commits.some(row => row.sha === commit)" :label="commit" :value="commit" />
            <el-option v-for="row in commits" :key="row.sha" :label="row.sha.slice(0, 10) + ' · ' + row.subject" :value="row.sha" />
          </el-select></label>
        </div>
        <el-alert v-if="detectedCommit && detectedCommit === (commit || preview?.commit_sha)" :title="t('Jenkinsfile detected at the selected commit.')" type="warning" :closable="false" />
        <div class="grid schedule">
          <label>{{ t('Mode') }}<el-radio-group v-model="mode"><el-radio-button value="GENERATED">{{ t('GENERATED') }}</el-radio-button><el-radio-button value="EXISTING">{{ t('EXISTING') }}</el-radio-button></el-radio-group></label>
          <label>{{ t('Schedule cron') }}<el-input v-model="cron" placeholder="H 2 * * *" /></label>
          <label>{{ t('SCM poll cron') }}<el-input v-model="poll" placeholder="H/15 * * * *" /></label>
        </div>
      </div>
    </section>
    <div v-if="ready" class="designer">
      <section class="panel stage-list">
        <div class="section-head">
          <h2>{{ t('Stages') }} <span class="meta">{{ enabledCount }} / {{ stages.length }}</span></h2>
          <el-checkbox v-model="enabledOnly">{{ t('Show enabled only') }}</el-checkbox>
        </div>
        <p v-if="enabledOnly && !enabledCount" class="meta">{{ t('No stages enabled') }}</p>
        <div v-for="(row, index) in stages" v-show="!enabledOnly || row.enabled || invalidParameters.has(row.key)"
          :key="row.key" class="stage-row" :class="{ enabled: row.enabled }">
          <div class="stage-label">
            <span class="index">{{ String(index + 1).padStart(2, '0') }}</span>
            <el-switch v-model="row.enabled" :aria-label="t('Enabled') + ' · ' + t(row.key)" />
            <strong>{{ t(row.key) }}</strong>
          </div>
          <div v-if="row.enabled || invalidParameters.has(row.key)" class="stage-fields form-stack">
            <template v-if="row.enabled">
              <label>{{ t('Timeout (minutes)') }}
                <el-input-number v-model="row.timeout" :min="1" :max="1440" :precision="0" controls-position="right" />
              </label>
              <label v-if="scriptStages.has(row.key)">{{ t('Script override') }}<el-input v-model="row.script" /></label>
            </template>
            <label class="parameters">{{ t('Parameters (JSON)') }}
              <el-input v-model="row.json" :aria-invalid="invalidParameters.has(row.key)" />
              <span v-if="invalidParameters.has(row.key)" class="invalid">{{ t('Enter a valid JSON object.') }}</span>
            </label>
            <div v-if="row.key === 'eval' && row.enabled" class="eval-settings form-stack">
              <div class="grid">
                <label>{{ t('Dataset Version') }}
                  <el-select :model-value="selectedVersion" clearable filterable :disabled="!evalParameters" :loading="datasetVersions.busy.value" @change="selectVersion">
                    <el-option v-if="selectedVersion && !selectedDataset" :value="selectedVersion" :label="selectedVersion" />
                    <el-option-group v-for="dataset in datasetVersions.data.value?.filter(item => item.versions.length)" :key="dataset.id" :label="dataset.name">
                      <el-option v-for="version in dataset.versions" :key="version.id" :value="version.id" :label="version.version_tag" />
                    </el-option-group>
                  </el-select>
                  <Failure :error="datasetVersions.error.value" />
                </label>
                <label v-if="mode === 'GENERATED'">{{ t('Evaluation Mode') }}
                  <el-select :model-value="evalMode" :disabled="!evalParameters" @change="configureEval($event)">
                    <el-option value="deterministic" :label="t('Deterministic Fast Check')" />
                    <el-option value="live" :label="t('Live Target + Judge LLM Deep Eval')" />
                  </el-select>
                </label>
              </div>
              <div v-if="mode === 'GENERATED'" class="grid">
                <label>{{ t('Evaluation Concurrency') }}
                  <el-input-number :model-value="evalConcurrency" :min="1" :max="16" :precision="0" size="small"
                    :disabled="!evalParameters" @change="setEvalOption('eval_concurrency', $event)" />
                </label>
                <label>{{ t('Statistical Trials') }}
                  <el-input-number :model-value="totalTrials" :min="1" :max="5" :precision="0" size="small"
                    :disabled="!evalParameters" @change="setEvalOption('total_trials', $event)" />
                </label>
                <el-checkbox :model-value="evalParameters?.allow_cache === true" :disabled="!evalParameters"
                  @change="setEvalOption('allow_cache', $event === true)">{{ t('Enable Safe Evaluation Cache') }}</el-checkbox>
              </div>
              <template v-if="mode === 'GENERATED' && evalMode === 'live'">
                <Failure :error="modelSettings.error.value" />
                <div class="grid">
                  <label v-for="field in profileFields" :key="field.key">{{ t(field.label) }}
                    <el-select v-if="modelProfiles.length" :model-value="profileId(field.key)" :disabled="!evalParameters"
                      clearable filterable :value-on-clear="''" :placeholder="t(defaultModelProfile ? 'Use default model profile' : 'Select a model profile')" @change="configureEval('live', field.key, $event)">
                      <el-option v-if="profileId(field.key) && !modelProfiles.some(item => item.id === profileId(field.key))" :value="profileId(field.key)" :label="profileId(field.key)" />
                      <el-option v-for="profile in modelProfiles" :key="profile.id" :value="profile.id" :label="profile.name" />
                    </el-select>
                    <el-input v-else :model-value="profileId(field.key)" :disabled="!evalParameters || modelSettings.busy.value"
                      :placeholder="t('Enter a model profile ID')" @change="configureEval('live', field.key, $event)" />
                  </label>
                </div>
                <el-alert v-if="selectedDataset?.allow_external_llm === false" type="warning" :closable="false"
                  :title="t('This Eval Dataset disallows external model calls. Use Deterministic Fast Check for this dataset.')" />
              </template>
            </div>
          </div>
        </div>
      </section>
      <section class="panel preview">
        <div class="section-head">
          <h2>{{ t('Preview Jenkinsfile') }}</h2>
          <div class="toolbar">
            <el-button size="small" :loading="previewBusy" :disabled="!ready" @click="refresh++">
              <RefreshCw v-if="!previewBusy" :size="14" />{{ t('Refresh') }}
            </el-button>
            <el-button size="small" :disabled="!preview" @click="download"><Download :size="14" />{{ t('Download Jenkinsfile') }}</el-button>
          </div>
        </div>
        <Failure :error="previewError" />
        <pre v-if="preview" class="code-block" tabindex="0"><code>{{ preview.rendered_jenkinsfile.trimStart() }}</code></pre>
        <p v-else-if="previewBusy" class="meta" role="status">{{ t('Loading') }}</p>
        <el-empty v-else-if="!previewError" :description="t('No preview available')" :image-size="48" />
      </section>
    </div>
    <div v-if="ready" class="panel save-bar">
      <Failure v-if="save.error.value" :error="save.error.value" />
      <span v-if="saved" class="saved" role="status">{{ t('Blueprint saved') }} · #{{ revision }}</span>
      <span v-else-if="previewError" class="invalid" role="alert">{{ t('Review configuration') }}</span>
      <span v-else class="meta">{{ t('Active stages') }} · {{ enabledCount }} / {{ stages.length }}</span>
      <el-button type="primary" :disabled="!preview || !ready || saved" :loading="save.busy.value" @click="persist">
        <Save v-if="!save.busy.value" :size="16" />{{ t('Save Blueprint Revision') }}
      </el-button>
    </div>
  </section>
</template>

<style scoped>
.designer { display: grid; gap: 18px; grid-template-columns: minmax(0, 1fr); align-items: start; }
.stage-list { container-type: inline-size; }
.stage-list :deep(input) { scroll-margin-block: 100px; }
.save-bar .failure { flex-basis: 100%; margin: 0; }
@media (width >= 1050px) {
  .schedule { grid-template-columns: minmax(252px, 1fr) repeat(2, minmax(0, 1fr)); }
}

.stage-list .section-head { margin-bottom: 10px; }
.stage-row { padding: 8px 0; border-top: 1px solid var(--border); }
.stage-label { display: flex; align-items: center; gap: 11px; }
.stage-label strong { font-size: 14px; font-weight: 500; color: var(--muted); }
.enabled strong { color: var(--ink); font-weight: 600; }
.index { font-family: var(--mono); color: var(--muted); font-size: 12px; }
.stage-fields {
  display: grid;
  grid-template-columns: 144px repeat(2, minmax(0, 1fr));
  gap: 12px;
  margin: 8px 0 10px;
  animation: appear .16s var(--ease);
}

.parameters { grid-column-end: -1; }
.parameters:nth-child(2) { grid-column: 2 / -1; }
.parameters:only-child { grid-column: 1 / -1; }
.parameters :deep(input) { font-family: var(--mono); font-size: 13px; }
.eval-settings { grid-column: 1 / -1; }
.preview .code-block { max-height: 62vh; }
.invalid { color: var(--danger); }
.saved { color: var(--success); }
.save-bar {
  position: sticky;
  z-index: 5;
  bottom: 12px;
  display: flex;
  justify-content: space-between;
  flex-wrap: wrap;
  align-items: center;
  padding: 13px 18px;
  gap: 8px;
  box-shadow: 0 3px 22px rgb(20 40 85 / 10%);
}

@media (width >= 1310px) {
  .designer { grid-template-columns: minmax(0, 1.55fr) minmax(0, 1fr); }
  .preview { position: sticky; top: 80px; }
  .preview .code-block { max-height: max(220px, calc(100dvh - 320px)); }
}

@container (width < 530px) {
  .stage-fields, .eval-settings .grid { grid-template-columns: minmax(0, 1fr); }
  .parameters:nth-child(2) { grid-column: auto; }
}
</style>
