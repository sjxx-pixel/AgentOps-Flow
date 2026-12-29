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

function raceWithAbort<T>(promise: Promise<T>, signal?: AbortSignal): Promise<T> {
  if (!signal) return promise
  if (signal.aborted) {
    return Promise.reject(signal.reason ?? new DOMException('The operation was aborted.', 'AbortError'))
  }
  return new Promise<T>((resolve, reject) => {
    const onAbort = () => {
      reject(signal.reason ?? new DOMException('The operation was aborted.', 'AbortError'))
    }
    signal.addEventListener('abort', onAbort, { once: true })
    promise.then(
      value => {
        signal.removeEventListener('abort', onAbort)
        resolve(value)
      },
      err => {
        signal.removeEventListener('abort', onAbort)
        reject(err)
      },
    )
  })
}

export const useProjectContext = defineStore('projectContext', () => {
  const activeId = ref<string>(readStoredId())
  const projects = ref<Project[]>([])
  const loaded = ref(false)
  const busy = ref(false)
  let inflight: Promise<Project[]> | null = null
  let resetGeneration = 0
  let loadSeq = 0
  const pendingRemembers = new Map<string, Project>()
  const pendingRemoves = new Set<string>()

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
    const normalized = project.id ? project : { ...project, id }
    pendingRemoves.delete(id)
    if (inflight) {
      pendingRemembers.set(id, normalized)
    }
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
    pendingRemembers.delete(projectId)
    if (inflight) {
      pendingRemoves.add(projectId)
    }
    projects.value = projects.value.filter(item => item.id !== projectId)
    if (activeId.value === projectId || !activeProjects.value.some(item => item.id === activeId.value)) {
      _reconcileActive()
    }
  }

  function loadProjects(api: ApiClient, options: { force?: boolean; signal?: AbortSignal } = {}): Promise<Project[]> {
    const { force = false, signal } = options
    if (!force && loaded.value) return raceWithAbort(Promise.resolve(projects.value), signal)
    if (!force && inflight) return raceWithAbort(inflight, signal)
    busy.value = true
    const reqReset = resetGeneration
    const reqSeq = ++loadSeq
    // Decouple shared inflight fetch from any single caller's AbortSignal so closing
    // one caller (e.g. QuickJump) cannot abort concurrent callers (e.g. Sidebar).
    const request = api.all<Project>('/projects')
      .then(list => {
        if (reqReset === resetGeneration && reqSeq === loadSeq) {
          const merged: Project[] = []
          const seenIds = new Set<string>()
          for (const item of list) {
            if (pendingRemoves.has(item.id)) continue
            const remembered = pendingRemembers.get(item.id)
            if (remembered) {
              const keepRemembered =
                typeof remembered.version_no !== 'number'
                || typeof item.version_no !== 'number'
                || remembered.version_no >= item.version_no
              merged.push(keepRemembered ? remembered : item)
            } else {
              merged.push(item)
            }
            seenIds.add(item.id)
          }
          for (const [id, remembered] of pendingRemembers.entries()) {
            if (!seenIds.has(id) && !pendingRemoves.has(id)) {
              merged.unshift(remembered)
            }
          }
          pendingRemembers.clear()
          pendingRemoves.clear()
          rememberProjects(merged)
        }
        return projects.value
      })
      .finally(() => {
        if (inflight === request) {
          inflight = null
          pendingRemembers.clear()
          pendingRemoves.clear()
          busy.value = false
        }
      })
    inflight = request
    return raceWithAbort(request, signal)
  }

  function reset() {
    resetGeneration += 1
    loadSeq += 1
    pendingRemembers.clear()
    pendingRemoves.clear()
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
