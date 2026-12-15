<script setup lang="ts">
import { computed } from 'vue'
import { runStatuses, type Run, type RunStatus } from '../contracts'
import { t } from '../i18n'

const props = defineProps<{ runs: Run[] }>()
const selected = defineModel<RunStatus | ''>({ required: true })
const colors: Record<RunStatus, string> = {
  SUCCEEDED: '#20b487', FAILED: '#ef6373', GATE_BLOCKED: '#ee9950', SYNC_ERROR: '#c94565',
  CREATED: '#94a3b8', TRIGGERING: '#78b1ed', QUEUED: '#66bdcd', RUNNING: '#4b75f3',
  GATE_EVALUATING: '#9978ee', WAIVED: '#c08b38', ABORTED: '#8190a7',
}
const slices = computed(() => {
  let offset = 0
  return runStatuses.flatMap(status => {
    const count = props.runs.filter(run => run.status === status).length
    if (!count) return []
    const percent = count / props.runs.length * 100
    const slice = { status, count, percent, offset }
    offset += percent
    return [slice]
  })
})
</script>

<template>
  <section class="panel">
    <h2>{{ t('Run status') }}</h2>
    <div class="distribution" :aria-label="t('Recent run status distribution')" role="group">
      <div class="ring">
        <svg viewBox="0 0 100 100" aria-hidden="true">
          <circle v-for="part in slices" :key="part.status" pathLength="100" cx="50" cy="50" r="43"
            :stroke="colors[part.status]" stroke-width="11" fill="none"
            :opacity="!selected || selected === part.status ? 1 : .25"
            :stroke-dasharray="(part.percent - (slices.length > 1 ? 1 : 0)) + ' 100'"
            :stroke-dashoffset="-part.offset" />
        </svg>
        <strong>{{ runs.length }}</strong>
      </div>
      <div class="legend">
        <button v-for="part in slices" :key="part.status" type="button" :aria-pressed="selected === part.status"
          @click="selected = selected === part.status ? '' : part.status">
          <span :style="{ background: colors[part.status] }" />{{ t(part.status) }}<b>{{ part.count }}</b>
        </button>
      </div>
    </div>
  </section>
</template>

<style scoped>
.distribution { display: flex; align-items: center; flex-wrap: wrap; gap: 14px; margin-top: 22px; }
.ring { position: relative; display: grid; place-items: center; width: 108px; height: 108px; margin: 0 auto; }
.ring svg { position: absolute; inset: 0; transform: rotate(-90deg); }
.ring circle { transition: opacity .18s; }
.ring strong { font-size: 26px; font-weight: 600; }
.legend { flex: 1 1 115px; display: grid; gap: 4px; }

.legend button {
  display: flex;
  align-items: center;
  text-align: left;
  gap: 8px;
  font-size: 12px;
  color: var(--text);
  border: none;
  background: transparent;
  padding: 7px;
  border-radius: 7px;
  overflow-wrap: anywhere;
}

.legend button:hover { background: var(--subtle); }
.legend [aria-pressed="true"] { background: var(--active); color: var(--accent); }
.legend span { flex: none; width: 8px; height: 8px; border-radius: 3px; }
.legend b { margin-left: auto; font-size: 14px; }
</style>
