<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useApi } from '../api'
import { canDiagnose, projectPath, runPath, type Project, type Run } from '../contracts'
import { useLatest } from '../evaluation'
import { t } from '../i18n'
import { projectSectionPath } from '../navigation'
import { useProjectContext } from '../projectContext'
import ProjectChoices from '../components/ProjectChoices.vue'
import ProjectHeader from '../components/ProjectHeader.vue'
import Failure from '../components/Failure.vue'
import RunDiagnostics from '../components/RunDiagnostics.vue'

const props = defineProps<{ id?: string; initialRun?: string }>()
const api = useApi(), route = useRoute(), router = useRouter()
const projectContext = useProjectContext()
const project = ref(props.id ?? ''), run = ref(props.initialRun ?? '')
watch(() => [props.id, route?.query.project_id, props.initialRun, route?.query.run_id] as const, ([propId, queryProject, propRun, queryRun]) => {
  if (typeof propId === 'string' && propId) project.value = propId
  else if (typeof queryProject === 'string' && queryProject) project.value = queryProject
  if (typeof propRun === 'string' && propRun) run.value = propRun
  else if (typeof queryRun === 'string') run.value = queryRun
}, { immediate: true })
const projects = useLatest(() => '', (_, signal) => projectContext.loadProjects(api, { signal }))
watch(projects.data, list => {
  if (!project.value && list?.length && route && route.path === '/diagnostics') {
    const preferred = projectContext.resolvedId || list.find(item => item.status === 'ACTIVE')?.id || ''
    if (!preferred) return
    project.value = preferred
    if (router) void router.replace(projectSectionPath(preferred, 'diagnostics'))
  }
})
const runs = useLatest(() => project.value, async (id, signal) =>
  id ? (await api.all<Run>(projectPath(id) + '/runs', signal)).filter(item => canDiagnose(item.status)) : [])
const selected = computed(() => runs.data.value?.find(item => item.id === run.value && item.project_id === project.value))
</script>

<template>
  <section class="page">
    <ProjectHeader :project-id="project" :projects="projects.data.value" section="diagnostics" fallback-title="Failure Diagnostics"
      :route-scoped="Boolean(props.id)" :show-switcher="Boolean(props.id)"
      @select="project = $event; run = ''" />
    <section class="panel">
      <div class="grid form-stack">
        <label v-if="!props.id">{{ t('Project') }}<el-select v-model="project" filterable :placeholder="t('Select a Project')" @change="run = ''">
          <el-option v-for="item in projects.data.value" :key="item.id"
            :label="item.status === 'ARCHIVED' ? `${item.name} (${t('ARCHIVED')})` : item.name"
            :value="item.id" />
        </el-select></label>
        <label>{{ t('Pipeline Run') }}<el-select v-model="run" filterable :no-data-text="t('No failed or gate-blocked runs')" :disabled="!project" :loading="runs.busy.value">
          <el-option v-for="item in runs.data.value" :key="item.id" :value="item.id"
            :label="t(item.status) + ' · ' + item.branch + ' · ' + item.id" />
        </el-select></label>
      </div>
      <Failure :error="projects.error.value || runs.error.value" />
      <div v-if="selected" class="section-gap"><RouterLink :to="runPath(selected.id)" class="nav-btn nav-btn--subtle nav-btn--sm">{{ t('Run Detail') }}</RouterLink></div>
      <p v-else-if="project && !runs.busy.value && runs.data.value?.length === 0" class="meta section-gap">{{ t('No failed or gate-blocked runs') }}</p>
      <p v-else-if="run && runs.data.value" class="meta section-gap">{{ t('Select a failed or gate-blocked Pipeline Run.') }}</p>
    </section>
    <ProjectChoices v-if="!project && projects.data.value?.length === 0" :projects="projects.data.value"
      hint="Select a failed or gate-blocked Pipeline Run." @select="project = $event" />
    <RunDiagnostics v-if="selected" :key="selected.id" :run-id="selected.id" />
  </section>
</template>
