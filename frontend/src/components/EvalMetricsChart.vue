<script setup lang="ts">
import { BarChart } from 'echarts/charts'
import { GridComponent, TooltipComponent } from 'echarts/components'
import { init, use } from 'echarts/core'
import { CanvasRenderer } from 'echarts/renderers'
import { computed, ref, watchEffect } from 'vue'
import type { Measurements } from '../contracts'
import { dark, t } from '../i18n'

use([BarChart, GridComponent, TooltipComponent, CanvasRenderer])
const props = defineProps<{ metrics: Measurements | null }>()
const element = ref<HTMLElement>()
const measured = computed(() => Object.entries(props.metrics ?? {}).flatMap(([key, value]) =>
  value !== null && String(value).trim() !== '' && Number.isFinite(Number(value)) ? [[key, Number(value)] as const] : [],
))
watchEffect(cleanup => {
  if (!element.value || !measured.value.length) return
  const chart = init(element.value, dark.value ? 'dark' : undefined)
  chart.setOption({
    color: [dark.value ? '#86a6ff' : '#4167ed'],
    animation: !window.matchMedia?.('(prefers-reduced-motion: reduce)').matches,
    animationDuration: 260,
    backgroundColor: 'transparent',
    grid: { top: 16, bottom: 36, left: 16, right: 24, containLabel: true },
    tooltip: { trigger: 'axis', renderMode: 'richText' },
    xAxis: { type: 'value' },
    yAxis: { type: 'category', data: measured.value.map(([key]) => key), inverse: true },
    series: [{ type: 'bar', barMaxWidth: 16, itemStyle: { borderRadius: [0, 4, 4, 0] }, data: measured.value.map(([, value]) => value) }],
  })
  const observer = new ResizeObserver(() => chart.resize())
  observer.observe(element.value)
  cleanup(() => { observer.disconnect(); chart.dispose() })
}, { flush: 'post' })
</script>

<template>
  <div v-if="measured.length" ref="element" role="img" :aria-label="t('Aggregate Metrics')" :style="{ height: Math.max(140, measured.length * 30 + 55) + 'px' }" />
</template>
