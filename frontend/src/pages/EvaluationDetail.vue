<script setup lang="ts">
import { ElTable, ElTableColumn } from 'element-plus'
import { ArrowLeft, ArrowRightLeft, ListChecks } from 'lucide-vue-next'
import { computed, ref, watch } from 'vue'
import { useApi } from '../api'
import { useAction } from '../async'
import { caseStatuses, reviewStatuses, runPath, type CaseResult, type Dataset, type DatasetVersion, type EvalCaseRow, type EvalRun, type MetricStats, type Page, type TrialStats } from '../contracts'
import { caseCanBePromoted, datasetPath, evalRunPath, evaluationPath, metricSummary, useIdempotencyKey, useLatest } from '../evaluation'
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
const projectContext = useProjectContext()
const run = useLatest(() => path, (url, signal) => api.json<EvalRun>(url, { signal }))
watch(run.data, value => {
  if (value?.project_id) projectContext.setActive(value.project_id)
})
const filter = ref(''), page = ref(1), pageSize = 20
const cases = useLatest(() => [filter.value, page.value] as const, ([status, current], signal) => {
  const query = new URLSearchParams({ page: String(current), page_size: String(pageSize) })
  if (status) query.set('status', status)
  return api.json<Page<EvalCaseRow>>(path + '/cases?' + query, { signal })
}, { keepPrevious: true })
const review = useAction(), promotion = useAction(), idempotency = useIdempotencyKey()
const reviewed = ref<Record<string, CaseResult>>({})
const detail = ref<EvalCaseRow>(), selected = ref(new Set<string>())
const dialog = ref(false), dataset = ref(''), base = ref(''), tag = ref(''), promoted = ref('')
const rows = computed(() => (cases.data.value?.items ?? []).map(row => ({
  ...row, result: reviewed.value[row.result.id] ?? row.result,
})))
const datasets = useLatest(() => dialog.value ? run.data.value?.project_id : undefined,
  (project, signal) => project ? api.all<Dataset>('/datasets?' + new URLSearchParams({ project_id: project }), signal) : Promise.resolve([]))
const versions = useLatest(() => dialog.value ? dataset.value : '',
  (id, signal) => id ? api.all<DatasetVersion>(datasetPath(id) + '/versions', signal) : Promise.resolve([]))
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
function promote() {
  return promotion.run(async () => {
    if (!dataset.value || !base.value || !tag.value.trim() || !selected.value.size) return
    const body = {
      case_result_ids: [...selected.value].sort(), dataset_id: dataset.value,
      base_version_tag: base.value, version_tag: tag.value.trim(),
    }
    const result = await api.json<DatasetVersion>(path + '/promote-failures', {
      method: 'POST', body, idempotencyKey: idempotency.forBody(body),
    })
    idempotency.clear()
    promoted.value = result.version_tag
    selected.value.clear()
    dialog.value = false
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
    <section v-loading="run.busy.value" class="panel">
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
        <el-alert v-if="run.data.value.failure_reason" type="error" :closable="false" :title="run.data.value.failure_reason" />
        <EvalMetricsChart :metrics="run.data.value.metrics_json" />
        <div class="metrics-summary">
          <p class="meta">{{ metricSummary(run.data.value.metrics_json) }}</p>
          <p class="meta">{{ t('Cost (USD)') }} · {{
            run.data.value.cache_status === 'HIT' ? t('Cached · No new inference')
              : run.data.value.estimated_cost_usd != null ? '$' + number(run.data.value.estimated_cost_usd) : '—'
          }}</p>
          <p v-if="run.data.value.sut_artifact_sha256" class="meta" data-testid="sut-artifact-digest">
            {{ t('Executable Artifact Digest') }} · <code>{{ run.data.value.sut_artifact_sha256.slice(0, 16) }}</code>
          </p>
          <p v-if="run.data.value.raw_llm_metrics_json" class="meta" data-testid="raw-vs-hybrid">
            {{ t('Raw LLM vs Hybrid') }} · {{ run.data.value.raw_llm_metrics_json.raw_llm_pass_rate }} / {{ run.data.value.raw_llm_metrics_json.hybrid_pass_rate }}
          </p>
          <div v-if="run.data.value.citation_summary_json" class="badge-row" data-testid="citation-triplet-summary">
            <span class="meta">{{ t('Citation Verification Triplet') }}</span>
            <el-tag size="small" effect="plain">{{ t('Citation Existence') }}: {{ run.data.value.citation_summary_json.CitationExistenceRate }}</el-tag>
            <el-tag size="small" effect="plain">{{ t('Citation Integrity') }}: {{ run.data.value.citation_summary_json.CitationIntegrityRate }}</el-tag>
            <el-tag size="small" effect="plain" :type="run.data.value.citation_summary_json.all_passed ? 'success' : 'danger'">{{ t('Citation Support') }}: {{ run.data.value.citation_summary_json.CitationSupportRate }}</el-tag>
          </div>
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
        <el-select v-model="filter" clearable :placeholder="t('All statuses')" :aria-label="t('Status')" @change="page = 1">
          <el-option v-for="item in caseStatuses" :key="item" :label="t(item)" :value="item" />
        </el-select>
        <el-button type="primary" :disabled="!selected.size || !run.data.value" @click="promotion.error.value = undefined; dialog = true">{{ t('Promote Selected Failures to Regression Dataset') }} ({{ selected.size }})</el-button>
      </div></div>
      <Failure :error="cases.error.value || review.error.value" />
      <el-alert v-if="promoted" type="success" :title="t('Version Created') + ' · ' + promoted" @close="promoted = ''" />
      <el-table v-loading="cases.busy.value" :data="rows" row-key="case_key" size="small">
        <EvalCaseRowColumn width="50"><template #default="{ row }"><el-checkbox v-if="caseCanBePromoted(row.result.derived_status ?? row.result.status)" :model-value="selected.has(row.result.id)" :aria-label="t('Select Case') + ' ' + row.case_key" @change="toggle(row.result.id, $event === true)" /></template></EvalCaseRowColumn>
        <EvalCaseRowColumn :label="t('Case')" min-width="130"><template #default="{ row }">{{ row.case_key }} <el-tag v-if="row.is_critical ?? row.result.is_critical" type="danger" effect="plain">{{ t('Critical') }}</el-tag></template></EvalCaseRowColumn>
        <EvalCaseRowColumn :label="t('Status')" min-width="140"><template #default="{ row }">
          <Status :value="row.result.status" />
          <el-tag v-if="row.result.derived_status && row.result.derived_status !== row.result.status" size="small" type="warning" effect="plain" data-testid="derived-status-tag">
            {{ t('Derived Status') }}: {{ t(row.result.derived_status) }}
          </el-tag>
        </template></EvalCaseRowColumn>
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
    <el-drawer :model-value="!!detail" :title="detail?.case_key" size="min(580px, 94vw)" @close="detail = undefined">
      <div class="case-detail">
        <h3>{{ t('Metrics') }}</h3>
        <p v-if="!Object.keys(detail?.result.metric_scores_json ?? {}).length" class="meta">—</p>
        <dl v-else class="metric-list">
          <div v-for="(value, key) in detail?.result.metric_scores_json" :key="key">
            <dt>{{ key }}</dt><dd>{{ number(value) }}</dd>
          </div>
        </dl>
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
        <h3>{{ t('Failure Reason') }}</h3><p>{{ detail?.result.failure_reason ?? '—' }}</p>
        <h3>{{ t('Tool Calls') }}</h3><pre class="code-block">{{ detail?.result.actual_tools_json == null ? '—' : JSON.stringify(detail.result.actual_tools_json, null, 2) }}</pre>
      </div>
    </el-drawer>
    <el-dialog v-model="dialog" :title="t('Promote Selected Failures to Regression Dataset')" width="min(560px, 94vw)">
      <Failure :error="promotion.error.value || datasets.error.value || versions.error.value" />
      <form class="form-stack" @submit.prevent="promote">
        <label>{{ t('Regression Dataset') }}<el-select v-model="dataset" filterable :disabled="promotion.busy.value" @change="base = ''"><el-option v-for="item in datasets.data.value" :key="item.id" :value="item.id" :label="item.name" /></el-select></label>
        <label>{{ t('Base Version') }}<el-select v-model="base" :disabled="!dataset || promotion.busy.value"><el-option v-for="item in versions.data.value" :key="item.id" :value="item.version_tag" :label="item.version_tag" /></el-select></label>
        <label>{{ t('Version Tag') }}<el-input v-model="tag" maxlength="80" required :disabled="promotion.busy.value" /></label>
        <div class="toolbar dialog-footer">
          <el-button :disabled="promotion.busy.value" @click="dialog = false">{{ t('Cancel') }}</el-button>
          <el-button native-type="submit" type="primary" :loading="promotion.busy.value" :disabled="!dataset || !base || !tag.trim() || !selected.size">{{ t('Promote Failures') }}</el-button>
        </div>
      </form>
    </el-dialog>
  </section>
</template>

<style scoped>
.metrics-summary { margin-top: 14px; display: grid; gap: 6px; }
.case-detail > section, .case-detail > h3:not(:first-child) { margin-top: 18px; }
.case-detail h3, .trial-stats h3 { margin-bottom: 8px; }
.metric-list { margin: 0; }
.metric-list div { display: flex; justify-content: space-between; padding: 8px 0; border-bottom: 1px solid var(--border); gap: 8px; }
.metric-list dt { overflow-wrap: anywhere; }
.metric-list dd { margin: 0; font-variant-numeric: tabular-nums; }
</style>
