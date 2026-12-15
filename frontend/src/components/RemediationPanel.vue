<script setup lang="ts">
import { ElSkeleton } from 'element-plus'
import { RefreshCw } from 'lucide-vue-next'
import { computed, reactive, ref, watch } from 'vue'
import { useApi } from '../api'
import { useAction } from '../async'
import { projectPath, remediationPath, runPath, type DiagnosticReport, type Project, type RemediationProposal } from '../contracts'
import { useIdempotencyKey, useLatest } from '../evaluation'
import { t, time } from '../i18n'
import Failure from './Failure.vue'
import Status from './Status.vue'

const props = defineProps<{ runId: string; reports: DiagnosticReport[] }>()
const api = useApi(), action = useAction(), download = useAction()
const refresh = ref(0), reportId = ref(''), sourcePaths = ref('')
const notes = reactive<Record<string, string>>({})
const reviewOnly = reactive<Record<string, boolean>>({})
const candidates = reactive<Record<string, { branch?: string; commit_sha?: string }>>({})
const openPatch = ref<RemediationProposal>()
const keys = new Map<string, ReturnType<typeof useIdempotencyKey>>()

const proposals = useLatest(() => [props.runId, refresh.value] as const, async ([id], signal) =>
  (await api.all<RemediationProposal>(runPath(id) + '/remediations', signal))
    .filter((item): item is RemediationProposal => Boolean(item && typeof item.status === 'string')),
  { keepPrevious: (next, previous) => Boolean(previous && next[0] === previous[0]) })
const membership = useLatest(() => '', (_, signal) => api.json<{ role: string }>('/auth/me', { signal }))
const admin = computed(() => membership.data.value?.role === 'admin')
const canRequest = computed(() => admin.value || membership.data.value?.role === 'operator')
const projectId = computed(() => canRequest.value ? proposals.data.value?.find(item => item.status === 'PROPOSED')?.project_id : undefined)
const project = useLatest(projectId, (id, signal) => id ? api.json<Project>(projectPath(id), { signal }) : Promise.resolve(undefined))
const remote = computed(() => project.data.value?.provider === 'github' || project.data.value?.provider === 'gitee')

const paths = computed(() => [...new Set(sourcePaths.value.split(/\r?\n/).map(path => path.trim()).filter(Boolean))])
const canGenerate = computed(() => canRequest.value && props.reports.some(report => report.id === reportId.value) &&
  paths.value.length > 0 && paths.value.length <= 8)
const busy = computed(() => proposals.busy.value || action.busy.value)

watch(() => props.runId, () => {
  reportId.value = ''
  sourcePaths.value = ''
  openPatch.value = undefined
  keys.clear()
})

function isRemote(proposal: RemediationProposal) {
  return remote.value && proposal.project_id === project.data.value?.id
}

function canReviewOnly(proposal: RemediationProposal) {
  return isRemote(proposal) && proposal.status === 'PROPOSED'
}

function verificationInput(proposal: RemediationProposal) {
  if (!canRequest.value || proposal.status !== 'PROPOSED' || !proposal.patch_sha256 || project.data.value?.id !== proposal.project_id) return
  const version = { version_no: proposal.version_no }
  if (project.data.value.provider === 'local') return version
  const candidate = candidates[reviewKey(proposal)]
  const branch = candidate?.branch?.trim()
  const commit_sha = candidate?.commit_sha?.trim()
  if (!isRemote(proposal) || !branch || branch === proposal.target_branch || branch === project.data.value.default_branch ||
    !commit_sha || !/^(?:[0-9a-f]{40}|[0-9a-f]{64})$/.test(commit_sha)) return
  return { ...version, branch, commit_sha }
}

function setCandidate(proposal: RemediationProposal, field: 'branch' | 'commit_sha', value: string) {
  const key = reviewKey(proposal)
  candidates[key] = { ...candidates[key], [field]: value }
}

function reviewKey(proposal: RemediationProposal) {
  return proposal.id + '/' + proposal.version_no + '/' + proposal.patch_sha256
}

function canApprove(proposal: RemediationProposal) {
  return !!proposal.patch_sha256 && (proposal.status === 'VERIFIED_PASS' ||
    (canReviewOnly(proposal) && reviewOnly[reviewKey(proposal)] === true))
}

function canReject(proposal: RemediationProposal) {
  return ['PROPOSED', 'VERIFIED_PASS', 'VERIFIED_BLOCKED'].includes(proposal.status)
}

function canCancel(proposal: RemediationProposal) {
  return ['DRAFT', 'PROPOSED', 'VERIFYING'].includes(proposal.status) && !proposal.cancel_requested_at
}

function note(proposal: RemediationProposal) {
  return notes[reviewKey(proposal)]?.trim() ?? ''
}

function submit(path: string, body: object) {
  return action.run(async () => {
    const runId = props.runId
    const scope = runId + path
    const key = keys.get(scope) ?? useIdempotencyKey()
    keys.set(scope, key)
    const result = await api.json<RemediationProposal>(path, { method: 'POST', body, idempotencyKey: key.forBody(body) })
    keys.delete(scope)
    if (props.runId !== runId) return
    const list = proposals.data.value ?? []
    proposals.data.value = list.some(item => item.id === result.id)
      ? list.map(item => item.id === result.id ? result : item) : [result, ...list]
  })
}

function generate() {
  if (busy.value || !canGenerate.value) return
  return submit('/diagnostics/' + encodeURIComponent(reportId.value) + '/remediations', { source_paths: paths.value })
}

function verify(proposal: RemediationProposal) {
  const body = verificationInput(proposal)
  if (busy.value || !body) return
  return submit(remediationPath(proposal.id) + '/verify', body)
}

function decide(proposal: RemediationProposal, command: 'approve' | 'reject' | 'cancel') {
  if (!admin.value || busy.value) return
  const decision_note = note(proposal)
  const version = { version_no: proposal.version_no }
  const path = remediationPath(proposal.id) + '/' + command
  if (command === 'approve' && decision_note && canApprove(proposal)) {
    return submit(path, {
      ...version, decision_note, patch_sha256: proposal.patch_sha256,
      ...(proposal.status === 'PROPOSED' && { review_only: true }),
    })
  }
  if (command === 'reject' && decision_note && canReject(proposal)) return submit(path, { ...version, decision_note })
  if (command === 'cancel' && canCancel(proposal)) return submit(path, version)
}

async function readPatch(id: string, signal?: AbortSignal) {
  return (await api.request(remediationPath(id) + '/patch', { accept: 'text/x-diff', signal })).text()
}

const patch = useLatest(openPatch, (proposal, signal) => proposal ? readPatch(proposal.id, signal) : Promise.resolve(undefined))
function isOpen(proposal: RemediationProposal) {
  return openPatch.value?.id === proposal.id && openPatch.value.patch_sha256 === proposal.patch_sha256
}

function downloadPatch(proposal: RemediationProposal) {
  return download.run(async () => {
    const patchText = (isOpen(proposal) ? patch.data.value : undefined) ?? await readPatch(proposal.id)
    const url = URL.createObjectURL(new Blob([patchText], { type: 'text/plain;charset=utf-8' }))
    const link = document.createElement('a')
    link.href = url
    link.download = 'remediation-' + encodeURIComponent(proposal.id) + '.patch'
    link.click()
    setTimeout(() => URL.revokeObjectURL(url), 0)
  })
}
</script>

<template>
  <section class="panel form-stack">
    <div class="section-head">
      <h2>{{ t('Remediation Proposals') }}</h2>
      <el-button size="small" :loading="proposals.busy.value" :disabled="action.busy.value" @click="refresh++"><RefreshCw v-if="!proposals.busy.value" :size="14" />{{ t('Refresh') }}</el-button>
    </div>
    <Failure :error="proposals.error.value || action.error.value || membership.error.value || project.error.value || download.error.value" />
    <form v-if="canRequest && reports.length" class="form-stack" @submit.prevent="generate">
      <div class="grid">
        <label>{{ t('Diagnostic Report') }}
          <el-select v-model="reportId" :placeholder="t('Select a diagnostic report')" :disabled="busy">
            <el-option v-for="item in reports" :key="item.id" :value="item.id"
              :label="[time(item.created_at), item.root_cause_category || item.id].join(' · ')" />
          </el-select>
        </label>
        <label>{{ t('Source Paths (one per line, up to 8)') }}
          <el-input v-model="sourcePaths" type="textarea" :rows="2" :disabled="busy" />
        </label>
      </div>
      <el-button native-type="submit" type="primary" size="small" :disabled="busy || !canGenerate">{{ t('Generate Proposal') }}</el-button>
    </form>
    <p v-if="proposals.data.value?.length === 0" class="meta">{{ t('No remediation proposals yet') }}</p>
    <article v-for="proposal in proposals.data.value" :key="proposal.id" class="panel form-stack">
      <div class="badge-row">
        <Status :value="proposal.status" />
        <el-tag size="small" effect="plain">{{ t(proposal.routing_tier) }}</el-tag>
        <RouterLink v-if="proposal.verification_run_id" :to="runPath(proposal.verification_run_id)">{{ t('Verification Run') }}</RouterLink>
      </div>
      <div class="meta">{{ t('Proposal Branch') }} · <code>{{ proposal.proposal_branch }}</code></div>
      <div v-if="proposal.summary">{{ proposal.summary }}</div>
      <div v-if="proposal.touched_files_json?.length">
        <div class="meta">{{ t('Touched Files') }}</div>
        <ul class="touched-files"><li v-for="file in proposal.touched_files_json" :key="file"><code>{{ file }}</code></li></ul>
      </div>
      <p v-if="proposal.failure_code" class="meta">{{ t('Failure Reason') }} · {{ proposal.failure_code }}</p>
      <div v-if="canReviewOnly(proposal)" class="grid">
        <label>{{ t('Remote Verification Branch') }}
          <el-input :model-value="candidates[reviewKey(proposal)]?.branch" :disabled="busy" @update:model-value="setCandidate(proposal, 'branch', $event)" />
        </label>
        <label>{{ t('Remote Verification Commit SHA') }}
          <el-input :model-value="candidates[reviewKey(proposal)]?.commit_sha" :disabled="busy" @update:model-value="setCandidate(proposal, 'commit_sha', $event)" />
        </label>
      </div>
      <div v-if="canRequest && proposal.patch_sha256" class="toolbar">
        <el-button size="small" :aria-expanded="isOpen(proposal)" @click="openPatch = isOpen(proposal) ? undefined : proposal">
          {{ t(isOpen(proposal) ? 'Hide Diff' : 'Preview Diff') }}
        </el-button>
        <el-button size="small" :disabled="download.busy.value" @click="downloadPatch(proposal)">{{ t('Download Patch') }}</el-button>
        <el-button v-if="proposal.status === 'PROPOSED'" size="small" :disabled="busy || !verificationInput(proposal)" @click="verify(proposal)">{{ t('Verify in Isolated Sandbox') }}</el-button>
      </div>
      <template v-if="isOpen(proposal)">
        <Failure :error="patch.error.value" />
        <div v-if="patch.busy.value" role="status" :aria-label="t('Loading')"><ElSkeleton :rows="2" animated /></div>
        <pre v-else-if="patch.data.value !== undefined" class="code-block">{{ patch.data.value }}</pre>
      </template>
      <div v-if="admin && (canReject(proposal) || canCancel(proposal))" class="form-stack">
        <label v-if="canReject(proposal)">{{ t('Decision Note') }}
          <el-input v-model="notes[reviewKey(proposal)]" type="textarea" :rows="2" required :disabled="busy" />
        </label>
        <el-checkbox v-if="canReviewOnly(proposal)" v-model="reviewOnly[reviewKey(proposal)]" :disabled="busy">{{ t('Approve for review only') }}</el-checkbox>
        <div class="toolbar">
          <el-button v-if="canReject(proposal)" size="small" type="primary" :disabled="busy || !note(proposal) || !canApprove(proposal)" @click="decide(proposal, 'approve')">{{ t('Approve') }}</el-button>
          <el-button v-if="canReject(proposal)" size="small" type="danger" plain :disabled="busy || !note(proposal)" @click="decide(proposal, 'reject')">{{ t('Reject') }}</el-button>
          <el-button v-if="canCancel(proposal)" size="small" :disabled="busy" @click="decide(proposal, 'cancel')">{{ t('Cancel') }}</el-button>
        </div>
      </div>
    </article>
  </section>
</template>

<style scoped>
.touched-files { display: grid; gap: 4px; margin: 6px 0 0; padding-inline-start: 18px; overflow-wrap: anywhere; }
</style>
