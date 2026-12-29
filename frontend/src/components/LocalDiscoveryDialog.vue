<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import {
  ArchiveRestore, ArrowLeft, Ban, ChevronDown, ChevronUp, ExternalLink, Folder,
  FolderOpen, FolderPlus, FolderSearch, GitMerge, Laptop, Layers, Pin, PlusCircle, RotateCcw, Split,
} from 'lucide-vue-next'
import { ApiError, useApi } from '../api'
import { useAction } from '../async'
import {
  projectPath,
  type AuthorizedRoot,
  type BrowseDirectoryEntry,
  type BrowseDirectoryResult,
  type DevelopmentHost,
  type DirectoryConflictCheckResponse,
  type DirectoryPathStatus,
  type DiscoveredProject,
  type DiscoveredService,
  type DiscoveryCandidate,
  type DiscoveryResult,
  type HostCommand,
  type HostEnvironments,
  type InspectProjectResult,
  type LaunchProfile,
  type LocalProjectBinding,
  type Project,
  type ProjectClassification,
  type RootDiscoveryCuration,
} from '../contracts'
import { desktopGetStatus, isDesktopRuntime, type DesktopStatus } from '../desktop'
import { pickAndAuthorizeDesktopFolder } from '../desktopAuthorizedRoot'
import { t } from '../i18n'
import { useProjectContext } from '../projectContext'
import Failure from './Failure.vue'
import Status from './Status.vue'

interface SelectableProjectService {
  key: string
  service: DiscoveredService
  selected: boolean
}

interface EditableProjectCard {
  key: string
  project: DiscoveredProject
  commandId?: string
  selected: boolean
  confirmZeroServices: boolean
  mode: 'new' | 'existing'
  project_id: string
  name: string
  slug: string
  services: SelectableProjectService[]
  mergedSources?: EditableProjectCard[]
}

const MODE_STORAGE_KEY = 'aof.discoveryMode'

function readSavedMode(): 'browse' | 'batch' {
  try {
    const saved = localStorage.getItem(MODE_STORAGE_KEY)
    if (saved === 'batch' || saved === 'browse') return saved
  } catch {
    // ignore storage errors
  }
  return 'browse'
}

function saveMode(mode: 'browse' | 'batch') {
  try {
    localStorage.setItem(MODE_STORAGE_KEY, mode)
  } catch {
    // ignore storage errors
  }
}

const props = defineProps<{ modelValue: boolean; existingProjects: Project[] }>()
const emit = defineEmits<{ (event: 'update:modelValue', value: boolean): void; (event: 'registered', projectId: string): void }>()

const api = useApi()
const router = useRouter()
const projectContext = useProjectContext()
const initLoad = useAction(), scanning = useAction(), registering = useAction(), curating = useAction(), restoring = useAction(), addingRoot = useAction()
const inDesktop = isDesktopRuntime()
const desktopStatus = ref<DesktopStatus | null>(null)
const rootsLoading = ref(false)
let rootsSeq = 0

const hosts = ref<DevelopmentHost[]>([])
const roots = ref<AuthorizedRoot[]>([])
const selectedHostId = ref('')
const selectedRootId = ref('')
const dialogTab = ref<'browse' | 'batch'>(readSavedMode())
const scanDepth = ref(5)
const batchScopePath = ref('.')
const showScanAdvanced = ref(false)
const filterTab = ref<'recommended' | 'all' | 'other'>('recommended')

const isLegacyResult = ref(false)
const scanTruncated = ref(false)
const hostEnvs = ref<HostEnvironments>()
const pathStatuses = ref<Record<string, DirectoryPathStatus>>({})

// Strictly isolated state for Targeted Browse vs Batch Scan
const browseState = ref<BrowseDirectoryResult>()
const browsePath = ref('.')
const browseCard = ref<EditableProjectCard | null>(null)
const browseScanScope = ref<string | null>(null)
const browseScanCards = ref<EditableProjectCard[]>([])
const browseScanTruncated = ref(false)
const batchCards = ref<EditableProjectCard[]>([])
const batchCommandId = ref('')
const mergeTargetByCard = reactive<Record<string, string>>({})
const expandedAdvanced = reactive<Record<string, boolean>>({})

const onlineHosts = computed(() => hosts.value.filter(h => h.status === 'ONLINE'))
const activeRoots = computed(() => roots.value.filter(r => !r.revoked_at))
const currentRoot = computed(() => roots.value.find(r => r.id === selectedRootId.value))
const selectedHost = computed(() => hosts.value.find(h => h.id === selectedHostId.value))
const isBuiltInDesktopSelected = computed(() =>
  Boolean(
    inDesktop
    && selectedHost.value
    && selectedHost.value.status === 'ONLINE'
    && desktopStatus.value?.host_id
    && selectedHost.value.id === desktopStatus.value.host_id,
  ),
)
const activeExistingProjects = computed(() => props.existingProjects.filter(p => p.status === 'ACTIVE'))
const excludedPaths = computed(() => currentRoot.value?.discovery_curation_json?.excluded_paths ?? [])
const pinnedRoots = computed(() => currentRoot.value?.discovery_curation_json?.pinned_roots ?? [])
const mergedGroups = computed(() => currentRoot.value?.discovery_curation_json?.merged_groups ?? {})

const recommendedCount = computed(() => batchCards.value.filter(c => c.project.recommended_selected).length)
const otherCount = computed(() => batchCards.value.filter(c => !c.project.recommended_selected).length)
const visibleBatchCards = computed(() => {
  if (filterTab.value === 'recommended') {
    const rec = batchCards.value.filter(c => c.project.recommended_selected)
    return rec.length ? rec : batchCards.value
  }
  if (filterTab.value === 'other') {
    return batchCards.value.filter(c => !c.project.recommended_selected)
  }
  return batchCards.value
})

function statusFor(path: string): DirectoryPathStatus | undefined {
  return pathStatuses.value[path]
}

function primaryConflict(path: string) {
  const st = statusFor(path)
  if (!st?.conflicts?.length) return undefined
  if (st.status === 'BOUND_ACTIVE' || st.status === 'BOUND_ARCHIVED') {
    return st.conflicts.find((c) => c.relation === 'EXACT') ?? st.conflicts[0]
  }
  if (st.status === 'INSIDE_BOUND_PARENT') {
    return st.conflicts.find((c) => c.relation === 'INSIDE_BOUND_PARENT') ?? st.conflicts[0]
  }
  return st.conflicts.find((c) => c.relation === 'CONTAINS_BOUND_CHILD') ?? st.conflicts[0]
}

function isConflictedPath(path: string): boolean {
  const st = statusFor(path)
  return !!st && st.status !== 'UNBOUND'
}

function isContainerEntry(entry?: { directory_role?: string; classification?: string } | null): boolean {
  return entry?.directory_role === 'CONTAINER' || entry?.classification === 'CONTAINER'
}

function isCardBlocked(card: EditableProjectCard): boolean {
  if (isConflictedPath(card.project.relative_path)) return true
  if (isContainerEntry(card.project)) return true
  return false
}

const activeSelectedCards = computed<EditableProjectCard[]>(() => {
  if (dialogTab.value === 'browse') {
    return browseCard.value && browseCard.value.selected && !isCardBlocked(browseCard.value)
      ? [browseCard.value]
      : []
  }
  return batchCards.value.filter(c => c.selected && !isCardBlocked(c))
})

const selectedServiceCount = computed(() =>
  activeSelectedCards.value.reduce((acc, card) => acc + card.services.filter(s => s.selected).length, 0),
)

const canRegister = computed(() => {
  if (!activeSelectedCards.value.length) return false
  return activeSelectedCards.value.every(c => {
    const identityValid = c.mode === 'existing' ? !!c.project_id : (!!c.name.trim() && !!c.slug.trim())
    const zeroServiceOk = c.services.some(s => s.selected) || c.confirmZeroServices
    return identityValid && zeroServiceOk
  })
})

const breadcrumbs = computed(() => {
  if (browsePath.value === '.' || !browsePath.value) return []
  const parts = browsePath.value.split('/')
  return parts.map((label, idx) => ({ label, path: parts.slice(0, idx + 1).join('/') }))
})

function toSlug(raw: string): string {
  const ascii = raw.toLowerCase().replace(/[^a-z0-9_-]+/g, '-').replace(/^-+|-+$/g, '')
  if (ascii && /^[a-z0-9]/.test(ascii)) return ascii.slice(0, 60)
  let hash = 0
  for (let i = 0; i < raw.length; i++) hash = ((hash << 5) - hash + raw.charCodeAt(i)) >>> 0
  return `local-proj-${hash.toString(36).slice(0, 6)}`
}

function uniqueSlug(base: string, taken: Set<string>): string {
  let slug = toSlug(base)
  let idx = 2
  while (taken.has(slug)) {
    slug = `${toSlug(base).slice(0, 54)}-${idx}`
    idx += 1
  }
  taken.add(slug)
  return slug
}

function classificationTagType(kind?: ProjectClassification): 'success' | 'warning' | 'info' | 'danger' {
  if (kind === 'APP_PROJECT') return 'success'
  if (kind === 'UNCERTAIN' || kind === 'CONTAINER') return 'warning'
  return 'info'
}

function serviceSummary(svc: DiscoveredService): string {
  const lp = svc.launch_profile_json
  if (!lp) return ''
  if (lp.kind === 'package_script') {
    return `${lp.executable} run ${lp.script_name ?? 'dev'} (${lp.script_command ?? ''})`
  }
  return `${lp.executable} ${(lp.args ?? []).join(' ')}`
}

function makeCard(
  proj: DiscoveredProject,
  takenSlugs: Set<string>,
  options: { commandId?: string; forceSelected?: boolean } = {},
): EditableProjectCard {
  const baseName = proj.suggested_name || proj.relative_path.split('/').pop() || 'local-project'
  const services = (proj.services ?? []).map((svc, idx) => ({
    key: `${proj.relative_path}::${svc.name}::${svc.relative_root}::${idx}`,
    service: svc,
    selected: true,
  }))
  const defaultSelected =
    options.forceSelected !== undefined
      ? options.forceSelected
      : Boolean(proj.recommended_selected && services.length > 0 && !isContainerEntry(proj) && !isConflictedPath(proj.relative_path))
  return {
    key: proj.relative_path,
    project: proj,
    commandId: options.commandId,
    selected: defaultSelected,
    confirmZeroServices: false,
    mode: 'new',
    project_id: '',
    name: baseName,
    slug: uniqueSlug(baseName, takenSlugs),
    services,
  }
}

function commonPrefix(paths: string[]): string {
  if (!paths.length) return '.'
  const split = paths.map(p => (p === '.' ? [] : p.split('/')))
  const minLen = Math.min(...split.map(s => s.length))
  const shared: string[] = []
  for (let i = 0; i < minLen; i++) {
    const part = split[0][i]
    if (split.every(s => s[i] === part)) shared.push(part)
    else break
  }
  if (!shared.length && paths.length === 1) return paths[0]
  return shared.length ? shared.join('/') : '.'
}

function relativeChild(parent: string, child: string, serviceSub: string): string {
  const joined = child === '.' ? serviceSub : serviceSub === '.' ? child : `${child}/${serviceSub}`
  if (parent === '.') return joined || '.'
  if (joined === parent) return '.'
  if (joined.startsWith(parent + '/')) return joined.slice(parent.length + 1) || '.'
  return joined || '.'
}

async function refreshConflicts(paths: string[], commandId?: string) {
  if (!selectedRootId.value || !paths.length) return
  const uniquePaths = [...new Set(paths)]
  try {
    const res = await api.json<DirectoryConflictCheckResponse>(
      `/local-workspace/roots/${encodeURIComponent(selectedRootId.value)}/check-conflicts`,
      {
        method: 'POST',
        body: {
          relative_paths: uniquePaths,
          ...(commandId ? { discovery_command_id: commandId } : {}),
        },
      },
    )
    pathStatuses.value = { ...pathStatuses.value, ...res.statuses }
  } catch {
    // Non-blocking fallback: backend bind/bind_batch still enforces all invariants.
  }
}

async function loadHosts() {
  return initLoad.run(async () => {
    if (inDesktop) {
      desktopStatus.value = await desktopGetStatus()
    }
    hosts.value = await api.json<DevelopmentHost[]>('/local-workspace/hosts')
    const first = hosts.value.find(h => h.status === 'ONLINE') ?? hosts.value[0]
    const nextId = first?.id ?? ''
    selectedHostId.value = nextId
    await reloadRoots(nextId)
  })
}

async function reloadRoots(hostId: string, preferredRootId?: string) {
  const seq = ++rootsSeq
  if (!hostId) {
    roots.value = []
    selectedRootId.value = ''
    rootsLoading.value = false
    return
  }
  rootsLoading.value = true
  try {
    const nextRoots = await api.json<AuthorizedRoot[]>(`/local-workspace/hosts/${encodeURIComponent(hostId)}/roots`)
    if (seq !== rootsSeq) return
    roots.value = nextRoots
    const prevSelected = selectedRootId.value
    if (preferredRootId && roots.value.some(r => r.id === preferredRootId && !r.revoked_at)) {
      selectedRootId.value = preferredRootId
    } else if (!roots.value.some(r => r.id === selectedRootId.value && !r.revoked_at)) {
      const firstRoot = roots.value.find(r => !r.revoked_at)
      selectedRootId.value = firstRoot?.id ?? ''
    }
    if (props.modelValue && dialogTab.value === 'browse' && selectedRootId.value && selectedRootId.value === prevSelected && !browseState.value) {
      void browseFolder('.')
    }
  } catch {
    if (seq !== rootsSeq) return
    roots.value = []
    selectedRootId.value = ''
  } finally {
    if (seq === rootsSeq) rootsLoading.value = false
  }
}

function addDesktopFolder() {
  if (!selectedHostId.value || !isBuiltInDesktopSelected.value) return
  return addingRoot.run(async () => {
    const added = await pickAndAuthorizeDesktopFolder({
      api,
      hostId: selectedHostId.value,
      existingRoots: roots.value,
      isBuiltInDesktop: true,
    })
    if (!added) return
    await reloadRoots(selectedHostId.value, added.root.id)
  })
}

watch(() => props.modelValue, open => {
  if (open) {
    dialogTab.value = readSavedMode()
    filterTab.value = 'recommended'
    batchCards.value = []
    batchCommandId.value = ''
    batchScopePath.value = '.'
    browseCard.value = null
    browseScanScope.value = null
    browseScanCards.value = []
    browseScanTruncated.value = false
    browseState.value = undefined
    browsePath.value = '.'
    pathStatuses.value = {}
    scanTruncated.value = false
    isLegacyResult.value = false
    showScanAdvanced.value = false
    scanning.error.value = undefined
    registering.error.value = undefined
    curating.error.value = undefined
    restoring.error.value = undefined
    addingRoot.error.value = undefined
    for (const k of Object.keys(expandedAdvanced)) delete expandedAdvanced[k]
    void loadHosts()
  }
}, { immediate: true })

watch(selectedHostId, hostId => {
  if (!initLoad.busy.value) {
    void reloadRoots(hostId)
  }
})
watch(selectedRootId, rootId => {
  browseState.value = undefined
  browseCard.value = null
  browseScanScope.value = null
  browseScanCards.value = []
  browseScanTruncated.value = false
  browsePath.value = '.'
  batchScopePath.value = '.'
  batchCards.value = []
  batchCommandId.value = ''
  pathStatuses.value = {}
  if (props.modelValue && dialogTab.value === 'browse' && rootId) {
    void browseFolder('.')
  }
})

function sleep(ms: number) {
  return new Promise(resolve => window.setTimeout(resolve, ms))
}

async function dispatchDiscover(body: Record<string, unknown>) {
  if (!selectedRootId.value) throw new ApiError(422, 'MISSING_ROOT', 'Select an authorized directory')
  const cmd = await api.json<HostCommand>(
    `/local-workspace/roots/${encodeURIComponent(selectedRootId.value)}/discover`,
    { method: 'POST', body },
  )
  let current = cmd
  const deadline = Date.now() + 25_000
  while (['PENDING', 'CLAIMED'].includes(current.status) && Date.now() < deadline) {
    await sleep(400)
    current = await api.json<HostCommand>(`/local-workspace/commands/${encodeURIComponent(cmd.id)}`)
  }
  if (current.status !== 'SUCCEEDED' || !current.result_json) {
    throw new ApiError(409, current.error_code ?? 'DISCOVERY_FAILED', current.error_code ?? 'Discovery did not succeed')
  }
  return { commandId: current.id, result: current.result_json }
}

function hydrateFromLegacyCandidates(result: DiscoveryResult, commandId: string) {
  const cands = result.candidates ?? []
  const paths = cands.filter(c => c.services?.length).map(c => c.relative_path)
  const base = commonPrefix(paths)
  const leaf = base === '.' ? 'local-project' : base.split('/').pop() ?? 'local-project'
  const services: DiscoveredService[] = []
  for (const cand of cands) {
    for (const svc of cand.services ?? []) {
      services.push({
        ...svc,
        relative_root: relativeChild(base, cand.relative_path, svc.relative_root || '.'),
      })
    }
  }
  if (!services.length) {
    batchCards.value = []
    return
  }
  const taken = new Set(props.existingProjects.map(p => p.slug))
  const synthetic: DiscoveredProject = {
    relative_path: base,
    suggested_name: leaf,
    discovery_digest: result.discovery_digest,
    directory_role: 'PROJECT_ROOT',
    classification: 'APP_PROJECT',
    signals: [],
    recommended_selected: true,
    has_git: false,
    has_compose: false,
    has_env_file: false,
    has_env_example: false,
    languages: [...new Set(cands.flatMap((c: DiscoveryCandidate) => c.languages ?? []))],
    frameworks: [...new Set(cands.flatMap((c: DiscoveryCandidate) => c.frameworks ?? []))],
    package_managers: [],
    python_envs_detected: [],
    external_dependencies: [],
    service_relations: [],
    services,
    evidence_paths: cands.flatMap(c => c.evidence_paths ?? []),
  }
  batchCards.value = [makeCard(synthetic, taken, { commandId, forceSelected: true })]
}

function scanDirectory(scopePath?: string) {
  if (scopePath !== undefined) batchScopePath.value = scopePath
  return scanning.run(async () => {
    batchCards.value = []
    batchCommandId.value = ''
    scanTruncated.value = false
    const { commandId, result } = await dispatchDiscover({
      mode: 'projects',
      max_depth: scanDepth.value,
      relative_path: batchScopePath.value || '.',
    })
    const raw = result as DiscoveryResult
    batchCommandId.value = commandId
    scanTruncated.value = !!raw.truncated
    hostEnvs.value = raw.host_environments
    if (Array.isArray(raw.projects)) {
      isLegacyResult.value = false
      await refreshConflicts(raw.projects.map(p => p.relative_path), commandId)
      const taken = new Set(props.existingProjects.map(p => p.slug))
      batchCards.value = raw.projects.map(p => makeCard(p, taken, { commandId }))
      filterTab.value = recommendedCount.value > 0 ? 'recommended' : 'all'
    } else {
      isLegacyResult.value = true
      hydrateFromLegacyCandidates(raw, commandId)
      filterTab.value = 'all'
    }
  })
}

function scanScopedFromBrowse(path: string) {
  const target = path || '.'
  browseCard.value = null
  browseScanScope.value = target
  browseScanCards.value = []
  browseScanTruncated.value = false
  return scanning.run(async () => {
    const { commandId, result } = await dispatchDiscover({
      mode: 'projects',
      max_depth: scanDepth.value,
      relative_path: target,
    })
    const raw = result as DiscoveryResult
    browseScanTruncated.value = !!raw.truncated
    hostEnvs.value = raw.host_environments
    if (Array.isArray(raw.projects)) {
      await refreshConflicts(raw.projects.map(p => p.relative_path), commandId)
      const taken = new Set(props.existingProjects.map(p => p.slug))
      browseScanCards.value = raw.projects.map(p => makeCard(p, taken, { commandId }))
    } else {
      browseScanCards.value = []
    }
  })
}

function clearBrowseScan() {
  browseScanScope.value = null
  browseScanCards.value = []
  browseScanTruncated.value = false
}

function selectBrowseScanCard(card: EditableProjectCard) {
  if (!isCardBlocked(card) && card.services.length > 0) {
    card.selected = true
  }
  browseCard.value = card
}

function browseFolder(path: string) {
  return scanning.run(async () => {
    browseCard.value = null
    clearBrowseScan()
    const { commandId, result } = await dispatchDiscover({
      mode: 'browse',
      relative_path: path,
    })
    const raw = result as unknown as BrowseDirectoryResult
    browsePath.value = raw.relative_path || path
    browseState.value = raw
    hostEnvs.value = raw.host_environments
    const checkPaths = [browsePath.value, ...(raw.entries ?? []).map(e => e.relative_path)]
    await refreshConflicts(checkPaths, commandId)
  })
}

function inspectAndSelectFolder(path: string, options: { pinAsProject?: boolean } = {}) {
  return scanning.run(async () => {
    if (options.pinAsProject && currentRoot.value && !pinnedRoots.value.includes(path)) {
      await saveCuration({
        excluded_paths: excludedPaths.value.filter(p => p !== path),
        pinned_roots: [...new Set([...pinnedRoots.value, path])],
        merged_groups: mergedGroups.value,
      })
      if (curating.error.value) return
    }
    const { commandId, result } = await dispatchDiscover({
      mode: 'inspect',
      relative_path: path,
    })
    const raw = result as unknown as InspectProjectResult
    hostEnvs.value = raw.host_environments
    await refreshConflicts([raw.project.relative_path], commandId)
    const taken = new Set(props.existingProjects.map(p => p.slug))
    const project = options.pinAsProject && isContainerEntry(raw.project) && !isConflictedPath(raw.project.relative_path)
      ? {
          ...raw.project,
          classification: 'APP_PROJECT' as const,
          directory_role: 'PROJECT_ROOT' as const,
          recommended_selected: true,
        }
      : raw.project
    // Preserve hostd's authoritative classification while auto-selecting an explicitly picked non-blocked project.
    browseCard.value = makeCard(project, taken, {
      commandId,
      forceSelected:
        !isContainerEntry(project)
        && !isConflictedPath(project.relative_path)
        && (project.services?.length ?? 0) > 0,
    })
  })
}

function openExistingProject(projectId: string) {
  emit('update:modelValue', false)
  void router.push(projectPath(projectId))
}

async function restoreArchivedProject(projectId: string) {
  await restoring.run(async () => {
    const current = await api.json<Project>(projectPath(projectId))
    const restored = await api.json<Project>(projectPath(projectId), {
      method: 'PATCH',
      body: { version_no: current.version_no, status: 'ACTIVE' },
    })
    projectContext.rememberProject(restored)
    emit('update:modelValue', false)
    emit('registered', restored.id)
    void router.push(projectPath(restored.id))
  })
}

async function saveCuration(next: RootDiscoveryCuration) {
  if (!currentRoot.value) return
  await curating.run(async () => {
    const updated = await api.json<AuthorizedRoot>(
      `/local-workspace/roots/${encodeURIComponent(currentRoot.value!.id)}/curation`,
      {
        method: 'PUT',
        body: {
          version_no: currentRoot.value!.version_no,
          excluded_paths: next.excluded_paths,
          pinned_roots: next.pinned_roots,
          merged_groups: next.merged_groups,
        },
      },
    )
    const idx = roots.value.findIndex(r => r.id === updated.id)
    if (idx >= 0) roots.value[idx] = updated
  })
}

async function excludePath(path: string) {
  if (!path || path === '.') return
  const nextExcluded = [...new Set([...excludedPaths.value, path])]
  await saveCuration({
    excluded_paths: nextExcluded,
    pinned_roots: pinnedRoots.value.filter(p => p !== path),
    merged_groups: mergedGroups.value,
  })
  batchCards.value = batchCards.value.filter(
    c => c.project.relative_path !== path && !c.project.relative_path.startsWith(path + '/'),
  )
  browseScanCards.value = browseScanCards.value.filter(
    c => c.project.relative_path !== path && !c.project.relative_path.startsWith(path + '/'),
  )
  if (browseCard.value && (browseCard.value.project.relative_path === path || browseCard.value.project.relative_path.startsWith(path + '/'))) {
    browseCard.value = null
  }
  if (browseState.value) {
    browseState.value = {
      ...browseState.value,
      entries: browseState.value.entries.map(e =>
        e.relative_path === path ? { ...e, is_excluded: true } : e,
      ),
    }
  }
}

async function restoreExcludedPath(path: string) {
  await saveCuration({
    excluded_paths: excludedPaths.value.filter(p => p !== path),
    pinned_roots: pinnedRoots.value,
    merged_groups: mergedGroups.value,
  })
  if (browseState.value) {
    browseState.value = {
      ...browseState.value,
      entries: browseState.value.entries.map(e =>
        e.relative_path === path ? { ...e, is_excluded: false } : e,
      ),
    }
  }
}

async function pinProjectRoot(card: EditableProjectCard) {
  const path = card.project.relative_path
  const nextPinned = [...new Set([...pinnedRoots.value, path])]
  await saveCuration({
    excluded_paths: excludedPaths.value.filter(p => p !== path),
    pinned_roots: nextPinned,
    merged_groups: mergedGroups.value,
  })
  if (curating.error.value) return
  await scanning.run(async () => {
    const { commandId, result } = await dispatchDiscover({
      mode: 'inspect',
      relative_path: path,
    })
    const raw = result as unknown as InspectProjectResult
    if (raw.host_environments) hostEnvs.value = raw.host_environments
    await refreshConflicts([raw.project.relative_path], commandId)
    card.commandId = commandId
    card.project = {
      ...raw.project,
      classification: 'APP_PROJECT',
      directory_role: 'PROJECT_ROOT',
      recommended_selected: true,
    }
    card.services = (raw.project.services ?? []).map((svc, idx) => ({
      key: `${raw.project.relative_path}::${svc.name}::${svc.relative_root}::${idx}`,
      service: svc,
      selected: true,
    }))
    card.selected = !isConflictedPath(raw.project.relative_path)
      && (card.services.length > 0 || card.confirmZeroServices)
  })
}

async function mergeCardInto(sourceKey: string) {
  const targetKey = mergeTargetByCard[sourceKey]
  if (!targetKey || targetKey === sourceKey) return
  const srcIdx = batchCards.value.findIndex(c => c.key === sourceKey)
  const dst = batchCards.value.find(c => c.key === targetKey)
  if (srcIdx < 0 || !dst) return
  const src = batchCards.value[srcIdx]
  const snapshotDst: EditableProjectCard = {
    ...dst,
    project: { ...dst.project, services: [...dst.project.services] },
    services: dst.services.map(s => ({ ...s, service: { ...s.service } })),
    mergedSources: undefined,
  }
  const snapshotSrc: EditableProjectCard = {
    ...src,
    project: { ...src.project, services: [...src.project.services] },
    services: src.services.map(s => ({ ...s, service: { ...s.service } })),
    mergedSources: undefined,
  }
  const prevSources = dst.mergedSources ? [...dst.mergedSources] : [snapshotDst]
  const common = commonPrefix([dst.project.relative_path, src.project.relative_path])
  const rebase = (card: EditableProjectCard) =>
    card.services.map(s => ({
      ...s,
      service: {
        ...s.service,
        relative_root: relativeChild(common, card.project.relative_path, s.service.relative_root || '.'),
      },
    }))
  dst.services = [...rebase(dst), ...rebase(src)]
  dst.project.relative_path = common
  dst.project.classification = 'APP_PROJECT'
  dst.project.directory_role = 'PROJECT_ROOT'
  dst.project.languages = [...new Set([...dst.project.languages, ...src.project.languages])]
  dst.project.frameworks = [...new Set([...dst.project.frameworks, ...src.project.frameworks])]
  dst.project.package_managers = [...new Set([...dst.project.package_managers, ...src.project.package_managers])]
  dst.selected = !isConflictedPath(common)
  dst.mergedSources = [...prevSources, ...(src.mergedSources ?? [snapshotSrc])]
  batchCards.value.splice(srcIdx, 1)
  delete mergeTargetByCard[sourceKey]

  if (currentRoot.value && !pinnedRoots.value.includes(common)) {
    await saveCuration({
      excluded_paths: excludedPaths.value.filter(p => p !== common),
      pinned_roots: [...new Set([...pinnedRoots.value, common])],
      merged_groups: mergedGroups.value,
    })
  }
  await scanning.run(async () => {
    const { commandId, result } = await dispatchDiscover({
      mode: 'inspect',
      relative_path: common,
    })
    const raw = result as unknown as InspectProjectResult
    if (raw.host_environments) hostEnvs.value = raw.host_environments
    dst.commandId = commandId
    if (raw.project?.discovery_digest) {
      dst.project.discovery_digest = raw.project.discovery_digest
    }
    if (!dst.services.length && raw.project?.services?.length) {
      dst.services = raw.project.services.map((svc, idx) => ({
        key: `${common}::${svc.name}::${svc.relative_root}::${idx}`,
        service: svc,
        selected: true,
      }))
    }
    await refreshConflicts([common], commandId)
    dst.selected = !isConflictedPath(common)
  })
}

function splitMergedCard(cardKey: string) {
  const idx = batchCards.value.findIndex(c => c.key === cardKey)
  if (idx < 0) return
  const sources = batchCards.value[idx].mergedSources
  if (!sources?.length) return
  batchCards.value.splice(idx, 1, ...sources)
}

function hasFixedScriptPort(lp?: LaunchProfile): boolean {
  if (!lp || lp.kind !== 'package_script') return false
  const cmd = (lp.script_command ?? '').trim()
  if (!cmd || /[&|;<>`]/.test(cmd)) return false
  const tokens = cmd.split(/\s+/)
  return tokens.some((tok, idx) => {
    if ((tok === '--port' || tok === '-p') && idx + 1 < tokens.length) {
      return /^\d+$/.test(tokens[idx + 1].replace(/^['"]|['"]$/g, ''))
    }
    if (tok.startsWith('--port=')) {
      return /^\d+$/.test(tok.slice('--port='.length).replace(/^['"]|['"]$/g, ''))
    }
    if (tok.startsWith('-p=')) {
      return /^\d+$/.test(tok.slice('-p='.length).replace(/^['"]|['"]$/g, ''))
    }
    return false
  })
}

function buildServicePayload(svc: DiscoveredService, usedPorts: Set<number>, usedNames: Set<string>) {
  const lp = svc.launch_profile_json ?? {
    executable: 'python',
    args: ['main.py'],
    port: 8100,
    shell: false as const,
  }
  const fixedPort = hasFixedScriptPort(lp)
  let port = lp.port || 8100
  if (!fixedPort) {
    while (usedPorts.has(port)) port += 1
  }
  usedPorts.add(port)
  let name = svc.name
  let idx = 2
  while (usedNames.has(name)) {
    name = `${svc.name}-${idx}`
    idx += 1
  }
  usedNames.add(name)
  const commonExtras = {
    ...(lp.bind_address ? { bind_address: lp.bind_address } : {}),
    ...(lp.extra_args?.length ? { extra_args: [...lp.extra_args] } : {}),
    ...(lp.env_vars && Object.keys(lp.env_vars).length ? { env_vars: { ...lp.env_vars } } : {}),
  }
  const launchProfile = lp.kind === 'package_script'
    ? {
        kind: 'package_script' as const,
        executable: lp.executable,
        script_name: lp.script_name ?? 'dev',
        script_command: lp.script_command ?? '',
        script_sha256: lp.script_sha256 ?? '',
        port,
        shell: false as const,
        ...commonExtras,
      }
    : {
        executable: lp.executable,
        args: lp.args ?? ['main.py'],
        port,
        shell: false as const,
        ...(lp.python_env ? { python_env: lp.python_env } : {}),
        ...(lp.reload !== undefined ? { reload: lp.reload } : {}),
        ...commonExtras,
      }
  return {
    name,
    service_kind: svc.service_kind,
    relative_root: svc.relative_root || '.',
    launch_profile_json: launchProfile,
    health_probe_json: svc.health_probe_json ?? { kind: 'TCP' as const, interval_seconds: 5, timeout_seconds: 2 },
  }
}

function registerProjects() {
  return registering.run(async () => {
    const cards = activeSelectedCards.value
    if (!selectedHostId.value || !selectedRootId.value || !cards.length) return
    const globalUsedPorts = new Set<number>()
    // Reserve fixed package_script ports upfront so bumpable services never collide with them.
    for (const card of cards) {
      for (const s of card.services) {
        if (s.selected && hasFixedScriptPort(s.service.launch_profile_json)) {
          const p = s.service.launch_profile_json?.port
          if (typeof p === 'number' && p >= 1 && p <= 65535) globalUsedPorts.add(p)
        }
      }
    }

    if (dialogTab.value === 'batch' && isLegacyResult.value && cards.length === 1) {
      const card = cards[0]
      const bindingBody: Record<string, unknown> = {
        host_id: selectedHostId.value,
        authorized_root_id: selectedRootId.value,
        relative_path: card.project.relative_path,
        discovery_digest: card.project.discovery_digest,
        ...(card.commandId ? { discovery_command_id: card.commandId } : {}),
        local_stack_evidence_json: {
          languages: card.project.languages,
          frameworks: card.project.frameworks,
          package_managers: card.project.package_managers,
          external_dependencies: card.project.external_dependencies,
        },
      }
      if (card.mode === 'existing') bindingBody.project_id = card.project_id
      else {
        bindingBody.name = card.name.trim()
        bindingBody.slug = card.slug.trim()
      }
      const binding = await api.json<LocalProjectBinding>('/local-workspace/bindings', {
        method: 'POST',
        body: bindingBody,
      })
      const usedNames = new Set<string>()
      for (const s of card.services.filter(x => x.selected)) {
        await api.json(`/local-workspace/bindings/${encodeURIComponent(binding.id)}/services`, {
          method: 'POST',
          body: buildServicePayload(s.service, globalUsedPorts, usedNames),
        })
      }
      emit('update:modelValue', false)
      emit('registered', binding.project_id)
      void router.push(projectPath(binding.project_id))
      return
    }

    const items = cards.map(card => {
      const usedNames = new Set<string>()
      const services = card.services
        .filter(s => s.selected)
        .map(s => buildServicePayload(s.service, globalUsedPorts, usedNames))
      const entry: Record<string, unknown> = {
        relative_path: card.project.relative_path,
        discovery_digest: card.project.discovery_digest,
        ...(card.commandId ? { discovery_command_id: card.commandId } : {}),
        local_stack_evidence_json: {
          languages: card.project.languages,
          frameworks: card.project.frameworks,
          package_managers: card.project.package_managers,
          external_dependencies: card.project.external_dependencies,
          has_env_file: card.project.has_env_file,
          host_environments: hostEnvs.value ?? null,
        },
        services,
      }
      if (card.mode === 'existing') entry.project_id = card.project_id
      else {
        entry.name = card.name.trim()
        entry.slug = card.slug.trim()
      }
      return entry
    })

    const batchCmd = dialogTab.value === 'batch' ? batchCommandId.value : cards[0]?.commandId
    const res = await api.json<{ registered: { project_id: string }[] }>('/local-workspace/bindings/batch', {
      method: 'POST',
      body: {
        host_id: selectedHostId.value,
        authorized_root_id: selectedRootId.value,
        ...(batchCmd ? { discovery_command_id: batchCmd } : {}),
        items,
      },
    })
    emit('update:modelValue', false)
    const firstId = res.registered[0]?.project_id ?? ''
    emit('registered', firstId)
    if (res.registered.length === 1 && firstId) {
      void router.push(projectPath(firstId))
    }
  })
}

function goSettings() {
  emit('update:modelValue', false)
  void router.push({ path: '/settings', query: { section: 'local-hosts' } })
}

function switchTab(next: 'browse' | 'batch') {
  dialogTab.value = next
  saveMode(next)
  if (next === 'browse' && selectedRootId.value && !browseState.value && !browseCard.value) {
    void browseFolder('.')
  }
}

function toggleAdvanced(key: string) {
  expandedAdvanced[key] = !expandedAdvanced[key]
}

function entryCanInspect(entry: BrowseDirectoryEntry): boolean {
  const st = statusFor(entry.relative_path)
  if (st && st.status !== 'UNBOUND') return false
  if (isContainerEntry(entry)) return false
  return true
}
</script>

<template>
  <el-dialog
    :model-value="modelValue"
    :title="t('Discover Local Projects')"
    width="860px"
    :close-on-click-modal="false"
    @close="emit('update:modelValue', false)"
  >
    <Failure :error="initLoad.error.value || addingRoot.error.value || scanning.error.value || registering.error.value || curating.error.value || restoring.error.value" />

    <div v-if="!onlineHosts.length && !initLoad.busy.value" class="empty-host">
      <Laptop :size="24" />
      <p>{{ t('No local hosts paired yet') }}</p>
      <el-button type="primary" plain @click="goSettings">{{ t('Go to Local Hosts Settings') }}</el-button>
    </div>

    <div v-else class="form-stack">
      <div class="host-root-bar">
        <label>{{ t('Select Host') }}
          <el-select v-model="selectedHostId" :disabled="scanning.busy.value || addingRoot.busy.value">
            <el-option v-for="h in hosts" :key="h.id" :value="h.id" :label="`${h.name} (${t(h.status)})`" :disabled="h.status !== 'ONLINE'" />
          </el-select>
        </label>
        <label>{{ t('Select Authorized Directory') }}
          <div class="root-select-row">
            <el-select v-model="selectedRootId" :disabled="!activeRoots.length || scanning.busy.value || addingRoot.busy.value">
              <el-option v-for="r in activeRoots" :key="r.id" :value="r.id" :label="r.display_label" />
            </el-select>
            <el-button
              v-if="isBuiltInDesktopSelected"
              type="primary"
              plain
              data-testid="discovery-add-folder-btn"
              :loading="addingRoot.busy.value"
              :disabled="scanning.busy.value"
              @click="addDesktopFolder"
            >
              <FolderPlus v-if="!addingRoot.busy.value" :size="15" />{{ t('Add Folder') }}
            </el-button>
          </div>
        </label>
      </div>

      <div v-if="!activeRoots.length && !initLoad.busy.value && !rootsLoading" class="empty-roots" data-testid="empty-roots-guidance">
        <FolderPlus :size="26" class="empty-roots-ico" />
        <template v-if="isBuiltInDesktopSelected">
          <strong>{{ t('No authorized directories yet') }}</strong>
          <p class="meta">{{ t('Choose a trusted local folder to let the built-in Desktop host browse or scan your projects.') }}</p>
          <div class="toolbar">
            <el-button
              type="primary"
              data-testid="empty-add-folder-btn"
              :loading="addingRoot.busy.value"
              @click="addDesktopFolder"
            >
              <FolderOpen v-if="!addingRoot.busy.value" :size="15" />{{ t('Choose Authorized Folder...') }}
            </el-button>
            <el-button plain @click="goSettings">{{ t('Go to Local Hosts Settings') }}</el-button>
          </div>
        </template>
        <template v-else>
          <strong>{{ t('No authorized directories yet') }}</strong>
          <p class="meta">{{ t('Add an authorized directory for this host in Settings -> Local Hosts before browsing or scanning projects.') }}</p>
          <el-button type="primary" plain data-testid="empty-go-settings-btn" @click="goSettings">
            {{ t('Go to Local Hosts Settings') }}
          </el-button>
        </template>
      </div>

      <template v-else-if="activeRoots.length">
      <!-- Segmented mode tabs -->
      <div class="segmented-tabs" role="tablist" :aria-label="t('Discover Local Projects')">
        <button
          type="button"
          role="tab"
          data-testid="tab-browse"
          class="seg-tab"
          :class="{ active: dialogTab === 'browse' }"
          :aria-selected="dialogTab === 'browse'"
          :disabled="!selectedRootId"
          @click="switchTab('browse')"
        >
          <FolderOpen :size="15" />
          <span>{{ t('Pick a Project Folder') }}</span>
        </button>
        <button
          type="button"
          role="tab"
          data-testid="tab-batch"
          class="seg-tab"
          :class="{ active: dialogTab === 'batch' }"
          :aria-selected="dialogTab === 'batch'"
          @click="switchTab('batch')"
        >
          <Layers :size="15" />
          <span>{{ t('Scan Directory (Batch)') }}</span>
        </button>
      </div>

      <div v-if="excludedPaths.length" class="excluded-bar">
        <span class="meta">{{ t('Excluded Directories') }}:</span>
        <span v-for="ex in excludedPaths" :key="ex" class="ex-chip">
          <code>{{ ex }}</code>
          <button type="button" class="chip-btn" :title="t('Restore')" @click="restoreExcludedPath(ex)">
            <RotateCcw :size="12" />
          </button>
        </span>
      </div>

      <!-- TAB 1: Targeted Browse & Single-Project Pick -->
      <template v-if="dialogTab === 'browse'">
        <template v-if="browseCard">
          <div class="mode-guide">
            <el-button size="small" @click="browseCard = null">
              <ArrowLeft :size="13" />{{ t(browseScanScope !== null ? 'Back to Scan Results' : 'Back to Folders') }}
            </el-button>
            <span class="meta">{{ t('Selected Project Preview') }}</span>
          </div>

          <article class="proj-card" :class="{ checked: browseCard.selected && !isCardBlocked(browseCard) }" data-testid="browse-selected-card">
            <div class="proj-head">
              <div class="proj-title">
                <el-checkbox v-model="browseCard.selected" :disabled="isCardBlocked(browseCard)" />
                <el-input v-model="browseCard.name" size="small" class="name-inline" :disabled="isCardBlocked(browseCard)" :placeholder="t('Name')" />
                <code class="path-chip">{{ browseCard.project.relative_path }}</code>
                <el-tag size="small" :type="classificationTagType(browseCard.project.classification)">
                  {{ t(browseCard.project.classification) }}
                </el-tag>
                <el-tag v-if="browseCard.project.has_git" size="small" type="info">Git</el-tag>
                <el-tag v-for="fw in browseCard.project.frameworks.slice(0, 4)" :key="fw" size="small">{{ fw }}</el-tag>
              </div>
              <el-button size="small" text @click="toggleAdvanced(browseCard.key)">
                <component :is="expandedAdvanced[browseCard.key] ? ChevronUp : ChevronDown" :size="14" />
                {{ t(expandedAdvanced[browseCard.key] ? 'Hide Advanced' : 'Advanced Options') }}
              </el-button>
            </div>

            <!-- Ownership / Conflict Alert -->
            <div v-if="statusFor(browseCard.project.relative_path)?.status === 'BOUND_ACTIVE'" class="conflict-inline">
              <el-alert type="info" :closable="false" show-icon :title="`${t('Bound (Active)')}: ${primaryConflict(browseCard.project.relative_path)?.project_name}`" />
              <el-button size="small" type="primary" plain @click="openExistingProject(primaryConflict(browseCard.project.relative_path)!.project_id)">
                <ExternalLink :size="13" />{{ t('Open Project') }}
              </el-button>
            </div>
            <div v-else-if="statusFor(browseCard.project.relative_path)?.status === 'BOUND_ARCHIVED'" class="conflict-inline">
              <el-alert type="warning" :closable="false" show-icon :title="`${t('Bound (Archived)')}: ${primaryConflict(browseCard.project.relative_path)?.project_name}`" />
              <el-button size="small" type="primary" :loading="restoring.busy.value" @click="restoreArchivedProject(primaryConflict(browseCard.project.relative_path)!.project_id)">
                <ArchiveRestore v-if="!restoring.busy.value" :size="13" />{{ t('Restore Project') }}
              </el-button>
            </div>
            <div v-else-if="isConflictedPath(browseCard.project.relative_path)" class="conflict-inline">
              <el-alert
                type="warning"
                :closable="false"
                show-icon
                :title="`${t(statusFor(browseCard.project.relative_path)!.status === 'CONTAINS_BOUND_CHILD' ? 'Contains Bound Projects' : 'Inside Bound Project')}: ${statusFor(browseCard.project.relative_path)!.conflicts.map(c => c.project_name).join(', ')}`"
              />
            </div>

            <!-- Container guidance -->
            <div v-if="isContainerEntry(browseCard.project)" class="guidance-box" data-testid="container-guidance">
              <el-alert type="warning" :closable="false" show-icon :title="t('This folder contains multiple independent projects. Open it to pick a specific project or run a batch scan inside it.')" />
              <div class="toolbar">
                <el-button size="small" type="primary" @click="browseFolder(browseCard.project.relative_path)">
                  <FolderOpen :size="13" />{{ t('Open') }}
                </el-button>
                <el-button size="small" @click="scanScopedFromBrowse(browseCard.project.relative_path)">
                  <FolderSearch :size="13" />{{ t('Scan This Folder') }}
                </el-button>
                <el-button
                  v-if="!isConflictedPath(browseCard.project.relative_path)"
                  size="small"
                  type="warning"
                  plain
                  data-testid="container-inspect-anyway-btn"
                  :loading="curating.busy.value || scanning.busy.value"
                  @click="pinProjectRoot(browseCard)"
                >
                  <Pin v-if="!curating.busy.value && !scanning.busy.value" :size="13" />{{ t('Use This Folder / Inspect Anyway') }}
                </el-button>
              </div>
            </div>

            <el-alert
              v-else-if="browseCard.project.directory_role === 'INTERNAL_SERVICE'"
              type="info"
              :closable="false"
              show-icon
              :title="t('This folder looks like an internal service directory inside a parent project.')"
            />

            <div v-if="browseCard.project.external_dependencies.length" class="deps-line meta">
              {{ t('External Dependencies (Manual)') }}:
              <el-tag v-for="dep in browseCard.project.external_dependencies" :key="dep.name" size="small" type="warning">
                {{ dep.name }}
              </el-tag>
            </div>

            <div v-if="browseCard.services.length" class="svc-list">
              <div v-for="s in browseCard.services" :key="s.key" class="svc-row">
                <el-checkbox v-model="s.selected" :disabled="isCardBlocked(browseCard)" />
                <el-tag size="small" :type="s.service.service_kind === 'FRONTEND' ? 'success' : 'primary'">
                  {{ t(s.service.service_kind) }}
                </el-tag>
                <strong class="svc-name">{{ s.service.name }}</strong>
                <code class="cmd-code">{{ serviceSummary(s.service) }}</code>
                <span class="port-chip">:{{ s.service.launch_profile_json?.port }}</span>
                <el-tag v-if="s.service.launch_profile_json?.python_env" size="small" type="info">
                  {{ s.service.launch_profile_json.python_env.kind }}
                </el-tag>
                <el-tag v-else-if="s.service.env_confidence === 'NEEDS_SELECTION'" size="small" type="warning">
                  {{ t('Python env selection recommended') }}
                </el-tag>
              </div>
            </div>
            <div v-else-if="!isContainerEntry(browseCard.project)" class="zero-svc-box" data-testid="zero-services-guidance">
              <el-alert
                type="info"
                :closable="false"
                show-icon
                :title="t('No runnable services were detected here. You can go back to drill into child folders, rescan, or confirm below to register this folder as a project without services.')"
              />
              <div class="toolbar">
                <el-button v-if="browseCard.project.has_children" size="small" type="primary" plain @click="browseFolder(browseCard.project.relative_path)">
                  <FolderOpen :size="13" />{{ t('Open') }}
                </el-button>
                <el-button size="small" @click="scanScopedFromBrowse(browseCard.project.relative_path)">
                  <FolderSearch :size="13" />{{ t('Scan This Folder') }}
                </el-button>
              </div>
              <el-checkbox
                v-if="!isCardBlocked(browseCard)"
                v-model="browseCard.confirmZeroServices"
                data-testid="confirm-zero-services"
                @change="(v: unknown) => { if (browseCard && v) browseCard.selected = true }"
              >
                {{ t('I confirm registering this folder as a project without detected runnable services.') }}
              </el-checkbox>
            </div>

            <div v-if="expandedAdvanced[browseCard.key]" class="adv-box">
              <div class="toolbar">
                <el-button size="small" :type="browseCard.mode === 'new' ? 'primary' : 'default'" @click="browseCard.mode = 'new'">
                  {{ t('Create New Local Project') }}
                </el-button>
                <el-button size="small" :type="browseCard.mode === 'existing' ? 'primary' : 'default'" :disabled="!activeExistingProjects.length" @click="browseCard.mode = 'existing'">
                  {{ t('Attach to Existing Project') }}
                </el-button>
                <el-button
                  v-if="browseCard.project.classification !== 'APP_PROJECT' && !isConflictedPath(browseCard.project.relative_path)"
                  size="small"
                  plain
                  @click="pinProjectRoot(browseCard)"
                >
                  <Pin :size="13" />{{ t('Pin as Project') }}
                </el-button>
              </div>
              <div v-if="browseCard.mode === 'new'" class="two-col">
                <label>{{ t('Slug') }}
                  <el-input v-model="browseCard.slug" size="small" :placeholder="t('Slug')" />
                </label>
              </div>
              <el-select v-else v-model="browseCard.project_id" size="small" :placeholder="t('Select a Project')">
                <el-option v-for="p in activeExistingProjects" :key="p.id" :value="p.id" :label="`${p.name} (${p.slug})`" />
              </el-select>
            </div>
          </article>
        </template>

        <template v-else-if="browseScanScope !== null">
          <div class="browse-head" data-testid="browse-scoped-scan-bar">
            <div class="crumb-row">
              <el-button size="small" @click="clearBrowseScan">
                <ArrowLeft :size="13" />{{ t('Back to Folders') }}
              </el-button>
              <span class="meta scope-label">
                {{ t('Scanning scoped directory') }}:
                <code>{{ browseScanScope === '.' ? t('Root Directory') : browseScanScope }}</code>
              </span>
            </div>
            <div class="toolbar">
              <el-button
                v-if="browseScanScope !== '.'"
                size="small"
                @click="browseFolder(browseScanScope)"
              >
                <FolderOpen :size="13" />{{ t('Browse Inside') }}
              </el-button>
              <el-button
                size="small"
                type="primary"
                plain
                :loading="scanning.busy.value"
                @click="scanScopedFromBrowse(browseScanScope)"
              >
                <FolderSearch v-if="!scanning.busy.value" :size="13" />{{ t('Scan This Folder') }}
              </el-button>
            </div>
          </div>

          <el-alert
            v-if="browseScanTruncated"
            type="warning"
            :closable="false"
            show-icon
            :title="t('Scan reached depth or entry limit; some nested directories may not be shown.')"
          />

          <div v-loading="scanning.busy.value" class="browse-list" data-testid="browse-scoped-results">
            <div v-if="!scanning.busy.value && !browseScanCards.length" class="empty-inline">
              <p class="meta">{{ t('No importable projects were found in this directory.') }}</p>
            </div>
            <div v-for="card in browseScanCards" :key="card.key" class="browse-row">
              <div class="browse-main">
                <div class="browse-title-line">
                  <Folder :size="15" class="folder-ico" />
                  <strong class="browse-name" :title="card.name">{{ card.name }}</strong>
                  <code class="path-chip">{{ card.project.relative_path }}</code>
                  <el-tag v-if="card.project.has_git" size="small" type="info">Git</el-tag>
                  <el-tag v-for="fw in card.project.frameworks.slice(0, 3)" :key="fw" size="small">{{ fw }}</el-tag>
                </div>
                <div class="browse-meta-line">
                  <el-tag size="small" :type="classificationTagType(card.project.classification)">
                    {{ t(card.project.classification) }}
                  </el-tag>
                  <el-tag
                    v-if="statusFor(card.project.relative_path)?.status === 'BOUND_ACTIVE'"
                    size="small"
                    type="success"
                  >
                    {{ t('Bound (Active)') }} · {{ primaryConflict(card.project.relative_path)?.project_name }}
                  </el-tag>
                  <el-tag
                    v-else-if="statusFor(card.project.relative_path)?.status === 'BOUND_ARCHIVED'"
                    size="small"
                    type="warning"
                  >
                    {{ t('Bound (Archived)') }} · {{ primaryConflict(card.project.relative_path)?.project_name }}
                  </el-tag>
                  <el-tag
                    v-else-if="statusFor(card.project.relative_path)?.status === 'INSIDE_BOUND_PARENT'"
                    size="small"
                    type="info"
                  >
                    {{ t('Inside Bound Project') }} · {{ primaryConflict(card.project.relative_path)?.project_name }}
                  </el-tag>
                  <el-tag
                    v-else-if="statusFor(card.project.relative_path)?.status === 'CONTAINS_BOUND_CHILD'"
                    size="small"
                    type="warning"
                  >
                    {{ t('Contains Bound Projects') }} ({{ statusFor(card.project.relative_path)!.conflicts.length }})
                  </el-tag>
                </div>
              </div>
              <div class="browse-actions">
                <el-button
                  v-if="card.project.has_children"
                  size="small"
                  class="act-open"
                  @click="browseFolder(card.project.relative_path)"
                >
                  {{ t('Open') }}
                </el-button>
                <span v-else class="act-spacer" aria-hidden="true" />
                <el-button
                  v-if="statusFor(card.project.relative_path)?.status === 'BOUND_ACTIVE'"
                  size="small"
                  type="primary"
                  plain
                  class="act-primary"
                  @click="openExistingProject(primaryConflict(card.project.relative_path)!.project_id)"
                >
                  <ExternalLink :size="13" />{{ t('Open Project') }}
                </el-button>
                <el-button
                  v-else-if="statusFor(card.project.relative_path)?.status === 'BOUND_ARCHIVED'"
                  size="small"
                  type="warning"
                  plain
                  class="act-primary"
                  :loading="restoring.busy.value"
                  @click="restoreArchivedProject(primaryConflict(card.project.relative_path)!.project_id)"
                >
                  <ArchiveRestore v-if="!restoring.busy.value" :size="13" />{{ t('Restore Project') }}
                </el-button>
                <el-button
                  v-else-if="statusFor(card.project.relative_path)?.status === 'INSIDE_BOUND_PARENT'"
                  size="small"
                  plain
                  class="act-primary"
                  @click="openExistingProject(primaryConflict(card.project.relative_path)!.project_id)"
                >
                  <ExternalLink :size="13" />{{ t('Open Project') }}
                </el-button>
                <div v-else-if="isContainerEntry(card.project)" class="act-primary-group">
                  <el-button
                    size="small"
                    class="act-primary"
                    @click="scanScopedFromBrowse(card.project.relative_path)"
                  >
                    <FolderSearch :size="13" />{{ t('Scan This Folder') }}
                  </el-button>
                  <el-button
                    v-if="!isConflictedPath(card.project.relative_path)"
                    size="small"
                    type="primary"
                    plain
                    data-testid="scoped-inspect-anyway-btn"
                    @click="inspectAndSelectFolder(card.project.relative_path, { pinAsProject: true })"
                  >
                    {{ t('Inspect Anyway') }}
                  </el-button>
                </div>
                <el-button
                  v-else
                  size="small"
                  type="primary"
                  plain
                  class="act-primary"
                  @click="selectBrowseScanCard(card)"
                >
                  {{ t('Select & Preview') }}
                </el-button>
                <el-button
                  size="small"
                  text
                  type="danger"
                  class="act-icon"
                  :title="t('Exclude directory (skips scanning only; never deletes local files and can be restored anytime)')"
                  :aria-label="t('Exclude')"
                  @click="excludePath(card.project.relative_path)"
                >
                  <Ban :size="14" />
                </el-button>
              </div>
            </div>
          </div>
        </template>

        <template v-else>
          <p class="meta mode-desc">{{ t('Browse inside your authorized directory and pick one project folder to import cleanly.') }}</p>
          <div class="browse-head">
            <div class="crumb-row">
              <el-button size="small" text @click="browseFolder('.')">{{ t('Root Directory') }}</el-button>
              <template v-for="c in breadcrumbs" :key="c.path">
                <span>/</span>
                <el-button size="small" text @click="browseFolder(c.path)">{{ c.label }}</el-button>
              </template>
            </div>
            <div class="toolbar">
              <el-button
                v-if="browsePath !== '.'"
                size="small"
                @click="browseFolder(breadcrumbs.length > 1 ? breadcrumbs[breadcrumbs.length - 2].path : '.')"
              >
                <ArrowLeft :size="13" />{{ t('Up') }}
              </el-button>
              <template v-if="browseState && isContainerEntry(browseState)">
                <el-button
                  size="small"
                  type="primary"
                  plain
                  :loading="scanning.busy.value"
                  @click="scanScopedFromBrowse(browsePath)"
                >
                  <FolderSearch v-if="!scanning.busy.value" :size="13" />{{ t('Scan This Folder') }}
                </el-button>
                <el-button
                  v-if="!isConflictedPath(browsePath)"
                  size="small"
                  type="primary"
                  data-testid="browse-current-inspect-anyway-btn"
                  :loading="scanning.busy.value || curating.busy.value"
                  @click="inspectAndSelectFolder(browsePath, { pinAsProject: true })"
                >
                  {{ t('Use This Folder / Inspect Anyway') }}
                </el-button>
              </template>
              <el-button
                v-else-if="browseState && !isConflictedPath(browsePath)"
                size="small"
                type="primary"
                :loading="scanning.busy.value"
                @click="inspectAndSelectFolder(browsePath)"
              >
                {{ t('Use This Folder') }}
              </el-button>
            </div>
          </div>

          <div v-loading="scanning.busy.value" class="browse-list" data-testid="browse-folder-list">
            <div v-for="entry in browseState?.entries ?? []" :key="entry.relative_path" class="browse-row">
              <div class="browse-main">
                <div class="browse-title-line">
                  <Folder :size="15" class="folder-ico" />
                  <strong class="browse-name" :title="entry.name">{{ entry.name }}</strong>
                  <el-tag v-if="entry.has_git" size="small" type="info">Git</el-tag>
                  <el-tag v-if="entry.has_pyproject" size="small">Python</el-tag>
                  <el-tag v-if="entry.has_package_json" size="small" type="success">Node</el-tag>
                  <el-tag v-if="entry.has_compose" size="small" type="warning">Compose</el-tag>
                  <el-tag v-if="entry.has_venv" size="small" type="info">.venv</el-tag>
                </div>
                <div class="browse-meta-line">
                  <el-tag v-if="entry.classification" size="small" :type="classificationTagType(entry.classification)">
                    {{ t(entry.classification) }}
                  </el-tag>
                  <el-tag v-if="entry.is_excluded" size="small" type="danger">{{ t('Exclude') }}</el-tag>
                  <el-tag
                    v-if="statusFor(entry.relative_path)?.status === 'BOUND_ACTIVE'"
                    size="small"
                    type="success"
                  >
                    {{ t('Bound (Active)') }} · {{ primaryConflict(entry.relative_path)?.project_name }}
                  </el-tag>
                  <el-tag
                    v-else-if="statusFor(entry.relative_path)?.status === 'BOUND_ARCHIVED'"
                    size="small"
                    type="warning"
                  >
                    {{ t('Bound (Archived)') }} · {{ primaryConflict(entry.relative_path)?.project_name }}
                  </el-tag>
                  <el-tag
                    v-else-if="statusFor(entry.relative_path)?.status === 'CONTAINS_BOUND_CHILD'"
                    size="small"
                    type="warning"
                  >
                    {{ t('Contains Bound Projects') }} ({{ statusFor(entry.relative_path)!.conflicts.length }})
                  </el-tag>
                  <el-tag
                    v-else-if="statusFor(entry.relative_path)?.status === 'INSIDE_BOUND_PARENT'"
                    size="small"
                    type="info"
                  >
                    {{ t('Inside Bound Project') }} · {{ primaryConflict(entry.relative_path)?.project_name }}
                  </el-tag>
                </div>
              </div>
              <div class="browse-actions">
                <el-button
                  v-if="entry.has_children"
                  size="small"
                  class="act-open"
                  @click="browseFolder(entry.relative_path)"
                >
                  {{ t('Open') }}
                </el-button>
                <span v-else class="act-spacer" aria-hidden="true" />
                <div v-if="isContainerEntry(entry)" class="act-primary-group">
                  <el-button
                    size="small"
                    type="primary"
                    plain
                    class="act-primary"
                    @click="scanScopedFromBrowse(entry.relative_path)"
                  >
                    <FolderSearch :size="13" />{{ t('Scan This Folder') }}
                  </el-button>
                  <el-button
                    v-if="!isConflictedPath(entry.relative_path)"
                    size="small"
                    plain
                    data-testid="entry-inspect-anyway-btn"
                    @click="inspectAndSelectFolder(entry.relative_path, { pinAsProject: true })"
                  >
                    {{ t('Inspect Anyway') }}
                  </el-button>
                </div>
                <el-button
                  v-else-if="statusFor(entry.relative_path)?.status === 'BOUND_ACTIVE'"
                  size="small"
                  type="primary"
                  plain
                  class="act-primary"
                  @click="openExistingProject(primaryConflict(entry.relative_path)!.project_id)"
                >
                  <ExternalLink :size="13" />{{ t('Open Project') }}
                </el-button>
                <el-button
                  v-else-if="statusFor(entry.relative_path)?.status === 'BOUND_ARCHIVED'"
                  size="small"
                  type="warning"
                  plain
                  class="act-primary"
                  :loading="restoring.busy.value"
                  @click="restoreArchivedProject(primaryConflict(entry.relative_path)!.project_id)"
                >
                  <ArchiveRestore v-if="!restoring.busy.value" :size="13" />{{ t('Restore Project') }}
                </el-button>
                <el-button
                  v-else-if="statusFor(entry.relative_path)?.status === 'INSIDE_BOUND_PARENT'"
                  size="small"
                  plain
                  class="act-primary"
                  @click="openExistingProject(primaryConflict(entry.relative_path)!.project_id)"
                >
                  <ExternalLink :size="13" />{{ t('Open Project') }}
                </el-button>
                <el-button
                  v-else-if="entryCanInspect(entry)"
                  size="small"
                  type="primary"
                  plain
                  class="act-primary"
                  @click="inspectAndSelectFolder(entry.relative_path)"
                >
                  {{ t('Use This Folder') }}
                </el-button>
                <span v-else class="act-spacer" aria-hidden="true" />
                <el-button
                  v-if="!entry.is_excluded"
                  size="small"
                  text
                  type="danger"
                  class="act-icon"
                  :title="t('Exclude directory (skips scanning only; never deletes local files and can be restored anytime)')"
                  :aria-label="t('Exclude')"
                  @click="excludePath(entry.relative_path)"
                >
                  <Ban :size="14" />
                </el-button>
                <el-button
                  v-else
                  size="small"
                  text
                  type="primary"
                  class="act-icon"
                  :title="t('Restore this excluded directory so it appears in future scans')"
                  :aria-label="t('Restore')"
                  @click="restoreExcludedPath(entry.relative_path)"
                >
                  <RotateCcw :size="14" />
                </el-button>
              </div>
            </div>
          </div>
        </template>
      </template>

      <!-- TAB 2: Batch Directory Scan -->
      <template v-else>
        <div class="batch-action-bar">
          <div>
            <p class="meta mode-desc">{{ t('Scan the authorized directory to discover multiple projects at once and choose which ones to import.') }}</p>
            <div v-if="batchScopePath !== '.'" class="scope-chip-row">
              <span class="meta">{{ t('Scanning scoped directory') }}: <code>{{ batchScopePath }}</code></span>
              <el-button size="small" link type="primary" @click="scanDirectory('.')">{{ t('Reset scope to root') }}</el-button>
            </div>
          </div>
          <div class="toolbar">
            <el-button size="small" text @click="showScanAdvanced = !showScanAdvanced">
              <component :is="showScanAdvanced ? ChevronUp : ChevronDown" :size="14" />
              {{ t('Advanced Options') }}
            </el-button>
            <el-button
              type="primary"
              size="small"
              data-testid="start-batch-scan"
              :loading="scanning.busy.value"
              :disabled="!selectedRootId"
              @click="scanDirectory()"
            >
              <FolderSearch v-if="!scanning.busy.value" :size="15" />{{ t('Start Scan') }}
            </el-button>
          </div>
        </div>

        <div v-if="showScanAdvanced" class="scan-adv-row">
          <label class="depth-inline">{{ t('Scan Depth') }}
            <el-select v-model="scanDepth" size="small" :disabled="scanning.busy.value" style="width: 96px">
              <el-option v-for="d in [3, 4, 5, 6]" :key="d" :value="d" :label="String(d)" />
            </el-select>
          </label>
        </div>

        <template v-if="batchCards.length || scanTruncated">
          <div class="section-head">
            <div class="filter-pills">
              <button
                type="button"
                class="pill-btn"
                :class="{ active: filterTab === 'recommended' }"
                @click="filterTab = 'recommended'"
              >
                {{ t('Recommended Projects') }} ({{ recommendedCount }})
              </button>
              <button
                type="button"
                class="pill-btn"
                :class="{ active: filterTab === 'other' }"
                @click="filterTab = 'other'"
              >
                {{ t('Reference & Nested') }} ({{ otherCount }})
              </button>
              <button
                type="button"
                class="pill-btn"
                :class="{ active: filterTab === 'all' }"
                @click="filterTab = 'all'"
              >
                {{ t('All Discovered') }} ({{ batchCards.length }})
              </button>
            </div>
            <Status v-if="scanTruncated" value="WARNING" />
          </div>

          <div class="project-cards" data-testid="discovered-project-list">
            <article v-for="card in visibleBatchCards" :key="card.key" class="proj-card" :class="{ checked: card.selected && !isCardBlocked(card) }">
              <div class="proj-head">
                <div class="proj-title">
                  <el-checkbox v-model="card.selected" :disabled="isCardBlocked(card)" />
                  <el-input
                    v-if="card.selected && card.mode === 'new' && !isCardBlocked(card)"
                    v-model="card.name"
                    size="small"
                    class="name-inline"
                    :placeholder="t('Name')"
                  />
                  <strong v-else>{{ card.name }}</strong>
                  <code class="path-chip">{{ card.project.relative_path }}</code>
                  <el-tag size="small" :type="classificationTagType(card.project.classification)">
                    {{ t(card.project.classification) }}
                  </el-tag>
                  <el-tag v-if="card.project.has_git" size="small" type="info">Git</el-tag>
                  <el-tag v-for="fw in card.project.frameworks.slice(0, 3)" :key="fw" size="small">{{ fw }}</el-tag>
                  <el-tag v-if="statusFor(card.project.relative_path)?.status === 'BOUND_ACTIVE'" size="small" type="success">
                    {{ t('Bound (Active)') }}
                  </el-tag>
                  <el-tag v-else-if="statusFor(card.project.relative_path)?.status === 'BOUND_ARCHIVED'" size="small" type="warning">
                    {{ t('Bound (Archived)') }}
                  </el-tag>
                  <el-tag v-else-if="statusFor(card.project.relative_path)?.status === 'CONTAINS_BOUND_CHILD'" size="small" type="warning">
                    {{ t('Contains Bound Projects') }}
                  </el-tag>
                  <el-tag v-else-if="statusFor(card.project.relative_path)?.status === 'INSIDE_BOUND_PARENT'" size="small" type="info">
                    {{ t('Inside Bound Project') }}
                  </el-tag>
                </div>
                <div class="toolbar">
                  <el-button
                    v-if="statusFor(card.project.relative_path)?.status === 'BOUND_ACTIVE'"
                    size="small"
                    type="primary"
                    plain
                    @click="openExistingProject(primaryConflict(card.project.relative_path)!.project_id)"
                  >
                    <ExternalLink :size="13" />{{ t('Open Project') }}
                  </el-button>
                  <el-button
                    v-else-if="statusFor(card.project.relative_path)?.status === 'BOUND_ARCHIVED'"
                    size="small"
                    type="warning"
                    plain
                    :loading="restoring.busy.value"
                    @click="restoreArchivedProject(primaryConflict(card.project.relative_path)!.project_id)"
                  >
                    <ArchiveRestore v-if="!restoring.busy.value" :size="13" />{{ t('Restore Project') }}
                  </el-button>
                  <el-button size="small" text @click="toggleAdvanced(card.key)">
                    <component :is="expandedAdvanced[card.key] ? ChevronUp : ChevronDown" :size="14" />
                    {{ t(expandedAdvanced[card.key] ? 'Hide Advanced' : 'Advanced Options') }}
                  </el-button>
                </div>
              </div>

              <div v-if="card.project.external_dependencies.length" class="deps-line meta">
                {{ t('External Dependencies (Manual)') }}:
                <el-tag v-for="dep in card.project.external_dependencies" :key="dep.name" size="small" type="warning">
                  {{ dep.name }}
                </el-tag>
              </div>

              <div v-if="card.services.length" class="svc-list">
                <div v-for="s in card.services" :key="s.key" class="svc-row">
                  <el-checkbox v-model="s.selected" :disabled="isCardBlocked(card)" />
                  <el-tag size="small" :type="s.service.service_kind === 'FRONTEND' ? 'success' : 'primary'">
                    {{ t(s.service.service_kind) }}
                  </el-tag>
                  <strong class="svc-name">{{ s.service.name }}</strong>
                  <code class="cmd-code">{{ serviceSummary(s.service) }}</code>
                  <span class="port-chip">:{{ s.service.launch_profile_json?.port }}</span>
                  <el-tag v-if="s.service.launch_profile_json?.python_env" size="small" type="info">
                    {{ s.service.launch_profile_json.python_env.kind }}
                  </el-tag>
                  <el-tag v-else-if="s.service.env_confidence === 'NEEDS_SELECTION'" size="small" type="warning">
                    {{ t('Python env selection recommended') }}
                  </el-tag>
                </div>
              </div>
              <div v-else class="zero-svc-inline">
                <p class="meta">{{ t('No runnable services discovered in this directory.') }}</p>
                <el-checkbox
                  v-if="card.selected && !isCardBlocked(card)"
                  v-model="card.confirmZeroServices"
                >
                  {{ t('I confirm registering this folder as a project without detected runnable services.') }}
                </el-checkbox>
              </div>

              <!-- Collapsible Advanced Options -->
              <div v-if="expandedAdvanced[card.key]" class="adv-box" data-testid="card-advanced-options">
                <div class="toolbar">
                  <el-button size="small" :type="card.mode === 'new' ? 'primary' : 'default'" @click="card.mode = 'new'">
                    {{ t('Create New Local Project') }}
                  </el-button>
                  <el-button size="small" :type="card.mode === 'existing' ? 'primary' : 'default'" :disabled="!activeExistingProjects.length" @click="card.mode = 'existing'">
                    {{ t('Attach to Existing Project') }}
                  </el-button>
                  <el-button
                    v-if="card.project.classification !== 'APP_PROJECT'"
                    size="small"
                    plain
                    @click="pinProjectRoot(card)"
                  >
                    <Pin :size="13" />{{ t('Pin as Project') }}
                  </el-button>
                  <el-button
                    v-if="card.project.relative_path !== '.'"
                    size="small"
                    type="danger"
                    plain
                    @click="excludePath(card.project.relative_path)"
                  >
                    <Ban :size="13" />{{ t('Exclude') }}
                  </el-button>
                </div>

                <div v-if="card.mode === 'new'" class="two-col">
                  <label>{{ t('Slug') }}
                    <el-input v-model="card.slug" size="small" :placeholder="t('Slug')" />
                  </label>
                </div>
                <el-select v-else v-model="card.project_id" size="small" :placeholder="t('Select a Project')">
                  <el-option v-for="p in activeExistingProjects" :key="p.id" :value="p.id" :label="`${p.name} (${p.slug})`" />
                </el-select>

                <div v-if="batchCards.length > 1 || card.mergedSources?.length" class="merge-row">
                  <template v-if="batchCards.length > 1">
                    <el-select v-model="mergeTargetByCard[card.key]" size="small" clearable :placeholder="t('Merge Into')" style="width: 240px">
                      <el-option
                        v-for="other in batchCards.filter(o => o.key !== card.key)"
                        :key="other.key"
                        :value="other.key"
                        :label="other.project.relative_path"
                      />
                    </el-select>
                    <el-button v-if="mergeTargetByCard[card.key]" size="small" @click="mergeCardInto(card.key)">
                      <GitMerge :size="13" />{{ t('Merge Into') }}
                    </el-button>
                  </template>
                  <el-button v-if="card.mergedSources?.length" size="small" @click="splitMergedCard(card.key)">
                    <Split :size="13" />{{ t('Split Merged') }}
                  </el-button>
                </div>
              </div>
            </article>
          </div>
        </template>
      </template>
      </template>
    </div>

    <template #footer>
      <div class="dialog-footer">
        <div class="selection-summary meta" data-testid="discovery-selection-summary">
          <template v-if="activeSelectedCards.length">
            {{ t('Selected summary') }}:
            <strong>{{ activeSelectedCards.length }}</strong> {{ t('projects') }} ·
            <strong>{{ selectedServiceCount }}</strong> {{ t('services') }}
          </template>
        </div>
        <div class="toolbar">
          <el-button :disabled="registering.busy.value" @click="emit('update:modelValue', false)">{{ t('Cancel') }}</el-button>
          <el-button
            v-if="activeSelectedCards.length"
            type="primary"
            :loading="registering.busy.value"
            :disabled="!canRegister"
            @click="registerProjects"
          >
            <PlusCircle v-if="!registering.busy.value" :size="15" />
            {{ activeSelectedCards.length > 1 ? `${t('Register Selected Projects')} (${activeSelectedCards.length})` : t('Register Project & Services') }}
          </el-button>
        </div>
      </div>
    </template>
  </el-dialog>
</template>

<style scoped>
.empty-host { display: grid; place-items: center; gap: 10px; padding: 24px 12px; color: var(--muted); text-align: center; }
.host-root-bar { display: grid; grid-template-columns: 1fr 1.2fr; gap: 12px; align-items: end; }
.root-select-row { display: flex; align-items: center; gap: 8px; }
.root-select-row :deep(.el-select) { flex: 1; min-width: 0; }
.empty-roots {
  display: grid;
  place-items: center;
  gap: 10px;
  padding: 28px 18px;
  border-radius: 10px;
  border: 1px dashed var(--border);
  background: var(--subtle);
  text-align: center;
}
.empty-roots-ico { color: var(--accent); }
.empty-roots p { margin: 0; max-width: 480px; }
.segmented-tabs {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 4px;
  padding: 4px;
  border-radius: 10px;
  background: var(--subtle);
  border: 1px solid var(--border);
}
.seg-tab {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 7px;
  padding: 7px 12px;
  border: 1px solid transparent;
  border-radius: 7px;
  background: transparent;
  color: var(--muted);
  font-size: 13px;
  font-weight: 600;
  transition: background-color .15s, color .15s, border-color .15s, box-shadow .15s;
}
.seg-tab:hover:not(:disabled) { color: var(--ink); }
.seg-tab.active {
  background: var(--surface);
  color: var(--accent);
  border-color: var(--border);
  box-shadow: 0 1px 3px rgb(15 23 42 / 6%);
}
.mode-desc { font-size: 13px; line-height: 1.5; }
.mode-guide { display: flex; align-items: center; gap: 10px; }
.batch-action-bar { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; }
.scope-chip-row { display: flex; align-items: center; gap: 8px; margin-top: 4px; }
.scan-adv-row { display: flex; align-items: center; gap: 12px; padding: 8px 10px; border-radius: 8px; background: var(--subtle); }
.depth-inline { display: inline-flex !important; align-items: center; gap: 8px; }
.filter-pills { display: flex; gap: 6px; flex-wrap: wrap; }
.pill-btn {
  padding: 5px 10px;
  border-radius: 7px;
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text);
  font-size: 12.5px;
  font-weight: 500;
  transition: background-color .15s, border-color .15s, color .15s;
}
.pill-btn:hover { border-color: var(--el-color-primary-light-5); color: var(--accent); }
.pill-btn.active {
  background: var(--active);
  border-color: var(--accent);
  color: var(--accent);
  font-weight: 600;
}
.excluded-bar { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; padding: 8px 10px; border-radius: 8px; background: var(--subtle); }
.ex-chip { display: inline-flex; align-items: center; gap: 4px; padding: 2px 6px; border-radius: 6px; border: 1px solid var(--border); background: var(--surface); font-size: 12px; }
.chip-btn { border: none; background: transparent; cursor: pointer; color: var(--muted); padding: 0; display: inline-flex; }
.project-cards { display: grid; gap: 10px; max-height: 360px; overflow-y: auto; scrollbar-width: thin; padding-right: 4px; }
.proj-card { display: grid; gap: 8px; padding: 12px; border: 1px solid var(--border); border-radius: 10px; background: var(--surface); transition: border-color .16s var(--ease); }
.proj-card.checked { border-color: var(--accent); }
.proj-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; }
.proj-title { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; min-width: 0; flex: 1; }
.name-inline { width: 170px; }
.path-chip { font-size: 12px; padding: 1px 6px; border-radius: 5px; background: var(--subtle); color: var(--muted); }
.deps-line { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; font-size: 12.5px; }
.conflict-inline, .guidance-box, .zero-svc-box, .zero-svc-inline { display: grid; gap: 8px; }
.svc-list { display: grid; gap: 5px; }
.svc-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  padding: 5px 8px;
  border-radius: 7px;
  background: var(--subtle);
  font-size: 13px;
}
.svc-name { font-weight: 600; color: var(--ink); }
.cmd-code { font-size: 12px; color: var(--text); max-width: 310px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.port-chip { font-family: var(--mono); font-size: 12px; color: var(--muted); }
.adv-box { display: grid; gap: 10px; padding: 10px; border-top: 1px dashed var(--border); background: var(--subtle); border-radius: 8px; }
.merge-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.two-col { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
.browse-head { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; padding: 8px 10px; background: var(--subtle); border-radius: 8px; }
.crumb-row { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.scope-label { font-size: 12.5px; }
.browse-list { display: grid; gap: 8px; max-height: 340px; overflow-y: auto; scrollbar-width: thin; min-height: 80px; padding-right: 4px; }
.empty-inline { display: grid; place-items: center; padding: 24px 12px; text-align: center; }
.browse-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: center;
  gap: 12px;
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: 9px;
  background: var(--surface);
  transition: border-color .15s, background-color .15s;
}
.browse-row:hover { border-color: var(--el-color-primary-light-5); background: var(--canvas); }
.browse-main { display: grid; gap: 5px; min-width: 0; }
.browse-title-line { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; min-width: 0; }
.folder-ico { flex: 0 0 auto; color: var(--muted); }
.browse-name { font-size: 13.5px; font-weight: 600; color: var(--ink); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 240px; }
.browse-meta-line { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; padding-left: 22px; }
.browse-actions {
  display: grid;
  grid-template-columns: minmax(64px, auto) minmax(128px, auto) 30px;
  gap: 6px;
  align-items: center;
  flex-shrink: 0;
}
.browse-actions :deep(.el-button + .el-button) { margin-left: 0; }
.act-open, .act-primary { width: 100%; justify-content: center; }
.act-primary-group { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.act-primary-group .act-primary { width: auto; }
.act-icon { width: 30px; padding: 0; justify-content: center; }
.act-spacer { display: block; width: 100%; height: 1px; }
.dialog-footer { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; width: 100%; }
.selection-summary { font-size: 13px; }
@media (width <= 680px) {
  .browse-row { grid-template-columns: minmax(0, 1fr); }
  .browse-actions { justify-self: start; }
}
@media (width <= 640px) {
  .host-root-bar, .two-col, .segmented-tabs { grid-template-columns: minmax(0, 1fr); }
}
</style>
