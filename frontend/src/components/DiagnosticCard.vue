<script setup lang="ts">
import { computed } from 'vue'
import type { DiagnosticReport } from '../contracts'
import { number, t, time } from '../i18n'

const props = defineProps<{ report: DiagnosticReport; busy: boolean }>()
const emit = defineEmits<{ feedback: [status: 'HELPFUL' | 'UNHELPFUL'] }>()

const evidence = computed(() => {
  const raw =
    props.report.facts_json && typeof props.report.facts_json === 'object' && !Array.isArray(props.report.facts_json)
      ? (props.report.facts_json as Record<string, unknown>)
      : {}
  const { untrusted_console_tail, console_log_tail, ...facts } = raw
  const excerpt = untrusted_console_tail ?? console_log_tail
  return {
    facts,
    excerpt: typeof excerpt === 'string' ? excerpt : excerpt != null ? JSON.stringify(excerpt) : '',
  }
})

function format(value: unknown) {
  return value == null ? '—' : typeof value === 'string' ? value : JSON.stringify(value, null, 2)
}
</script>

<template>
  <article class="panel diagnostic-report">
    <div class="section-head">
      <h2>{{ t('Diagnostic Report') }}</h2>
      <span class="meta">{{ time(report.created_at) }}</span>
    </div>
    <div class="grid">
      <section class="panel facts" data-testid="diagnostic-facts">
        <h3>{{ t('Verified Platform Facts') }}</h3>
        <pre class="code-block">{{ format(evidence.facts) }}</pre>
      </section>
      <section v-if="evidence.excerpt" class="panel" data-testid="diagnostic-console">
        <h3>{{ t('Untrusted Console Excerpt (Redacted)') }}</h3>
        <pre class="code-block">{{ evidence.excerpt }}</pre>
      </section>
      <section class="panel hypotheses" data-testid="diagnostic-hypotheses">
        <h3>{{ t('Model / Heuristic Hypotheses') }}</h3>
        <p class="meta">{{ t('Confidence') }} · {{ number(report.confidence) }}</p>
        <p v-if="report.root_cause_category" class="meta">{{ t('Root Cause Category') }} · {{ report.root_cause_category }}</p>
        <pre class="code-block">{{ format(report.hypotheses_json) }}</pre>
      </section>
      <section class="panel">
        <h3>{{ t('Recommended Fixes') }}</h3>
        <pre class="code-block">{{ format(report.recommended_fixes_json) }}</pre>
      </section>
      <section class="panel">
        <h3>{{ t('Suggested Regression Cases') }}</h3>
        <pre class="code-block">{{ format(report.suggested_cases_json) }}</pre>
      </section>
    </div>
    <div class="toolbar section-gap">
      <el-button v-for="status in (['HELPFUL', 'UNHELPFUL'] as const)" :key="status"
        :type="report.feedback_status === status ? 'primary' : 'default'"
        :aria-pressed="report.feedback_status === status" :disabled="busy"
        @click="emit('feedback', status)">{{ t(status) }}</el-button>
    </div>
  </article>
</template>

<style scoped>
.diagnostic-report > .grid > .panel { display: flex; flex-direction: column; }
.diagnostic-report > .grid > .panel:last-child:nth-child(odd) { grid-column: 1 / -1; }
.diagnostic-report > .grid > .panel > .code-block { flex: 1; }
.facts { border-top: 3px solid var(--el-color-success); }
.hypotheses { border-top: 3px solid var(--el-color-warning); }
.meta + .code-block { margin-top: 10px; }
h3 { margin: 0 0 8px; }
</style>
