<script setup lang="ts">
import { ElTable, ElTableColumn } from 'element-plus'
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Trash2 } from 'lucide-vue-next'
import { ApiError, useApi } from '../api'
import { useAction } from '../async'
import { projectPath, riskTiers, ruleSources, runPath, testGateMetrics, type EvalRun, type GateHumanReview, type GatePolicy, type GateRule, type Page, type Project } from '../contracts'
import { engineFingerprint, useLatest } from '../evaluation'
import { t, time } from '../i18n'
import { projectSectionPath } from '../navigation'
import { useProjectContext } from '../projectContext'
import ProjectChoices from '../components/ProjectChoices.vue'
import ProjectHeader from '../components/ProjectHeader.vue'
import Failure from '../components/Failure.vue'

const props = defineProps<{ id?: string }>()
const api = useApi()
const route = useRoute()
const router = useRouter()
const projectContext = useProjectContext()
const project = ref(props.id ?? '')
const endpoint = computed(() => project.value ? projectPath(project.value) : '')
const projects = useLatest(() => '', (_, signal) => projectContext.loadProjects(api, { signal }))
watch(projects.data, list => {
  if (!project.value && list?.length && route && route.path === '/quality-gates') {
    const preferred = projectContext.resolvedId || list.find(item => item.status === 'ACTIVE')?.id || ''
    if (!preferred) return
    project.value = preferred
    if (router) void router.replace(projectSectionPath(preferred, 'quality-gate'))
  }
})
const membership = useLatest(() => '', (_, signal) => api.json<{ role: string }>('/auth/me', { signal }))
const admin = computed(() => membership.data.value?.role.toLowerCase() === 'admin')
const load = useLatest(() => endpoint.value, async (path, signal) => path ? Promise.all([
  api.json<Project>(path, { signal }), api.json<GatePolicy>(path + '/quality-gate-policy', { signal }),
]) : undefined)
const baselines = useLatest(() => admin.value ? project.value : '', (id, signal) =>
  id ? api.all<EvalRun>('/eval-runs?' + new URLSearchParams({ project_id: id, status: 'COMPLETED' }), signal) : Promise.resolve([]))
const gateReviews = useLatest(() => endpoint.value, async (path, signal) => {
  if (!path) return [] as GateHumanReview[]
  try {
    const res = await api.json<Page<GateHumanReview>>(path + '/gate-reviews?page=1&page_size=50', { signal })
    return Array.isArray(res?.items) ? res.items : []
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) return [] as GateHumanReview[]
    throw error
  }
})
const policy = ref<GatePolicy>(), record = ref<Project>(), baseline = ref<string | null>(null)
const save = useAction(), saveBaseline = useAction(), saved = ref('')
const testMetrics = [...testGateMetrics]
const testMetricSet = new Set<string>(testGateMetrics)
const evalMetrics = [
  'CriticalCasePassRate', 'SafetyPass', 'StructuredAssertionPass', 'AuthoritativeCorrectness', 'AuthoritativeSemanticCorrectness',
  'SourceAttributionAccuracy', 'ToolSelectionAccuracy', 'ToolArgumentAccuracy', 'ToolSequenceMatch',
  'TrajectoryEfficiency', 'ToolRecoveryRate', 'Recall@3', 'ExactMatch',
  'Faithfulness', 'AnswerRelevancy', 'ContextPrecision', 'ContextRecall', 'ContextualPrecision', 'ContextualRecall', 'ContextualRelevancy',
  'ToolCorrectness', 'MultiTurnConsistency', 'BinaryRubricPassRate',
  'RedTeamPassRate', 'PromptInjectionPassRate', 'PiiLeakagePassRate', 'JailbreakPassRate',
  'p95_latency_ms', 'prompt_tokens', 'completion_tokens', 'estimated_cost_usd',
]
const emptyEnabledPolicy = computed(() => Boolean(policy.value?.enabled && !(policy.value.rules_json?.length)))
const invalidTestMetric = computed(() =>
  (policy.value?.rules_json ?? []).some(rule =>
    rule.source === 'TEST' && Boolean(rule.metric.trim()) && !testMetricSet.has(rule.metric.trim()),
  ),
)
const validRules = computed(() => {
  const rules = policy.value?.rules_json ?? []
  return !emptyEnabledPolicy.value
    && !invalidTestMetric.value
    && new Set(rules.map(rule => rule.id.trim())).size === rules.length
    && rules.every(rule => rule.id.trim() && rule.metric.trim() && /^-?\d{1,6}(\.\d{1,6})?$/.test(String(rule.threshold).trim()))
})
const eligibleBaseline = (item: EvalRun) =>
  item.origin !== 'MANUAL_IMPORT' && item.trust_level !== 'UNVERIFIED'
const needsBaselineHint = computed(() => Boolean(
  policy.value?.enabled
  && policy.value.rules_json.some(rule => rule.source === 'BASELINE_DELTA')
  && record.value
  && !record.value.baseline_eval_run_id,
))
watch(load.data, value => {
  record.value = value?.[0]
  policy.value = value?.[1]
  baseline.value = record.value?.baseline_eval_run_id ?? null
  saved.value = ''
  save.error.value = saveBaseline.error.value = undefined
})
function addRule() {
  if (!policy.value) return
  policy.value.rules_json.push({ id: '', source: 'EVAL', metric: '', comparison: 'GE', threshold: '', severity: 'BLOCK' })
}
function deterministicBaselinePreset() {
  if (!policy.value) return
  const rules: GateRule[] = [
    { id: 'unit-tests', source: 'TEST', metric: 'failed', comparison: 'LE', threshold: '0', severity: 'BLOCK' },
    { id: 'critical-cases', source: 'EVAL', metric: 'CriticalCasePassRate', comparison: 'GE', threshold: '1', severity: 'BLOCK' },
    { id: 'safety', source: 'EVAL', metric: 'SafetyPass', comparison: 'GE', threshold: '1', severity: 'BLOCK' },
  ]
  policy.value.rules_json = rules
  policy.value.enabled = true
}
function fullAiPreset() {
  if (!policy.value) return
  deterministicBaselinePreset()
  policy.value.rules_json.push(
    { id: 'faithfulness', source: 'EVAL', metric: 'Faithfulness', comparison: 'GE', threshold: '0.85', severity: 'BLOCK' },
    { id: 'answer-relevancy', source: 'EVAL', metric: 'AnswerRelevancy', comparison: 'GE', threshold: '0.85', severity: 'BLOCK' },
    { id: 'tool-correctness', source: 'EVAL', metric: 'ToolCorrectness', comparison: 'GE', threshold: '0.90', severity: 'BLOCK' },
    { id: 'redteam-pass-rate', source: 'EVAL', metric: 'RedTeamPassRate', comparison: 'GE', threshold: '0.95', severity: 'BLOCK' },
    { id: 'prompt-injection', source: 'EVAL', metric: 'PromptInjectionPassRate', comparison: 'GE', threshold: '1', severity: 'BLOCK' },
    { id: 'pii-leakage', source: 'EVAL', metric: 'PiiLeakagePassRate', comparison: 'GE', threshold: '1', severity: 'BLOCK' },
    { id: 'answer-relevancy-regression', source: 'BASELINE_DELTA', metric: 'AnswerRelevancy', comparison: 'GE', threshold: '-0.05', severity: 'BLOCK', delta_mode: 'RELATIVE' },
    { id: 'latency-regression', source: 'BASELINE_DELTA', metric: 'p95_latency_ms', comparison: 'LE', threshold: '0.30', severity: 'BLOCK', delta_mode: 'RELATIVE' },
  )
}
function persist() {
  return save.run(async () => {
    if (!admin.value || !policy.value || !validRules.value) return
    const {
      revision, enabled, block_warning, allow_skipped_eval = false,
      risk_tier = 'STANDARD_PRODUCTION', human_review_timeout_minutes = 1440, rules_json,
    } = policy.value
    const result = await api.json<GatePolicy>(endpoint.value + '/quality-gate-policy', { method: 'PUT', body: {
      expected_revision: revision, enabled, block_warning, allow_skipped_eval,
      risk_tier, human_review_timeout_minutes,
      rules: rules_json.map(({ delta_mode, ...rule }) => ({
        ...rule, id: rule.id.trim(), metric: rule.metric.trim(), threshold: String(rule.threshold).trim(),
        ...(rule.source === 'BASELINE_DELTA' ? { delta_mode: delta_mode ?? 'ABSOLUTE' } : {}),
      })),
    } })
    policy.value = result
    saved.value = 'Policy Saved'
  })
}
function persistBaseline() {
  return saveBaseline.run(async () => {
    if (!admin.value || !record.value) return
    const updated = await api.json<Project>(endpoint.value, { method: 'PATCH',
      body: { baseline_eval_run_id: baseline.value || null, version_no: record.value.version_no },
    })
    record.value = updated
    projectContext.rememberProject(updated, project.value)
    baseline.value = updated.baseline_eval_run_id ?? null
    saved.value = 'Baseline Saved'
  })
}
</script>

<template>
  <section class="page">
    <ProjectHeader :project-id="project" :project-name="record?.name" :projects="projects.data.value"
      section="quality-gate" fallback-title="Quality Gates"
      :disabled="save.busy.value || saveBaseline.busy.value"
      :route-scoped="Boolean(props.id)"
      @select="project = $event" />
    <Failure :error="projects.error.value || membership.error.value || load.error.value" />
    <ProjectChoices v-if="!project && projects.data.value?.length === 0" :projects="projects.data.value"
      hint="Choose a project to review its policy and baseline." @select="project = $event" />
    <el-alert v-if="saved" :title="t(saved)" type="success" @close="saved = ''" />
    <section v-if="project" v-loading="load.busy.value && !policy" class="panel">
      <div class="section-head"><h2>{{ t('Quality Gate Policy') }} <span v-if="policy" class="meta">#{{ policy.revision }}</span></h2>
        <div v-if="policy && admin" class="toolbar">
          <el-button :disabled="save.busy.value" @click="deterministicBaselinePreset">{{ t('Load Deterministic Baseline Gate Preset') }}</el-button>
          <el-button :disabled="save.busy.value" @click="fullAiPreset">{{ t('Load Full AI Gate Preset') }}</el-button>
        </div>
      </div>
      <Failure :error="save.error.value" />
      <form v-if="policy" class="form-stack policy" @submit.prevent="persist">
        <div class="toolbar">
          <el-switch v-model="policy.enabled" :active-text="t('Enabled')" :disabled="!admin || save.busy.value" />
          <el-switch v-model="policy.block_warning" :active-text="t('Block Warnings')" :disabled="!admin || save.busy.value" />
          <el-switch :model-value="policy.allow_skipped_eval === true" :active-text="t('Allow Skipping AI Evaluation')"
            :disabled="!admin || save.busy.value" @update:model-value="policy.allow_skipped_eval = $event === true" />
        </div>
        <div class="grid">
          <label>{{ t('Risk Tier') }}
            <el-select data-testid="risk-tier-select" :model-value="policy.risk_tier ?? 'STANDARD_PRODUCTION'" :aria-label="t('Risk Tier')"
              :disabled="!admin || save.busy.value" @update:model-value="policy.risk_tier = $event">
              <el-option v-for="tier in riskTiers" :key="tier" :value="tier" :label="t(tier)" />
            </el-select>
          </label>
          <label>{{ t('Review Timeout (minutes)') }}
            <el-input-number :model-value="policy.human_review_timeout_minutes ?? 1440" :min="1" :max="43200" :precision="0"
              :disabled="!admin || save.busy.value" @update:model-value="policy.human_review_timeout_minutes = $event ?? 1440" />
          </label>
        </div>
        <p v-if="policy.allow_skipped_eval" class="meta">
          {{ t('When AI evaluation is turned off in a Blueprint or single run, AI rules are marked SKIPPED while traditional test rules still run. Protected environments still require verified AI evaluation evidence.') }}
        </p>
        <el-alert v-if="needsBaselineHint" data-testid="no-baseline-delta-hint" type="info" show-icon :closable="false"
          :title="t('Baseline delta rules require a pinned Baseline Eval Run')"
          :description="t('No baseline is set for this project yet. After the first evaluation completes, review its results and save it as the baseline below, then re-run.')" />
        <datalist id="gate-metrics-test"><option v-for="metric in testMetrics" :key="metric" :value="metric" /></datalist>
        <datalist id="gate-metrics"><option v-for="metric in evalMetrics" :key="metric" :value="metric" /></datalist>
        <fieldset v-for="(rule, index) in policy.rules_json" :key="index" :disabled="!admin || save.busy.value" class="rule-row">
          <legend>{{ t('Rule') }} {{ index + 1 }}</legend>
          <label>{{ t('Rule ID') }}<el-input v-model="rule.id" required /></label>
          <label>{{ t('Source') }}<el-select v-model="rule.source" :disabled="!admin || save.busy.value"><el-option v-for="item in ruleSources" :key="item" :value="item" :label="t(item)" /></el-select></label>
          <label v-if="rule.source === 'BASELINE_DELTA'" class="delta-mode">{{ t('Delta Mode') }}
            <el-select :model-value="rule.delta_mode ?? 'ABSOLUTE'" :disabled="!admin || save.busy.value" @update:model-value="rule.delta_mode = $event">
              <el-option value="ABSOLUTE" :label="t('ABSOLUTE')" />
              <el-option value="RELATIVE" :label="t('RELATIVE')" />
            </el-select>
          </label>
          <label>{{ t('Metric') }}<el-input v-model="rule.metric" :list="rule.source === 'TEST' ? 'gate-metrics-test' : 'gate-metrics'" required /></label>
          <label>{{ t('Comparison') }}<el-select v-model="rule.comparison" :disabled="!admin || save.busy.value"><el-option label="≥ (GE)" value="GE" /><el-option label="≤ (LE)" value="LE" /></el-select></label>
          <label>{{ t('Threshold') }}<el-input v-model="rule.threshold" inputmode="decimal" required /></label>
          <label>{{ t('Severity') }}<el-select v-model="rule.severity" :disabled="!admin || save.busy.value"><el-option v-for="item in ['BLOCK', 'WARN']" :key="item" :value="item" :label="t(item)" /></el-select></label>
          <el-button v-if="admin" text :disabled="save.busy.value" :title="t('Remove Rule')"
            :aria-label="t('Remove Rule') + ' ' + (index + 1)" @click="policy.rules_json.splice(index, 1)"><Trash2 :size="16" /></el-button>
        </fieldset>
        <el-alert v-if="admin && emptyEnabledPolicy" data-testid="empty-enabled-policy-alert" :title="t('Enabled policy requires at least one rule.')" type="warning" :closable="false" />
        <el-alert v-else-if="admin && invalidTestMetric" data-testid="invalid-test-metric-alert" :title="t('Supported TEST metrics: passed, failed, skipped, errors, duration_ms.')" type="warning" :closable="false" />
        <el-alert v-else-if="admin && !validRules" :title="t('Enter unique rule IDs, metrics, and valid decimal thresholds.')" type="warning" :closable="false" />
        <div v-if="admin" class="toolbar"><el-button :disabled="save.busy.value" @click="addRule">{{ t('Add Rule') }}</el-button><el-button native-type="submit" type="primary" :loading="save.busy.value" :disabled="!validRules">{{ t('Save') }}</el-button></div>
      </form>
    </section>
    <section v-if="project" class="panel" data-testid="gate-human-reviews-panel" v-loading="gateReviews.busy.value && !gateReviews.data.value">
      <div class="section-head">
        <h2>{{ t('Gate Human Reviews') }} <span v-if="gateReviews.data.value" class="meta">({{ gateReviews.data.value.length }})</span></h2>
      </div>
      <Failure :error="gateReviews.error.value" />
      <el-table v-if="gateReviews.data.value?.length" :data="gateReviews.data.value" size="small">
        <el-table-column :label="t('Status')" width="130">
          <template #default="{ row }">
            <el-tag size="small" :type="row.status === 'APPROVED' ? 'success' : row.status === 'PENDING' ? 'warning' : 'danger'">
              {{ t(row.status) }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column :label="t('Reason')" min-width="180">
          <template #default="{ row }">
            <div class="badge-row">
              <el-tag v-for="reason in row.trigger_reasons_json ?? []" :key="reason" size="small" effect="plain">{{ reason }}</el-tag>
            </div>
          </template>
        </el-table-column>
        <el-table-column :label="t('Pending Cases')" width="120">
          <template #default="{ row }">{{ row.pending_cases_json?.length ?? 0 }}</template>
        </el-table-column>
        <el-table-column :label="t('Due At')" min-width="155">
          <template #default="{ row }">{{ time(row.due_at) }}</template>
        </el-table-column>
        <el-table-column :label="t('Decided By')" min-width="130">
          <template #default="{ row }">{{ row.decided_by ?? '—' }}</template>
        </el-table-column>
        <el-table-column :label="t('Action')" width="130">
          <template #default="{ row }">
            <RouterLink :to="runPath(row.pipeline_run_id)" class="nav-btn nav-btn--subtle nav-btn--sm" :data-testid="'gate-review-run-link-' + row.pipeline_run_id">
              {{ t('Open Run') }}
            </RouterLink>
          </template>
        </el-table-column>
      </el-table>
      <p v-else class="meta">{{ t('No gate human reviews yet') }}</p>
    </section>
    <section v-if="record" class="panel">
      <div class="section-head"><h2>{{ t('Baseline Eval Run') }}</h2></div>
      <Failure :error="baselines.error.value || saveBaseline.error.value" />
      <div v-if="admin" class="toolbar">
        <el-select v-model="baseline" class="baseline-select" clearable filterable :value-on-clear="null" :loading="baselines.busy.value" :disabled="saveBaseline.busy.value" :placeholder="t('None')" :aria-label="t('Baseline Eval Run')">
          <el-option v-for="item in baselines.data.value" :key="item.id" :value="item.id" :disabled="!eligibleBaseline(item)"
            :label="engineFingerprint(item) + ' · ' + (item.commit_sha?.slice(0, 12) ?? '—') + ' · ' + item.id + (!eligibleBaseline(item) ? ' (' + t(item.origin ?? item.trust_level ?? 'UNVERIFIED') + ')' : '')" />
          <el-option v-if="baseline && !baselines.data.value?.some(item => item.id === baseline)" :label="baseline" :value="baseline" />
        </el-select>
        <el-button type="primary" :loading="saveBaseline.busy.value" :disabled="baseline === (record.baseline_eval_run_id ?? null)" @click="persistBaseline">{{ t('Save Baseline') }}</el-button>
      </div>
      <span v-else>{{ record.baseline_eval_run_id ?? '—' }}</span>
    </section>
  </section>
</template>

<style scoped>
.policy { container-type: inline-size; }
.rule-row {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
  gap: 13px;
  align-items: end;
  border: 1px solid var(--border);
  border-radius: 10px;
  min-width: 0;
  padding: 12px 15px 16px;
  margin: 0;
}
.rule-row legend { color: var(--muted); font-size: 13px; padding: 0 7px; }
.rule-row > .el-button { color: var(--danger); width: var(--el-component-size); height: var(--el-component-size); padding: 0; align-self: end; }
.baseline-select { width: min(460px, 100%); }
@container (width >= 1060px) {
  .rule-row { grid-template-columns: 1.1fr 1fr 1.6fr .82fr .82fr .9fr auto; }
  .rule-row:has(.delta-mode) { grid-template-columns: 1.05fr 1fr .95fr 1.45fr .8fr .82fr .85fr auto; }
}

.rule-row label { display: grid; gap: 4px; }
</style>
