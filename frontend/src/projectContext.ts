import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import type { useApi } from './api'
import { isLocalOnlyProject, type Project } from './contracts'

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
  let generation = 0

  const activeProjects = computed(() =>
    projects.value.filter(item => item.status === 'ACTIVE'),
  )
  const archivedProjects = computed(() =>
    projects.value.filter(item => item.status === 'ARCHIVED'),
  )
  const activeGitProjects = computed(() =>
    activeProjects.value.filter(item => !isLocalOnlyProject(item)),
  )

  const activeProject = computed(() =>
    activeProjects.value.find(item => item.id === activeId.value)
    ?? activeProjects.value[0],
  )

  const resolvedId = computed(() =>
    loaded.value ? (activeProject.value?.id ?? '') : (activeProject.value?.id || activeId.value),
  )

  function _commitActive(id: string) {
    activeId.value = id
    writeStoredId(id)
  }

  function setActive(id?: string | null) {
    const next = typeof id === 'string' ? id.trim() : ''
    if (!next) {
      _commitActive('')
      return
    }
    const known = projects.value.find(item => item.id === next)
    if (known) {
      if (known.status !== 'ACTIVE') return
      _commitActive(known.id)
      return
    }
    if (loaded.value) return
    _commitActive(next)
  }

  function _reconcileActive() {
    const current = activeProjects.value.find(item => item.id === activeId.value)
    if (current) return
    const fallback = activeProjects.value[0]?.id ?? ''
    _commitActive(fallback)
  }

  function rememberProjects(list: Project[]) {
    projects.value = list
    loaded.value = true
    _reconcileActive()
  }

  function rememberProject(project: Project, fallbackId?: string) {
    const id = project?.id || fallbackId || ''
    if (!id) return
    generation += 1
    const normalized = project.id ? project : { ...project, id }
    const index = projects.value.findIndex(item => item.id === id)
    if (index >= 0) {
      const copy = [...projects.value]
      copy[index] = normalized
      projects.value = copy
    } else {
      projects.value = [normalized, ...projects.value]
    }
    if (normalized.status === 'ACTIVE') {
      _commitActive(id)
    } else if (activeId.value === id) {
      _reconcileActive()
    }
  }

  function removeProject(projectId: string) {
    if (!projectId) return
    generation += 1
    projects.value = projects.value.filter(item => item.id !== projectId)
    if (activeId.value === projectId || !activeProjects.value.some(item => item.id === activeId.value)) {
      _reconcileActive()
    }
  }

  function loadProjects(api: ApiClient, options: { force?: boolean; signal?: AbortSignal } = {}): Promise<Project[]> {
    const { force = false, signal } = options
    if (!force && loaded.value) return Promise.resolve(projects.value)
    if (!force && inflight) return inflight
    busy.value = true
    const reqGen = generation
    const request = api.all<Project>('/projects', signal)
      .then(list => {
        if (reqGen === generation) {
          rememberProjects(list)
        }
        return projects.value
      })
      .finally(() => {
        if (inflight === request) inflight = null
        busy.value = false
      })
    inflight = request
    return request
  }

  function reset() {
    generation += 1
    projects.value = []
    loaded.value = false
    busy.value = false
    inflight = null
    _commitActive('')
  }

  return {
    activeId,
    projects,
    activeProjects,
    archivedProjects,
    activeGitProjects,
    loaded,
    busy,
    activeProject,
    resolvedId,
    setActive,
    rememberProjects,
    rememberProject,
    removeProject,
    loadProjects,
    reset,
  }
})
