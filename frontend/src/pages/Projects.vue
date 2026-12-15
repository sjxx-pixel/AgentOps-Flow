<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { Archive, ArchiveRestore, GitBranch, ListChecks, Plus, RefreshCw, Search, Workflow } from 'lucide-vue-next'
import { useApi } from '../api'
import { useAction } from '../async'
import { projectPath, type Project } from '../contracts'
import { t } from '../i18n'
import { matchesProject } from '../navigation'
import { useProjectContext } from '../projectContext'
import Failure from '../components/Failure.vue'
import NewProjectDialog from '../components/NewProjectDialog.vue'
import Pager from '../components/Pager.vue'
import ProjectIcon from '../components/ProjectIcon.vue'
import Status from '../components/Status.vue'

const api = useApi()
const projectContext = useProjectContext()
const listing = useAction(), update = useAction()
const data = ref<Project[]>()
const page = ref(1), size = 20
const status = ref(''), query = ref('')
const dialog = ref(false)
const archiving = ref<Project>()
const filtered = computed(() => data.value?.filter(project =>
  (!status.value || project.status === status.value) && matchesProject(project, query.value)) ?? [])
const rows = computed(() => filtered.value.slice((page.value - 1) * size, page.value * size))
function load(force = false) {
  return listing.run(async () => {
    data.value = await projectContext.loadProjects(api, { force })
    page.value = Math.min(page.value, Math.max(1, Math.ceil(filtered.value.length / size)))
  })
}
onMounted(() => void load(false))
watch([query, status], () => { page.value = 1 })
function resetFilters() {
  query.value = status.value = ''
  page.value = 1
}
function created() {
  resetFilters()
  void load(true)
}
function requestStatusChange(project: Project) {
  update.error.value = undefined
  if (project.status === 'ACTIVE') archiving.value = project
  else void toggle(project)
}
function toggle(project: Project) {
  return update.run(async () => {
    await api.json<Project>(projectPath(project.id), { method: 'PATCH',
      body: { version_no: project.version_no, status: project.status === 'ACTIVE' ? 'ARCHIVED' : 'ACTIVE' } })
    archiving.value = undefined
    await load(true)
  })
}
</script>

<template>
  <section class="page">
    <div class="page-head">
      <h1>{{ t('Projects') }}</h1>
      <el-button type="primary" :disabled="listing.busy.value" @click="dialog = true"><Plus :size="17" />{{ t('New Project') }}</el-button>
    </div>
    <section class="panel project-list" v-loading="listing.busy.value && !data">
      <div class="section-head">
        <div class="filters">
          <el-input v-model="query" clearable :prefix-icon="Search" :placeholder="t('Search name, slug or repository')"
            :aria-label="t('Search name, slug or repository')" />
          <el-select v-model="status" :aria-label="t('Status')" :placeholder="t('All statuses')">
            <el-option :label="t('All statuses')" value="" />
            <el-option v-for="value in ['ACTIVE', 'ARCHIVED']" :key="value" :label="t(value)" :value="value" />
          </el-select>
        </div>
        <el-button :loading="listing.busy.value" :disabled="update.busy.value" @click="load(true)">
          <RefreshCw v-if="!listing.busy.value" :size="15" />{{ t('Refresh') }}
        </el-button>
      </div>
      <Failure :error="listing.error.value || (archiving ? undefined : update.error.value)" />
      <div v-if="data && !rows.length" class="empty">
        {{ t('No projects found') }}
        <el-button v-if="query || status" link type="primary" @click="resetFilters">{{ t('Clear filters') }}</el-button>
      </div>
      <article v-for="row in rows" :key="row.id" class="project-row">
        <ProjectIcon :provider="row.provider" />
        <div class="project-name">
          <RouterLink :to="projectPath(row.id)">{{ row.name }}</RouterLink>
          <div class="meta">{{ row.slug }}</div>
        </div>
        <div class="repo">
          <div><GitBranch :size="14" /> {{ row.default_branch }}</div>
          <div class="meta" :title="row.repository_url">{{ t(row.provider) }} · {{ row.repository_url }}</div>
        </div>
        <Status :value="row.status" />
        <div class="actions">
          <RouterLink :to="projectPath(row.id) + '/runs'" class="nav-btn nav-btn--subtle nav-btn--sm"><ListChecks :size="15" />{{ t('View runs') }}</RouterLink>
          <RouterLink :to="projectPath(row.id) + '/pipeline'" class="icon-button"
            :title="t('Pipeline Designer')" :aria-label="t('Pipeline Designer') + ' · ' + row.name"><Workflow /></RouterLink>
          <button class="icon-button" type="button" :disabled="listing.busy.value || update.busy.value"
            :title="t(row.status === 'ACTIVE' ? 'Archive' : 'Restore')"
            :aria-label="t(row.status === 'ACTIVE' ? 'Archive' : 'Restore') + ' · ' + row.name"
            @click="requestStatusChange(row)">
            <component :is="row.status === 'ACTIVE' ? Archive : ArchiveRestore" />
          </button>
        </div>
      </article>
      <Pager :page="page" :size="size" :total="filtered.length" :busy="listing.busy.value || update.busy.value" @change="page = $event" />
    </section>
    <NewProjectDialog v-model="dialog" @created="created" />
    <el-dialog :model-value="!!archiving" :title="t('Archive') + ' · ' + (archiving?.name ?? '')" width="440px"
      :close-on-click-modal="false" :close-on-press-escape="!update.busy.value" :show-close="!update.busy.value"
      @close="archiving = undefined">
      <p>{{ t('Archiving stops new runs and releases. History is preserved.') }}</p>
      <Failure :error="update.error.value" />
      <template #footer>
        <div class="toolbar actions">
          <el-button :disabled="update.busy.value" @click="archiving = undefined">{{ t('Cancel') }}</el-button>
          <el-button type="danger" :loading="update.busy.value" @click="archiving && toggle(archiving)">{{ t('Archive') }}</el-button>
        </div>
      </template>
    </el-dialog>
  </section>
</template>

<style scoped>
.filters { flex: 1; }
.filters > .el-select { width: 150px; }
.filters > .el-input { flex: 0 1 320px; }
.project-row {
  display: grid;
  align-items: center;
  gap: 14px;
  grid-template-columns: auto minmax(130px, 1.05fr) minmax(160px, 1.45fr) minmax(95px, .5fr) auto;
  border-top: 1px solid var(--border);
  padding: 17px 8px;
}

.project-row:last-child { padding-bottom: 2px; }
.project-name > a { color: var(--ink); font-size: 15px; font-weight: 650; overflow-wrap: anywhere; }
.project-name > a:hover { color: var(--accent); }
.project-row .meta { font-size: 12px; margin-top: 3px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.project-name, .repo { min-width: 0; }
.repo { font-size: 13px; color: var(--text); overflow-wrap: anywhere; }
.repo svg { color: var(--muted); }
.actions { display: flex; gap: 6px; align-items: center; justify-content: flex-end; }
.primary-link { display: inline-flex; align-items: center; gap: 7px; padding: 7px 8px; font-size: 13px; font-weight: 550; }
.empty { display: grid; place-content: center; gap: 10px; min-height: 180px; color: var(--muted); text-align: center; }

@media (width <= 1040px) {
  .project-row { grid-template-columns: auto minmax(0, 1fr) auto; gap: 10px; padding-inline: 0; }
  .repo { grid-column: 1 / -1; grid-row: 2; display: grid; grid-template-columns: auto minmax(40px, 1fr); align-items: center; gap: 14px; }
  .repo .meta { margin-top: 0; }
  .actions { grid-column: 1 / -1; justify-content: flex-start; }
  .primary-link { padding-left: 0; }
}

@media (width <= 640px) {
  .project-list > .section-head { display: grid; grid-template-columns: minmax(0, 1fr) auto; }
  .filters { display: contents; }
  .filters > .el-input { grid-column: 1 / -1; }
  .filters > .el-select { width: 100%; }
}
</style>
