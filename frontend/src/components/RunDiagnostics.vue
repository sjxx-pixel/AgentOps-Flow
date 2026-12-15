<script setup lang="ts">
import { ElSkeleton } from 'element-plus'
import { computed, ref } from 'vue'
import { useApi } from '../api'
import { useAction } from '../async'
import { runPath, type DiagnosticReport, type EvalRun } from '../contracts'
import { useLatest } from '../evaluation'
import { t } from '../i18n'
import DiagnosticCard from './DiagnosticCard.vue'
import Failure from './Failure.vue'
import RemediationPanel from './RemediationPanel.vue'

const props = defineProps<{ runId: string }>()
const api = useApi(), action = useAction()
const evalRun = ref(''), useModel = ref(false)
const path = runPath(props.runId) + '/diagnostics'
const reports = useLatest(() => path, (url, signal) => api.all<DiagnosticReport>(url, signal))
const evaluations = useLatest(() => props.runId, (id, signal) =>
  api.all<EvalRun>('/eval-runs?' + new URLSearchParams({ pipeline_run_id: id }), signal))

const routing = computed(() => {
  const badges = new Map<string, string>()
  for (const report of reports.data.value ?? []) {
    const facts = report.facts_json as Record<string, unknown> | null
    const tier = facts?.routing_tier
    if (tier !== 'FAST' && tier !== 'DEEP' && tier !== 'OFFLINE') continue
    const profile = facts?.selected_profile_id
    badges.set(report.id, typeof profile === 'string' && profile ? t(tier) + ' · ' + profile : t(tier))
  }
  return badges
})

function diagnose() {
  return action.run(async () => {
    const report = await api.json<DiagnosticReport>(path, {
      method: 'POST', body: { use_model: useModel.value, ...(evalRun.value ? { eval_run_id: evalRun.value } : {}) },
    })
    reports.data.value = [report, ...(reports.data.value ?? []).filter(item => item.id !== report.id)]
  })
}

function feedback(id: string, status: 'HELPFUL' | 'UNHELPFUL') {
  return action.run(async () => {
    const report = await api.json<DiagnosticReport>('/diagnostics/' + encodeURIComponent(id) + '/feedback', {
      method: 'PATCH', body: { feedback_status: status },
    })
    reports.data.value = reports.data.value?.map(item => item.id === report.id ? report : item)
  })
}
</script>

<template>
  <div class="page">
    <form class="panel form-stack" @submit.prevent="diagnose">
      <label>{{ t('Optional Eval Run') }}
        <el-select v-model="evalRun" clearable :loading="evaluations.busy.value">
          <el-option v-for="item in evaluations.data.value" :key="item.id" :value="item.id"
            :label="item.evaluator_type + ' · ' + t(item.status) + ' · ' + item.id" />
        </el-select>
      </label>
      <el-checkbox v-model="useModel" class="model-option">{{ t('Use Configured External/Local LLM (subject to dataset egress policy)') }}</el-checkbox>
      <el-button native-type="submit" type="primary" :loading="action.busy.value" :disabled="reports.busy.value">{{ t('Run Failure Diagnosis') }}</el-button>
      <Failure :error="evaluations.error.value || action.error.value" />
    </form>
    <Failure :error="reports.error.value" />
    <div v-if="reports.busy.value" class="panel" role="status" :aria-label="t('Loading')"><ElSkeleton :rows="2" animated /></div>
    <el-empty v-else-if="reports.data.value?.length === 0" :description="t('No Diagnostic Reports yet')" :image-size="48" />
    <div v-for="report in reports.data.value" :key="report.id" class="form-stack">
      <div v-if="routing.has(report.id)" class="badge-row">
        <el-tag size="small" effect="plain">{{ routing.get(report.id) }}</el-tag>
      </div>
      <DiagnosticCard :report="report" :busy="action.busy.value" @feedback="feedback(report.id, $event)" />
    </div>
    <RemediationPanel :run-id="props.runId" :reports="reports.data.value ?? []" />
  </div>
</template>

<style scoped>
.model-option { white-space: normal; height: auto; margin-right: 0; }
</style>
