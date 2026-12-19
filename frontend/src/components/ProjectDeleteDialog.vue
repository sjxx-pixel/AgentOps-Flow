<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { AlertTriangle, ShieldCheck, Trash2 } from 'lucide-vue-next'
import { useApi } from '../api'
import { useAction } from '../async'
import {
  projectPath,
  type Project,
  type ProjectDeletionPreview,
  type ProjectDeletionResult,
} from '../contracts'
import { t } from '../i18n'
import { useProjectContext } from '../projectContext'
import Failure from './Failure.vue'

const props = defineProps<{
  modelValue: boolean
  project: Project | null
}>()

const emit = defineEmits<{
  'update:modelValue': [value: boolean]
  deleted: [result: ProjectDeletionResult]
}>()

const api = useApi()
const projectContext = useProjectContext()
const loading = useAction()
const deleting = useAction()
const preview = ref<ProjectDeletionPreview | null>(null)
const confirmName = ref('')
const cleanupWarning = ref('')

const nonZeroCounts = computed(() => {
  if (!preview.value) return []
  return Object.entries(preview.value.counts)
    .filter(([key, count]) => count > 0 && key !== 'quality_gate_policies')
    .map(([key, count]) => ({ key, count }))
})

const canSubmit = computed(() => {
  if (!preview.value || !preview.value.can_delete || deleting.busy.value) return false
  if (preview.value.confirmation_mode === 'PROJECT_NAME') {
    return confirmName.value.trim() === preview.value.project_name
  }
  return true
})

async function loadPreview() {
  if (!props.project) return
  preview.value = null
  confirmName.value = ''
  cleanupWarning.value = ''
  deleting.error.value = undefined
  await loading.run(async () => {
    preview.value = await api.json<ProjectDeletionPreview>(
      projectPath(props.project!.id) + '/deletion-preview',
    )
  })
}

watch(
  () => [props.modelValue, props.project?.id] as const,
  ([open, id]) => {
    if (open && id) {
      void loadPreview()
    } else if (!open) {
      preview.value = null
      confirmName.value = ''
      cleanupWarning.value = ''
      loading.error.value = undefined
      deleting.error.value = undefined
    }
  },
  { immediate: true },
)

async function submitDelete() {
  if (!props.project || !preview.value || !canSubmit.value) return
  await deleting.run(async () => {
    const res = await api.json<ProjectDeletionResult>(projectPath(props.project!.id), {
      method: 'DELETE',
      body: {
        version_no: preview.value!.version_no,
        confirmed: true,
        confirm_project_name:
          preview.value!.confirmation_mode === 'PROJECT_NAME'
            ? confirmName.value.trim()
            : null,
        impact_digest: preview.value!.impact_digest,
      },
    })
    projectContext.removeProject(props.project!.id)
    if (res.artifact_cleanup.failed > 0) {
      cleanupWarning.value = t('Project deleted, but some artifact files failed to unlink on disk.')
    }
    emit('deleted', res)
    emit('update:modelValue', false)
  })
}

function close() {
  if (deleting.busy.value) return
  emit('update:modelValue', false)
}
</script>

<template>
  <el-dialog
    :model-value="modelValue"
    :title="t('Delete Project') + (project ? ` · ${project.name}` : '')"
    width="min(560px, 94vw)"
    :close-on-click-modal="false"
    :close-on-press-escape="!deleting.busy.value"
    :show-close="!deleting.busy.value"
    @close="close"
  >
    <div v-loading="loading.busy.value" class="delete-body">
      <Failure :error="loading.error.value || deleting.error.value" />

      <el-alert
        type="info"
        :closable="false"
        show-icon
        :title="t('Permanent deletion only removes AgentOpsFlow records and bindings. Your local source code, Git repositories, external databases, and containers are NEVER modified or deleted.')"
      />

      <template v-if="preview">
        <el-alert
          v-if="preview.blockers.length"
          type="error"
          :closable="false"
          show-icon
          data-testid="deletion-blockers"
          :title="t('Deletion blocked by active resources or references')"
        >
          <ul class="blocker-list">
            <li v-for="b in preview.blockers" :key="b.code">
              <strong>{{ t(b.code) }}</strong>
              <span v-if="b.count > 1" class="meta"> (×{{ b.count }})</span>
            </li>
          </ul>
        </el-alert>

        <el-alert
          v-else-if="preview.has_business_history"
          type="warning"
          :closable="false"
          show-icon
          :title="t('Business history detected. Permanent deletion will remove all project-owned history listed below and requires typing the project name.')"
        />

        <el-alert
          v-else
          type="warning"
          :closable="false"
          show-icon
          :title="t('No business history detected. Deleting this project will immediately remove its configuration and free its bound local directory.')"
        />

        <el-alert
          v-for="w in preview.warnings"
          :key="w.code"
          type="warning"
          :closable="false"
          :title="t(w.code)"
        />

        <div class="impact-box">
          <h3><AlertTriangle :size="15" /> {{ t('Data to be permanently deleted') }}</h3>
          <div v-if="nonZeroCounts.length" class="count-grid">
            <div v-for="item in nonZeroCounts" :key="item.key" class="count-row">
              <span>{{ t(item.key) }}</span>
              <strong>{{ item.count }}</strong>
            </div>
          </div>
          <p v-else class="meta">{{ t('No business history detected. Deleting this project will immediately remove its configuration and free its bound local directory.') }}</p>
        </div>

        <div class="impact-box preserved-box">
          <h3><ShieldCheck :size="15" /> {{ t('Shared resources preserved') }}</h3>
          <div class="chip-list">
            <el-tag
              v-for="item in preview.preserved_shared_resources"
              :key="item"
              size="small"
              type="success"
              effect="plain"
            >
              {{ t(item) }}
            </el-tag>
          </div>
        </div>

        <div v-if="preview.can_delete && preview.confirmation_mode === 'PROJECT_NAME'" class="confirm-box">
          <label class="confirm-label">
            <span>{{ t('Type the exact project name to confirm') }}: <code>{{ preview.project_name }}</code></span>
            <el-input
              v-model="confirmName"
              data-testid="confirm-delete-project-name"
              :placeholder="preview.project_name"
              autocomplete="off"
              :disabled="deleting.busy.value"
            />
          </label>
        </div>

        <p class="danger-note">{{ t('This action cannot be undone.') }}</p>
      </template>
    </div>

    <template #footer>
      <div class="toolbar actions">
        <el-button :disabled="deleting.busy.value" @click="close">{{ t('Cancel') }}</el-button>
        <el-button
          v-if="preview && !preview.can_delete"
          :loading="loading.busy.value"
          @click="loadPreview"
        >
          {{ t('Refresh') }}
        </el-button>
        <el-button
          type="danger"
          data-testid="confirm-delete-project-btn"
          :loading="deleting.busy.value"
          :disabled="!canSubmit"
          @click="submitDelete"
        >
          <Trash2 v-if="!deleting.busy.value" :size="14" />{{ t('Permanently Delete') }}
        </el-button>
      </div>
    </template>
  </el-dialog>
</template>

<style scoped>
.delete-body { display: grid; gap: 14px; }
.blocker-list { margin: 6px 0 0; padding-left: 18px; display: grid; gap: 4px; }
.impact-box {
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 12px 14px;
  display: grid;
  gap: 8px;
}
.impact-box h3 {
  margin: 0;
  font-size: 13px;
  display: flex;
  align-items: center;
  gap: 6px;
}
.count-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(180px, 1fr));
  gap: 6px 14px;
}
.count-row {
  display: flex;
  justify-content: space-between;
  font-size: 13px;
  border-bottom: 1px dashed var(--border);
  padding-bottom: 4px;
}
.chip-list { display: flex; flex-wrap: wrap; gap: 6px; }
.confirm-box { display: grid; gap: 6px; }
.confirm-label { display: grid; gap: 6px; font-size: 13px; }
.danger-note { margin: 0; font-size: 12px; color: var(--el-color-danger); font-weight: 550; }
.actions { display: flex; justify-content: flex-end; gap: 8px; }
</style>
