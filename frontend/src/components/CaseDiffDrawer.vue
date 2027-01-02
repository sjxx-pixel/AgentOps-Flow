<script setup lang="ts">
import { ElTable, ElTableColumn } from 'element-plus'
import { ArrowLeft, ArrowRight, ExternalLink, ShieldAlert } from 'lucide-vue-next'
import { computed, ref } from 'vue'
import { useApi } from '../api'
import { useAction } from '../async'
import {
  classifyDeltaPolarity,
  computeSideBySideDiff,
  computeToolStepDiffs,
  formatDiffText,
  formatSignedDelta,
} from '../caseDiff'
import type { CaseDiffRow, CaseMetricDiff, Dataset, RubricCriterionDiff } from '../contracts'
import { caseCanBePromoted, datasetPath, evaluationPath, safeExternalUrl, useLatest } from '../evaluation'
import { number, t } from '../i18n'
import Failure from './Failure.vue'
import Status from './Status.vue'

const MetricRowCol = ElTableColumn<CaseMetricDiff>

const props = defineProps<{
  row?: CaseDiffRow
  projectId: string
  baseRunId: string
  targetRunId: string
  comparability: 'DIRECT' | 'LIMITED' | 'INCOMPATIBLE'
  currentIndex: number
  totalLoaded: number
}>()

const emit = defineEmits<{
  close: []
  prev: []
  next: []
}>()

const api = useApi()
const stageDialog = ref(false)
const targetDatasetId = ref('')
const stagedNotice = ref('')
const staging = useAction()

const datasets = useLatest(
  () => (stageDialog.value && props.projectId ? props.projectId : undefined),
  (pid, signal) => (pid ? api.all<Dataset>('/datasets?' + new URLSearchParams({ project_id: pid }), signal) : Promise.resolve([])),
)

const outputDiff = computed(() =>
  props.row ? computeSideBySideDiff(props.row.base_side?.actual_output, props.row.target_side?.actual_output) : undefined,
)

const toolStepDiffs = computed(() =>
  props.row
    ? computeToolStepDiffs(
        props.row.tools_diff.base_tools,
        props.row.tools_diff.target_tools,
        props.row.tools_diff.expected_tools,
      )
    : [],
)

const hasTrajectorySection = computed(() =>
  Boolean(
    props.row
    && (toolStepDiffs.value.length > 0
      || props.row.tools_diff.base_trajectory
      || props.row.tools_diff.target_trajectory),
  ),
)

const orderedRubrics = computed<RubricCriterionDiff[]>(() => {
  if (!props.row?.rubric_diffs.length) return []
  const priority: Record<string, number> = {
    PASS_TO_FAIL: 0,
    FAIL_TO_PASS: 1,
    UNCHANGED_FAIL: 2,
    ADDED_IN_TARGET: 3,
    REMOVED_IN_TARGET: 4,
    UNCHANGED_PASS: 5,
  }
  return [...props.row.rubric_diffs].sort((a, b) => (priority[a.flip_kind] ?? 9) - (priority[b.flip_kind] ?? 9))
})

const combinedMetricRows = computed<CaseMetricDiff[]>(() => {
  if (!props.row) return []
  const out: CaseMetricDiff[] = [...props.row.metrics]
  const res = props.row.resources
  if (res.latency_ms.base !== null || res.latency_ms.target !== null) {
    out.push({
      name: 'latency_ms',
      base: res.latency_ms.base,
      target: res.latency_ms.target,
      delta: res.latency_ms.delta,
      higher_is_better: false,
      owner_engine: 'resource',
    })
  }
  if (res.tokens.base !== null || res.tokens.target !== null) {
    out.push({
      name: 'tokens',
      base: res.tokens.base !== null ? String(res.tokens.base) : null,
      target: res.tokens.target !== null ? String(res.tokens.target) : null,
      delta: res.tokens.delta !== null ? String(res.tokens.delta) : null,
      higher_is_better: false,
      owner_engine: 'resource',
    })
  }
  if (res.cost_usd.base !== null || res.cost_usd.target !== null) {
    out.push({
      name: 'cost_usd',
      base: res.cost_usd.base,
      target: res.cost_usd.target,
      delta: res.cost_usd.delta,
      higher_is_better: false,
      owner_engine: 'resource',
    })
  }
  return out
})

const baseTraceUrl = computed(() => safeExternalUrl(props.row?.base_side?.external_trace_url))
const targetTraceUrl = computed(() => safeExternalUrl(props.row?.target_side?.external_trace_url))

const canStageTargetFailure = computed(() =>
  Boolean(
    props.row?.target_side?.case_result_id
    && props.row.target_status
    && caseCanBePromoted(props.row.target_status),
  ),
)

function attributionExplanation(reason: string): string {
  const map: Record<string, string> = {
    CRITICAL_CASE_NOT_PASSED: 'Critical case did not pass in Target run, pulling CriticalCasePassRate below threshold.',
    CASE_THRESHOLD_BREACH: 'Target case measurement violated this quality gate threshold.',
    CASE_DELTA_BREACH: 'Per-case delta regressed beyond this baseline delta rule bound.',
    UNKNOWN_REQUIRED_CASE: 'Required verification case resolved to UNKNOWN, triggering Fail-Closed human review block.',
  }
  return t(map[reason] ?? reason)
}

function stageTargetFailure() {
  return staging.run(async () => {
    if (!targetDatasetId.value || !props.row?.target_side?.case_result_id) return
    const res = await api.json<{ candidates: unknown[]; rejected: { case_key: string; reason: string }[] }>(
      datasetPath(targetDatasetId.value) + '/candidates/stage-from-failure',
      {
        method: 'POST',
        body: {
          eval_run_id: props.targetRunId,
          case_result_ids: [props.row.target_side.case_result_id],
        },
      },
    )
    const rejText = res.rejected?.length ? ` · ${t('Rejected')}: ${res.rejected.length}` : ''
    stagedNotice.value = `${t('Candidates Staged')} · ${res.candidates.length}${rejText}`
    stageDialog.value = false
  })
}
</script>

<template>
  <el-drawer
    :model-value="Boolean(row)"
    :title="row ? `${row.case_key} · ${t('Side-by-Side Diff')}` : ''"
    size="min(1080px, 96vw)"
    @close="stagedNotice = ''; emit('close')"
  >
    <div v-if="row" class="diff-drawer" data-testid="case-diff-drawer">
      <div class="drawer-topbar">
        <div class="badge-row">
          <el-button size="small" :disabled="currentIndex <= 0" data-testid="drawer-prev-case" @click="emit('prev')">
            <ArrowLeft :size="14" />{{ t('Prev') }}
          </el-button>
          <span v-if="totalLoaded > 0" class="meta mono-count">{{ currentIndex + 1 }} / {{ totalLoaded }}</span>
          <el-button size="small" :disabled="currentIndex < 0 || currentIndex >= totalLoaded - 1" data-testid="drawer-next-case" @click="emit('next')">
            {{ t('Next') }}<ArrowRight :size="14" />
          </el-button>
          <Status v-if="row.base_status" :value="row.base_status" />
          <span class="meta">→</span>
          <Status v-if="row.target_status" :value="row.target_status" />
          <el-tag v-if="row.is_critical" size="small" type="danger" effect="plain">{{ t('Critical') }}</el-tag>
          <el-tag v-if="row.evaluation_mode" size="small" type="info" effect="plain">{{ t(row.evaluation_mode) }}</el-tag>
          <el-tag v-if="row.pairing_status !== 'MATCHED'" size="small" type="warning" effect="plain">{{ t(row.pairing_status) }}</el-tag>
        </div>

        <div class="badge-row">
          <RouterLink
            v-if="row.base_side"
            :to="{ path: evaluationPath(baseRunId), query: { case_key: row.case_key } }"
            class="nav-btn nav-btn--subtle nav-btn--sm"
          >
            {{ t('Base Case') }}
          </RouterLink>
          <RouterLink
            v-if="row.target_side"
            :to="{ path: evaluationPath(targetRunId), query: { case_key: row.case_key } }"
            class="nav-btn nav-btn--subtle nav-btn--sm"
          >
            {{ t('Target Case') }}
          </RouterLink>
          <a v-if="baseTraceUrl" :href="baseTraceUrl" target="_blank" rel="noopener noreferrer" class="nav-btn nav-btn--subtle nav-btn--sm">
            <ExternalLink :size="13" />{{ t('Base Trace') }}
          </a>
          <a v-if="targetTraceUrl" :href="targetTraceUrl" target="_blank" rel="noopener noreferrer" class="nav-btn nav-btn--subtle nav-btn--sm">
            <ExternalLink :size="13" />{{ t('Target Trace') }}
          </a>
          <el-button
            v-if="canStageTargetFailure"
            size="small"
            type="primary"
            data-testid="drawer-stage-regression-btn"
            @click="staging.error.value = undefined; stageDialog = true"
          >
            {{ t('Stage as Regression Candidate') }}
          </el-button>
        </div>
      </div>

      <el-alert v-if="stagedNotice" type="success" :title="stagedNotice" show-icon @close="stagedNotice = ''" />

      <section v-if="row.gate_attributions.length" class="drawer-section gate-attr-card" data-testid="drawer-gate-attributions">
        <div class="badge-row">
          <ShieldAlert :size="16" class="gate-alert-icon" />
          <h3>{{ t('Gate Rule Attribution') }} ({{ row.gate_attributions.length }})</h3>
        </div>
        <div class="gate-attr-grid">
          <div v-for="attr in row.gate_attributions" :key="attr.rule_id + attr.attribution_reason" class="gate-attr-item">
            <div class="badge-row">
              <code>{{ attr.rule_id === '__unknown_required__' ? 'UNKNOWN_REQUIRED_OUTCOME' : attr.rule_id }}</code>
              <el-tag size="small" :type="attr.severity === 'BLOCK' ? 'danger' : 'warning'" effect="plain">
                {{ attr.severity }}
              </el-tag>
              <span class="meta">{{ attr.source }} · {{ t(attr.metric) }} {{ attr.comparison }} {{ attr.threshold }}</span>
              <span v-if="attr.case_value !== null" class="mono-val">{{ t('Observed') }}: {{ attr.case_value }}</span>
            </div>
            <p class="meta">{{ attributionExplanation(attr.attribution_reason) }}</p>
          </div>
        </div>
      </section>

      <section class="drawer-section" data-testid="drawer-case-context">
        <div class="section-title-row">
          <h3>{{ t('Case Input & Expected Oracle') }}</h3>
          <span v-if="row.output_truncated" class="meta">{{ t('Output truncated for display.') }}</span>
        </div>
        <p v-if="row.rule_statement" class="rule-banner">
          <strong>{{ t('Verification Rule') }}:</strong> {{ row.rule_statement }}
        </p>
        <div class="dual-columns">
          <div class="column-box">
            <h4>{{ t('Case Input') }}</h4>
            <pre class="code-block compact-pre">{{ formatDiffText(row.input) || '—' }}</pre>
          </div>
          <div class="column-box">
            <h4>{{ t('Expected Output') }}</h4>
            <pre class="code-block compact-pre">{{ formatDiffText(row.expected_output) || '—' }}</pre>
          </div>
        </div>
      </section>

      <section class="drawer-section" data-testid="drawer-output-diff">
        <div class="section-title-row">
          <h3>{{ t('Side-by-Side Actual Output Diff') }}</h3>
          <div v-if="outputDiff" class="badge-row">
            <el-tag v-if="outputDiff.identical" size="small" type="info" effect="plain">{{ t('Identical Output') }}</el-tag>
            <template v-else>
              <span class="diff-stat diff-stat--rem">-{{ outputDiff.removedCount }}</span>
              <span class="diff-stat diff-stat--add">+{{ outputDiff.addedCount }}</span>
            </template>
            <el-tag v-if="outputDiff.truncated" size="small" type="warning" effect="plain">{{ t('Diff truncated at 300 lines') }}</el-tag>
          </div>
        </div>

        <div
          v-if="row.base_side?.failure_reason || row.target_side?.failure_reason || row.base_side?.derived_reasons.length || row.target_side?.derived_reasons.length"
          class="dual-columns failure-columns"
        >
          <div class="reason-box">
            <strong>{{ t('Base') }} {{ t('Failure / Derived Reasons') }}:</strong>
            <span>{{ row.base_side?.failure_reason ?? '—' }}</span>
            <div v-if="row.base_side?.derived_reasons.length" class="badge-row">
              <el-tag v-for="r in row.base_side.derived_reasons" :key="r" size="small" type="warning" effect="plain">{{ t(r) }}</el-tag>
            </div>
          </div>
          <div class="reason-box">
            <strong>{{ t('Target') }} {{ t('Failure / Derived Reasons') }}:</strong>
            <span>{{ row.target_side?.failure_reason ?? '—' }}</span>
            <div v-if="row.target_side?.derived_reasons.length" class="badge-row">
              <el-tag v-for="r in row.target_side.derived_reasons" :key="r" size="small" type="warning" effect="plain">{{ t(r) }}</el-tag>
            </div>
          </div>
        </div>

        <div v-if="outputDiff" class="split-diff-shell">
          <div class="split-diff-head">
            <div>{{ t('Base Actual Output') }}</div>
            <div>{{ t('Target Actual Output') }}</div>
          </div>
          <div class="split-diff-body">
            <div v-for="(line, idx) in outputDiff.rows" :key="idx" class="split-diff-row">
              <div class="diff-cell" :class="'diff-cell--' + line.leftKind">
                <span class="diff-lineno">{{ line.leftLineNo ?? '' }}</span>
                <span class="diff-marker">{{ line.leftKind === 'remove' ? '-' : ' ' }}</span>
                <span class="diff-code">{{ line.leftText }}</span>
              </div>
              <div class="diff-cell" :class="'diff-cell--' + line.rightKind">
                <span class="diff-lineno">{{ line.rightLineNo ?? '' }}</span>
                <span class="diff-marker">{{ line.rightKind === 'add' ? '+' : ' ' }}</span>
                <span class="diff-code">{{ line.rightText }}</span>
              </div>
            </div>
          </div>
        </div>
      </section>

      <section v-if="orderedRubrics.length" class="drawer-section" data-testid="drawer-rubric-diff">
        <div class="section-title-row">
          <h3>{{ t('Binary Rubric Criterion Flip Diff') }} ({{ orderedRubrics.length }})</h3>
        </div>
        <div class="rubric-diff-list">
          <div
            v-for="rub in orderedRubrics"
            :key="rub.id"
            class="rubric-diff-card"
            :class="{
              'rubric-diff-card--regressed': rub.flip_kind === 'PASS_TO_FAIL',
              'rubric-diff-card--improved': rub.flip_kind === 'FAIL_TO_PASS',
            }"
          >
            <div class="section-title-row">
              <div class="badge-row">
                <code>{{ rub.id }}</code>
                <el-tag v-if="rub.required" size="small" type="warning" effect="plain">{{ t('Required') }}</el-tag>
                <span class="rubric-stmt">{{ rub.statement }}</span>
              </div>
              <div class="badge-row">
                <el-tag v-if="rub.base_passed !== null" size="small" :type="rub.base_passed ? 'success' : 'danger'" effect="plain">
                  {{ t('Base') }}: {{ rub.base_passed ? t('PASS') : t('FAIL') }}
                </el-tag>
                <span class="meta">→</span>
                <el-tag v-if="rub.target_passed !== null" size="small" :type="rub.target_passed ? 'success' : 'danger'" effect="plain">
                  {{ t('Target') }}: {{ rub.target_passed ? t('PASS') : t('FAIL') }}
                </el-tag>
              </div>
            </div>
            <p v-if="rub.evidence_anchor" class="meta">{{ t('Evidence Anchor') }}: <code>{{ rub.evidence_anchor }}</code></p>
            <div class="dual-columns">
              <div class="reason-box">
                <strong>{{ t('Base Judge Reason') }}:</strong>
                <span>{{ rub.base_reason ?? '—' }}</span>
              </div>
              <div class="reason-box">
                <strong>{{ t('Target Judge Reason') }}:</strong>
                <span>{{ rub.target_reason ?? '—' }}</span>
              </div>
            </div>
          </div>
        </div>
      </section>

      <section v-if="hasTrajectorySection" class="drawer-section" data-testid="drawer-trajectory-diff">
        <div class="section-title-row">
          <h3>{{ t('Tool-Call Trajectory Diff') }}</h3>
          <div class="badge-row">
            <el-tag size="small" :type="row.tools_diff.changed ? 'warning' : 'info'" effect="plain">
              {{ row.tools_diff.changed ? t('Trajectory Changed') : t('Trajectory Identical') }}
            </el-tag>
            <span v-if="row.tools_diff.steps_delta !== null" class="meta">
              {{ t('Steps Δ') }}: {{ formatSignedDelta(row.tools_diff.steps_delta, 0) }}
            </span>
          </div>
        </div>

        <div v-if="row.tools_diff.base_trajectory || row.tools_diff.target_trajectory" class="dual-columns">
          <div class="reason-box">
            <strong>{{ t('Base Trajectory Telemetry') }}</strong>
            <span class="meta">
              {{ t('Steps / Budget') }}: {{ row.tools_diff.base_trajectory?.total_steps ?? 0 }} / {{ row.tools_diff.base_trajectory?.max_steps ?? '—' }}
              · {{ t('Identical Retries') }}: {{ row.tools_diff.base_trajectory?.identical_retries ?? 0 }}
              · {{ t('Recovered Tool Errors') }}: {{ row.tools_diff.base_trajectory?.recovered_errors ?? 0 }} / {{ row.tools_diff.base_trajectory?.error_calls ?? 0 }}
            </span>
          </div>
          <div class="reason-box">
            <strong>{{ t('Target Trajectory Telemetry') }}</strong>
            <span class="meta">
              {{ t('Steps / Budget') }}: {{ row.tools_diff.target_trajectory?.total_steps ?? 0 }} / {{ row.tools_diff.target_trajectory?.max_steps ?? '—' }}
              · {{ t('Identical Retries') }}: {{ row.tools_diff.target_trajectory?.identical_retries ?? 0 }}
              · {{ t('Recovered Tool Errors') }}: {{ row.tools_diff.target_trajectory?.recovered_errors ?? 0 }} / {{ row.tools_diff.target_trajectory?.error_calls ?? 0 }}
            </span>
          </div>
        </div>

        <div v-if="toolStepDiffs.length" class="tool-steps-list">
          <div v-for="step in toolStepDiffs" :key="step.index" class="tool-step-card">
            <div class="badge-row">
              <strong>#{{ step.index }}</strong>
              <el-tag
                size="small"
                effect="plain"
                :type="step.status === 'same' ? 'info' : step.status === 'added' || step.status === 'removed' || step.status === 'tool_changed' ? 'danger' : 'warning'"
              >
                {{ t(step.status) }}
              </el-tag>
              <span v-if="step.expectedTool" class="meta">
                {{ t('Expected') }}: <code>{{ step.expectedTool.name }}({{ JSON.stringify(step.expectedTool.arguments ?? {}) }})</code>
              </span>
            </div>
            <div class="dual-columns">
              <div class="column-box">
                <h4>{{ t('Base Tool Call') }}</h4>
                <pre class="code-block compact-pre">{{ step.baseTool ? formatDiffText(step.baseTool) : '—' }}</pre>
              </div>
              <div class="column-box">
                <h4>{{ t('Target Tool Call') }}</h4>
                <pre class="code-block compact-pre">{{ step.targetTool ? formatDiffText(step.targetTool) : '—' }}</pre>
              </div>
            </div>
          </div>
        </div>
      </section>

      <section class="drawer-section" data-testid="drawer-metrics-table">
        <h3>{{ t('Per-Case Metrics & Resource Telemetry') }}</h3>
        <el-table :data="combinedMetricRows" size="small">
          <MetricRowCol :label="t('Metric')" min-width="175">
            <template #default="{ row: m }">{{ t(m.name) }}</template>
          </MetricRowCol>
          <MetricRowCol :label="t('Engine')" width="130">
            <template #default="{ row: m }">
              <span class="meta">{{ m.owner_engine ?? '—' }}</span>
            </template>
          </MetricRowCol>
          <MetricRowCol :label="t('Base')" min-width="110">
            <template #default="{ row: m }">{{ number(m.base) }}</template>
          </MetricRowCol>
          <MetricRowCol :label="t('Target')" min-width="110">
            <template #default="{ row: m }">{{ number(m.target) }}</template>
          </MetricRowCol>
          <MetricRowCol v-if="comparability === 'DIRECT'" :label="t('Delta')" min-width="120">
            <template #default="{ row: m }">
              <span v-if="m.delta === null">—</span>
              <span v-else class="delta-pill" :class="'delta-pill--' + classifyDeltaPolarity(m.delta, m.higher_is_better)">
                {{ formatSignedDelta(m.delta, 6) }}
              </span>
            </template>
          </MetricRowCol>
        </el-table>
      </section>
    </div>

    <el-dialog v-model="stageDialog" :title="t('Stage as Regression Candidate')" width="min(500px, 94vw)">
      <Failure :error="staging.error.value || datasets.error.value" />
      <form class="form-stack" @submit.prevent="stageTargetFailure">
        <label>
          {{ t('Regression Dataset') }}
          <el-select v-model="targetDatasetId" filterable :disabled="staging.busy.value">
            <el-option v-for="item in datasets.data.value" :key="item.id" :value="item.id" :label="item.name" />
          </el-select>
        </label>
        <div class="toolbar dialog-footer">
          <el-button :disabled="staging.busy.value" @click="stageDialog = false">{{ t('Cancel') }}</el-button>
          <el-button native-type="submit" type="primary" :loading="staging.busy.value" :disabled="!targetDatasetId">
            {{ t('Stage as Regression Candidate') }}
          </el-button>
        </div>
      </form>
    </el-dialog>
  </el-drawer>
</template>

<style scoped>
.diff-drawer { display: grid; gap: 18px; }
.drawer-topbar {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  padding-bottom: 12px;
  border-bottom: 1px solid var(--border);
}
.mono-count { font-family: var(--mono); font-size: 12.5px; }
.drawer-section { display: grid; gap: 10px; }
.section-title-row {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
}
.gate-attr-card {
  padding: 13px 15px;
  border-radius: 10px;
  border: 1px solid color-mix(in srgb, var(--danger) 36%, var(--border));
  background: color-mix(in srgb, var(--danger-bg) 52%, var(--surface));
}
.gate-alert-icon { color: var(--danger); }
.gate-attr-grid { display: grid; gap: 8px; }
.gate-attr-item {
  display: grid;
  gap: 3px;
  padding: 8px 10px;
  border-radius: 8px;
  background: var(--surface);
  border: 1px solid var(--border);
}
.mono-val { font-family: var(--mono); font-size: 12px; font-weight: 600; color: var(--danger); }
.rule-banner {
  padding: 8px 11px;
  border-radius: 8px;
  background: var(--subtle);
  border: 1px solid var(--border);
  font-size: 13px;
}
.dual-columns {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 12px;
}
@media (width >= 760px) {
  .dual-columns { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
.column-box { display: grid; gap: 5px; min-width: 0; }
.column-box h4 { margin: 0; font-size: 12.5px; color: var(--muted); font-weight: 600; }
.compact-pre {
  margin: 0;
  max-height: 180px;
  overflow: auto;
  white-space: pre-wrap;
  word-break: break-word;
  font-size: 12.5px;
}
.reason-box {
  display: grid;
  gap: 4px;
  padding: 9px 11px;
  border-radius: 8px;
  background: var(--subtle);
  border: 1px solid var(--border);
  font-size: 12.5px;
}
.split-diff-shell {
  border: 1px solid var(--border);
  border-radius: 10px;
  overflow: hidden;
  background: var(--surface);
}
.split-diff-head {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  background: var(--subtle);
  border-bottom: 1px solid var(--border);
  font-size: 12.5px;
  font-weight: 650;
  color: var(--text);
}
.split-diff-head > div { padding: 8px 12px; }
.split-diff-head > div:first-child { border-right: 1px solid var(--border); }
.split-diff-body { max-height: 360px; overflow: auto; font-family: var(--mono); font-size: 12px; }
.split-diff-row {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  border-bottom: 1px solid color-mix(in srgb, var(--border) 60%, transparent);
}
.split-diff-row:last-child { border-bottom: 0; }
.diff-cell {
  display: grid;
  grid-template-columns: 36px 16px minmax(0, 1fr);
  padding: 3px 8px;
  min-width: 0;
  line-height: 1.45;
}
.diff-cell:first-child { border-right: 1px solid var(--border); }
.diff-cell--remove { background: var(--danger-bg); color: var(--danger); }
.diff-cell--add { background: var(--success-bg); color: var(--success); }
.diff-cell--empty { background: color-mix(in srgb, var(--subtle) 65%, var(--surface)); }
.diff-lineno { color: var(--muted); user-select: none; text-align: right; padding-right: 6px; font-size: 11px; }
.diff-marker { user-select: none; font-weight: 700; }
.diff-code { white-space: pre-wrap; word-break: break-word; }
.diff-stat {
  font-family: var(--mono);
  font-size: 12px;
  font-weight: 650;
  padding: 1px 7px;
  border-radius: 999px;
}
.diff-stat--rem { color: var(--danger); background: var(--danger-bg); }
.diff-stat--add { color: var(--success); background: var(--success-bg); }
.rubric-diff-list, .tool-steps-list { display: grid; gap: 10px; }
.rubric-diff-card, .tool-step-card {
  display: grid;
  gap: 8px;
  padding: 11px 13px;
  border-radius: 9px;
  border: 1px solid var(--border);
  background: var(--surface);
}
.rubric-diff-card--regressed { border-color: color-mix(in srgb, var(--danger) 45%, var(--border)); }
.rubric-diff-card--improved { border-color: color-mix(in srgb, var(--success) 45%, var(--border)); }
.rubric-stmt { font-size: 13px; font-weight: 550; }
.delta-pill {
  display: inline-flex;
  align-items: center;
  padding: 1px 7px;
  border-radius: 999px;
  font-family: var(--mono);
  font-size: 12px;
  font-weight: 600;
}
.delta-pill--improved { color: var(--success); background: var(--success-bg); }
.delta-pill--regressed { color: var(--danger); background: var(--danger-bg); }
.delta-pill--neutral { color: var(--muted); background: var(--subtle); }
</style>