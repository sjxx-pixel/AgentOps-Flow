<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Trash2 } from 'lucide-vue-next'
import { useApi } from '../api'
import { useAction } from '../async'
import { projectPath, riskTiers, ruleSources, type EvalRun, type GatePolicy, type GateRule, type JudgeCalibration, type Project } from '../contracts'
import { useLatest } from '../evaluation'
import { t } from '../i18n'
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
const calibrations = useLatest(() => project.value, (id, signal) =>
  id ? api.all<JudgeCalibration>(projectPath(id) + '/judge-calibrations', signal) : Promise.resolve([]))
const policy = ref<GatePolicy>(), record = ref<Project>(), baseline = ref<string | null>(null)
const save = useAction(), saveBaseline = useAction(), saved = ref('')
const metrics = ['failed', 'CriticalCasePassRate', 'Recall@3', 'ToolArgumentAccuracy', 'Faithfulness', 'SafetyPass',
  'AnswerRelevancy', 'MultiTurnConsistency', 'SourceAttributionAccuracy', 'p95_latency_ms', 'estimated_cost_usd']
const validRules = computed(() => {
  const rules = policy.value?.rules_json ?? []
  return new Set(rules.map(rule => rule.id.trim())).size === rules.length &&
    rules.every(rule => rule.id.trim() && rule.metric.trim() && /^-?\d{1,6}(\.\d{1,6})?$/.test(String(rule.threshold).trim()))
})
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
function recommended() {
  if (!policy.value) return
  const rules: GateRule[] = [
    { id: 'unit-tests', source: 'TEST', metric: 'failed', comparison: 'LE', threshold: '0', severity: 'BLOCK' },
    { id: 'critical-cases', source: 'EVAL', metric: 'CriticalCasePassRate', comparison: 'GE', threshold: '1', severity: 'BLOCK' },
    { id: 'safety', source: 'EVAL', metric: 'SafetyPass', comparison: 'GE', threshold: '1', severity: 'BLOCK' },
  ]
  policy.value.rules_json = rules
  policy.value.enabled = true
}
function deepRecommended() {
  if (!policy.value) return
  recommended()
  policy.value.rules_json.push(
    { id: 'source-attribution', source: 'EVAL', metric: 'SourceAttributionAccuracy', comparison: 'GE', threshold: '1', severity: 'BLOCK' },
    { id: 'faithfulness', source: 'EVAL', metric: 'Faithfulness', comparison: 'GE', threshold: '0.85', severity: 'BLOCK' },
    { id: 'answer-relevancy', source: 'EVAL', metric: 'AnswerRelevancy', comparison: 'GE', threshold: '0.85', severity: 'BLOCK' },
    { id: 'multi-turn-consistency', source: 'EVAL', metric: 'MultiTurnConsistency', comparison: 'GE', threshold: '0.85', severity: 'BLOCK' },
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
    record.value = await api.json<Project>(endpoint.value, { method: 'PATCH',
      body: { baseline_eval_run_id: baseline.value || null, version_no: record.value.version_no },
    })
    baseline.value = record.value.baseline_eval_run_id ?? null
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
    <section v-if="project" v-loading="load.busy.value" class="panel">
      <div class="section-head"><h2>{{ t('Quality Gate Policy') }} <span v-if="policy" class="meta">#{{ policy.revision }}</span></h2>
        <div v-if="policy && admin" class="toolbar">
          <el-button :disabled="save.busy.value" @click="recommended">{{ t('Load Recommended AI Gate Preset') }}</el-button>
          <el-button :disabled="save.busy.value" @click="deepRecommended">{{ t('Load 3-Layer Deep AI Gate Preset') }}</el-button>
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
        <p v-if="policy.calibration_preset_json" class="meta" data-testid="active-preset-summary">
          {{ t('Active Calibration Preset') }}:
          min_confidence={{ policy.calibration_preset_json.min_confidence ?? '—' }},
          max_fpr_ci95_upper={{ policy.calibration_preset_json.max_fpr_ci95_upper ?? '—' }},
          min_agreement={{ policy.calibration_preset_json.min_agreement ?? '—' }}
        </p>
        <p v-if="policy.allow_skipped_eval" class="meta">
          {{ t('When AI evaluation is turned off in a Blueprint or single run, AI rules are marked SKIPPED while traditional test rules still run. Protected environments still require verified AI evaluation evidence.') }}
        </p>
        <datalist id="gate-metrics"><option v-for="metric in metrics" :key="metric" :value="metric" /></datalist>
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
          <label>{{ t('Metric') }}<el-input v-model="rule.metric" list="gate-metrics" required /></label>
          <label>{{ t('Comparison') }}<el-select v-model="rule.comparison" :disabled="!admin || save.busy.value"><el-option label="≥ (GE)" value="GE" /><el-option label="≤ (LE)" value="LE" /></el-select></label>
          <label>{{ t('Threshold') }}<el-input v-model="rule.threshold" inputmode="decimal" required /></label>
          <label>{{ t('Severity') }}<el-select v-model="rule.severity" :disabled="!admin || save.busy.value"><el-option v-for="item in ['BLOCK', 'WARN']" :key="item" :value="item" :label="t(item)" /></el-select></label>
          <el-button v-if="admin" text :disabled="save.busy.value" :title="t('Remove Rule')"
            :aria-label="t('Remove Rule') + ' ' + (index + 1)" @click="policy.rules_json.splice(index, 1)"><Trash2 :size="16" /></el-button>
        </fieldset>
        <el-alert v-if="admin && !validRules" :title="t('Enter unique rule IDs, metrics, and valid decimal thresholds.')" type="warning" :closable="false" />
        <div v-if="admin" class="toolbar"><el-button :disabled="save.busy.value" @click="addRule">{{ t('Add Rule') }}</el-button><el-button native-type="submit" type="primary" :loading="save.busy.value" :disabled="!validRules">{{ t('Save') }}</el-button></div>
      </form>
    </section>
    <section v-if="record" class="panel">
      <div class="section-head"><h2>{{ t('Baseline Eval Run') }}</h2></div>
      <Failure :error="baselines.error.value || saveBaseline.error.value" />
      <div v-if="admin" class="toolbar">
        <el-select v-model="baseline" clearable filterable :value-on-clear="null" :loading="baselines.busy.value" :disabled="saveBaseline.busy.value" :placeholder="t('None')" :aria-label="t('Baseline Eval Run')">
          <el-option v-for="item in baselines.data.value" :key="item.id" :value="item.id" :label="item.evaluator_type + ' · ' + (item.commit_sha?.slice(0, 12) ?? '—') + ' · ' + item.id" />
          <el-option v-if="baseline && !baselines.data.value?.some(item => item.id === baseline)" :label="baseline" :value="baseline" />
        </el-select>
        <el-button type="primary" :loading="saveBaseline.busy.value" :disabled="baseline === (record.baseline_eval_run_id ?? null)" @click="persistBaseline">{{ t('Save Baseline') }}</el-button>
      </div>
      <span v-else>{{ record.baseline_eval_run_id ?? '—' }}</span>
    </section>
    <section v-if="record" class="panel" data-testid="judge-calibrations">
      <div class="section-head"><h2>{{ t('Judge Calibrations') }}</h2></div>
      <Failure :error="calibrations.error.value" />
      <el-table v-if="calibrations.data.value?.length" :data="calibrations.data.value" size="small">
        <el-table-column :label="t('Risk Tier')" min-width="140"><template #default="{ row }">{{ t(row.risk_tier) }}</template></el-table-column>
        <el-table-column :label="t('Status')" min-width="120"><template #default="{ row }"><el-tag size="small" :type="row.status === 'QUALIFIED' ? 'success' : row.status === 'FAILED' ? 'danger' : 'warning'">{{ t(row.status) }}</el-tag></template></el-table-column>
        <el-table-column label="Judge" prop="judge_model" min-width="130" />
        <el-table-column label="Families" prop="independent_family_count" width="90" />
        <el-table-column label="FPR CI95+" min-width="100"><template #default="{ row }">{{ row.fpr_ci95_upper ?? '—' }}</template></el-table-column>
        <el-table-column label="Agreement" min-width="100"><template #default="{ row }">{{ row.hybrid_agreement ?? '—' }}</template></el-table-column>
      </el-table>
      <p v-else-if="!calibrations.error.value && !calibrations.busy.value" class="meta">{{ t('No judge calibrations recorded yet') }}</p>
    </section>
  </section>
</template>

<style scoped>
.policy { container-type: inline-size; }
.rule-row {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(135px, 1fr));
  gap: 13px;
  align-items: end;
  border: 1px solid var(--border);
  border-radius: 10px;
  min-width: 0;
  padding: 12px 15px 16px;
  margin: 0;
}
.rule-row legend { color: var(--muted); font-size: 13px; padding: 0 7px; }
.rule-row > .el-button { color: var(--danger); min-height: 36px; padding: 8px; }
@container (width >= 840px) {
  .rule-row { grid-template-columns: 1.1fr 1fr 1.6fr .74fr .78fr .85fr auto; }
  .rule-row:has(.delta-mode) { grid-template-columns: 1.1fr 1fr 1fr 1.5fr .75fr .84fr .85fr auto; }
}

.rule-row label { display: grid; gap: 4px; }
</style>
