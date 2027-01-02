<script setup lang="ts">
import { ElTable, ElTableColumn } from 'element-plus'
import { ArrowRight, RotateCcw, Search, SlidersHorizontal } from 'lucide-vue-next'
import { computed } from 'vue'
import { classifyDeltaPolarity, formatSignedDelta } from '../caseDiff'
import type {
  CaseDiffRow,
  CaseDiffSortBy,
  CaseDiffSortDir,
  CaseDiffTransitionFilter,
  CaseMetricDiff,
  EvalComparison,
} from '../contracts'
import { number, t } from '../i18n'
import Pager from './Pager.vue'
import Status from './Status.vue'

const CaseRowCol = ElTableColumn<CaseDiffRow>

const props = defineProps<{
  comparison: EvalComparison
  rows: CaseDiffRow[]
  total: number
  page: number
  pageSize: number
  busy: boolean
  transition: CaseDiffTransitionFilter
  criticalOnly: boolean
  gateRuleId: string
  metric: string
  minDelta: string
  maxDelta: string
  search: string
  sortBy: CaseDiffSortBy
  sortDir: CaseDiffSortDir
}>()

const emit = defineEmits<{
  'update:transition': [value: CaseDiffTransitionFilter]
  'update:criticalOnly': [value: boolean]
  'update:gateRuleId': [value: string]
  'update:metric': [value: string]
  'update:minDelta': [value: string]
  'update:maxDelta': [value: string]
  'update:search': [value: string]
  'update:sort': [sortBy: CaseDiffSortBy, sortDir: CaseDiffSortDir]
  'update:page': [page: number]
  reset: []
  inspect: [row: CaseDiffRow]
}>()

const isDirect = computed(() => props.comparison.comparability === 'DIRECT')
const counts = computed(() => props.comparison.transition_counts)
const regressedCount = computed(() =>
  counts.value ? counts.value.pass_to_fail + counts.value.pass_to_error + counts.value.pass_to_unknown : 0)
const improvedCount = computed(() =>
  counts.value ? counts.value.fail_to_pass + counts.value.unknown_to_pass : 0)
const addedRemovedCount = computed(() =>
  counts.value ? counts.value.added_in_target + counts.value.removed_in_target : 0)

const quickFilters = computed(() => {
  const c = counts.value
  const items: {
    key: CaseDiffTransitionFilter
    label: string
    count?: number
    tone: 'neutral' | 'danger' | 'warning' | 'success'
  }[] = [
    { key: 'ALL', label: t('All Cases'), count: c?.total_cases, tone: 'neutral' },
    { key: 'REGRESSED', label: t('All Regressions'), count: c ? regressedCount.value : undefined, tone: 'danger' },
    { key: 'PASS_TO_FAIL', label: 'PASS → FAIL', count: c?.pass_to_fail, tone: 'danger' },
    { key: 'PASS_TO_UNKNOWN', label: 'PASS → UNKNOWN', count: c?.pass_to_unknown, tone: 'warning' },
    { key: 'FAIL_TO_PASS', label: 'FAIL → PASS', count: c?.fail_to_pass, tone: 'success' },
  ]
  if ((c?.pass_to_error ?? 0) > 0) {
    items.splice(3, 0, { key: 'PASS_TO_ERROR', label: 'PASS → ERROR', count: c?.pass_to_error, tone: 'danger' })
  }
  if ((c?.unknown_to_pass ?? 0) > 0) {
    items.push({ key: 'UNKNOWN_TO_PASS', label: 'UNKNOWN → PASS', count: c?.unknown_to_pass, tone: 'success' })
  }
  if (addedRemovedCount.value > 0) {
    items.push({ key: 'ADDED_OR_REMOVED', label: t('Added / Removed'), count: addedRemovedCount.value, tone: 'warning' })
  }
  return items
})

const transitionOptions: { value: CaseDiffTransitionFilter; label: string }[] = [
  { value: 'ALL', label: 'All Transitions' },
  { value: 'REGRESSED', label: 'All Regressions (PASS → Non-PASS)' },
  { value: 'PASS_TO_FAIL', label: 'PASS → FAIL' },
  { value: 'PASS_TO_ERROR', label: 'PASS → ERROR' },
  { value: 'PASS_TO_UNKNOWN', label: 'PASS → UNKNOWN' },
  { value: 'IMPROVED', label: 'All Fixes (Non-PASS → PASS)' },
  { value: 'FAIL_TO_PASS', label: 'FAIL / ERROR → PASS' },
  { value: 'UNKNOWN_TO_PASS', label: 'UNKNOWN → PASS' },
  { value: 'CHANGED', label: 'Any Status Change' },
  { value: 'UNCHANGED', label: 'Unchanged Status' },
  { value: 'ADDED_OR_REMOVED', label: 'Added / Removed Cases' },
]

const selectableMetrics = computed(() => {
  const names = new Set<string>()
  for (const m of props.comparison.metrics) {
    if (!['p95_latency_ms', 'p50_latency_ms', 'prompt_tokens', 'completion_tokens', 'estimated_cost_usd'].includes(m.name)) {
      names.add(m.name)
    }
  }
  for (const row of props.rows) {
    for (const m of row.metrics) names.add(m.name)
  }
  return [...names].sort()
})

const gateRules = computed(() => props.comparison.gate_attribution?.rules ?? [])

const sortComposite = computed({
  get: () => `${props.sortBy}:${props.sortDir}`,
  set: (raw: string) => {
    const [by, dir] = raw.split(':') as [CaseDiffSortBy, CaseDiffSortDir]
    emit('update:sort', by || 'regression_first', dir || 'asc')
  },
})

const hasActiveFilters = computed(() =>
  props.transition !== 'ALL'
  || props.criticalOnly
  || Boolean(props.gateRuleId)
  || Boolean(props.metric)
  || Boolean(props.minDelta)
  || Boolean(props.maxDelta)
  || Boolean(props.search.trim())
  || props.sortBy !== 'regression_first',
)

function toggleCriticalRegressions() {
  if (props.transition === 'REGRESSED' && props.criticalOnly) {
    emit('update:transition', 'ALL')
    emit('update:criticalOnly', false)
  } else {
    emit('update:transition', 'REGRESSED')
    emit('update:criticalOnly', true)
  }
}

function primaryMetricForRow(row: CaseDiffRow): CaseMetricDiff | undefined {
  if (props.metric) {
    return row.metrics.find(m => m.name === props.metric)
  }
  if (!row.metrics.length) return undefined
  const withDelta = row.metrics.filter(m => m.delta !== null)
  if (withDelta.length) {
    return [...withDelta].sort((a, b) => {
      const aReg = classifyDeltaPolarity(a.delta, a.higher_is_better) === 'regressed' ? 0 : 1
      const bReg = classifyDeltaPolarity(b.delta, b.higher_is_better) === 'regressed' ? 0 : 1
      if (aReg !== bReg) return aReg - bReg
      return Math.abs(Number(b.delta)) - Math.abs(Number(a.delta))
    })[0]
  }
  return row.metrics[0]
}

function rubricFlipSummary(row: CaseDiffRow) {
  if (!row.rubric_diffs.length) return null
  const p2f = row.rubric_diffs.filter(r => r.flip_kind === 'PASS_TO_FAIL').length
  const f2p = row.rubric_diffs.filter(r => r.flip_kind === 'FAIL_TO_PASS').length
  const passed = row.rubric_diffs.filter(r => r.target_passed === true).length
  return { total: row.rubric_diffs.length, p2f, f2p, passed }
}

function transitionTone(kind: string): 'danger' | 'warning' | 'success' | 'info' {
  if (kind === 'PASS_TO_FAIL' || kind === 'PASS_TO_ERROR') return 'danger'
  if (kind === 'PASS_TO_UNKNOWN' || kind === 'ADDED_IN_TARGET' || kind === 'REMOVED_IN_TARGET') return 'warning'
  if (kind === 'FAIL_TO_PASS' || kind === 'UNKNOWN_TO_PASS') return 'success'
  return 'info'
}
</script>

<template>
  <section class="panel case-diff-workbench" data-testid="case-diff-workbench">
    <div class="section-head">
      <div>
        <h2>{{ t('Case-by-Case Diff Workbench') }}</h2>
        <p class="meta">
          {{ t('Filter status flips, sort by per-case metric or latency deltas, and click any case to inspect side-by-side output, rubric, trajectory, and gate attribution diffs.') }}
        </p>
      </div>
      <div class="badge-row">
        <span v-if="improvedCount > 0" class="summary-stat summary-stat--ok">
          +{{ improvedCount }} {{ t('Fixed') }}
        </span>
        <span v-if="regressedCount > 0" class="summary-stat summary-stat--bad">
          -{{ regressedCount }} {{ t('Regressed') }}
        </span>
        <el-button v-if="hasActiveFilters" size="small" plain data-testid="case-diff-reset-btn" @click="emit('reset')">
          <RotateCcw :size="13" />{{ t('Reset Filters') }}
        </el-button>
      </div>
    </div>

    <div class="quick-filter-strip" role="group" :aria-label="t('Status Flip Quick Filters')" data-testid="transition-quick-filters">
      <button
        v-for="chip in quickFilters"
        :key="chip.key"
        type="button"
        class="quick-chip"
        :class="['quick-chip--' + chip.tone, { 'is-active': transition === chip.key && !(chip.key === 'REGRESSED' && criticalOnly) }]"
        :aria-pressed="transition === chip.key && !(chip.key === 'REGRESSED' && criticalOnly)"
        :data-testid="'quick-filter-' + chip.key"
        @click="emit('update:criticalOnly', false); emit('update:transition', chip.key)"
      >
        <span>{{ chip.label }}</span>
        <span v-if="chip.count !== undefined" class="quick-chip-count">{{ chip.count }}</span>
      </button>
      <button
        v-if="counts"
        type="button"
        class="quick-chip quick-chip--danger"
        :class="{ 'is-active': transition === 'REGRESSED' && criticalOnly }"
        :aria-pressed="transition === 'REGRESSED' && criticalOnly"
        data-testid="quick-filter-CRITICAL_REGRESSIONS"
        @click="toggleCriticalRegressions"
      >
        <span>{{ t('Critical Regressions') }}</span>
        <span class="quick-chip-count">{{ counts.critical_regressions }}</span>
      </button>
    </div>

    <el-alert
      v-if="!isDirect"
      type="warning"
      :closable="false"
      show-icon
      class="workbench-alert"
      data-testid="case-diff-non-direct-notice"
      :title="t('Non-DIRECT comparability: status flips, outputs, rubrics, and trajectories are compared side-by-side, while numeric score deltas are withheld.')"
    />

    <div class="filters workbench-filters">
      <el-input
        :model-value="search"
        clearable
        :placeholder="t('Search case key or category...')"
        data-testid="case-diff-search"
        class="filter-search"
        @update:model-value="emit('update:search', String($event ?? ''))"
      >
        <template #prefix><Search :size="15" /></template>
      </el-input>

      <el-select
        :model-value="transition"
        data-testid="case-diff-transition-select"
        :aria-label="t('Status Flip')"
        class="filter-select"
        @update:model-value="emit('update:transition', $event)"
      >
        <el-option v-for="opt in transitionOptions" :key="opt.value" :value="opt.value" :label="t(opt.label)" />
      </el-select>

      <el-select
        :model-value="metric"
        clearable
        :placeholder="t('Focus Metric')"
        data-testid="case-diff-metric-select"
        :aria-label="t('Focus Metric')"
        class="filter-select"
        @update:model-value="emit('update:metric', String($event ?? ''))"
      >
        <el-option v-for="m in selectableMetrics" :key="m" :value="m" :label="t(m)" />
      </el-select>

      <el-input
        v-if="isDirect && metric"
        :model-value="minDelta"
        clearable
        :placeholder="t('Min Δ')"
        data-testid="case-diff-min-delta"
        class="filter-delta"
        @update:model-value="emit('update:minDelta', String($event ?? ''))"
      />
      <el-input
        v-if="isDirect && metric"
        :model-value="maxDelta"
        clearable
        :placeholder="t('Max Δ')"
        data-testid="case-diff-max-delta"
        class="filter-delta"
        @update:model-value="emit('update:maxDelta', String($event ?? ''))"
      />

      <el-select
        v-if="gateRules.length || comparison.gate_attribution?.policy_enabled"
        :model-value="gateRuleId"
        clearable
        :placeholder="t('Gate Rule Attribution')"
        data-testid="case-diff-gate-filter"
        :aria-label="t('Gate Rule Attribution')"
        class="filter-select"
        @update:model-value="emit('update:gateRuleId', String($event ?? ''))"
      >
        <el-option value="__ANY__" :label="t('Any Gate Breach')" />
        <el-option
          v-for="rule in gateRules"
          :key="rule.id"
          :value="rule.id"
          :label="`${rule.id} (${rule.metric} · ${t(rule.outcome)})`"
        />
      </el-select>

      <el-select
        v-model="sortComposite"
        data-testid="case-diff-sort-select"
        :aria-label="t('Sort Cases')"
        class="filter-sort"
      >
        <template #prefix><SlidersHorizontal :size="14" /></template>
        <el-option value="regression_first:asc" :label="t('Sort: Regressions First')" />
        <el-option v-if="isDirect && metric" value="metric_delta:asc" :label="`${t('Sort: Metric Δ (Lowest First)')} · ${t(metric)}`" />
        <el-option v-if="isDirect && metric" value="metric_delta:desc" :label="`${t('Sort: Metric Δ (Highest First)')} · ${t(metric)}`" />
        <el-option v-if="isDirect" value="latency_delta:desc" :label="t('Sort: Latency Δ (Slowest First)')" />
        <el-option v-if="isDirect" value="latency_delta:asc" :label="t('Sort: Latency Δ (Fastest First)')" />
        <el-option v-if="isDirect" value="tokens_delta:desc" :label="t('Sort: Tokens Δ (Highest First)')" />
        <el-option v-if="isDirect" value="cost_delta:desc" :label="t('Sort: Cost Δ (Highest First)')" />
        <el-option value="case_key:asc" :label="t('Sort: Case Key (A–Z)')" />
      </el-select>

      <el-checkbox
        :model-value="criticalOnly"
        data-testid="case-diff-critical-only"
        @update:model-value="emit('update:criticalOnly', $event === true)"
      >
        {{ t('Critical Only') }}
      </el-checkbox>
    </div>

    <el-table
      v-loading="busy"
      :data="rows"
      row-key="case_key"
      size="small"
      class="case-diff-table"
      data-testid="case-diff-table"
      @row-click="emit('inspect', $event)"
    >
      <CaseRowCol :label="t('Case')" min-width="175">
        <template #default="{ row }">
          <div class="case-cell">
            <div class="badge-row">
              <code class="case-key-code">{{ row.case_key }}</code>
              <el-tag v-if="row.is_critical" size="small" type="danger" effect="plain">{{ t('Critical') }}</el-tag>
              <el-tag v-if="row.pairing_status !== 'MATCHED'" size="small" type="warning" effect="plain">
                {{ t(row.pairing_status) }}
              </el-tag>
            </div>
            <div class="badge-row case-submeta">
              <span class="meta">{{ row.category }}</span>
              <span v-if="row.output_changed === true" class="micro-pill">{{ t('Output Changed') }}</span>
            </div>
          </div>
        </template>
      </CaseRowCol>

      <CaseRowCol :label="t('Status Flip')" min-width="145">
        <template #default="{ row }">
          <div class="status-flip-cell" :data-testid="'status-flip-' + row.case_key">
            <Status v-if="row.base_status" :value="row.base_status" />
            <span v-else class="meta">—</span>
            <ArrowRight :size="14" class="flip-arrow" :class="'flip-arrow--' + transitionTone(row.transition_kind)" />
            <Status v-if="row.target_status" :value="row.target_status" />
            <span v-else class="meta">—</span>
          </div>
        </template>
      </CaseRowCol>

      <CaseRowCol :label="metric ? `${t('Metric')} · ${t(metric)}` : t('Key Metric Δ')" min-width="165">
        <template #default="{ row }">
          <template v-if="primaryMetricForRow(row)">
            <div class="metric-diff-cell">
              <span v-if="!metric" class="metric-mini-name">{{ t(primaryMetricForRow(row)!.name) }}</span>
              <div class="badge-row">
                <span class="mono-pair">
                  {{ number(primaryMetricForRow(row)!.base) }} → {{ number(primaryMetricForRow(row)!.target) }}
                </span>
                <span
                  v-if="primaryMetricForRow(row)!.delta !== null"
                  class="delta-badge"
                  :class="'delta-badge--' + classifyDeltaPolarity(primaryMetricForRow(row)!.delta, primaryMetricForRow(row)!.higher_is_better)"
                >
                  {{ formatSignedDelta(primaryMetricForRow(row)!.delta) }}
                </span>
              </div>
            </div>
          </template>
          <span v-else class="meta">—</span>
        </template>
      </CaseRowCol>

      <CaseRowCol :label="t('Rubrics & Trajectory')" min-width="145">
        <template #default="{ row }">
          <div class="badge-row">
            <template v-if="rubricFlipSummary(row)">
              <el-tag
                v-if="rubricFlipSummary(row)!.p2f > 0"
                size="small"
                type="danger"
                effect="plain"
              >
                {{ t('Rubric') }}: -{{ rubricFlipSummary(row)!.p2f }} FAIL
              </el-tag>
              <el-tag
                v-else-if="rubricFlipSummary(row)!.f2p > 0"
                size="small"
                type="success"
                effect="plain"
              >
                {{ t('Rubric') }}: +{{ rubricFlipSummary(row)!.f2p }} PASS
              </el-tag>
              <el-tag v-else size="small" type="info" effect="plain">
                {{ t('Rubric') }}: {{ rubricFlipSummary(row)!.passed }}/{{ rubricFlipSummary(row)!.total }}
              </el-tag>
            </template>
            <el-tag
              v-if="row.tools_diff.changed"
              size="small"
              type="warning"
              effect="plain"
            >
              {{ t('Tools Δ') }}<template v-if="row.tools_diff.steps_delta !== null && row.tools_diff.steps_delta !== 0"> ({{ formatSignedDelta(row.tools_diff.steps_delta, 0) }} {{ t('steps') }})</template>
            </el-tag>
            <span v-if="!rubricFlipSummary(row) && !row.tools_diff.changed" class="meta">—</span>
          </div>
        </template>
      </CaseRowCol>

      <CaseRowCol :label="t('Latency / Tokens')" min-width="140">
        <template #default="{ row }">
          <div class="telemetry-cell">
            <div v-if="row.resources.latency_ms.base !== null || row.resources.latency_ms.target !== null" class="badge-row">
              <span class="mono-pair">{{ number(row.resources.latency_ms.target ?? row.resources.latency_ms.base) }} ms</span>
              <span
                v-if="row.resources.latency_ms.delta !== null"
                class="delta-badge"
                :class="'delta-badge--' + classifyDeltaPolarity(row.resources.latency_ms.delta, false)"
              >
                {{ formatSignedDelta(row.resources.latency_ms.delta, 0) }}ms
              </span>
            </div>
            <div v-if="row.resources.tokens.base !== null || row.resources.tokens.target !== null" class="meta mono-pair">
              {{ row.resources.tokens.base ?? '—' }} → {{ row.resources.tokens.target ?? '—' }} tok
              <template v-if="row.resources.tokens.delta !== null">({{ formatSignedDelta(row.resources.tokens.delta, 0) }})</template>
            </div>
            <span
              v-if="row.resources.latency_ms.base === null && row.resources.latency_ms.target === null && row.resources.tokens.base === null && row.resources.tokens.target === null"
              class="meta"
            >—</span>
          </div>
        </template>
      </CaseRowCol>

      <CaseRowCol :label="t('Gate Impact')" min-width="130">
        <template #default="{ row }">
          <div v-if="row.gate_attributions.length" class="badge-row">
            <el-tag
              v-for="attr in row.gate_attributions"
              :key="attr.rule_id + attr.attribution_reason"
              size="small"
              :type="attr.severity === 'BLOCK' ? 'danger' : 'warning'"
              effect="plain"
            >
              {{ attr.rule_id === '__unknown_required__' ? t('Required UNKNOWN') : attr.rule_id }}
            </el-tag>
          </div>
          <span v-else class="meta">—</span>
        </template>
      </CaseRowCol>

      <CaseRowCol :label="t('Action')" width="110" fixed="right" align="right">
        <template #default="{ row }">
          <el-button
            size="small"
            type="primary"
            plain
            :data-testid="'inspect-case-diff-' + row.case_key"
            @click.stop="emit('inspect', row)"
          >
            {{ t('Inspect Diff') }}
          </el-button>
        </template>
      </CaseRowCol>
    </el-table>

    <Pager v-if="total > 0" :page="page" :size="pageSize" :total="total" @change="emit('update:page', $event)" />
  </section>
</template>

<style scoped>
.case-diff-workbench { display: grid; gap: 16px; }
.case-diff-workbench > .section-head { margin-bottom: 0; }
.quick-filter-strip {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.quick-chip {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  min-height: 32px;
  padding: 4px 11px;
  border-radius: 999px;
  border: 1px solid var(--border);
  background: var(--subtle);
  color: var(--text);
  font-size: 12.5px;
  font-weight: 550;
  transition: border-color .15s, background-color .15s, color .15s;
}
.quick-chip:hover { border-color: var(--outline); background: var(--active); }
.quick-chip.is-active {
  background: var(--active);
  border-color: var(--accent);
  color: var(--accent);
}
.quick-chip--danger.is-active {
  background: var(--danger-bg);
  border-color: var(--danger);
  color: var(--danger);
}
.quick-chip--warning.is-active {
  background: var(--warning-bg);
  border-color: var(--warning);
  color: var(--warning);
}
.quick-chip--success.is-active {
  background: var(--success-bg);
  border-color: var(--success);
  color: var(--success);
}
.quick-chip-count {
  display: inline-grid;
  place-items: center;
  min-width: 20px;
  height: 19px;
  padding: 0 6px;
  border-radius: 999px;
  background: var(--surface);
  font-family: var(--mono);
  font-size: 11.5px;
  font-weight: 650;
}
.summary-stat {
  font-size: 12.5px;
  font-weight: 650;
  padding: 3px 9px;
  border-radius: 999px;
}
.summary-stat--ok { color: var(--success); background: var(--success-bg); }
.summary-stat--bad { color: var(--danger); background: var(--danger-bg); }
.workbench-filters { gap: 10px; }
.workbench-filters > .filter-search { width: min(240px, 100%); }
.workbench-filters > .filter-select { width: min(205px, 100%); }
.workbench-filters > .filter-sort { width: min(235px, 100%); }
.workbench-filters > .filter-delta { width: 104px; }
.case-diff-table :deep(.el-table__row) { cursor: pointer; }
.case-cell { display: grid; gap: 3px; }
.case-key-code { font-weight: 600; color: var(--ink); }
.case-submeta { gap: 6px; }
.micro-pill {
  font-size: 11px;
  padding: 0 6px;
  border-radius: 4px;
  background: var(--active);
  color: var(--accent);
  font-weight: 550;
}
.status-flip-cell {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.flip-arrow { color: var(--muted); }
.flip-arrow--danger { color: var(--danger); }
.flip-arrow--warning { color: var(--warning); }
.flip-arrow--success { color: var(--success); }
.metric-diff-cell { display: grid; gap: 2px; }
.metric-mini-name { font-size: 11.5px; color: var(--muted); font-weight: 550; }
.mono-pair { font-family: var(--mono); font-size: 12.5px; }
.telemetry-cell { display: grid; gap: 2px; }
.delta-badge {
  display: inline-flex;
  align-items: center;
  padding: 1px 6px;
  border-radius: 999px;
  font-family: var(--mono);
  font-size: 11.5px;
  font-weight: 650;
}
.delta-badge--improved { color: var(--success); background: var(--success-bg); }
.delta-badge--regressed { color: var(--danger); background: var(--danger-bg); }
.delta-badge--neutral { color: var(--muted); background: var(--subtle); }
</style>