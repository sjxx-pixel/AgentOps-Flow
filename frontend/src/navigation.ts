import {
  Archive, ArrowRightLeft, ChartNoAxesCombined, Database, FolderGit2, LayoutDashboard,
  ListChecks, Rocket, Settings2, ShieldCheck, Stethoscope, Workflow,
} from 'lucide-vue-next'
import { isLocalOnlyProject, projectPath, type Project } from './contracts'

export const navigation = [
  { label: 'Workspace', links: [
    { path: '/', title: 'Dashboard', icon: LayoutDashboard },
    { path: '/projects', title: 'Projects', icon: FolderGit2 },
    { path: '/archived-projects', title: 'Archived Projects', icon: Archive },
    { path: '/runs', title: 'Pipeline Runs (CI/CD)', icon: ListChecks },
    { path: '/datasets', title: 'Datasets', icon: Database },
  ] },
  { label: '', links: [
    { path: '/settings', title: 'Settings & Security', icon: Settings2 },
  ] },
]

export const projectSections = [
  { key: 'overview', suffix: '', title: 'Project Overview', icon: FolderGit2 },
  { key: 'pipeline', suffix: '/pipeline', title: 'Pipeline Designer', icon: Workflow },
  { key: 'quality-gate', suffix: '/quality-gate', title: 'Quality Gates', icon: ShieldCheck },
  { key: 'runs', suffix: '/runs', title: 'Pipeline Runs', icon: ListChecks },
  { key: 'evaluations', suffix: '/evaluations', title: 'Evaluations', icon: ChartNoAxesCombined },
  { key: 'comparison', suffix: '/comparison', title: 'Version Comparison', icon: ArrowRightLeft },
  { key: 'deployments', suffix: '/deployments', title: 'Deployments', icon: Rocket },
  { key: 'diagnostics', suffix: '/diagnostics', title: 'Diagnostics', icon: Stethoscope },
] as const

export type ProjectSectionKey = typeof projectSections[number]['key']

export function projectSectionsFor(project?: Project | null) {
  if (isLocalOnlyProject(project)) {
    return projectSections.filter(item => item.key === 'overview')
  }
  return projectSections
}

export const pages = navigation.flatMap(group => group.links)

const projectRoutePattern = /^\/projects\/([^/]+)(?:\/([^/?#]+))?$/

export function projectIdFromPath(path: string): string {
  const match = path.match(projectRoutePattern)
  if (!match) return ''
  try {
    return decodeURIComponent(match[1])
  } catch {
    return match[1]
  }
}

export function projectSectionPath(projectId: string, sectionKey: ProjectSectionKey): string {
  const section = projectSections.find(item => item.key === sectionKey) ?? projectSections[0]
  return projectPath(projectId) + section.suffix
}

export function activeProjectSection(path: string): ProjectSectionKey | null {
  const match = path.match(projectRoutePattern)
  if (match) {
    const sub = match[2] ?? ''
    if (!sub) return 'overview'
    if (sub === 'pipeline') return 'pipeline'
    if (sub === 'quality-gate') return 'quality-gate'
    if (sub === 'runs') return 'runs'
    if (sub === 'evaluations') return 'evaluations'
    if (sub === 'comparison') return 'comparison'
    if (sub === 'deployments') return 'deployments'
    if (sub === 'diagnostics') return 'diagnostics'
    return 'overview'
  }
  if (path.startsWith('/runs/')) return 'runs'
  if (path === '/evaluations' || path.startsWith('/evaluations/')) return 'evaluations'
  if (path === '/quality-gates') return 'quality-gate'
  if (path === '/comparison') return 'comparison'
  if (path === '/deployments') return 'deployments'
  if (path === '/diagnostics') return 'diagnostics'
  return null
}

export function activeSection(path: string): string {
  if (activeProjectSection(path)) return ''
  return '/' + path.split('/')[1]
}

export function pageTitleForPath(path: string): string {
  const projectKey = activeProjectSection(path)
  if (projectKey) {
    return projectSections.find(item => item.key === projectKey)?.title ?? 'Project Overview'
  }
  return pages.find(page => page.path === activeSection(path))?.title ?? 'Sign In'
}

export function matchesProject(project: Project, query: string) {
  const term = query.trim().toLowerCase()
  return [project.name, project.slug, project.repository_url].some(value => value?.toLowerCase().includes(term))
}
