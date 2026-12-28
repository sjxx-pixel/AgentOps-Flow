<script setup lang="ts">
import { ElTable, ElTableColumn } from 'element-plus'
import { computed, ref } from 'vue'
import { useApi } from '../api'
import { useAction } from '../async'
import { isMissingEvaluationDecision, projectPath, runPath, type GateEvidence, type GateWaiver, type Project } from '../contracts'
import { useIdempotencyKey } from '../evaluation'
import { t, time } from '../i18n'
import Failure from './Failure.vue'

const props = defineProps<{
  runId: string
  evidence: GateEvidence
  projectId?: string
  evalRunId?: string | null
  evalRunStatus?: string | null
  isAdmin?: boolean
  currentBaselineId?: string | null
}>()
const emit = defineEmits<{
  waived: [waiver: GateWaiver]
  baselineUpdated: [evalRunId: string]
}>()
const api = useApi(), submit = useAction(), pinBaseline = useAction(), idempotency = useIdempotencyKey()
const dialog = ref(false), reason = ref('')
const decision = computed(() => props.evidence.decision)
const notEvaluated = computed(() => decision.value.verdict === 'ERROR' && (isMissingEvaluationDecision(decision.value) ||
  decision.value.rule_results_json?.some(rule => rule.reason === 'MISSING_REPORT' && (rule.source === 'EVAL' || rule.source === 'BASELINE_DELTA'))))
const baselineIssue = computed(() =>
  decision.value.verdict === 'ERROR' && decision.value.error_classification === 'INCOMPATIBLE_BASELINE',
)
const baselineGuidance = computed(() => {
  if (!baselineIssue.value) return null
  if (decision.value.comparability === 'NO_BASELINE') {
    return {
      title: 'No baseline evaluation is pinned yet',
      description: 'Baseline delta rules require a pinned Baseline Eval Run. Verify this evaluation result, pin it as the project baseline, then re-run the pipeline.',
    }
  }
  if (decision.value.comparability === 'LIMITED') {
    return {
      title: 'Evaluator settings or engine versions differ from baseline',
      description: 'Baseline deltas require matching evaluator configuration, trial settings, and engine versions. Pin this evaluation as the new baseline after verification, or restore matching settings.',
    }
  }
  return {
    title: 'Dataset version changed — re-baseline required',
    description: 'This run used a different dataset content hash than the pinned baseline. Review the new evaluation results, pin this run as the new baseline, then re-run.',
  }
})
const targetEvalRunId = computed(() => props.evalRunId ?? decision.value.eval_run_id ?? null)
const canPinAsBaseline = computed(() =>
  Boolean(
    baselineIssue.value
    && props.isAdmin
    && props.projectId
    && targetEvalRunId.value
    && (props.evalRunStatus == null || props.evalRunStatus === 'COMPLETED')
    && props.currentBaselineId !== targetEvalRunId.value,
  ),
)
const alreadyPinned = computed(() =>
  Boolean(baselineIssue.value && targetEvalRunId.value && props.currentBaselineId === targetEvalRunId.value),
)
const eligible = computed(() => !props.evidence.waiver && ['FAIL', 'WARNING'].includes(decision.value.verdict))
const verdictType = { PASS: 'success', FAIL: 'danger', WARNING: 'warning', SKIPPED: 'info', ERROR: 'danger' } as const
function waive() {
  return submit.run(async () => {
    if (!eligible.value || !reason.value.trim()) return
    const body = { reason: reason.value.trim() }
    const waiver = await api.json<GateWaiver>(runPath(props.runId) + '/gate-waiver', {
      method: 'POST', body, idempotencyKey: idempotency.forBody(body),
    })
    idempotency.clear()
    emit('waived', waiver)
    reason.value = ''
    dialog.value = false
  })
}
function setAsBaseline() {
  return pinBaseline.run(async () => {
    if (!props.projectId || !targetEvalRunId.value) return
    const endpoint = projectPath(props.projectId)
    const project = await api.json<Project>(endpoint)
    await api.json<Project>(endpoint, {
      method: 'PATCH',
      body: { baseline_eval_run_id: targetEvalRunId.value, version_no: project.version_no },
    })
    emit('baselineUpdated', targetEvalRunId.value)
  })
}
</script>

<template>
  <section class="panel">
    <div class="section-head"><h2>{{ t('Quality Gate Decision') }}</h2>
      <el-button v-if="!evidence.waiver" data-testid="approve-waiver" :disabled="!eligible" @click="dialog = true">{{ t('Approve Gate Waiver') }}</el-button>
    </div>
    <div class="badge-row">
      <el-tag :type="verdictType[decision.verdict]" :data-verdict="decision.verdict">{{ t(decision.verdict) }}</el-tag>
      <el-tag v-if="notEvaluated" type="danger">{{ t('Not Evaluated') }}</el-tag>
      <el-tag effect="plain">{{ t(decision.comparability) }}</el-tag>
    </div>
    <el-alert v-if="baselineGuidance" data-testid="baseline-guidance" type="warning" show-icon :closable="false"
      :title="t(baselineGuidance.title)">
      <p class="baseline-guidance-text">{{ t(baselineGuidance.description) }}</p>
      <div class="toolbar baseline-guidance-actions">
        <code v-if="decision.error_classification">{{ decision.error_classification }}</code>
        <el-button v-if="canPinAsBaseline" size="small" type="primary" data-testid="set-run-as-baseline"
          :loading="pinBaseline.busy.value" @click="setAsBaseline">{{ t('Set This Evaluation as Baseline') }}</el-button>
        <el-tag v-else-if="alreadyPinned" size="small" type="success" data-testid="baseline-pinned-badge">
          {{ t('Pinned as Current Baseline · Re-run pipeline to re-evaluate') }}
        </el-tag>
        <RouterLink v-if="projectId" :to="projectPath(projectId) + '/quality-gate'" class="nav-btn nav-btn--subtle nav-btn--sm">
          {{ t('Open Quality Gates') }}
        </RouterLink>
      </div>
      <Failure :error="pinBaseline.error.value" />
    </el-alert>
    <el-alert v-else-if="decision.verdict === 'ERROR'" type="error" :closable="false"
      :title="t('ERROR requires corrected evidence in a new Pipeline Run')">
      <code v-if="decision.error_classification">{{ decision.error_classification }}</code>
    </el-alert>
    <el-table v-if="decision.rule_results_json?.length" :data="decision.rule_results_json" size="small">
      <el-table-column prop="id" :label="t('Rule ID')" />
      <el-table-column :label="t('Observed')"><template #default="{ row }">{{ row.observed ?? '—' }}</template></el-table-column>
      <el-table-column prop="threshold" :label="t('Threshold')" />
      <el-table-column :label="t('Outcome')"><template #default="{ row }">{{ t(row.outcome) }}</template></el-table-column>
      <el-table-column :label="t('Reason')"><template #default="{ row }">{{ row.reason ?? '—' }}</template></el-table-column>
    </el-table>
    <dl v-if="evidence.waiver" class="stats section-gap">
      <div><dt>{{ t('Waiver Actor') }}</dt><dd>{{ evidence.waiver.actor_id }}</dd></div>
      <div><dt>{{ t('Time') }}</dt><dd>{{ time(evidence.waiver.created_at) }}</dd></div>
      <div><dt>{{ t('Reason') }}</dt><dd>{{ evidence.waiver.reason }}</dd></div>
    </dl>
    <el-dialog v-model="dialog" :title="t('Approve Gate Waiver')" width="min(500px, 94vw)">
      <Failure :error="submit.error.value" />
      <form class="form-stack" @submit.prevent="waive">
        <label>{{ t('Reason') }}<el-input v-model="reason" type="textarea" :rows="4" :disabled="submit.busy.value" required /></label>
        <div class="toolbar dialog-footer">
          <el-button :disabled="submit.busy.value" @click="dialog = false">{{ t('Cancel') }}</el-button>
          <el-button native-type="submit" type="primary" :loading="submit.busy.value" :disabled="!eligible || !reason.trim()">{{ t('Approve Gate Waiver') }}</el-button>
        </div>
      </form>
    </el-dialog>
  </section>
</template>

<style scoped>
.baseline-guidance-text { margin: 4px 0 8px; line-height: 1.5; }
.baseline-guidance-actions { gap: 8px; align-items: center; flex-wrap: wrap; }
</style>
