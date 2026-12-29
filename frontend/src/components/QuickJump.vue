<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { CornerDownLeft, FolderGit2, Search, X } from 'lucide-vue-next'
import { useRouter } from 'vue-router'
import { useApi } from '../api'
import { projectPath, type Project } from '../contracts'
import { useLatest } from '../evaluation'
import { t } from '../i18n'
import { matchesProject, pages, projectSectionPath, projectSectionsFor } from '../navigation'
import { useProjectContext } from '../projectContext'
import Failure from './Failure.vue'

const emit = defineEmits<{ close: [] }>()
const router = useRouter()
const api = useApi()
const ctx = useProjectContext()
const query = ref('')
const index = ref(0)
const input = ref<HTMLInputElement>()
const results = ref<HTMLElement>()
const projects = useLatest(() => '', (_, signal) => ctx.loadProjects(api, { signal }))
const options = computed(() => {
  const search = query.value.trim().toLowerCase()
  const activeId = ctx.resolvedId
  const activeProj = ctx.activeProject
  const activeName = activeProj?.name ?? t('Current Project')
  const links = pages.filter(page => (t(page.title) + ' ' + page.title).toLowerCase().includes(search))
    .map(page => ({ ...page, title: t(page.title), hint: t('Workspace') }))
  const projectLinks = activeId && activeProj
    ? projectSectionsFor(activeProj).filter(section => (t(section.title) + ' ' + section.title).toLowerCase().includes(search))
      .map(section => ({
        title: t(section.title),
        path: projectSectionPath(activeId, section.key),
        icon: section.icon,
        hint: activeName,
      }))
    : []
  const matches = (projects.data.value ?? [])
    .filter(project => project.status === 'ACTIVE' && matchesProject(project, search))
    .map(project => ({ title: project.name, path: projectPath(project.id), icon: FolderGit2, hint: project.slug }))
  return search ? [...matches, ...projectLinks, ...links] : [...links, ...projectLinks, ...matches]
})
watch(query, () => { index.value = 0; results.value?.scrollTo?.(0, 0) })
function move(event: KeyboardEvent, step: number) {
  if (event.isComposing) return
  event.preventDefault()
  const count = options.value.length
  if (!count) return
  index.value = (index.value + step + count) % count
  void nextTick(() => results.value?.children[index.value]?.scrollIntoView?.({ block: 'nearest' }))
}
function choose(event: KeyboardEvent) {
  const item = options.value[index.value]
  if (item && !event.isComposing) {
    emit('close')
    void router.push(item.path)
  }
}
</script>

<template>
  <el-dialog :model-value="true" :title="t('Find pages or projects')" width="min(540px, 94vw)"
    class="jump-dialog" :show-close="false" @open-auto-focus="nextTick(() => input?.focus())" @opened="input?.focus()" @closed="emit('close')">
    <template #header>
      <div class="jump-input">
        <Search :size="20" />
        <input ref="input" v-model="query" autocomplete="off" role="combobox" aria-expanded="true"
          aria-controls="jump-results" :aria-activedescendant="options.length ? 'jump-' + index : undefined"
          :aria-label="t('Find pages or projects')" :placeholder="t('Find pages or projects')"
          @keydown.down="move($event, 1)" @keydown.up="move($event, -1)" @keydown.enter="choose">
        <button type="button" class="icon-button" :aria-label="t('Close')" @click="emit('close')">
          <kbd>Esc</kbd><X :size="18" />
        </button>
      </div>
    </template>
    <Failure :error="projects.error.value" />
    <div id="jump-results" ref="results" role="listbox" class="jump-results" :aria-label="t('Navigation')">
      <RouterLink v-for="(item, i) in options" :id="'jump-' + i" :key="item.path + '::' + item.hint + '::' + item.title" :to="item.path" role="option"
        :aria-selected="index === i" tabindex="-1" @pointermove="index = i" @click="emit('close')">
        <component :is="item.icon" :size="17" />
        <span>{{ item.title }}</span><small>{{ item.hint }}</small><CornerDownLeft v-if="index === i" :size="15" />
      </RouterLink>
    </div>
    <p v-if="!options.length" class="meta" role="status">{{ t(projects.busy.value ? 'Loading' : 'No results') }}</p>
  </el-dialog>
</template>

<style scoped>
.jump-input, .jump-results a {
  display: flex;
  align-items: center;
  gap: 12px;
}

.jump-input { color: var(--muted); }
.jump-input button svg { display: none; }

@media (pointer: coarse), (width <= 600px) {
  .jump-input kbd { display: none; }
  .jump-input button svg { display: block; }
}

.jump-input input {
  border: 0;
  background: none;
  outline: none;
  color: var(--ink);
  font-size: 16px;
  flex: 1;
  min-width: 0;
}

.jump-results {
  overflow: auto;
  max-height: 48vh;
  margin: 0 -8px;
  scrollbar-width: thin;
}

.jump-results a {
  padding: 11px;
  border-radius: 8px;
  color: var(--ink);
  transition: background-color .12s, color .12s;
}

.jump-results a[aria-selected="true"] {
  background: var(--active);
  color: var(--accent);
  text-decoration: none;
}

.jump-results span, .jump-results small {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.jump-results small {
  color: var(--muted);
  margin-left: auto;
  max-width: 38%;
}

@media (width <= 520px) {
  .jump-results a {
    display: grid;
    grid-template-columns: 18px minmax(0, 1fr) 16px;
    gap: 3px 10px;
  }

  .jump-results svg { grid-row: 1 / 3; }
  .jump-results svg:last-child { grid-column: 3; }
  .jump-results small { grid-column: 2; max-width: 100%; margin: 0; }
}
</style>
