<script setup lang="ts">
import { computed } from 'vue'
import { ExternalLink } from 'lucide-vue-next'
import type { HistoricalObservationEvidence } from '../flywheelContracts'
import { t } from '../i18n'

const props = defineProps<{
  evidence?: HistoricalObservationEvidence | null
  compact?: boolean
}>()

const traceLabel = computed(() =>
  props.evidence?.trace_id
  || props.evidence?.langfuse_trace_id
  || props.evidence?.failure_record_id
  || '',
)

const hasObservationPayload = computed(() => {
  const ev = props.evidence
  if (!ev) return false
  return Boolean(
    traceLabel.value
    || ev.observed_output !== undefined
    || ev.observed_tools?.length
    || ev.retrieved_contexts?.length
    || ev.failure_summary,
  )
})

function formatShortJson(val: unknown): string {
  if (val === undefined || val === null) return '—'
  if (typeof val === 'string') return val
  try {
    return JSON.stringify(val, null, 2)
  } catch {
    return String(val)
  }
}
</script>

<template>
  <div v-if="hasObservationPayload && evidence" class="obs-box" :class="{ compact }">
    <div class="badge-row obs-head">
      <strong class="meta">{{ t('Observation Evidence (T4/T5 — Not Ground Truth)') }}</strong>
      <el-tag v-if="evidence.source_format" size="small" type="info" effect="plain">
        {{ t(evidence.source_format) }}
      </el-tag>
      <el-tag v-if="evidence.status" size="small" :type="evidence.status === 'OK' ? 'success' : 'danger'" effect="plain">
        {{ t(evidence.status) }}
      </el-tag>
      <code v-if="traceLabel" class="meta">{{ traceLabel }}</code>
      <a
        v-if="evidence.external_trace_url"
        class="trace-link"
        :href="evidence.external_trace_url"
        target="_blank"
        rel="noopener noreferrer"
      >{{ t('View Trace') }}<ExternalLink :size="11" /></a>
      <span v-if="evidence.score != null" class="meta">{{ t('Score') }}: {{ evidence.score }}</span>
      <span v-if="evidence.latency_ms != null" class="meta">{{ evidence.latency_ms }} ms</span>
    </div>

    <p v-if="evidence.failure_summary" class="meta obs-summary">
      <strong>{{ t('Failure Signal') }}:</strong> {{ evidence.failure_summary }}
    </p>

    <div class="obs-grid">
      <div v-if="evidence.observed_output !== undefined && evidence.observed_output !== null">
        <div class="meta"><strong>{{ t('Observed Output (T5)') }}</strong></div>
        <pre class="obs-code">{{ formatShortJson(evidence.observed_output) }}</pre>
      </div>
      <div v-if="evidence.observed_tools?.length">
        <div class="meta"><strong>{{ t('Observed Tool Calls') }} ({{ evidence.observed_tools.length }})</strong></div>
        <pre class="obs-code">{{ formatShortJson(evidence.observed_tools) }}</pre>
      </div>
      <div v-if="evidence.retrieved_contexts?.length">
        <div class="meta"><strong>{{ t('Retrieved Contexts (T4)') }} ({{ evidence.retrieved_contexts.length }})</strong></div>
        <pre class="obs-code">{{ formatShortJson(evidence.retrieved_contexts) }}</pre>
      </div>
    </div>
  </div>
</template>

<style scoped>
.obs-box {
  display: grid;
  gap: 6px;
  padding: 8px 10px;
  border-radius: 8px;
  background: var(--subtle);
  border: 1px dashed var(--el-color-warning-light-3, var(--border));
}
.obs-box.compact { padding: 7px 9px; }
.obs-head { align-items: center; }
.obs-summary { margin: 0; color: var(--el-color-danger); }
.obs-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 8px; }
.obs-code {
  margin: 3px 0 0;
  padding: 6px 8px;
  border-radius: 6px;
  background: var(--surface);
  border: 1px solid var(--border);
  font-size: 11.5px;
  max-height: 110px;
  overflow: auto;
  scrollbar-width: thin;
  white-space: pre-wrap;
  word-break: break-word;
}
.trace-link {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  font-size: 12px;
  color: var(--accent);
  text-decoration: none;
}
.trace-link:hover { text-decoration: underline; }
</style>
