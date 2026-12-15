import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import type { useApi } from './api'
import type { Project } from './contracts'

type ApiClient = ReturnType<typeof useApi>

const STORAGE_KEY = 'aof.activeProject'

function readStoredId() {
  try {
    return localStorage.getItem(STORAGE_KEY) || ''
  } catch {
    return ''
  }
}

function writeStoredId(id: string) {
  try {
    if (id) localStorage.setItem(STORAGE_KEY, id)
    else localStorage.removeItem(STORAGE_KEY)
  } catch {
    // Ignore storage quota / private mode restrictions.
  }
}

export const useProjectContext = defineStore('projectContext', () => {
  const activeId = ref<string>(readStoredId())
  const projects = ref<Project[]>([])
  const loaded = ref(false)
  const busy = ref(false)
  let inflight: Promise<Project[]> | null = null

  const activeProject = computed(() =>
    projects.value.find(item => item.id === activeId.value)
    ?? projects.value.find(item => item.status === 'ACTIVE')
    ?? projects.value[0],
  )

  const resolvedId = computed(() => activeProject.value?.id || activeId.value)

  function setActive(id?: string | null) {
    const next = typeof id === 'string' ? id.trim() : ''
    activeId.value = next
    writeStoredId(next)
  }

  function rememberProjects(list: Project[]) {
    projects.value = list
    loaded.value = true
    if (!list.length) {
      setActive('')
      return
    }
    if (!activeId.value || !list.some(item => item.id === activeId.value)) {
      const preferred = list.find(item => item.status === 'ACTIVE') ?? list[0]
      setActive(preferred.id)
    }
  }

  function rememberProject(project: Project, fallbackId?: string) {
    const id = project?.id || fallbackId || ''
    if (!id) return
    const normalized = project.id ? project : { ...project, id }
    const index = projects.value.findIndex(item => item.id === id)
    if (index >= 0) {
      const copy = [...projects.value]
      copy[index] = normalized
      projects.value = copy
    } else {
      projects.value = [normalized, ...projects.value]
    }
    setActive(id)
  }

  function loadProjects(api: ApiClient, options: { force?: boolean; signal?: AbortSignal } = {}): Promise<Project[]> {
    const { force = false, signal } = options
    if (!force && loaded.value) return Promise.resolve(projects.value)
    if (!force && inflight) return inflight
    busy.value = true
    const request = api.all<Project>('/projects', signal)
      .then(list => {
        rememberProjects(list)
        return list
      })
      .finally(() => {
        if (inflight === request) inflight = null
        busy.value = false
      })
    inflight = request
    return request
  }

  function reset() {
    projects.value = []
    loaded.value = false
    busy.value = false
    inflight = null
    setActive('')
  }

  return {
    activeId,
    projects,
    loaded,
    busy,
    activeProject,
    resolvedId,
    setActive,
    rememberProjects,
    rememberProject,
    loadProjects,
    reset,
  }
})
