<script setup lang="ts">
import { ElInputNumber, ElRadioButton, ElRadioGroup } from 'element-plus'
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { ApiError, useApi } from '../api'
import { parseParameters, useAction } from '../async'
import {
  evalProviderIds,
  isLocalOnlyProject,
  projectPath,
  promptfooSuites,
  SEMVER_PATTERN,
  stageKeys,
  sutProtocols,
  type Blueprint,
  type BlueprintInput,
  type Branch,
  type Commit,
  type Dataset,
  type DatasetVersion,
  type EvalEngineConfig,
  type EvalProviderId,
  type KnowledgeSnapshot,
  type ModelSettings,
  type Page,
  type Preview,
  type Project,
  type ProjectLocalWorkspace,
  type PromptfooSuite,
  type SourceSnapshot,
  type StackProfile,
  type SutProtocol,
} from '../contracts'
import { datasetPath, useLatest } from '../evaluation'
import { t } from '../i18n'
import {
  captureLocalProjectSnapshot,
  listProjectSnapshots,
  snapshotOptionLabel,
  uploadProjectSnapshot,
} from '../snapshots'
import { Camera, Download, RefreshCw, Save, Upload } from 'lucide-vue-next'
import Failure from '../components/Failure.vue'
import ProjectHeader from '../components/ProjectHeader.vue'
import { useProjectContext } from '../projectContext'

const props = defineProps<{ id: string }>()
const path = projectPath(props.id), endpoint = path + '/pipeline-blueprints'
const api = useApi()
const projectContext = useProjectContext()
const initial = useAction(), refs = useAction(), save = useAction(), snapshotAct = useAction()
const project = ref<Project>(), revision = ref<number>(), branch = ref(''), commit = ref('')
const stackProfile = ref<StackProfile | null>(null)
const hasKnownContainerManifests = computed(() => Array.isArray(stackProfile.value?.effective?.container_manifests))
const hasContainerManifest = computed(() => (stackProfile.value?.effective?.container_manifests?.length ?? 0) > 0)
const noContainerManifest = computed(() => hasKnownContainerManifests.value && !hasContainerManifest.value)
const branches = ref<Branch[]>([]), commits = ref<Commit[]>([])
const snapshots = ref<SourceSnapshot[]>([]), selectedSnapshotId = ref(''), canCaptureLocal = ref(false)
const snapshotFileInput = ref<HTMLInputElement>()
const isLocalOnly = computed(() => isLocalOnlyProject(project.value))
const mode = ref<BlueprintInput['existing_jenkinsfile_mode']>('GENERATED')
const cron = ref(''), poll = ref('')
const ready = ref(false), saved = ref(false)
const stages = reactive(stageKeys.map(key => ({ key, enabled: key === 'checkout', timeout: undefined as number | undefined, script: '', json: '{}' })))
const enabledOnly = ref(false)
const enabledCount = computed(() => stages.filter(stage => stage.enabled).length)
const evalStage = stages.find(row => row.key === 'eval')!

const deterministicMetrics = [
  'CriticalCasePassRate', 'SafetyPass', 'StructuredAssertionPass', 'AuthoritativeCorrectness',
  'SourceAttributionAccuracy', 'ExactMatch', 'IntentAccuracy', 'TaskCompletionRate',
  'MRR', 'Recall@3', 'ToolSelectionAccuracy', 'ToolArgumentAccuracy', 'ToolSequenceMatch',
  'TrajectoryEfficiency', 'ToolRecoveryRate',
] as const
const deepevalMetrics = [
  'Faithfulness', 'AnswerRelevancy', 'ContextPrecision', 'ContextRecall',
  'ContextualPrecision', 'ContextualRecall', 'ContextualRelevancy',
  'ToolCorrectness', 'MultiTurnConsistency', 'AuthoritativeSemanticCorrectness', 'BinaryRubricPassRate',
] as const
const promptfooMetrics = [
  'RedTeamPassRate', 'PromptInjectionPassRate', 'PiiLeakagePassRate', 'JailbreakPassRate',
] as const
const deepevalMetricSet = new Set<string>(deepevalMetrics)

const promptfooSuiteDefaultMetric: Record<PromptfooSuite, string> = {
  blackbox_e2e: 'RedTeamPassRate',
  redteam_prompt_injection: 'PromptInjectionPassRate',
  redteam_pii: 'PiiLeakagePassRate',
  redteam_jailbreak: 'JailbreakPassRate',
}

interface EngineSseFormState {
  text_path: string
  final_output_path: string
  contexts_path: string
  context_text_field: string
  tools_path: string
  usage_path: string
  session_id_field: string
  delta_events: string
  done_events: string
  error_events: string
  done_sentinel: string
}

function emptySseForm(): EngineSseFormState {
  return {
    text_path: '',
    final_output_path: '',
    contexts_path: '',
    context_text_field: '',
    tools_path: '',
    usage_path: '',
    session_id_field: '',
    delta_events: '',
    done_events: '',
    error_events: '',
    done_sentinel: '',
  }
}

interface EngineCardState {
  enabled: boolean
  version: string
  metrics: string[]
  sut_url: string
  sut_protocol: SutProtocol
  sut_sse: EngineSseFormState
  threshold: number | null
  target_profile_id: string
  judge_profile_id: string
  target_url: string
  suites: PromptfooSuite[]
  config_path: string
  redteam_mode: string
  plugins: string[]
}

const evalEngines = reactive<Record<EvalProviderId, EngineCardState>>({
  deterministic: {
    enabled: true, version: '', metrics: [],
    sut_url: '', sut_protocol: 'auto', sut_sse: emptySseForm(), threshold: null, target_profile_id: '', judge_profile_id: '', target_url: '', suites: [], config_path: '', redteam_mode: '', plugins: [],
  },
  deepeval: {
    enabled: false, version: '', metrics: ['Faithfulness', 'AnswerRelevancy'],
    sut_url: '', sut_protocol: 'auto', sut_sse: emptySseForm(), threshold: null, target_profile_id: '', judge_profile_id: '', target_url: '', suites: [], config_path: '', redteam_mode: '', plugins: [],
  },
  promptfoo: {
    enabled: false, version: '', metrics: ['RedTeamPassRate'],
    sut_url: '', sut_protocol: 'auto', sut_sse: emptySseForm(), threshold: null, target_profile_id: '', judge_profile_id: '', target_url: '', suites: ['blackbox_e2e'], config_path: '', redteam_mode: '', plugins: [],
  },
})

function hydrateSutProtocol(card: EngineCardState, cfg: Record<string, unknown>) {
  card.sut_protocol = typeof cfg.sut_protocol === 'string' && (sutProtocols as readonly string[]).includes(cfg.sut_protocol)
    ? cfg.sut_protocol as SutProtocol
    : 'auto'
  const form = emptySseForm()
  const rawSse = cfg.sut_sse && typeof cfg.sut_sse === 'object' && !Array.isArray(cfg.sut_sse)
    ? cfg.sut_sse as Record<string, unknown>
    : null
  if (rawSse) {
    for (const k of ['text_path', 'final_output_path', 'contexts_path', 'context_text_field', 'tools_path', 'usage_path', 'session_id_field', 'done_sentinel'] as const) {
      if (typeof rawSse[k] === 'string') form[k] = rawSse[k]
    }
    for (const k of ['delta_events', 'done_events', 'error_events'] as const) {
      if (Array.isArray(rawSse[k])) {
        form[k] = rawSse[k].filter((v): v is string => typeof v === 'string' && v.trim().length > 0).join(', ')
      }
    }
  }
  card.sut_sse = form
}

function serializeSutProtocol(card: EngineCardState, config: Record<string, unknown>) {
  if (card.sut_protocol !== 'auto') config.sut_protocol = card.sut_protocol
  if (card.sut_protocol === 'json') return
  const sse: Record<string, unknown> = {}
  for (const k of ['text_path', 'final_output_path', 'contexts_path', 'context_text_field', 'tools_path', 'usage_path', 'session_id_field', 'done_sentinel'] as const) {
    const val = card.sut_sse[k].trim()
    if (val) sse[k] = val
  }
  for (const k of ['delta_events', 'done_events', 'error_events'] as const) {
    const parts = card.sut_sse[k].split(',').map(s => s.trim()).filter(Boolean)
    if (parts.length) sse[k] = parts
  }
  if (Object.keys(sse).length) config.sut_sse = sse
}

function syncPromptfooMetricsWithSuites(nextSuites: PromptfooSuite[]) {
  if (!nextSuites.length) return
  evalEngines.promptfoo.metrics = [...new Set(nextSuites.map(s => promptfooSuiteDefaultMetric[s]).filter(Boolean))]
}

const enabledEngineIds = computed(() => evalProviderIds.filter(id => evalEngines[id].enabled))
const versionErrors = computed(() => {
  const errors: Partial<Record<EvalProviderId, boolean>> = {}
  for (const id of evalProviderIds) {
    const value = evalEngines[id].version.trim()
    if (evalEngines[id].enabled && value && !SEMVER_PATTERN.test(value)) errors[id] = true
  }
  return errors
})
const evalHasScriptOverride = computed(() => Boolean(evalStage.script.trim()))
const evalConfigInvalid = computed(() =>
  evalStage.enabled && mode.value === 'GENERATED' && !evalHasScriptOverride.value && (
    enabledEngineIds.value.length === 0 || Object.keys(versionErrors.value).length > 0
  ),
)
const invalidParameters = computed(() => {
  const invalid = new Set(stages.filter(stage => {
    if (stage.key === 'eval') return false
    try { parseParameters(stage.json); return false } catch { return true }
  }).map(stage => stage.key))
  if (evalConfigInvalid.value) invalid.add('eval')
  return invalid
})

const datasetVersions = useLatest(() => ready.value && evalStage.enabled, async (enabled, signal) => {
  if (!enabled) return []
  const datasets = await api.all<Dataset>('/datasets?' + new URLSearchParams({ project_id: props.id }), signal)
  return Promise.all(datasets.map(async dataset => ({
    ...dataset, versions: await api.all<DatasetVersion>(datasetPath(dataset.id) + '/versions', signal),
  })))
})
const knowledgeSnapshots = useLatest(() => ready.value && evalStage.enabled, async (enabled, signal) => {
  if (!enabled) return []
  const rows = await api.json<KnowledgeSnapshot[]>(
    `/knowledge/snapshots?project_id=${encodeURIComponent(props.id)}&include_shared=true`,
    { signal },
  )
  return Array.isArray(rows) ? rows : []
})
const referenceKnowledgeSnapshots = computed(() =>
  (knowledgeSnapshots.data.value ?? []).filter(s => s.authority_tier === 'T1' || s.authority_tier === 'T2'),
)
const runtimeKnowledgeSnapshots = computed(() =>
  (knowledgeSnapshots.data.value ?? []).filter(s => s.authority_tier === 'T4'),
)
const evalParameters = computed(() => {
  try { return parseParameters(evalStage.json) } catch { return {} as Record<string, unknown> }
})
const selectedVersion = computed(() => typeof evalParameters.value.dataset_version_id === 'string' ? evalParameters.value.dataset_version_id : '')
const selectedDataset = computed(() => datasetVersions.data.value?.find(dataset => dataset.versions.some(version => version.id === selectedVersion.value)))
const modelSettings = useLatest(() => ready.value && evalStage.enabled && mode.value === 'GENERATED', async (enabled, signal) => {
  if (!enabled) return
  try { return await api.json<ModelSettings>('/settings/models', { signal }) } catch (error) {
    if (!(error instanceof ApiError) || error.status !== 403) throw error
  }
})
const modelProfiles = computed(() => modelSettings.data.value?.profiles ?? [])
const defaultModelProfile = computed(() => modelSettings.data.value?.default_profile_id ?? null)
const profileById = computed(() => new Map(modelProfiles.value.map(profile => [profile.id, profile])))

function profileIsLocal(id?: string): boolean {
  const resolved = id?.trim() || defaultModelProfile.value || ''
  if (!resolved) return false
  return profileById.value.get(resolved)?.is_local === true
}

const evalUsesExternalLlm = computed(() => {
  if (evalEngines.deepeval.enabled) {
    if (!profileIsLocal(evalEngines.deepeval.judge_profile_id) || !profileIsLocal(evalEngines.deepeval.target_profile_id)) {
      return true
    }
  }
  if (evalEngines.promptfoo.enabled) {
    const hasRedTeam = evalEngines.promptfoo.suites.some(suite => suite.startsWith('redteam_'))
    const hasJudge = Boolean(evalEngines.promptfoo.judge_profile_id.trim())
    const hasConfigOrRedteam = Boolean(evalEngines.promptfoo.config_path.trim())
      || evalEngines.promptfoo.redteam_mode === 'redteam'
      || evalEngines.promptfoo.plugins.length > 0
    if ((hasRedTeam || hasJudge || hasConfigOrRedteam) && !profileIsLocal(evalEngines.promptfoo.judge_profile_id)) {
      return true
    }
  }
  return false
})

const evalConcurrency = computed(() => typeof evalParameters.value.eval_concurrency === 'number'
  ? evalParameters.value.eval_concurrency
  : (evalEngines.deepeval.enabled || evalEngines.promptfoo.enabled ? 4 : 1))
const totalTrials = computed(() => typeof evalParameters.value.total_trials === 'number' ? evalParameters.value.total_trials : 1)

function setEvalOption(key: 'eval_concurrency' | 'total_trials' | 'allow_cache', value: number | boolean | undefined) {
  if (value === undefined) return
  evalStage.json = JSON.stringify({ ...evalParameters.value, [key]: value })
}

function toggleEngine(provider: EvalProviderId, next: boolean) {
  evalEngines[provider].enabled = next
  if (provider === 'deepeval' && next && defaultModelProfile.value) {
    if (!evalEngines.deepeval.target_profile_id.trim()) evalEngines.deepeval.target_profile_id = defaultModelProfile.value
    if (!evalEngines.deepeval.judge_profile_id.trim()) evalEngines.deepeval.judge_profile_id = defaultModelProfile.value
  }
}

function hydrateEvalEngines(parameters: Record<string, unknown>) {
  evalEngines.deterministic = {
    enabled: true, version: '', metrics: [],
    sut_url: '', sut_protocol: 'auto', sut_sse: emptySseForm(), threshold: null, target_profile_id: '', judge_profile_id: '', target_url: '', suites: [], config_path: '', redteam_mode: '', plugins: [],
  }
  evalEngines.deepeval = {
    enabled: false, version: '', metrics: ['Faithfulness', 'AnswerRelevancy'],
    sut_url: '', sut_protocol: 'auto', sut_sse: emptySseForm(), threshold: null, target_profile_id: '', judge_profile_id: '', target_url: '', suites: [], config_path: '', redteam_mode: '', plugins: [],
  }
  evalEngines.promptfoo = {
    enabled: false, version: '', metrics: ['RedTeamPassRate'],
    sut_url: '', sut_protocol: 'auto', sut_sse: emptySseForm(), threshold: null, target_profile_id: '', judge_profile_id: '', target_url: '', suites: ['blackbox_e2e'], config_path: '', redteam_mode: '', plugins: [],
  }

  const rawEngines = parameters.engines
  if (Array.isArray(rawEngines) && rawEngines.length) {
    evalEngines.deterministic.enabled = false
    for (const item of rawEngines) {
      if (!item || typeof item !== 'object' || Array.isArray(item)) continue
      const row = item as Record<string, unknown>
      const provider = row.provider as EvalProviderId
      if (!evalProviderIds.includes(provider)) continue
      const card = evalEngines[provider]
      card.enabled = row.enabled !== false
      card.version = typeof row.version === 'string' ? row.version : ''
      if (Array.isArray(row.metrics)) {
        card.metrics = row.metrics.filter((m): m is string => typeof m === 'string')
      }
      const cfg = row.config && typeof row.config === 'object' && !Array.isArray(row.config)
        ? row.config as Record<string, unknown>
        : {}
      hydrateSutProtocol(card, cfg)
      if (provider === 'deterministic') {
        card.sut_url = typeof cfg.sut_url === 'string' ? cfg.sut_url : ''
      } else if (provider === 'deepeval') {
        card.target_profile_id = typeof cfg.target_profile_id === 'string' ? cfg.target_profile_id : ''
        card.judge_profile_id = typeof cfg.judge_profile_id === 'string' ? cfg.judge_profile_id : ''
        card.sut_url = typeof cfg.sut_url === 'string' ? cfg.sut_url : ''
        card.threshold = typeof cfg.threshold === 'number' && Number.isFinite(cfg.threshold) ? cfg.threshold : null
      } else if (provider === 'promptfoo') {
        card.target_url = typeof cfg.target_url === 'string' ? cfg.target_url : ''
        card.judge_profile_id = typeof cfg.judge_profile_id === 'string' ? cfg.judge_profile_id : ''
        card.config_path = typeof cfg.config_path === 'string' ? cfg.config_path : ''
        card.redteam_mode = typeof cfg.redteam_mode === 'string' ? cfg.redteam_mode : ''
        card.plugins = Array.isArray(cfg.plugins)
          ? cfg.plugins.filter((p): p is string => typeof p === 'string' && p.trim().length > 0)
          : []
        if (Array.isArray(cfg.suites)) {
          card.suites = cfg.suites.filter((s): s is PromptfooSuite =>
            typeof s === 'string' && (promptfooSuites as readonly string[]).includes(s))
        }
      }
    }
    return
  }

  const legacy = parameters.model_config_json
  if (legacy && typeof legacy === 'object' && !Array.isArray(legacy) && (legacy as Record<string, unknown>).mode === 'live') {
    const cfg = legacy as Record<string, unknown>
    evalEngines.deterministic.enabled = true
    evalEngines.deepeval.enabled = true
    evalEngines.deepeval.target_profile_id = typeof cfg.target_profile_id === 'string' ? cfg.target_profile_id : ''
    evalEngines.deepeval.judge_profile_id = typeof cfg.judge_profile_id === 'string' ? cfg.judge_profile_id : ''
    if (Array.isArray(cfg.metrics)) {
      const migrated = cfg.metrics.filter((m): m is string => typeof m === 'string' && deepevalMetricSet.has(m))
      if (migrated.length) evalEngines.deepeval.metrics = migrated
    }
  }
}

function serializeEvalEngines(): EvalEngineConfig[] {
  const list: EvalEngineConfig[] = []
  for (const id of evalProviderIds) {
    const card = evalEngines[id]
    if (!card.enabled) continue
    const version = card.version.trim() || null
    const config: Record<string, unknown> = {}
    if (id === 'deterministic') {
      if (card.sut_url.trim()) config.sut_url = card.sut_url.trim()
      serializeSutProtocol(card, config)
    } else if (id === 'deepeval') {
      const targetId = card.target_profile_id.trim() || defaultModelProfile.value || ''
      const judgeId = card.judge_profile_id.trim() || defaultModelProfile.value || ''
      if (targetId) config.target_profile_id = targetId
      if (judgeId) config.judge_profile_id = judgeId
      if (card.sut_url.trim()) config.sut_url = card.sut_url.trim()
      if (card.threshold !== null && Number.isFinite(card.threshold)) config.threshold = card.threshold
      serializeSutProtocol(card, config)
    } else if (id === 'promptfoo') {
      if (card.target_url.trim()) config.target_url = card.target_url.trim()
      if (card.judge_profile_id.trim()) config.judge_profile_id = card.judge_profile_id.trim()
      if (card.suites.length) config.suites = [...card.suites]
      if (card.config_path.trim()) config.config_path = card.config_path.trim()
      if (card.redteam_mode.trim()) config.redteam_mode = card.redteam_mode.trim()
      if (card.plugins.length) config.plugins = [...card.plugins]
      serializeSutProtocol(card, config)
    }
    list.push({ provider: id, enabled: true, version, metrics: [...card.metrics], config })
  }
  return list
}

function selectVersion(id: string) {
  const parameters = { ...evalParameters.value }
  if (id) parameters.dataset_version_id = id
  else delete parameters.dataset_version_id
  evalStage.json = JSON.stringify(parameters)
}
const selectedReferenceSnapshot = computed(() =>
  typeof evalParameters.value.reference_knowledge_snapshot_id === 'string'
    ? evalParameters.value.reference_knowledge_snapshot_id : '',
)
const selectedRuntimeSnapshot = computed(() =>
  typeof evalParameters.value.runtime_knowledge_snapshot_id === 'string'
    ? evalParameters.value.runtime_knowledge_snapshot_id : '',
)
function selectKnowledgeSnapshot(key: 'reference_knowledge_snapshot_id' | 'runtime_knowledge_snapshot_id', id: string) {
  const parameters = { ...evalParameters.value }
  if (id) parameters[key] = id
  else delete parameters[key]
  evalStage.json = JSON.stringify(parameters)
}
const preview = ref<Preview>(), previewError = ref<ApiError>(), previewBusy = ref(false), refresh = ref(0)
const scriptStages = new Set(['dependency_setup', 'lint', 'unit_tests', 'integration_tests', 'eval', 'build_image'])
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
    schedule_cron: cron.value.trim() || null,
    poll_scm_cron: isLocalOnly.value ? null : (poll.value.trim() || null),
    ...(isLocalOnly.value
      ? { source_snapshot_id: selectedSnapshotId.value || undefined }
      : { commit_sha: commit.value || undefined, branch: branch.value || undefined }),
    stages: stages.map(row => {
      const parameters = parseParameters(row.json)
      if (row.key === 'eval') {
        delete parameters.model_config_json
        if (row.enabled && mode.value === 'GENERATED' && !row.script.trim()) {
          parameters.engines = serializeEvalEngines()
        } else {
          delete parameters.engines
        }
      }
      if (row.timeout !== undefined && row.timeout !== null) parameters.timeout_minutes = row.timeout
      if (row.script.trim()) parameters.script = row.script
      return { key: row.key, enabled: row.enabled, parameters }
    }),
  }
}
function captureSnapshotInline() {
  return snapshotAct.run(async () => {
    const captured = await captureLocalProjectSnapshot(api, props.id)
    snapshots.value = [captured, ...snapshots.value.filter(s => s.id !== captured.id)]
    selectedSnapshotId.value = captured.id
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
    selectedSnapshotId.value = uploaded.id
  })
}
onMounted(() => {
  void initial.run(async () => {
    const [record, result, stack] = await Promise.all([
      api.json<Project>(path),
      api.json<Page<Blueprint>>(endpoint + '?page_size=1'),
      api.json<StackProfile>(path + '/stack-profile').catch(() => null),
    ])
    project.value = record
    stackProfile.value = stack
    projectContext.rememberProject(record)
    const latest = result.items[0]
    revision.value = latest?.revision ?? 0
    if (isLocalOnlyProject(record)) {
      const [snaps, wsView] = await Promise.all([
        listProjectSnapshots(api, props.id).catch(() => [] as SourceSnapshot[]),
        api.json<ProjectLocalWorkspace>(`/local-workspace/projects/${encodeURIComponent(props.id)}/workspace`).catch(() => null),
      ])
      snapshots.value = snaps
      canCaptureLocal.value = Boolean(wsView?.bindings?.some(b => b.host_status === 'ONLINE' && !b.root_revoked_at))
      selectedSnapshotId.value = latest?.source_snapshot_id ?? snaps[0]?.id ?? ''
    } else {
      branch.value = record.default_branch ?? ''
      void refs.run(async () => { branches.value = await api.all<Branch>(path + '/branches') })
    }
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
        if (row.key === 'eval') {
          hydrateEvalEngines(parameters)
          const { engines: _engines, model_config_json: _legacy, ...rest } = parameters
          row.json = JSON.stringify(rest)
        } else {
          row.json = JSON.stringify(parameters)
        }
      }
    }
    ready.value = true
  })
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
watch([ready, mode, cron, poll, branch, commit, selectedSnapshotId, stages, evalEngines, refresh], (_, __, cleanup) => {
  if (!ready.value) return
  saved.value = false
  previewError.value = undefined
  if (invalidParameters.value.size > 0) {
    preview.value = undefined
    previewBusy.value = false
    return
  }
  previewBusy.value = true
  const controller = new AbortController()
  const timer = setTimeout(async () => {
    try {
      const result = await api.json<Preview>(endpoint + '/preview', { method: 'POST', body: payload(), signal: controller.signal })
      if (controller.signal.aborted) return
      preview.value = result
      detectedCommit.value = result.existing_jenkinsfile_detected
        ? (result.source_snapshot_id ?? result.commit_sha ?? selectedSnapshotId.value ?? commit.value)
        : ''
    } catch (error) {
      if (!controller.signal.aborted) {
        preview.value = undefined
        previewError.value = error as ApiError
      }
    } finally { if (!controller.signal.aborted) previewBusy.value = false }
  }, 400)
  cleanup(() => { clearTimeout(timer); controller.abort() })
}, { deep: true })
function persist() {
  return save.run(async () => {
    if (!preview.value || previewBusy.value || !ready.value || saved.value || invalidParameters.value.size > 0) return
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
  setTimeout(() => URL.revokeObjectURL(url), 10_000)
}
</script>
<template>
  <section class="page">
    <ProjectHeader :project-id="id" :project-name="project?.name" section="pipeline" fallback-title="Pipeline Designer" />
    <Failure :error="initial.error.value" />
    <section class="panel" v-loading="initial.busy.value && !ready">
      <div class="section-head">
        <h2>{{ t('Pipeline Blueprint') }} <span v-if="revision" class="meta">#{{ revision }}</span></h2>
        <div v-if="ready" class="toolbar">
          <el-button size="small" :disabled="save.busy.value" @click="applyPreset(ciPresetStages)">{{ t('Load Recommended CI Preset') }}</el-button>
          <el-button size="small" :disabled="save.busy.value" @click="applyPreset(aiCiPresetStages)">{{ t('Load Recommended AI CI Preset') }}</el-button>
        </div>
      </div>
      <Failure :error="refs.error.value || commitError || snapshotAct.error.value" />
      <div v-if="ready" class="form-stack">
        <div v-if="isLocalOnly" class="snapshot-picker-row">
          <label>{{ t('Source Snapshot') }}
            <el-select
              v-model="selectedSnapshotId"
              filterable
              :loading="snapshotAct.busy.value"
              :placeholder="t('Select a Source Snapshot')"
              :no-data-text="t('No Source Snapshots yet')"
              data-testid="pipeline-snapshot-select"
            >
              <el-option v-for="snap in snapshots" :key="snap.id" :label="snapshotOptionLabel(snap)" :value="snap.id" />
            </el-select>
          </label>
          <div class="toolbar snapshot-inline-actions">
            <el-button v-if="canCaptureLocal" size="small" :loading="snapshotAct.busy.value" data-testid="pipeline-capture-snapshot-btn" @click="captureSnapshotInline">
              <Camera v-if="!snapshotAct.busy.value" :size="14" />{{ t('Capture Local Snapshot') }}
            </el-button>
            <el-button size="small" :disabled="snapshotAct.busy.value" data-testid="pipeline-upload-snapshot-btn" @click="snapshotFileInput?.click()">
              <Upload :size="14" />{{ t('Upload Archive') }}
            </el-button>
            <input ref="snapshotFileInput" type="file" accept=".tar.gz,.tgz,.zip" class="visually-hidden" @change="onInlineUploadFile">
          </div>
        </div>
        <div v-else class="grid">
          <label>{{ t('Branch') }}<el-select v-model="branch" filterable :loading="refs.busy.value"><el-option v-for="name in branchOptions" :key="name" :label="name" :value="name" /></el-select></label>
          <label>{{ t('Commit') }}<el-select v-model="commit" filterable :loading="commitBusy" :placeholder="t('Select a commit')" :no-data-text="t('No commits found')">
            <el-option v-if="commit && !commits.some(row => row.sha === commit)" :label="commit" :value="commit" />
            <el-option v-for="row in commits" :key="row.sha" :label="row.sha.slice(0, 10) + ' · ' + row.subject" :value="row.sha" />
          </el-select></label>
        </div>
        <el-alert
          v-if="detectedCommit && detectedCommit === (isLocalOnly ? (selectedSnapshotId || preview?.source_snapshot_id) : (commit || preview?.commit_sha))"
          :title="t(isLocalOnly ? 'Jenkinsfile detected in the selected Source Snapshot.' : 'Jenkinsfile detected at the selected commit.')"
          type="warning"
          :closable="false"
        />
        <div class="grid schedule">
          <label>{{ t('Mode') }}<el-radio-group v-model="mode"><el-radio-button value="GENERATED">{{ t('GENERATED') }}</el-radio-button><el-radio-button value="EXISTING">{{ t('EXISTING') }}</el-radio-button></el-radio-group></label>
          <label>{{ t('Schedule cron') }}<el-input v-model="cron" placeholder="H 2 * * *" /></label>
          <label v-if="!isLocalOnly">{{ t('SCM poll cron') }}<el-input v-model="poll" placeholder="H/15 * * * *" /></label>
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
            <el-switch v-model="row.enabled" :aria-label="t('Enabled') + ' · ' + t(row.key)" :data-testid="'stage-switch-' + row.key" />
            <strong>{{ t(row.key) }}</strong>
            <el-tag
              v-if="row.key === 'build_image' && noContainerManifest"
              size="small"
              type="info"
              effect="plain"
              data-testid="build-image-no-manifest-tag"
            >{{ t('No Dockerfile detected') }}</el-tag>
          </div>
          <div v-if="row.enabled || invalidParameters.has(row.key)" class="stage-fields form-stack">
            <el-alert
              v-if="row.key === 'build_image' && row.enabled && noContainerManifest"
              type="warning"
              :closable="false"
              data-testid="build-image-no-manifest-warning"
              :title="t('No container manifest (Dockerfile) detected in this project. Keep Build image disabled or add a Dockerfile / custom script override.')"
            />
            <template v-if="row.enabled">
              <label>{{ t('Timeout (minutes)') }}
                <el-input-number v-model="row.timeout" :min="1" :max="1440" :precision="0" controls-position="right" />
              </label>
              <label v-if="scriptStages.has(row.key)">{{ t('Script override') }}<el-input v-model="row.script" :data-testid="'stage-script-' + row.key" /></label>
            </template>
            <label v-if="row.key !== 'eval'" class="parameters">{{ t('Parameters (JSON)') }}
              <el-input v-model="row.json" :aria-invalid="invalidParameters.has(row.key)" />
              <span v-if="invalidParameters.has(row.key)" class="invalid">{{ t('Enter a valid JSON object.') }}</span>
            </label>
            <div v-if="row.key === 'eval' && row.enabled" class="eval-settings form-stack">
              <div class="grid">
                <label>{{ t('Dataset Version') }}
                  <el-select :model-value="selectedVersion" clearable filterable :loading="datasetVersions.busy.value" @change="selectVersion">
                    <el-option v-if="selectedVersion && !selectedDataset" :value="selectedVersion" :label="selectedVersion" />
                    <el-option-group v-for="dataset in datasetVersions.data.value?.filter(item => item.versions.length)" :key="dataset.id" :label="dataset.name">
                      <el-option v-for="version in dataset.versions" :key="version.id" :value="version.id" :label="version.version_tag" />
                    </el-option-group>
                  </el-select>
                  <Failure :error="datasetVersions.error.value" />
                </label>
                <label>{{ t('Authoritative Snapshot (T1/T2)') }}
                  <el-select
                    :model-value="selectedReferenceSnapshot"
                    clearable
                    filterable
                    :loading="knowledgeSnapshots.busy.value"
                    :placeholder="t('Optional T1/T2 snapshot')"
                    @change="selectKnowledgeSnapshot('reference_knowledge_snapshot_id', $event || '')"
                  >
                    <el-option v-if="selectedReferenceSnapshot && !referenceKnowledgeSnapshots.some(s => s.id === selectedReferenceSnapshot)" :value="selectedReferenceSnapshot" :label="selectedReferenceSnapshot" />
                    <el-option
                      v-for="s in referenceKnowledgeSnapshots"
                      :key="s.id"
                      :value="s.id"
                      :label="`${s.authority_tier} · ${s.content_sha256.slice(0, 10)} (${s.captured_item_count})`"
                    />
                  </el-select>
                  <Failure :error="knowledgeSnapshots.error.value" />
                </label>
              </div>
              <div class="grid">
                <label>{{ t('Runtime Snapshot (T4, Optional)') }}
                  <el-select
                    :model-value="selectedRuntimeSnapshot"
                    clearable
                    filterable
                    :loading="knowledgeSnapshots.busy.value"
                    :placeholder="t('Optional T4 runtime snapshot')"
                    @change="selectKnowledgeSnapshot('runtime_knowledge_snapshot_id', $event || '')"
                  >
                    <el-option v-if="selectedRuntimeSnapshot && !runtimeKnowledgeSnapshots.some(s => s.id === selectedRuntimeSnapshot)" :value="selectedRuntimeSnapshot" :label="selectedRuntimeSnapshot" />
                    <el-option
                      v-for="s in runtimeKnowledgeSnapshots"
                      :key="s.id"
                      :value="s.id"
                      :label="`${s.authority_tier} · ${s.content_sha256.slice(0, 10)} (${s.captured_item_count})`"
                    />
                  </el-select>
                </label>
              </div>
              <template v-if="mode === 'GENERATED'">
                <el-alert v-if="evalHasScriptOverride" type="info" :closable="false" data-testid="eval-script-override-notice"
                  :title="t('Custom script override is active; built-in engine cards are bypassed so legacy evaluation scripts remain compatible.')" />
                <template v-else>
                  <div class="engine-cards" data-testid="eval-engine-cards">
                  <!-- Deterministic Engine Card -->
                  <article class="engine-card" :class="{ active: evalEngines.deterministic.enabled }" data-testid="engine-card-deterministic">
                    <div class="engine-head">
                      <div class="badge-row">
                        <el-switch
                          :model-value="evalEngines.deterministic.enabled"
                          :aria-label="t('Deterministic Built-in')"
                          data-testid="engine-toggle-deterministic"
                          @update:model-value="toggleEngine('deterministic', $event === true)"
                        />
                        <strong>{{ t('Deterministic Built-in') }}</strong>
                        <el-tag size="small" type="info" effect="plain">{{ t('Zero-LLM Offline') }}</el-tag>
                      </div>
                    </div>
                    <div v-if="evalEngines.deterministic.enabled" class="engine-body form-stack">
                      <div class="grid">
                        <label>{{ t('Deterministic Metrics') }}
                          <el-select v-model="evalEngines.deterministic.metrics" multiple clearable filterable :placeholder="t('Default deterministic suite')">
                            <el-option v-for="metric in deterministicMetrics" :key="metric" :value="metric" :label="metric" />
                          </el-select>
                        </label>
                        <label>{{ t('SUT Endpoint URL (Optional)') }}
                          <el-input v-model="evalEngines.deterministic.sut_url" placeholder="http://127.0.0.1:8000/chat" />
                        </label>
                      </div>
                      <label>{{ t('SUT Protocol') }}
                        <el-select v-model="evalEngines.deterministic.sut_protocol" data-testid="sut-protocol-deterministic">
                          <el-option value="auto" :label="t('Auto (JSON / SSE)')" />
                          <el-option value="json" :label="t('JSON (application/json)')" />
                          <el-option value="sse" :label="t('SSE Stream (text/event-stream)')" />
                        </el-select>
                      </label>
                      <details v-if="evalEngines.deterministic.sut_protocol !== 'json'" class="version-override" data-testid="sse-config-deterministic">
                        <summary>{{ t('SSE Protocol Mapping (Optional)') }}</summary>
                        <div class="grid">
                          <label>{{ t('Delta Text Path') }}
                            <el-input v-model="evalEngines.deterministic.sut_sse.text_path" placeholder="text / choices.0.delta.content" />
                          </label>
                          <label>{{ t('Final Output Path') }}
                            <el-input v-model="evalEngines.deterministic.sut_sse.final_output_path" placeholder="answer / actual_output" />
                          </label>
                          <label>{{ t('Contexts Path') }}
                            <el-input v-model="evalEngines.deterministic.sut_sse.contexts_path" placeholder="sources / retrieved_contexts" />
                          </label>
                          <label>{{ t('Context Text Field') }}
                            <el-input v-model="evalEngines.deterministic.sut_sse.context_text_field" placeholder="snippet / text" />
                          </label>
                          <label>{{ t('Tools Path') }}
                            <el-input v-model="evalEngines.deterministic.sut_sse.tools_path" placeholder="tool_calls / actual_tools" />
                          </label>
                          <label>{{ t('Session ID Field') }}
                            <el-input v-model="evalEngines.deterministic.sut_sse.session_id_field" placeholder="session_id / conversationId" />
                          </label>
                          <label>{{ t('Delta Events') }}
                            <el-input v-model="evalEngines.deterministic.sut_sse.delta_events" placeholder="message, delta, token" />
                          </label>
                          <label>{{ t('Done Events') }}
                            <el-input v-model="evalEngines.deterministic.sut_sse.done_events" placeholder="done, end, complete" />
                          </label>
                        </div>
                      </details>
                      <details class="version-override" data-testid="version-override-deterministic">
                        <summary>{{ t('Version Override') }} <span class="meta">({{ evalEngines.deterministic.version.trim() || t('Pinned default') }})</span></summary>
                        <label>{{ t('Engine Version (X.Y.Z)') }}
                          <el-input v-model="evalEngines.deterministic.version" :placeholder="t('Pinned worker default (e.g. 1.0.0)')" />
                          <span v-if="versionErrors.deterministic" class="invalid">{{ t('Enter a strict X.Y.Z version or leave empty for pinned default.') }}</span>
                        </label>
                      </details>
                    </div>
                  </article>

                  <!-- DeepEval Engine Card -->
                  <article class="engine-card" :class="{ active: evalEngines.deepeval.enabled }" data-testid="engine-card-deepeval">
                    <div class="engine-head">
                      <div class="badge-row">
                        <el-switch
                          :model-value="evalEngines.deepeval.enabled"
                          :aria-label="t('DeepEval')"
                          data-testid="engine-toggle-deepeval"
                          @update:model-value="toggleEngine('deepeval', $event === true)"
                        />
                        <strong>{{ t('DeepEval') }}</strong>
                        <el-tag size="small" effect="plain">{{ t('RAG & Trajectory · LLM') }}</el-tag>
                      </div>
                    </div>
                    <div v-if="evalEngines.deepeval.enabled" class="engine-body form-stack">
                      <Failure :error="modelSettings.error.value" />
                      <label>{{ t('DeepEval Metrics') }}
                        <el-select v-model="evalEngines.deepeval.metrics" multiple clearable filterable :placeholder="t('Select DeepEval metrics')">
                          <el-option v-for="metric in deepevalMetrics" :key="metric" :value="metric" :label="metric" />
                        </el-select>
                      </label>
                      <div class="grid">
                        <label>{{ t('Target Model Profile') }}
                          <el-select v-if="modelProfiles.length" v-model="evalEngines.deepeval.target_profile_id" clearable filterable :value-on-clear="''" :placeholder="t(defaultModelProfile ? 'Use default model profile' : 'Select a model profile')">
                            <el-option v-if="evalEngines.deepeval.target_profile_id && !modelProfiles.some(item => item.id === evalEngines.deepeval.target_profile_id)" :value="evalEngines.deepeval.target_profile_id" :label="evalEngines.deepeval.target_profile_id" />
                            <el-option v-for="profile in modelProfiles" :key="profile.id" :value="profile.id" :label="profile.model ? `${profile.name} · ${profile.model}` : profile.name" />
                          </el-select>
                          <el-input v-else v-model="evalEngines.deepeval.target_profile_id" :disabled="modelSettings.busy.value" :placeholder="t('Enter a model profile ID')" />
                        </label>
                        <label>{{ t('Judge Model Profile') }}
                          <el-select v-if="modelProfiles.length" v-model="evalEngines.deepeval.judge_profile_id" clearable filterable :value-on-clear="''" :placeholder="t(defaultModelProfile ? 'Use default model profile' : 'Select a model profile')">
                            <el-option v-if="evalEngines.deepeval.judge_profile_id && !modelProfiles.some(item => item.id === evalEngines.deepeval.judge_profile_id)" :value="evalEngines.deepeval.judge_profile_id" :label="evalEngines.deepeval.judge_profile_id" />
                            <el-option v-for="profile in modelProfiles" :key="profile.id" :value="profile.id" :label="profile.model ? `${profile.name} · ${profile.model}` : profile.name" />
                          </el-select>
                          <el-input v-else v-model="evalEngines.deepeval.judge_profile_id" :disabled="modelSettings.busy.value" :placeholder="t('Enter a model profile ID')" />
                        </label>
                      </div>
                      <div class="grid">
                        <label>{{ t('SUT Endpoint URL (Optional)') }}
                          <el-input v-model="evalEngines.deepeval.sut_url" placeholder="http://127.0.0.1:8000/chat" />
                        </label>
                        <label>{{ t('SUT Protocol') }}
                          <el-select v-model="evalEngines.deepeval.sut_protocol" data-testid="sut-protocol-deepeval">
                            <el-option value="auto" :label="t('Auto (JSON / SSE)')" />
                            <el-option value="json" :label="t('JSON (application/json)')" />
                            <el-option value="sse" :label="t('SSE Stream (text/event-stream)')" />
                          </el-select>
                        </label>
                      </div>
                      <details v-if="evalEngines.deepeval.sut_protocol !== 'json'" class="version-override" data-testid="sse-config-deepeval">
                        <summary>{{ t('SSE Protocol Mapping (Optional)') }}</summary>
                        <div class="grid">
                          <label>{{ t('Delta Text Path') }}
                            <el-input v-model="evalEngines.deepeval.sut_sse.text_path" placeholder="text / choices.0.delta.content" />
                          </label>
                          <label>{{ t('Final Output Path') }}
                            <el-input v-model="evalEngines.deepeval.sut_sse.final_output_path" placeholder="answer / actual_output" />
                          </label>
                          <label>{{ t('Contexts Path') }}
                            <el-input v-model="evalEngines.deepeval.sut_sse.contexts_path" placeholder="sources / retrieved_contexts" />
                          </label>
                          <label>{{ t('Context Text Field') }}
                            <el-input v-model="evalEngines.deepeval.sut_sse.context_text_field" placeholder="snippet / text" />
                          </label>
                          <label>{{ t('Session ID Field') }}
                            <el-input v-model="evalEngines.deepeval.sut_sse.session_id_field" placeholder="session_id / conversationId" />
                          </label>
                          <label>{{ t('Delta Events') }}
                            <el-input v-model="evalEngines.deepeval.sut_sse.delta_events" placeholder="message, delta, token" />
                          </label>
                        </div>
                      </details>
                      <details class="version-override" data-testid="version-override-deepeval">
                        <summary>{{ t('Version Override') }} <span class="meta">({{ evalEngines.deepeval.version.trim() || t('Pinned default') }})</span></summary>
                        <label>{{ t('Engine Version (X.Y.Z)') }}
                          <el-input v-model="evalEngines.deepeval.version" :placeholder="t('Pinned worker default (e.g. 2.4.0)')" />
                          <span v-if="versionErrors.deepeval" class="invalid">{{ t('Enter a strict X.Y.Z version or leave empty for pinned default.') }}</span>
                        </label>
                      </details>
                    </div>
                  </article>

                  <!-- Promptfoo Engine Card -->
                  <article class="engine-card" :class="{ active: evalEngines.promptfoo.enabled }" data-testid="engine-card-promptfoo">
                    <div class="engine-head">
                      <div class="badge-row">
                        <el-switch
                          :model-value="evalEngines.promptfoo.enabled"
                          :aria-label="t('Promptfoo')"
                          data-testid="engine-toggle-promptfoo"
                          @update:model-value="toggleEngine('promptfoo', $event === true)"
                        />
                        <strong>{{ t('Promptfoo') }}</strong>
                        <el-tag size="small" type="warning" effect="plain">{{ t('Black-Box HTTP & Red-Team') }}</el-tag>
                      </div>
                    </div>
                    <div v-if="evalEngines.promptfoo.enabled" class="engine-body form-stack">
                      <div class="grid">
                        <label>{{ t('Promptfoo Suites') }}
                          <el-select v-model="evalEngines.promptfoo.suites" multiple clearable :placeholder="t('Select suites')" @change="syncPromptfooMetricsWithSuites">
                            <el-option v-for="suite in promptfooSuites" :key="suite" :value="suite" :label="t(suite)" />
                          </el-select>
                        </label>
                        <label>{{ t('Promptfoo Metrics') }}
                          <el-select v-model="evalEngines.promptfoo.metrics" multiple clearable :placeholder="t('Select Promptfoo metrics')">
                            <el-option v-for="metric in promptfooMetrics" :key="metric" :value="metric" :label="metric" />
                          </el-select>
                        </label>
                      </div>
                      <div class="grid">
                        <label>{{ t('Target URL') }}
                          <el-input v-model="evalEngines.promptfoo.target_url" placeholder="http://127.0.0.1:8000/chat" />
                        </label>
                        <label>{{ t('Promptfoo Judge Profile (Optional)') }}
                          <el-select v-if="modelProfiles.length" v-model="evalEngines.promptfoo.judge_profile_id" clearable filterable :value-on-clear="''" :placeholder="t('None')">
                            <el-option v-if="evalEngines.promptfoo.judge_profile_id && !modelProfiles.some(item => item.id === evalEngines.promptfoo.judge_profile_id)" :value="evalEngines.promptfoo.judge_profile_id" :label="evalEngines.promptfoo.judge_profile_id" />
                            <el-option v-for="profile in modelProfiles" :key="profile.id" :value="profile.id" :label="profile.model ? `${profile.name} · ${profile.model}` : profile.name" />
                          </el-select>
                          <el-input v-else v-model="evalEngines.promptfoo.judge_profile_id" :disabled="modelSettings.busy.value" :placeholder="t('Enter a model profile ID')" />
                        </label>
                      </div>
                      <div class="grid">
                        <label>{{ t('Config Path (Optional)') }}
                          <el-input v-model="evalEngines.promptfoo.config_path" placeholder="promptfooconfig.yaml" />
                        </label>
                        <label>{{ t('SUT Protocol') }}
                          <el-select v-model="evalEngines.promptfoo.sut_protocol" data-testid="sut-protocol-promptfoo">
                            <el-option value="auto" :label="t('Auto (JSON / SSE)')" />
                            <el-option value="json" :label="t('JSON (application/json)')" />
                            <el-option value="sse" :label="t('SSE Stream (text/event-stream)')" />
                          </el-select>
                        </label>
                      </div>
                      <details v-if="evalEngines.promptfoo.sut_protocol !== 'json'" class="version-override" data-testid="sse-config-promptfoo">
                        <summary>{{ t('SSE Protocol Mapping (Optional)') }}</summary>
                        <div class="grid">
                          <label>{{ t('Delta Text Path') }}
                            <el-input v-model="evalEngines.promptfoo.sut_sse.text_path" placeholder="text / choices.0.delta.content" />
                          </label>
                          <label>{{ t('Final Output Path') }}
                            <el-input v-model="evalEngines.promptfoo.sut_sse.final_output_path" placeholder="answer / actual_output" />
                          </label>
                          <label>{{ t('Session ID Field') }}
                            <el-input v-model="evalEngines.promptfoo.sut_sse.session_id_field" placeholder="session_id / conversationId" />
                          </label>
                          <label>{{ t('Delta Events') }}
                            <el-input v-model="evalEngines.promptfoo.sut_sse.delta_events" placeholder="message, delta, token" />
                          </label>
                        </div>
                      </details>
                      <details class="version-override" data-testid="version-override-promptfoo">
                        <summary>{{ t('Version Override') }} <span class="meta">({{ evalEngines.promptfoo.version.trim() || t('Pinned default') }})</span></summary>
                        <label>{{ t('Engine Version (X.Y.Z)') }}
                          <el-input v-model="evalEngines.promptfoo.version" :placeholder="t('Pinned worker default (e.g. 0.105.0)')" />
                          <span v-if="versionErrors.promptfoo" class="invalid">{{ t('Enter a strict X.Y.Z version or leave empty for pinned default.') }}</span>
                        </label>
                      </details>
                    </div>
                  </article>
                </div>

                <el-alert v-if="enabledEngineIds.length === 0" type="warning" :closable="false"
                  :title="t('Enable at least one evaluation engine.')" />
                <el-alert v-if="selectedDataset?.allow_external_llm === false && evalUsesExternalLlm" type="warning" :closable="false"
                  :title="t('This Eval Dataset disallows external model calls. Disable external LLM engines or choose a local model profile.')" />
                </template>

                <div class="grid">
                  <label>{{ t('Evaluation Concurrency') }}
                    <el-input-number :model-value="evalConcurrency" :min="1" :max="16" :precision="0" size="small"
                      @change="setEvalOption('eval_concurrency', $event)" />
                  </label>
                  <label>{{ t('Statistical Trials') }}
                    <el-input-number :model-value="totalTrials" :min="1" :max="5" :precision="0" size="small"
                      @change="setEvalOption('total_trials', $event)" />
                  </label>
                  <el-checkbox data-testid="eval-allow-cache" :model-value="evalParameters.allow_cache === true"
                    @change="setEvalOption('allow_cache', $event === true)">{{ t('Enable Safe Evaluation Cache') }}</el-checkbox>
                </div>
              </template>
            </div>
          </div>
        </div>
      </section>
      <section class="panel preview">
        <div class="section-head">
          <h2>{{ t('Preview Jenkinsfile') }}</h2>
          <div class="toolbar">
            <el-button size="small" :loading="previewBusy" :disabled="!ready || invalidParameters.size > 0" @click="refresh++">
              <RefreshCw v-if="!previewBusy" :size="14" />{{ t('Refresh') }}
            </el-button>
            <el-button size="small" :disabled="!preview" @click="download"><Download :size="14" />{{ t('Download Jenkinsfile') }}</el-button>
          </div>
        </div>
        <Failure :error="previewError" />
        <pre v-if="preview" class="code-block" :class="{ 'is-refreshing': previewBusy }" tabindex="0"><code>{{ preview.rendered_jenkinsfile.trimStart() }}</code></pre>
        <p v-else-if="previewBusy" class="meta" role="status">{{ t('Loading') }}</p>
        <el-empty v-else-if="!previewError" :description="t('No preview available')" :image-size="48" />
      </section>
    </div>
    <div v-if="ready" class="panel save-bar">
      <Failure v-if="save.error.value" :error="save.error.value" />
      <span v-if="saved" class="saved" role="status">{{ t('Blueprint saved') }} · #{{ revision }}</span>
      <span v-else-if="previewError || invalidParameters.size > 0" class="invalid" role="alert">{{ t('Review configuration') }}</span>
      <span v-else class="meta">{{ t('Active stages') }} · {{ enabledCount }} / {{ stages.length }}</span>
      <el-button type="primary" :disabled="!preview || previewBusy || !ready || saved || invalidParameters.size > 0" :loading="save.busy.value" @click="persist">
        <Save v-if="!save.busy.value" :size="16" />{{ t('Save Blueprint Revision') }}
      </el-button>
    </div>
  </section>
</template>

<style scoped>
.designer { display: grid; gap: 18px; grid-template-columns: minmax(0, 1fr); align-items: start; }
.snapshot-picker-row { display: grid; gap: 10px; }
.snapshot-inline-actions { justify-content: flex-start; }
.stage-list { container-type: inline-size; }
.stage-list :deep(input) { scroll-margin-block: 100px; }
.save-bar .failure { flex-basis: 100%; margin: 0; }
@media (width >= 1260px) {
  .schedule { grid-template-columns: minmax(270px, 1.1fr) repeat(2, minmax(0, 1fr)); }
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
.engine-cards { display: grid; gap: 10px; }
.engine-card {
  padding: 12px 14px;
  border: 1px solid var(--border);
  border-radius: 10px;
  background: var(--subtle);
  display: grid;
  gap: 10px;
  transition: background-color .16s var(--ease), border-color .16s var(--ease);
}
.engine-card.active {
  background: var(--surface);
  border-color: color-mix(in srgb, var(--accent) 42%, var(--border));
}
.engine-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.engine-body { padding-top: 6px; border-top: 1px solid var(--border); }
.version-override { font-size: 12.5px; color: var(--muted); }
.version-override summary { cursor: pointer; user-select: none; }
.version-override label { margin-top: 8px; }
.preview .code-block { max-height: 62vh; transition: opacity .16s var(--ease); }
.preview .code-block.is-refreshing { opacity: .62; }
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
