import type { Pinia } from 'pinia'
import { createRouter, createWebHistory } from 'vue-router'
import { refreshDesktopSession, setUnauthorizedHandler } from './api'
import { canSilentlyRefreshDesktopSession } from './desktop'
import { projectIdFromPath, projectSectionPath, type ProjectSectionKey } from './navigation'
import { useProjectContext } from './projectContext'
import { useSession } from './session'

const legacySectionRoutes: Record<string, ProjectSectionKey> = {
  '/quality-gates': 'quality-gate',
  '/evaluations': 'evaluations',
  '/comparison': 'comparison',
  '/deployments': 'deployments',
  '/diagnostics': 'diagnostics',
}

export function makeRouter(pinia: Pinia) {
  const router = createRouter({
    history: createWebHistory(),
    scrollBehavior(to, from, saved) {
      if (saved) return saved
      if (to.path !== from.path) return { top: 0 }
    },
    routes: [
      { path: '/login', component: () => import('./pages/Login.vue') },
      { path: '/', component: () => import('./pages/Dashboard.vue') },
      { path: '/runs', component: () => import('./pages/WorkspaceRuns.vue') },
      { path: '/projects', component: () => import('./pages/Projects.vue'), props: { viewMode: 'active' } },
      { path: '/archived-projects', component: () => import('./pages/Projects.vue'), props: { viewMode: 'archived' } },
      { path: '/projects/:id', component: () => import('./pages/ProjectDetail.vue'), props: true },
      { path: '/projects/:id/pipeline', component: () => import('./pages/Pipeline.vue'), props: true },
      { path: '/projects/:id/quality-gate', component: () => import('./pages/QualityGates.vue'), props: true },
      { path: '/projects/:id/runs', component: () => import('./pages/Runs.vue'), props: true },
      { path: '/projects/:id/evaluations', component: () => import('./pages/Evaluations.vue'), props: true },
      { path: '/projects/:id/comparison', component: () => import('./pages/Comparison.vue'),
        props: route => ({
          id: String(route.params.id),
          initialProject: String(route.params.id),
          initialBase: typeof route.query.base_run_id === 'string' ? route.query.base_run_id : '',
          initialTarget: typeof route.query.target_run_id === 'string' ? route.query.target_run_id : '',
        }) },
      { path: '/projects/:id/deployments', component: () => import('./pages/Deployments.vue'),
        props: route => ({
          id: String(route.params.id),
          initialProject: String(route.params.id),
        }) },
      { path: '/projects/:id/diagnostics', component: () => import('./pages/Diagnostics.vue'),
        props: route => ({
          id: String(route.params.id),
          initialRun: typeof route.query.run_id === 'string' ? route.query.run_id : '',
        }) },
      // Legacy top-level paths preserved for bookmarks & backward compatibility.
      { path: '/quality-gates', component: () => import('./pages/QualityGates.vue') },
      { path: '/datasets', component: () => import('./pages/Datasets.vue') },
      { path: '/knowledge', component: () => import('./pages/Knowledge.vue') },
      { path: '/evaluations', component: () => import('./pages/Evaluations.vue') },
      { path: '/evaluations/:id', component: () => import('./pages/EvaluationDetail.vue'), props: true },
      { path: '/comparison', component: () => import('./pages/Comparison.vue'),
        props: route => ({
          initialProject: typeof route.query.project_id === 'string' ? route.query.project_id : '',
          initialBase: typeof route.query.base_run_id === 'string' ? route.query.base_run_id : '',
          initialTarget: typeof route.query.target_run_id === 'string' ? route.query.target_run_id : '',
        }) },
      { path: '/deployments', component: () => import('./pages/Deployments.vue'),
        props: route => ({ initialProject: typeof route.query.project_id === 'string' ? route.query.project_id : '' }) },
      { path: '/diagnostics', component: () => import('./pages/Diagnostics.vue') },
      { path: '/runs/:runId', component: () => import('./pages/RunDetail.vue'), props: true },
      { path: '/settings', component: () => import('./pages/Settings.vue') },
      { path: '/:pathMatch(.*)*', redirect: '/' },
    ],
  })
  router.beforeEach(async to => {
    const session = useSession(pinia)
    let signedIn = session.authenticated()
    if (to.path === '/login') return signedIn ? '/' : true
    if (!signedIn && session.token && canSilentlyRefreshDesktopSession()) {
      signedIn = await refreshDesktopSession(session)
    }
    if (!signedIn) return { path: '/login', query: { next: to.fullPath } }
    const ctx = useProjectContext(pinia)
    const routeProjectId = projectIdFromPath(to.path)
    if (routeProjectId) {
      const known = ctx.projects.find(item => item.id === routeProjectId)
      if (!known || known.status === 'ACTIVE') {
        ctx.setActive(routeProjectId)
      }
      return true
    }
    const legacySection = legacySectionRoutes[to.path]
    if (legacySection) {
      const targetProjectId = typeof to.query.project_id === 'string' && to.query.project_id
        ? to.query.project_id
        : ctx.resolvedId
      if (targetProjectId) {
        ctx.setActive(targetProjectId)
        const nextQuery = { ...to.query }
        delete nextQuery.project_id
        return { path: projectSectionPath(targetProjectId, legacySection), query: nextQuery, replace: true }
      }
    }
    return true
  })
  setUnauthorizedHandler(() => {
    const current = router.currentRoute.value
    if (current.path === '/login') return
    void router.replace({ path: '/login', query: { next: current.fullPath } })
  })
  return router
}
