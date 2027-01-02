<script setup lang="ts">
import { ElTable, ElTableColumn } from 'element-plus'
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { CheckCircle2, Edit3, FileWarning, Plus, Search, Sparkles, Upload, XCircle } from 'lucide-vue-next'
import { ApiError, useApi } from '../api'
import { useAction } from '../async'
import {
  sensitivityLevels,
  type Dataset,
  type DatasetVersion,
  type EvaluationCandidate,
  type GenerateCandidatesPayload,
  type ImportLangfuseTracesRequest,
  type KnowledgeSnapshot,
  type ModelSettings,
  type ObservabilitySettings,
  type PlaybookView,
  type ProjectContextNote,
  type StageCandidatesResult,
  type TestGenerationRun,
} from '../contracts'
import { datasetPath, parseDatasetCases, useLatest } from '../evaluation'
import { t, time } from '../i18n'
import { useProjectContext } from '../projectContext'
import CandidateObservationBox from '../components/CandidateObservationBox.vue'
import Failure from '../components/Failure.vue'
import FailureLogImportDialog from '../components/FailureLogImportDialog.vue'

const DatasetColumn = ElTableColumn<Dataset>
const DatasetVersionColumn = ElTableColumn<DatasetVersion>
const GenRunColumn = ElTableColumn<TestGenerationRun>

const api = useApi()
const route = useRoute()
const projectContext = useProjectContext()

const projectId = ref('')
const selected = ref<Dataset>()
const drawerTab = ref<'versions' | 'candidates' | 'runs'>('versions')
const refresh = ref(0)
const refreshVersions = ref(0)
const refreshCandidates = ref(0)
const refreshRuns = ref(0)
const candidateFilter = ref<'' | 'DRAFT' | 'APPROVED' | 'REJECTED' | 'SUPERSEDED'>('')
const selectedCandidateIds = ref(new Set<string>())
const pendingSnapshotId = ref('')

const projects = useLatest(() => '', (_, signal) => projectContext.loadProjects(api, { signal }))
const datasets = useLatest(() => [projectId.value, refresh.value] as const,
  ([id], signal) => api.all<Dataset>('/datasets?' + new URLSearchParams(id ? { project_id: id } : {}), signal),
  { keepPrevious: (next, previous) => Boolean(previous && next[0] === previous[0]) })

const search = ref('')
const activeProjects = computed(() => (projects.data.value ?? []).filter(item => item.status === 'ACTIVE'))
const byId = computed(() => new Map(projects.data.value?.map(item => [item.id, item])))
const selectedProjectArchived = computed(() =>
  Boolean(selected.value && byId.value.get(selected.value.project_id)?.status === 'ARCHIVED'),
)
const visible = computed(() => datasets.data.value?.filter(item =>
  item.name.toLowerCase().includes(search.value.trim().toLowerCase())) ?? [])

const versions = useLatest(() => [selected.value?.id, refreshVersions.value] as const,
  ([id], signal) => id ? api.all<DatasetVersion>(datasetPath(id) + '/versions', signal) : Promise.resolve([]),
  { keepPrevious: (next, previous) => Boolean(previous && next[0] && next[0] === previous[0]) })

const candidates = useLatest(() => [selected.value?.id, candidateFilter.value, refreshCandidates.value] as const,
  async ([id, status], signal) => {
    if (!id) return []
    const qs = status ? `?approval_status=${encodeURIComponent(status)}` : ''
    const rows = await api.json<EvaluationCandidate[]>(datasetPath(id) + '/candidates' + qs, { signal })
    return Array.isArray(rows) ? rows : []
  },
  { keepPrevious: (next, previous) => Boolean(previous && next[0] && next[0] === previous[0]) })

const generationRuns = useLatest(() => [selected.value?.id, refreshRuns.value] as const,
  async ([id], signal) => {
    if (!id) return []
    const rows = await api.json<TestGenerationRun[]>(datasetPath(id) + '/generation-runs', { signal })
    return Array.isArray(rows) ? rows : []
  },
  { keepPrevious: (next, previous) => Boolean(previous && next[0] && next[0] === previous[0]) })

const playbooks = useLatest(() => '', async (_, signal) => {
  const rows = await api.json<PlaybookView[]>('/playbooks', { signal })
  return Array.isArray(rows) ? rows : []
})
const projectSnapshots = useLatest(() => selected.value?.project_id ?? '', async (pid, signal) => {
  if (!pid) return []
  const rows = await api.json<KnowledgeSnapshot[]>(
    `/knowledge/snapshots?project_id=${encodeURIComponent(pid)}&include_shared=true`,
    { signal },
  )
  return Array.isArray(rows) ? rows : []
})
const modelSettings = useLatest(() => selected.value?.id ?? '', async (id, signal) => {
  if (!id) return undefined
  try { return await api.json<ModelSettings>('/settings/models', { signal }) } catch (error) {
    if (!(error instanceof ApiError) || error.status !== 403) throw error
  }
})
const observabilitySettings = useLatest(() => selected.value?.id ?? '', async (id, signal) => {
  if (!id) return undefined
  try {
    const res = await api.json<Partial<ObservabilitySettings>>('/settings/observability', { signal })
    return res && typeof res.provider === 'string' ? res as ObservabilitySettings : undefined
  } catch (error) {
    if (error instanceof ApiError && (error.status === 403 || error.status === 404)) return undefined
    throw error
  }
})
const langfuseImportEnabled = computed(() =>
  observabilitySettings.data.value?.provider === 'langfuse'
  && observabilitySettings.data.value.enabled === true
  && observabilitySettings.data.value.enable_trace_import === true,
)

const referenceSnapshots = computed(() =>
  (projectSnapshots.data.value ?? []).filter(s => s.authority_tier === 'T1' || s.authority_tier === 'T2'),
)
const runtimeSnapshots = computed(() =>
  (projectSnapshots.data.value ?? []).filter(s => s.authority_tier === 'T3' || s.authority_tier === 'T4'),
)
const authoritativeNoteKinds = new Set(['SPEC', 'RULE', 'TOOL_CONTRACT', 'STATE_MACHINE', 'CONSTRAINT'])
const approvedOracleNotes = useLatest(() => selected.value?.project_id ?? '', async (pid, signal) => {
  if (!pid) return []
  try {
    const rows = await api.json<ProjectContextNote[]>(
      `/projects/${encodeURIComponent(pid)}/context-notes?approved_only=true`,
      { signal },
    )
    return Array.isArray(rows) ? rows.filter(n => authoritativeNoteKinds.has(n.kind)) : []
  } catch (error) {
    if (error instanceof ApiError && (error.status === 403 || error.status === 404)) return []
    throw error
  }
})
const modelProfiles = computed(() => modelSettings.data.value?.profiles ?? [])
const selectedPlaybook = computed(() =>
  (playbooks.data.value ?? []).find(p => `${p.playbook_id}@${p.version}` === genForm.playbookKey)
  ?? playbooks.data.value?.[0],
)

const dialog = ref<'create' | 'import' | 'generate' | 'editCandidate' | 'publishApproved' | 'importLangfuse'>()
const showFailureLogImport = ref(false)
const save = useAction()
const downloadAction = useAction()
const reviewAction = useAction()
const reviewingCandidateKey = ref('')
const notice = ref('')

// Create / import state
const name = ref(''), project = ref(''), sensitivity = ref<Dataset['sensitivity_level']>('INTERNAL'), egress = ref(false)
const tag = ref(''), input = ref(''), file = ref<File>()
const fileInput = ref<HTMLInputElement>()

// Generate candidates form
const showAdvancedGenParams = ref(false)
const genForm = reactive({
  playbookKey: 'core-agent-eval@1.0.1',
  producer: 'NATIVE_TEMPLATE' as 'NATIVE_TEMPLATE' | 'NATIVE_LLM',
  model_profile_id: '',
  thinking_mode: '' as '' | 'enabled' | 'disabled',
  probe_ids: [] as string[],
  knowledge_snapshot_ids: [] as string[],
  runtime_knowledge_snapshot_id: '',
  max_candidates: 12,
  max_tokens: 8192,
  timeout_seconds: 120,
  focus_notes: '',
})

watch(() => genForm.producer, (next) => {
  if (next === 'NATIVE_LLM') {
    genForm.max_candidates = 4
  } else {
    genForm.max_candidates = 12
    showAdvancedGenParams.value = false
  }
})

function resetLlmGenDefaults() {
  genForm.max_candidates = 4
  genForm.max_tokens = 8192
  genForm.timeout_seconds = 120
}

// Edit candidate form
const editingCandidate = ref<EvaluationCandidate | null>(null)
const editForm = reactive({
  case_key: '',
  input_json: '{}',
  expected_output_json: '{}',
  tags_text: '',
  is_critical: false,
  requires_authoritative_verification: false,
  defect_hypothesis: '',
  human_adjudication_note: '',
  oracle_note_ids: [] as string[],
})
const editJsonError = ref('')

// Publish approved form
const publishForm = reactive({
  version_tag: '',
  base_version_tag: '',
})

const langfuseForm = reactive({
  limit: 20,
  since: '',
  tag: '',
  max_score: '',
})

function clearFile() {
  file.value = undefined
  if (fileInput.value) fileInput.value.value = ''
}
const cases = computed(() => {
  try { return parseDatasetCases(input.value) } catch { return undefined }
})

function openDataset(row: Dataset, tab: 'versions' | 'candidates' | 'runs' = 'versions') {
  selected.value = row
  drawerTab.value = tab
  selectedCandidateIds.value.clear()
  notice.value = ''
}

function open(mode: 'create' | 'import') {
  save.error.value = undefined
  const selectedIsActive = activeProjects.value.some(item => item.id === projectId.value)
  project.value = selectedIsActive ? projectId.value : (activeProjects.value[0]?.id ?? '')
  name.value = tag.value = input.value = ''
  sensitivity.value = 'INTERNAL'
  egress.value = false
  clearFile()
  dialog.value = mode
}

function openGenerateDialog() {
  save.error.value = undefined
  const pb = playbooks.data.value?.[0]
  if (pb) genForm.playbookKey = `${pb.playbook_id}@${pb.version}`
  genForm.producer = 'NATIVE_TEMPLATE'
  genForm.model_profile_id = modelSettings.data.value?.default_profile_id ?? ''
  genForm.thinking_mode = ''
  genForm.probe_ids = []
  genForm.knowledge_snapshot_ids = pendingSnapshotId.value
    ? [pendingSnapshotId.value]
    : referenceSnapshots.value.slice(0, 1).map(s => s.id)
  genForm.runtime_knowledge_snapshot_id = ''
  genForm.max_candidates = 12
  genForm.max_tokens = 8192
  genForm.timeout_seconds = 120
  genForm.focus_notes = ''
  showAdvancedGenParams.value = false
  dialog.value = 'generate'
}

function isCandidateImmutable(cand: EvaluationCandidate) {
  return Boolean(cand.published_dataset_version_id) || cand.approval_status === 'SUPERSEDED'
}

function openEditCandidate(cand: EvaluationCandidate) {
  if (isCandidateImmutable(cand)) return
  save.error.value = undefined
  editJsonError.value = ''
  editingCandidate.value = cand
  editForm.case_key = cand.case_key
  editForm.input_json = JSON.stringify(cand.case_json.input_json ?? {}, null, 2)
  editForm.expected_output_json =
    cand.case_json.expected_output_json === null || cand.case_json.expected_output_json === undefined
      ? 'null'
      : JSON.stringify(cand.case_json.expected_output_json, null, 2)
  editForm.tags_text = (cand.case_json.tags_json ?? []).join(', ')
  editForm.is_critical = Boolean(cand.case_json.is_critical)
  editForm.requires_authoritative_verification = Boolean(cand.case_json.requires_authoritative_verification)
  editForm.defect_hypothesis = cand.provenance_json.test_design?.defect_hypothesis ?? ''
  editForm.human_adjudication_note = cand.provenance_json.oracle?.human_adjudication_note ?? ''
  editForm.oracle_note_ids = (cand.provenance_json.oracle?.note_refs ?? [])
    .map(nr => nr.note_id)
    .filter(Boolean)
  dialog.value = 'editCandidate'
}

function openFailureLogDialog() {
  notice.value = ''
  showFailureLogImport.value = true
}

function onFailureLogsStaged(res: StageCandidatesResult) {
  drawerTab.value = 'candidates'
  const rejSuffix = res.rejected?.length ? ` · ${t('Rejected')}: ${res.rejected.length}` : ''
  notice.value = `${t('Candidates Staged')} · ${res.candidates.length}${rejSuffix}`
  refreshCandidates.value++
}

function openPublishApproved() {
  save.error.value = undefined
  publishForm.version_tag = ''
  publishForm.base_version_tag = ''
  dialog.value = 'publishApproved'
}

function openImportLangfuse() {
  save.error.value = undefined
  langfuseForm.limit = 20
  langfuseForm.since = ''
  langfuseForm.tag = ''
  langfuseForm.max_score = ''
  dialog.value = 'importLangfuse'
}

function closeDialog(close: () => void) {
  if (save.busy.value) return
  dialog.value = undefined
  close()
}

function updateSensitivity() {
  if (sensitivity.value === 'RESTRICTED') egress.value = false
}

function toggleCandidate(cand: EvaluationCandidate, checked: boolean) {
  if (cand.approval_status !== 'APPROVED' || isCandidateImmutable(cand)) return
  if (checked) selectedCandidateIds.value.add(cand.id)
  else selectedCandidateIds.value.delete(cand.id)
}

const confirmedOracleSupport = ref(new Set<string>())
const selectedEvalModes = ref<Record<string, 'DETERMINISTIC_COMPONENT' | 'HYBRID' | 'SEMANTIC_OR_HUMAN'>>({})
const selectedSemanticVerifiers = ref<Record<string, 'JUDGE' | 'HUMAN_REVIEW'>>({})

function defaultHybridVerifier(): 'JUDGE' | 'HUMAN_REVIEW' {
  if (selected.value && !selected.value.allow_external_llm && !modelProfiles.value.some(p => p.is_local)) {
    return 'HUMAN_REVIEW'
  }
  return 'JUDGE'
}

function effectiveHybridVerifier(cand: EvaluationCandidate): 'JUDGE' | 'HUMAN_REVIEW' {
  return selectedSemanticVerifiers.value[oracleConfirmKey(cand)] ?? defaultHybridVerifier()
}

function setSelectedSemanticVerifier(cand: EvaluationCandidate, verifier: 'JUDGE' | 'HUMAN_REVIEW') {
  selectedSemanticVerifiers.value = { ...selectedSemanticVerifiers.value, [oracleConfirmKey(cand)]: verifier }
}

function oracleConfirmKey(cand: EvaluationCandidate) {
  return `${cand.id}:${cand.content_sha256}`
}

function toggleOracleSupport(cand: EvaluationCandidate, checked: boolean) {
  const key = oracleConfirmKey(cand)
  if (checked) confirmedOracleSupport.value.add(key)
  else confirmedOracleSupport.value.delete(key)
}

function candidateNeedsOracleConfirm(cand: EvaluationCandidate) {
  const kind = cand.provenance_json.oracle?.authority_kind
  if (kind === 'KNOWLEDGE_T1_T2') return true
  return kind === 'APPROVED_PROJECT_NOTE' && cand.provenance_json.producer?.kind === 'NATIVE_LLM'
}

function candidateNeedsScopeDecision(cand: EvaluationCandidate) {
  return Boolean(cand.provenance_json.test_design?.requires_scope_decision) && cand.approval_status !== 'APPROVED' && !isCandidateImmutable(cand)
}

function effectiveEvalMode(cand: EvaluationCandidate) {
  return (
    cand.case_json.evaluation_mode
    ?? cand.provenance_json.approval?.evaluation_mode
    ?? cand.provenance_json.test_design?.recommended_evaluation_mode
    ?? null
  )
}

function setSelectedEvalMode(
  cand: EvaluationCandidate,
  mode: 'DETERMINISTIC_COMPONENT' | 'HYBRID' | 'SEMANTIC_OR_HUMAN',
) {
  selectedEvalModes.value = { ...selectedEvalModes.value, [oracleConfirmKey(cand)]: mode }
}

function candidateNeedsOracleAnchor(cand: EvaluationCandidate) {
  if (cand.provenance_json.source !== 'failure_log_import') return false
  const cj = cand.case_json
  const hasExpectation = (
    (cj.expected_output_json !== null && cj.expected_output_json !== undefined
      && !(typeof cj.expected_output_json === 'object' && !Array.isArray(cj.expected_output_json) && Object.keys(cj.expected_output_json as Record<string, unknown>).length === 0))
    || cj.expected_tools_json != null
    || cj.expected_contexts_json != null
  )
  if (hasExpectation) return false
  const oracle = cand.provenance_json.oracle
  return !(
    oracle?.spans?.length
    || oracle?.note_refs?.length
    || oracle?.human_adjudication_note?.trim()
  )
}

function approveDisabled(cand: EvaluationCandidate) {
  if (isCandidateImmutable(cand)) return true
  if (candidateNeedsOracleAnchor(cand)) return true
  const key = oracleConfirmKey(cand)
  if (candidateNeedsOracleConfirm(cand) && !confirmedOracleSupport.value.has(key)) return true
  if (candidateNeedsScopeDecision(cand) && !selectedEvalModes.value[key]) return true
  return false
}

async function reviewCandidate(cand: EvaluationCandidate, decision: 'APPROVED' | 'REJECTED') {
  if (isCandidateImmutable(cand)) return
  const key = oracleConfirmKey(cand)
  const needsOracleConfirm = decision === 'APPROVED' && candidateNeedsOracleConfirm(cand)
  const chosenMode = decision === 'APPROVED' ? selectedEvalModes.value[key] : undefined
  const chosenVerifier = chosenMode === 'HYBRID' ? effectiveHybridVerifier(cand) : undefined
  reviewingCandidateKey.value = `${cand.id}:${decision}`
  try {
    await reviewAction.run(async () => {
      const updated = await api.json<EvaluationCandidate>(`/candidates/${encodeURIComponent(cand.id)}/review`, {
        method: 'POST',
        body: {
          version_no: cand.version_no,
          expected_content_sha256: cand.content_sha256,
          decision,
          confirm_oracle_support: needsOracleConfirm ? confirmedOracleSupport.value.has(key) : false,
          ...(chosenMode ? { evaluation_mode: chosenMode } : {}),
          ...(chosenVerifier ? { semantic_verifier: chosenVerifier } : {}),
        },
      })
      confirmedOracleSupport.value.delete(key)
      const nextModes = { ...selectedEvalModes.value }
      delete nextModes[key]
      selectedEvalModes.value = nextModes
      const nextVerifiers = { ...selectedSemanticVerifiers.value }
      delete nextVerifiers[key]
      selectedSemanticVerifiers.value = nextVerifiers
      if (updated.approval_status !== 'APPROVED') selectedCandidateIds.value.delete(updated.id)
      refreshCandidates.value++
    })
  } finally {
    reviewingCandidateKey.value = ''
  }
}

function submit() {
  return save.run(async () => {
    if (dialog.value === 'create' && project.value && name.value.trim()) {
      await api.json<Dataset>('/datasets', { method: 'POST',
        body: { project_id: project.value, name: name.value.trim(), sensitivity_level: sensitivity.value, allow_external_llm: egress.value },
      })
      projectId.value = project.value
      search.value = ''
      selected.value = undefined
      refresh.value++
    } else if (dialog.value === 'import' && selected.value && tag.value.trim()) {
      const imported = file.value ? parseDatasetCases(await file.value.text()) : cases.value
      if (!imported) return
      await api.json<DatasetVersion>(datasetPath(selected.value.id) + '/versions/import', { method: 'POST',
        body: { version_tag: tag.value.trim(), cases: imported },
      })
      refreshVersions.value++
    } else if (dialog.value === 'generate' && selected.value) {
      const [playbook_id, playbook_version] = genForm.playbookKey.split('@')
      const payload: GenerateCandidatesPayload = {
        producer: genForm.producer,
        playbook_id: playbook_id || 'core-agent-eval',
        playbook_version: playbook_version || '1.0.0',
        probe_ids: genForm.probe_ids.length ? genForm.probe_ids : null,
        knowledge_snapshot_ids: genForm.knowledge_snapshot_ids,
        runtime_knowledge_snapshot_id: genForm.runtime_knowledge_snapshot_id || null,
        model_profile_id: genForm.producer === 'NATIVE_LLM' && genForm.model_profile_id ? genForm.model_profile_id : null,
        thinking_mode: genForm.producer === 'NATIVE_LLM' && genForm.thinking_mode ? genForm.thinking_mode : null,
        max_candidates: genForm.max_candidates,
        ...(genForm.producer === 'NATIVE_LLM'
          ? {
              max_tokens: genForm.max_tokens,
              timeout_seconds: genForm.timeout_seconds,
            }
          : {}),
        focus_notes: genForm.focus_notes.trim() || null,
      }
      const res = await api.json<{
        generation_run: TestGenerationRun
        candidates: EvaluationCandidate[]
        rejected?: { case_key: string; reason: string }[]
      }>(
        datasetPath(selected.value.id) + '/generate-candidates',
        {
          method: 'POST',
          body: payload,
        },
      )
      pendingSnapshotId.value = ''
      drawerTab.value = 'candidates'
      const rejSuffix = res.rejected?.length ? ` · ${t('Rejected')}: ${res.rejected.length}` : ''
      notice.value = `${t('Candidates')}: ${res.candidates.length}${rejSuffix}`
      refreshCandidates.value++
      refreshRuns.value++
    } else if (dialog.value === 'editCandidate' && editingCandidate.value) {
      let parsedInput: unknown
      let parsedExpected: unknown
      try {
        parsedInput = JSON.parse(editForm.input_json)
        parsedExpected = JSON.parse(editForm.expected_output_json)
        editJsonError.value = ''
      } catch {
        editJsonError.value = t('Enter a valid JSON object.')
        return
      }
      const tags = [...new Set(editForm.tags_text.split(',').map(s => s.trim()).filter(Boolean))]
      await api.json<EvaluationCandidate>(`/candidates/${encodeURIComponent(editingCandidate.value.id)}`, {
        method: 'PATCH',
        body: {
          version_no: editingCandidate.value.version_no,
          case: {
            case_key: editForm.case_key.trim() || editingCandidate.value.case_key,
            category: editingCandidate.value.case_json.category || 'general',
            tags_json: tags,
            is_critical: editForm.is_critical,
            requires_authoritative_verification: editForm.requires_authoritative_verification,
            input_json: parsedInput,
            expected_output_json: parsedExpected,
            expected_tools_json: editingCandidate.value.case_json.expected_tools_json ?? null,
            expected_contexts_json: editingCandidate.value.case_json.expected_contexts_json ?? null,
          },
          defect_hypothesis: editForm.defect_hypothesis.trim() || null,
          human_adjudication_note: editForm.human_adjudication_note.trim() || null,
          oracle_note_ids: editForm.oracle_note_ids,
        },
      })
      selectedCandidateIds.value.delete(editingCandidate.value.id)
      confirmedOracleSupport.value.delete(oracleConfirmKey(editingCandidate.value))
      refreshCandidates.value++
    } else if (dialog.value === 'publishApproved' && selected.value && publishForm.version_tag.trim() && selectedCandidateIds.value.size) {
      const created = await api.json<DatasetVersion>(datasetPath(selected.value.id) + '/publish-approved', {
        method: 'POST',
        body: {
          version_tag: publishForm.version_tag.trim(),
          candidate_ids: [...selectedCandidateIds.value],
          base_version_tag: publishForm.base_version_tag || null,
        },
      })
      selectedCandidateIds.value.clear()
      drawerTab.value = 'versions'
      notice.value = `${t('Version Created')} · ${created.version_tag}`
      refreshVersions.value++
      refreshCandidates.value++
    } else if (dialog.value === 'importLangfuse' && selected.value) {
      const payload: ImportLangfuseTracesRequest = {
        limit: langfuseForm.limit,
        ...(langfuseForm.since.trim() ? { since: langfuseForm.since.trim() } : {}),
        ...(langfuseForm.tag.trim() ? { tag: langfuseForm.tag.trim() } : {}),
        ...(langfuseForm.max_score.trim() ? { max_score: langfuseForm.max_score.trim() } : {}),
      }
      const res = await api.json<{
        candidates: EvaluationCandidate[]
        rejected?: { case_key: string; reason: string }[]
      }>(datasetPath(selected.value.id) + '/candidates/import-langfuse-traces', {
        method: 'POST',
        body: payload,
      })
      drawerTab.value = 'candidates'
      const rejSuffix = res.rejected?.length ? ` · ${t('Rejected')}: ${res.rejected.length}` : ''
      notice.value = `${t('Candidates Staged')} · ${res.candidates.length}${rejSuffix}`
      refreshCandidates.value++
    } else return
    dialog.value = undefined
  })
}

function download(version: DatasetVersion) {
  const dataset = selected.value
  if (!dataset) return
  return downloadAction.run(async () => {
    const response = await api.request(datasetPath(dataset.id) + '/versions/' + encodeURIComponent(version.version_tag) + '/export')
    const url = URL.createObjectURL(await response.blob())
    const link = document.createElement('a')
    link.href = url
    link.download = version.version_tag + '.json'
    link.click()
    setTimeout(() => URL.revokeObjectURL(url), 10_000)
  })
}

function versionApprovalLabel(version: DatasetVersion) {
  const manifest = version.approval_manifest_json as { mode?: string; playbook_refs?: { playbook_id: string; version: string }[] } | null | undefined
  if (!manifest?.mode) return ''
  const pb = manifest.playbook_refs?.[0]
  return pb ? `${manifest.mode} · ${pb.playbook_id}@${pb.version}` : manifest.mode
}

function hasDeclarativeAssertions(cand: EvaluationCandidate) {
  const expected = cand.case_json.expected_output_json
  return Boolean(expected && typeof expected === 'object' && !Array.isArray(expected) && '$aof_assertions' in (expected as Record<string, unknown>))
}

onMounted(() => {
  const qProject = typeof route?.query?.project_id === 'string' ? route.query.project_id : ''
  const qSnapshot = typeof route?.query?.snapshot_id === 'string' ? route.query.snapshot_id : ''
  if (qProject) projectId.value = qProject
  if (qSnapshot) pendingSnapshotId.value = qSnapshot
})

watch(() => [route?.query?.project_id, route?.query?.snapshot_id] as const, ([qProject, qSnapshot]) => {
  if (typeof qProject === 'string' && qProject) projectId.value = qProject
  if (typeof qSnapshot === 'string' && qSnapshot) pendingSnapshotId.value = qSnapshot
})

watch(() => datasets.data.value, rows => {
  if (pendingSnapshotId.value && !selected.value && rows && rows.length) {
    openDataset(rows[0]!, 'candidates')
    openGenerateDialog()
  }
})
</script>

<template>
  <section class="page" data-testid="datasets-page">
    <div class="page-head">
      <h1>{{ t('Datasets') }}</h1>
      <el-button type="primary" @click="open('create')"><Plus :size="16" />{{ t('New Dataset') }}</el-button>
    </div>

    <section class="panel">
      <div class="filters">
        <el-input v-model="search" :prefix-icon="Search" clearable :aria-label="t('Search datasets')" :placeholder="t('Search datasets')" />
        <el-select v-model="projectId" filterable clearable :value-on-clear="''" :placeholder="t('All Projects')" :aria-label="t('Projects')" @change="selected = undefined">
          <el-option v-for="item in projects.data.value" :key="item.id"
            :label="item.status === 'ARCHIVED' ? `${item.name} (${t('ARCHIVED')})` : item.name"
            :value="item.id" />
        </el-select>
      </div>
      <Failure :error="projects.error.value || datasets.error.value" />
      <el-table v-loading="datasets.busy.value && !datasets.data.value" class="section-gap" :data="visible"
        :empty-text="t(search || projectId ? 'No results' : 'No datasets yet')" size="small">
        <DatasetColumn :label="t('Name')" min-width="170">
          <template #default="{ row }">
            <el-button link type="primary" @click="openDataset(row)">{{ row.name }}</el-button>
            <p class="meta">
              {{ byId.get(row.project_id)?.name ?? row.project_id }}
              <el-tag v-if="byId.get(row.project_id)?.status === 'ARCHIVED'" size="small" type="info">{{ t('ARCHIVED') }}</el-tag>
            </p>
          </template>
        </DatasetColumn>
        <DatasetColumn :label="t('Sensitivity')" min-width="130"><template #default="{ row }"><el-tag effect="plain">{{ t(row.sensitivity_level) }}</el-tag></template></DatasetColumn>
        <DatasetColumn :label="t('External LLM')" min-width="130"><template #default="{ row }"><el-tag :type="row.allow_external_llm ? 'success' : 'info'">{{ t(row.allow_external_llm ? 'Allowed' : 'Blocked') }}</el-tag></template></DatasetColumn>
        <DatasetColumn :label="t('Action')" min-width="240">
          <template #default="{ row }">
            <div class="toolbar">
              <el-button size="small" type="primary" plain @click="openDataset(row, 'versions')">{{ t('View Versions') }}</el-button>
              <el-button size="small" plain data-testid="open-candidates-btn" @click="openDataset(row, 'candidates')">
                <Sparkles :size="13" />{{ t('Candidates') }}
              </el-button>
            </div>
          </template>
        </DatasetColumn>
      </el-table>
    </section>

    <el-drawer :model-value="!!selected" :title="selected?.name ?? t('Dataset Versions')" size="min(960px, 96vw)" @close="selected = undefined">
      <div class="section-head">
        <div class="toolbar">
          <el-tag v-if="selected" effect="plain">{{ t(selected.sensitivity_level) }}</el-tag>
          <el-tag v-if="selected" :type="selected.allow_external_llm ? 'success' : 'info'">
            {{ t(selected.allow_external_llm ? 'Allowed' : 'Blocked') }}
          </el-tag>
          <el-tag v-if="selectedProjectArchived" size="small" type="info">{{ t('ARCHIVED') }}</el-tag>
        </div>
        <div v-if="!selectedProjectArchived" class="toolbar">
          <el-button type="primary" data-testid="generate-candidates-btn" @click="openGenerateDialog">
            <Sparkles :size="14" />{{ t('Generate Candidates') }}
          </el-button>
          <el-button data-testid="header-failure-log-import-btn" @click="openFailureLogDialog">
            <FileWarning :size="14" />{{ t('Import Failure Logs') }}
          </el-button>
          <el-button @click="open('import')">{{ t('Import Version') }}</el-button>
        </div>
      </div>

      <el-alert v-if="notice" type="success" :title="notice" show-icon class="section-gap" @close="notice = ''" />
      <Failure :error="versions.error.value || candidates.error.value || generationRuns.error.value || playbooks.error.value || projectSnapshots.error.value || downloadAction.error.value || reviewAction.error.value" />

      <el-tabs v-model="drawerTab" class="section-gap">
        <el-tab-pane :label="t('Dataset Versions')" name="versions">
          <el-table v-loading="versions.busy.value && !versions.data.value" :data="versions.data.value ?? []" size="small">
            <DatasetVersionColumn prop="version_tag" :label="t('Version Tag')" min-width="140" />
            <DatasetVersionColumn prop="case_count" :label="t('Cases')" width="80" />
            <DatasetVersionColumn prop="critical_case_count" :label="t('Critical Cases')" width="95" />
            <DatasetVersionColumn :label="t('Provenance')" min-width="180">
              <template #default="{ row }">
                <el-tag v-if="versionApprovalLabel(row)" size="small" type="success" effect="plain">
                  {{ versionApprovalLabel(row) }}
                </el-tag>
                <span v-else class="meta">—</span>
              </template>
            </DatasetVersionColumn>
            <DatasetVersionColumn prop="content_sha256" :label="t('Content SHA-256')" show-overflow-tooltip />
            <DatasetVersionColumn :label="t('Action')" min-width="145">
              <template #default="{ row }">
                <el-button size="small" type="primary" plain :disabled="downloadAction.busy.value" @click="download(row)">
                  {{ t('Export Version') }}
                </el-button>
              </template>
            </DatasetVersionColumn>
          </el-table>
        </el-tab-pane>

        <el-tab-pane :label="`${t('Candidates')} (${candidates.data.value?.length ?? 0})`" name="candidates">
          <div class="toolbar cand-toolbar">
            <el-select v-model="candidateFilter" clearable size="small" :placeholder="t('All statuses')" style="width: 180px">
              <el-option value="DRAFT" :label="t('DRAFT')" />
              <el-option value="APPROVED" :label="t('APPROVED')" />
              <el-option value="REJECTED" :label="t('REJECTED')" />
              <el-option value="SUPERSEDED" :label="t('SUPERSEDED')" />
            </el-select>
            <div v-if="!selectedProjectArchived" class="toolbar">
              <el-button
                size="small"
                data-testid="open-failure-log-import-btn"
                @click="openFailureLogDialog"
              ><FileWarning :size="13" />{{ t('Import Failure Logs') }}</el-button>
              <el-button
                v-if="langfuseImportEnabled"
                size="small"
                data-testid="import-langfuse-btn"
                @click="openImportLangfuse"
              >{{ t('Import from Langfuse') }}</el-button>
              <el-button
                type="primary"
                size="small"
                data-testid="publish-approved-btn"
                :disabled="!selectedCandidateIds.size"
                @click="openPublishApproved"
              >
                <Upload :size="13" />{{ t('Publish Approved Version') }} ({{ selectedCandidateIds.size }})
              </el-button>
            </div>
          </div>

          <div v-if="!(candidates.data.value?.length)" class="empty-msg meta">
            {{ t('No evaluation candidates yet.') }}
          </div>
          <div v-else class="cand-list" data-testid="candidate-list">
            <article v-for="cand in candidates.data.value" :key="cand.id" class="cand-card" :data-testid="'candidate-' + cand.case_key">
              <div class="cand-head">
                <div class="badge-row">
                  <el-checkbox
                    :model-value="selectedCandidateIds.has(cand.id)"
                    :disabled="cand.approval_status !== 'APPROVED' || isCandidateImmutable(cand)"
                    :aria-label="t('Select Case') + ' ' + cand.case_key"
                    @change="toggleCandidate(cand, $event === true)"
                  />
                  <strong>{{ cand.case_key }}</strong>
                  <el-tag
                    size="small"
                    :type="cand.approval_status === 'APPROVED' ? 'success' : cand.approval_status === 'REJECTED' ? 'danger' : cand.approval_status === 'SUPERSEDED' ? 'info' : 'warning'"
                  >{{ t(cand.approval_status) }}</el-tag>
                  <el-tag
                    v-if="cand.published_dataset_version_id"
                    size="small"
                    type="success"
                    effect="dark"
                    :title="cand.published_dataset_version_id"
                    :data-testid="'published-candidate-' + cand.case_key"
                  >{{ t('Published') }}</el-tag>
                  <el-tag v-if="effectiveEvalMode(cand)" size="small" :type="effectiveEvalMode(cand) === 'DETERMINISTIC_COMPONENT' ? 'info' : 'primary'" effect="plain" :data-testid="'eval-mode-' + cand.case_key">
                    {{ t(effectiveEvalMode(cand)!) }}
                  </el-tag>
                  <el-tag v-if="cand.provenance_json.methodology?.probe_id" size="small" effect="plain">
                    {{ cand.provenance_json.methodology.probe_id }}
                  </el-tag>
                  <el-tag v-if="cand.provenance_json.test_design?.family" size="small" type="info" effect="plain">
                    {{ cand.provenance_json.test_design.family }}
                  </el-tag>
                  <el-tag v-if="hasDeclarativeAssertions(cand)" size="small" type="success" effect="plain">
                    $aof_assertions
                  </el-tag>
                  <el-tag v-if="cand.case_json.is_critical" size="small" type="danger" effect="plain">
                    {{ t('Critical') }}
                  </el-tag>
                  <el-tag v-if="cand.case_json.requires_authoritative_verification" size="small" type="warning" effect="plain">
                    {{ t('Authoritative Verification Required') }}
                  </el-tag>
                  <el-tag
                    v-if="candidateNeedsOracleAnchor(cand) && cand.approval_status !== 'APPROVED'"
                    size="small"
                    type="warning"
                    effect="dark"
                    :data-testid="'oracle-anchor-required-' + cand.case_key"
                  >{{ t('Oracle Anchor Required') }}</el-tag>
                  <el-tag
                    v-for="warn in cand.provenance_json.test_design?.coverage_warnings ?? []"
                    :key="warn"
                    size="small"
                    type="danger"
                    effect="plain"
                    :data-testid="'coverage-warning-' + cand.case_key"
                  >{{ t(warn) }}</el-tag>
                </div>
                <div v-if="!selectedProjectArchived" class="toolbar">
                  <el-button
                    v-if="cand.approval_status !== 'APPROVED'"
                    size="small"
                    type="success"
                    plain
                    :loading="reviewingCandidateKey === `${cand.id}:APPROVED` && reviewAction.busy.value"
                    :disabled="reviewAction.busy.value || approveDisabled(cand)"
                    :title="candidateNeedsOracleAnchor(cand) ? t('Edit candidate to anchor an expected outcome or authoritative oracle before approving.') : undefined"
                    :data-testid="'approve-candidate-' + cand.case_key"
                    @click="reviewCandidate(cand, 'APPROVED')"
                  ><CheckCircle2 v-if="!(reviewingCandidateKey === `${cand.id}:APPROVED` && reviewAction.busy.value)" :size="13" />{{ t('Approve') }}</el-button>
                  <el-button
                    size="small"
                    :type="candidateNeedsOracleAnchor(cand) ? 'warning' : undefined"
                    plain
                    :disabled="isCandidateImmutable(cand)"
                    :title="isCandidateImmutable(cand) ? t('Published or superseded candidates are immutable.') : undefined"
                    :data-testid="'edit-candidate-' + cand.case_key"
                    @click="openEditCandidate(cand)"
                  ><Edit3 :size="13" />{{ t(candidateNeedsOracleAnchor(cand) ? 'Edit & Anchor Oracle' : 'Edit') }}</el-button>
                  <el-button
                    v-if="cand.approval_status !== 'REJECTED'"
                    size="small"
                    type="danger"
                    plain
                    :loading="reviewingCandidateKey === `${cand.id}:REJECTED` && reviewAction.busy.value"
                    :disabled="reviewAction.busy.value || isCandidateImmutable(cand)"
                    :title="isCandidateImmutable(cand) ? t('Published or superseded candidates are immutable.') : undefined"
                    :data-testid="'reject-candidate-' + cand.case_key"
                    @click="reviewCandidate(cand, 'REJECTED')"
                  ><XCircle v-if="!(reviewingCandidateKey === `${cand.id}:REJECTED` && reviewAction.busy.value)" :size="13" />{{ t('Reject') }}</el-button>
                </div>
              </div>

              <p v-if="cand.provenance_json.test_design?.rule_statement" class="meta">
                <strong>{{ t('Rule:') }}</strong> {{ cand.provenance_json.test_design.rule_statement }}
              </p>
              <p v-if="cand.provenance_json.test_design?.design_rationale" class="meta">
                <strong>{{ t('Rationale:') }}</strong> {{ cand.provenance_json.test_design.design_rationale }}
              </p>
              <p v-if="cand.provenance_json.test_design?.defect_hypothesis" class="meta">
                <strong>{{ t('Defect Hypothesis') }}:</strong> {{ cand.provenance_json.test_design.defect_hypothesis }}
              </p>

              <div
                v-if="cand.provenance_json.oracle?.spans?.length || cand.provenance_json.oracle?.note_refs?.length || cand.provenance_json.oracle?.ref_integrity"
                class="oracle-box"
                :data-testid="'oracle-box-' + cand.case_key"
              >
                <div class="badge-row">
                  <strong class="meta">{{ t('Authoritative Evidence') }}</strong>
                  <el-tag v-if="cand.provenance_json.oracle?.ref_integrity" size="small" effect="plain">
                    {{ t('Oracle Integrity') }}: {{ t(cand.provenance_json.oracle.ref_integrity) }}
                  </el-tag>
                  <el-tag v-if="cand.provenance_json.oracle?.source_authority_tier" size="small" type="info" effect="plain">
                    {{ cand.provenance_json.oracle.source_authority_tier }}
                  </el-tag>
                  <el-tag
                    v-if="cand.provenance_json.oracle?.oracle_support_status"
                    size="small"
                    :type="cand.provenance_json.oracle.oracle_support_status === 'HUMAN_CONFIRMED' ? 'success' : 'warning'"
                    effect="plain"
                  >{{ t('Support Status') }}: {{ t(cand.provenance_json.oracle.oracle_support_status) }}</el-tag>
                </div>
                <div v-for="(sp, idx) in cand.provenance_json.oracle?.spans ?? []" :key="'sp-' + idx" class="span-row">
                  <el-tag size="small" type="success">{{ sp.authority_tier }}</el-tag>
                  <code class="meta">bytes {{ sp.byte_start }}–{{ sp.byte_end }}</code>
                  <span class="quote">“{{ sp.quote }}”</span>
                </div>
                <div v-for="(nr, idx) in cand.provenance_json.oracle?.note_refs ?? []" :key="'nr-' + idx" class="span-row">
                  <el-tag size="small" type="primary">{{ nr.kind }}</el-tag>
                  <strong v-if="nr.title" class="meta">{{ nr.title }}</strong>
                  <span v-if="nr.quote" class="quote">“{{ nr.quote }}”</span>
                </div>
                <el-checkbox
                  v-if="candidateNeedsOracleConfirm(cand) && cand.approval_status !== 'APPROVED'"
                  :model-value="confirmedOracleSupport.has(oracleConfirmKey(cand))"
                  :data-testid="'confirm-oracle-support-' + cand.case_key"
                  @change="toggleOracleSupport(cand, $event === true)"
                >{{ t('Confirm cited oracle supports expected outcome') }}</el-checkbox>
              </div>

              <div v-if="candidateNeedsScopeDecision(cand)" class="oracle-box scope-box" :data-testid="'scope-decision-' + cand.case_key">
                <div class="meta"><strong>{{ t('Scope Decision Required') }}</strong></div>
                <el-radio-group
                  :model-value="selectedEvalModes[oracleConfirmKey(cand)] ?? ''"
                  @update:model-value="setSelectedEvalMode(cand, $event as 'HYBRID' | 'DETERMINISTIC_COMPONENT')"
                >
                  <el-radio value="HYBRID" :data-testid="'choose-hybrid-' + cand.case_key">
                    {{ t('Upgrade to HYBRID (keep deterministic check + require semantic verification)') }}
                  </el-radio>
                  <el-radio value="DETERMINISTIC_COMPONENT" :data-testid="'choose-component-' + cand.case_key">
                    {{ t('Scope to DETERMINISTIC_COMPONENT (component/protocol/routing only)') }}
                  </el-radio>
                </el-radio-group>
                <div v-if="selectedEvalModes[oracleConfirmKey(cand)] === 'HYBRID'" class="verifier-picker" :data-testid="'semantic-verifier-' + cand.case_key">
                  <span class="meta"><strong>{{ t('Semantic Verifier') }}</strong></span>
                  <el-radio-group
                    :model-value="effectiveHybridVerifier(cand)"
                    @update:model-value="setSelectedSemanticVerifier(cand, $event as 'JUDGE' | 'HUMAN_REVIEW')"
                  >
                    <el-radio value="JUDGE" :data-testid="'verifier-judge-' + cand.case_key">{{ t('LLM Judge (requires configured Judge model)') }}</el-radio>
                    <el-radio value="HUMAN_REVIEW" :data-testid="'verifier-human-' + cand.case_key">{{ t('Human Review (no external LLM required)') }}</el-radio>
                  </el-radio-group>
                </div>
              </div>

              <CandidateObservationBox
                :evidence="cand.provenance_json.historical_evidence"
                :data-testid="'observation-evidence-' + cand.case_key"
              />

              <div class="two-col">
                <div>
                  <div class="meta"><strong>{{ t('Input') }}</strong></div>
                  <pre class="mini-code">{{ JSON.stringify(cand.case_json.input_json, null, 2) }}</pre>
                </div>
                <div>
                  <div class="meta"><strong>{{ t('Expected / Assertions') }}</strong></div>
                  <pre class="mini-code">{{ JSON.stringify(cand.case_json.expected_output_json, null, 2) }}</pre>
                </div>
              </div>
              <div v-if="cand.case_json.expected_tools_json != null || cand.case_json.expected_contexts_json != null" class="two-col">
                <div v-if="cand.case_json.expected_tools_json != null" data-testid="expected-tools-preview">
                  <div class="meta">
                    <strong>{{ t('Expected Tools') }}</strong>
                    <el-tag v-if="cand.case_json.expected_tools_json.length === 0" size="small" type="info" effect="plain">
                      {{ t('[] (0 tools expected)') }}
                    </el-tag>
                  </div>
                  <pre class="mini-code">{{ JSON.stringify(cand.case_json.expected_tools_json, null, 2) }}</pre>
                </div>
                <div v-if="cand.case_json.expected_contexts_json != null" data-testid="expected-contexts-preview">
                  <div class="meta"><strong>{{ t('Expected Contexts') }}</strong></div>
                  <pre class="mini-code">{{ JSON.stringify(cand.case_json.expected_contexts_json, null, 2) }}</pre>
                </div>
              </div>
            </article>
          </div>
        </el-tab-pane>

        <el-tab-pane :label="`${t('Generation History')} (${generationRuns.data.value?.length ?? 0})`" name="runs">
          <el-table v-loading="generationRuns.busy.value && !generationRuns.data.value" :data="generationRuns.data.value ?? []" size="small">
            <GenRunColumn prop="producer" :label="t('Producer')" width="145" />
            <GenRunColumn :label="t('Playbook')" min-width="170">
              <template #default="{ row }">
                <span>{{ row.playbook_id ?? '—' }}<template v-if="row.playbook_version">@{{ row.playbook_version }}</template></span>
              </template>
            </GenRunColumn>
            <GenRunColumn prop="status" :label="t('Status')" width="110" />
            <GenRunColumn :label="t('Candidates')" width="115">
              <template #default="{ row }">{{ row.candidate_count }} / -{{ row.rejected_draft_count }}</template>
            </GenRunColumn>
            <GenRunColumn :label="t('Probe Applicability')" min-width="200">
              <template #default="{ row }">
                <div class="badge-row">
                  <el-tag
                    v-for="pa in row.probe_applicability_json.slice(0, 4)"
                    :key="String(pa.probe_id)"
                    size="small"
                    :type="pa.status === 'APPLICABLE' ? 'success' : 'info'"
                    effect="plain"
                  >{{ pa.probe_id }}: {{ pa.status }}</el-tag>
                </div>
              </template>
            </GenRunColumn>
            <GenRunColumn :label="t('Created')" min-width="145">
              <template #default="{ row }">{{ time(row.created_at) }}</template>
            </GenRunColumn>
          </el-table>
        </el-tab-pane>
      </el-tabs>
    </el-drawer>

    <el-dialog
      :model-value="!!dialog"
      :close-on-click-modal="false"
      :title="t(
        dialog === 'create' ? 'New Dataset'
          : dialog === 'import' ? 'Import Version'
          : dialog === 'generate' ? 'Generate Candidates'
          : dialog === 'editCandidate' ? 'Edit Candidate'
          : dialog === 'importLangfuse' ? 'Import from Langfuse'
          : 'Publish Approved Version'
      )"
      width="min(640px, 94vw)"
      :before-close="closeDialog"
    >
      <Failure :error="save.error.value" />
      <form class="form-stack" @submit.prevent="submit">
        <template v-if="dialog === 'create'">
          <label>{{ t('Project') }}<el-select v-model="project" filterable><el-option v-for="item in activeProjects" :key="item.id" :label="item.name" :value="item.id" /></el-select></label>
          <label>{{ t('Name') }}<el-input v-model="name" maxlength="160" required /></label>
          <label>{{ t('Sensitivity') }}<el-select v-model="sensitivity" @change="updateSensitivity"><el-option v-for="level in sensitivityLevels" :key="level" :label="t(level)" :value="level" /></el-select></label>
          <el-checkbox v-model="egress" :disabled="sensitivity === 'RESTRICTED'">{{ t('Allow External LLM') }}</el-checkbox>
        </template>

        <template v-else-if="dialog === 'import'">
          <label>{{ t('Version Tag') }}<el-input v-model="tag" maxlength="80" required /></label>
          <div class="file-picker">
            <label>{{ t('JSON or JSONL File') }}
              <span class="file-control">
                <input ref="fileInput" type="file" accept=".json,.jsonl" :disabled="save.busy.value"
                  @change="file = ($event.target as HTMLInputElement).files?.[0]" />
                <span>{{ t('Choose file') }}</span>
                <span class="meta">{{ file?.name ?? t('No file chosen') }}</span>
              </span>
            </label>
            <el-button v-if="file" :disabled="save.busy.value" @click="clearFile">{{ t('Clear') }}</el-button>
          </div>
          <label>{{ t('Paste JSON Array or JSONL') }}<el-input v-model="input" type="textarea" :rows="7" :disabled="!!file" /></label>
          <el-alert v-if="!file && input.trim() && !cases" :title="t('Enter a JSON array or one case object per line.')" type="error" :closable="false" />
        </template>

        <template v-else-if="dialog === 'generate'">
          <div class="two-col">
            <label>{{ t('Playbook') }}
              <el-select v-model="genForm.playbookKey" data-testid="playbook-select">
                <el-option
                  v-for="pb in playbooks.data.value ?? []"
                  :key="pb.playbook_id + '@' + pb.version"
                  :value="pb.playbook_id + '@' + pb.version"
                  :label="`${pb.name} (${pb.playbook_id}@${pb.version})`"
                />
              </el-select>
            </label>
            <label>{{ t('Producer') }}
              <el-select v-model="genForm.producer" data-testid="producer-select">
                <el-option value="NATIVE_TEMPLATE" :label="t('NATIVE_TEMPLATE')" />
                <el-option value="NATIVE_LLM" :label="t('NATIVE_LLM')" />
              </el-select>
            </label>
          </div>
          <el-alert
            v-if="genForm.producer === 'NATIVE_TEMPLATE'"
            type="info"
            :closable="false"
            show-icon
            data-testid="native-template-experimental-alert"
            :title="t('Experimental template scaffold: assumes Demo-like input/output schemas and does not replace cross-project intelligent test design. Review and adapt generated candidates before approval.')"
          />
          <div v-if="genForm.producer === 'NATIVE_LLM'" class="two-col">
            <label>{{ t('Model Profile') }}
              <el-select v-model="genForm.model_profile_id" clearable filterable>
                <el-option v-for="mp in modelProfiles" :key="mp.id" :value="mp.id" :label="`${mp.name} · ${mp.model} (${mp.protocol})`" />
              </el-select>
            </label>
            <label>{{ t('Thinking Mode') }}
              <el-select v-model="genForm.thinking_mode" data-testid="thinking-mode-select">
                <el-option value="" :label="t('Follow Model Profile')" />
                <el-option value="enabled" :label="t('Thinking Mode (Enabled)')" />
                <el-option value="disabled" :label="t('Non-Thinking Mode (Disabled)')" />
              </el-select>
            </label>
          </div>
          <label>{{ t('Authoritative Snapshots (T1/T2)') }}
            <el-select v-model="genForm.knowledge_snapshot_ids" multiple filterable :placeholder="t('Select T1/T2 snapshots')">
              <el-option
                v-for="s in referenceSnapshots"
                :key="s.id"
                :value="s.id"
                :label="`${s.authority_tier} · ${s.content_sha256.slice(0, 10)} (${s.captured_item_count})`"
              />
            </el-select>
          </label>
          <div class="two-col">
            <label>{{ t('Runtime Snapshot (T3/T4, Optional)') }}
              <el-select v-model="genForm.runtime_knowledge_snapshot_id" clearable filterable>
                <el-option
                  v-for="s in runtimeSnapshots"
                  :key="s.id"
                  :value="s.id"
                  :label="`${s.authority_tier} · ${s.content_sha256.slice(0, 10)} (${s.captured_item_count})`"
                />
              </el-select>
            </label>
            <label>{{ t('Max Candidates') }}
              <el-input-number
                v-model="genForm.max_candidates"
                :min="1"
                :max="genForm.producer === 'NATIVE_LLM' ? 12 : 50"
                data-testid="gen-max-candidates"
              />
            </label>
          </div>
          <div v-if="genForm.producer === 'NATIVE_LLM'" class="advanced-gen-wrap">
            <div class="advanced-gen-head">
              <el-button
                link
                type="primary"
                size="small"
                data-testid="toggle-advanced-gen-params"
                @click="showAdvancedGenParams = !showAdvancedGenParams"
              >{{ t(showAdvancedGenParams ? 'Hide Advanced Generation Parameters' : 'Advanced Generation Parameters') }}</el-button>
              <el-button
                v-if="showAdvancedGenParams"
                link
                size="small"
                data-testid="reset-gen-defaults-btn"
                @click="resetLlmGenDefaults"
              >{{ t('Reset Defaults') }}</el-button>
            </div>
            <div v-if="showAdvancedGenParams" class="oracle-box" data-testid="advanced-gen-params-panel">
              <div class="two-col">
                <label>{{ t('Max Tokens') }}
                  <el-input-number
                    v-model="genForm.max_tokens"
                    :min="512"
                    :max="16384"
                    :step="512"
                    data-testid="gen-max-tokens"
                  />
                </label>
                <label>{{ t('Timeout (seconds)') }}
                  <el-input-number
                    v-model="genForm.timeout_seconds"
                    :min="15"
                    :max="300"
                    :step="15"
                    data-testid="gen-timeout-seconds"
                  />
                </label>
              </div>
              <p class="meta">{{ t('Applies only to Test Agent NATIVE_LLM generation (defaults: 4 candidates, 8192 tokens, 120s). Diagnostics, remediation, and Judge defaults remain unaffected.') }}</p>
            </div>
          </div>
          <label v-if="selectedPlaybook">{{ t('Probes (Optional)') }}
            <el-select v-model="genForm.probe_ids" multiple clearable :placeholder="t('All applicable probes')">
              <el-option
                v-for="pr in selectedPlaybook.probes"
                :key="pr.probe_id"
                :value="pr.probe_id"
                :label="`${pr.probe_id} · ${pr.title}`"
              />
            </el-select>
          </label>
          <label>{{ t('Focus Notes') }}<el-input v-model="genForm.focus_notes" type="textarea" :rows="2" maxlength="1000" /></label>
        </template>

        <template v-else-if="dialog === 'editCandidate'">
          <el-alert
            type="warning"
            :closable="false"
            show-icon
            :title="t('Editing a candidate resets its approval status to DRAFT and requires re-approval before publishing.')"
          />
          <CandidateObservationBox
            :evidence="editingCandidate?.provenance_json?.historical_evidence"
            compact
            data-testid="edit-observation-evidence"
          />
          <label>{{ t('Case') }}<el-input v-model="editForm.case_key" maxlength="120" required /></label>
          <label>{{ t('Tags (comma separated)') }}<el-input v-model="editForm.tags_text" /></label>
          <el-checkbox v-model="editForm.is_critical">{{ t('Critical') }}</el-checkbox>
          <el-checkbox v-model="editForm.requires_authoritative_verification">{{ t('Requires Authoritative Verification') }}</el-checkbox>
          <label>{{ t('Input JSON') }}<el-input v-model="editForm.input_json" type="textarea" :rows="4" /></label>
          <label>{{ t('Expected Output / $aof_assertions JSON') }}<el-input v-model="editForm.expected_output_json" type="textarea" :rows="5" /></label>
          <el-alert v-if="editJsonError" type="error" :closable="false" :title="editJsonError" />
          <label>{{ t('Authoritative Project Notes (T2 Oracle, Optional)') }}
            <el-select
              v-model="editForm.oracle_note_ids"
              multiple
              clearable
              filterable
              :placeholder="t('Select approved T2 rule / spec / contract notes')"
              data-testid="edit-oracle-notes-select"
            >
              <el-option
                v-for="note in approvedOracleNotes.data.value ?? []"
                :key="note.id"
                :value="note.id"
                :label="`${note.kind} · ${note.title}`"
              />
            </el-select>
          </label>
          <label>{{ t('Defect Hypothesis') }}<el-input v-model="editForm.defect_hypothesis" maxlength="500" /></label>
          <label>{{ t('Human Adjudication Note') }}<el-input v-model="editForm.human_adjudication_note" maxlength="1000" /></label>
        </template>

        <template v-else-if="dialog === 'publishApproved'">
          <p class="meta">{{ t('Selected approved candidates') }}: <strong>{{ selectedCandidateIds.size }}</strong></p>
          <label>{{ t('Version Tag') }}<el-input v-model="publishForm.version_tag" maxlength="80" required data-testid="publish-version-tag" /></label>
          <label>{{ t('Base Version') }}
            <el-select v-model="publishForm.base_version_tag" clearable :placeholder="t('None (new version)')">
              <el-option v-for="v in versions.data.value ?? []" :key="v.id" :value="v.version_tag" :label="v.version_tag" />
            </el-select>
          </label>
        </template>

        <template v-else-if="dialog === 'importLangfuse'">
          <p class="meta">{{ t('Imported failed traces are staged as DRAFT candidates and require human approval before publishing.') }}</p>
          <div class="two-col">
            <label>{{ t('Limit') }}
              <el-input-number v-model="langfuseForm.limit" :min="1" :max="50" :precision="0" data-testid="langfuse-limit" />
            </label>
            <label>{{ t('Max Score (Optional)') }}
              <el-input v-model="langfuseForm.max_score" inputmode="decimal" placeholder="0.5" data-testid="langfuse-max-score" />
            </label>
          </div>
          <div class="two-col">
            <label>{{ t('Tag (Optional)') }}
              <el-input v-model="langfuseForm.tag" maxlength="80" data-testid="langfuse-tag" />
            </label>
            <label>{{ t('Since (ISO 8601, Optional)') }}
              <el-input v-model="langfuseForm.since" placeholder="2026-12-01T00:00:00Z" data-testid="langfuse-since" />
            </label>
          </div>
        </template>

        <div class="toolbar dialog-footer">
          <el-button :disabled="save.busy.value" @click="dialog = undefined">{{ t('Cancel') }}</el-button>
          <el-button
            native-type="submit"
            type="primary"
            :loading="save.busy.value"
            :disabled="
              dialog === 'create' ? !project || !name.trim()
                : dialog === 'import' ? !tag.trim() || (!file && !cases)
                : dialog === 'publishApproved' ? !publishForm.version_tag.trim() || !selectedCandidateIds.size
                : false
            "
          >{{ t(
            dialog === 'create' ? 'Create'
              : dialog === 'import' ? 'Import Version'
              : dialog === 'generate' ? 'Generate Candidates'
              : dialog === 'editCandidate' ? 'Save'
              : dialog === 'importLangfuse' ? 'Import from Langfuse'
              : 'Publish Approved Version'
          ) }}</el-button>
        </div>
      </form>
    </el-dialog>

    <FailureLogImportDialog
      v-if="selected"
      v-model="showFailureLogImport"
      :dataset-id="selected.id"
      :dataset-name="selected.name"
      @staged="onFailureLogsStaged"
    />
  </section>
</template>

<style scoped>
.file-picker { display: flex; align-items: end; gap: 10px; }
.file-picker label { flex: 1; }
.file-control {
  position: relative;
  display: flex;
  align-items: center;
  gap: 12px;
  min-height: var(--el-component-size);
  padding: 7px 12px;
  border: 1px solid var(--el-border-color);
  border-radius: var(--el-border-radius-base);
  color: var(--accent);
}
.file-control:hover, .file-control:focus-within { border-color: var(--accent); }
.file-control > span:first-of-type { flex: none; }
.file-control input { position: absolute; inset: 0; width: 100%; height: 100%; opacity: 0; cursor: pointer; }
.file-control .meta { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-weight: 400; }
.cand-toolbar { justify-content: space-between; margin-bottom: 12px; }
.cand-list { display: grid; gap: 12px; }
.cand-card { display: grid; gap: 10px; padding: 12px; border: 1px solid var(--border); border-radius: 10px; background: var(--surface); transition: border-color .16s var(--ease); }
.cand-card:hover { border-color: var(--el-color-primary-light-5); }
.cand-head { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; }
.oracle-box { display: grid; gap: 6px; padding: 8px 10px; border-radius: 8px; background: var(--subtle); border: 1px solid var(--border); }
.scope-box :deep(.el-radio-group) { display: grid; gap: 8px; align-items: start; }
.scope-box :deep(.el-radio) { height: auto; margin-right: 0; white-space: normal; align-items: flex-start; }
.scope-box :deep(.el-radio__input) { margin-top: 2px; }
.scope-box :deep(.el-radio__label) { white-space: normal; line-height: 1.45; }
.verifier-picker { display: grid; gap: 6px; padding-top: 8px; margin-top: 4px; border-top: 1px dashed var(--border); }
.span-row { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; font-size: 12.5px; }
.quote { color: var(--text); }
.two-col { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
@media (width <= 640px) {
  .two-col { grid-template-columns: minmax(0, 1fr); }
}
.mini-code { margin: 4px 0 0; padding: 8px; border-radius: 6px; background: var(--subtle); border: 1px solid var(--border); font-size: 11.5px; max-height: 150px; overflow: auto; scrollbar-width: thin; }
.advanced-gen-wrap { display: grid; gap: 6px; }
.advanced-gen-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
.empty-msg { padding: 18px 0; text-align: center; }
</style>
