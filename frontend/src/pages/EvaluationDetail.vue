<script setup lang="ts">
import { ElTable, ElTableColumn } from 'element-plus'
import { ArrowLeft, ArrowRightLeft, ExternalLink, ListChecks } from 'lucide-vue-next'
import { computed, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { useApi } from '../api'
import { useAction } from '../async'
import { caseFilterStatuses, reviewStatuses, runPath, type CaseResult, type Dataset, type EngineCaseResult, type EvalCaseRow, type EvalRun, type MetricStats, type Page, type TrialStats } from '../contracts'
import { caseCanBePromoted, datasetPath, evalEngineChips, evalRunPath, evaluationPath, metricSummary, safeExternalUrl, useLatest } from '../evaluation'
import { formatFailureReason } from '../errorFormat'
import { number, t } from '../i18n'
import { projectSectionPath } from '../navigation'
import { useProjectContext } from '../projectContext'
import EvalMetricsChart from '../components/EvalMetricsChart.vue'
import Failure from '../components/Failure.vue'
import Pager from '../components/Pager.vue'
import Status from '../components/Status.vue'

const EvalCaseRowColumn = ElTableColumn<EvalCaseRow>
const TrialStatsColumn = ElTableColumn<MetricStats & { metric: string }>

const props = defineProps<{ id: string }>()
const api = useApi(), path = evalRunPath(props.id)
const route = useRoute()
const projectContext = useProjectContext()
const run = useLatest(() => path, (url, signal) => api.json<EvalRun>(url, { signal }))
watch(run.data, value => {
  if (value?.project_id) projectContext.setActive(value.project_id)
})
const filter = ref(''), reviewFilter = ref(''), page = ref(1), pageSize = 20
const cases = useLatest(() => [filter.value, reviewFilter.value, page.value] as const, ([status, reviewStatus, current], signal) => {
  const query = new URLSearchParams({ page: String(current), page_size: String(pageSize) })
  if (status) query.set('status', status)
  if (reviewStatus) query.set('review_status', reviewStatus)
  return api.json<Page<EvalCaseRow>>(path + '/cases?' + query, { signal })
}, { keepPrevious: true })
const review = useAction(), staging = useAction()
const reviewed = ref<Record<string, CaseResult>>({})
const detail = ref<EvalCaseRow>(), selected = ref(new Set<string>())
const stageDialog = ref(false), dataset = ref(''), stagedNotice = ref('')
const rows = computed(() => (cases.data.value?.items ?? []).map(row => ({
  ...row, result: reviewed.value[row.result.id] ?? row.result,
})))
const activeDetail = computed(() => {
  if (!detail.value) return undefined
  return {
    ...detail.value,
    result: reviewed.value[detail.value.result.id] ?? detail.value.result,
  }
})
const autoOpenedCaseKey = ref('')
watch(rows, list => {
  const targetKey = typeof route?.query?.case_key === 'string' ? route.query.case_key : ''
  if (!targetKey || autoOpenedCaseKey.value === targetKey) return
  const matched = list.find(item => item.case_key === targetKey)
  if (matched) {
    detail.value = matched
    autoOpenedCaseKey.value = targetKey
  }
})
const trustTagType = (level?: EvalRun['trust_level']) =>
  level === 'ATTESTED' ? 'success' : level === 'OBSERVED' ? 'primary' : level === 'SELF_REPORTED' ? 'warning' : 'info'
const integrityTagType = (status?: EvalRun['integrity_status']) =>
  status === 'VERIFIED' ? 'success' : status === 'FAILED' ? 'danger' : 'info'
function formatPayload(value: unknown): string {
  if (value === undefined || value === null) return '—'
  if (typeof value === 'string') return value
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}
const runEngineChips = computed(() => evalEngineChips(run.data.value))
const detailTraceUrl = computed(() => safeExternalUrl(detail.value?.result.external_trace_url))
const datasets = useLatest(() => stageDialog.value ? run.data.value?.project_id : undefined,
  (project, signal) => project ? api.all<Dataset>('/datasets?' + new URLSearchParams({ project_id: project }), signal) : Promise.resolve([]))
const statColumns = [
  ['mean', 'Mean'], ['min', 'Min'], ['max', 'Max'], ['stddev', 'Stddev'], ['count', 'Trials'],
] as const

function statRows(stats?: TrialStats | null) {
  return Object.entries(stats?.metrics ?? {}).map(([metric, values]) => ({ metric, ...values }))
}

const trialStats = computed(() => statRows(run.data.value?.trial_stats_json))
const caseStats = computed(() => statRows(detail.value?.result.trial_stats_json))
const caseTrials = computed(() => {
  const trials = detail.value?.result.evidence_json?.aof_trials
  if (!Array.isArray(trials)) return []
  return trials.filter(trial => trial && Number.isInteger(trial.trial_index) && typeof trial.status === 'string') as {
    trial_index: number; status: string; metric_scores_json?: CaseResult['metric_scores_json']; failure_reason?: string | null
  }[]
})

function caseEngineResults(result?: CaseResult): [string, EngineCaseResult][] {
  const direct = result?.engine_results_json
  if (direct && typeof direct === 'object' && !Array.isArray(direct)) {
    return Object.entries(direct)
  }
  const fallback = result?.evidence_json?.engine_results ?? result?.evidence_json?.engines
  if (fallback && typeof fallback === 'object' && !Array.isArray(fallback)) {
    return Object.entries(fallback as Record<string, EngineCaseResult>)
  }
  return []
}

function statValue(stats: MetricStats, key: typeof statColumns[number][0]) {
  return number(stats[key] ?? null)
}

function reviewCase(result: CaseResult, status: CaseResult['review_status']) {
  return review.run(async () => {
    reviewed.value[result.id] = { ...result, ...await api.json<CaseResult>(path + '/cases/' + encodeURIComponent(result.case_id),
      { method: 'PATCH', body: { review_status: status } }) }
  })
}
function toggle(id: string, checked: boolean) {
  if (checked) selected.value.add(id)
  else selected.value.delete(id)
}
function knowledgeEvalMeta(result?: CaseResult) {
  const raw = result?.evidence_json?.aof_knowledge_evaluation
  return raw && typeof raw === 'object' && !Array.isArray(raw)
    ? raw as {
        limitation_badges?: string[]
        t1_vs_t4_divergence?: boolean
        reference_authority_tier?: string | null
        runtime_authority_tier?: string | null
        authoritative_verification_status?: string
      }
    : undefined
}

function structuredAssertionMeta(result?: CaseResult) {
  const raw = result?.evidence_json?.aof_assertions_result
  return raw && typeof raw === 'object' && !Array.isArray(raw)
    ? raw as {
        passed?: boolean
        total_predicates?: number
        passed_predicates?: number
        failed_predicates?: { index: number; op: string; path: (string | number)[]; reason: string }[]
        factual_claim?: boolean
      }
    : undefined
}

function verificationStagesMeta(result?: CaseResult) {
  const raw = result?.evidence_json?.aof_verification_stages
  return raw && typeof raw === 'object' && !Array.isArray(raw)
    ? raw as {
        evaluation_mode?: string
        semantic_verifier?: string
        coverage_scope?: string | null
        deterministic?: string
        semantic?: string
        final_case_status?: string
      }
    : undefined
}

function derivedReasons(result?: CaseResult): string[] {
  const raw = result?.evidence_json?.aof_derived_reasons
  return Array.isArray(raw) ? raw.filter((item): item is string => typeof item === 'string') : []
}

interface BinaryRubricVerdict {
  id: string
  statement: string
  evidence_anchor?: string | null
  passed: boolean
  score?: number
  weight?: number
  required?: boolean
  reason?: string | null
}

function rubricResultsMeta(result?: CaseResult): BinaryRubricVerdict[] {
  const raw = result?.evidence_json?.rubric_results
  if (!Array.isArray(raw)) return []
  return raw.filter((item): item is BinaryRubricVerdict => {
    if (!item || typeof item !== 'object' || Array.isArray(item)) return false
    const row = item as Record<string, unknown>
    return typeof row.id === 'string' && typeof row.statement === 'string' && typeof row.passed === 'boolean'
  })
}

interface MultiTurnEntry {
  turn_index: number
  user_input?: string | null
  assistant_output?: string | null
  latency_ms?: string | number | null
  prompt_tokens?: number | null
  completion_tokens?: number | null
  cost_usd?: string | number | null
  tool_count?: number
  error?: string | null
}

function multiturnMeta(result?: CaseResult) {
  const raw = result?.evidence_json?.multiturn
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return undefined
  const obj = raw as { session_id?: string | null; turn_count?: number; turns?: unknown[] }
  if (!Array.isArray(obj.turns)) return undefined
  const validTurns = obj.turns.filter((turn): turn is MultiTurnEntry => {
    if (!turn || typeof turn !== 'object' || Array.isArray(turn)) return false
    return typeof (turn as Record<string, unknown>).turn_index === 'number'
  })
  if (!validTurns.length) return undefined
  return {
    session_id: typeof obj.session_id === 'string' ? obj.session_id : null,
    turn_count: typeof obj.turn_count === 'number' ? obj.turn_count : validTurns.length,
    turns: validTurns,
  }
}

function trajectoryMeta(result?: CaseResult) {
  const raw = result?.evidence_json?.trajectory
  return raw && typeof raw === 'object' && !Array.isArray(raw)
    ? raw as {
        total_steps?: number
        max_steps?: number
        identical_retries?: number
        error_calls?: number
        recovered_errors?: number
        unrecovered_errors?: number
      }
    : undefined
}

function stageAsCandidates() {
  return staging.run(async () => {
    if (!dataset.value || !selected.value.size) return
    const res = await api.json<{ candidates: unknown[]; rejected: { case_key: string; reason: string }[] }>(
      datasetPath(dataset.value) + '/candidates/stage-from-failure',
      {
        method: 'POST',
        body: {
          eval_run_id: props.id,
          case_result_ids: [...selected.value].sort(),
        },
      },
    )
    const rejText = res.rejected?.length ? ` · ${t('Rejected')}: ${res.rejected.length}` : ''
    stagedNotice.value = `${t('Candidates Staged')} · ${res.candidates.length}${rejText}`
    selected.value.clear()
    stageDialog.value = false
  })
}
</script>

<template>
  <section class="page">
    <div class="page-head">
      <div class="page-head-start">
        <RouterLink :to="run.data.value ? projectSectionPath(run.data.value.project_id, 'evaluations') : '/evaluations'" class="nav-btn nav-btn--back">
          <ArrowLeft :size="15" /><span>{{ t('Evaluations') }}</span>
        </RouterLink>
        <h1>{{ t('Evaluation Detail') }}</h1>
      </div>
      <div class="toolbar">
        <RouterLink v-if="run.data.value?.status === 'COMPLETED'" class="nav-btn nav-btn--subtle"
          :to="{ path: projectSectionPath(run.data.value.project_id, 'comparison'), query: { target_run_id: id } }">
          <ArrowRightLeft :size="15" />{{ t('Version Comparison') }}
        </RouterLink>
        <RouterLink v-if="run.data.value" :to="runPath(run.data.value.pipeline_run_id)" class="nav-btn nav-btn--subtle">
          <ListChecks :size="15" />{{ t('Pipeline Run') }}
        </RouterLink>
      </div>
    </div>
    <Failure :error="run.error.value" />
    <section v-loading="run.busy.value && !run.data.value" class="panel">
      <div class="section-head">
        <h2>{{ t('Aggregate Metrics') }}</h2>
        <div v-if="run.data.value" class="badge-row">
          <Status :value="run.data.value.status" />
          <el-tag v-if="(run.data.value.total_trials ?? 1) > 1" size="small" effect="plain">{{ run.data.value.total_trials }} {{ t('trials') }}</el-tag>
          <el-tag v-if="run.data.value.cache_status === 'HIT'" size="small" effect="plain" type="info">
            <RouterLink v-if="run.data.value.cache_source_eval_run_id" :to="evaluationPath(run.data.value.cache_source_eval_run_id)">
              {{ t('Cached') }} · {{ t('Source Eval Run') }}
            </RouterLink>
            <template v-else>{{ t('Cached') }}</template>
          </el-tag>
        </div>
      </div>
      <template v-if="run.data.value">
        <div
          v-if="run.data.value.trust_level || run.data.value.integrity_status || run.data.value.origin"
          class="badge-row engine-chips"
          data-testid="eval-provenance-badges"
        >
          <el-tag v-if="run.data.value.trust_level" size="small" :type="trustTagType(run.data.value.trust_level)" effect="plain">
            {{ t('Trust Level') }}: {{ t(run.data.value.trust_level) }}
          </el-tag>
          <el-tag v-if="run.data.value.integrity_status" size="small" :type="integrityTagType(run.data.value.integrity_status)" effect="plain">
            {{ t('Integrity') }}: {{ t(run.data.value.integrity_status) }}
          </el-tag>
          <el-tag v-if="run.data.value.origin" size="small" type="info" effect="plain">
            {{ t('Origin') }}: {{ t(run.data.value.origin) }}
          </el-tag>
        </div>
        <el-alert
          v-if="run.data.value.origin === 'LOCAL_SDK'"
          type="warning"
          show-icon
          :closable="false"
          class="section-gap"
          data-testid="local-sdk-detail-banner"
          :title="t('Local SDK Self-Reported Run: fast inner-loop evidence only. Cannot be pinned as a protected Baseline or authorize Releases; run an isolated CI Pipeline Run to promote.')"
        />
        <div v-if="runEngineChips.length" class="badge-row engine-chips" data-testid="eval-engine-chips">
          <span class="meta">{{ t('Evaluation Engines') }}</span>
          <el-tag
            v-for="chip in runEngineChips"
            :key="chip.provider + '@' + (chip.version ?? '')"
            size="small"
            effect="plain"
            :type="chip.status === 'ERROR' ? 'danger' : chip.status === 'SKIPPED' ? 'info' : 'primary'"
          >
            {{ chip.label }}<template v-if="chip.versionSource === 'user_override'"> · {{ t('override') }}</template>
          </el-tag>
        </div>
        <el-alert
          v-if="run.data.value.failure_reason"
          type="error"
          :closable="false"
          :title="formatFailureReason(run.data.value.failure_reason)?.title ?? run.data.value.failure_reason"
        />
        <EvalMetricsChart :metrics="run.data.value.metrics_json" />
        <div class="metrics-summary">
          <p class="meta">{{ metricSummary(run.data.value.metrics_json) }}</p>
          <p class="meta" data-testid="run-resource-summary">{{ t('Cost (USD)') }} · {{
            run.data.value.cache_status === 'HIT' ? t('Cached · No new inference')
              : run.data.value.estimated_cost_usd != null ? '$' + number(run.data.value.estimated_cost_usd) : '—'
          }}<template v-if="run.data.value.p95_latency_ms != null"> · P95 {{ number(run.data.value.p95_latency_ms) }} ms</template><template v-if="run.data.value.prompt_tokens != null || run.data.value.completion_tokens != null"> · {{ t('Tokens') }} {{ run.data.value.prompt_tokens ?? '—' }} / {{ run.data.value.completion_tokens ?? '—' }}</template></p>
          <p v-if="run.data.value.sut_artifact_sha256" class="meta" data-testid="sut-artifact-digest">
            {{ t('Executable Artifact Digest') }} · <code>{{ run.data.value.sut_artifact_sha256.slice(0, 16) }}</code>
          </p>
        </div>
        <section v-if="trialStats.length" class="section-gap trial-stats">
          <h3>{{ t('Trial Statistics') }}</h3>
          <el-table :data="trialStats" size="small">
            <TrialStatsColumn :label="t('Metric')" prop="metric" min-width="150" />
            <TrialStatsColumn v-for="[key, label] in statColumns" :key="key" :label="t(label)" min-width="85">
              <template #default="{ row }">{{ statValue(row, key) }}</template>
            </TrialStatsColumn>
          </el-table>
        </section>
      </template>
    </section>
    <section class="panel">
      <div class="section-head"><h2>{{ t('Case Results') }}</h2><div class="toolbar">
        <el-select v-model="filter" clearable data-testid="case-status-filter" :placeholder="t('All statuses')" :aria-label="t('Status')" @change="page = 1">
          <el-option v-for="item in caseFilterStatuses" :key="item" :label="t(item)" :value="item" />
        </el-select>
        <el-select v-model="reviewFilter" clearable data-testid="case-review-status-filter" :placeholder="t('All review statuses')" :aria-label="t('Review Status')" @change="page = 1">
          <el-option v-for="item in reviewStatuses" :key="item" :label="t(item)" :value="item" />
        </el-select>
        <el-button type="primary" :disabled="!selected.size || !run.data.value" data-testid="stage-failures-btn" @click="staging.error.value = undefined; stageDialog = true">{{ t('Stage as Regression Candidate') }} ({{ selected.size }})</el-button>
      </div></div>
      <Failure :error="cases.error.value || review.error.value" />
      <el-alert v-if="stagedNotice" type="success" :title="stagedNotice" @close="stagedNotice = ''">
        <RouterLink
          :to="run.data.value?.project_id ? { path: '/datasets', query: { project_id: run.data.value.project_id } } : '/datasets'"
          class="nav-btn nav-btn--subtle nav-btn--sm"
          data-testid="staged-notice-datasets-link"
        >{{ t('Review in Datasets') }}</RouterLink>
      </el-alert>
      <el-table v-loading="cases.busy.value && !cases.data.value" :data="rows" row-key="case_key" size="small">
        <EvalCaseRowColumn width="50"><template #default="{ row }"><el-checkbox v-if="caseCanBePromoted(row.result.derived_status ?? row.result.status)" :model-value="selected.has(row.result.id)" :aria-label="t('Select Case') + ' ' + row.case_key" @change="toggle(row.result.id, $event === true)" /></template></EvalCaseRowColumn>
        <EvalCaseRowColumn :label="t('Case')" min-width="170"><template #default="{ row }"><div class="badge-row"><span>{{ row.case_key }}</span>
          <el-tag v-if="row.is_critical ?? row.result.is_critical" type="danger" effect="plain">{{ t('Critical') }}</el-tag>
          <el-tag v-if="row.evaluation_mode" size="small" :type="row.evaluation_mode === 'DETERMINISTIC_COMPONENT' ? 'info' : 'primary'" effect="plain" :data-testid="'case-eval-mode-' + row.case_key">
            {{ t(row.evaluation_mode) }}
          </el-tag>
        </div></template></EvalCaseRowColumn>
        <EvalCaseRowColumn :label="t('Status')" min-width="190"><template #default="{ row }"><div class="badge-row">
          <Status :value="row.result.status" />
          <el-tag v-if="row.result.derived_status && row.result.derived_status !== row.result.status" size="small" type="warning" effect="plain" data-testid="derived-status-tag">
            {{ t('Derived Status') }}: {{ t(row.result.derived_status) }}
          </el-tag>
          <el-tag
            v-for="badge in knowledgeEvalMeta(row.result)?.limitation_badges ?? []"
            :key="badge"
            size="small"
            :type="badge === 'T1_VS_T4_DIVERGENCE' ? 'danger' : 'warning'"
            effect="plain"
            :data-testid="badge === 'T1_VS_T4_DIVERGENCE' ? 't1-t4-divergence-badge' : 'knowledge-eval-badge'"
          >{{ t(badge) }}</el-tag>
        </div></template></EvalCaseRowColumn>
        <EvalCaseRowColumn :label="t('Metrics')" min-width="195" show-overflow-tooltip><template #default="{ row }">{{ metricSummary(row.result.metric_scores_json) }}</template></EvalCaseRowColumn>
        <EvalCaseRowColumn :label="t('Human Review')" min-width="150"><template #default="{ row }">
          <el-select :model-value="row.result.review_status" :aria-label="t('Human Review') + ' ' + row.case_key" :disabled="review.busy.value" @change="reviewCase(row.result, $event)">
            <el-option v-for="item in reviewStatuses" :key="item" :label="t(item)" :value="item" />
          </el-select>
        </template></EvalCaseRowColumn>
        <EvalCaseRowColumn :label="t('Action')" min-width="110"><template #default="{ row }"><el-button size="small" type="primary" plain @click="detail = row">{{ t('Details') }}</el-button></template></EvalCaseRowColumn>
      </el-table>
      <Pager v-if="cases.data.value" :page="page" :size="pageSize" :total="cases.data.value.total" @change="page = $event" />
    </section>
    <el-drawer :model-value="!!activeDetail" :title="activeDetail?.case_key" size="min(620px, 94vw)" @close="detail = undefined">
      <div v-if="activeDetail" class="case-detail">
        <div class="toolbar trace-bar">
          <el-select
            :model-value="activeDetail.result.review_status"
            size="small"
            data-testid="drawer-review-status-select"
            :aria-label="t('Human Review') + ' ' + activeDetail.case_key"
            :disabled="review.busy.value"
            @change="reviewCase(activeDetail.result, $event)"
          >
            <el-option v-for="item in reviewStatuses" :key="item" :label="t(item)" :value="item" />
          </el-select>
          <a v-if="detailTraceUrl" :href="detailTraceUrl" target="_blank" rel="noopener noreferrer" class="nav-btn nav-btn--subtle nav-btn--sm" data-testid="open-trace-link">
            <ExternalLink :size="14" />{{ t('Open Trace') }}
          </a>
        </div>
        <section v-if="activeDetail.input !== undefined || activeDetail.expected_output !== undefined || activeDetail.actual_output !== undefined" data-testid="case-io-section">
          <el-alert v-if="activeDetail.output_truncated" type="info" :closable="false" :title="t('Output truncated for display.')" />
          <template v-if="activeDetail.input !== undefined">
            <h3>{{ t('Case Input') }}</h3>
            <pre class="code-block io-block" data-testid="case-input-block">{{ formatPayload(activeDetail.input) }}</pre>
          </template>
          <template v-if="activeDetail.expected_output !== undefined">
            <h3>{{ t('Expected Output') }}</h3>
            <pre class="code-block io-block" data-testid="case-expected-output-block">{{ formatPayload(activeDetail.expected_output) }}</pre>
          </template>
          <template v-if="activeDetail.actual_output !== undefined">
            <h3>{{ t('Actual Output') }}</h3>
            <pre class="code-block io-block" data-testid="case-actual-output-block">{{ formatPayload(activeDetail.actual_output) }}</pre>
          </template>
        </section>
        <h3>{{ t('Metrics') }}</h3>
        <p v-if="!Object.keys(detail?.result.metric_scores_json ?? {}).length" class="meta">—</p>
        <dl v-else class="metric-list">
          <div v-for="(value, key) in detail?.result.metric_scores_json" :key="key">
            <dt>{{ key }}</dt><dd>{{ number(value) }}</dd>
          </div>
        </dl>
        <section v-if="caseEngineResults(detail?.result).length" data-testid="engine-results-breakdown">
          <h3>{{ t('Per-Engine Breakdown') }}</h3>
          <dl class="metric-list">
            <div v-for="[provider, engineResult] in caseEngineResults(detail?.result)" :key="provider" class="engine-breakdown-row">
              <dt><strong>{{ provider }}</strong> <Status :value="engineResult.status" /></dt>
              <dd>
                <span>{{ metricSummary(engineResult.metrics ?? null) }}</span>
                <p v-if="engineResult.failure_reason" class="meta">{{ engineResult.failure_reason }}</p>
                <ul v-if="engineResult.findings?.length" class="findings-list">
                  <li v-for="(finding, idx) in engineResult.findings" :key="idx" class="meta">{{ JSON.stringify(finding) }}</li>
                </ul>
              </dd>
            </div>
          </dl>
        </section>
        <section v-if="detail?.result.trial_stats_json">
          <h3>{{ t('Trial Statistics') }} · {{ detail.result.trial_stats_json.total_trials }} {{ t('trials') }}</h3>
          <el-table v-if="caseStats.length" :data="caseStats" size="small">
            <TrialStatsColumn :label="t('Metric')" prop="metric" min-width="135" />
            <TrialStatsColumn v-for="[key, label] in statColumns" :key="key" :label="t(label)" min-width="70">
              <template #default="{ row }">{{ statValue(row, key) }}</template>
            </TrialStatsColumn>
          </el-table>
        </section>
        <section v-if="caseTrials.length">
          <h3>{{ t('Trial Evidence') }}</h3>
          <dl class="metric-list">
            <div v-for="trial in caseTrials" :key="trial.trial_index">
              <dt>{{ t('Trial') }} {{ trial.trial_index }} <Status :value="trial.status" /></dt>
              <dd>{{ metricSummary(trial.metric_scores_json ?? null) }}
                <p v-if="trial.failure_reason" class="meta">{{ trial.failure_reason }}</p>
              </dd>
            </div>
          </dl>
        </section>
        <section v-if="verificationStagesMeta(detail?.result) || derivedReasons(detail?.result).length" data-testid="verification-stages-section">
          <h3>{{ t('Verification Stages') }}</h3>
          <dl v-if="verificationStagesMeta(detail?.result)" class="metric-list">
            <div>
              <dt>{{ t('Verification Scope') }}</dt>
              <dd>{{ t(verificationStagesMeta(detail?.result)?.evaluation_mode ?? '—') }}</dd>
            </div>
            <div v-if="verificationStagesMeta(detail?.result)?.coverage_scope">
              <dt>{{ t('Coverage Scope') }}</dt>
              <dd>{{ t(verificationStagesMeta(detail?.result)?.coverage_scope ?? '—') }}</dd>
            </div>
            <div>
              <dt>{{ t('Deterministic Check') }}</dt>
              <dd>{{ t(verificationStagesMeta(detail?.result)?.deterministic ?? '—') }}</dd>
            </div>
            <div>
              <dt>{{ t('Semantic Verification') }}</dt>
              <dd>{{ t(verificationStagesMeta(detail?.result)?.semantic ?? '—') }}</dd>
            </div>
            <div>
              <dt>{{ t('Final Case Status') }}</dt>
              <dd>{{ t(verificationStagesMeta(detail?.result)?.final_case_status ?? detail?.result.derived_status ?? detail?.result.status ?? '—') }}</dd>
            </div>
          </dl>
          <p v-if="typeof detail?.case_verification_spec_json?.rule_statement === 'string'" class="meta">
            <strong>Rule:</strong> {{ detail.case_verification_spec_json.rule_statement }}
          </p>
          <div v-if="derivedReasons(detail?.result).length" class="badge-row" data-testid="derived-reasons-row">
            <span class="meta">{{ t('Derived Reasons') }}:</span>
            <el-tag v-for="reason in derivedReasons(detail?.result)" :key="reason" size="small" type="warning" effect="plain">
              {{ t(reason) }}
            </el-tag>
          </div>
        </section>
        <section v-if="knowledgeEvalMeta(detail?.result)">
          <h3>{{ t('Knowledge Evaluation') }}</h3>
          <div class="badge-row">
            <el-tag v-if="knowledgeEvalMeta(detail?.result)?.reference_authority_tier" size="small" type="success" effect="plain">
              Ref: {{ knowledgeEvalMeta(detail?.result)?.reference_authority_tier }}
            </el-tag>
            <el-tag v-if="knowledgeEvalMeta(detail?.result)?.runtime_authority_tier" size="small" type="info" effect="plain">
              Runtime: {{ knowledgeEvalMeta(detail?.result)?.runtime_authority_tier }}
            </el-tag>
            <el-tag
              v-for="badge in knowledgeEvalMeta(detail?.result)?.limitation_badges ?? []"
              :key="badge"
              size="small"
              :type="badge === 'T1_VS_T4_DIVERGENCE' ? 'danger' : 'warning'"
            >
              {{ t(badge) }}
            </el-tag>
          </div>
        </section>
        <section v-if="rubricResultsMeta(detail?.result).length" data-testid="binary-rubric-breakdown">
          <h3>{{ t('Binary Rubric Checklist') }}</h3>
          <dl class="metric-list">
            <div v-for="item in rubricResultsMeta(detail?.result)" :key="item.id" class="engine-breakdown-row">
              <dt>
                <strong>{{ item.id }}</strong>
                <el-tag size="small" :type="item.passed === true ? 'success' : 'danger'" effect="plain">
                  {{ item.passed === true ? t('PASS') : t('FAIL') }}
                </el-tag>
                <el-tag v-if="item.required === true" size="small" type="warning" effect="plain">
                  {{ t('Required') }}
                </el-tag>
              </dt>
              <dd class="rubric-detail-cell">
                <span>{{ item.statement }}</span>
                <p v-if="item.evidence_anchor" class="meta">{{ t('Evidence Anchor') }}: {{ item.evidence_anchor }}</p>
                <p v-if="item.reason" class="meta">{{ item.reason }}</p>
              </dd>
            </div>
          </dl>
        </section>
        <section v-if="trajectoryMeta(detail?.result)" data-testid="trajectory-summary-section">
          <h3>{{ t('Agent Trajectory') }}</h3>
          <dl class="metric-list">
            <div>
              <dt>{{ t('Steps / Budget') }}</dt>
              <dd>{{ trajectoryMeta(detail?.result)?.total_steps ?? 0 }} / {{ trajectoryMeta(detail?.result)?.max_steps ?? '—' }}</dd>
            </div>
            <div>
              <dt>{{ t('Identical Retries') }}</dt>
              <dd>{{ trajectoryMeta(detail?.result)?.identical_retries ?? 0 }}</dd>
            </div>
            <div>
              <dt>{{ t('Recovered Tool Errors') }}</dt>
              <dd>{{ trajectoryMeta(detail?.result)?.recovered_errors ?? 0 }} / {{ trajectoryMeta(detail?.result)?.error_calls ?? 0 }}</dd>
            </div>
          </dl>
        </section>
        <section v-if="multiturnMeta(detail?.result)" data-testid="multiturn-transcript-section">
          <h3>{{ t('Multi-Turn Transcript') }} ({{ multiturnMeta(detail?.result)?.turn_count ?? 0 }})</h3>
          <dl class="metric-list">
            <div v-for="turn in multiturnMeta(detail?.result)?.turns ?? []" :key="turn.turn_index" class="engine-breakdown-row">
              <dt><strong>{{ t('Turn') }} {{ turn.turn_index }}</strong></dt>
              <dd class="rubric-detail-cell">
                <p class="meta"><strong>{{ t('User') }}:</strong> {{ turn.user_input ?? '—' }}</p>
                <p class="meta"><strong>{{ t('Assistant') }}:</strong> {{ turn.assistant_output ?? '—' }}</p>
                <p v-if="turn.error" class="meta"><strong>{{ t('Error') }}:</strong> {{ turn.error }}</p>
              </dd>
            </div>
          </dl>
        </section>
        <section v-if="structuredAssertionMeta(detail?.result)">
          <h3>{{ t('Structured Assertions') }}</h3>
          <pre class="code-block">{{ JSON.stringify(structuredAssertionMeta(detail?.result), null, 2) }}</pre>
        </section>
        <h3>{{ t('Failure Reason') }}</h3><p>{{ detail?.result.failure_reason ?? '—' }}</p>
        <h3>{{ t('Tool Calls') }}</h3><pre class="code-block">{{ detail?.result.actual_tools_json == null ? '—' : JSON.stringify(detail.result.actual_tools_json, null, 2) }}</pre>
      </div>
    </el-drawer>
    <el-dialog v-model="stageDialog" :title="t('Stage as Regression Candidate')" width="min(520px, 94vw)">
      <Failure :error="staging.error.value || datasets.error.value" />
      <form class="form-stack" @submit.prevent="stageAsCandidates">
        <label>{{ t('Regression Dataset') }}<el-select v-model="dataset" filterable :disabled="staging.busy.value"><el-option v-for="item in datasets.data.value" :key="item.id" :value="item.id" :label="item.name" /></el-select></label>
        <div class="toolbar dialog-footer">
          <el-button :disabled="staging.busy.value" @click="stageDialog = false">{{ t('Cancel') }}</el-button>
          <el-button native-type="submit" type="primary" :loading="staging.busy.value" :disabled="!dataset || !selected.size">{{ t('Stage as Regression Candidate') }}</el-button>
        </div>
      </form>
    </el-dialog>
  </section>
</template>

<style scoped>
.engine-chips { margin-bottom: 12px; }
.metrics-summary { margin-top: 14px; display: grid; gap: 6px; }
.trace-bar { margin-bottom: 12px; }
.io-block { max-height: 220px; overflow: auto; white-space: pre-wrap; word-break: break-word; }
.case-detail > section, .case-detail > h3:not(:first-child) { margin-top: 18px; }
.case-detail h3, .trial-stats h3 { margin-bottom: 8px; }
.metric-list { margin: 0; }
.metric-list div { display: flex; justify-content: space-between; padding: 8px 0; border-bottom: 1px solid var(--border); gap: 8px; }
.metric-list dt { overflow-wrap: break-word; }
.metric-list dd { margin: 0; font-variant-numeric: tabular-nums; text-align: right; }
.engine-breakdown-row { align-items: start; }
.rubric-detail-cell { text-align: left !important; max-width: 68%; }
.findings-list { margin: 6px 0 0; padding-inline-start: 16px; text-align: left; }
</style>
