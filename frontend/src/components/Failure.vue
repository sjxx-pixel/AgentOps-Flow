<script setup lang="ts">
import { computed, watch } from 'vue'
import { Wrench } from 'lucide-vue-next'
import type { ApiError } from '../api'
import { formatApiError } from '../errorFormat'
import { t } from '../i18n'
import { openTroubleshoot, type TroubleshootSource } from '../troubleshoot'

const props = withDefaults(
  defineProps<{
    error?: ApiError
    source?: TroubleshootSource
    projectId?: string
    context?: Record<string, unknown>
    autoPopup?: boolean
  }>(),
  { autoPopup: true },
)

const formatted = computed(() => formatApiError(props.error))

function triggerTroubleshoot(auto: boolean) {
  const fmt = formatted.value
  if (!fmt) return
  openTroubleshoot(
    {
      title: fmt.title,
      detail: fmt.detail,
      code: fmt.code,
      correlationId: fmt.correlationId,
      cause: fmt.cause,
      steps: fmt.steps,
      quickAction: fmt.quickAction,
      source: props.source ?? 'api',
      projectId: props.projectId,
      context: props.context,
    },
    { auto },
  )
}

watch(
  formatted,
  (val) => {
    if (val && props.autoPopup) {
      triggerTroubleshoot(true)
    }
  },
  { immediate: true },
)
</script>
<template>
  <el-alert v-if="formatted" class="failure" type="error" :closable="false" show-icon role="alert">
    <template #title>{{ formatted.title }}</template>
    <p v-if="formatted.detail" class="failure-detail">{{ formatted.detail }}</p>
    <p v-if="formatted.cause" class="failure-cause">{{ formatted.cause }}</p>
    <div class="failure-footer">
      <p v-if="formatted.code || formatted.correlationId" class="failure-meta">
        <span v-if="formatted.code">{{ t('Error Code') }}: <code>{{ formatted.code }}</code></span>
        <span v-if="formatted.code && formatted.correlationId" class="failure-sep">·</span>
        <span v-if="formatted.correlationId">{{ t('Correlation ID') }}: <code>{{ formatted.correlationId }}</code></span>
      </p>
      <el-button
        size="small"
        plain
        type="danger"
        data-testid="open-troubleshoot-btn"
        @click="triggerTroubleshoot(false)"
      >
        <Wrench :size="12" />{{ t('Root Cause & Fix Guide') }}
      </el-button>
    </div>
  </el-alert>
</template>
<style scoped>
.failure-cause { margin: 4px 0 0; font-size: 12.5px; line-height: 1.5; color: var(--text); }
.failure-footer {
  display: flex; align-items: center; justify-content: space-between;
  gap: 8px; flex-wrap: wrap; margin-top: 6px;
}
.failure-footer .failure-meta { margin: 0; }
</style>
