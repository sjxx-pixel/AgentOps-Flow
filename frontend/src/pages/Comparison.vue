<script setup lang="ts">
import { ElSkeleton } from 'element-plus'
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useApi } from '../api'
import { useAction } from '../async'
import {
  isLocalOnlyProject,
  projectPath,
  type CaseDiffRow,
  type CaseDiffSortBy,
  type CaseDiffSortDir,
  type CaseDiffTransitionFilter,
  type EvalCaseRow,
  type EvalComparison,
  type EvalRun,
  type Page,
  type Project,
} from '../contracts'
import { caseCanBePromoted, engineFingerprint, evalRunPath, evaluationPath, useLatest } from '../evaluation'
import { t } from '../i18n'
import { projectSectionPath } from '../navigation'
import { useProjectContext } from '../projectContext'
import CaseDiffDrawer from '../components/CaseDiffDrawer.vue'
import CaseDiffMatrix from '../components/CaseDiffMatrix.vue'
import ComparisonResult from '../components/ComparisonResult.vue'
import { ArrowLeftRight, ChartNoAxesCombined } from 'lucide-vue-next'
import ProjectChoices from '../components/ProjectChoices.vue'
import ProjectHeader from '../components/ProjectHeader.vue'
import Failure from '../components/Failure.vue'

const props = defineProps<{ id?: string; initialProject?: string; initialBase?: string; initialTarget?: string }>()
const api = useApi()
const route = useRoute()
const router = useRouter()
const projectContext = useProjectContext()
const project = ref(props.id ?? props.initialProject ?? ''), base = ref(props.initialBase ?? ''), target = ref(props.initialTarget ?? '')
watch(() => props.initialBase, next => {
  if (next) base.value = next
})
watch(() => props.initialTarget, next => {
  if (next) target.value = next
})
const projects = useLatest(() => '', (_, signal) => projectContext.loadProjects(api, { signal }))
const membership = useLatest(() => '', (_, signal) => api.json<{ role?: string }>('/auth/me', { signal }).catch(() => null))
const admin = computed(() => membership.data.value?.role?.toLowerCase() === 'admin')
const pinBaseline = useAction()
const baselinePinnedNotice = ref('')

// Case-by-Case Diff Workbench state
const diffTransition = ref<CaseDiffTransitionFilter>('ALL')
const diffCriticalOnly = ref(false)
const diffGateRuleId = ref('')
const diffMetric = ref('')
const diffMinDelta = ref('')
const diffMaxDelta = ref('')
const diffSearch = ref('')
const diffSortBy = ref<CaseDiffSortBy>('regression_first')
const diffSortDir = ref<CaseDiffSortDir>('asc')
const diffPage = ref(1)
const diffPageSize = 20
const activeDiffCase = ref<CaseDiffRow>()

function resetDiffFilters() {
  diffTransition.value = 'ALL'
  diffCriticalOnly.value = false
  diffGateRuleId.value = ''
  diffMetric.value = ''
  diffMinDelta.value = ''
  diffMaxDelta.value = ''
  diffSearch.value = ''
  diffSortBy.value = 'regression_first'
  diffSortDir.value = 'asc'
  diffPage.value = 1
}

watch([project, base, target], () => {
  diffPage.value = 1
  diffMinDelta.value = ''
  diffMaxDelta.value = ''
  activeDiffCase.value = undefined
})
watch([diffTransition, diffCriticalOnly, diffGateRuleId, diffMetric, diffMinDelta, diffMaxDelta, diffSearch, diffSortBy, diffSortDir], () => {
  diffPage.value = 1
})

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
  const id = projectContext.projects.find(item => item.id === project.value)?.baseline_eval_run_id
    ?? projects.data.value?.find(item => item.id === project.value)?.baseline_eval_run_id
  return runs.data.value?.find(run => run.id === id)?.id
})
function swap() {
  const previous = base.value
  base.value = target.value
  target.value = previous
}
const canPinTargetAsBaseline = computed(() => Boolean(
  admin.value
  && project.value
  && target.value
  && selectedTargetRun.value?.origin !== 'LOCAL_SDK'
  && comparison.data.value
  && ['INCOMPATIBLE', 'LIMITED'].includes(comparison.data.value.comparability)
  && baseline.value !== target.value,
))
function pinTargetAsBaseline() {
  return pinBaseline.run(async () => {
    if (!project.value || !target.value) return
    baselinePinnedNotice.value = ''
    const endpoint = projectPath(project.value)
    const fresh = await api.json<Project>(endpoint)
    const updated = await api.json<Project>(endpoint, {
      method: 'PATCH',
      body: { baseline_eval_run_id: target.value, version_no: fresh.version_no },
    })
    projectContext.rememberProject(updated, project.value)
    baselinePinnedNotice.value = t('Target pinned as new baseline.')
  })
}
const comparison = useLatest(() => [project.value, base.value, target.value] as const, ([id, from, to], signal) =>
  id && from && to && from !== to ? api.json<EvalComparison>(projectPath(id) + '/compare?' +
    new URLSearchParams({ base_run_id: from, target_run_id: to }), { signal }) : Promise.resolve(undefined))

const caseDiff = useLatest(
  () => [
    project.value,
    base.value,
    target.value,
    diffTransition.value,
    diffCriticalOnly.value,
    diffGateRuleId.value,
    diffMetric.value,
    comparison.data.value?.comparability === 'DIRECT' ? diffMinDelta.value : '',
    comparison.data.value?.comparability === 'DIRECT' ? diffMaxDelta.value : '',
    diffSearch.value,
    diffSortBy.value,
    diffSortDir.value,
    diffPage.value,
  ] as const,
  async ([id, from, to, tr, crit, gateId, metric, minD, maxD, q, sBy, sDir, pg], signal) => {
    if (!id || !from || !to || from === to) return undefined
    const params = new URLSearchParams({
      base_run_id: from,
      target_run_id: to,
      transition: tr,
      sort_by: sBy,
      sort_dir: sDir,
      page: String(pg),
      page_size: String(diffPageSize),
    })
    if (crit) params.set('critical_only', 'true')
    if (gateId) params.set('gate_rule_id', gateId)
    if (metric) {
      params.set('metric', metric)
      if (minD.trim() !== '' && Number.isFinite(Number(minD))) params.set('min_delta', minD.trim())
      if (maxD.trim() !== '' && Number.isFinite(Number(maxD))) params.set('max_delta', maxD.trim())
    }
    if (q.trim()) params.set('search', q.trim())
    const res = await api.json<Page<CaseDiffRow>>(projectPath(id) + '/case-diff?' + params, { signal })
    if (!Array.isArray(res?.items) || !res.items.every(item => typeof item?.case_key === 'string' && Array.isArray(item?.metrics))) {
      return { items: [], total: 0, page: 1, page_size: diffPageSize }
    }
    return res
  },
  { keepPrevious: (next, prev) => Boolean(prev && next[0] === prev[0] && next[1] === prev[1] && next[2] === prev[2]) },
)

const diffRows = computed(() => caseDiff.data.value?.items ?? [])
const activeDrawerIndex = computed(() =>
  activeDiffCase.value ? diffRows.value.findIndex(r => r.case_key === activeDiffCase.value?.case_key) : -1,
)

function openCaseDetail(caseKey: string) {
  const loaded = diffRows.value.find(row => row.case_key === caseKey)
  if (loaded) {
    activeDiffCase.value = loaded
    return
  }
  if (!target.value || !router) return
  void router.push({ path: evaluationPath(target.value), query: { case_key: caseKey } })
}

function stepDrawer(offset: -1 | 1) {
  const nextIdx = activeDrawerIndex.value + offset
  if (nextIdx >= 0 && nextIdx < diffRows.value.length) {
    activeDiffCase.value = diffRows.value[nextIdx]
  }
}

const resultWithMeasurements = computed(() => {
  const result = comparison.data.value
  if (!result) return undefined
  const from = runs.data.value?.find(run => run.id === result.base_run_id)
  const to = runs.data.value?.find(run => run.id === result.target_run_id)
  if (!from || !to) return result
  const metrics = [...result.metrics]
  for (const name of ['p95_latency_ms', 'estimated_cost_usd'] as const) {
    if (metrics.some(metric => metric.name === name)) continue
    const baseVal = from[name] ?? null
    const targetVal = to[name] ?? null
    const delta = result.comparability === 'DIRECT' && baseVal != null && targetVal != null
      ? (Number(targetVal) - Number(baseVal)).toFixed(6) : null
    metrics.push({ name, base: baseVal, target: targetVal, delta })
  }
  for (const name of ['prompt_tokens', 'completion_tokens'] as const) {
    if (metrics.some(metric => metric.name === name)) continue
    const baseVal = from[name] ?? null
    const targetVal = to[name] ?? null
    if (baseVal == null && targetVal == null) continue
    const delta = result.comparability === 'DIRECT' && baseVal != null && targetVal != null
      ? String(Number(targetVal) - Number(baseVal)) : null
    metrics.push({ name, base: baseVal, target: targetVal, delta })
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
  const previous = new Map(before?.map(row => [row.case_key, row.result.derived_status ?? row.result.status]))
  const isFailureOrUnknown = (status: string) => caseCanBePromoted(status) || status === 'UNKNOWN'
  return {
    failed: result?.newly_failed_cases ?? after?.filter(row => previous.get(row.case_key) === 'PASS' && isFailureOrUnknown(row.result.derived_status ?? row.result.status)).map(row => row.case_key),
    fixed: result?.fixed_cases ?? after?.filter(row => (row.result.derived_status ?? row.result.status) === 'PASS' && isFailureOrUnknown(previous.get(row.case_key) ?? '')).map(row => row.case_key),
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
const hasLocalSdkSelection = computed(() =>
  selectedBaseRun.value?.origin === 'LOCAL_SDK' || selectedTargetRun.value?.origin === 'LOCAL_SDK',
)
const label = (run: EvalRun) => {
  const sdkPrefix = run.origin === 'LOCAL_SDK' ? `[${t('LOCAL_SDK')}] ` : ''
  const revPrefix = isLocalOnlyProject(currentProject.value) ? `${t('Snapshot')} ` : ''
  return sdkPrefix + engineFingerprint(run) + ' · ' + revPrefix + (run.commit_sha?.slice(0, 12) ?? '—') + ' · ' + run.id
}
</script>

<template>
  <section class="page">
    <ProjectHeader :project-id="project" :projects="projects.data.value" section="comparison" fallback-title="Version Comparison"
      :route-scoped="Boolean(props.id)" :show-switcher="Boolean(props.id)"
      @select="project = $event; base = ''; target = ''" />
    <section class="panel">
      <div class="comparison-form form-stack">
        <label v-if="!props.id">{{ t('Project') }}<el-select v-model="project" filterable :placeholder="t('Select a Project')" @change="base = ''; target = ''"><el-option v-for="item in projects.data.value" :key="item.id" :label="item.name" :value="item.id" :disabled="false" /></el-select></label>
        <label>{{ t('Base Eval Run') }}<el-select v-model="base" filterable :disabled="!project" :loading="runs.busy.value"><el-option v-for="item in runs.data.value" :key="item.id" :label="label(item)" :value="item.id" :disabled="item.id === target" /></el-select></label>
        <label>{{ t('Target Eval Run') }}<el-select v-model="target" filterable :disabled="!project" :loading="runs.busy.value"><el-option v-for="item in runs.data.value" :key="item.id" :label="label(item)" :value="item.id" :disabled="item.id === base" /></el-select></label>
      </div>
      <div v-if="project" class="toolbar section-gap">
        <el-button v-if="baseline" :disabled="base === baseline || target === baseline" @click="base = baseline">{{ t('Use baseline') }}</el-button>
        <el-button :disabled="!target && !base" @click="swap"><ArrowLeftRight :size="16" />{{ t('Swap') }}</el-button>
        <RouterLink v-if="base" :to="evaluationPath(base)" class="nav-btn nav-btn--subtle" data-testid="base-eval-link">
          {{ t('Base Evaluation') }}
        </RouterLink>
        <RouterLink v-if="target" :to="evaluationPath(target)" class="nav-btn nav-btn--subtle" data-testid="target-eval-link">
          {{ t('Target Evaluation') }}
        </RouterLink>
        <el-button v-if="canPinTargetAsBaseline" type="primary" plain data-testid="pin-target-baseline-btn"
          :loading="pinBaseline.busy.value" @click="pinTargetAsBaseline">
          {{ t('Pin Target as Baseline') }}
        </el-button>
        <RouterLink :to="projectSectionPath(project, 'evaluations')" class="nav-btn nav-btn--subtle">
          <ChartNoAxesCombined :size="15" />{{ t('Evaluations') }}
        </RouterLink>
      </div>
      <el-alert v-if="baselinePinnedNotice" type="success" show-icon :title="baselinePinnedNotice" class="section-gap" @close="baselinePinnedNotice = ''" />
      <el-alert
        v-if="hasLocalSdkSelection"
        type="warning"
        show-icon
        :closable="false"
        class="section-gap"
        data-testid="local-sdk-provenance-banner"
        :title="t('Local SDK Self-Reported Run: fast inner-loop evidence only. Cannot be pinned as a protected Baseline or authorize Releases; run an isolated CI Pipeline Run to promote.')"
      />
      <Failure :error="projects.error.value || runs.error.value || comparison.error.value || pinBaseline.error.value" />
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
    <Failure :error="cases.error.value || caseDiff.error.value" />
    <section v-if="showChanges" class="panel grid case-changes" v-loading="cases.busy.value && !cases.data.value">
      <div v-for="group in [{ title: 'Newly Failed Cases', rows: changes.failed }, { title: 'Fixed Cases', rows: changes.fixed }]" :key="group.title" v-show="group.rows !== undefined || cases.busy.value">
        <h2>{{ t(group.title) }}</h2>
        <ul v-if="group.rows?.length">
          <li v-for="key in group.rows" :key="key">
            <a v-if="target" :href="evaluationPath(target) + '?case_key=' + encodeURIComponent(key)" :data-testid="'case-change-link-' + key" @click.prevent="openCaseDetail(key)"><code>{{ key }}</code></a>
            <code v-else>{{ key }}</code>
          </li>
        </ul>
        <p v-else-if="group.rows" class="meta">{{ t('None') }}</p>
      </div>
    </section>

    <CaseDiffMatrix
      v-if="comparison.data.value && (diffRows.length > 0 || caseDiff.busy.value || comparison.data.value.transition_counts !== undefined)"
      :comparison="comparison.data.value"
      :rows="diffRows"
      :total="caseDiff.data.value?.total ?? 0"
      :page="diffPage"
      :page-size="diffPageSize"
      :busy="caseDiff.busy.value"
      :transition="diffTransition"
      :critical-only="diffCriticalOnly"
      :gate-rule-id="diffGateRuleId"
      :metric="diffMetric"
      :min-delta="diffMinDelta"
      :max-delta="diffMaxDelta"
      :search="diffSearch"
      :sort-by="diffSortBy"
      :sort-dir="diffSortDir"
      @update:transition="diffTransition = $event"
      @update:critical-only="diffCriticalOnly = $event"
      @update:gate-rule-id="diffGateRuleId = $event"
      @update:metric="diffMetric = $event; if (!$event) { diffMinDelta = ''; diffMaxDelta = ''; if (diffSortBy === 'metric_delta') diffSortBy = 'regression_first' }"
      @update:min-delta="diffMinDelta = $event"
      @update:max-delta="diffMaxDelta = $event"
      @update:search="diffSearch = $event"
      @update:sort="(by, dir) => { diffSortBy = by; diffSortDir = dir }"
      @update:page="diffPage = $event"
      @reset="resetDiffFilters"
      @inspect="activeDiffCase = $event"
    />

    <CaseDiffDrawer
      v-if="comparison.data.value"
      :row="activeDiffCase"
      :project-id="project"
      :base-run-id="comparison.data.value.base_run_id"
      :target-run-id="comparison.data.value.target_run_id"
      :comparability="comparison.data.value.comparability"
      :current-index="activeDrawerIndex"
      :total-loaded="diffRows.length"
      @close="activeDiffCase = undefined"
      @prev="stepDrawer(-1)"
      @next="stepDrawer(1)"
    />
  </section>
</template>

<style scoped>
.case-changes h2 { margin-bottom: 12px; }
.case-changes ul { display: grid; gap: 6px; margin: 0; padding-inline-start: 18px; overflow-wrap: anywhere; }
@media (width >= 940px) {
  .comparison-form { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .comparison-form:has(> :nth-child(3)) { grid-template-columns: .8fr repeat(2, minmax(0, 1fr)); }
}
</style>