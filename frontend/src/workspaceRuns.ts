import { computed, onBeforeUnmount, shallowRef } from 'vue'
import { useApi } from './api'
import { useAction } from './async'
import { projectPath, type Page, type Project, type Run } from './contracts'
import { useProjectContext } from './projectContext'

export function useWorkspaceRuns(limit: number) {
  const api = useApi()
  const action = useAction()
  const ctx = useProjectContext()
  const projects = shallowRef<Project[]>()
  const recent = shallowRef<Run[]>()
  const byId = computed(() => new Map(projects.value?.map(project => [project.id, project])))
  const controller = new AbortController()
  const { signal } = controller
  onBeforeUnmount(() => controller.abort())

  function load(force = false) {
    return action.run(async () => {
      const records = await ctx.loadProjects(api, { force, signal })
      projects.value = records
      // Each project contributes at most `limit` runs. Keep just the latest after each batch.
      let latest: Run[] = []
      for (let index = 0; index < records.length; index += 5) {
        const pages = await Promise.all(records.slice(index, index + 5).map(project =>
          api.json<Page<Run>>(projectPath(project.id) + '/runs?page=1&page_size=' + limit, { signal })))
        latest.push(...pages.flatMap(page => page.items))
        latest.sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at) || b.id.localeCompare(a.id))
        latest = latest.slice(0, limit)
      }
      recent.value = latest
    })
  }
  return { load, projects, recent, byId, busy: action.busy, error: action.error }
}
