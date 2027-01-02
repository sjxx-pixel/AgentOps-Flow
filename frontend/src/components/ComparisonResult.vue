<script setup lang="ts">
import { ElTable, ElTableColumn } from 'element-plus'
import { BarChart } from 'echarts/charts'
import { GridComponent, LegendComponent, TooltipComponent } from 'echarts/components'
import { init, use } from 'echarts/core'
import { CanvasRenderer } from 'echarts/renderers'
import { computed, ref, watchEffect } from 'vue'
import { classifyDeltaPolarity, formatSignedDelta } from '../caseDiff'
import type { ComparisonMetric, EvalComparison } from '../contracts'
import { dark, number, t } from '../i18n'
import Status from './Status.vue'

use([BarChart, GridComponent, LegendComponent, TooltipComponent, CanvasRenderer])
const MetricCol = ElTableColumn<ComparisonMetric>
const props = defineProps<{ comparison: EvalComparison }>()
const qualityChartEl = ref<HTMLElement>()
const resourceChartEl = ref<HTMLElement>()
const tone = { DIRECT: 'success', LIMITED: 'warning', INCOMPATIBLE: 'error' } as const
const descriptions = {
  DIRECT: 'Dataset content and evaluator configuration match.',
  LIMITED: 'Dataset hashes match. Evaluator configuration differs. Deltas are unavailable.',
  INCOMPATIBLE: 'Dataset versions differ. Score differences cannot establish capability gains or losses.',
}
const RESOURCE_METRIC_NAMES = new Set([
  'p95_latency_ms',
  'p50_latency_ms',
  'prompt_tokens',
  'completion_tokens',
  'estimated_cost_usd',
  'duration_ms',
])
function isResourceMetric(metric: ComparisonMetric): boolean {
  if (RESOURCE_METRIC_NAMES.has(metric.name)) return true
  if (/(latency|_ms|tokens|cost_usd)$/i.test(metric.name)) return true
  const vals = [metric.base, metric.target].filter(v => v != null).map(Number).filter(Number.isFinite)
  return vals.some(v => Math.abs(v) > 1.0001)
}
function higherIsBetter(metric: ComparisonMetric): boolean {
  const meta = props.comparison.metric_metadata?.[metric.name]
  if (meta !== undefined) return meta.higher_is_better
  return !isResourceMetric(metric)
}
const measured = computed(() => props.comparison.metrics.filter(metric => metric.base != null || metric.target != null))
const qualityMetrics = computed(() => measured.value.filter(metric => !isResourceMetric(metric)))
const resourceMetrics = computed(() => measured.value.filter(metric => isResourceMetric(metric)))
const gateRules = computed(() => props.comparison.gate_attribution?.rules ?? [])
const metricLabel = (name: string) => t(({
  p50_latency_ms: 'P50 Latency (ms)',
  p95_latency_ms: 'P95 Latency (ms)',
  estimated_cost_usd: 'Cost (USD)',
  prompt_tokens: 'Prompt Tokens',
  completion_tokens: 'Completion Tokens',
} as Record<string, string>)[name] ?? name)
function mountBarChart(el: HTMLElement, metrics: ComparisonMetric[], boundedUnit: boolean) {
  const chart = init(el, dark.value ? 'dark' : undefined)
  const seriesNames = [t('Base'), t('Target')]
  chart.setOption({
    color: dark.value ? ['#7b8da9', '#86a6ff'] : ['#a5b5ce', '#4167ed'],
    animation: !window.matchMedia?.('(prefers-reduced-motion: reduce)').matches,
    animationDuration: 260,
    backgroundColor: 'transparent', legend: { data: seriesNames },
    grid: { top: 40, left: '4%', right: '5%', bottom: 36, containLabel: true },
    tooltip: { trigger: 'axis', renderMode: 'richText' },
    xAxis: boundedUnit ? { type: 'value', min: 0, max: 1 } : { type: 'value' },
    yAxis: { type: 'category', inverse: true, data: metrics.map(metric => metricLabel(metric.name)) },
    series: (['base', 'target'] as const).map((key, index) => ({
      name: seriesNames[index], type: 'bar', barMaxWidth: 16, itemStyle: { borderRadius: [0, 4, 4, 0] },
      data: metrics.map(metric => metric[key] == null ? null : Number(metric[key])),
    })),
  })
  const resize = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(() => chart.resize()) : undefined
  resize?.observe(el)
  return () => { resize?.disconnect(); chart.dispose() }
}
watchEffect(cleanup => {
  if (!qualityChartEl.value || !qualityMetrics.value.length) return
  cleanup(mountBarChart(qualityChartEl.value, qualityMetrics.value, true))
}, { flush: 'post' })
watchEffect(cleanup => {
  if (!resourceChartEl.value || !resourceMetrics.value.length) return
  cleanup(mountBarChart(resourceChartEl.value, resourceMetrics.value, false))
}, { flush: 'post' })
</script>

<template>
  <section class="panel">
    <el-alert :type="tone[comparison.comparability]" :closable="false" show-icon
      :title="t(comparison.comparability) + ' · ' + t(descriptions[comparison.comparability])">
      <span v-if="comparison.reason">{{ comparison.reason }}</span>
    </el-alert>
    <div v-if="comparison.gate_attribution && comparison.gate_attribution.source !== 'NONE' && gateRules.length"
      class="gate-summary-strip section-gap" data-testid="comparison-gate-summary">
      <div class="badge-row">
        <strong>{{ t('Quality Gate Impact') }}</strong>
        <el-tag size="small" effect="plain" type="info">
          {{ comparison.gate_attribution.source === 'RECORDED_DECISION' ? t('Recorded Gate Decision') : t('Active Policy Preview') }}
          <template v-if="comparison.gate_attribution.policy_revision != null"> · rev {{ comparison.gate_attribution.policy_revision }}</template>
        </el-tag>
        <Status v-if="comparison.gate_attribution.verdict" :value="comparison.gate_attribution.verdict" />
        <el-tag v-if="!comparison.gate_attribution.policy_enabled" size="small" type="info" effect="plain">{{ t('Policy Disabled') }}</el-tag>
      </div>
      <div class="badge-row gate-rule-chips">
        <el-tag
          v-for="rule in gateRules"
          :key="rule.id"
          size="small"
          effect="plain"
          :type="rule.outcome === 'FAIL' || rule.outcome === 'ERROR' ? 'danger' : rule.outcome === 'WARNING' ? 'warning' : rule.outcome === 'PASS' ? 'success' : 'info'"
        >
          <code>{{ rule.id }}</code> · {{ metricLabel(rule.metric) }} {{ rule.comparison }} {{ number(rule.threshold) }} → {{ t(rule.outcome) }}
        </el-tag>
      </div>
    </div>
    <div v-if="qualityMetrics.length || resourceMetrics.length" class="split-charts section-gap">
      <div v-if="qualityMetrics.length" class="chart-card" data-testid="comparison-quality-chart">
        <h3>{{ t('Quality Metrics (0–1)') }}</h3>
        <div ref="qualityChartEl" role="img" :aria-label="t('Quality Metrics (0–1)')"
          :style="{ height: Math.max(180, qualityMetrics.length * 42 + 70) + 'px' }" />
      </div>
      <div v-if="resourceMetrics.length" class="chart-card" data-testid="comparison-resource-chart">
        <h3>{{ t('Resource & Latency Metrics') }}</h3>
        <div ref="resourceChartEl" role="img" :aria-label="t('Resource & Latency Metrics')"
          :style="{ height: Math.max(180, resourceMetrics.length * 42 + 70) + 'px' }" />
      </div>
    </div>
    <el-table :data="comparison.metrics" size="small">
      <MetricCol :label="t('Metric')"><template #default="{ row }">{{ metricLabel(row.name) }}</template></MetricCol>
      <MetricCol :label="t('Base')"><template #default="{ row }">{{ number(row.base) }}</template></MetricCol>
      <MetricCol :label="t('Target')"><template #default="{ row }">{{ number(row.target) }}</template></MetricCol>
      <MetricCol v-if="comparison.comparability === 'DIRECT'" :label="t('Delta')">
        <template #default="{ row }">
          <span v-if="row.base == null || row.target == null || row.delta == null">—</span>
          <span v-else class="delta-pill" :class="'delta-pill--' + classifyDeltaPolarity(row.delta, higherIsBetter(row))">
            {{ formatSignedDelta(row.delta, 6) }}
          </span>
        </template>
      </MetricCol>
    </el-table>
  </section>
</template>

<style scoped>
.split-charts { display: grid; gap: 16px; }
.chart-card h3 { margin: 0 0 6px; font-size: 13.5px; color: var(--muted); }
.gate-summary-strip {
  display: grid;
  gap: 8px;
  padding: 12px 14px;
  border-radius: 10px;
  border: 1px solid var(--border);
  background: var(--subtle);
}
.gate-rule-chips { gap: 6px; }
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
@media (width >= 1040px) {
  .split-charts:has(> :nth-child(2)) { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
</style>