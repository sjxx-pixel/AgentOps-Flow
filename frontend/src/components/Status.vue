<script setup lang="ts">
import { computed } from 'vue'
import { t } from '../i18n'

const props = defineProps<{ value: string }>()
const tone = computed(() => {
  if (['UP', 'ACTIVE', 'SUCCEEDED', 'PASS', 'COMPLETED', 'HEALTHY', 'ROLLED_BACK', 'ONLINE'].includes(props.value)) return 'good'
  if (['DOWN', 'FAILED', 'FAIL', 'ERROR', 'GATE_BLOCKED', 'SYNC_ERROR', 'OFFLINE', 'REVOKED', 'UNHEALTHY'].includes(props.value)) return 'bad'
  if (['WARNING', 'PENDING_APPROVAL', 'DEGRADED', 'WAIVED', 'NEEDS_CONFIRMATION', 'PARTIAL', 'PENDING_PAIRING'].includes(props.value)) return 'attention'
  if (['RUNNING', 'STARTING', 'STOPPING', 'TRIGGERING', 'QUEUED', 'GATE_EVALUATING', 'ACQUIRING_LOCK', 'DEPLOYING', 'VERIFYING_HEALTH', 'ROLLING_BACK'].includes(props.value)) return 'pending'
  return 'neutral'
})
</script>

<template><span class="status" :class="tone">{{ t(value) }}</span></template>

<style scoped>
.status {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  width: fit-content;
  max-width: 100%;
  padding: 4px 9px;
  border-radius: 7px;
  background: var(--subtle);
  color: var(--muted);
  font-size: 12px;
  font-weight: 600;
  line-height: 1.35;
  white-space: nowrap;
  flex-shrink: 0;
  vertical-align: middle;
}

.status::before {
  content: "";
  width: 6px;
  height: 6px;
  flex: none;
  border-radius: 50%;
  background: currentcolor;
}

.good { color: var(--success); background: var(--success-bg); }
.bad { color: var(--danger); background: var(--danger-bg); }
.pending { color: var(--accent); background: var(--active); }
.attention { color: var(--warning); background: var(--warning-bg); }
</style>
