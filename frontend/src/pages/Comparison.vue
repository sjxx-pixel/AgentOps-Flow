<script setup lang="ts">
import { ElSkeleton } from 'element-plus'
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useApi } from '../api'
import { isLocalOnlyProject, projectPath, type EvalCaseRow, type EvalComparison, type EvalRun, type Project } from '../contracts'
import { caseCanBePromoted, engineFingerprint, evalRunPath, useLatest } from '../evaluation'
import { t } from '../i18n'
import { projectSectionPath } from '../navigation'
import { useProjectContext } from '../projectContext'
import ComparisonResult from '../components/ComparisonResult.vue'
import { ArrowLeftRight, ChartNoAxesCombined } from 'lucide-vue-next'
import ProjectChoices from '../components/ProjectChoices.vue'
import ProjectHeader from '../components/ProjectHeader.vue'
import Failure from '../components/Failure.vue'

const props = defineProps<{ id?: string; initialProject?: string; initialTarget?: string }>()
const api = useApi()
const route = useRoute()
const router = useRouter()
const projectContext = useProjectContext()
const project = ref(props.id ?? props.initialProject ?? ''), base = ref(''), target = ref(props.initialTarget ?? '')
const projects = useLatest(() => '', (_, signal) => projectContext.loadProjects(api, { signal }))
watch(projects.data, list => {
  if (!project.value && list?.length && route && route.path === '/comparison') {
    const preferred = projectContext.resolvedId || list.find(item => item.status === 'ACTIVE')?.id || ''
    if (!preferred) return
    project.value = preferred
    if (router) void router.replace(projectSectionPath(preferred, 'comparison'))
  }
})
const runs = useLatest(() => project.value, (id, signal) =>
  id ? api.all<EvalRun>('/eval-runs?' + new URLSearchParams({ project_id: id, status: 'COMPLETED' }), signal) : Promise.resolve([]))
const baseline = computed(() => {
  const id = projects.data.value?.find(item => item.id === project.value)?.baseline_eval_run_id
  return runs.data.value?.find(run => run.id === id)?.id
})
function swap() {
  const previous = base.value
  base.value = target.value
  target.value = previous
}
const comparison = useLatest(() => [project.value, base.value, target.value] as const, ([id, from, to], signal) =>
  id && from && to && from !== to ? api.json<EvalComparison>(projectPath(id) + '/compare?' +
    new URLSearchParams({ base_run_id: from, target_run_id: to }), { signal }) : Promise.resolve(undefined))
const resultWithMeasurements = computed(() => {
  const result = comparison.data.value
  if (!result) return undefined
  const from = runs.data.value?.find(run => run.id === result.base_run_id)
  const to = runs.data.value?.find(run => run.id === result.target_run_id)
  if (!from || !to) return result
  const metrics = [...result.metrics]
  for (const name of ['p95_latency_ms', 'estimated_cost_usd'] as const) {
    if (metrics.some(metric => metric.name === name)) continue
    const base = from[name] ?? null
    const target = to[name] ?? null
    const delta = result.comparability === 'DIRECT' && base != null && target != null
      ? (Number(target) - Number(base)).toFixed(6) : null
    metrics.push({ name, base, target, delta })
  }
  return { ...result, metrics }
})
const cases = useLatest(() => comparison.data.value, async (result, signal) => {
  if (result?.comparability !== 'DIRECT' || (result.newly_failed_cases !== undefined && result.fixed_cases !== undefined)) return
  return Promise.all([result.base_run_id, result.target_run_id].map(id => api.all<EvalCaseRow>(evalRunPath(id) + '/cases', signal)))
})
const changes = computed(() => {
  const result = comparison.data.value
  const [before, after] = cases.data.value ?? []
  const previous = new Map(before?.map(row => [row.case_key, row.result.status]))
  return {
    failed: result?.newly_failed_cases ?? after?.filter(row => previous.get(row.case_key) === 'PASS' && caseCanBePromoted(row.result.status)).map(row => row.case_key),
    fixed: result?.fixed_cases ?? after?.filter(row => row.result.status === 'PASS' && caseCanBePromoted(previous.get(row.case_key) ?? '')).map(row => row.case_key),
  }
})
const showChanges = computed(() => comparison.data.value?.comparability === 'DIRECT' ||
  (comparison.data.value?.comparability === 'LIMITED' && (changes.value.failed !== undefined || changes.value.fixed !== undefined)))
const selectedBaseRun = computed(() => runs.data.value?.find(run => run.id === base.value))
const selectedTargetRun = computed(() => runs.data.value?.find(run => run.id === target.value))
const formatVersions = (versions?: Record<string, string>) => {
  const entries = Object.entries(versions ?? {})
  return entries.length ? entries.map(([provider, version]) => version ? `${provider}@${version}` : provider).join(' + ') : ''
}
const baseFingerprint = computed(() =>
  formatVersions(comparison.data.value?.base_engine_versions) || engineFingerprint(selectedBaseRun.value))
const targetFingerprint = computed(() =>
  formatVersions(comparison.data.value?.target_engine_versions) || engineFingerprint(selectedTargetRun.value))
const currentProject = computed(() => projects.data.value?.find(item => item.id === project.value))
const label = (run: EvalRun) => {
  const revPrefix = isLocalOnlyProject(currentProject.value) ? `${t('Snapshot')} ` : ''
  return engineFingerprint(run) + ' · ' + revPrefix + (run.commit_sha?.slice(0, 12) ?? '—') + ' · ' + run.id
}
</script>

<template>
  <section class="page">
    <ProjectHeader :project-id="project" :projects="projects.data.value" section="comparison" fallback-title="Version Comparison"
      :route-scoped="Boolean(props.id)" :show-switcher="Boolean(props.id)"
      @select="project = $event; base = ''; target = ''" />
    <section class="panel">
      <div class="comparison-form form-stack">
        <label v-if="!props.id">{{ t('Project') }}<el-select v-model="project" filterable :placeholder="t('Select a Project')" @change="base = ''; target = ''"><el-option v-for="item in projects.data.value" :key="item.id" :label="item.name" :value="item.id" /></el-select></label>
        <label>{{ t('Base Eval Run') }}<el-select v-model="base" filterable :disabled="!project" :loading="runs.busy.value"><el-option v-for="item in runs.data.value" :key="item.id" :label="label(item)" :value="item.id" :disabled="item.id === target" /></el-select></label>
        <label>{{ t('Target Eval Run') }}<el-select v-model="target" filterable :disabled="!project" :loading="runs.busy.value"><el-option v-for="item in runs.data.value" :key="item.id" :label="label(item)" :value="item.id" :disabled="item.id === base" /></el-select></label>
      </div>
      <div v-if="project" class="toolbar section-gap">
        <el-button v-if="baseline" :disabled="base === baseline || target === baseline" @click="base = baseline">{{ t('Use baseline') }}</el-button>
        <el-button :disabled="!target && !base" @click="swap"><ArrowLeftRight :size="16" />{{ t('Swap') }}</el-button>
        <RouterLink :to="projectSectionPath(project, 'evaluations')" class="nav-btn nav-btn--subtle">
          <ChartNoAxesCombined :size="15" />{{ t('Evaluations') }}
        </RouterLink>
      </div>
      <Failure :error="projects.error.value || runs.error.value || comparison.error.value" />
      <div v-if="selectedBaseRun && selectedTargetRun" class="badge-row section-gap" data-testid="comparison-engine-fingerprints">
        <span class="meta">{{ t('Engine Fingerprint') }}:</span>
        <el-tag size="small" effect="plain">{{ t('Base') }} · {{ baseFingerprint }}</el-tag>
        <el-tag size="small" effect="plain">{{ t('Target') }} · {{ targetFingerprint }}</el-tag>
      </div>
      <div v-if="comparison.busy.value && base && target" class="section-gap" role="status" :aria-label="t('Loading')"><ElSkeleton :rows="2" animated /></div>
    </section>
    <ProjectChoices v-if="!project && projects.data.value?.length === 0" :projects="projects.data.value"
      hint="Choose two completed evaluations of the same project." @select="project = $event" />
    <ComparisonResult v-if="resultWithMeasurements" :comparison="resultWithMeasurements" />
    <Failure :error="cases.error.value" />
    <section v-if="showChanges" class="panel grid case-changes" v-loading="cases.busy.value">
      <div v-for="group in [{ title: 'Newly Failed Cases', rows: changes.failed }, { title: 'Fixed Cases', rows: changes.fixed }]" :key="group.title" v-show="group.rows !== undefined || cases.busy.value">
        <h2>{{ t(group.title) }}</h2>
        <ul v-if="group.rows?.length"><li v-for="key in group.rows" :key="key"><code>{{ key }}</code></li></ul>
        <p v-else-if="group.rows" class="meta">{{ t('None') }}</p>
      </div>
    </section>
  </section>
</template>

<style scoped>
.case-changes h2 { margin-bottom: 12px; }
.case-changes ul { display: grid; gap: 6px; margin: 0; padding-inline-start: 18px; overflow-wrap: anywhere; }
@media (width >= 940px) {
  .comparison-form { grid-template-columns: .8fr repeat(2, minmax(0, 1fr)); }
}
</style>
