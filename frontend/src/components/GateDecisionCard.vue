<script setup lang="ts">
import { ElTable, ElTableColumn } from 'element-plus'
import { computed, ref } from 'vue'
import { useApi } from '../api'
import { useAction } from '../async'
import { isMissingEvaluationDecision, runPath, type GateEvidence, type GateWaiver } from '../contracts'
import { useIdempotencyKey } from '../evaluation'
import { t, time } from '../i18n'
import Failure from './Failure.vue'

const props = defineProps<{ runId: string; evidence: GateEvidence }>()
const emit = defineEmits<{ waived: [waiver: GateWaiver] }>()
const api = useApi(), submit = useAction(), idempotency = useIdempotencyKey()
const dialog = ref(false), reason = ref('')
const decision = computed(() => props.evidence.decision)
const notEvaluated = computed(() => decision.value.verdict === 'ERROR' && (isMissingEvaluationDecision(decision.value) ||
  decision.value.rule_results_json?.some(rule => rule.reason === 'MISSING_REPORT' && (rule.source === 'EVAL' || rule.source === 'BASELINE_DELTA'))))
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
    <el-alert v-if="decision.verdict === 'ERROR'" type="error" :closable="false"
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
