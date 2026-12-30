import { computed, nextTick, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { ApiError, useApi } from '../../api'
import { useAction } from '../../async'
import type {
  CheckPortsResult,
  CodeDependencyProbeStatus,
  ComposeDepServiceStatus,
  ComposeDepsActionResult,
  ComposeDepsInspectionResult,
  ComposeServiceRole,
  DevelopmentRuntime,
  DevelopmentService,
  DiscoveredProject,
  DiscoveredService,
  ExternalDependencyHint,
  HealthProbeSpec,
  HostCommand,
  HostEnvironments,
  InspectProjectResult,
  LaunchProfile,
  LocalBindingRuntime,
  LocalServiceStatus,
  PortCheckEntry,
  PortOverrideCapability,
  ProjectLocalWorkspace,
  PythonEnvSpec,
  RuntimeForceReleaseRequest,
  RuntimeLogLine,
  RuntimeLogsResponse,
  ServiceKind,
} from '../../contracts'
import { desktopPickFolder, isDesktopRuntime } from '../../desktop'
import { formatErrorCode, formatFailureReason } from '../../errorFormat'
import { t } from '../../i18n'
import {
  classifyBindAddress,
  diagnoseExitLogs,
  formatEnvVarsInput,
  formatExtraArgsInput,
  isRuntimeFailureSuperseded,
  isValidBindIp,
  parseEnvVarsInput,
  parseExtraArgsInput,
  type BindScopeKind,
  type ExitDiagnosis,
} from '../../localDiagnostics'
import { sha256Hex } from '../../sha256'
import { openTroubleshoot } from '../../troubleshoot'

export type RuntimeMode = 'python_script' | 'python_module' | 'uvicorn' | 'node_script' | 'package_script'
export type PythonEnvKind = 'host_default' | 'project_venv' | 'external_venv' | 'conda' | 'uv'
export interface RedetectItem {
  discovered: DiscoveredService
  existing?: DevelopmentService
  selected: boolean
  blockedLive: boolean
}
export interface LocalWorkspaceProps {
  projectId: string
  isArchived?: boolean
  showSnapshotCta?: boolean
}
export type LocalWorkspaceEmit = {
  (event: 'loaded', workspace: ProjectLocalWorkspace): void
  (event: 'snapshot-run-ci'): void
  (event: 'open-readiness'): void
}

export function useLocalWorkspaceBase(props: LocalWorkspaceProps, emit: LocalWorkspaceEmit) {

  const api = useApi()
  const loading = useAction(), acting = useAction(), saving = useAction(), checkingPorts = useAction(), logsLoading = useAction(), redetecting = useAction(), applyingRedetect = useAction(), depsActing = useAction(), depsInspecting = useAction(), savingDepsConfig = useAction()
  const workspace = ref<ProjectLocalWorkspace>()
  const userRole = ref<string | null>(null)
  let roleChecked = false
  const canForceRelease = computed(() => userRole.value?.toLowerCase() !== 'viewer')
  const forceReleaseTarget = ref<{ binding: LocalBindingRuntime; item: LocalServiceStatus; runtime: DevelopmentRuntime } | null>(null)
  const forceReleaseOpen = ref(false)
  const forceReleaseDraft = reactive({ reason: '', confirmed: false })
  const busyServiceId = ref('')
  const contextOpen = ref(false)
  const unbinding = ref<LocalBindingRuntime | null>(null)
  const portStatusByPort = ref<Record<string, PortCheckEntry>>({})
  const showAdvancedConfig = ref(false)
  const conflictDialog = ref(false)
  const conflictTarget = ref<LocalServiceStatus | null>(null)
  const conflictCustomPort = ref<number>(8081)
  const redetectDialog = ref(false)
  const redetectResult = ref<{
    binding: LocalBindingRuntime
    project: DiscoveredProject
    hostEnvs?: HostEnvironments
    items: RedetectItem[]
  } | null>(null)
  const exitDiagnoses = ref<Record<string, ExitDiagnosis | null>>({})
  const exitLogLines = ref<Record<string, string[]>>({})
  const supersededRuntimeIds = ref<Set<string>>(new Set())
  const redetectFeedback = ref('')
  const composeDepsByBinding = ref<Record<string, ComposeDepsInspectionResult>>({})
  const probedComposeBindingKeys = new Set<string>()
  const customizeDepsOpen = ref(false)
  const customizeDepsDraft = reactive({
    bindingId: '',
    composeFile: '',
    autoStart: true,
    selectedNames: [] as string[],
  })
  const startedInSessionIds = new Set<string>()
  const probedRuntimeIds = new Set<string>()
  const emptyLogProbeRetried = new Set<string>()
  const retryProbeTimers = new Set<number>()
  const logsOpen = ref(false)
  const logsTarget = ref<{ serviceName: string; runtimeId: string; status: string } | null>(null)
  const logsData = ref<RuntimeLogsResponse | null>(null)
  const logsLines = ref<RuntimeLogLine[]>([])
  const logsCursor = ref(0)
  const logsAutoRefresh = ref(true)
  const logsConsoleEl = ref<HTMLElement>()
  let timer: number | undefined
  let logsTimer: number | undefined
  let unmounted = false
  let loadSeq = 0
  let silentInFlight = 0
  let lastWorkspaceFingerprint = ''
  let logsSeq = 0
  let silentLogsInFlight = false

  const serviceDialog = ref(false)
  const editingService = ref<DevelopmentService>()
  const targetBindingId = ref('')
  const svcForm = reactive({
    name: '',
    service_kind: 'BACKEND' as ServiceKind,
    relative_root: '.',
    runtime_mode: 'python_script' as RuntimeMode,
    entrypoint: 'main.py',
    uvicorn_factory: false,
    uvicorn_reload: false,
    python_env_kind: 'host_default' as PythonEnvKind,
    python_venv_dir: '.venv',
    external_venv_path: '',
    conda_env_name: '',
    package_manager: 'npm' as 'npm' | 'pnpm' | 'yarn',
    script_name: 'dev',
    script_command: 'vite',
    port: 8000,
    bind_scope: 'local' as BindScopeKind,
    tailscale_ip: '',
    custom_bind_ip: '',
    extra_args_text: '',
    env_vars_text: '',
    probe_kind: 'HTTP' as 'NONE' | 'HTTP' | 'TCP',
    probe_path: '/health',
    probe_interval: 5,
    probe_timeout: 2,
  })

  const allItems = computed<Array<{ binding: LocalBindingRuntime; item: LocalServiceStatus }>>(() =>
    (workspace.value?.bindings ?? []).flatMap(binding =>
      binding.services.map(item => ({ binding, item })),
    ),
  )

  const frontendServices = computed(() => allItems.value.filter(x => x.item.service.service_kind === 'FRONTEND'))
  const backendServices = computed(() => allItems.value.filter(x => ['BACKEND', 'AGENT', 'WORKER'].includes(x.item.service.service_kind)))
  const externalDependencies = computed<ExternalDependencyHint[]>(() => {
    const seen = new Set<string>()
    const out: ExternalDependencyHint[] = []
    for (const b of workspace.value?.bindings ?? []) {
      const raw = (b.binding.local_stack_evidence_json as { external_dependencies?: ExternalDependencyHint[] } | null)?.external_dependencies
      if (!Array.isArray(raw)) continue
      for (const dep of raw) {
        if (dep?.name && !seen.has(dep.name.toLowerCase())) {
          seen.add(dep.name.toLowerCase())
          out.push(dep)
        }
      }
    }
    return out
  })

  function bindingEvidenceObj(b: LocalBindingRuntime): Record<string, unknown> {
    return (b.binding.local_stack_evidence_json as Record<string, unknown> | null) ?? {}
  }

  function bindingHasComposeCandidate(b: LocalBindingRuntime): boolean {
    const cached = composeDepsByBinding.value[b.binding.id]
    if (cached) return cached.has_compose
    if (b.binding.compose_deps_config_json != null) return true
    const ev = bindingEvidenceObj(b)
    if (ev.has_compose === true) return true
    const sigs = Array.isArray(ev.signals) ? ev.signals : []
    if (sigs.includes('HAS_DOCKER_COMPOSE')) return true
    const deps = Array.isArray(ev.external_dependencies) ? (ev.external_dependencies as ExternalDependencyHint[]) : []
    return deps.some(d => d?.kind === 'COMPOSE_SERVICE')
  }

  function bindingHasAnyDependencySignals(b: LocalBindingRuntime): boolean {
    if (bindingHasComposeCandidate(b)) return true
    const ev = bindingEvidenceObj(b)
    const deps = Array.isArray(ev.external_dependencies) ? ev.external_dependencies : []
    return deps.length > 0
  }

  const primaryDepsBinding = computed<LocalBindingRuntime | null>(() => {
    const list = workspace.value?.bindings ?? []
    return list.find(b => b.host_status === 'ONLINE' && !b.root_revoked_at && bindingHasAnyDependencySignals(b))
      ?? list.find(b => bindingHasAnyDependencySignals(b))
      ?? null
  })

  const primaryDepsInspection = computed<ComposeDepsInspectionResult | null>(() =>
    primaryDepsBinding.value ? (composeDepsByBinding.value[primaryDepsBinding.value.binding.id] ?? null) : null,
  )

  const showDepsBar = computed<boolean>(() => {
    if (primaryDepsInspection.value?.has_compose) return true
    if (primaryDepsInspection.value?.code_dependencies.length) return true
    if (primaryDepsBinding.value && bindingHasComposeCandidate(primaryDepsBinding.value)) return true
    return externalDependencies.value.length > 0
  })

  const isComposeDepsMode = computed<boolean>(() => {
    if (primaryDepsInspection.value) return primaryDepsInspection.value.has_compose
    return Boolean(primaryDepsBinding.value && bindingHasComposeCandidate(primaryDepsBinding.value))
  })

  const displayedComposeServices = computed<ComposeDepServiceStatus[]>(() => {
    const insp = primaryDepsInspection.value
    if (!insp?.has_compose) return []
    return insp.services.filter(s => s.selected)
  })

  const displayedCodeDependencies = computed<CodeDependencyProbeStatus[]>(() => {
    const insp = primaryDepsInspection.value
    if (insp && !insp.has_compose && insp.code_dependencies.length) {
      return insp.code_dependencies
    }
    return externalDependencies.value
      .filter(d => d.kind !== 'COMPOSE_SERVICE')
      .map(d => ({
        name: d.name,
        engine_kind: d.name.toLowerCase(),
        engine_label: d.name,
        source: d.source,
        default_port: null,
        runtime_status: 'NOT_RUNNING',
        runtime_detail: null,
      }))
  })

  const canStartComposeDeps = computed<boolean>(() => {
    const b = primaryDepsBinding.value
    const insp = primaryDepsInspection.value
    if (!b || props.isArchived || b.host_status !== 'ONLINE' || b.root_revoked_at) return false
    if (!insp) return bindingHasComposeCandidate(b)
    return insp.has_compose && insp.summary.selected_count > 0 && !insp.summary.all_selected_ready
  })

  const canStopComposeDeps = computed<boolean>(() => {
    const b = primaryDepsBinding.value
    const insp = primaryDepsInspection.value
    if (!b || props.isArchived || b.host_status !== 'ONLINE' || b.root_revoked_at || !insp?.has_compose) return false
    return insp.services.some(s => s.runtime_status === 'RUNNING_COMPOSE')
  })

  const primaryAutoStartEnabled = computed<boolean>(() =>
    primaryDepsBinding.value?.binding.compose_deps_config_json?.auto_start ?? true,
  )

  function bindingAutoStartEnabled(b: LocalBindingRuntime): boolean {
    return b.binding.compose_deps_config_json?.auto_start ?? true
  }

  function bindingForService(serviceId: string): LocalBindingRuntime | undefined {
    return allItems.value.find(entry => entry.item.service.id === serviceId)?.binding
  }

  function depTagType(svc: ComposeDepServiceStatus): 'success' | 'warning' | 'danger' | 'info' {
    if (svc.runtime_status === 'PORT_CONFLICT') return 'danger'
    if (svc.runtime_status === 'RUNNING_COMPOSE' || svc.runtime_status === 'SATISFIED_EXTERNAL') {
      return svc.warning_code ? 'warning' : 'success'
    }
    return 'info'
  }

  function depStatusShortLabel(svc: ComposeDepServiceStatus): string {
    if (svc.runtime_status === 'RUNNING_COMPOSE') return t('RUNNING')
    if (svc.runtime_status === 'SATISFIED_EXTERNAL') return t('External Ready')
    if (svc.runtime_status === 'PORT_CONFLICT') return t('Port Conflict')
    if (svc.runtime_status === 'DOCKER_UNAVAILABLE') return t('Docker Stopped')
    return t('STOPPED')
  }

  function composeRoleLabel(role: ComposeServiceRole): string {
    if (role === 'INFRA') return t('Infra')
    if (role === 'DEV_TOOL') return t('Dev Tool')
    if (role === 'GATEWAY') return t('Gateway Proxy')
    if (role === 'INIT_JOB') return t('One-Shot Job')
    if (role === 'APP') return t('App')
    return t('Custom Service')
  }

  function composeReasonLabel(code: string): string {
    const map: Record<string, string> = {
      KNOWN_INFRA_IMAGE: t('Matched infrastructure image'),
      PORT_AND_VOLUME_SIGNATURE: t('Matched canonical port & data volume'),
      APP_DEPENDS_ON_TARGET: t('Declared in app depends_on'),
      SERVICE_ENGINE_ALIAS: t('Matched middleware service alias'),
      LABEL_INFRA: t('Explicit aof.dev.role label'),
      LABEL_DEV_TOOL: t('Explicit aof.dev.role label'),
      LABEL_SKIP: t('Explicit aof.dev.role label'),
      DEV_ADMIN_UI: t('Dev admin UI (opt-in)'),
      HAS_BUILD_DIRECTIVE: t('Has build directive (local app code)'),
      CONFLICTS_LOCAL_SERVICE_PORT: t('Conflicts with local service port'),
      APP_GATEWAY_PROXY: t('Reverse-proxy gateway'),
      ONE_SHOT_JOB: t('One-shot migration / init job'),
      UNCLASSIFIED_SERVICE: t('Unclassified custom image (opt-in)'),
    }
    return map[code] ?? code
  }

  async function awaitHostCommand(initial: HostCommand, timeoutMs = 95_000): Promise<HostCommand> {
    let current = initial
    const deadline = Date.now() + timeoutMs
    while (['PENDING', 'CLAIMED'].includes(current.status) && Date.now() < deadline) {
      await sleep(350)
      current = await api.json<HostCommand>(`/local-workspace/commands/${encodeURIComponent(initial.id)}`)
    }
    if (current.status !== 'SUCCEEDED' || !current.result_json) {
      throw new ApiError(
        409,
        current.error_code ?? 'COMMAND_FAILED',
        current.error_code ?? 'Host command did not finish in time',
      )
    }
    return current
  }

  async function inspectBindingComposeDeps(
    b: LocalBindingRuntime,
    opts: { silent?: boolean; composeFile?: string | null; selectedServices?: string[] | null } = {},
  ): Promise<ComposeDepsInspectionResult | null> {
    if (unmounted || b.host_status !== 'ONLINE' || b.root_revoked_at) return null
    const exec = async () => {
      const body: Record<string, unknown> = {}
      if (opts.composeFile !== undefined && opts.composeFile !== null) body.compose_file = opts.composeFile
      if (opts.selectedServices !== undefined && opts.selectedServices !== null) body.selected_services = opts.selectedServices
      const cmd = await api.json<HostCommand>(
        `/local-workspace/bindings/${encodeURIComponent(b.binding.id)}/compose-deps/inspect`,
        { method: 'POST', body },
      )
      const done = await awaitHostCommand(cmd, 20_000)
      const res = done.result_json as unknown as ComposeDepsInspectionResult
      if (res && typeof res.has_compose === 'boolean') {
        composeDepsByBinding.value = { ...composeDepsByBinding.value, [b.binding.id]: res }
        return res
      }
      return null
    }
    if (opts.silent) {
      return exec().catch(() => null)
    }
    let out: ComposeDepsInspectionResult | null = null
    await depsInspecting.run(async () => { out = await exec() })
    return out
  }

  function maybeProbeWorkspaceDependencies(ws: ProjectLocalWorkspace) {
    if (unmounted) return
    for (const b of ws.bindings) {
      if (b.host_status !== 'ONLINE' || b.root_revoked_at || !bindingHasAnyDependencySignals(b)) continue
      const key = `${b.binding.id}:${b.binding.version_no}`
      if (probedComposeBindingKeys.has(key)) continue
      probedComposeBindingKeys.add(key)
      void inspectBindingComposeDeps(b, { silent: true })
    }
  }

  async function ensureComposeDepsReadyBeforeStart(b: LocalBindingRuntime | undefined): Promise<void> {
    if (!b || props.isArchived || b.host_status !== 'ONLINE' || b.root_revoked_at) return
    if (!bindingAutoStartEnabled(b) || !bindingHasComposeCandidate(b)) return
    const cached = composeDepsByBinding.value[b.binding.id]
    if (cached && (!cached.has_compose || cached.summary.selected_count === 0 || cached.summary.all_selected_ready)) {
      return
    }
    const cmd = await api.json<HostCommand>(
      `/local-workspace/bindings/${encodeURIComponent(b.binding.id)}/compose-deps/start`,
      { method: 'POST', idempotencyKey: freshKey('auto-start-deps'), body: {} },
    )
    const done = await awaitHostCommand(cmd, 95_000)
    const res = done.result_json as unknown as ComposeDepsActionResult
    if (res?.inspection) {
      composeDepsByBinding.value = { ...composeDepsByBinding.value, [b.binding.id]: res.inspection }
    }
  }

  async function startComposeDepsManual() {
    const b = primaryDepsBinding.value
    if (!b) return
    redetectFeedback.value = ''
    await depsActing.run(async () => {
      const cmd = await api.json<HostCommand>(
        `/local-workspace/bindings/${encodeURIComponent(b.binding.id)}/compose-deps/start`,
        { method: 'POST', idempotencyKey: freshKey('start-deps'), body: {} },
      )
      const done = await awaitHostCommand(cmd, 95_000)
      const res = done.result_json as unknown as ComposeDepsActionResult
      if (res?.inspection) {
        composeDepsByBinding.value = { ...composeDepsByBinding.value, [b.binding.id]: res.inspection }
      }
      const started = res?.started_services ?? []
      const ready = [...(res?.already_running_services ?? []), ...(res?.skipped_external_services ?? [])]
      if (started.length) {
        redetectFeedback.value = t('Started dependencies: {items}.').replace('{items}', started.join(', '))
      } else if (ready.length) {
        redetectFeedback.value = t('All selected dependencies are already ready ({items}).').replace('{items}', ready.join(', '))
      }
    })
  }

  async function stopComposeDepsManual() {
    const b = primaryDepsBinding.value
    if (!b) return
    redetectFeedback.value = ''
    await depsActing.run(async () => {
      const insp = composeDepsByBinding.value[b.binding.id]
      const runningNames = insp?.services.filter(s => s.runtime_status === 'RUNNING_COMPOSE').map(s => s.name)
      const cmd = await api.json<HostCommand>(
        `/local-workspace/bindings/${encodeURIComponent(b.binding.id)}/compose-deps/stop`,
        {
          method: 'POST',
          idempotencyKey: freshKey('stop-deps'),
          body: runningNames?.length ? { services: runningNames } : {},
        },
      )
      const done = await awaitHostCommand(cmd, 60_000)
      const res = done.result_json as unknown as ComposeDepsActionResult
      if (res?.inspection) {
        composeDepsByBinding.value = { ...composeDepsByBinding.value, [b.binding.id]: res.inspection }
      }
      const stopped = res?.stopped_services ?? []
      if (stopped.length) {
        redetectFeedback.value = t('Stopped dependency containers: {items}.').replace('{items}', stopped.join(', '))
      }
    })
  }

  async function toggleAutoStartDeps(nextVal: boolean) {
    const b = primaryDepsBinding.value
    if (!b || props.isArchived) return
    await savingDepsConfig.run(async () => {
      const prev = b.binding.compose_deps_config_json
      await api.json(`/local-workspace/bindings/${encodeURIComponent(b.binding.id)}/compose-deps-config`, {
        method: 'PATCH',
        body: {
          version_no: b.binding.version_no,
          auto_start: nextVal,
          compose_file: prev?.compose_file ?? null,
          selected_services: prev?.selected_services ?? null,
        },
      })
      await load(true)
    })
  }

  async function openCustomizeComposeDeps() {
    const b = primaryDepsBinding.value
    if (!b) return
    let insp: ComposeDepsInspectionResult | null = composeDepsByBinding.value[b.binding.id] ?? null
    if (!insp) {
      insp = await inspectBindingComposeDeps(b, { silent: false })
    }
    if (!insp) return
    customizeDepsDraft.bindingId = b.binding.id
    customizeDepsDraft.composeFile = insp.compose_file ?? ''
    customizeDepsDraft.autoStart = bindingAutoStartEnabled(b)
    customizeDepsDraft.selectedNames = insp.services.filter(s => s.selected).map(s => s.name)
    savingDepsConfig.error.value = undefined
    customizeDepsOpen.value = true
  }

  const customizeDialogInspection = computed<ComposeDepsInspectionResult | null>(() =>
    customizeDepsDraft.bindingId ? (composeDepsByBinding.value[customizeDepsDraft.bindingId] ?? null) : null,
  )

  function isDraftDepSelected(name: string): boolean {
    return customizeDepsDraft.selectedNames.includes(name)
  }

  function setDraftDepSelected(name: string, checked: boolean) {
    const has = customizeDepsDraft.selectedNames.includes(name)
    if (checked && !has) customizeDepsDraft.selectedNames.push(name)
    else if (!checked && has) {
      customizeDepsDraft.selectedNames = customizeDepsDraft.selectedNames.filter(n => n !== name)
    }
  }

  function resetDraftDepsToDefaults() {
    const insp = customizeDialogInspection.value
    if (!insp) return
    customizeDepsDraft.selectedNames = insp.services.filter(s => s.default_selected).map(s => s.name)
  }

  async function onCustomizeComposeFileChange(file: string) {
    const b = workspace.value?.bindings.find(x => x.binding.id === customizeDepsDraft.bindingId)
    if (!b || !file) return
    const insp = await inspectBindingComposeDeps(b, { silent: false, composeFile: file })
    if (insp) {
      customizeDepsDraft.selectedNames = insp.services.filter(s => s.default_selected).map(s => s.name)
    }
  }

  async function saveCustomizeComposeDeps() {
    const b = workspace.value?.bindings.find(x => x.binding.id === customizeDepsDraft.bindingId)
    if (!b) return
    await savingDepsConfig.run(async () => {
      await api.json(`/local-workspace/bindings/${encodeURIComponent(b.binding.id)}/compose-deps-config`, {
        method: 'PATCH',
        body: {
          version_no: b.binding.version_no,
          auto_start: customizeDepsDraft.autoStart,
          compose_file: customizeDepsDraft.composeFile || null,
          selected_services: [...customizeDepsDraft.selectedNames],
        },
      })
      customizeDepsOpen.value = false
      await load(true)
      const latest = workspace.value?.bindings.find(x => x.binding.id === b.binding.id) ?? b
      await inspectBindingComposeDeps(latest, { silent: true })
    })
  }
  const knownCondaEnvs = computed<string[]>(() => {
    const names = new Set<string>()
    for (const b of workspace.value?.bindings ?? []) {
      const envs = (b.binding.local_stack_evidence_json as { host_environments?: HostEnvironments } | null)?.host_environments
      for (const n of envs?.conda_envs ?? []) names.add(n)
    }
    return [...names].sort()
  })
  const knownTailscaleIps = computed<string[]>(() => {
    const ips = new Set<string>()
    for (const b of workspace.value?.bindings ?? []) {
      const net = (b.binding.local_stack_evidence_json as { host_environments?: HostEnvironments } | null)?.host_environments?.network_addresses
      for (const ip of net?.tailscale_ips ?? []) ips.add(ip)
    }
    return [...ips]
  })
  const knownLanIps = computed<string[]>(() => {
    const ips = new Set<string>()
    for (const b of workspace.value?.bindings ?? []) {
      const net = (b.binding.local_stack_evidence_json as { host_environments?: HostEnvironments } | null)?.host_environments?.network_addresses
      for (const ip of net?.lan_ips ?? []) ips.add(ip)
    }
    return [...ips]
  })
  const detectedProjectVenvs = computed<PythonEnvSpec[]>(() => {
    const seen = new Set<string>()
    const out: PythonEnvSpec[] = []
    for (const b of workspace.value?.bindings ?? []) {
      const raw = (b.binding.local_stack_evidence_json as { python_envs_detected?: PythonEnvSpec[] } | null)?.python_envs_detected
      if (!Array.isArray(raw)) continue
      for (const env of raw) {
        if (env?.kind === 'project_venv' && env.relative_dir && !seen.has(env.relative_dir)) {
          seen.add(env.relative_dir)
          out.push(env)
        }
      }
    }
    return out
  })
  const canRedetect = computed(() =>
    !props.isArchived && (workspace.value?.bindings ?? []).some(b => b.host_status === 'ONLINE' && !b.root_revoked_at),
  )

  const hasUnconfirmedServices = computed(() =>
    allItems.value.some(({ item }) => !item.service.confirmed_at),
  )
  const hasActiveOrTransitioning = computed(() =>
    allItems.value.some(({ item }) => ['STARTING', 'RUNNING', 'STOPPING'].includes(item.latest_runtime?.status ?? '')),
  )
  const canStartAny = computed(() =>
    !props.isArchived && allItems.value.some(({ binding, item }) =>
      binding.host_status === 'ONLINE' && !binding.root_revoked_at && item.service.confirmed_at && !isLive(item.latest_runtime),
    ),
  )
  const canStopAny = computed(() => allItems.value.some(({ item }) => isLive(item.latest_runtime)))

  function isLive(rt: DevelopmentRuntime | null): boolean {
    return !!rt && ['STARTING', 'RUNNING', 'STOPPING', 'UNKNOWN'].includes(rt.status)
  }

  function displayRelPath(bindingRel: string, serviceRel: string): string {
    const b = bindingRel === '.' ? '' : bindingRel
    const s = serviceRel === '.' ? '' : serviceRel
    if (!b && !s) return '.'
    if (!b) return s
    if (!s) return b
    return `${b}/${s}`
  }

  function commandLabel(lp: LaunchProfile): string {
    const extra = lp.extra_args?.length ? ` ${lp.extra_args.join(' ')}` : ''
    if (lp.kind === 'package_script') {
      return `${lp.executable} run ${lp.script_name ?? 'dev'}${extra}`
    }
    const args = (lp.args ?? []).join(' ')
    const reloadTag = lp.reload ? ' --reload' : ''
    if (lp.python_env && lp.python_env.kind !== 'host_default') {
      const tag = lp.python_env.kind === 'project_venv'
        ? lp.python_env.relative_dir
        : lp.python_env.kind === 'external_venv'
          ? lp.python_env.venv_path
          : lp.python_env.kind === 'conda'
            ? `conda:${lp.python_env.env_name}`
            : lp.python_env.kind
      return `[${tag}] ${lp.executable} ${args}${reloadTag}${extra}`
    }
    return `${lp.executable} ${args}${reloadTag}${extra}`
  }

  function bindScopeBadge(lp: LaunchProfile): string | null {
    const addr = (lp.bind_address || '127.0.0.1').trim()
    if (!addr || addr === '127.0.0.1' || addr === '::1') return null
    if (addr === '0.0.0.0' || addr === '::') return t('LAN (0.0.0.0)')
    if (knownTailscaleIps.value.includes(addr) || /^100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\./.test(addr)) {
      return `${t('Tailscale')} ${addr}`
    }
    return addr
  }

  function endpointFor(item: LocalServiceStatus): string | null {
    const lease = item.latest_runtime?.port_lease
    if (!lease || item.latest_runtime?.status !== 'RUNNING') return null
    const rawHost = lease.bind_address === '0.0.0.0' ? '127.0.0.1' : lease.bind_address === '::' ? '::1' : lease.bind_address
    const host = rawHost.includes(':') ? `[${rawHost}]` : rawHost
    return `http://${host}:${lease.port}`
  }

  function extraEndpointsFor(item: LocalServiceStatus): Array<{ label: string; url: string }> {
    const lease = item.latest_runtime?.port_lease
    if (!lease || item.latest_runtime?.status !== 'RUNNING') return []
    if (lease.bind_address !== '0.0.0.0' && lease.bind_address !== '::') return []
    const out: Array<{ label: string; url: string }> = []
    if (knownTailscaleIps.value[0]) {
      out.push({ label: t('Tailscale'), url: `http://${knownTailscaleIps.value[0]}:${lease.port}` })
    }
    if (knownLanIps.value[0]) {
      out.push({ label: t('LAN'), url: `http://${knownLanIps.value[0]}:${lease.port}` })
    }
    return out
  }

  function resolvedFormBindAddress(): string {
    if (svcForm.bind_scope === 'local') return '127.0.0.1'
    if (svcForm.bind_scope === 'lan') return '0.0.0.0'
    if (svcForm.bind_scope === 'tailscale') {
      return (svcForm.tailscale_ip || knownTailscaleIps.value[0] || '').trim()
    }
    return svcForm.custom_bind_ip.trim()
  }

  const formCommandPreview = computed(() => {
    const port = Number(svcForm.port) || 8000
    const host = resolvedFormBindAddress() || '127.0.0.1'
    const extra = svcForm.extra_args_text.trim() ? ` ${svcForm.extra_args_text.trim()}` : ''
    if (svcForm.runtime_mode === 'package_script') {
      return `${svcForm.package_manager} run ${svcForm.script_name || 'dev'} (--host ${host} --port ${port})${extra}`
    }
    if (svcForm.runtime_mode === 'node_script') {
      return `node ${svcForm.entrypoint || 'index.js'}${extra}`
    }
    const envPrefix = svcForm.python_env_kind === 'project_venv'
      ? `[${svcForm.python_venv_dir || '.venv'}] `
      : svcForm.python_env_kind === 'external_venv'
        ? `[${svcForm.external_venv_path || 'external_venv'}] `
        : svcForm.python_env_kind === 'conda'
          ? `[conda:${svcForm.conda_env_name || '...'}] `
          : svcForm.python_env_kind === 'uv'
            ? '[uv] '
            : ''
    if (svcForm.runtime_mode === 'uvicorn') {
      const factory = svcForm.uvicorn_factory ? ' --factory' : ''
      const reload = svcForm.uvicorn_reload ? ' --reload' : ''
      return `${envPrefix}python -m uvicorn ${svcForm.entrypoint || 'main:app'}${factory} --host ${host} --port ${port}${reload}${extra}`
    }
    if (svcForm.runtime_mode === 'python_module') {
      return `${envPrefix}python -m ${svcForm.entrypoint || 'app'}${extra}`
    }
    return `${envPrefix}python ${svcForm.entrypoint || 'main.py'}${extra}`
  })

  function failureTitle(reason?: string | null): string {
    const formatted = formatFailureReason(reason)
    if (!formatted) return ''
    return formatted.detail ? `${formatted.title}：${formatted.detail}` : formatted.title
  }

  function failureCode(reason?: string | null): string | undefined {
    return formatFailureReason(reason)?.code
  }

  function markServiceConfigUpdated(serviceId: string) {
    const entry = allItems.value.find(e => e.item.service.id === serviceId)
    const rtId = entry?.item.latest_runtime?.id
    if (rtId) {
      const next = new Set(supersededRuntimeIds.value)
      next.add(rtId)
      supersededRuntimeIds.value = next
    }
    if (exitDiagnoses.value[serviceId]) {
      exitDiagnoses.value = { ...exitDiagnoses.value, [serviceId]: null }
    }
  }

  function isFailureSuperseded(item: LocalServiceStatus): boolean {
    return isRuntimeFailureSuperseded(item.service, item.latest_runtime, supersededRuntimeIds.value)
  }

  function hasActiveFailure(item: LocalServiceStatus): boolean {
    return Boolean(item.latest_runtime?.failure_reason) && !isFailureSuperseded(item)
  }

  function diagnosisSummaryText(diag: ExitDiagnosis): string {
    if (diag.action === 'SWITCH_PROJECT_VENV') {
      return t('Last run exited with missing Python package "{pkg}". Project virtualenv "{venv}" is available locally.')
        .replace('{pkg}', diag.moduleName ?? '')
        .replace('{venv}', diag.suggestedVenvDir ?? '.venv')
    }
    if (diag.kind === 'MISSING_MODULE') {
      return t('Last run exited with missing Python package "{pkg}". Install it in the selected environment, switch Python Environment under Configure, or run AI Root-Cause Diagnosis.')
        .replace('{pkg}', diag.moduleName ?? '')
    }
    if (diag.kind === 'DEPENDENCY_REFUSED') {
      return diag.dependencyHint
        ? t('Last run could not connect to external dependency {dep}. Start that dependency first (e.g. docker compose up -d) and retry.').replace('{dep}', diag.dependencyHint)
        : t('Last run hit a connection refused error to an external dependency (DB/Redis/broker). Start required dependencies first and retry.')
    }
    if (diag.kind === 'MISSING_ENV_VAR') {
      return t('Last run failed because required environment variable "{name}" is missing. Add it to .env or Launch Env Vars under Configure.')
        .replace('{name}', diag.envVarName ?? '')
    }
    if (diag.kind === 'RELATIVE_IMPORT') {
      return t('Last run failed with a relative import error when launched as a bare script. Switch to Uvicorn or python -m mode under Configure, or run AI Root-Cause Diagnosis.')
    }
    return t('Port appears to be already in use.')
  }

  function openRuntimeTroubleshoot(binding: LocalBindingRuntime, item: LocalServiceStatus, auto = false) {
    const rt = item.latest_runtime
    if (!rt?.failure_reason) return
    const fmt = formatFailureReason(rt.failure_reason)
    const diag = exitDiagnoses.value[item.service.id]
    const cause = diag ? diagnosisSummaryText(diag) : (fmt?.cause ?? t('The service process exited unexpectedly during startup.'))
    const steps = [...(fmt?.steps ?? [])]
    if (diag?.kind === 'MISSING_MODULE' && diag.moduleName) {
      steps.unshift(t('Install "{pkg}" in the active Python environment or switch Python Environment in Configure.').replace('{pkg}', diag.moduleName))
    } else if (diag?.kind === 'DEPENDENCY_REFUSED') {
      steps.unshift(t('Start external dependencies (such as PostgreSQL, Redis, or Docker Compose services) before starting this backend.'))
    } else if (diag?.kind === 'MISSING_ENV_VAR' && diag.envVarName) {
      steps.unshift(t('Set "{name}" in your local .env file or Service Configure -> Advanced Options -> Environment Variables.').replace('{name}', diag.envVarName))
    }
    const lp = item.service.launch_profile_json
    openTroubleshoot(
      {
        key: `runtime:${rt.id}:${rt.failure_reason}`,
        title: `${item.service.name}: ${fmt?.title ?? rt.failure_reason}`,
        detail: fmt?.detail,
        code: fmt?.code ?? rt.failure_reason,
        cause,
        steps,
        copyCommands: diag?.copyCommands,
        quickAction: fmt?.quickAction,
        source: 'local_runtime',
        projectId: props.projectId,
        context: {
          service_name: item.service.name,
          service_kind: item.service.service_kind,
          relative_root: item.service.relative_root,
          port: lp.port,
          executable: lp.executable,
          args: lp.args ?? (lp.script_name ? [lp.script_name] : []),
          python_env_kind: lp.python_env?.kind ?? 'host_default',
          health_probe: item.service.health_probe_json?.kind ?? 'NONE',
          external_dependencies: externalDependencies.value.map(d => d.name),
          binding_relative_path: binding.binding.relative_path,
        },
        logLines: exitLogLines.value[item.service.id] ?? [],
        canAiDiagnose: true,
      },
      { auto },
    )
  }

  const hostOfflineTitle = computed(() => formatErrorCode('HOST_UNAVAILABLE')?.title ?? t('Host offline'))

  function unhealthyProbeHint(item: LocalServiceStatus): string {
    const probe = item.service.health_probe_json
    const target = probe?.kind === 'HTTP' ? `HTTP ${probe.path ?? '/health'}` : (probe?.kind ?? 'TCP')
    return t('Process is running, but the health check ({target}) failed. If your app has no such endpoint, stop the service and update the probe path or switch to TCP under Configure -> Advanced Options.')
      .replace('{target}', target)
  }

  function load(silent = false, fromTimer = false) {
    if (unmounted) return Promise.resolve()
    if (fromTimer && (silentInFlight > 0 || loading.busy.value)) return Promise.resolve()
    const seq = ++loadSeq
    const run = async () => {
      const result = await api.json<ProjectLocalWorkspace>(
        `/local-workspace/projects/${encodeURIComponent(props.projectId)}/workspace`,
      )
      if (unmounted || seq !== loadSeq) return
      const hasUnknown = result.bindings.some(b =>
        b.services.some(s => s.latest_runtime?.status === 'UNKNOWN'),
      )
      if (hasUnknown && !roleChecked) {
        roleChecked = true
        const me = await api.json<{ role?: string }>('/auth/me').catch(() => null)
        if (unmounted || seq !== loadSeq) return
        if (me?.role) userRole.value = me.role
      }
      const fingerprint = JSON.stringify(result)
      if (silent && workspace.value && fingerprint === lastWorkspaceFingerprint) {
        return
      }
      lastWorkspaceFingerprint = fingerprint
      workspace.value = result
      emit('loaded', result)
      void probeExitedRuntimes(result)
      maybeProbeWorkspaceDependencies(result)
    }
    if (silent) {
      silentInFlight += 1
      return run()
        .catch(() => {})
        .finally(() => { silentInFlight = Math.max(0, silentInFlight - 1) })
    }
    return loading.run(run)
  }

  async function probeExitedRuntimes(ws: ProjectLocalWorkspace) {
    if (unmounted || !ws.local_runtime_logs_enabled) return
    for (const b of ws.bindings) {
      if (unmounted) return
      const venvs = ((b.binding.local_stack_evidence_json as { python_envs_detected?: PythonEnvSpec[] } | null)?.python_envs_detected ?? [])
      for (const item of b.services) {
        if (unmounted) return
        const rt = item.latest_runtime
        if (!rt || rt.failure_reason !== 'PROCESS_EXITED_NONZERO' || isFailureSuperseded(item)) {
          if (exitDiagnoses.value[item.service.id]) {
            exitDiagnoses.value = { ...exitDiagnoses.value, [item.service.id]: null }
          }
          continue
        }
        if (probedRuntimeIds.has(rt.id)) continue
        probedRuntimeIds.add(rt.id)
        try {
          const res = await api.json<RuntimeLogsResponse>(
            `/local-workspace/runtimes/${encodeURIComponent(rt.id)}/logs?tail=80`,
          )
          if (unmounted) return
          if (res.lines.length === 0 && !emptyLogProbeRetried.has(rt.id)) {
            emptyLogProbeRetried.add(rt.id)
            probedRuntimeIds.delete(rt.id)
            const retryId = window.setTimeout(() => {
              retryProbeTimers.delete(retryId)
              if (!unmounted && workspace.value) void probeExitedRuntimes(workspace.value)
            }, 1200)
            retryProbeTimers.add(retryId)
            continue
          }
          exitLogLines.value = { ...exitLogLines.value, [item.service.id]: res.lines.map(l => l.text) }
          const diag = diagnoseExitLogs(res.lines, item.service, venvs)
          exitDiagnoses.value = { ...exitDiagnoses.value, [item.service.id]: diag }
          if (startedInSessionIds.has(item.service.id)) {
            openRuntimeTroubleshoot(b, item, true)
          }
        } catch {
          // Allow retry if transient fetch failed; never block workspace rendering.
          probedRuntimeIds.delete(rt.id)
        }
      }
    }
  }

  function syncTimer() {
    if (timer !== undefined) {
      window.clearInterval(timer)
      timer = undefined
    }
    if (!unmounted && hasActiveOrTransitioning.value) {
      timer = window.setInterval(() => { void load(true, true) }, 2000)
    }
  }

  function stopLogsTimer() {
    if (logsTimer !== undefined) {
      window.clearInterval(logsTimer)
      logsTimer = undefined
    }
  }

  function syncLogsTimer() {
    stopLogsTimer()
    if (unmounted) return
    const activeStatus = logsData.value?.status ?? logsTarget.value?.status ?? ''
    if (logsOpen.value && logsAutoRefresh.value && ['STARTING', 'RUNNING', 'STOPPING', 'UNKNOWN'].includes(activeStatus)) {
      logsTimer = window.setInterval(() => { void fetchRuntimeLogs(true, true) }, 2000)
    }
  }

  function isLogsNearBottom(): boolean {
    const el = logsConsoleEl.value
    if (!el) return true
    return el.scrollHeight - el.scrollTop - el.clientHeight <= 48
  }

  function fetchRuntimeLogs(incremental = false, silent = false) {
    const target = logsTarget.value
    if (!target || unmounted) return Promise.resolve()
    if (silent && (silentLogsInFlight || logsLoading.busy.value)) return Promise.resolve()
    const seq = ++logsSeq
    const run = async () => {
      const useCursor = incremental && logsCursor.value > 0
      const query = useCursor
        ? `?cursor=${encodeURIComponent(String(logsCursor.value))}&limit=200`
        : '?tail=200'
      const res = await api.json<RuntimeLogsResponse>(
        `/local-workspace/runtimes/${encodeURIComponent(target.runtimeId)}/logs${query}`,
      )
      if (unmounted || seq !== logsSeq || logsTarget.value?.runtimeId !== target.runtimeId) return
      const shouldScroll = !useCursor || isLogsNearBottom()
      logsData.value = res
      logsTarget.value.status = res.status
      let appended = false
      if (useCursor) {
        if (res.lines.length > 0) {
          const merged = [...logsLines.value, ...res.lines]
          const cap = res.max_lines || 500
          logsLines.value = merged.length > cap ? merged.slice(-cap) : merged
          appended = true
        }
      } else {
        logsLines.value = res.lines
        appended = res.lines.length > 0
      }
      logsCursor.value = res.next_cursor
      syncLogsTimer()
      if (appended && shouldScroll) {
        await nextTick()
        if (!unmounted && logsConsoleEl.value) {
          logsConsoleEl.value.scrollTop = logsConsoleEl.value.scrollHeight
        }
      }
    }
    if (silent) {
      silentLogsInFlight = true
      return run()
        .catch(() => {})
        .finally(() => { silentLogsInFlight = false })
    }
    return logsLoading.run(run)
  }

  function openLogs(item: LocalServiceStatus) {
    const rt = item.latest_runtime
    if (!rt) return
    logsTarget.value = { serviceName: item.service.name, runtimeId: rt.id, status: rt.status }
    logsData.value = null
    logsLines.value = []
    logsCursor.value = 0
    logsLoading.error.value = undefined
    logsOpen.value = true
    void fetchRuntimeLogs(false, false)
  }

  function closeLogs() {
    logsOpen.value = false
    stopLogsTimer()
  }

  watch([logsOpen, logsAutoRefresh], () => syncLogsTimer())
  watch(hasActiveOrTransitioning, () => syncTimer())
  onMounted(() => { void load().then(syncTimer) })
  onUnmounted(() => {
    unmounted = true
    if (timer !== undefined) {
      window.clearInterval(timer)
      timer = undefined
    }
    for (const id of retryProbeTimers) window.clearTimeout(id)
    retryProbeTimers.clear()
    stopLogsTimer()
  })
  const isUnmounted = () => unmounted

  function freshKey(prefix: string) {
    return `${prefix}-${crypto.randomUUID()}`
  }

  function sleep(ms: number) {
    return new Promise(resolve => window.setTimeout(resolve, ms))
  }

  return {
    isUnmounted,
    api,
    loading,
    acting,
    saving,
    checkingPorts,
    logsLoading,
    redetecting,
    applyingRedetect,
    depsActing,
    depsInspecting,
    savingDepsConfig,
    workspace,
    userRole,
    canForceRelease,
    forceReleaseTarget,
    forceReleaseOpen,
    forceReleaseDraft,
    busyServiceId,
    contextOpen,
    unbinding,
    portStatusByPort,
    showAdvancedConfig,
    conflictDialog,
    conflictTarget,
    conflictCustomPort,
    redetectDialog,
    redetectResult,
    exitDiagnoses,
    exitLogLines,
    supersededRuntimeIds,
    redetectFeedback,
    composeDepsByBinding,
    probedComposeBindingKeys,
    customizeDepsOpen,
    customizeDepsDraft,
    startedInSessionIds,
    probedRuntimeIds,
    emptyLogProbeRetried,
    retryProbeTimers,
    logsOpen,
    logsTarget,
    logsData,
    logsLines,
    logsCursor,
    logsAutoRefresh,
    logsConsoleEl,
    serviceDialog,
    editingService,
    targetBindingId,
    svcForm,
    allItems,
    frontendServices,
    backendServices,
    externalDependencies,
    bindingEvidenceObj,
    bindingHasComposeCandidate,
    bindingHasAnyDependencySignals,
    primaryDepsBinding,
    primaryDepsInspection,
    showDepsBar,
    isComposeDepsMode,
    displayedComposeServices,
    displayedCodeDependencies,
    canStartComposeDeps,
    canStopComposeDeps,
    primaryAutoStartEnabled,
    bindingAutoStartEnabled,
    bindingForService,
    depTagType,
    depStatusShortLabel,
    composeRoleLabel,
    composeReasonLabel,
    awaitHostCommand,
    inspectBindingComposeDeps,
    maybeProbeWorkspaceDependencies,
    ensureComposeDepsReadyBeforeStart,
    startComposeDepsManual,
    stopComposeDepsManual,
    toggleAutoStartDeps,
    openCustomizeComposeDeps,
    customizeDialogInspection,
    isDraftDepSelected,
    setDraftDepSelected,
    resetDraftDepsToDefaults,
    onCustomizeComposeFileChange,
    saveCustomizeComposeDeps,
    knownCondaEnvs,
    knownTailscaleIps,
    knownLanIps,
    detectedProjectVenvs,
    canRedetect,
    hasUnconfirmedServices,
    hasActiveOrTransitioning,
    canStartAny,
    canStopAny,
    isLive,
    displayRelPath,
    commandLabel,
    bindScopeBadge,
    endpointFor,
    extraEndpointsFor,
    resolvedFormBindAddress,
    formCommandPreview,
    failureTitle,
    failureCode,
    markServiceConfigUpdated,
    isFailureSuperseded,
    hasActiveFailure,
    diagnosisSummaryText,
    openRuntimeTroubleshoot,
    hostOfflineTitle,
    unhealthyProbeHint,
    load,
    probeExitedRuntimes,
    syncTimer,
    stopLogsTimer,
    syncLogsTimer,
    isLogsNearBottom,
    fetchRuntimeLogs,
    openLogs,
    closeLogs,
    freshKey,
    sleep,
  }
}
