<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { Check, Copy, FileCode2, Plus, ShieldAlert, ShieldCheck, Trash2 } from 'lucide-vue-next'
import { useApi } from '../api'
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
const loading = useAction()
const noteAction = useAction()
const role = ref<'local_dev_workspace' | 'test_design' | 'diagnostics'>('local_dev_workspace')
const context = ref<ProjectContextView>()
const notes = ref<ProjectContextNote[]>([])
const copied = ref(false)
const createNoteOpen = ref(false)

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

const formattedJson = computed(() => (context.value ? JSON.stringify(context.value, null, 2) : ''))

function load() {
  return loading.run(async () => {
    const query = role.value === 'local_dev_workspace' ? '' : `?role=${encodeURIComponent(role.value)}`
    const [ctx, noteList] = await Promise.all([
      api.json<ProjectContextView>(projectPath(props.projectId) + '/context' + query),
      api.json<ProjectContextNote[]>(projectPath(props.projectId) + '/context-notes'),
    ])
    context.value = ctx
    notes.value = Array.isArray(noteList) ? noteList : []
  })
}

watch(() => props.modelValue, open => {
  if (open) void load()
}, { immediate: true })

watch(role, () => {
  if (props.modelValue) void load()
})

function onNoteSensitivityChange() {
  if (noteForm.sensitivity_level === 'RESTRICTED') noteForm.allow_external_llm = false
}

async function createNote() {
  if (!noteForm.title.trim() || !noteForm.summary.trim()) return
  await noteAction.run(async () => {
    const body =
      noteForm.kind === 'IO_CONTRACT'
        ? JSON.parse(noteForm.summary.trim())
        : { summary: noteForm.summary.trim() }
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
    noteForm.title = ''
    noteForm.summary = ''
    createNoteOpen.value = false
    await load()
  })
}

async function reviewNote(note: ProjectContextNote, decision: 'APPROVED' | 'REJECTED') {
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
}

async function deleteNote(note: ProjectContextNote) {
  await noteAction.run(async () => {
    await api.request(
      `${projectPath(props.projectId)}/context-notes/${encodeURIComponent(note.id)}`,
      { method: 'DELETE' },
    )
    await load()
  })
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
    <div v-loading="loading.busy.value" class="ctx-body">
      <div class="role-bar">
        <label class="role-label">
          <span class="meta">{{ t('Context Role') }}</span>
          <el-select v-model="role" size="small" data-testid="context-role-select" style="width: 240px">
            <el-option value="local_dev_workspace" :label="t('local_dev_workspace')" />
            <el-option value="test_design" :label="t('test_design')" />
            <el-option value="diagnostics" :label="t('diagnostics')" />
          </el-select>
        </label>
        <el-button size="small" type="primary" plain data-testid="new-context-note-btn" @click="createNoteOpen = !createNoteOpen">
          <Plus :size="13" />{{ t('Add Context Note') }}
        </el-button>
      </div>

      <Failure :error="loading.error.value || noteAction.error.value" />

      <div v-if="createNoteOpen" class="note-form" data-testid="context-note-form">
        <div class="two-col">
          <label>{{ t('Note Kind') }}
            <el-select v-model="noteForm.kind" size="small">
              <el-option v-for="k in noteKinds" :key="k" :value="k" :label="k" />
            </el-select>
          </label>
          <label>{{ t('Sensitivity') }}
            <el-select v-model="noteForm.sensitivity_level" size="small" @change="onNoteSensitivityChange">
              <el-option v-for="lvl in sensitivityLevels" :key="lvl" :value="lvl" :label="t(lvl)" />
            </el-select>
          </label>
        </div>
        <label>{{ t('Title') }}<el-input v-model="noteForm.title" maxlength="200" /></label>
        <label>{{ t('Note Content') }}<el-input v-model="noteForm.summary" type="textarea" :rows="3" /></label>
        <div class="toolbar">
          <el-checkbox v-model="noteForm.allow_external_llm" :disabled="noteForm.sensitivity_level === 'RESTRICTED'">
            {{ t('Allow External LLM') }}
          </el-checkbox>
          <el-button size="small" @click="createNoteOpen = false">{{ t('Cancel') }}</el-button>
          <el-button
            size="small"
            type="primary"
            :loading="noteAction.busy.value"
            :disabled="!noteForm.title.trim() || !noteForm.summary.trim()"
            @click="createNote"
          >{{ t('Save') }}</el-button>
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
                  :loading="noteAction.busy.value"
                  @click="reviewNote(note, 'APPROVED')"
                >{{ t('Approve') }}</el-button>
                <el-button
                  v-if="note.review_status === 'DRAFT'"
                  size="small"
                  type="danger"
                  plain
                  :loading="noteAction.busy.value"
                  @click="reviewNote(note, 'REJECTED')"
                >{{ t('Reject') }}</el-button>
                <el-button size="small" text type="danger" :title="t('Delete')" @click="deleteNote(note)">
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
      <div class="toolbar">
        <el-button v-if="context" @click="copyJson">
          <component :is="copied ? Check : Copy" :size="14" />{{ t(copied ? 'Copied' : 'Copy JSON') }}
        </el-button>
        <el-button type="primary" @click="emit('update:modelValue', false)">{{ t('Close') }}</el-button>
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
.json-box { margin: 8px 0 0; padding: 12px; border-radius: 8px; background: var(--subtle); border: 1px solid var(--border); max-height: 280px; max-width: 100%; overflow: auto; font-size: 12px; box-sizing: border-box; }
</style>
