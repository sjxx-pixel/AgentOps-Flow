<script setup lang="ts">
import { ElTable, ElTableColumn } from 'element-plus'
import { computed, ref } from 'vue'
import { useApi } from '../api'
import { useAction } from '../async'
import { isMissingEvaluationDecision, projectPath, runPath, type GateEvidence, type GateHumanReview, type GateWaiver, type Project, type RunStatus } from '../contracts'
import { evaluationPath, useIdempotencyKey } from '../evaluation'
import { t, time } from '../i18n'
import { useProjectContext } from '../projectContext'
import Failure from './Failure.vue'

const props = withDefaults(defineProps<{
  runId: string
  evidence: GateEvidence
  projectId?: string
  evalRunId?: string | null
  evalRunStatus?: string | null
  isAdmin?: boolean | null
  currentBaselineId?: string | null
  runStatus?: RunStatus | null
  triggerType?: string | null
  gateReviewStatus?: GateHumanReview['status'] | null
}>(), {
  isAdmin: null,
  runStatus: null,
  triggerType: null,
  gateReviewStatus: null,
})
const emit = defineEmits<{
  waived: [waiver: GateWaiver]
  baselineUpdated: [evalRunId: string]
}>()
const api = useApi(), submit = useAction(), pinBaseline = useAction(), idempotency = useIdempotencyKey()
const projectContext = useProjectContext()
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
const eligible = computed(() =>
  !props.evidence.waiver
  && ['FAIL', 'WARNING'].includes(decision.value.verdict)
  && props.isAdmin !== false
  && (props.runStatus == null || props.runStatus === 'GATE_BLOCKED')
  && props.triggerType !== 'REMEDIATION'
  && (!props.gateReviewStatus || props.gateReviewStatus === 'APPROVED'),
)
const waiverIneligibleHint = computed(() => {
  if (eligible.value || props.evidence.waiver || !['FAIL', 'WARNING'].includes(decision.value.verdict)) return ''
  if (props.isAdmin === false) return t('Only workspace admins can approve gate waivers.')
  return t('Waivers are only available for GATE_BLOCKED non-remediation runs without a rejected or timed-out human review.')
})
const errorGuidance = computed(() => {
  if (decision.value.verdict !== 'ERROR' || baselineIssue.value) return null
  const code = decision.value.error_classification ?? ''
  const links: { to: string; label: string }[] = []
  let description = ''
  if (code === 'MISSING_REPORT') {
    description = 'No valid evaluation or test report was produced for this run. Check pipeline stages or Quality Gate settings.'
    if (props.projectId) {
      links.push({ to: projectPath(props.projectId) + '/pipeline', label: 'Open Pipeline Designer' })
      links.push({ to: projectPath(props.projectId) + '/quality-gate', label: 'Open Quality Gates' })
    }
  } else if (['EVALUATOR_FAILED', 'EVALUATOR_CRASHED', 'MODEL_UNAVAILABLE'].includes(code)) {
    description = 'The evaluator failed or the configured model was unavailable. Inspect the evaluation detail or model settings.'
    if (targetEvalRunId.value) links.push({ to: evaluationPath(targetEvalRunId.value), label: 'Open Evaluation Detail' })
    links.push({ to: '/settings?section=models', label: 'Open Model Settings' })
  } else if (code === 'UNCOMPUTABLE_METRIC') {
    description = 'A gate rule references a metric that could not be computed from the report. Verify rule metrics in Quality Gates.'
    if (props.projectId) links.push({ to: projectPath(props.projectId) + '/quality-gate', label: 'Open Quality Gates' })
  } else if (code === 'EMPTY_DATASET') {
    description = 'The bound evaluation dataset version contains no cases. Add or publish test cases in Datasets.'
    links.push({ to: '/datasets', label: 'Open Datasets' })
  } else if (['HUMAN_REVIEW_TIMEOUT', 'HUMAN_REVIEW_REJECTED'].includes(code)) {
    description = 'Mandatory human review was rejected or timed out and cannot be waived. Fix issues and start a new Pipeline Run.'
    if (props.projectId) links.push({ to: projectPath(props.projectId) + '/quality-gate', label: 'Open Quality Gates' })
  } else if (code === 'EGRESS_DENIED') {
    description = 'Dataset egress policy blocked an external LLM call. Use a local model profile or adjust dataset egress settings.'
    links.push({ to: '/datasets', label: 'Open Datasets' })
    links.push({ to: '/settings?section=models', label: 'Open Model Settings' })
  } else if (props.projectId) {
    links.push({ to: projectPath(props.projectId) + '/quality-gate', label: 'Open Quality Gates' })
  }
  return { description, links }
})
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
    const updated = await api.json<Project>(endpoint, {
      method: 'PATCH',
      body: { baseline_eval_run_id: targetEvalRunId.value, version_no: project.version_no },
    })
    projectContext.rememberProject(updated, props.projectId)
    emit('baselineUpdated', targetEvalRunId.value)
  })
}
</script>

<template>
  <section class="panel">
    <div class="section-head"><h2>{{ t('Quality Gate Decision') }}</h2>
      <el-button v-if="!evidence.waiver" data-testid="approve-waiver" :disabled="!eligible" :title="waiverIneligibleHint || undefined" @click="dialog = true">{{ t('Approve Gate Waiver') }}</el-button>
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
    <el-alert v-else-if="decision.verdict === 'ERROR'" data-testid="gate-error-guidance" type="error" :closable="false"
      :title="t('ERROR requires corrected evidence in a new Pipeline Run')">
      <p v-if="errorGuidance?.description" class="baseline-guidance-text">{{ t(errorGuidance.description) }}</p>
      <div class="toolbar baseline-guidance-actions">
        <code v-if="decision.error_classification">{{ decision.error_classification }}</code>
        <RouterLink v-for="link in errorGuidance?.links ?? []" :key="link.to" :to="link.to" class="nav-btn nav-btn--subtle nav-btn--sm">
          {{ t(link.label) }}
        </RouterLink>
      </div>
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
