<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { Archive, ArrowLeft, GitBranch, RefreshCw, RotateCcw, Terminal } from 'lucide-vue-next'
import { useRouter } from 'vue-router'
import { ApiError, useApi } from '../api'
import { useAction } from '../async'
import { canDiagnose, isMissingEvaluationDecision, isSnapshotRun, projectPath, runPath, stageKeys, terminal,
  type EvalRun, type GateEvidence, type GateHumanReview, type GateWaiver, type Project, type Run, type RunDetail, type RunStatus, type Stage, type TestSummary } from '../contracts'
import { evalEngineChips, evaluationPath } from '../evaluation'
import { formatFailureReason } from '../errorFormat'
import { number, t, time } from '../i18n'
import { useProjectContext } from '../projectContext'
import { consumeFrame, readFrames } from '../sse'
import Failure from '../components/Failure.vue'
import Status from '../components/Status.vue'
import GateDecisionCard from '../components/GateDecisionCard.vue'
import RunDiagnostics from '../components/RunDiagnostics.vue'

const props = defineProps<{ runId: string }>()
const router = useRouter()
const api = useApi(), path = runPath(props.runId)
const projectContext = useProjectContext()
const details = useAction(), tests = useAction(), command = useAction()
const run = ref<Run>(), stages = ref<Stage[]>([]), report = ref<TestSummary | null>()
const gate = useAction(), junit = useAction(), evaluation = useAction(), adjudicate = useAction()
const evidence = ref<GateEvidence>(), gateReview = ref<GateHumanReview | null>(null)
const reviewError = ref<ApiError>()
const reviewNote = ref(''), isAdmin = ref(false), adminChecked = ref(false), currentBaselineId = ref<string | null>(null)
const reportOpen = ref(false), reportText = ref('')
const evalRuns = ref<EvalRun[]>()
const evalRun = computed(() =>
  evalRuns.value?.find(item => item.id === evidence.value?.decision.eval_run_id)
  ?? evalRuns.value?.find(item => item.origin !== 'MANUAL_IMPORT')
)
const evalRunEngineChips = computed(() => evalEngineChips(evalRun.value))
const runFailureReason = computed(() => {
  const raw = run.value?.failure_reason?.trim()
  if (!raw) return null
  const formatted = formatFailureReason(raw)
  if (!formatted) return { text: raw, code: undefined as string | undefined }
  const text = formatted.detail ? `${formatted.title}: ${formatted.detail}` : formatted.title
  return { text, code: formatted.code }
})
const evalStage = computed(() => stages.value.find(stage => stage.stage_key === 'eval'))
const evalSkippedByUpstream = computed(() =>
  Boolean(
    run.value
    && (run.value.status === 'FAILED' || run.value.status === 'ABORTED')
    && !evalRun.value
    && evalStage.value?.status === 'SKIPPED',
  ),
)
const evalDisabled = computed(() =>
  Boolean(
    run.value
    && terminal.has(run.value.status)
    && !evalRun.value
    && !evalSkippedByUpstream.value
    && !isMissingEvaluationDecision(evidence.value?.decision)
    && (
      evidence.value?.decision.rule_results_json?.some(rule => rule.reason === 'EVAL_SKIPPED')
      || evidence.value?.decision.verdict === 'SKIPPED'
      || (run.value.status === 'SUCCEEDED' && evalStage.value?.status === 'SKIPPED')
    ),
  ),
)
const notEvaluated = computed(() =>
  Boolean(
    run.value
    && terminal.has(run.value.status)
    && !evalSkippedByUpstream.value
    && !evalDisabled.value
    && (
      isMissingEvaluationDecision(evidence.value?.decision)
      || evalRun.value?.failure_reason === 'MISSING_REPORT'
      || (
        evalRuns.value !== undefined
        && !evalRuns.value.some(item => item.origin !== 'MANUAL_IMPORT')
        && Boolean(evalStage.value)
        && evalStage.value?.status !== 'SKIPPED'
        && !['FAILED', 'ABORTED', 'SYNC_ERROR'].includes(run.value.status)
      )
    ),
  ),
)
const JENKINS_CONSOLE_NOTE = /\u001b\[8mha:[A-Za-z0-9+/=]+\u001b\[0m/g
const streamStatus = ref('Connecting'), streamError = ref<ApiError>(), expired = ref(false)
const follow = ref(true), consoleEl = ref<HTMLElement>()
const logs = ref<{ id: number; text: string }[]>([])
const controller = new AbortController()
let cursor = 0, active = false, retryTimer: ReturnType<typeof setTimeout> | undefined
let poll: ReturnType<typeof setInterval> | undefined
let done = false
let pending: { action: string; version: number; key: string } | undefined
const counts = ['passed', 'failed', 'skipped', 'errors', 'duration_ms'] as const
const countLabels = ['Passed', 'Failed', 'Skipped', 'Errors', 'Duration (ms)']
const cancelAccepted = ref(false)
const diagnosticsOpen = ref(false)
const allowedCancel = computed(() => Boolean(
  run.value
  && !terminal.has(run.value.status)
  && run.value.status !== 'GATE_EVALUATING'
  && !run.value.cancel_requested_at
  && !cancelAccepted.value,
))
const allowedRetry = computed(() => Boolean(
  (run.value?.commit_sha || run.value?.source_snapshot_id)
  && run.value
  && terminal.has(run.value.status)
  && run.value.trigger_type !== 'REMEDIATION',
))
const reviewEvalRunId = computed(() =>
  gateReview.value?.eval_run_id ?? evalRun.value?.id ?? evidence.value?.decision.eval_run_id ?? null,
)
function isGateHumanReview(raw: unknown): raw is GateHumanReview {
  if (!raw || typeof raw !== 'object') return false
  const candidate = raw as Record<string, unknown>
  return typeof candidate.id === 'string'
    && typeof candidate.status === 'string'
    && Array.isArray(candidate.trigger_reasons_json)
}
let refreshing: Promise<unknown> | undefined
function refresh() {
  if (refreshing || controller.signal.aborted) return refreshing
  refreshing = Promise.all([
    details.run(async () => {
      const response = await api.json<RunDetail>(path, { signal: controller.signal })
      run.value = response.run
      projectContext.setActive(response.run.project_id)
      stages.value = response.stages
    }),
    tests.run(async () => {
      report.value = (await api.json<{ summary: TestSummary | null }>(path + '/tests', { signal: controller.signal })).summary
    }),
    gate.run(async () => {
      try {
        const result = await api.json<GateEvidence>(path + '/gate-decision', { signal: controller.signal })
        if (result.decision) evidence.value = { ...result, waiver: result.waiver ?? evidence.value?.waiver ?? null }
      } catch (error) {
        if (!(error instanceof ApiError) || error.status !== 404) throw error
      }
    }),
    evaluation.run(async () => {
      evalRuns.value = await api.all<EvalRun>('/eval-runs?' + new URLSearchParams({ pipeline_run_id: props.runId }), controller.signal)
    }),
  ]).then(async () => {
    if (controller.signal.aborted || !run.value) return
    const shouldLoadReview = run.value.status === 'GATE_EVALUATING'
      || run.value.status === 'GATE_BLOCKED'
      || run.value.status === 'WAIVED'
      || Boolean(evidence.value)
      || Boolean(gateReview.value)
    if (shouldLoadReview) {
      try {
        const fetched = await api.json<unknown>(path + '/gate-review', { signal: controller.signal })
        gateReview.value = isGateHumanReview(fetched) ? fetched : null
        reviewError.value = undefined
      } catch (error) {
        if (error instanceof ApiError && error.status === 404) {
          gateReview.value = null
          reviewError.value = undefined
        } else {
          reviewError.value = error instanceof ApiError
            ? error
            : new ApiError(0, 'ERROR', error instanceof Error ? error.message : String(error))
        }
      }
    }
    if (!adminChecked.value && (gateReview.value || evidence.value)) {
      adminChecked.value = true
      const me = await api.json<{ role?: string }>('/auth/me', { signal: controller.signal }).catch(() => null)
      if (me && typeof me.role === 'string') isAdmin.value = me.role.toLowerCase() === 'admin'
    }
    if (
      !controller.signal.aborted
      && evidence.value?.decision.error_classification === 'INCOMPATIBLE_BASELINE'
      && run.value?.project_id
    ) {
      const proj = await api.json<Project>(projectPath(run.value.project_id), { signal: controller.signal }).catch(() => null)
      if (proj) currentBaselineId.value = proj.baseline_eval_run_id ?? null
    }
  }).finally(() => { refreshing = undefined })
  return refreshing
}
function submitReview(decision: 'APPROVE' | 'REJECT') {
  return adjudicate.run(async () => {
    if (!gateReview.value || !reviewNote.value.trim()) return
    await api.json(path + '/gate-review/adjudicate', {
      method: 'POST',
      idempotencyKey: crypto.randomUUID(),
      body: { decision, note: reviewNote.value.trim(), version_no: gateReview.value.version_no },
    })
    reviewNote.value = ''
    await refresh()
  })
}
function showReport() {
  reportOpen.value = true
  reportText.value = ''
  return junit.run(async () => {
    const response = await api.request(path + '/test-report', {
      signal: controller.signal, accept: 'application/xml, text/xml, application/json, text/plain',
    })
    const text = await response.text()
    reportText.value = response.headers.get('content-type')?.includes('application/json')
      ? JSON.stringify(JSON.parse(text), null, 2) : text
  })
}
async function applyWaiver(waiver: GateWaiver) {
  if (evidence.value) evidence.value = { ...evidence.value, waiver }
  await refreshing
  await refresh()
}
let scrollFrame: number | undefined
function scroll() {
  if (!follow.value || scrollFrame !== undefined) return
  scrollFrame = requestAnimationFrame(() => {
    scrollFrame = undefined
    if (follow.value && consoleEl.value) consoleEl.value.scrollTop = consoleEl.value.scrollHeight
  })
}
async function connect() {
  if (active || done || controller.signal.aborted) return
  active = true
  streamStatus.value = cursor ? 'Reconnecting' : 'Connecting'
  streamError.value = undefined
  let failures = 0
  try {
    while (!done && !controller.signal.aborted) {
      try {
        const response = await api.request(path + '/logs/stream?offset=' + cursor, {
          accept: 'text/event-stream', signal: controller.signal,
        })
        if (response.status === 204) { done = true; break }
        if (!response.body) throw new ApiError(0, 'STREAM_UNAVAILABLE', '')
        streamError.value = undefined
        streamStatus.value = 'Streaming'
        for await (const frame of readFrames(response.body)) {
          const previous = cursor
          cursor = consumeFrame(cursor, frame, ({ event, id }, value) => {
            if (event === 'stage_update') {
              const stage = value as Stage
              const index = stages.value.findIndex(item => item.stage_key === stage.stage_key)
              if (index >= 0 && stages.value[index].finished_at && !stage.finished_at) return
              if (index >= 0) stages.value.splice(index, 1, stage)
              else {
                stages.value.push(stage)
                stages.value.sort((a, b) => stageKeys.findIndex(key => key === a.stage_key) - stageKeys.findIndex(key => key === b.stage_key))
              }
            }
            if (event === 'log_chunk') {
              const cleaned = (value as { text: string }).text.replace(JENKINS_CONSOLE_NOTE, '')
              if (cleaned) logs.value.push({ id: Number(id), text: cleaned })
              scroll()
            }
            if (event === 'done') {
              const status = (value as { status: RunStatus }).status
              if (run.value) run.value = { ...run.value, status }
              done = true
            }
          })
          if (cursor > previous || frame.event === 'heartbeat') failures = 0
          if (done) break
        }
      } catch (cause) {
        if (controller.signal.aborted) break
        const error = cause instanceof ApiError ? cause : new ApiError(0, 'STREAM_INTERRUPTED', '')
        const earliest = error.details?.earliest_available_offset ?? error.details?.earliest_offset ?? error.details?.earliest_available_resume_cursor
        if (error.status === 410 && typeof earliest === 'number' && Number.isSafeInteger(earliest) && earliest > cursor) {
          cursor = earliest
          expired.value = true
          continue
        }
        streamError.value = error
        if (error.status >= 400 && error.status < 500) break
      }
      if (done) break
      streamStatus.value = 'Reconnecting'
      failures++
      if (failures > 6) break
      await new Promise<void>(resolve => {
        const signal = controller.signal
        if (signal.aborted) { resolve(); return }
        function finish() {
          clearTimeout(retryTimer)
          signal.removeEventListener('abort', finish)
          resolve()
        }
        retryTimer = setTimeout(finish, Math.min(1000 * 2 ** (failures - 1), 15000))
        signal.addEventListener('abort', finish, { once: true })
      })
    }
  } finally {
    active = false
    streamStatus.value = done ? 'Complete' : 'Disconnected'
    if (done && !controller.signal.aborted) {
      clearInterval(poll)
      await refreshing
      await refresh()
      if (!controller.signal.aborted && run.value?.status === 'GATE_BLOCKED' && !evidence.value) {
        poll = setInterval(() => {
          if (evidence.value) clearInterval(poll)
          else void refresh()
        }, 5000)
      }
    }
  }
}
function mutate(action: 'cancel' | 'retry') {
  return command.run(async () => {
    if (!run.value) return
    const version = run.value.version_no
    if (pending?.action !== action || pending.version !== version) pending = { action, version, key: crypto.randomUUID() }
    let response: { id?: string }
    try {
      response = await api.json(path + '/' + action, {
        method: 'POST', idempotencyKey: pending.key, body: action === 'cancel' ? { version_no: version } : {},
      })
    } catch (error) {
      if (error instanceof ApiError && error.status >= 400 && error.status < 500) {
        pending = undefined
        if (error.status === 409) void refresh()
      }
      throw error
    }
    pending = undefined
    if (action === 'retry' && response.id) await router.push(runPath(response.id))
    if (action === 'cancel') {
      cancelAccepted.value = true
      refresh()
    }
  })
}
onMounted(() => {
  refresh()
  void connect()
  poll = setInterval(() => {
    if (run.value && (!done || run.value.status === 'GATE_BLOCKED' || report.value === undefined)) refresh()
  }, 5000)
})
onBeforeUnmount(() => {
  controller.abort()
  clearInterval(poll)
  if (scrollFrame !== undefined) cancelAnimationFrame(scrollFrame)
})
</script>
<template>
  <section class="page">
    <div class="page-head">
      <div class="page-head-start">
        <RouterLink v-if="run" :to="projectPath(run.project_id) + '/runs'" class="nav-btn nav-btn--back">
          <ArrowLeft :size="15" /><span>{{ t('Pipeline Runs') }}</span>
        </RouterLink>
        <h1>{{ t('Run Detail') }} <code :title="runId">{{ runId.slice(0, 8) }}</code></h1>
      </div>
      <div class="toolbar">
        <el-button :loading="details.busy.value || tests.busy.value || evaluation.busy.value" @click="refresh">
          <RefreshCw v-if="!details.busy.value && !tests.busy.value && !evaluation.busy.value" :size="15" />{{ t('Refresh') }}
        </el-button>
        <el-button v-if="allowedCancel" :loading="command.busy.value" @click="mutate('cancel')">{{ t('Cancel Run') }}</el-button>
        <el-button v-if="allowedRetry" type="primary" :loading="command.busy.value" @click="mutate('retry')">
          <RotateCcw v-if="!command.busy.value" :size="16" />{{ t('Retry Run') }}
        </el-button>
      </div>
    </div>
    <Failure :error="details.error.value || command.error.value" />
    <div v-if="run" class="badge-row run-meta">
      <Status :value="run.status" />
      <template v-if="isSnapshotRun(run)">
        <span class="snapshot-meta-pill" data-testid="run-detail-snapshot-badge" :title="run.commit_sha ?? run.source_snapshot_id ?? ''">
          <Archive :size="14" /> {{ t('Snapshot') }} · <code>{{ (run.commit_sha ?? run.source_snapshot_id ?? '').slice(0, 12) || '—' }}</code>
        </span>
      </template>
      <template v-else>
        <span><GitBranch :size="14" /> {{ run.branch }}</span>
        <code class="sha" :title="run.commit_sha ?? ''">{{ run.commit_sha?.slice(0, 12) ?? '—' }}</code>
      </template>
      <span v-if="run.external_build_number != null" class="meta">{{ t('Jenkins Build') }} #{{ run.external_build_number }}</span>
      <span class="meta">{{ time(run.created_at) }}</span>
      <span v-if="run.cancel_requested_at || cancelAccepted" class="meta">{{ t('Cancellation requested') }}</span>
      <a v-if="evidence" href="#gate" class="nav-btn nav-btn--subtle nav-btn--sm">{{ t('Quality Gate Decision') }} · {{ t(evidence.decision.verdict) }}</a>
      <a v-if="canDiagnose(run.status)" href="#diagnostics" class="nav-btn nav-btn--subtle nav-btn--sm">{{ t('Failure Diagnostics') }}</a>
    </div>
    <el-alert
      v-if="runFailureReason"
      type="error"
      show-icon
      :closable="false"
      class="run-failure-alert"
      data-testid="run-failure-reason"
      :title="t('Run Failure Reason')"
    >
      <p class="run-failure-text">{{ runFailureReason.text }}</p>
      <p v-if="runFailureReason.code" class="failure-meta">
        <span>{{ t('Error Code') }}: <code>{{ runFailureReason.code }}</code></span>
      </p>
    </el-alert>
    <div class="execution">
      <section class="panel" v-loading="details.busy.value && !run">
        <div class="section-head"><h2>{{ t('Stage Execution Timeline') }}</h2></div>
        <ol v-if="stages.length" class="timeline">
          <li v-for="stage in stages" :key="stage.stage_key">
            <strong>{{ t(stage.stage_key) }}</strong><Status :value="stage.status" />
            <span class="meta">{{ time(stage.started_at) }} → {{ time(stage.finished_at) }}</span>
          </li>
        </ol>
        <el-empty v-else-if="run" :description="t('No Stage Executions yet')" :image-size="48" />
      </section>
      <section class="panel">
        <div class="section-head"><h2><Terminal :size="18" /> {{ t('Live Console') }}</h2><div class="toolbar">
          <el-tag effect="plain">{{ t(streamStatus) }}</el-tag>
          <el-checkbox v-model="follow" @change="scroll">{{ t('Follow output') }}</el-checkbox>
          <el-button v-if="streamStatus === 'Disconnected'" size="small" @click="connect">{{ t('Reconnect') }}</el-button>
        </div></div>
        <Failure :error="streamError" />
        <el-alert v-if="expired" class="failure" :title="t('Earlier log records have expired.')" type="warning" :closable="false" />
        <pre ref="consoleEl" class="code-block" tabindex="0" :aria-label="t('Live Console')"><code><template v-if="logs.length"><span v-for="item in logs" :key="item.id">{{ item.text }}</span></template><template v-else>{{ t('No console output yet') }}</template></code></pre>
      </section>
    </div>
    <section class="panel" v-loading="tests.busy.value && report === undefined">
      <div class="section-head"><h2>{{ t('Traditional Test Report') }}</h2>
        <el-button v-if="report" :loading="junit.busy.value" @click="showReport">{{ t('View Sanitized JUnit Report') }}</el-button>
      </div>
      <Failure :error="tests.error.value" />
      <dl v-if="report" class="stats"><div v-for="(key, index) in counts" :key="key"><dt>{{ t(countLabels[index]) }}</dt><dd>{{ number(report[key]) }}</dd></div></dl>
      <el-empty v-else-if="report === null" :description="t('No test report imported yet')" :image-size="48" />
    </section>
    <section class="panel" data-testid="ai-evaluation" v-loading="evaluation.busy.value && !evalRuns && !notEvaluated">
      <div class="section-head">
        <h2>{{ t('AI Evaluation') }}</h2>
        <el-tag v-if="notEvaluated" type="danger">{{ t('Not Evaluated') }}</el-tag>
        <el-tag v-else-if="evalSkippedByUpstream || evalDisabled" type="info">{{ t('SKIPPED') }}</el-tag>
        <Status v-else-if="evalRun" :value="evalRun.status" />
      </div>
      <el-alert v-if="notEvaluated" type="error" show-icon :closable="false"
        :title="t('Not Evaluated · Release Blocked')"
        :description="t('No valid AI evaluation report was produced. Protected delivery cannot proceed, even if traditional unit tests passed.')" />
      <el-alert v-else-if="evalSkippedByUpstream" type="info" show-icon :closable="false"
        :title="t('AI evaluation skipped due to earlier stage failure')" />
      <el-alert v-else-if="evalDisabled" type="info" show-icon :closable="false"
        :title="t('AI evaluation was disabled for this run')" />
      <Failure :error="evaluation.error.value" />
      <div v-if="evalRun && evalRunEngineChips.length" class="badge-row eval-engine-badges" data-testid="run-eval-engine-badges">
        <el-tag
          v-for="chip in evalRunEngineChips"
          :key="chip.provider + '@' + (chip.version ?? '')"
          size="small"
          effect="plain"
          :type="chip.status === 'ERROR' ? 'danger' : chip.status === 'SKIPPED' ? 'info' : 'primary'"
        >{{ chip.label }}</el-tag>
      </div>
      <RouterLink v-if="evalRun" :to="evaluationPath(evalRun.id)">{{ t('Eval Run') }} · {{ evalRun.id }}</RouterLink>
      <p v-else-if="evalRuns && !notEvaluated && !evalSkippedByUpstream && !evalDisabled" class="meta">{{ t('No AI evaluation report yet') }}</p>
    </section>
    <Failure :error="gate.error.value || reviewError" />
    <section v-if="gateReview" class="panel" data-testid="gate-human-review">
      <div class="section-head">
        <h2>{{ t('Gate Human Review') }}</h2>
        <el-tag :type="gateReview.status === 'APPROVED' ? 'success' : gateReview.status === 'PENDING' ? 'warning' : 'danger'">{{ t(gateReview.status) }}</el-tag>
      </div>
      <div class="badge-row">
        <el-tag v-for="reason in gateReview.trigger_reasons_json" :key="reason" size="small" effect="plain">{{ reason }}</el-tag>
        <span class="meta">{{ t('Due At') }}: {{ time(gateReview.due_at) }}</span>
        <span v-if="gateReview.decided_by" class="meta">{{ t('Decided By') }}: {{ gateReview.decided_by }} ({{ time(gateReview.decided_at) }})</span>
        <RouterLink v-if="reviewEvalRunId" :to="evaluationPath(reviewEvalRunId)" class="nav-btn nav-btn--subtle nav-btn--sm" data-testid="gate-review-eval-link">
          {{ t('Open Evaluation') }}
        </RouterLink>
      </div>
      <div v-if="gateReview.pending_cases_json?.length" class="pending-cases section-gap" data-testid="gate-review-pending-cases">
        <h3>{{ t('Pending Cases') }} ({{ gateReview.pending_cases_json.length }})</h3>
        <ul class="pending-case-list">
          <li v-for="item in gateReview.pending_cases_json" :key="item.case_key">
            <div class="badge-row">
              <RouterLink v-if="reviewEvalRunId" :to="{ path: evaluationPath(reviewEvalRunId), query: { case_key: item.case_key } }">
                <code>{{ item.case_key }}</code>
              </RouterLink>
              <code v-else>{{ item.case_key }}</code>
              <el-tag v-if="item.derived_status" size="small" type="warning" effect="plain">{{ t(item.derived_status) }}</el-tag>
              <el-tag v-for="r in item.reasons ?? []" :key="r" size="small" effect="plain">{{ t(r) }}</el-tag>
            </div>
          </li>
        </ul>
      </div>
      <p v-if="gateReview.decision_note" class="meta section-gap">{{ gateReview.decision_note }}</p>
      <Failure :error="adjudicate.error.value" />
      <div v-if="gateReview.status === 'PENDING' && isAdmin" class="form-stack section-gap">
        <el-input v-model="reviewNote" :placeholder="t('Review Decision Note')" :aria-label="t('Review Decision Note')" />
        <div class="toolbar">
          <el-button type="primary" :loading="adjudicate.busy.value" :disabled="!reviewNote.trim()" @click="submitReview('APPROVE')">{{ t('Approve Gate Review') }}</el-button>
          <el-button type="danger" :loading="adjudicate.busy.value" :disabled="!reviewNote.trim()" @click="submitReview('REJECT')">{{ t('Reject Gate Review') }}</el-button>
        </div>
      </div>
      <p v-else-if="gateReview.status === 'PENDING'" class="meta section-gap" data-testid="gate-review-non-admin-note">
        {{ t('Only workspace admins can adjudicate pending gate human reviews.') }}
      </p>
    </section>
    <GateDecisionCard v-if="evidence" id="gate" :run-id="runId" :evidence="evidence"
      :project-id="run?.project_id" :eval-run-id="evalRun?.id ?? evidence.decision.eval_run_id ?? null"
      :eval-run-status="evalRun?.status ?? null" :is-admin="isAdmin" :current-baseline-id="currentBaselineId"
      :run-status="run?.status ?? null" :trigger-type="run?.trigger_type ?? null" :gate-review-status="gateReview?.status ?? null"
      @waived="applyWaiver" @baseline-updated="currentBaselineId = $event" />
    <section v-if="run && canDiagnose(run.status)" id="diagnostics" class="panel">
      <div class="section-head"><h2>{{ t('Failure Diagnostics') }}</h2>
        <div class="toolbar">
          <el-button :aria-expanded="diagnosticsOpen" @click="diagnosticsOpen = !diagnosticsOpen">{{ t(diagnosticsOpen ? 'Close' : 'View Reports') }}</el-button>
          <RouterLink :to="{ path: '/diagnostics', query: { project_id: run.project_id, run_id: run.id } }">{{ t('Open Failure Diagnostics') }}</RouterLink>
        </div>
      </div>
      <RunDiagnostics v-if="diagnosticsOpen" :run-id="run.id" />
    </section>
    <el-drawer v-model="reportOpen" :title="t('View Sanitized JUnit Report')" size="min(760px, 94vw)">
      <Failure :error="junit.error.value" />
      <div v-loading="junit.busy.value && !reportText"><pre class="code-block">{{ reportText || '—' }}</pre></div>
    </el-drawer>
  </section>
</template>

<style scoped>
h1 code { font-weight: 500; color: var(--muted); font-size: .8em; }
.run-meta { gap: 12px 14px; color: var(--text); overflow-wrap: break-word; }
.run-meta .sha { background: var(--surface); border: 1px solid var(--border); white-space: nowrap; }
.snapshot-meta-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 2px 9px;
  border-radius: 7px;
  background: var(--active);
  color: var(--accent);
  font-size: 12.5px;
  font-weight: 550;
}
.run-meta a { font-size: 13px; font-weight: 550; }
.run-failure-alert { margin-block: 4px; }
.run-failure-text { margin: 0; font-size: 13px; line-height: 1.5; word-break: break-word; }
.execution { display: grid; gap: 18px; grid-template-columns: minmax(0, 1fr); }
.execution h2 { display: inline-flex; align-items: center; gap: 8px; }
.timeline { list-style: none; padding: 0; margin: 0; max-height: 45vh; overflow-y: auto; scrollbar-width: thin; font-variant-numeric: tabular-nums; }
.timeline li {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: center;
  gap: 6px 10px;
  padding-block: 12px;
  border-top: 1px solid var(--border);
  overflow-wrap: break-word;
}

.timeline strong { font-size: 13px; font-weight: 600; }
.timeline .meta { font-size: 12px; grid-column: 1 / -1; }
.execution .code-block { min-height: 190px; max-height: 45vh; }
.execution .toolbar { gap: 8px; }
.pending-cases h3 { margin: 0 0 8px; font-size: 13.5px; }
.pending-case-list { margin: 0; padding-inline-start: 18px; display: grid; gap: 6px; }
#gate, #diagnostics { scroll-margin-top: 84px; }
@media (width >= 1140px) {
  .execution { grid-template-columns: minmax(305px, 34%) minmax(0, 1fr); }
  .execution .section-head { min-height: 32px; }
  .execution .panel { display: flex; flex-direction: column; }
  .execution .code-block { flex: 1; }
}
</style>
