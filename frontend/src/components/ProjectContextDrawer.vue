<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, shallowRef, watch } from 'vue'
import { Check, Copy, FileCode2, Pencil, Plus, ShieldAlert, ShieldCheck, Trash2 } from 'lucide-vue-next'
import { ApiError, useApi } from '../api'
import { useAction } from '../async'
import {
  projectPath,
  sensitivityLevels,
  type ProjectContextNote,
  type ProjectContextView,
} from '../contracts'
import { t, time } from '../i18n'
import Failure from './Failure.vue'
import Status from './Status.vue'

const props = defineProps<{ modelValue: boolean; projectId: string }>()
const emit = defineEmits<{ (event: 'update:modelValue', value: boolean): void }>()

const api = useApi()
const loadingBusy = ref(false)
const loadError = shallowRef<ApiError>()
let loadController: AbortController | null = null
let loadSeq = 0
const noteAction = useAction()
const actingNoteId = ref('')
const role = ref<'local_dev_workspace' | 'test_design' | 'diagnostics'>('local_dev_workspace')
const context = ref<ProjectContextView>()
const notes = ref<ProjectContextNote[]>([])
const copied = ref(false)
const createNoteOpen = ref(false)
const editingNote = ref<ProjectContextNote | null>(null)
const deletingNote = ref<ProjectContextNote | null>(null)

const IO_CONTRACT_TEMPLATE = JSON.stringify({
  endpoint_path: '/invoke',
  question_path: 'question',
  fixed_fields: {},
  answer_path: 'answer',
  sources_path: 'sources',
}, null, 2)

const noteKinds: ProjectContextNote['kind'][] = [
  'SPEC', 'RULE', 'LESSON', 'CONSTRAINT', 'TOOL_CONTRACT', 'STATE_MACHINE', 'IO_CONTRACT',
]

const noteForm = reactive({
  kind: 'RULE' as ProjectContextNote['kind'],
  title: '',
  summary: '',
  sensitivity_level: 'INTERNAL' as ProjectContextNote['sensitivity_level'],
  allow_external_llm: false,
})

const ioContractValidationError = computed(() => {
  if (noteForm.kind !== 'IO_CONTRACT') return ''
  const raw = noteForm.summary.trim()
  if (!raw) return ''
  try {
    const parsed = JSON.parse(raw) as unknown
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return t('Enter a valid JSON object.')
    }
    const obj = parsed as Record<string, unknown>
    const endpoint = obj.endpoint_path
    const question = obj.question_path
    const answer = obj.answer_path
    if (
      typeof endpoint !== 'string' || !endpoint.trim().startsWith('/')
      || typeof question !== 'string' || !question.trim()
      || typeof answer !== 'string' || !answer.trim()
    ) {
      return t('IO_CONTRACT requires JSON object fields: endpoint_path (starting with /), question_path, and answer_path.')
    }
    return ''
  } catch {
    return t('Enter a valid JSON object.')
  }
})

const formattedJson = computed(() => (context.value ? JSON.stringify(context.value, null, 2) : ''))

async function load() {
  loadController?.abort()
  const controller = new AbortController()
  loadController = controller
  const seq = ++loadSeq
  loadingBusy.value = true
  loadError.value = undefined
  try {
    const query = role.value === 'local_dev_workspace' ? '' : `?role=${encodeURIComponent(role.value)}`
    const [ctx, noteList] = await Promise.all([
      api.json<ProjectContextView>(projectPath(props.projectId) + '/context' + query, { signal: controller.signal }),
      api.json<ProjectContextNote[]>(projectPath(props.projectId) + '/context-notes', { signal: controller.signal }),
    ])
    if (controller.signal.aborted || seq !== loadSeq) return
    context.value = ctx
    notes.value = Array.isArray(noteList) ? noteList : []
  } catch (cause) {
    if (controller.signal.aborted || seq !== loadSeq) return
    loadError.value = cause instanceof ApiError
      ? cause
      : new ApiError(0, 'CLIENT_ERROR', cause instanceof Error ? cause.message : typeof cause === 'string' ? cause : '')
  } finally {
    if (seq === loadSeq) loadingBusy.value = false
  }
}

watch(() => props.modelValue, open => {
  if (open) void load()
  else {
    loadController?.abort()
    loadController = null
  }
}, { immediate: true })

watch(role, () => {
  if (props.modelValue) void load()
})

onBeforeUnmount(() => {
  loadController?.abort()
  loadController = null
})

function onNoteSensitivityChange() {
  if (noteForm.sensitivity_level === 'RESTRICTED') noteForm.allow_external_llm = false
}

function onNoteKindChange(nextKind: ProjectContextNote['kind']) {
  if (nextKind === 'IO_CONTRACT' && !noteForm.summary.trim()) {
    noteForm.summary = IO_CONTRACT_TEMPLATE
  }
}

function insertIoContractTemplate() {
  noteForm.summary = IO_CONTRACT_TEMPLATE
}

function resetNoteForm() {
  editingNote.value = null
  noteForm.kind = 'RULE'
  noteForm.title = ''
  noteForm.summary = ''
  noteForm.sensitivity_level = 'INTERNAL'
  noteForm.allow_external_llm = false
  noteAction.error.value = undefined
}

function toggleCreateNote() {
  if (createNoteOpen.value && !editingNote.value) {
    createNoteOpen.value = false
    return
  }
  resetNoteForm()
  createNoteOpen.value = true
}

function startEditNote(note: ProjectContextNote) {
  editingNote.value = note
  noteForm.kind = note.kind
  noteForm.title = note.title
  noteForm.summary = note.kind === 'IO_CONTRACT'
    ? JSON.stringify(note.body_json, null, 2)
    : typeof note.body_json.summary === 'string'
      ? note.body_json.summary
      : JSON.stringify(note.body_json, null, 2)
  noteForm.sensitivity_level = note.sensitivity_level
  noteForm.allow_external_llm = note.allow_external_llm
  noteAction.error.value = undefined
  createNoteOpen.value = true
}

function cancelNoteForm() {
  createNoteOpen.value = false
  resetNoteForm()
}

function parseNoteBody(): Record<string, unknown> {
  const raw = noteForm.summary.trim()
  if (noteForm.kind !== 'IO_CONTRACT') {
    if (editingNote.value && editingNote.value.kind !== 'IO_CONTRACT') {
      return { ...editingNote.value.body_json, summary: raw }
    }
    return { summary: raw }
  }
  let parsed: unknown
  try {
    parsed = JSON.parse(raw)
  } catch {
    throw new ApiError(422, 'INVALID_JSON', t('Enter a valid JSON object.'))
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new ApiError(422, 'INVALID_JSON', t('Enter a valid JSON object.'))
  }
  const obj = parsed as Record<string, unknown>
  if (
    typeof obj.endpoint_path !== 'string' || !obj.endpoint_path.trim().startsWith('/')
    || typeof obj.question_path !== 'string' || !obj.question_path.trim()
    || typeof obj.answer_path !== 'string' || !obj.answer_path.trim()
  ) {
    throw new ApiError(
      422,
      'INVALID_IO_CONTRACT',
      t('IO_CONTRACT requires JSON object fields: endpoint_path (starting with /), question_path, and answer_path.'),
    )
  }
  return obj
}

async function saveNote() {
  if (!noteForm.title.trim() || !noteForm.summary.trim()) return
  await noteAction.run(async () => {
    const body = parseNoteBody()
    if (editingNote.value) {
      await api.json<ProjectContextNote>(
        `${projectPath(props.projectId)}/context-notes/${encodeURIComponent(editingNote.value.id)}`,
        {
          method: 'PATCH',
          body: {
            version_no: editingNote.value.version_no,
            kind: noteForm.kind,
            title: noteForm.title.trim(),
            body_json: body,
            sensitivity_level: noteForm.sensitivity_level,
            allow_external_llm: noteForm.allow_external_llm,
          },
        },
      )
    } else {
      await api.json<ProjectContextNote>(projectPath(props.projectId) + '/context-notes', {
        method: 'POST',
        body: {
          kind: noteForm.kind,
          title: noteForm.title.trim(),
          body_json: body,
          sensitivity_level: noteForm.sensitivity_level,
          allow_external_llm: noteForm.allow_external_llm,
        },
      })
    }
    createNoteOpen.value = false
    resetNoteForm()
    await load()
  })
}

async function reviewNote(note: ProjectContextNote, decision: 'APPROVED' | 'REJECTED') {
  actingNoteId.value = note.id
  try {
    await noteAction.run(async () => {
      await api.json<ProjectContextNote>(
        `${projectPath(props.projectId)}/context-notes/${encodeURIComponent(note.id)}/review`,
        {
          method: 'POST',
          body: {
            version_no: note.version_no,
            expected_content_sha256: note.content_sha256,
            decision,
          },
        },
      )
      await load()
    })
  } finally {
    actingNoteId.value = ''
  }
}

function requestDeleteNote(note: ProjectContextNote) {
  noteAction.error.value = undefined
  deletingNote.value = note
}

async function confirmDeleteNote() {
  const note = deletingNote.value
  if (!note) return
  actingNoteId.value = note.id
  try {
    await noteAction.run(async () => {
      await api.request(
        `${projectPath(props.projectId)}/context-notes/${encodeURIComponent(note.id)}`,
        { method: 'DELETE' },
      )
      if (editingNote.value?.id === note.id) {
        createNoteOpen.value = false
        resetNoteForm()
      }
      deletingNote.value = null
      await load()
    })
  } finally {
    actingNoteId.value = ''
  }
}

async function copyJson() {
  if (!formattedJson.value) return
  try {
    await navigator.clipboard?.writeText(formattedJson.value)
    copied.value = true
    window.setTimeout(() => { copied.value = false }, 1800)
  } catch { /* ignore */ }
}
</script>

<template>
  <el-dialog
    :model-value="modelValue"
    :title="t('Project Context') + ' (schema_version=1)'"
    width="min(760px, 94vw)"
    @close="emit('update:modelValue', false)"
  >
    <div v-loading="loadingBusy && !context" class="ctx-body">
      <div class="role-bar">
        <label class="role-label">
          <span class="meta">{{ t('Context Role') }}</span>
          <el-select v-model="role" size="small" data-testid="context-role-select" style="width: min(240px, 100%)">
            <el-option value="local_dev_workspace" :label="t('local_dev_workspace')" />
            <el-option value="test_design" :label="t('test_design')" />
            <el-option value="diagnostics" :label="t('diagnostics')" />
          </el-select>
        </label>
        <el-button size="small" type="primary" plain data-testid="new-context-note-btn" @click="toggleCreateNote">
          <Plus :size="13" />{{ t('Add Context Note') }}
        </el-button>
      </div>

      <Failure :error="loadError || noteAction.error.value" />

      <div v-if="createNoteOpen" class="note-form" data-testid="context-note-form">
        <el-alert
          v-if="editingNote?.review_status === 'APPROVED'"
          type="warning"
          :closable="false"
          show-icon
          :title="t('Editing an approved context note resets its review status to DRAFT and requires re-approval.')"
        />
        <div class="two-col">
          <label>{{ t('Note Kind') }}
            <el-select v-model="noteForm.kind" size="small" data-testid="context-note-kind-select" @change="onNoteKindChange">
              <el-option v-for="k in noteKinds" :key="k" :value="k" :label="k" />
            </el-select>
          </label>
          <label>{{ t('Sensitivity') }}
            <el-select v-model="noteForm.sensitivity_level" size="small" @change="onNoteSensitivityChange">
              <el-option v-for="lvl in sensitivityLevels" :key="lvl" :value="lvl" :label="t(lvl)" />
            </el-select>
          </label>
        </div>
        <label>{{ t('Title') }}<el-input v-model="noteForm.title" data-testid="context-note-title-input" maxlength="200" /></label>
        <div class="note-content-field">
          <div class="note-content-head">
            <span>{{ t(noteForm.kind === 'IO_CONTRACT' ? 'IO_CONTRACT Schema (JSON)' : 'Note Content') }}</span>
            <el-button
              v-if="noteForm.kind === 'IO_CONTRACT'"
              size="small"
              link
              type="primary"
              data-testid="insert-io-contract-template-btn"
              @click="insertIoContractTemplate"
            >
              {{ t('Insert IO_CONTRACT Template') }}
            </el-button>
          </div>
          <el-input
            v-model="noteForm.summary"
            data-testid="context-note-content-input"
            type="textarea"
            :rows="noteForm.kind === 'IO_CONTRACT' ? 7 : 3"
          />
          <span v-if="noteForm.kind === 'IO_CONTRACT'" class="meta">
            {{ t('Required JSON fields: endpoint_path, question_path, answer_path (optional: fixed_fields, sources_path, abstain_signal, refusal_signal, tool_calls_path).') }}
          </span>
          <span v-if="ioContractValidationError" class="invalid" data-testid="io-contract-validation-error">
            {{ ioContractValidationError }}
          </span>
        </div>
        <div class="toolbar">
          <el-checkbox v-model="noteForm.allow_external_llm" :disabled="noteForm.sensitivity_level === 'RESTRICTED'">
            {{ t('Allow External LLM') }}
          </el-checkbox>
          <el-button size="small" @click="cancelNoteForm">{{ t('Cancel') }}</el-button>
          <el-button
            size="small"
            type="primary"
            data-testid="save-context-note-btn"
            :loading="noteAction.busy.value"
            :disabled="!noteForm.title.trim() || !noteForm.summary.trim()"
            @click="saveNote"
          >{{ t(editingNote ? 'Update Note' : 'Save') }}</el-button>
        </div>
      </div>

      <template v-if="context">
        <div class="ctx-meta-grid">
          <div class="ctx-tile">
            <span class="meta">{{ t('Schema Version') }}</span>
            <strong>v{{ context.schema_version }} · {{ context.consumer_role }}</strong>
          </div>
          <div class="ctx-tile">
            <span class="meta">{{ t('Provenance Digest') }}</span>
            <code :title="context.provenance.digest_sha256">{{ context.provenance.digest_sha256.slice(0, 16) }}…</code>
          </div>
        </div>

        <div class="egress-banner" :class="context.effective_egress.external_llm_allowed ? 'allowed' : 'blocked'">
          <component :is="context.effective_egress.external_llm_allowed ? ShieldCheck : ShieldAlert" :size="18" />
          <div>
            <strong>{{ t('External LLM Egress') }} · {{ t(context.effective_egress.external_llm_allowed ? 'Allowed' : 'Blocked') }}</strong>
            <div class="meta">{{ t(context.effective_egress.reason) }}</div>
          </div>
        </div>

        <div class="ctx-section">
          <div class="badge-row">
            <strong>{{ context.projection.identity.name }}</strong>
            <el-tag size="small">{{ t(context.projection.identity.source_kind) }}</el-tag>
            <Status :value="context.projection.local_workspace_summary.overall_status" />
            <el-tag
              v-if="context.projection.capabilities?.local_runtime_logs === 'DISABLED'"
              size="small"
              type="info"
            >{{ t('LOCAL_LOGS_DISABLED') }}</el-tag>
          </div>
          <div class="meta">
            {{ t('Services running') }}: {{ context.projection.local_workspace_summary.running_services }} / {{ context.projection.local_workspace_summary.total_services }}
            · {{ t('Last updated') }}: {{ time(context.provenance.generated_at) }}
          </div>
          <div
            v-if="context.projection.local_bindings.some(b => (b.external_dependencies?.length ?? 0) > 0)"
            class="badge-row"
          >
            <span class="meta">{{ t('External Dependencies (Manual)') }}:</span>
            <el-tag
              v-for="dep in context.projection.local_bindings.flatMap(b => b.external_dependencies ?? [])"
              :key="dep.name + dep.source"
              size="small"
              type="warning"
            >
              {{ dep.name }}
            </el-tag>
          </div>
        </div>

        <div v-if="context.projection.knowledge_snapshots?.length" class="ctx-section">
          <strong>{{ t('Knowledge Snapshots') }} ({{ context.projection.knowledge_snapshots.length }})</strong>
          <div class="badge-row">
            <el-tag
              v-for="snap in context.projection.knowledge_snapshots"
              :key="snap.snapshot_id"
              size="small"
              :type="snap.authority_tier === 'T1' || snap.authority_tier === 'T2' ? 'success' : 'warning'"
            >
              {{ snap.authority_tier }} · {{ snap.content_sha256.slice(0, 10) }} ({{ snap.captured_item_count }})
            </el-tag>
          </div>
        </div>

        <div v-if="context.projection.failure_categories?.length" class="ctx-section">
          <strong>{{ t('Recent Failure Categories') }}</strong>
          <div class="badge-row">
            <el-tag
              v-for="fc in context.projection.failure_categories"
              :key="fc.category"
              size="small"
              type="danger"
              effect="plain"
            >
              {{ fc.category }} ({{ fc.failed_count }})
            </el-tag>
          </div>
        </div>

        <div class="ctx-section" data-testid="context-notes-section">
          <strong>{{ t('Project Context Notes') }} ({{ notes.length }})</strong>
          <div v-if="!notes.length" class="meta">{{ t('No context notes yet.') }}</div>
          <div v-else class="notes-list">
            <article v-for="note in notes" :key="note.id" class="note-row" :data-testid="'context-note-' + note.id">
              <div class="note-main">
                <div class="badge-row">
                  <strong>{{ note.title }}</strong>
                  <el-tag size="small" effect="plain">{{ note.kind }}</el-tag>
                  <el-tag
                    size="small"
                    :type="note.review_status === 'APPROVED' ? 'success' : note.review_status === 'REJECTED' ? 'danger' : 'warning'"
                  >{{ t(note.review_status) }}</el-tag>
                  <el-tag v-if="!note.allow_external_llm" size="small" type="info">{{ t('EXTERNAL_LLM_DISALLOWED') }}</el-tag>
                </div>
                <div class="meta">{{ typeof note.body_json.summary === 'string' ? note.body_json.summary : JSON.stringify(note.body_json) }}</div>
              </div>
              <div class="toolbar">
                <el-button
                  v-if="note.review_status !== 'APPROVED'"
                  size="small"
                  type="success"
                  plain
                  :loading="actingNoteId === note.id && noteAction.busy.value"
                  :disabled="noteAction.busy.value"
                  @click="reviewNote(note, 'APPROVED')"
                >{{ t('Approve') }}</el-button>
                <el-button
                  v-if="note.review_status === 'DRAFT'"
                  size="small"
                  type="danger"
                  plain
                  :loading="actingNoteId === note.id && noteAction.busy.value"
                  :disabled="noteAction.busy.value"
                  @click="reviewNote(note, 'REJECTED')"
                >{{ t('Reject') }}</el-button>
                <el-button
                  size="small"
                  text
                  :data-testid="'edit-context-note-btn-' + note.id"
                  :disabled="noteAction.busy.value"
                  :title="t('Edit')"
                  @click="startEditNote(note)"
                >
                  <Pencil :size="13" />
                </el-button>
                <el-button
                  size="small"
                  text
                  type="danger"
                  :data-testid="'delete-context-note-btn-' + note.id"
                  :disabled="noteAction.busy.value"
                  :title="t('Delete')"
                  @click="requestDeleteNote(note)"
                >
                  <Trash2 :size="13" />
                </el-button>
              </div>
            </article>
          </div>
        </div>

        <details class="ctx-json" open>
          <summary><FileCode2 :size="14" /> {{ t('Raw JSON Preview') }}</summary>
          <pre class="json-box" data-testid="project-context-json"><code>{{ formattedJson }}</code></pre>
        </details>
      </template>
    </div>

    <template #footer>
      <div class="toolbar dialog-footer">
        <el-button v-if="context" @click="copyJson">
          <component :is="copied ? Check : Copy" :size="14" />{{ t(copied ? 'Copied' : 'Copy JSON') }}
        </el-button>
        <el-button type="primary" @click="emit('update:modelValue', false)">{{ t('Close') }}</el-button>
      </div>
    </template>
  </el-dialog>

  <el-dialog
    :model-value="!!deletingNote"
    :title="t('Delete Context Note')"
    width="460px"
    append-to-body
    :close-on-click-modal="false"
    @close="deletingNote = null"
  >
    <div v-if="deletingNote" class="form-stack" data-testid="delete-context-note-dialog">
      <el-alert
        v-if="deletingNote.review_status === 'APPROVED'"
        type="warning"
        show-icon
        :closable="false"
        :title="t('This context note is APPROVED and may be referenced by candidate generation or oracle checks. Deleting it cannot be undone.')"
      />
      <p>
        {{ t('Are you sure you want to delete context note') }}
        <strong>{{ deletingNote.title }}</strong>
        (<code>{{ deletingNote.kind }}</code>)?
      </p>
      <Failure :error="noteAction.error.value" />
    </div>
    <template #footer>
      <div class="toolbar dialog-footer">
        <el-button :disabled="noteAction.busy.value" @click="deletingNote = null">{{ t('Cancel') }}</el-button>
        <el-button
          type="danger"
          data-testid="confirm-delete-context-note-btn"
          :loading="noteAction.busy.value"
          @click="confirmDeleteNote"
        >{{ t('Confirm Delete') }}</el-button>
      </div>
    </template>
  </el-dialog>
</template>

<style scoped>
.ctx-body { display: grid; gap: 14px; min-width: 0; }
.ctx-body > * { min-width: 0; max-width: 100%; box-sizing: border-box; }
.role-bar { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; }
.role-label { display: inline-flex; align-items: center; gap: 8px; }
.two-col { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
.note-form { display: grid; gap: 10px; padding: 12px; border: 1px solid var(--border); border-radius: 10px; background: var(--subtle); }
.note-content-field { display: grid; gap: 6px; }
.note-content-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; font-size: 13px; font-weight: 500; }
.invalid { color: var(--danger); font-size: 12px; }
.notes-list { display: grid; gap: 8px; }
.note-row { display: flex; justify-content: space-between; align-items: flex-start; gap: 10px; padding: 10px; border: 1px solid var(--border); border-radius: 8px; background: var(--surface); flex-wrap: wrap; }
.note-main { display: grid; gap: 4px; flex: 1; min-width: 220px; }
.ctx-meta-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
.ctx-tile { padding: 10px 12px; border-radius: 8px; background: var(--subtle); display: grid; gap: 4px; min-width: 0; overflow: hidden; }
.egress-banner { display: flex; align-items: flex-start; gap: 10px; padding: 12px; border-radius: 10px; border: 1px solid var(--border); min-width: 0; }
.egress-banner.blocked { background: var(--warning-bg); color: var(--warning); }
.egress-banner.allowed { background: var(--success-bg); color: var(--success); }
.ctx-section { display: grid; gap: 6px; min-width: 0; }
.ctx-json { min-width: 0; }
.ctx-json summary { display: inline-flex; align-items: center; gap: 6px; cursor: pointer; font-weight: 600; }
.json-box { margin: 8px 0 0; padding: 12px; border-radius: 8px; background: var(--subtle); border: 1px solid var(--border); max-height: 280px; max-width: 100%; overflow: auto; scrollbar-width: thin; font-size: 12px; box-sizing: border-box; }
@media (width <= 560px) {
  .two-col, .ctx-meta-grid { grid-template-columns: minmax(0, 1fr); }
}
</style>
