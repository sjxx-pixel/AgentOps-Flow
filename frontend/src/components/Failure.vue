<script setup lang="ts">
import { computed } from 'vue'
import type { ApiError } from '../api'
import { t } from '../i18n'

const props = defineProps<{ error?: ApiError }>()

const translatedCode = computed(() => {
  if (!props.error?.code) return ''
  const localized = t(props.error.code)
  return localized !== props.error.code ? localized : ''
})

const conflictSummary = computed(() => {
  const details = props.error?.details
  if (!details || !Array.isArray(details.conflicts)) return ''
  const names = (details.conflicts as { project_name?: string; project_status?: string; relative_path?: string }[])
    .filter(c => c?.project_name)
    .map(c => `${c.project_name}${c.project_status === 'ARCHIVED' ? ` (${t('ARCHIVED')})` : ''}${c.relative_path ? ` [${c.relative_path}]` : ''}`)
  return names.length ? names.join('、') : ''
})

const headline = computed(() => {
  if (!props.error) return ''
  if (translatedCode.value) {
    return conflictSummary.value
      ? `${translatedCode.value}（${conflictSummary.value}）`
      : translatedCode.value
  }
  return props.error.message || t(
    props.error.code === 'NETWORK_ERROR'
      ? 'Network request failed'
      : props.error.code === 'INVALID_JSON'
        ? 'Enter a valid JSON object.'
        : props.error.code === 'INVALID_CASES'
          ? 'Enter a JSON array or one case object per line.'
          : props.error.code === 'WORKSPACE_REQUIRED'
            ? 'Enter a Workspace ID to sign in.'
            : 'Request failed',
  )
})
</script>
<template>
  <el-alert v-if="error" class="failure" type="error" :closable="false" show-icon role="alert">
    <template #title>{{ error.code }} · {{ headline }}</template>
    <span v-if="error.correlationId">{{ t('Correlation ID') }} <code>{{ error.correlationId }}</code></span>
  </el-alert>
</template>
