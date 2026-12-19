<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { Laptop, RefreshCw } from 'lucide-vue-next'
import { isLocalOnlyProject, projectPath, type RunStatus } from '../contracts'
import { useWorkspaceRuns } from '../workspaceRuns'
import { t } from '../i18n'
import Failure from '../components/Failure.vue'
import RunTable from '../components/RunTable.vue'

const router = useRouter()
const { projects, triggerProjects, historyProjects, recent, byId, busy, error, load } = useWorkspaceRuns(20)
const filter = ref<RunStatus | ''>('')
const statusOptions = computed(() => [...new Set(recent.value?.map(run => run.status))])
const visible = computed(() => recent.value?.filter(run => !filter.value || run.status === filter.value))
const activeLocalOnlyProjects = computed(() =>
  (projects.value ?? []).filter(p => p.status === 'ACTIVE' && isLocalOnlyProject(p)),
)
const onlyLocalProjects = computed(() =>
  Boolean(projects.value?.length && historyProjects.value.length === 0),
)

function selectProject(id: string) {
  if (!id) return
  void router.push(projectPath(id) + '/runs')
}
onMounted(() => void load(false))
</script>

<template>
  <section class="page">
    <div class="page-head">
      <div>
        <h1>{{ t('Pipeline Runs (CI/CD)') }}</h1>
        <p class="meta">{{ t("Cross-project Jenkins CI/CD pipeline history and triggers. Local dev services are managed inside each project's Local Dev Workbench.") }}</p>
      </div>
      <el-button :loading="busy" @click="load(true)"><RefreshCw v-if="!busy" :size="15" />{{ t('Refresh') }}</el-button>
    </div>

    <section class="panel">
      <div class="section-head">
        <div class="filters">
          <el-select
            :model-value="''"
            filterable
            :disabled="!triggerProjects.length"
            :placeholder="t(triggerProjects.length ? 'Select a Project' : 'No active Git-bound projects available for CI/CD runs.')"
            :aria-label="t('Project')"
            @change="selectProject"
          >
            <el-option v-for="item in triggerProjects" :key="item.id" :label="item.name" :value="item.id" />
          </el-select>
          <span class="meta">{{ t('Choose an active Git-bound project to view runs or trigger a new pipeline.') }}</span>
        </div>
        <RouterLink to="/projects" class="nav-btn nav-btn--back">{{ t('All Projects') }}</RouterLink>
      </div>
      <Failure :error="error" />
    </section>

    <section v-loading="busy && !recent" class="panel">
      <div class="section-head">
        <h2>{{ t('Latest 20 across all projects') }}</h2>
        <div class="filters">
          <el-select v-if="recent?.length || filter" v-model="filter" clearable :value-on-clear="''"
            :placeholder="t('All statuses')" :aria-label="t('Status')">
            <el-option v-for="key in statusOptions" :key="key" :label="t(key)" :value="key" />
          </el-select>
        </div>
      </div>

      <div v-if="onlyLocalProjects" class="local-only-empty" data-testid="workspace-runs-local-only-empty">
        <p class="meta">{{ t('All current projects are local-only. Attach a Git repository to a project to enable CI/CD pipeline runs, or manage local services in your Local Dev Workbench.') }}</p>
        <div class="toolbar">
          <RouterLink
            v-if="activeLocalOnlyProjects.length === 1"
            :to="projectPath(activeLocalOnlyProjects[0].id)"
            class="nav-btn nav-btn--subtle nav-btn--sm"
          >
            <Laptop :size="15" />{{ t('Open Local Workbench') }} · {{ activeLocalOnlyProjects[0].name }}
          </RouterLink>
          <RouterLink to="/projects" class="nav-btn nav-btn--subtle nav-btn--sm">{{ t('Active Projects') }}</RouterLink>
        </div>
      </div>
      <RunTable v-else-if="visible" :projects="byId" :rows="visible" :filtered="!!filter" />
    </section>
  </section>
</template>

<style scoped>
.local-only-empty {
  display: grid;
  place-items: center;
  text-align: center;
  gap: 12px;
  padding: 36px 16px;
}
.local-only-empty p { max-width: 520px; margin: 0; }
</style>
