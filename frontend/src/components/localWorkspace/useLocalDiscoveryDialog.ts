import { computed, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ApiError, useApi } from '../../api'
import { useAction } from '../../async'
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
} from '../../contracts'
import { desktopGetStatus, isDesktopRuntime, type DesktopStatus } from '../../desktop'
import { pickAndAuthorizeDesktopFolder } from '../../desktopAuthorizedRoot'
import { t } from '../../i18n'
import { useProjectContext } from '../../projectContext'

export function useLocalDiscoveryDialog(
  props: { modelValue: boolean; existingProjects: Project[] },
  emit: {
    (event: 'update:modelValue', value: boolean): void
    (event: 'registered', projectId: string): void
  },
) {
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

  return {
    MODE_STORAGE_KEY,
    readSavedMode,
    saveMode,
    api,
    router,
    projectContext,
    initLoad,
    scanning,
    registering,
    curating,
    restoring,
    addingRoot,
    inDesktop,
    desktopStatus,
    rootsLoading,
    hosts,
    roots,
    selectedHostId,
    selectedRootId,
    dialogTab,
    scanDepth,
    batchScopePath,
    showScanAdvanced,
    filterTab,
    isLegacyResult,
    scanTruncated,
    hostEnvs,
    pathStatuses,
    browseState,
    browsePath,
    browseCard,
    browseScanScope,
    browseScanCards,
    browseScanTruncated,
    batchCards,
    batchCommandId,
    mergeTargetByCard,
    expandedAdvanced,
    onlineHosts,
    activeRoots,
    currentRoot,
    selectedHost,
    isBuiltInDesktopSelected,
    activeExistingProjects,
    excludedPaths,
    pinnedRoots,
    mergedGroups,
    recommendedCount,
    otherCount,
    visibleBatchCards,
    statusFor,
    primaryConflict,
    isConflictedPath,
    isContainerEntry,
    isCardBlocked,
    activeSelectedCards,
    selectedServiceCount,
    canRegister,
    breadcrumbs,
    toSlug,
    uniqueSlug,
    classificationTagType,
    serviceSummary,
    makeCard,
    commonPrefix,
    relativeChild,
    refreshConflicts,
    loadHosts,
    reloadRoots,
    addDesktopFolder,
    sleep,
    dispatchDiscover,
    hydrateFromLegacyCandidates,
    scanDirectory,
    scanScopedFromBrowse,
    clearBrowseScan,
    selectBrowseScanCard,
    browseFolder,
    inspectAndSelectFolder,
    openExistingProject,
    restoreArchivedProject,
    saveCuration,
    excludePath,
    restoreExcludedPath,
    pinProjectRoot,
    mergeCardInto,
    splitMergedCard,
    hasFixedScriptPort,
    buildServicePayload,
    registerProjects,
    goSettings,
    switchTab,
    toggleAdvanced,
    entryCanInspect,
  }
}
