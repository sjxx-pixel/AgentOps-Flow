<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import {
  Activity, Archive, ArrowRight, Box, ChevronRight, Database, FolderPlus, FolderSearch, GitBranch,
  Laptop, ListChecks, Plus, RefreshCw, Server, Settings2, Workflow,
} from 'lucide-vue-next'
import { useWorkspaceRuns } from '../workspaceRuns'
import { useApi } from '../api'
import { useAction } from '../async'
import {
  isLocalOnlyProject,
  isSnapshotRun,
  projectPath,
  runPath,
  type AuthorizedRoot,
  type Dependency,
  type DevelopmentHost,
  type Project,
  type ProjectLocalSummary,
  type RunStatus,
} from '../contracts'
import { desktopGetStatus, isDesktopRuntime, type DesktopStatus } from '../desktop'
import { number, t, time } from '../i18n'
import Failure from '../components/Failure.vue'
import LocalDiscoveryDialog from '../components/LocalDiscoveryDialog.vue'
import NewProjectDialog from '../components/NewProjectDialog.vue'
import ProjectIcon from '../components/ProjectIcon.vue'
import QuickStartChecklist from '../components/QuickStartChecklist.vue'
import RunDistribution from '../components/RunDistribution.vue'
import Status from '../components/Status.vue'

const api = useApi()
const dependencies = useAction(), liveness = useAction()
const health = ref<string>()
const checks = ref<Dependency[]>()
const localHosts = ref<DevelopmentHost[]>([])
const authorizedRootCount = ref(0)
const rootsLoaded = ref(false)
const localSummaries = ref<Record<string, ProjectLocalSummary>>({})
const inDesktop = isDesktopRuntime()
const desktopStatus = ref<DesktopStatus | null>(null)
const { projects, recent, byId, load, error, busy } = useWorkspaceRuns(10)
const status = ref<RunStatus | ''>('')
const dialog = ref(false)
const discoveryOpen = ref(false)
const refreshing = computed(() => busy.value || dependencies.busy.value || liveness.busy.value)
const jenkinsStatus = computed(() =>
  checks.value?.find(item => item.name.toLowerCase() === 'jenkins')?.status ?? null,
)
watch(recent, rows => {
  if (!rows?.some(run => run.status === status.value)) status.value = ''
})
watch(discoveryOpen, (open, prev) => {
  if (prev && !open) refresh(false)
})
const activeProjects = computed(() => projects.value?.filter(project => project.status === 'ACTIVE') ?? [])
const shortcuts = computed(() => {
  const ids = new Set([...(recent.value ?? []).map(run => run.project_id), ...activeProjects.value.map(project => project.id)])
  return Array.from(ids).map(id => byId.value.get(id)).filter((item): item is Project => item?.status === 'ACTIVE').slice(0, 3)
})
const localCockpit = computed(() => {
  const activeIds = new Set(activeProjects.value.map(p => p.id))
  const sums = Object.values(localSummaries.value).filter(s => activeIds.has(s.project_id))
  const totalServices = sums.reduce((acc, s) => acc + s.total_services, 0)
  const runningServices = sums.reduce((acc, s) => acc + s.running_services, 0)
  const attention = sums.filter(s => ['FAILED', 'DEGRADED', 'UNKNOWN', 'NEEDS_CONFIRMATION'].includes(s.overall_status)).length
  const onlineHosts = localHosts.value.filter(h => h.status === 'ONLINE').length
  return {
    hostsCount: localHosts.value.length,
    onlineHosts,
    totalServices,
    runningServices,
    attention,
    hasLocalData: localHosts.value.length > 0 || sums.length > 0,
  }
})
const statusOptions = computed(() => [...new Set(recent.value?.map(run => run.status))])
const visible = computed(() => recent.value?.filter(run => !status.value || run.status === status.value))
const controller = new AbortController()

function refresh(force = false) {
  const { signal } = controller
  void liveness.run(async () => {
    health.value = (await api.json<{ status: string }>('/system/health', { public: true, signal })).status
  })
  void dependencies.run(async () => {
    checks.value = (await api.json<{ items: Dependency[] }>('/system/dependencies', { signal })).items
  })
  void api.json<DevelopmentHost[]>('/local-workspace/hosts', { signal })
    .then(rows => {
      const list = Array.isArray(rows) ? rows : []
      localHosts.value = list
      const online = list.filter(host => host.status === 'ONLINE').slice(0, 5)
      if (!online.length) {
        authorizedRootCount.value = 0
        rootsLoaded.value = true
        return
      }
      void Promise.all(
        online.map(host =>
          api.json<AuthorizedRoot[]>(`/local-workspace/hosts/${encodeURIComponent(host.id)}/roots`, { signal })
            .catch(() => []),
        ),
      ).then(groups => {
        authorizedRootCount.value = groups
          .flat()
          .filter(root => root && typeof root.opaque_root_key === 'string' && !root.revoked_at)
          .length
        rootsLoaded.value = true
      })
    })
    .catch(() => {
      localHosts.value = []
      authorizedRootCount.value = 0
      rootsLoaded.value = true
    })
  void api.json<ProjectLocalSummary[]>('/local-workspace/projects/summary', { signal })
    .then(rows => {
      localSummaries.value = Array.isArray(rows)
        ? Object.fromEntries(rows.map(s => [s.project_id, s]))
        : {}
    })
    .catch(() => { localSummaries.value = {} })
  void load(force)
}
function onCiChanged() {
  if (inDesktop) void desktopGetStatus().then(s => { desktopStatus.value = s })
  refresh(false)
}
function onOpenDiscovery() {
  discoveryOpen.value = true
}
function openDesktopCiEngine() {
  window.dispatchEvent(new CustomEvent('aof:open-ci-engine'))
}
onMounted(() => {
  refresh(false)
  if (inDesktop) void desktopGetStatus().then(s => { desktopStatus.value = s })
  window.addEventListener('aof:ci-status-changed', onCiChanged)
  window.addEventListener('aof:open-local-discovery', onOpenDiscovery)
})
onBeforeUnmount(() => {
  window.removeEventListener('aof:ci-status-changed', onCiChanged)
  window.removeEventListener('aof:open-local-discovery', onOpenDiscovery)
  controller.abort()
})
</script>

<template>
  <section class="page overview">
    <div class="page-head">
      <h1>{{ t('Dashboard') }}</h1>
      <div class="toolbar">
        <el-button :loading="refreshing" @click="refresh(true)"><RefreshCw v-if="!refreshing" :size="15" />{{ t('Refresh') }}</el-button>
        <template v-if="projects?.length !== 0">
          <el-button :disabled="busy" type="primary" @click="dialog = true"><Plus :size="15" />{{ t('New Project') }}</el-button>
          <el-button :disabled="busy" @click="discoveryOpen = true"><FolderSearch :size="15" />{{ t('Discover Local Projects') }}</el-button>
        </template>
      </div>
    </div>
    <Failure :error="error" />
    <QuickStartChecklist
      :hosts="localHosts"
      :authorized-root-count="authorizedRootCount"
      :roots-loaded="rootsLoaded"
      :project-count="activeProjects.length"
      :local-service-count="localCockpit.totalServices"
      :running-service-count="localCockpit.runningServices"
      :recent-run-count="recent?.length ?? 0"
      :jenkins-status="jenkinsStatus"
      :in-desktop="inDesktop"
      :desktop-host-ready="Boolean(desktopStatus?.hostd_running)"
      :ci-stack-running="Boolean(desktopStatus?.ci_stack_running)"
      @discover="discoveryOpen = true"
      @new-project="dialog = true"
      @open-ci-engine="openDesktopCiEngine"
    />
    <section v-if="activeProjects.length" class="project-strip">
      <div class="section-head">
        <div class="strip-heading">
          <h2>{{ t('Active workspace projects') }} <span class="count">{{ number(activeProjects.length) }}</span></h2>
          <span v-if="activeProjects.length > 3" class="meta">{{ t('Showing latest 3 active projects') }}</span>
        </div>
        <RouterLink to="/projects" class="nav-btn nav-btn--subtle nav-btn--sm">{{ t('View all') }} <ArrowRight :size="14" /></RouterLink>
      </div>
      <div v-if="shortcuts.length" class="shortcuts">
        <article v-for="project in shortcuts" :key="project.id" class="panel shortcut">
          <RouterLink :to="projectPath(project.id)" class="shortcut-title">
            <ProjectIcon :provider="project.provider" />
            <div>
              <strong :title="project.name">{{ project.name }}</strong>
              <span
                v-if="isLocalOnlyProject(project)"
                class="shortcut-meta"
                :title="t('Local Project') + (localSummaries[project.id] ? ` · ${localSummaries[project.id].running_services}/${localSummaries[project.id].total_services} ${t('Services running')}` : '')"
              >
                <Laptop :size="13" />
                <span class="shortcut-meta-text">
                  {{ t('Local Project') }}
                  <template v-if="localSummaries[project.id]">
                    · {{ localSummaries[project.id].running_services }}/{{ localSummaries[project.id].total_services }} {{ t('Services running') }}
                  </template>
                </span>
              </span>
              <span v-else class="shortcut-meta" :title="project.default_branch ?? ''">
                <GitBranch :size="13" />
                <span class="shortcut-meta-text">{{ project.default_branch }}</span>
              </span>
            </div>
            <Status v-if="localSummaries[project.id]" :value="localSummaries[project.id].overall_status" />
            <ChevronRight :size="16" />
          </RouterLink>
          <div class="shortcut-links">
            <RouterLink v-if="isLocalOnlyProject(project)" :to="projectPath(project.id)" :aria-label="t('Open Local Workbench') + ' · ' + project.name">
              <Laptop :size="14" /><span>{{ t('Open Local Workbench') }}</span><small>{{ t('Local') }}</small>
            </RouterLink>
            <RouterLink :to="projectPath(project.id) + '/runs'" :aria-label="t('Pipeline Runs') + ' · ' + project.name">
              <ListChecks :size="14" /><span>{{ t('Pipeline Runs') }}</span><small>{{ t('Runs') }}</small>
            </RouterLink>
            <RouterLink :to="projectPath(project.id) + '/pipeline'" :aria-label="t('Pipeline Designer') + ' · ' + project.name">
              <Workflow :size="14" /><span>{{ t('Pipeline Designer') }}</span><small>{{ t('Design') }}</small>
            </RouterLink>
          </div>
        </article>
      </div>
    </section>
    <div class="overview-grid">
      <section v-if="projects?.length === 0" class="panel welcome" data-testid="dashboard-empty-welcome">
        <div class="empty-icon"><FolderPlus :size="28" /></div>
        <h2>{{ t('Connect your first project') }}</h2>
        <p class="meta">{{ t('Register a Git repository or discover a local project to configure pipelines, run local services, and track runs here.') }}</p>
        <div class="toolbar welcome-actions">
          <el-button type="primary" @click="dialog = true"><Plus :size="16" />{{ t('New Project') }}</el-button>
          <el-button @click="discoveryOpen = true"><FolderSearch :size="16" />{{ t('Discover Local Projects') }}</el-button>
        </div>
      </section>
      <section v-else v-loading="busy && !recent" class="panel recent-panel">
        <div class="section-head">
          <div>
            <h2>{{ t('Recent Pipeline Runs') }}</h2>
            <p class="meta">{{ t('Latest 10 across all projects') }}</p>
          </div>
          <el-select v-if="recent?.length" v-model="status" clearable :value-on-clear="''"
            :placeholder="t('All statuses')" :aria-label="t('Filter by status')" size="small">
            <el-option v-for="key in statusOptions" :key="key" :label="t(key)" :value="key" />
          </el-select>
        </div>
        <div v-if="recent?.length === 0" class="no-runs">
          <div class="empty-icon"><Workflow :size="26" /></div>
          <strong>{{ t('No Pipeline Runs yet') }}</strong>
          <p class="meta">{{ t('Set up a pipeline, then trigger a run from the project.') }}</p>
          <RouterLink v-if="shortcuts.length === 1" :to="projectPath(shortcuts[0].id) + '/pipeline'">{{ t('Configure pipeline') }} <ArrowRight :size="15" /></RouterLink>
          <RouterLink v-else to="/projects">{{ t('Projects') }} <ArrowRight :size="15" /></RouterLink>
        </div>
        <RouterLink v-for="run in visible" :key="run.id" class="run-row" :to="runPath(run.id)">
          <div class="run-ident">
            <strong>{{ byId.get(run.project_id)?.name ?? run.project_id }}</strong>
            <span v-if="isSnapshotRun(run)" class="run-meta"><Archive :size="13" /><span class="run-meta-text">{{ t('Snapshot') }} · {{ (run.commit_sha ?? run.source_snapshot_id ?? '').slice(0, 12) }}</span></span>
            <span v-else class="run-meta"><GitBranch :size="13" /><span class="run-meta-text">{{ run.branch }}</span></span>
          </div>
          <code class="sha" :title="run.commit_sha ?? ''">{{ run.commit_sha?.slice(0, 9) ?? '—' }}</code>
          <Status :value="run.status" />
          <time :datetime="run.created_at">{{ time(run.created_at) }}</time>
          <ChevronRight :size="15" />
        </RouterLink>
        <RouterLink v-if="recent?.length" class="more-runs" to="/runs">{{ t('View runs') }} <ArrowRight :size="14" /></RouterLink>
      </section>
      <div class="summary">
        <RunDistribution v-if="recent?.length" v-model="status" :runs="recent" />
        <section v-if="localCockpit.hasLocalData" class="panel local-cockpit" data-testid="local-cockpit-summary">
          <div class="section-head">
            <h2>{{ t('Local Dev Status') }}</h2>
          </div>
          <div class="dependency">
            <Server :size="16" /><span class="dep-label">{{ t('Online Hosts') }}</span>
            <span class="cockpit-val">{{ localCockpit.onlineHosts }} / {{ localCockpit.hostsCount }}</span>
          </div>
          <div class="dependency">
            <Activity :size="16" /><span class="dep-label">{{ t('Running Services') }}</span>
            <span class="cockpit-val">{{ localCockpit.runningServices }} / {{ localCockpit.totalServices }}</span>
          </div>
          <div v-if="localCockpit.attention > 0" class="dependency">
            <Box :size="16" /><span class="dep-label">{{ t('Attention Needed') }}</span>
            <Status value="WARNING" />
          </div>
          <div v-for="h in localHosts.slice(0, 3)" :key="h.id" class="dependency">
            <Laptop :size="16" /><span class="dep-label" :title="h.name">{{ h.name }}</span>
            <Status :value="h.status" />
          </div>
        </section>
        <section v-loading="dependencies.busy.value && !checks" class="panel system-status">
          <div class="section-head">
            <h2>{{ t('System status') }}</h2>
            <RouterLink class="icon-button" to="/settings" :aria-label="t('Settings & Security')" :title="t('Settings & Security')">
              <Settings2 />
            </RouterLink>
          </div>
          <Failure :error="liveness.error.value" />
          <Failure :error="dependencies.error.value" />
          <div v-if="health" class="dependency">
            <Activity :size="16" /><span class="dep-label">{{ t('API health') }}</span><Status :value="health === 'ok' ? 'UP' : health" />
          </div>
          <div v-for="item in checks" :key="item.name" class="dependency" :title="time(item.checked_at)">
            <component :is="item.name === 'jenkins' ? Server : ['sql', 'database'].includes(item.name) ? Database : Box" :size="16" />
            <span class="dep-label">{{ t(item.name) }}</span><Status :value="item.status" />
          </div>
          <p v-if="checks?.length === 0" class="meta">{{ t('No dependencies reported') }}</p>
          <p v-if="checks?.length" class="meta">{{ t('Last updated') }} · {{ time(checks[0].checked_at) }}</p>
        </section>
      </div>
    </div>
    <NewProjectDialog v-model="dialog" @created="refresh(true)" />
    <LocalDiscoveryDialog v-model="discoveryOpen" :existing-projects="projects ?? []" @registered="refresh(true)" />
  </section>
</template>

<style scoped>
.overview { gap: 20px; }
.project-strip .section-head { margin-bottom: 12px; align-items: center; }
.strip-heading { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.strip-heading h2 { display: inline-flex; align-items: center; gap: 8px; }
.cockpit-val { margin-left: auto; font-weight: 650; font-variant-numeric: tabular-nums; color: var(--ink); white-space: nowrap; flex-shrink: 0; }
.count {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 22px;
  height: 22px;
  padding: 0 7px;
  font-size: 12px;
  font-weight: 600;
  line-height: 1;
  border-radius: 6px;
  background: var(--el-color-primary-light-8);
  color: var(--accent);
  font-variant-numeric: tabular-nums;
}

.shortcuts {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 260px), 1fr));
  gap: 20px;
  align-items: stretch;
}
.shortcut {
  container-type: inline-size;
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding: 18px 20px 16px;
  transition: border-color .18s var(--ease), box-shadow .18s var(--ease), transform .18s var(--ease);
}
.shortcut:focus-within, .shortcut:hover { border-color: var(--el-color-primary-light-5); box-shadow: 0 4px 13px rgb(38 75 180 / 7%); transform: translateY(-1px); }
.shortcut-title, .shortcut-links, .shortcut-links a, .dependency { display: flex; align-items: center; gap: 10px; }
.shortcut-title { color: var(--ink); }
.shortcut-title > div { flex: 1; min-width: 0; }
.run-ident { min-width: 0; }
.shortcut-title strong, .run-ident strong, .shortcut-meta-text, .run-meta-text {
  display: block;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
  min-width: 0;
}

.shortcut-title strong { font-size: 15px; line-height: 1.35; }
.shortcut-meta, .run-meta {
  display: flex;
  align-items: center;
  gap: 5px;
  color: var(--muted);
  font-size: 12px;
  line-height: 1.4;
  margin-top: 3px;
  min-width: 0;
}
.shortcut-title > svg { flex: none; margin-left: 0; color: var(--muted); transition: transform .16s var(--ease), color .16s; }
.shortcut-title:hover > svg { transform: translateX(2px); color: var(--accent); }
.shortcut-links {
  border-top: 1px solid var(--border);
  margin-top: auto;
  padding-top: 12px;
  gap: 8px 16px;
  flex-wrap: wrap;
}
.shortcut-links a {
  color: var(--text);
  font-weight: 500;
  font-size: 13px;
  line-height: 1.4;
  gap: 6px;
  white-space: nowrap;
}
.shortcut-title:hover, .shortcut-links a:hover { text-decoration: none; color: var(--accent); }
.shortcut-links svg { color: var(--accent); }
.shortcut-links small { display: none; }

@container (width < 360px) {
  .shortcut-links { gap: 6px 8px; }
  .shortcut-links a { font-size: 12px; gap: 3px; }
  .shortcut-links svg { width: 13px; height: 13px; }
}

.overview-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 20px;
  align-items: stretch;
}
.overview-grid > .recent-panel,
.overview-grid > .welcome {
  grid-column: span 2;
}
.overview-grid > .summary {
  grid-column: span 1;
  align-self: start;
}
.summary { display: grid; gap: 20px; }
.local-cockpit .section-head,
.system-status .section-head {
  margin-bottom: 10px;
  align-items: center;
}
.system-status .section-head .icon-button {
  width: 28px;
  height: 28px;
  margin: -3px -4px -3px 0;
}
.dependency {
  min-height: 44px;
  padding-block: 8px;
  border-bottom: 1px solid var(--border);
  color: var(--text);
  font-size: 13px;
  min-width: 0;
}
.local-cockpit .dependency:last-child {
  border-bottom: 0;
  padding-bottom: 0;
  min-height: 36px;
}
.dependency svg { color: var(--muted); flex: none; }
.dep-label { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.dependency .status { margin-left: auto; }
.system-status .meta { margin-top: 12px; font-size: 12px; }
.recent-panel {
  container-type: inline-size;
  display: flex;
  flex-direction: column;
  min-height: 210px;
}
.recent-panel .section-head { align-items: flex-start; margin-bottom: 14px; }
.more-runs {
  margin-top: auto;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  width: 100%;
  border-top: 1px solid var(--border);
  padding: 13px 0 0;
  font-size: 13px;
  font-weight: 550;
}
.recent-panel .el-select { width: 150px; }
.recent-panel .meta { margin-top: 4px; font-size: 12px; }
.run-row {
  display: grid;
  align-items: center;
  grid-template-columns: minmax(110px, 1fr) auto auto auto 16px;
  gap: 12px;
  border-top: 1px solid var(--border);
  margin-inline: -10px;
  padding: 12px 10px;
  color: var(--text);
  font-variant-numeric: tabular-nums;
  transition: background-color .16s, color .16s;
}

.run-row time, .run-row > svg { color: var(--muted); font-size: 12px; white-space: nowrap; }
.run-row > svg { transition: transform .16s var(--ease), color .16s; }
.run-row .sha { justify-self: start; white-space: nowrap; }
.run-row:hover { background: var(--canvas); text-decoration: none; color: var(--accent); }
.run-row:hover > svg { transform: translateX(2px); color: var(--accent); }
.no-runs, .welcome {
  display: flex;
  flex-direction: column;
  align-items: center;
  text-align: center;
  gap: 10px;
  justify-content: center;
  min-height: 220px;
}
.no-runs { flex: 1; padding-bottom: 12px; }
.no-runs a { display: inline-flex; align-items: center; gap: 5px; font-weight: 550; }
.welcome { align-self: stretch; padding-block: 46px; }
.welcome p, .no-runs p { max-width: 380px; }
.welcome-actions { margin-top: 10px; justify-content: center; flex-wrap: wrap; }
.empty-icon { display: grid; place-items: center; width: 52px; height: 52px; border-radius: 15px; background: var(--active); color: var(--accent); margin-bottom: 6px; }

@container (width < 580px) {
  .run-row { grid-template-columns: minmax(0, 1fr) auto auto 15px; }
  .run-row .sha { display: none; }
}

@media (width <= 1300px) {
  .run-row { grid-template-columns: minmax(0, 1fr) auto auto 15px; }
  .run-row .sha { display: none; }
}

@media (width <= 1160px) {
  .overview-grid { grid-template-columns: minmax(0, 1fr); }
  .overview-grid > .recent-panel,
  .overview-grid > .welcome,
  .overview-grid > .summary { grid-column: auto; }
  .summary:has(> :nth-child(2)) { grid-template-columns: repeat(2, minmax(0, 1fr)); align-items: stretch; }
}

@media (width <= 700px) {
  .summary:has(> :nth-child(2)) { grid-template-columns: minmax(0, 1fr); }
  .overview { gap: 16px; }
  .shortcuts { gap: 12px; }
  .shortcut { padding: 14px 16px; gap: 10px; }
  .shortcut-links { padding-top: 10px; }
  .run-row { grid-template-columns: minmax(0, 1fr) auto; gap: 4px 12px; }
  .run-row time { grid-column: 1 / -1; }
  .run-row > svg { display: none; }
}

@media (width <= 560px) {
  .shortcuts { grid-template-columns: minmax(0, 1fr); gap: 8px; }
  .shortcut {
    padding: 10px 10px 10px 14px;
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto;
    align-items: center;
    gap: 8px;
  }

  .shortcut-title > svg, .shortcut-links span { display: none; }
  .shortcut-title strong { font-size: 14px; }
  .shortcut-links { margin: 0; padding: 0; border: none; gap: 4px; }
  .shortcut-links a { width: 44px; min-height: 44px; flex-direction: column; justify-content: center; gap: 3px; }
  .shortcut-links small { display: block; font-size: 11px; }
  .recent-panel .el-select { width: 128px; }
}
</style>
