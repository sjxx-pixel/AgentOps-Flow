<script setup lang="ts">
import { ElTable, ElTableColumn } from 'element-plus'
import { BarChart } from 'echarts/charts'
import { GridComponent, LegendComponent, TooltipComponent } from 'echarts/components'
import { init, use } from 'echarts/core'
import { CanvasRenderer } from 'echarts/renderers'
import { computed, ref, watchEffect } from 'vue'
import type { EvalComparison } from '../contracts'
import { dark, number, t } from '../i18n'

use([BarChart, GridComponent, LegendComponent, TooltipComponent, CanvasRenderer])
const props = defineProps<{ comparison: EvalComparison }>()
const chartEl = ref<HTMLElement>()
const tone = { DIRECT: 'success', LIMITED: 'warning', INCOMPATIBLE: 'error' } as const
const descriptions = {
  DIRECT: 'Dataset content and evaluator configuration match.',
  LIMITED: 'Dataset hashes match. Evaluator configuration differs. Deltas are unavailable.',
  INCOMPATIBLE: 'Dataset versions differ. Score differences cannot establish capability gains or losses.',
}
const measured = computed(() => props.comparison.metrics.filter(metric => metric.base != null || metric.target != null))
const metricLabel = (name: string) => t(({ p95_latency_ms: 'P95 Latency (ms)', estimated_cost_usd: 'Cost (USD)' } as Record<string, string>)[name] ?? name)
watchEffect(cleanup => {
  if (!chartEl.value || !measured.value.length) return
  const chart = init(chartEl.value, dark.value ? 'dark' : undefined)
  const metrics = measured.value
  const seriesNames = [t('Base'), t('Target')]
  chart.setOption({
    color: dark.value ? ['#7b8da9', '#86a6ff'] : ['#a5b5ce', '#4167ed'],
    animation: !window.matchMedia?.('(prefers-reduced-motion: reduce)').matches,
    animationDuration: 260,
    backgroundColor: 'transparent', legend: { data: seriesNames },
    grid: { top: 40, left: '4%', right: '5%', bottom: 36, containLabel: true },
    tooltip: { trigger: 'axis', renderMode: 'richText' },
    xAxis: { type: 'value' },
    yAxis: { type: 'category', inverse: true, data: metrics.map(metric => metricLabel(metric.name)) },
    series: (['base', 'target'] as const).map((key, index) => ({
      name: seriesNames[index], type: 'bar', barMaxWidth: 16, itemStyle: { borderRadius: [0, 4, 4, 0] },
      data: metrics.map(metric => metric[key] == null ? null : Number(metric[key])),
    })),
  })
  const resize = new ResizeObserver(() => chart.resize())
  resize.observe(chartEl.value)
  cleanup(() => { resize.disconnect(); chart.dispose() })
}, { flush: 'post' })
</script>

<template>
  <section class="panel">
    <el-alert :type="tone[comparison.comparability]" :closable="false" show-icon
      :title="t(comparison.comparability) + ' · ' + t(descriptions[comparison.comparability])">
      <span v-if="comparison.reason">{{ comparison.reason }}</span>
    </el-alert>
    <div v-if="measured.length" ref="chartEl" role="img" :aria-label="t('Base and Target Metrics')" :style="{ height: Math.max(180, measured.length * 42 + 70) + 'px' }" />
    <el-table :data="comparison.metrics" size="small">
      <el-table-column :label="t('Metric')"><template #default="{ row }">{{ metricLabel(row.name) }}</template></el-table-column>
      <el-table-column :label="t('Base')"><template #default="{ row }">{{ number(row.base) }}</template></el-table-column>
      <el-table-column :label="t('Target')"><template #default="{ row }">{{ number(row.target) }}</template></el-table-column>
      <el-table-column v-if="comparison.comparability === 'DIRECT'" :label="t('Delta')"><template #default="{ row }">{{ row.base == null || row.target == null ? '—' : number(row.delta) }}</template></el-table-column>
    </el-table>
  </section>
</template>
