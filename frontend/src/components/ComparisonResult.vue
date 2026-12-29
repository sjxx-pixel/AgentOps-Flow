<script setup lang="ts">
import { ElTable, ElTableColumn } from 'element-plus'
import { BarChart } from 'echarts/charts'
import { GridComponent, LegendComponent, TooltipComponent } from 'echarts/components'
import { init, use } from 'echarts/core'
import { CanvasRenderer } from 'echarts/renderers'
import { computed, ref, watchEffect } from 'vue'
import type { ComparisonMetric, EvalComparison } from '../contracts'
import { dark, number, t } from '../i18n'

use([BarChart, GridComponent, LegendComponent, TooltipComponent, CanvasRenderer])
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
const measured = computed(() => props.comparison.metrics.filter(metric => metric.base != null || metric.target != null))
const qualityMetrics = computed(() => measured.value.filter(metric => !isResourceMetric(metric)))
const resourceMetrics = computed(() => measured.value.filter(metric => isResourceMetric(metric)))
const metricLabel = (name: string) => t(({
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
  const resize = new ResizeObserver(() => chart.resize())
  resize.observe(el)
  return () => { resize.disconnect(); chart.dispose() }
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
      <el-table-column :label="t('Metric')"><template #default="{ row }">{{ metricLabel(row.name) }}</template></el-table-column>
      <el-table-column :label="t('Base')"><template #default="{ row }">{{ number(row.base) }}</template></el-table-column>
      <el-table-column :label="t('Target')"><template #default="{ row }">{{ number(row.target) }}</template></el-table-column>
      <el-table-column v-if="comparison.comparability === 'DIRECT'" :label="t('Delta')"><template #default="{ row }">{{ row.base == null || row.target == null ? '—' : number(row.delta) }}</template></el-table-column>
    </el-table>
  </section>
</template>

<style scoped>
.split-charts { display: grid; gap: 16px; }
.chart-card h3 { margin: 0 0 6px; font-size: 13.5px; color: var(--muted); }
@media (width >= 1040px) {
  .split-charts:has(> :nth-child(2)) { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
</style>
