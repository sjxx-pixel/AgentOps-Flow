<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { RefreshCw } from 'lucide-vue-next'
import { projectPath, type RunStatus } from '../contracts'
import { useWorkspaceRuns } from '../workspaceRuns'
import { t } from '../i18n'
import Failure from '../components/Failure.vue'
import RunTable from '../components/RunTable.vue'

const router = useRouter()
const { projects, recent, byId, busy, error, load } = useWorkspaceRuns(20)
const filter = ref<RunStatus | ''>('')
const statusOptions = computed(() => [...new Set(recent.value?.map(run => run.status))])
const visible = computed(() => recent.value?.filter(run => !filter.value || run.status === filter.value))
function selectProject(id: string) {
  void router.push(projectPath(id) + '/runs')
}
onMounted(() => void load(false))
</script>

<template>
  <section class="page">
    <div class="page-head">
      <h1>{{ t('Workspace Runs') }}</h1>
      <el-button :loading="busy" @click="load(true)"><RefreshCw v-if="!busy" :size="15" />{{ t('Refresh') }}</el-button>
    </div>
    <section class="panel">
      <div class="section-head">
        <div class="filters">
          <el-select :model-value="''" filterable :placeholder="t('Select a Project')" :aria-label="t('Project')" @change="selectProject">
            <el-option v-for="item in projects" :key="item.id" :label="item.name" :value="item.id" />
          </el-select>
          <span class="meta">{{ t('Choose a project to view its runs or trigger a new one.') }}</span>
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
      <RunTable v-if="visible" :projects="byId" :rows="visible" :filtered="!!filter" />
    </section>
  </section>
</template>
