import { computed, onBeforeUnmount, shallowRef } from 'vue'
import { useApi } from './api'
import { useAction } from './async'
import { isLocalOnlyProject, projectPath, type Page, type Project, type Run } from './contracts'
import { useProjectContext } from './projectContext'

export function useWorkspaceRuns(limit: number) {
  const api = useApi()
  const action = useAction()
  const ctx = useProjectContext()
  const projects = shallowRef<Project[]>()
  const recent = shallowRef<Run[]>()
  const byId = computed(() => new Map(projects.value?.map(project => [project.id, project])))
  const triggerProjects = computed(() =>
    (projects.value ?? []).filter(project => project.status === 'ACTIVE' && !isLocalOnlyProject(project)),
  )
  const historyProjects = computed(() =>
    (projects.value ?? []).filter(project => !isLocalOnlyProject(project)),
  )
  const controller = new AbortController()
  const { signal } = controller
  onBeforeUnmount(() => controller.abort())

  function load(force = false) {
    return action.run(async () => {
      const records = await ctx.loadProjects(api, { force, signal })
      projects.value = records
      const gitProjects = records.filter(project => !isLocalOnlyProject(project))
      // Each Git-bound project contributes at most `limit` runs (including archived historical records).
      let latest: Run[] = []
      for (let index = 0; index < gitProjects.length; index += 5) {
        const pages = await Promise.all(gitProjects.slice(index, index + 5).map(project =>
          api.json<Page<Run>>(projectPath(project.id) + '/runs?page=1&page_size=' + limit, { signal })))
        latest.push(...pages.flatMap(page => page.items))
        latest.sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at) || b.id.localeCompare(a.id))
        latest = latest.slice(0, limit)
      }
      recent.value = latest
    })
  }
  return { load, projects, triggerProjects, historyProjects, recent, byId, busy: action.busy, error: action.error }
}
