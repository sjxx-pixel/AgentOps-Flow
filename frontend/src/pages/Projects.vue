<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  Archive, ArchiveRestore, FolderSearch, GitBranch, Laptop, ListChecks, Plus,
  RefreshCw, Search, Trash2, Workflow,
} from 'lucide-vue-next'
import { useApi } from '../api'
import { useAction } from '../async'
import {
  isLocalOnlyProject,
  projectPath,
  type LocalProjectBinding,
  type Project,
  type ProjectDeletionResult,
  type ProjectLocalSummary,
} from '../contracts'
import { t } from '../i18n'
import { matchesProject } from '../navigation'
import { useProjectContext } from '../projectContext'
import Failure from '../components/Failure.vue'
import LocalDiscoveryDialog from '../components/LocalDiscoveryDialog.vue'
import NewProjectDialog from '../components/NewProjectDialog.vue'
import Pager from '../components/Pager.vue'
import ProjectDeleteDialog from '../components/ProjectDeleteDialog.vue'
import ProjectIcon from '../components/ProjectIcon.vue'
import Status from '../components/Status.vue'

const props = withDefaults(defineProps<{ viewMode?: 'active' | 'archived' }>(), {
  viewMode: 'active',
})

const api = useApi()
const route = useRoute()
const router = useRouter()
const projectContext = useProjectContext()
const listing = useAction(), update = useAction()
const data = ref<Project[]>()
const localSummaries = ref<Record<string, ProjectLocalSummary>>({})
const bindingsByProject = ref<Record<string, LocalProjectBinding[]>>({})
const page = ref(1), size = 20
const query = ref('')
const dialog = ref(false), discoveryOpen = ref(false)
const archiving = ref<Project>(), restoring = ref<Project>()
const deleteTarget = ref<Project | null>(null), deleteOpen = ref(false)
const deletionNotice = ref('')

const isArchivedView = computed(() => props.viewMode === 'archived')
const targetStatus = computed(() => (isArchivedView.value ? 'ARCHIVED' : 'ACTIVE'))

const filtered = computed(() =>
  data.value?.filter(project =>
    project.status === targetStatus.value && matchesProject(project, query.value),
  ) ?? [],
)
const rows = computed(() => filtered.value.slice((page.value - 1) * size, page.value * size))

function load(force = false) {
  return listing.run(async () => {
    data.value = await projectContext.loadProjects(api, { force })
    const needLocal = (data.value?.length ?? 0) > 0
    if (needLocal) {
      const [sums, bindings] = await Promise.all([
        api.json<ProjectLocalSummary[]>('/local-workspace/projects/summary').catch(() => []),
        api.json<LocalProjectBinding[]>('/local-workspace/bindings').catch(() => []),
      ])
      localSummaries.value = Array.isArray(sums)
        ? Object.fromEntries(sums.map(s => [s.project_id, s]))
        : {}
      const grouped: Record<string, LocalProjectBinding[]> = {}
      if (Array.isArray(bindings)) {
        for (const b of bindings) {
          ;(grouped[b.project_id] ??= []).push(b)
        }
      }
      bindingsByProject.value = grouped
    }
    page.value = Math.min(page.value, Math.max(1, Math.ceil(filtered.value.length / size)))
  })
}

function onOpenDiscovery() {
  if (!isArchivedView.value) discoveryOpen.value = true
}

onMounted(() => {
  void load(false)
  if (!isArchivedView.value && route.query.discover === '1') discoveryOpen.value = true
  window.addEventListener('aof:open-local-discovery', onOpenDiscovery)
})

onBeforeUnmount(() => {
  window.removeEventListener('aof:open-local-discovery', onOpenDiscovery)
})

watch(() => route.query.discover, val => {
  if (!isArchivedView.value && val === '1') discoveryOpen.value = true
})

watch([query, () => props.viewMode], () => {
  page.value = 1
  deletionNotice.value = ''
})

function resetFilters() {
  query.value = ''
  page.value = 1
}

function created() {
  resetFilters()
  void load(true)
}

function requestStatusChange(project: Project) {
  update.error.value = undefined
  if (project.status === 'ACTIVE') archiving.value = project
  else restoring.value = project
}

function toggle(project: Project) {
  return update.run(async () => {
    const nextStatus = project.status === 'ACTIVE' ? 'ARCHIVED' : 'ACTIVE'
    const updated = await api.json<Project>(projectPath(project.id), {
      method: 'PATCH',
      body: { version_no: project.version_no, status: nextStatus },
    })
    projectContext.rememberProject(updated)
    archiving.value = undefined
    restoring.value = undefined
    await load(true)
  })
}

function openDelete(project: Project) {
  deletionNotice.value = ''
  deleteTarget.value = project
  deleteOpen.value = true
}

function onDeleted(res: ProjectDeletionResult) {
  deletionNotice.value = res.artifact_cleanup.failed > 0
    ? t('Project deleted, but some artifact files failed to unlink on disk.')
    : t('Project deleted successfully.')
  deleteTarget.value = null
  void load(true)
}

function openArchivedPage() {
  void router.push('/archived-projects')
}
</script>

<template>
  <section class="page">
    <div class="page-head">
      <div>
        <h1>{{ t(isArchivedView ? 'Archived Projects' : 'Projects') }}</h1>
        <p v-if="isArchivedView" class="meta">
          {{ t('Archived projects are read-only and excluded from daily workspace selectors. Restore a project to resume work or permanently delete it to free its local directory.') }}
        </p>
      </div>
      <div class="toolbar">
        <template v-if="!isArchivedView">
          <el-button type="primary" :disabled="listing.busy.value" @click="dialog = true"><Plus :size="15" />{{ t('New Project') }}</el-button>
          <el-button :disabled="listing.busy.value" @click="discoveryOpen = true"><FolderSearch :size="15" />{{ t('Discover Local Projects') }}</el-button>
        </template>
        <RouterLink v-else to="/projects" class="nav-btn nav-btn--subtle">{{ t('Active Projects') }}</RouterLink>
      </div>
    </div>

    <section class="panel project-list" v-loading="listing.busy.value && !data">
      <div class="section-head">
        <div class="filters">
          <el-input v-model="query" clearable :prefix-icon="Search" :placeholder="t('Search name, slug or repository')"
            :aria-label="t('Search name, slug or repository')" />
        </div>
        <div class="toolbar">
          <el-button
            v-if="!isArchivedView && projectContext.archivedProjects.length"
            text
            @click="openArchivedPage"
          >
            <Archive :size="15" />{{ t('Archived Projects') }} ({{ projectContext.archivedProjects.length }})
          </el-button>
          <el-button :loading="listing.busy.value" :disabled="update.busy.value" @click="load(true)">
            <RefreshCw v-if="!listing.busy.value" :size="15" />{{ t('Refresh') }}
          </el-button>
        </div>
      </div>

      <Failure :error="listing.error.value || (archiving || restoring ? undefined : update.error.value)" />
      <el-alert v-if="deletionNotice" type="success" :title="deletionNotice" show-icon closable @close="deletionNotice = ''" />

      <div v-if="data && !rows.length" class="empty">
        <p>{{ t(isArchivedView && !query ? 'No archived projects' : 'No projects found') }}</p>
        <div class="toolbar">
          <el-button v-if="query" link type="primary" @click="resetFilters">{{ t('Clear filters') }}</el-button>
          <template v-else-if="!isArchivedView">
            <el-button type="primary" size="small" @click="dialog = true"><Plus :size="15" />{{ t('New Project') }}</el-button>
            <el-button size="small" @click="discoveryOpen = true"><FolderSearch :size="15" />{{ t('Discover Local Projects') }}</el-button>
          </template>
        </div>
      </div>

      <article v-for="row in rows" :key="row.id" class="project-row" :data-testid="'project-row-' + row.slug">
        <ProjectIcon :provider="row.provider" />
        <div class="project-name">
          <RouterLink :to="projectPath(row.id)">{{ row.name }}</RouterLink>
          <div class="meta">{{ row.slug }}</div>
        </div>
        <div class="repo">
          <template v-if="isLocalOnlyProject(row)">
            <div><Laptop :size="14" /> {{ t('Local Project') }}</div>
            <div v-if="localSummaries[row.id]" class="meta">
              {{ localSummaries[row.id].running_services }}/{{ localSummaries[row.id].total_services }} {{ t('Services running') }}
              <template v-if="localSummaries[row.id].active_endpoints.length">
                · {{ localSummaries[row.id].active_endpoints.join(', ') }}
              </template>
            </div>
            <div v-if="bindingsByProject[row.id]?.length" class="meta">
              {{ t('Local Binding') }}:
              <code>{{ bindingsByProject[row.id].map(b => b.relative_path).join(', ') }}</code>
            </div>
            <div v-else-if="!localSummaries[row.id]" class="meta">{{ t('No local binding') }}</div>
          </template>
          <template v-else>
            <div><GitBranch :size="14" /> {{ row.default_branch }}</div>
            <div class="meta" :title="row.repository_url ?? ''">{{ t(row.provider ?? 'local') }} · {{ row.repository_url }}</div>
            <div v-if="bindingsByProject[row.id]?.length" class="meta">
              {{ t('Local Binding') }}: <code>{{ bindingsByProject[row.id].map(b => b.relative_path).join(', ') }}</code>
            </div>
          </template>
          <div v-if="localSummaries[row.id]" class="local-pill-row">
            <Status :value="localSummaries[row.id].overall_status" />
          </div>
        </div>
        <Status :value="row.status" />
        <div class="actions">
          <template v-if="!isArchivedView">
            <RouterLink v-if="isLocalOnlyProject(row)" :to="projectPath(row.id)" class="nav-btn nav-btn--subtle nav-btn--sm">
              <Laptop :size="15" />{{ t('Open Local Workbench') }}
            </RouterLink>
            <RouterLink :to="projectPath(row.id) + '/runs'" class="nav-btn nav-btn--subtle nav-btn--sm">
              <ListChecks :size="15" />{{ t('View runs') }}
            </RouterLink>
            <RouterLink :to="projectPath(row.id) + '/pipeline'" class="icon-button"
              :title="t('Pipeline Designer')" :aria-label="t('Pipeline Designer') + ' · ' + row.name">
              <Workflow />
            </RouterLink>
            <button class="icon-button" type="button" :disabled="listing.busy.value || update.busy.value"
              :title="t('Archive')" :aria-label="t('Archive') + ' · ' + row.name"
              @click="requestStatusChange(row)">
              <Archive />
            </button>
          </template>
          <template v-else>
            <el-button size="small" type="primary" plain :disabled="listing.busy.value || update.busy.value"
              @click="requestStatusChange(row)">
              <ArchiveRestore :size="14" />{{ t('Restore') }}
            </el-button>
          </template>
          <button class="icon-button danger-icon" type="button"
            :data-testid="'delete-project-' + row.slug"
            :disabled="listing.busy.value || update.busy.value"
            :title="t('Delete Project')" :aria-label="t('Delete Project') + ' · ' + row.name"
            @click="openDelete(row)">
            <Trash2 />
          </button>
        </div>
      </article>
      <Pager :page="page" :size="size" :total="filtered.length" :busy="listing.busy.value || update.busy.value" @change="page = $event" />
    </section>

    <NewProjectDialog v-if="!isArchivedView" v-model="dialog" @created="created" />
    <LocalDiscoveryDialog v-if="!isArchivedView" v-model="discoveryOpen" :existing-projects="data ?? []" @registered="created" />
    <ProjectDeleteDialog v-model="deleteOpen" :project="deleteTarget" @deleted="onDeleted" />

    <el-dialog :model-value="!!archiving" :title="t('Archive') + ' · ' + (archiving?.name ?? '')" width="440px"
      :close-on-click-modal="false" :close-on-press-escape="!update.busy.value" :show-close="!update.busy.value"
      @close="archiving = undefined">
      <p>{{ t('Archiving stops new runs and releases. History is preserved.') }}</p>
      <Failure :error="update.error.value" />
      <template #footer>
        <div class="toolbar actions dialog-footer">
          <el-button :disabled="update.busy.value" @click="archiving = undefined">{{ t('Cancel') }}</el-button>
          <el-button type="warning" :loading="update.busy.value" @click="archiving && toggle(archiving)">{{ t('Archive') }}</el-button>
        </div>
      </template>
    </el-dialog>

    <el-dialog :model-value="!!restoring" :title="t('Restore Project') + ' · ' + (restoring?.name ?? '')" width="440px"
      :close-on-click-modal="false" :close-on-press-escape="!update.busy.value" :show-close="!update.busy.value"
      @close="restoring = undefined">
      <p>{{ t('Restore this archived project to resume daily operations? Original project ID, directory bindings, and history will be preserved.') }}</p>
      <Failure :error="update.error.value" />
      <template #footer>
        <div class="toolbar actions dialog-footer">
          <el-button :disabled="update.busy.value" @click="restoring = undefined">{{ t('Cancel') }}</el-button>
          <el-button type="primary" :loading="update.busy.value" @click="restoring && toggle(restoring)">{{ t('Restore Project') }}</el-button>
        </div>
      </template>
    </el-dialog>
  </section>
</template>

<style scoped>
.project-list { container-type: inline-size; }
.filters { flex: 1; }
.filters > .el-input { flex: 0 1 320px; }
.project-row {
  display: grid;
  align-items: center;
  gap: 14px;
  grid-template-columns: auto minmax(140px, 1fr) minmax(200px, 1.45fr) auto auto;
  border-top: 1px solid var(--border);
  padding: 17px 8px;
  transition: background-color .14s;
}
.project-row:hover { background: color-mix(in srgb, var(--active) 32%, transparent); }

.project-row:last-child { padding-bottom: 2px; }
.project-name > a { color: var(--ink); font-size: 15px; font-weight: 650; overflow-wrap: break-word; }
.project-name > a:hover { color: var(--accent); }
.project-row .meta { font-size: 12px; margin-top: 3px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.project-name, .repo { min-width: 0; }
.repo {
  display: flex;
  flex-direction: column;
  gap: 3px;
  font-size: 13px;
  color: var(--text);
  overflow-wrap: break-word;
}
.repo > div:first-child { display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; }
.repo svg { color: var(--muted); flex: none; }
.local-pill-row { margin-top: 4px; }
.actions { display: flex; gap: 6px; align-items: center; justify-content: flex-end; flex-shrink: 0; flex-wrap: wrap; }
.actions .icon-button { width: var(--el-component-size-small); height: var(--el-component-size-small); }
.actions .icon-button > svg { width: 16px; height: 16px; }
.danger-icon { color: var(--el-color-danger); }
.danger-icon:hover { background: var(--el-color-danger-light-9); color: var(--el-color-danger); }
.empty { display: grid; place-content: center; gap: 10px; min-height: 180px; color: var(--muted); text-align: center; }

@container (width < 880px) {
  .project-row { grid-template-columns: auto minmax(0, 1fr) auto; gap: 10px 12px; padding-inline: 0; }
  .repo { grid-column: 1 / -1; grid-row: 2; padding-left: 48px; }
  .repo .meta { white-space: normal; overflow-wrap: break-word; }
  .actions { grid-column: 1 / -1; justify-content: flex-start; padding-left: 48px; }
}

@media (width <= 640px) {
  .project-list > .section-head { display: grid; grid-template-columns: minmax(0, 1fr) auto; }
  .filters { display: contents; }
  .filters > .el-input { grid-column: 1 / -1; }
  .repo, .actions { padding-left: 0; }
}
</style>
