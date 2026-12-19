<script setup lang="ts">
import { ElTable, ElTableColumn } from 'element-plus'
import { computed, ref } from 'vue'
import { Plus, Search } from 'lucide-vue-next'
import { useApi } from '../api'
import { useAction } from '../async'
import { sensitivityLevels, type Dataset, type DatasetVersion, type Project } from '../contracts'
import { datasetPath, parseDatasetCases, useLatest } from '../evaluation'
import { t } from '../i18n'
import { useProjectContext } from '../projectContext'
import Failure from '../components/Failure.vue'

const DatasetColumn = ElTableColumn<Dataset>
const DatasetVersionColumn = ElTableColumn<DatasetVersion>

const api = useApi()
const projectContext = useProjectContext()
const projectId = ref(''), selected = ref<Dataset>(), refresh = ref(0), refreshVersions = ref(0)
const projects = useLatest(() => '', (_, signal) => projectContext.loadProjects(api, { signal }))
const datasets = useLatest(() => [projectId.value, refresh.value] as const,
  ([id], signal) => api.all<Dataset>('/datasets?' + new URLSearchParams(id ? { project_id: id } : {}), signal),
  { keepPrevious: (next, previous) => Boolean(previous && next[0] === previous[0]) })
const search = ref('')
const activeProjects = computed(() => (projects.data.value ?? []).filter(item => item.status === 'ACTIVE'))
const byId = computed(() => new Map(projects.data.value?.map(item => [item.id, item])))
const selectedProjectArchived = computed(() =>
  Boolean(selected.value && byId.value.get(selected.value.project_id)?.status === 'ARCHIVED'),
)
const visible = computed(() => datasets.data.value?.filter(item =>
  item.name.toLowerCase().includes(search.value.trim().toLowerCase())) ?? [])
const versions = useLatest(() => [selected.value?.id, refreshVersions.value] as const,
  ([id], signal) => id ? api.all<DatasetVersion>(datasetPath(id) + '/versions', signal) : Promise.resolve([]),
  { keepPrevious: (next, previous) => Boolean(previous && next[0] && next[0] === previous[0]) })
const dialog = ref<'create' | 'import'>(), save = useAction(), downloadAction = useAction()
const name = ref(''), project = ref(''), sensitivity = ref<Dataset['sensitivity_level']>('INTERNAL'), egress = ref(false)
const tag = ref(''), input = ref(''), file = ref<File>()
const fileInput = ref<HTMLInputElement>()
function clearFile() {
  file.value = undefined
  if (fileInput.value) fileInput.value.value = ''
}
const cases = computed(() => {
  try { return parseDatasetCases(input.value) } catch { return undefined }
})
function open(mode: 'create' | 'import') {
  save.error.value = undefined
  const selectedIsActive = activeProjects.value.some(item => item.id === projectId.value)
  project.value = selectedIsActive ? projectId.value : (activeProjects.value[0]?.id ?? '')
  name.value = tag.value = input.value = ''
  sensitivity.value = 'INTERNAL'
  egress.value = false
  clearFile()
  dialog.value = mode
}
function closeDialog(close: () => void) {
  if (save.busy.value) return
  dialog.value = undefined
  close()
}
function updateSensitivity() {
  if (sensitivity.value === 'RESTRICTED') egress.value = false
}
function submit() {
  return save.run(async () => {
    if (dialog.value === 'create' && project.value && name.value.trim()) {
      await api.json<Dataset>('/datasets', { method: 'POST',
        body: { project_id: project.value, name: name.value.trim(), sensitivity_level: sensitivity.value, allow_external_llm: egress.value },
      })
      projectId.value = project.value
      search.value = ''
      selected.value = undefined
      refresh.value++
    } else if (dialog.value === 'import' && selected.value && tag.value.trim()) {
      const imported = file.value ? parseDatasetCases(await file.value.text()) : cases.value
      if (!imported) return
      await api.json<DatasetVersion>(datasetPath(selected.value.id) + '/versions/import', { method: 'POST',
        body: { version_tag: tag.value.trim(), cases: imported },
      })
      refreshVersions.value++
    } else return
    dialog.value = undefined
  })
}
function download(version: DatasetVersion) {
  const dataset = selected.value
  if (!dataset) return
  return downloadAction.run(async () => {
    const response = await api.request(datasetPath(dataset.id) + '/versions/' + encodeURIComponent(version.version_tag) + '/export')
    const url = URL.createObjectURL(await response.blob())
    const link = document.createElement('a')
    link.href = url
    link.download = version.version_tag + '.json'
    link.click()
    setTimeout(() => URL.revokeObjectURL(url), 0)
  })
}
</script>

<template>
  <section class="page">
    <div class="page-head"><h1>{{ t('Datasets') }}</h1><el-button type="primary" @click="open('create')"><Plus :size="16" />{{ t('New Dataset') }}</el-button></div>
    <section class="panel">
      <div class="filters">
        <el-input v-model="search" :prefix-icon="Search" clearable :aria-label="t('Search datasets')" :placeholder="t('Search datasets')" />
        <el-select v-model="projectId" filterable clearable :value-on-clear="''" :placeholder="t('All Projects')" :aria-label="t('Projects')" @change="selected = undefined">
        <el-option v-for="item in projects.data.value" :key="item.id"
          :label="item.status === 'ARCHIVED' ? `${item.name} (${t('ARCHIVED')})` : item.name"
          :value="item.id" />
      </el-select></div>
      <Failure :error="projects.error.value || datasets.error.value" />
      <el-table v-loading="datasets.busy.value && !datasets.data.value" class="section-gap" :data="visible"
        :empty-text="t(search || projectId ? 'No results' : 'No datasets yet')" size="small">
        <DatasetColumn :label="t('Name')" min-width="170">
          <template #default="{ row }">
            <el-button link type="primary" @click="selected = row">{{ row.name }}</el-button>
            <p class="meta">
              {{ byId.get(row.project_id)?.name ?? row.project_id }}
              <el-tag v-if="byId.get(row.project_id)?.status === 'ARCHIVED'" size="small" type="info">{{ t('ARCHIVED') }}</el-tag>
            </p>
          </template>
        </DatasetColumn>
        <DatasetColumn :label="t('Sensitivity')" min-width="130"><template #default="{ row }"><el-tag effect="plain">{{ t(row.sensitivity_level) }}</el-tag></template></DatasetColumn>
        <DatasetColumn :label="t('External LLM')" min-width="130"><template #default="{ row }"><el-tag :type="row.allow_external_llm ? 'success' : 'info'">{{ t(row.allow_external_llm ? 'Allowed' : 'Blocked') }}</el-tag></template></DatasetColumn>
        <DatasetColumn :label="t('Action')" min-width="145"><template #default="{ row }"><el-button size="small" type="primary" plain @click="selected = row">{{ t('View Versions') }}</el-button></template></DatasetColumn>
      </el-table>
    </section>
    <el-drawer :model-value="!!selected" :title="t('Dataset Versions')" size="min(760px, 94vw)" @close="selected = undefined">
      <div class="section-head">
        <h2>{{ selected?.name }}</h2>
        <el-button v-if="!selectedProjectArchived" @click="open('import')">{{ t('Import Version') }}</el-button>
        <el-tag v-else size="small" type="info">{{ t('ARCHIVED') }}</el-tag>
      </div>
      <Failure :error="versions.error.value || downloadAction.error.value" />
      <el-table v-loading="versions.busy.value && !versions.data.value" :data="versions.data.value ?? []" size="small">
        <DatasetVersionColumn prop="version_tag" :label="t('Version Tag')" />
        <DatasetVersionColumn prop="case_count" :label="t('Cases')" />
        <DatasetVersionColumn prop="critical_case_count" :label="t('Critical Cases')" />
        <DatasetVersionColumn prop="content_sha256" :label="t('Content SHA-256')" show-overflow-tooltip />
        <DatasetVersionColumn :label="t('Action')" min-width="155"><template #default="{ row }"><el-button size="small" type="primary" plain :disabled="downloadAction.busy.value" @click="download(row)">{{ t('Export Version') }}</el-button></template></DatasetVersionColumn>
      </el-table>
    </el-drawer>
    <el-dialog :model-value="!!dialog" :close-on-click-modal="false" :title="t(dialog === 'create' ? 'New Dataset' : 'Import Version')" width="min(540px, 94vw)" :before-close="closeDialog">
      <Failure :error="save.error.value" />
      <form class="form-stack" @submit.prevent="submit">
        <template v-if="dialog === 'create'">
          <label>{{ t('Project') }}<el-select v-model="project" filterable><el-option v-for="item in activeProjects" :key="item.id" :label="item.name" :value="item.id" /></el-select></label>
          <label>{{ t('Name') }}<el-input v-model="name" maxlength="160" required /></label>
          <label>{{ t('Sensitivity') }}<el-select v-model="sensitivity" @change="updateSensitivity"><el-option v-for="level in sensitivityLevels" :key="level" :label="t(level)" :value="level" /></el-select></label>
          <el-checkbox v-model="egress" :disabled="sensitivity === 'RESTRICTED'">{{ t('Allow External LLM') }}</el-checkbox>
        </template>
        <template v-else>
          <label>{{ t('Version Tag') }}<el-input v-model="tag" maxlength="80" required /></label>
          <div class="file-picker">
            <label>{{ t('JSON or JSONL File') }}
              <span class="file-control">
                <input ref="fileInput" type="file" accept=".json,.jsonl" :disabled="save.busy.value"
                  @change="file = ($event.target as HTMLInputElement).files?.[0]" />
                <span>{{ t('Choose file') }}</span>
                <span class="meta">{{ file?.name ?? t('No file chosen') }}</span>
              </span>
            </label>
            <el-button v-if="file" :disabled="save.busy.value" @click="clearFile">{{ t('Clear') }}</el-button>
          </div>
          <label>{{ t('Paste JSON Array or JSONL') }}<el-input v-model="input" type="textarea" :rows="7" :disabled="!!file" /></label>
          <el-alert v-if="!file && input.trim() && !cases" :title="t('Enter a JSON array or one case object per line.')" type="error" :closable="false" />
        </template>
        <div class="toolbar dialog-footer">
          <el-button :disabled="save.busy.value" @click="dialog = undefined">{{ t('Cancel') }}</el-button>
          <el-button native-type="submit" type="primary" :loading="save.busy.value" :disabled="dialog === 'create' ? !project || !name.trim() : !tag.trim() || (!file && !cases)">{{ t(dialog === 'create' ? 'Create' : 'Import Version') }}</el-button>
        </div>
      </form>
    </el-dialog>
  </section>
</template>

<style scoped>
.file-picker { display: flex; align-items: end; gap: 10px; }
.file-picker label { flex: 1; }
.file-control {
  position: relative;
  display: flex;
  align-items: center;
  gap: 12px;
  min-height: var(--el-component-size);
  padding: 7px 12px;
  border: 1px solid var(--el-border-color);
  border-radius: var(--el-border-radius-base);
  color: var(--accent);
}
.file-control:hover, .file-control:focus-within { border-color: var(--accent); }
.file-control > span:first-of-type { flex: none; }
.file-control input { position: absolute; inset: 0; width: 100%; height: 100%; opacity: 0; cursor: pointer; }
.file-control .meta { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-weight: 400; }
</style>
