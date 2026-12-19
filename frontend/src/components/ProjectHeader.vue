<script setup lang="ts">
import { computed } from 'vue'
import { useRouter } from 'vue-router'
import { ArrowLeft } from 'lucide-vue-next'
import type { Project } from '../contracts'
import { t } from '../i18n'
import { projectSectionPath, type ProjectSectionKey } from '../navigation'
import { useProjectContext } from '../projectContext'
import ProjectNav from './ProjectNav.vue'

const props = withDefaults(defineProps<{
  projectId?: string
  projectName?: string
  section: ProjectSectionKey
  fallbackTitle: string
  projects?: Project[]
  disabled?: boolean
  routeScoped?: boolean
  showSwitcher?: boolean
}>(), {
  projectId: '',
  projectName: '',
  projects: undefined,
  disabled: false,
  routeScoped: true,
  showSwitcher: true,
})

const emit = defineEmits<{ select: [id: string] }>()
const router = useRouter()
const ctx = useProjectContext()

const list = computed(() => (props.projects !== undefined ? props.projects : ctx.activeProjects))
const currentRecord = computed(() =>
  (props.projects ?? ctx.projects).find(item => item.id === props.projectId)
  ?? ctx.projects.find(item => item.id === props.projectId),
)
const isArchivedCurrent = computed(() => currentRecord.value?.status === 'ARCHIVED')
const switcherItems = computed(() => {
  const base = list.value.filter(item => item.status === 'ACTIVE')
  if (props.projects !== undefined && base.length !== list.value.length && isArchivedCurrent.value && currentRecord.value) {
    return [currentRecord.value, ...base]
  }
  return base
})
const title = computed(() =>
  props.projectName
  || currentRecord.value?.name
  || t(props.fallbackTitle),
)

function onSwitch(nextId: string) {
  if (!nextId || nextId === props.projectId) return
  ctx.setActive(nextId)
  emit('select', nextId)
  if (props.routeScoped && router) {
    void router.push(projectSectionPath(nextId, props.section))
  }
}
</script>

<template>
  <div class="project-header-wrap">
    <div class="page-head">
      <div class="page-head-start">
        <RouterLink :to="isArchivedCurrent ? '/archived-projects' : '/projects'" class="nav-btn nav-btn--back">
          <ArrowLeft :size="15" />
          <span>{{ t(isArchivedCurrent ? 'Archived Projects' : 'All Projects') }}</span>
        </RouterLink>
        <div class="project-identity">
          <h1>{{ title }}</h1>
          <el-tag v-if="isArchivedCurrent" size="small" type="info">{{ t('ARCHIVED') }}</el-tag>
          <el-select v-if="showSwitcher && !isArchivedCurrent && (switcherItems.length > 0 || !projectId)" :model-value="projectId" size="small"
            filterable class="project-switcher" :disabled="disabled" :placeholder="t('Select a Project')"
            :aria-label="t('Project')" @update:model-value="onSwitch">
            <el-option v-for="item in switcherItems" :key="item.id"
              :label="item.status === 'ARCHIVED' ? `${item.name} (${t('ARCHIVED')})` : item.name"
              :value="item.id" />
          </el-select>
        </div>
      </div>
      <div v-if="$slots.actions" class="toolbar">
        <slot name="actions" />
      </div>
    </div>
    <ProjectNav v-if="projectId" :id="projectId" :section="section" :project="currentRecord" />
  </div>
</template>

<style scoped>
.project-header-wrap {
  display: grid;
  gap: 14px;
  min-width: 0;
}

.project-identity {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px;
  min-width: 0;
}

.project-switcher {
  width: 210px;
  max-width: 100%;
}
</style>
