<script setup lang="ts">
import { ElTable, ElTableColumn } from 'element-plus'
import { ArrowRightLeft, RefreshCw } from 'lucide-vue-next'
import { computed, ref } from 'vue'
import { useRoute } from 'vue-router'
import { useApi } from '../api'
import { runPath, type EvalRun, type Page, type Project } from '../contracts'
import { evalEngineChips, evaluationPath, metricSummary, useLatest } from '../evaluation'
import { number, t } from '../i18n'
import { projectSectionPath } from '../navigation'
import { useProjectContext } from '../projectContext'
import Failure from '../components/Failure.vue'
import Pager from '../components/Pager.vue'
import ProjectHeader from '../components/ProjectHeader.vue'
import Status from '../components/Status.vue'

const EvalRunColumn = ElTableColumn<EvalRun>

const props = defineProps<{ id?: string }>()
const api = useApi(), route = useRoute()
const projectContext = useProjectContext()
const project = ref(props.id ?? (typeof route?.query.project_id === 'string' ? route.query.project_id : ''))
const status = ref(''), page = ref(1), refresh = ref(0), pageSize = 20
const projects = useLatest(() => '', (_, signal) => projectContext.loadProjects(api, { signal }))
const byId = computed(() => new Map(projects.data.value?.map(item => [item.id, item.name])))
const compareTo = computed(() =>
  project.value ? projectSectionPath(project.value, 'comparison') : '/comparison',
)
const runs = useLatest(() => [project.value, status.value, page.value, refresh.value] as const, ([projectId, state, current], signal) => {
  const query = new URLSearchParams({ page: String(current), page_size: String(pageSize) })
  if (projectId) query.set('project_id', projectId)
  if (state) query.set('status', state)
  return api.json<Page<EvalRun>>('/eval-runs?' + query, { signal })
}, { keepPrevious: true })
</script>

<template>
  <section class="page">
    <ProjectHeader :project-id="project" :projects="projects.data.value" section="evaluations" fallback-title="Evaluations"
      :route-scoped="Boolean(props.id)" @select="project = $event; page = 1">
      <template #actions>
        <RouterLink :to="compareTo" class="nav-btn nav-btn--subtle">
          <ArrowRightLeft :size="15" />{{ t('Version Comparison') }}
        </RouterLink>
      </template>
    </ProjectHeader>
    <section class="panel">
      <div class="section-head">
        <div class="filters">
          <el-select v-if="!props.id" v-model="project" clearable filterable :value-on-clear="''" :placeholder="t('All Projects')" :aria-label="t('Project')" @change="page = 1">
            <el-option v-for="item in projects.data.value" :key="item.id"
              :label="item.status === 'ARCHIVED' ? `${item.name} (${t('ARCHIVED')})` : item.name"
              :value="item.id" />
          </el-select>
          <el-select v-model="status" clearable :value-on-clear="''" :placeholder="t('All statuses')" :aria-label="t('Status')" @change="page = 1">
            <el-option v-for="item in ['COMPLETED', 'ERROR']" :key="item" :label="t(item)" :value="item" />
          </el-select>
        </div>
        <el-button :loading="runs.busy.value" @click="refresh++"><RefreshCw v-if="!runs.busy.value" :size="15" />{{ t('Refresh') }}</el-button>
      </div>
      <Failure :error="projects.error.value || runs.error.value" />
      <el-table v-loading="runs.busy.value && !runs.data.value" :data="runs.data.value?.items ?? []" :empty-text="t('No evaluation runs yet')" size="small">
        <el-table-column :label="t('Project') + ' / ' + t('Commit')" min-width="175">
          <template #default="{ row }">
            <RouterLink :to="evaluationPath(row.id)">{{ byId.get(row.project_id) ?? row.project_id }}</RouterLink>
            <div><code class="sha" :title="row.commit_sha ?? ''">{{ row.commit_sha?.slice(0, 12) ?? '—' }}</code></div>
          </template>
        </el-table-column>
        <EvalRunColumn :label="t('Status') + ' / ' + t('Evaluator')" min-width="180">
          <template #default="{ row }">
            <div class="badge-row">
              <Status :value="row.status" />
              <el-tag v-if="row.origin === 'LOCAL_SDK'" size="small" type="warning" effect="plain" data-testid="eval-list-local-sdk-tag">{{ t('LOCAL_SDK') }}</el-tag>
              <el-tag v-if="(row.total_trials ?? 1) > 1" size="small" effect="plain">{{ row.total_trials }} {{ t('trials') }}</el-tag>
              <el-tag v-if="row.cache_status === 'HIT'" size="small" effect="plain" type="info">{{ t('Cached') }}</el-tag>
            </div>
            <div class="badge-row engine-list">
              <el-tag
                v-for="chip in evalEngineChips(row)"
                :key="chip.provider + '@' + (chip.version ?? '')"
                size="small"
                effect="plain"
                :type="chip.status === 'ERROR' ? 'danger' : chip.status === 'SKIPPED' ? 'info' : 'primary'"
              >{{ chip.label }}</el-tag>
              <span v-if="!evalEngineChips(row).length" class="meta">{{ row.evaluator_type }}</span>
            </div>
          </template>
        </EvalRunColumn>
        <el-table-column :label="t('Aggregate Metrics')" min-width="180" show-overflow-tooltip><template #default="{ row }">{{ metricSummary(row.metrics_json) }}</template></el-table-column>
        <el-table-column :label="t('P95 Latency (ms)')" min-width="130"><template #default="{ row }">{{ number(row.p95_latency_ms) }}</template></el-table-column>
        <el-table-column :label="t('Tokens (Prompt / Completion)')" min-width="145"><template #default="{ row }">{{ number(row.prompt_tokens) }} / {{ number(row.completion_tokens) }}</template></el-table-column>
        <el-table-column :label="t('Cost (USD)')" min-width="105"><template #default="{ row }">{{ row.cache_status === 'HIT' ? t('Cached · No new inference') : row.estimated_cost_usd != null ? '$' + number(row.estimated_cost_usd) : '—' }}</template></el-table-column>
        <el-table-column :label="t('Action')" min-width="195"><template #default="{ row }">
          <div class="toolbar">
            <RouterLink :to="evaluationPath(row.id)" class="nav-btn nav-btn--subtle nav-btn--sm">{{ t('Details') }}</RouterLink>
            <RouterLink :to="runPath(row.pipeline_run_id)" class="nav-btn nav-btn--back nav-btn--sm">{{ t('Pipeline Run') }}</RouterLink>
          </div>
        </template></el-table-column>
      </el-table>
      <Pager v-if="runs.data.value" :page="page" :size="pageSize" :total="runs.data.value.total" @change="page = $event" />
    </section>
  </section>
</template>

<style scoped>
.engine-list { margin-top: 6px; }
</style>
