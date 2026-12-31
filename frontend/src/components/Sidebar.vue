<script setup lang="ts">
import { computed, onMounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { BookOpen, FolderPlus, LogOut } from 'lucide-vue-next'
import { useApi } from '../api'
import { t } from '../i18n'
import {
  activeProjectSection,
  activeSection,
  navigation,
  projectSectionPath,
  projectSectionsFor,
} from '../navigation'
import { useProjectContext } from '../projectContext'
import { openUserGuide } from '../userGuide'

const emit = defineEmits<{ navigate: []; signOut: [] }>()
const api = useApi()
const route = useRoute()
const router = useRouter()
const ctx = useProjectContext()

const activeWorkspace = computed(() => activeSection(route.path))
const activeStep = computed(() => activeProjectSection(route.path))
const sidebarProjects = computed(() => ctx.activeProjects)
const currentProjectId = computed(() => ctx.resolvedId)
const visibleProjectSections = computed(() => projectSectionsFor(ctx.activeProject))
const workspaceGroups = computed(() => navigation.slice(0, -1))
const bottomGroup = computed(() => navigation[navigation.length - 1])

onMounted(() => {
  if (!ctx.loaded) {
    void ctx.loadProjects(api).catch(() => {})
  }
})

function switchProject(nextId: string) {
  if (!nextId) return
  ctx.setActive(nextId)
  const targetSection = activeStep.value ?? 'overview'
  emit('navigate')
  void router.push(projectSectionPath(nextId, targetSection))
}

function openGuide() {
  emit('navigate')
  openUserGuide()
}
</script>

<template>
  <div class="sidebar">
    <RouterLink class="brand" to="/" aria-label="AgentOpsFlow" @click="$emit('navigate')">
      <img src="/mark.svg" alt="" width="32" height="32"><span>AgentOpsFlow</span>
    </RouterLink>
    <nav :aria-label="t('Navigation')">
      <div v-for="group in workspaceGroups" :key="group.label" class="nav-group">
        <div v-if="group.label" class="nav-label">{{ t(group.label) }}</div>
        <RouterLink v-for="link in group.links" :key="link.path" :to="link.path"
          :class="{ selected: activeWorkspace === link.path }" :title="t(link.title)" :aria-label="t(link.title)"
          @click="$emit('navigate')">
          <component :is="link.icon" :size="17" /><span>{{ t(link.title) }}</span>
        </RouterLink>
      </div>

      <div class="nav-group project-workbench">
        <div class="nav-label">{{ t('Current Project') }}</div>
        <div v-if="sidebarProjects.length" class="sidebar-project-picker">
          <el-select :model-value="currentProjectId" size="small" filterable :placeholder="t('Select a Project')"
            :aria-label="t('Current Project')" @change="switchProject">
            <el-option v-for="item in sidebarProjects" :key="item.id"
              :label="item.name"
              :value="item.id" />
          </el-select>
        </div>
        <template v-if="currentProjectId && sidebarProjects.length">
          <RouterLink v-for="(section, index) in visibleProjectSections" :key="section.key"
            :to="projectSectionPath(currentProjectId, section.key)"
            :class="{ selected: activeStep === section.key }"
            :title="`${index + 1}. ${t(section.title)}`"
            :aria-label="t(section.title)"
            @click="$emit('navigate')">
            <component :is="section.icon" :size="17" />
            <span class="workbench-label"><small class="workbench-step">{{ index + 1 }}</small>{{ t(section.title) }}</span>
          </RouterLink>
        </template>
        <RouterLink v-else to="/projects" class="sidebar-empty-project" :title="t('New or Discover Project')" @click="$emit('navigate')">
          <FolderPlus :size="17" /><span>{{ t('New or Discover Project') }}</span>
        </RouterLink>
      </div>

      <div v-if="bottomGroup" class="nav-group">
        <RouterLink v-for="link in bottomGroup.links" :key="link.path" :to="link.path"
          :class="{ selected: activeWorkspace === link.path }" :title="t(link.title)" :aria-label="t(link.title)"
          @click="$emit('navigate')">
          <component :is="link.icon" :size="17" /><span>{{ t(link.title) }}</span>
        </RouterLink>
      </div>
    </nav>
    <div class="sidebar-footer">
      <button
        class="sidebar-guide"
        type="button"
        data-testid="sidebar-user-guide-btn"
        :title="t('User Guide')"
        :aria-label="t('User Guide')"
        @click="openGuide"
      >
        <BookOpen :size="17" /><span>{{ t('User Guide') }}</span>
      </button>
      <button class="signout" type="button" :title="t('Sign Out')" :aria-label="t('Sign Out')" @click="$emit('signOut')">
        <LogOut :size="17" /><span>{{ t('Sign Out') }}</span>
      </button>
    </div>
  </div>
</template>

<style scoped>
.sidebar-footer {
  display: grid;
  gap: 2px;
}

.sidebar-guide {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 0 12px;
  min-height: 34px;
  border: 0;
  border-radius: 9px;
  color: var(--text);
  background: transparent;
  font-size: 13.5px;
  font-weight: 500;
  white-space: nowrap;
  transition: color .16s, background-color .16s;
}

.sidebar-guide svg { color: var(--accent); }
.sidebar-guide:hover { background: var(--subtle); color: var(--accent); }
:global(.compact) .sidebar-guide { justify-content: center; }
</style>
