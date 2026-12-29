<script setup lang="ts">
import { ElInputNumber } from 'element-plus'
import { computed, nextTick, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import {
  Activity, AlertTriangle, Archive, ArrowRight, CheckCircle2, ChevronDown, ChevronUp, Container,
  ExternalLink, FileCode2, Globe, Laptop, MoreHorizontal, Play, Plus, Radar, RefreshCw, RotateCw,
  Settings, Sparkles, Square, Terminal, Trash2, Unlink, Wrench,
} from 'lucide-vue-next'
import { ApiError, useApi } from '../api'
import { useAction } from '../async'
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
} from '../contracts'
import { desktopPickFolder, isDesktopRuntime } from '../desktop'
import { formatErrorCode, formatFailureReason } from '../errorFormat'
import { t, time } from '../i18n'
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
} from '../localDiagnostics'
import { sha256Hex } from '../sha256'
import { openTroubleshoot } from '../troubleshoot'
import Failure from './Failure.vue'
import ProjectContextDrawer from './ProjectContextDrawer.vue'
import Status from './Status.vue'

type RuntimeMode = 'python_script' | 'python_module' | 'uvicorn' | 'node_script' | 'package_script'
type PythonEnvKind = 'host_default' | 'project_venv' | 'external_venv' | 'conda' | 'uv'

const props = defineProps<{ projectId: string; isArchived?: boolean; showSnapshotCta?: boolean }>()
const emit = defineEmits<{
  (event: 'loaded', workspace: ProjectLocalWorkspace): void
  (event: 'snapshot-run-ci'): void
  (event: 'open-readiness'): void
}>()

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
interface RedetectItem {
  discovered: DiscoveredService
  existing?: DevelopmentService
  selected: boolean
  blockedLive: boolean
}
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

function freshKey(prefix: string) {
  return `${prefix}-${crypto.randomUUID()}`
}

function sleep(ms: number) {
  return new Promise(resolve => window.setTimeout(resolve, ms))
}

function inferPortOverride(item: LocalServiceStatus): PortOverrideCapability {
  if (item.port_override) return item.port_override
  const lp = item.service.launch_profile_json
  const downstream = ['BACKEND', 'FULLSTACK', 'AGENT'].includes(item.service.service_kind)
  if (lp.kind === 'package_script') {
    const cmd = (lp.script_command ?? '').trim()
    const tokens = cmd.split(/\s+/)
    const isKnown = tokens[0] === 'vite'
      || (tokens[0] === 'vue-cli-service' && tokens[1] === 'serve')
      || (tokens[0] === 'next' && tokens[1] === 'dev')
    if (isKnown && !/[&|;<>`]/.test(cmd)) {
      const hasExplicit = tokens.some(tok => tok === '--port' || tok === '-p' || tok.startsWith('--port=') || tok.startsWith('-p='))
      if (hasExplicit) {
        return { mode: 'UNSUPPORTED', supported: false, reason_code: 'PORT_FIXED_IN_SCRIPT', downstream_impact_hint: downstream }
      }
      const code = tokens[0] === 'vite' ? 'PORT_OVERRIDE_CLI_VITE' : tokens[0] === 'next' ? 'PORT_OVERRIDE_CLI_NEXT' : 'PORT_OVERRIDE_CLI_VUE_CLI'
      return { mode: 'CLI_FLAG', supported: true, reason_code: code, downstream_impact_hint: downstream }
    }
    return { mode: 'ENV_PORT', supported: true, reason_code: 'PORT_OVERRIDE_ENV_BEST_EFFORT', downstream_impact_hint: downstream }
  }
  const args = lp.args ?? []
  if (lp.executable.toLowerCase().startsWith('python') && args[0] === '-m' && args[1] === 'uvicorn') {
    return { mode: 'CLI_FLAG', supported: true, reason_code: 'PORT_OVERRIDE_CLI_UVICORN', downstream_impact_hint: downstream }
  }
  return { mode: 'ENV_PORT', supported: true, reason_code: 'PORT_OVERRIDE_ENV_BEST_EFFORT', downstream_impact_hint: downstream }
}

const formPortHint = computed(() => {
  if (svcForm.runtime_mode === 'uvicorn') return t('PORT_OVERRIDE_CLI_UVICORN')
  if (svcForm.runtime_mode === 'package_script') {
    const cmd = svcForm.script_command.trim()
    const tokens = cmd.split(/\s+/)
    const isKnown = tokens[0] === 'vite'
      || (tokens[0] === 'vue-cli-service' && tokens[1] === 'serve')
      || (tokens[0] === 'next' && tokens[1] === 'dev')
    if (isKnown && !/[&|;<>`]/.test(cmd)) {
      const hasExplicit = tokens.some(tok => tok === '--port' || tok === '-p' || tok.startsWith('--port=') || tok.startsWith('-p='))
      if (hasExplicit) return t('PORT_FIXED_IN_SCRIPT')
      if (tokens[0] === 'vite') return t('PORT_OVERRIDE_CLI_VITE')
      if (tokens[0] === 'next') return t('PORT_OVERRIDE_CLI_NEXT')
      return t('PORT_OVERRIDE_CLI_VUE_CLI')
    }
    return t('PORT_OVERRIDE_ENV_BEST_EFFORT')
  }
  return t('PORT_OVERRIDE_ENV_BEST_EFFORT')
})

function serviceBindAddress(service: DevelopmentService): string {
  return (service.launch_profile_json.bind_address || '127.0.0.1').trim() || '127.0.0.1'
}

function portStatusKey(bindAddress: string, port: number): string {
  return `${bindAddress}:${port}`
}

function portStatusFor(item: LocalServiceStatus): PortCheckEntry | undefined {
  const addr = serviceBindAddress(item.service)
  const port = item.service.launch_profile_json.port
  return portStatusByPort.value[portStatusKey(addr, port)] ?? portStatusByPort.value[String(port)]
}

const conflictPortInfo = computed<PortCheckEntry | null>(() => {
  const target = conflictTarget.value
  if (!target) return null
  return portStatusFor(target) ?? null
})

const conflictCapability = computed<PortOverrideCapability | null>(() =>
  conflictTarget.value ? inferPortOverride(conflictTarget.value) : null,
)

function portOwnerLabel(info?: PortCheckEntry | null): string {
  if (!info || info.available) return ''
  const proc = info.pid
    ? `${info.process_name ? `${info.process_name} · ` : ''}PID ${info.pid}`
    : ''
  if (info.owner_kind === 'MANAGED') {
    return proc ? `${t('Managed by AgentOpsFlow')} (${proc})` : t('Managed by AgentOpsFlow')
  }
  if (info.owner_kind === 'EXTERNAL') {
    return proc
      ? `${t('External process (platform will never terminate it)')} · ${proc}`
      : t('External process (platform will never terminate it)')
  }
  return t('Unknown process (permission restricted)')
}

function effectivePort(item: LocalServiceStatus): number {
  return item.latest_runtime?.port_lease?.port
    ?? item.latest_runtime?.target_port
    ?? item.service.launch_profile_json.port
}

async function checkPorts(extraPorts: number[] = [], targetBindAddress?: string) {
  await checkingPorts.run(async () => {
    const bindAddresses = targetBindAddress
      ? [targetBindAddress]
      : [...new Set(allItems.value.map(({ item }) => serviceBindAddress(item.service)))]
    const addressesToCheck = bindAddresses.length ? bindAddresses : ['127.0.0.1']
    const merged: Record<string, PortCheckEntry> = { ...portStatusByPort.value }
    for (const addr of addressesToCheck) {
      const cmds = await api.json<HostCommand[]>(
        `/local-workspace/projects/${encodeURIComponent(props.projectId)}/check-ports`,
        { method: 'POST', body: { bind_address: addr, ...(extraPorts.length ? { extra_ports: extraPorts } : {}) } },
      )
      for (const cmd of cmds) {
        let current = cmd
        const deadline = Date.now() + 10_000
        while (['PENDING', 'CLAIMED'].includes(current.status) && Date.now() < deadline) {
          await sleep(300)
          current = await api.json<HostCommand>(`/local-workspace/commands/${encodeURIComponent(cmd.id)}`)
        }
        const res = current.result_json as CheckPortsResult | null
        if (current.status === 'SUCCEEDED' && res?.ports) {
          const resultAddr = (res.bind_address || addr).trim() || addr
          for (const [portKey, entry] of Object.entries(res.ports)) {
            merged[portStatusKey(resultAddr, Number(portKey))] = entry
          }
        }
      }
    }
    portStatusByPort.value = merged
  })
}

async function openConflictResolver(item: LocalServiceStatus, refreshPorts = false) {
  conflictTarget.value = item
  const bindAddr = serviceBindAddress(item.service)
  if (refreshPorts || !portStatusFor(item)) {
    await checkPorts([], bindAddr).catch(() => {})
  }
  const info = portStatusFor(item)
  conflictCustomPort.value = info?.recommended_port ?? Math.min(65535, item.service.launch_profile_json.port + 1)
  acting.error.value = undefined
  conflictDialog.value = true
}

async function startOne(item: LocalServiceStatus, overridePort?: number) {
  const service = item.service
  const bindAddress = serviceBindAddress(service)
  const known = portStatusFor(item)
  if (overridePort === undefined && known && !known.available) {
    await openConflictResolver(item, false)
    return
  }
  busyServiceId.value = service.id
  startedInSessionIds.add(service.id)
  redetectFeedback.value = ''
  try {
    await acting.run(async () => {
      await ensureComposeDepsReadyBeforeStart(bindingForService(service.id))
      const body: Record<string, unknown> = { bind_address: bindAddress }
      if (overridePort !== undefined) body.override_port = overridePort
      await api.json<DevelopmentRuntime>(`/local-workspace/services/${encodeURIComponent(service.id)}/start`, {
        method: 'POST',
        idempotencyKey: freshKey('start'),
        body,
      })
      conflictDialog.value = false
      await load(true)
    })
    const err = acting.error.value
    if (err instanceof ApiError && ['PORT_LEASE_CONFLICT', 'PORT_IN_USE_EXTERNAL'].includes(err.code)) {
      await openConflictResolver(item, true)
      if (overridePort !== undefined) {
        acting.error.value = err
      }
    }
  } finally {
    busyServiceId.value = ''
  }
}

async function quickConfirmAndStart(item: LocalServiceStatus) {
  busyServiceId.value = item.service.id
  startedInSessionIds.add(item.service.id)
  redetectFeedback.value = ''
  try {
    await acting.run(async () => {
      await ensureComposeDepsReadyBeforeStart(bindingForService(item.service.id))
      const confirmed = await api.json<DevelopmentService>(
        `/local-workspace/services/${encodeURIComponent(item.service.id)}/confirm`,
        {
          method: 'POST',
          body: { version_no: item.service.version_no },
        },
      )
      const bindAddress = confirmed.launch_profile_json.bind_address || '127.0.0.1'
      await api.json<DevelopmentRuntime>(
        `/local-workspace/services/${encodeURIComponent(confirmed.id)}/start`,
        {
          method: 'POST',
          idempotencyKey: freshKey('quick-start'),
          body: { bind_address: bindAddress },
        },
      )
      await load(true)
    })
  } finally {
    busyServiceId.value = ''
  }
}

async function applyQuickFixProjectVenv(item: LocalServiceStatus, venvDir: string) {
  busyServiceId.value = item.service.id
  try {
    await acting.run(async () => {
      const nextProfile: LaunchProfile = {
        ...item.service.launch_profile_json,
        python_env: { kind: 'project_venv', relative_dir: venvDir },
      }
      const confirmed = await api.json<DevelopmentService>(
        `/local-workspace/services/${encodeURIComponent(item.service.id)}/confirm`,
        {
          method: 'POST',
          body: {
            version_no: item.service.version_no,
            launch_profile_json: nextProfile,
            health_probe_json: item.service.health_probe_json,
          },
        },
      )
      const bindAddress = confirmed.launch_profile_json.bind_address || '127.0.0.1'
      await api.json<DevelopmentRuntime>(
        `/local-workspace/services/${encodeURIComponent(confirmed.id)}/start`,
        {
          method: 'POST',
          idempotencyKey: freshKey('quick-fix-venv'),
          body: { bind_address: bindAddress },
        },
      )
      await load(true)
    })
  } finally {
    busyServiceId.value = ''
  }
}

async function runInspectBinding(binding: LocalBindingRuntime): Promise<InspectProjectResult> {
  const cmd = await api.json<HostCommand>(
    `/local-workspace/roots/${encodeURIComponent(binding.binding.authorized_root_id)}/discover`,
    {
      method: 'POST',
      body: { mode: 'inspect', relative_path: binding.binding.relative_path },
    },
  )
  let current = cmd
  const deadline = Date.now() + 25_000
  while (['PENDING', 'CLAIMED'].includes(current.status) && Date.now() < deadline) {
    await sleep(350)
    current = await api.json<HostCommand>(`/local-workspace/commands/${encodeURIComponent(cmd.id)}`)
  }
  if (current.status !== 'SUCCEEDED' || !current.result_json) {
    throw new ApiError(409, current.error_code ?? 'DISCOVERY_FAILED', current.error_code ?? 'Discovery did not succeed')
  }
  return current.result_json as unknown as InspectProjectResult
}

function launchSignature(lp: LaunchProfile | null | undefined): string {
  if (!lp) return ''
  if (lp.kind === 'package_script') return `pkg:${lp.executable ?? ''}:${lp.script_name ?? ''}`
  return `cmd:${lp.executable ?? ''}:${(lp.args ?? []).join(' ')}`
}

function matchDiscoveredServices(
  discoveredList: DiscoveredService[],
  existingList: DevelopmentService[],
): Array<DevelopmentService | undefined> {
  const matched: Array<DevelopmentService | undefined> = discoveredList.map(() => undefined)
  const claimed = new Set<string>()

  const claim = (idx: number, svc: DevelopmentService | undefined) => {
    if (!svc || claimed.has(svc.id)) return false
    matched[idx] = svc
    claimed.add(svc.id)
    return true
  }

  // Pass 1: exact service name match
  discoveredList.forEach((d, idx) => {
    claim(idx, existingList.find(s => !claimed.has(s.id) && s.name === d.name))
  })
  // Pass 2: exact service_kind + relative_root + launch signature match
  discoveredList.forEach((d, idx) => {
    if (matched[idx]) return
    const sig = launchSignature(d.launch_profile_json)
    if (!sig) return
    claim(
      idx,
      existingList.find(
        s =>
          !claimed.has(s.id)
          && s.service_kind === d.service_kind
          && s.relative_root === d.relative_root
          && launchSignature(s.launch_profile_json) === sig,
      ),
    )
  })
  // Pass 3: same service_kind + relative_root among remaining unclaimed services
  discoveredList.forEach((d, idx) => {
    if (matched[idx]) return
    claim(
      idx,
      existingList.find(
        s => !claimed.has(s.id) && s.service_kind === d.service_kind && s.relative_root === d.relative_root,
      ),
    )
  })
  // Pass 4: sole remaining unclaimed service of the same kind
  discoveredList.forEach((d, idx) => {
    if (matched[idx]) return
    const candidates = existingList.filter(s => !claimed.has(s.id) && s.service_kind === d.service_kind)
    if (candidates.length === 1) claim(idx, candidates[0])
  })

  return matched
}

function isRedetectRowLive(row: RedetectItem): boolean {
  if (!row.existing) return false
  const liveItem = allItems.value.find(entry => entry.item.service.id === row.existing!.id)?.item
  return liveItem ? isLive(liveItem.latest_runtime) : row.blockedLive
}

async function redetectWorkspace() {
  const binding = (workspace.value?.bindings ?? []).find(b => b.host_status === 'ONLINE' && !b.root_revoked_at)
  if (!binding) return
  await redetecting.run(async () => {
    const inspected = await runInspectBinding(binding)
    const proj = inspected.project
    const nextEvidence: Record<string, unknown> = {
      ...(binding.binding.local_stack_evidence_json ?? {}),
      languages: proj.languages,
      frameworks: proj.frameworks,
      package_managers: proj.package_managers,
      python_envs_detected: proj.python_envs_detected,
      external_dependencies: proj.external_dependencies,
      service_relations: proj.service_relations,
      ...(inspected.host_environments ? { host_environments: inspected.host_environments } : {}),
    }
    try {
      await api.json(`/local-workspace/bindings/${encodeURIComponent(binding.binding.id)}/evidence`, {
        method: 'PATCH',
        body: {
          version_no: binding.binding.version_no,
          discovery_digest: proj.discovery_digest,
          local_stack_evidence_json: nextEvidence,
        },
      })
      await load(true)
    } catch {
      // Evidence refresh is best-effort; still show re-detected services.
    }
    const latestBinding = workspace.value?.bindings.find(b => b.binding.id === binding.binding.id) ?? binding
    const existingList = latestBinding.services.map(s => s.service)
    const statusById = new Map(latestBinding.services.map(s => [s.service.id, s]))
    const discoveredServices = proj.services ?? []
    const matchedExisting = matchDiscoveredServices(discoveredServices, existingList)
    redetectResult.value = {
      binding: latestBinding,
      project: proj,
      hostEnvs: inspected.host_environments,
      items: discoveredServices.map((discovered, idx) => {
        const existing = matchedExisting[idx]
        const blockedLive = Boolean(existing && isLive(statusById.get(existing.id)?.latest_runtime ?? null))
        return {
          discovered,
          existing,
          selected: !blockedLive,
          blockedLive,
        }
      }),
    }
    applyingRedetect.error.value = undefined
    redetectDialog.value = true
  })
}

async function applyRedetectSelection(autoStart = false) {
  const res = redetectResult.value
  if (!res) return
  let mutated = false
  const appliedLabels: string[] = []
  const startCandidates: DevelopmentService[] = []
  await applyingRedetect.run(async () => {
    const updatedServiceIds = new Set<string>()
    try {
      for (const row of res.items) {
        if (!row.selected || isRedetectRowLive(row) || !row.discovered.launch_profile_json) continue
        const liveSvc = row.existing
          ? allItems.value.find(entry => entry.item.service.id === row.existing!.id)?.item.service
          : undefined
        const existing = liveSvc ?? row.existing
        const existingLp = existing?.launch_profile_json
        const detectedLp = row.discovered.launch_profile_json
        const preservedBind = existingLp?.bind_address
        const preservedExtraArgs = existingLp?.extra_args?.length ? [...existingLp.extra_args] : undefined
        const preservedEnvVars = existingLp?.env_vars && Object.keys(existingLp.env_vars).length
          ? { ...existingLp.env_vars }
          : undefined
        const preservedReload = detectedLp.kind !== 'package_script' && detectMode(detectedLp).mode === 'uvicorn' && existingLp?.reload ? true : undefined
        const nextProfile: LaunchProfile = {
          ...detectedLp,
          ...(preservedBind && preservedBind !== '127.0.0.1' ? { bind_address: preservedBind } : {}),
          ...(preservedExtraArgs ? { extra_args: preservedExtraArgs } : {}),
          ...(preservedEnvVars ? { env_vars: preservedEnvVars } : {}),
          ...(preservedReload ? { reload: true } : {}),
        }
        if (existing && !updatedServiceIds.has(existing.id)) {
          let current = existing
          const metaChanged =
            row.discovered.relative_root !== current.relative_root
            || row.discovered.service_kind !== current.service_kind
          if (metaChanged) {
            current = await api.json<DevelopmentService>(
              `/local-workspace/services/${encodeURIComponent(current.id)}`,
              {
                method: 'PATCH',
                body: {
                  version_no: current.version_no,
                  relative_root: row.discovered.relative_root,
                  service_kind: row.discovered.service_kind,
                },
              },
            )
            row.existing = current
            mutated = true
          }
          const confirmed = await api.json<DevelopmentService>(
            `/local-workspace/services/${encodeURIComponent(current.id)}/confirm`,
            {
              method: 'POST',
              body: {
                version_no: current.version_no,
                launch_profile_json: nextProfile,
                health_probe_json: row.discovered.health_probe_json ?? null,
              },
            },
          )
          row.existing = confirmed
          updatedServiceIds.add(confirmed.id)
          markServiceConfigUpdated(confirmed.id)
          appliedLabels.push(`${confirmed.name} :${nextProfile.port}`)
          startCandidates.push(confirmed)
          mutated = true
        } else {
          const created = await api.json<DevelopmentService>(
            `/local-workspace/bindings/${encodeURIComponent(res.binding.binding.id)}/services`,
            {
              method: 'POST',
              body: {
                name: row.discovered.name,
                service_kind: row.discovered.service_kind,
                relative_root: row.discovered.relative_root,
                launch_profile_json: nextProfile,
                health_probe_json: row.discovered.health_probe_json ?? null,
              },
            },
          )
          const confirmed = await api.json<DevelopmentService>(
            `/local-workspace/services/${encodeURIComponent(created.id)}/confirm`,
            { method: 'POST', body: { version_no: created.version_no } },
          )
          row.existing = confirmed
          updatedServiceIds.add(confirmed.id)
          appliedLabels.push(`${confirmed.name} :${nextProfile.port}`)
          startCandidates.push(confirmed)
          mutated = true
        }
      }
      if (autoStart && startCandidates.length) {
        await ensureComposeDepsReadyBeforeStart(res.binding)
        for (const svc of startCandidates) {
          startedInSessionIds.add(svc.id)
          const bindAddress = svc.launch_profile_json?.bind_address || '127.0.0.1'
          await api.json<DevelopmentRuntime>(
            `/local-workspace/services/${encodeURIComponent(svc.id)}/start`,
            {
              method: 'POST',
              idempotencyKey: freshKey('redetect-start'),
              body: { bind_address: bindAddress },
            },
          )
        }
      }
      if (appliedLabels.length) {
        redetectFeedback.value = autoStart
          ? t('Applied detected config and started: {items}.').replace('{items}', appliedLabels.join(', '))
          : t('Updated service config ({items}). Previous errors cleared — click Start to run with the new config.').replace('{items}', appliedLabels.join(', '))
      }
      redetectDialog.value = false
    } finally {
      if (mutated) await load(true)
    }
  })
}

async function redetectSingleServiceInDialog() {
  const binding = workspace.value?.bindings.find(b => b.binding.id === targetBindingId.value)
    ?? workspace.value?.bindings[0]
  if (!binding) return
  await redetecting.run(async () => {
    const inspected = await runInspectBinding(binding)
    const target = editingService.value
    const found = (inspected.project.services ?? []).find(s => target && s.name === target.name)
      ?? (inspected.project.services ?? []).find(s => s.service_kind === svcForm.service_kind)
      ?? inspected.project.services?.[0]
    if (!found?.launch_profile_json) return
    const lp = found.launch_profile_json
    const parsed = detectMode(lp)
    svcForm.relative_root = found.relative_root
    svcForm.service_kind = found.service_kind
    svcForm.runtime_mode = parsed.mode
    svcForm.entrypoint = parsed.entrypoint
    svcForm.uvicorn_factory = parsed.uvicornFactory
    svcForm.uvicorn_reload = parsed.mode === 'uvicorn' ? (Boolean(lp.reload) || svcForm.uvicorn_reload) : false
    if (lp.kind === 'package_script') {
      const pm = lp.executable.toLowerCase()
      svcForm.package_manager = (['npm', 'pnpm', 'yarn'].includes(pm) ? pm : 'npm') as 'npm' | 'pnpm' | 'yarn'
      svcForm.script_name = lp.script_name ?? 'dev'
      svcForm.script_command = lp.script_command ?? 'vite'
    }
    svcForm.port = lp.port
    svcForm.python_env_kind = lp.python_env?.kind ?? 'host_default'
    svcForm.python_venv_dir = lp.python_env?.kind === 'project_venv' ? lp.python_env.relative_dir : '.venv'
    svcForm.external_venv_path = lp.python_env?.kind === 'external_venv' ? lp.python_env.venv_path : ''
    svcForm.conda_env_name = lp.python_env?.kind === 'conda' ? lp.python_env.env_name : (knownCondaEnvs.value[0] ?? '')
    svcForm.probe_kind = found.health_probe_json?.kind ?? 'TCP'
    svcForm.probe_path = found.health_probe_json?.path ?? '/health'
  })
}

async function startWithRecommendedPort() {
  const target = conflictTarget.value
  const rec = conflictPortInfo.value?.recommended_port
  if (!target || !rec) return
  await startOne(target, rec)
}

async function startWithCustomPort() {
  const target = conflictTarget.value
  const port = Number(conflictCustomPort.value)
  if (!target || !Number.isInteger(port) || port < 1 || port > 65535) return
  await startOne(target, port)
}

function editPermanentFromConflict() {
  const target = conflictTarget.value
  conflictDialog.value = false
  if (target) openConfigureService(target.service)
}

async function stopOne(runtime: DevelopmentRuntime, serviceId: string) {
  busyServiceId.value = serviceId
  try {
    await acting.run(async () => {
      await api.json<DevelopmentRuntime>(`/local-workspace/runtimes/${encodeURIComponent(runtime.id)}/stop`, {
        method: 'POST',
        idempotencyKey: freshKey('stop'),
        body: {},
      })
      await load(true)
    })
  } finally {
    busyServiceId.value = ''
  }
}

async function applyObservedPortAndRestart(item: LocalServiceStatus, observedPort: number) {
  if (!Number.isInteger(observedPort) || observedPort < 1 || observedPort > 65535) return
  busyServiceId.value = item.service.id
  try {
    await acting.run(async () => {
      const nextProfile: LaunchProfile = {
        ...item.service.launch_profile_json,
        port: observedPort,
      }
      const confirmed = await api.json<DevelopmentService>(
        `/local-workspace/services/${encodeURIComponent(item.service.id)}/confirm`,
        {
          method: 'POST',
          body: {
            version_no: item.service.version_no,
            launch_profile_json: nextProfile,
            health_probe_json: item.service.health_probe_json,
          },
        },
      )
      const bindAddress = serviceBindAddress(confirmed)
      await api.json<DevelopmentRuntime>(
        `/local-workspace/services/${encodeURIComponent(confirmed.id)}/start`,
        {
          method: 'POST',
          idempotencyKey: freshKey('use-observed-port'),
          body: { bind_address: bindAddress },
        },
      )
      await load(true)
    })
  } finally {
    busyServiceId.value = ''
  }
}

async function restartOne(item: LocalServiceStatus) {
  busyServiceId.value = item.service.id
  try {
    await acting.run(async () => {
      const rt = item.latest_runtime
      if (rt && isLive(rt)) {
        await api.json<DevelopmentRuntime>(`/local-workspace/runtimes/${encodeURIComponent(rt.id)}/stop`, {
          method: 'POST',
          idempotencyKey: freshKey('stop-before-restart'),
          body: {},
        })
        let stopped = false
        const deadline = Date.now() + 15_000
        while (Date.now() < deadline) {
          await sleep(400)
          const check = await api.json<DevelopmentRuntime>(`/local-workspace/runtimes/${encodeURIComponent(rt.id)}`)
          if (['STOPPED', 'EXITED', 'FAILED'].includes(check.status)) {
            stopped = true
            break
          }
        }
        if (!stopped) {
          await load(true)
          throw new ApiError(
            409,
            'RESTART_STOP_TIMEOUT',
            t('Service did not finish stopping within 15 seconds. Refresh to verify status before starting again.'),
          )
        }
      }
      const restartBody: Record<string, unknown> = {
        bind_address: serviceBindAddress(item.service),
      }
      if (rt?.is_temporary_port && rt.target_port) {
        restartBody.override_port = rt.target_port
      }
      await ensureComposeDepsReadyBeforeStart(bindingForService(item.service.id))
      await api.json<DevelopmentRuntime>(`/local-workspace/services/${encodeURIComponent(item.service.id)}/restart`, {
        method: 'POST',
        idempotencyKey: freshKey('restart'),
        body: restartBody,
      })
      await load(true)
    })
  } finally {
    busyServiceId.value = ''
  }
}

async function removeService(service: DevelopmentService) {
  busyServiceId.value = service.id
  startedInSessionIds.add(service.id)
  redetectFeedback.value = ''
  try {
    await acting.run(async () => {
      await api.request(`/local-workspace/services/${encodeURIComponent(service.id)}`, {
        method: 'DELETE',
      })
      await load(true)
    })
  } finally {
    busyServiceId.value = ''
  }
}

async function startAll() {
  await acting.run(async () => {
    try {
      const ensuredBindings = new Set<string>()
      for (const { binding, item } of allItems.value) {
        if (binding.host_status === 'ONLINE' && !binding.root_revoked_at && item.service.confirmed_at && !isLive(item.latest_runtime)) {
          if (!ensuredBindings.has(binding.binding.id)) {
            ensuredBindings.add(binding.binding.id)
            await ensureComposeDepsReadyBeforeStart(binding)
          }
          await api.json(`/local-workspace/services/${encodeURIComponent(item.service.id)}/start`, {
            method: 'POST',
            idempotencyKey: freshKey('start-all'),
            body: { bind_address: serviceBindAddress(item.service) },
          })
        }
      }
    } finally {
      await load(true)
    }
  })
}

async function stopAllIncludingDeps() {
  await stopAll()
  if (canStopComposeDeps.value) {
    await stopComposeDepsManual()
  }
}

async function stopAll() {
  await acting.run(async () => {
    for (const { item } of allItems.value) {
      if (item.latest_runtime && isLive(item.latest_runtime)) {
        await api.json(`/local-workspace/runtimes/${encodeURIComponent(item.latest_runtime.id)}/stop`, {
          method: 'POST',
          idempotencyKey: freshKey('stop-all'),
          body: {},
        })
      }
    }
    await load(true)
  })
}

function detectMode(lp: LaunchProfile): { mode: RuntimeMode; entrypoint: string; uvicornFactory: boolean } {
  if (lp.kind === 'package_script') {
    return { mode: 'package_script', entrypoint: lp.script_name ?? 'dev', uvicornFactory: false }
  }
  const args = lp.args ?? []
  if (lp.executable.toLowerCase().startsWith('node')) {
    return { mode: 'node_script', entrypoint: args[0] ?? 'index.js', uvicornFactory: false }
  }
  if (args[0] === '-m' && args[1] === 'uvicorn') {
    return { mode: 'uvicorn', entrypoint: args[2] ?? 'main:app', uvicornFactory: args[3] === '--factory' }
  }
  if (args[0] === '-m' && args.length === 2) {
    return { mode: 'python_module', entrypoint: args[1] ?? 'app', uvicornFactory: false }
  }
  return { mode: 'python_script', entrypoint: args[0] ?? 'main.py', uvicornFactory: false }
}

function buildPythonEnv(): PythonEnvSpec | undefined {
  if (svcForm.python_env_kind === 'host_default') return undefined
  if (svcForm.python_env_kind === 'uv') return { kind: 'uv' }
  if (svcForm.python_env_kind === 'project_venv') {
    return { kind: 'project_venv', relative_dir: svcForm.python_venv_dir.trim() || '.venv' }
  }
  if (svcForm.python_env_kind === 'external_venv') {
    return { kind: 'external_venv', venv_path: svcForm.external_venv_path.trim() }
  }
  return { kind: 'conda', env_name: svcForm.conda_env_name.trim() }
}

const canBrowseExternalVenv = computed(() => isDesktopRuntime())
async function pickExternalVenvDir() {
  const picked = await desktopPickFolder()
  if (picked) svcForm.external_venv_path = picked
}

async function buildLaunchProfile(): Promise<LaunchProfile> {
  const bindAddr = resolvedFormBindAddress()
  const bindPatch = bindAddr && bindAddr !== '127.0.0.1' ? { bind_address: bindAddr } : {}
  const extraArgs = parseExtraArgsInput(svcForm.extra_args_text)
  const extraPatch = extraArgs.length ? { extra_args: extraArgs } : {}
  const { envVars } = parseEnvVarsInput(svcForm.env_vars_text)
  const envPatch = Object.keys(envVars).length ? { env_vars: envVars } : {}

  if (svcForm.runtime_mode === 'package_script') {
    const cmd = svcForm.script_command.trim()
    const sha = await sha256Hex(cmd)
    return {
      kind: 'package_script',
      executable: svcForm.package_manager,
      script_name: svcForm.script_name.trim() || 'dev',
      script_command: cmd,
      script_sha256: sha,
      port: Number(svcForm.port),
      shell: false,
      ...bindPatch,
      ...extraPatch,
      ...envPatch,
    }
  }
  const entry = svcForm.entrypoint.trim()
  if (svcForm.runtime_mode === 'node_script') {
    return {
      executable: 'node',
      args: [entry],
      port: Number(svcForm.port),
      shell: false,
      ...bindPatch,
      ...extraPatch,
      ...envPatch,
    }
  }
  const pyEnv = buildPythonEnv()
  if (svcForm.runtime_mode === 'uvicorn') {
    const uvArgs = svcForm.uvicorn_factory
      ? ['-m', 'uvicorn', entry, '--factory']
      : ['-m', 'uvicorn', entry]
    return {
      executable: 'python',
      args: uvArgs,
      port: Number(svcForm.port),
      shell: false,
      ...(pyEnv ? { python_env: pyEnv } : {}),
      ...(svcForm.uvicorn_reload ? { reload: true } : {}),
      ...bindPatch,
      ...extraPatch,
      ...envPatch,
    }
  }
  if (svcForm.runtime_mode === 'python_module') {
    return {
      executable: 'python',
      args: ['-m', entry],
      port: Number(svcForm.port),
      shell: false,
      ...(pyEnv ? { python_env: pyEnv } : {}),
      ...bindPatch,
      ...extraPatch,
      ...envPatch,
    }
  }
  return {
    executable: 'python',
    args: [entry],
    port: Number(svcForm.port),
    shell: false,
    ...(pyEnv ? { python_env: pyEnv } : {}),
    ...bindPatch,
    ...extraPatch,
    ...envPatch,
  }
}

function buildHealthProbe(): HealthProbeSpec | null {
  if (svcForm.probe_kind === 'NONE') return null
  return {
    kind: svcForm.probe_kind,
    path: svcForm.probe_kind === 'HTTP' ? (svcForm.probe_path.trim() || '/health') : null,
    interval_seconds: Number(svcForm.probe_interval),
    timeout_seconds: Number(svcForm.probe_timeout),
  }
}

function openCreateService() {
  editingService.value = undefined
  targetBindingId.value = workspace.value?.bindings[0]?.binding.id ?? ''
  const defaultProjectVenv = detectedProjectVenvs.value[0]
  Object.assign(svcForm, {
    name: '',
    service_kind: 'BACKEND',
    relative_root: '.',
    runtime_mode: 'python_script',
    entrypoint: 'main.py',
    uvicorn_factory: false,
    uvicorn_reload: false,
    python_env_kind: defaultProjectVenv?.kind === 'project_venv' ? 'project_venv' : 'host_default',
    python_venv_dir: defaultProjectVenv?.kind === 'project_venv' ? defaultProjectVenv.relative_dir : '.venv',
    external_venv_path: '',
    conda_env_name: knownCondaEnvs.value[0] ?? '',
    package_manager: 'npm',
    script_name: 'dev',
    script_command: 'vite',
    port: 8100,
    bind_scope: 'local' as BindScopeKind,
    tailscale_ip: knownTailscaleIps.value[0] ?? '',
    custom_bind_ip: '',
    extra_args_text: '',
    env_vars_text: '',
    probe_kind: 'TCP',
    probe_path: '/health',
    probe_interval: 5,
    probe_timeout: 2,
  })
  showAdvancedConfig.value = true
  saving.error.value = undefined
  serviceDialog.value = true
}

function openConfigureService(service: DevelopmentService) {
  editingService.value = service
  targetBindingId.value = service.binding_id
  const lp = service.launch_profile_json
  const parsed = detectMode(lp)
  const pyEnv = lp.python_env
  const classifiedBind = classifyBindAddress(lp.bind_address, knownTailscaleIps.value)
  Object.assign(svcForm, {
    name: service.name,
    service_kind: service.service_kind,
    relative_root: service.relative_root,
    runtime_mode: parsed.mode,
    entrypoint: parsed.entrypoint,
    uvicorn_factory: parsed.uvicornFactory,
    uvicorn_reload: Boolean(lp.reload),
    python_env_kind: pyEnv?.kind ?? 'host_default',
    python_venv_dir: pyEnv?.kind === 'project_venv' ? pyEnv.relative_dir : '.venv',
    external_venv_path: pyEnv?.kind === 'external_venv' ? pyEnv.venv_path : '',
    conda_env_name: pyEnv?.kind === 'conda' ? pyEnv.env_name : (knownCondaEnvs.value[0] ?? ''),
    package_manager: (lp.kind === 'package_script' && ['npm', 'pnpm', 'yarn'].includes(lp.executable) ? lp.executable : 'npm') as 'npm' | 'pnpm' | 'yarn',
    script_name: lp.script_name ?? 'dev',
    script_command: lp.script_command ?? 'vite',
    port: lp.port,
    bind_scope: classifiedBind.scope,
    tailscale_ip: classifiedBind.tailscaleIp,
    custom_bind_ip: classifiedBind.customIp,
    extra_args_text: formatExtraArgsInput(lp.extra_args),
    env_vars_text: formatEnvVarsInput(lp.env_vars),
    probe_kind: service.health_probe_json?.kind ?? 'NONE',
    probe_path: service.health_probe_json?.path ?? '/health',
    probe_interval: service.health_probe_json?.interval_seconds ?? 5,
    probe_timeout: service.health_probe_json?.timeout_seconds ?? 2,
  })
  showAdvancedConfig.value = false
  saving.error.value = undefined
  serviceDialog.value = true
}

function validateServiceFormBeforeSubmit(): void {
  if (!svcForm.name.trim()) {
    throw new ApiError(422, 'VALIDATION_ERROR', 'Service name is required')
  }
  const port = Number(svcForm.port)
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    throw new ApiError(422, 'INVALID_PORT', 'Expected a valid TCP port')
  }
  const bindAddr = resolvedFormBindAddress()
  if (!isValidBindIp(bindAddr)) {
    throw new ApiError(422, 'INVALID_ADDRESS', t('Invalid bind IP address. Enter a valid IPv4 or IPv6 address (e.g. 100.64.0.10 or 0.0.0.0).'))
  }
  const envParsed = parseEnvVarsInput(svcForm.env_vars_text)
  if (envParsed.invalidLine) {
    throw new ApiError(
      422,
      'INVALID_LAUNCH_PROFILE',
      t('Invalid environment variable line: {line}. Use KEY=VALUE format.').replace('{line}', envParsed.invalidLine),
    )
  }
  const extraArgs = parseExtraArgsInput(svcForm.extra_args_text)
  if (extraArgs.length > 16 || extraArgs.some(a => /[&|;<>`]/.test(a))) {
    throw new ApiError(
      422,
      'INVALID_LAUNCH_PROFILE',
      'Extra CLI arguments cannot contain control characters or shell metacharacters (& | ; < > `)',
    )
  }
  if (svcForm.runtime_mode === 'package_script') {
    if (!svcForm.script_command.trim()) {
      throw new ApiError(422, 'INVALID_LAUNCH_PROFILE', 'Package script command is required')
    }
    return
  }
  const entry = svcForm.entrypoint.trim()
  if (svcForm.runtime_mode === 'uvicorn') {
    const colonIdx = entry.indexOf(':')
    const mod = colonIdx >= 0 ? entry.slice(0, colonIdx) : ''
    const attr = colonIdx >= 0 ? entry.slice(colonIdx + 1) : ''
    const ident = /^[A-Za-z_][A-Za-z0-9_]*$/
    if (
      colonIdx <= 0
      || !mod.split('.').every(p => ident.test(p))
      || !attr.split('.').every(p => ident.test(p))
    ) {
      throw new ApiError(422, 'INVALID_LAUNCH_PROFILE', "Uvicorn entrypoint must be in 'module:app' format (e.g. app.main:app)")
    }
  } else if (svcForm.runtime_mode === 'python_module') {
    const ident = /^[A-Za-z_][A-Za-z0-9_]*$/
    if (!entry || !entry.split('.').every(p => ident.test(p))) {
      throw new ApiError(
        422,
        'INVALID_LAUNCH_PROFILE',
        'Python module entrypoint must be a valid dotted module name (e.g. my_package)',
      )
    }
  } else if (svcForm.runtime_mode === 'python_script') {
    if (!entry || !entry.endsWith('.py')) {
      throw new ApiError(422, 'INVALID_LAUNCH_PROFILE', 'Script entrypoint must be a relative file path matching the selected runtime')
    }
  } else if (svcForm.runtime_mode === 'node_script') {
    if (!entry || !/\.(js|mjs|cjs)$/i.test(entry)) {
      throw new ApiError(422, 'INVALID_LAUNCH_PROFILE', 'Script entrypoint must be a relative file path matching the selected runtime')
    }
  }
  if (svcForm.runtime_mode === 'python_script' || svcForm.runtime_mode === 'python_module' || svcForm.runtime_mode === 'uvicorn') {
    if (svcForm.python_env_kind === 'external_venv') {
      const venvPath = svcForm.external_venv_path.trim()
      if (!venvPath) {
        throw new ApiError(422, 'INVALID_LAUNCH_PROFILE', 'External virtualenv path is required')
      }
      const isWinAbs = /^[A-Za-z]:[\\/].+/.test(venvPath)
      const isPosixAbs = venvPath.startsWith('/') && !venvPath.startsWith('//') && venvPath.length > 1
      const hasDotDot = venvPath.split(/[\\/]+/).includes('..')
      if ((!isWinAbs && !isPosixAbs) || venvPath.startsWith('\\\\') || hasDotDot) {
        throw new ApiError(
          422,
          'INVALID_LAUNCH_PROFILE',
          "External virtualenv path must be an absolute local directory path without '..'",
        )
      }
    } else if (svcForm.python_env_kind === 'conda') {
      const condaEnv = svcForm.conda_env_name.trim()
      if (!condaEnv) {
        throw new ApiError(422, 'INVALID_LAUNCH_PROFILE', 'Conda environment name is required')
      }
      if (!/^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(condaEnv)) {
        throw new ApiError(
          422,
          'INVALID_LAUNCH_PROFILE',
          'Conda environment name must start with a letter or digit and contain only letters, digits, dots, underscores, or hyphens',
        )
      }
    } else if (svcForm.python_env_kind === 'project_venv') {
      const rel = svcForm.python_venv_dir.trim()
      if (!rel || rel === '.') {
        throw new ApiError(
          422,
          'INVALID_LAUNCH_PROFILE',
          'Project virtualenv directory must be a safe relative subdirectory (e.g. .venv)',
        )
      }
    }
  }
}

function saveAndConfirmService() {
  return saving.run(async () => {
    validateServiceFormBeforeSubmit()
    const launch_profile_json = await buildLaunchProfile()
    const health_probe_json = buildHealthProbe()
    if (editingService.value) {
      let current = editingService.value
      const metaChanged =
        svcForm.name.trim() !== current.name ||
        svcForm.service_kind !== current.service_kind ||
        (svcForm.relative_root.trim() || '.') !== current.relative_root
      if (metaChanged) {
        current = await api.json<DevelopmentService>(
          `/local-workspace/services/${encodeURIComponent(current.id)}`,
          {
            method: 'PATCH',
            body: {
              version_no: current.version_no,
              name: svcForm.name.trim(),
              service_kind: svcForm.service_kind,
              relative_root: svcForm.relative_root.trim() || '.',
            },
          },
        )
      }
      await api.json<DevelopmentService>(
        `/local-workspace/services/${encodeURIComponent(current.id)}/confirm`,
        {
          method: 'POST',
          body: {
            version_no: current.version_no,
            launch_profile_json,
            health_probe_json,
          },
        },
      )
      markServiceConfigUpdated(current.id)
    } else if (targetBindingId.value) {
      const created = await api.json<DevelopmentService>(
        `/local-workspace/bindings/${encodeURIComponent(targetBindingId.value)}/services`,
        {
          method: 'POST',
          body: {
            name: svcForm.name.trim(),
            service_kind: svcForm.service_kind,
            relative_root: svcForm.relative_root.trim() || '.',
            launch_profile_json,
            health_probe_json,
          },
        },
      )
      await api.json<DevelopmentService>(
        `/local-workspace/services/${encodeURIComponent(created.id)}/confirm`,
        { method: 'POST', body: { version_no: created.version_no } },
      )
    }
    serviceDialog.value = false
    await load(true)
  })
}

function openForceRelease(binding: LocalBindingRuntime, item: LocalServiceStatus) {
  const rt = item.latest_runtime
  if (!rt || rt.status !== 'UNKNOWN') return
  acting.error.value = undefined
  forceReleaseTarget.value = { binding, item, runtime: rt }
  forceReleaseDraft.reason = ''
  forceReleaseDraft.confirmed = false
  forceReleaseOpen.value = true
}

const forceReleaseReasonTooShort = computed(() => {
  const trimmed = forceReleaseDraft.reason.trim()
  return trimmed.length > 0 && trimmed.length < 3
})

const canSubmitForceRelease = computed(
  () =>
    Boolean(forceReleaseTarget.value)
    && forceReleaseDraft.confirmed
    && !forceReleaseReasonTooShort.value
    && !acting.busy.value,
)

function submitForceRelease() {
  const target = forceReleaseTarget.value
  if (!target || !forceReleaseDraft.confirmed || forceReleaseReasonTooShort.value) return
  const reason = forceReleaseDraft.reason.trim()
  busyServiceId.value = target.item.service.id
  return acting.run(async () => {
    const body: RuntimeForceReleaseRequest = {
      version_no: target.runtime.version_no,
      ...(reason ? { reason } : {}),
    }
    await api.json<DevelopmentRuntime>(
      `/local-workspace/runtimes/${encodeURIComponent(target.runtime.id)}/force-release`,
      {
        method: 'POST',
        body,
      },
    )
    forceReleaseOpen.value = false
    forceReleaseTarget.value = null
    await load(true)
  }).finally(() => {
    busyServiceId.value = ''
  })
}

function handleToolbarCommand(cmd: string) {
  if (cmd === 'redetect' && canRedetect.value && !redetecting.busy.value) {
    void redetectWorkspace()
  } else if (cmd === 'check-ports' && !checkingPorts.busy.value) {
    void checkPorts()
  } else if (cmd === 'stop-all-with-deps' && (canStopAny.value || canStopComposeDeps.value) && !acting.busy.value && !depsActing.busy.value) {
    void stopAllIncludingDeps()
  } else if (cmd === 'add-service' && !props.isArchived && workspace.value?.bindings.length) {
    openCreateService()
  } else if (cmd === 'project-context') {
    contextOpen.value = true
  } else if (cmd === 'unbind' && workspace.value?.bindings.length && !canStopAny.value && !acting.busy.value) {
    unbinding.value = workspace.value.bindings[0]
  }
}

function confirmUnbind() {
  if (!unbinding.value) return
  return acting.run(async () => {
    await api.request(
      `/local-workspace/bindings/${encodeURIComponent(unbinding.value!.binding.id)}`,
      { method: 'DELETE' },
    )
    unbinding.value = null
    await load(true)
  })
}
</script>

<template>
  <section class="panel local-dev-panel" data-testid="local-dev-workspace" v-loading="loading.busy.value && !workspace">
    <div class="section-head">
      <div class="title-group">
        <h2><Laptop :size="18" /> {{ t('Local Dev Workspace') }}</h2>
        <Status v-if="workspace?.summary?.overall_status" :value="workspace.summary.overall_status" />
        <el-tag v-if="workspace?.summary.host_name" size="small" :type="workspace.summary.host_status === 'ONLINE' ? 'success' : 'danger'">
          {{ workspace.summary.host_name }} · {{ t(workspace.summary.host_status ?? 'UNKNOWN') }}
        </el-tag>
      </div>
      <div class="toolbar">
        <el-button
          v-if="showSnapshotCta && !isArchived && workspace?.bindings.some(b => b.host_status === 'ONLINE' && !b.root_revoked_at)"
          size="small"
          type="primary"
          plain
          data-testid="local-workbench-snapshot-run-btn"
          @click="emit('snapshot-run-ci')"
        >
          <Archive :size="14" />{{ t('Snapshot & Run CI') }}
        </el-button>
        <el-button v-if="canStartAny" size="small" type="primary" :loading="acting.busy.value" @click="startAll">
          <Play v-if="!acting.busy.value" :size="14" />{{ t('Start All') }}
        </el-button>
        <el-button v-if="canStopAny" size="small" type="danger" plain :loading="acting.busy.value" @click="stopAll">
          <Square v-if="!acting.busy.value" :size="14" />{{ t('Stop All') }}
        </el-button>
        <el-dropdown trigger="click" :teleported="false" @command="handleToolbarCommand">
          <el-button
            size="small"
            data-testid="workspace-more-actions-btn"
            :loading="redetecting.busy.value || checkingPorts.busy.value"
          >
            <MoreHorizontal v-if="!redetecting.busy.value && !checkingPorts.busy.value" :size="14" />{{ t('More') }}
          </el-button>
          <template #dropdown>
            <el-dropdown-menu>
              <el-dropdown-item
                v-if="canRedetect"
                command="redetect"
                :disabled="redetecting.busy.value"
                data-testid="redetect-services-btn"
              >
                <span class="dropdown-item-label"><Sparkles :size="14" />{{ t('Re-detect') }}</span>
              </el-dropdown-item>
              <el-dropdown-item
                v-if="!isArchived && allItems.length && workspace?.summary.host_status === 'ONLINE'"
                command="check-ports"
                :disabled="checkingPorts.busy.value"
                data-testid="check-ports-btn"
              >
                <span class="dropdown-item-label"><Radar :size="14" />{{ t('Check Ports') }}</span>
              </el-dropdown-item>
              <el-dropdown-item
                v-if="!isArchived && workspace?.bindings.length"
                command="add-service"
                data-testid="add-service-btn"
              >
                <span class="dropdown-item-label"><Plus :size="14" />{{ t('Add Service') }}</span>
              </el-dropdown-item>
              <el-dropdown-item command="project-context" data-testid="project-context-btn">
                <span class="dropdown-item-label"><FileCode2 :size="14" />{{ t('Project Context') }}</span>
              </el-dropdown-item>
              <el-dropdown-item
                v-if="!isArchived && (canStopAny || canStopComposeDeps)"
                command="stop-all-with-deps"
                divided
                class="dropdown-item-danger"
                :disabled="acting.busy.value || depsActing.busy.value"
                data-testid="stop-all-with-deps-btn"
              >
                <span class="dropdown-item-label"><Square :size="14" />{{ t('Stop All (incl. Dependencies)') }}</span>
              </el-dropdown-item>
              <el-dropdown-item
                v-if="workspace?.bindings.length"
                command="unbind"
                divided
                class="dropdown-item-danger"
                :disabled="canStopAny || acting.busy.value"
                data-testid="unbind-directory-btn"
              >
                <span class="dropdown-item-label"><Unlink :size="14" />{{ t('Unbind Directory') }}</span>
              </el-dropdown-item>
            </el-dropdown-menu>
          </template>
        </el-dropdown>
        <el-button
          size="small"
          data-testid="refresh-workspace-btn"
          :title="t('Refresh')"
          :aria-label="t('Refresh')"
          :loading="loading.busy.value"
          @click="load(false)"
        >
          <RefreshCw v-if="!loading.busy.value" :size="14" />
        </el-button>
      </div>
    </div>

    <Failure
      :error="loading.error.value || acting.error.value || depsActing.error.value || checkingPorts.error.value || redetecting.error.value"
      source="local_runtime"
      :project-id="props.projectId"
    />

    <el-alert
      v-if="redetectFeedback"
      type="success"
      show-icon
      closable
      class="section-gap"
      data-testid="redetect-feedback-banner"
      :title="redetectFeedback"
      @close="redetectFeedback = ''"
    />

    <template v-if="workspace">
      <el-alert
        v-if="hasUnconfirmedServices"
        type="info"
        :closable="false"
        show-icon
        class="section-gap"
        data-testid="unconfirmed-onboarding-guide"
        :title="t('Step 1: Click Review & Confirm on each unconfirmed service to verify runtime environment and port. Step 2: Click Start or Start All to launch.')"
      />

      <div v-if="workspace.summary.total_services > 0" class="overview-strip section-gap">
        <div class="stat-pill">
          <span class="meta">{{ t('Services running') }}</span>
          <strong>{{ workspace.summary.running_services }} / {{ workspace.summary.total_services }}</strong>
        </div>
        <div class="stat-pill">
          <span class="meta">{{ t('Healthy') }}</span>
          <strong>{{ workspace.summary.healthy_services }} / {{ workspace.summary.running_services }}</strong>
        </div>
        <div v-if="workspace.summary.active_endpoints.length" class="stat-pill endpoints-pill">
          <span class="meta">{{ t('Active Endpoints') }}</span>
          <div class="endpoint-links">
            <a v-for="url in workspace.summary.active_endpoints" :key="url" :href="url" target="_blank" rel="noopener noreferrer">
              {{ url }} <ExternalLink :size="12" />
            </a>
          </div>
        </div>
      </div>

      <div v-if="showDepsBar" class="deps-bar section-gap" data-testid="external-deps-bar">
        <template v-if="isComposeDepsMode">
          <div class="deps-bar-head">
            <div class="deps-bar-title">
              <Container :size="15" />
              <strong>{{ t('Docker Dependencies') }}</strong>
              <code v-if="primaryDepsInspection?.compose_file" class="deps-compose-file">{{ primaryDepsInspection.compose_file }}</code>
              <el-tag
                v-if="primaryDepsInspection"
                size="small"
                :type="primaryDepsInspection.docker_status === 'READY' ? 'success' : 'warning'"
              >
                {{
                  primaryDepsInspection.docker_status === 'READY'
                    ? t('Docker Ready')
                    : primaryDepsInspection.docker_status === 'NOT_INSTALLED'
                      ? t('Docker Not Installed')
                      : t('Docker Stopped')
                }}
              </el-tag>
            </div>
            <div v-if="!isArchived && primaryDepsBinding" class="deps-bar-controls">
              <label class="deps-autostart-toggle">
                <el-switch
                  size="small"
                  :model-value="primaryAutoStartEnabled"
                  :loading="savingDepsConfig.busy.value"
                  data-testid="compose-deps-autostart-switch"
                  @change="(val: unknown) => toggleAutoStartDeps(Boolean(val))"
                />
                <span class="meta">{{ t('Auto-start with app') }}</span>
              </label>
              <el-button
                v-if="canStartComposeDeps"
                size="small"
                type="primary"
                plain
                data-testid="start-compose-deps-btn"
                :loading="depsActing.busy.value"
                @click="startComposeDepsManual"
              >
                <Play v-if="!depsActing.busy.value" :size="13" />{{ t('Start Dependencies') }}
              </el-button>
              <el-button
                v-if="canStopComposeDeps"
                size="small"
                type="warning"
                plain
                data-testid="stop-compose-deps-btn"
                :loading="depsActing.busy.value"
                @click="stopComposeDepsManual"
              >
                <Square v-if="!depsActing.busy.value" :size="13" />{{ t('Stop Dependencies') }}
              </el-button>
              <el-button
                size="small"
                data-testid="customize-compose-deps-btn"
                :disabled="primaryDepsBinding.host_status !== 'ONLINE' || !!primaryDepsBinding.root_revoked_at"
                :loading="depsInspecting.busy.value"
                @click="openCustomizeComposeDeps"
              >
                <Settings v-if="!depsInspecting.busy.value" :size="13" />{{ t('Customize Dependencies') }}
              </el-button>
            </div>
          </div>

          <div v-if="displayedComposeServices.length" class="deps-chip-row">
            <el-tag
              v-for="svc in displayedComposeServices"
              :key="svc.name"
              size="small"
              :type="depTagType(svc)"
              :title="[svc.engine_label || svc.image || svc.name, composeReasonLabel(svc.reason_code), svc.runtime_detail, svc.warning_code === 'NO_HOST_PORT_PUBLISHED' ? t('No host port published in Compose — host-native apps on 127.0.0.1 cannot reach this container directly.') : ''].filter(Boolean).join(' · ')"
            >
              {{ svc.name }}<template v-if="svc.host_ports.length"> :{{ svc.host_ports[0] }}</template> · {{ depStatusShortLabel(svc) }}<template v-if="svc.warning_code === 'NO_HOST_PORT_PUBLISHED'"> · {{ t('No Host Port') }}</template>
            </el-tag>
          </div>
          <div v-else-if="!primaryDepsInspection && externalDependencies.length" class="deps-chip-row">
            <el-tag v-for="dep in externalDependencies" :key="dep.name" size="small" type="info">
              {{ dep.name }} ({{ dep.source }})
            </el-tag>
          </div>
        </template>

        <template v-else>
          <div class="deps-bar-head">
            <div class="deps-bar-title">
              <span class="meta">{{ t('External Dependencies (Manual)') }}:</span>
              <el-tag
                v-for="dep in displayedCodeDependencies"
                :key="dep.engine_kind + ':' + dep.name"
                size="small"
                :type="dep.runtime_status === 'SATISFIED_EXTERNAL' ? 'success' : 'warning'"
                :title="[dep.source, dep.runtime_detail].filter(Boolean).join(' · ')"
              >
                {{ dep.engine_label }}<template v-if="dep.default_port"> :{{ dep.default_port }}</template> · {{ dep.runtime_status === 'SATISFIED_EXTERNAL' ? t('External Ready') : t('Not Running') }}
              </el-tag>
            </div>
            <el-button
              v-if="!isArchived && displayedCodeDependencies.some(d => d.runtime_status !== 'SATISFIED_EXTERNAL')"
              size="small"
              plain
              data-testid="open-starter-compose-cta"
              @click="emit('open-readiness')"
            >
              <Container :size="13" />{{ t('Generate Starter Compose') }}
            </el-button>
          </div>
          <p v-if="displayedCodeDependencies.some(d => d.runtime_status !== 'SATISFIED_EXTERNAL')" class="meta deps-hint-line">
            {{ t('No Compose manifest found in project directory. Active local services are auto-detected; use Onboarding Readiness to generate a starter docker-compose.yml without altering existing files.') }}
          </p>
        </template>
      </div>

      <div v-if="frontendServices.length && backendServices.length" class="topology-bar section-gap" data-testid="service-topology">
        <span class="meta">{{ t('Service Topology') }}:</span>
        <span v-for="fe in frontendServices" :key="fe.item.service.id" class="topo-node topo-fe">
          {{ fe.item.service.name }} :{{ effectivePort(fe.item) }}
        </span>
        <ArrowRight :size="14" class="topo-arrow" />
        <span v-for="be in backendServices" :key="be.item.service.id" class="topo-node topo-be">
          {{ be.item.service.name }} :{{ effectivePort(be.item) }}
        </span>
      </div>

      <p v-if="!allItems.length" class="meta section-gap">
        {{ t('No services configured yet. Add a frontend or backend service to start managing it here.') }}
      </p>

      <div v-else class="service-grid section-gap">
        <article
          v-for="{ binding, item } in allItems"
          :key="item.service.id"
          class="service-card"
          :data-testid="'service-card-' + item.service.name"
        >
          <div class="section-head">
            <div class="svc-title">
              <el-tag size="small" :type="item.service.service_kind === 'FRONTEND' ? 'success' : 'primary'">
                {{ t(item.service.service_kind) }}
              </el-tag>
              <strong>{{ item.service.name }}</strong>
            </div>
            <div class="svc-badges">
              <Status :value="item.latest_runtime?.status ?? (item.service.confirmed_at ? 'STOPPED' : 'NEEDS_CONFIRMATION')" />
              <Status v-if="item.latest_runtime?.status === 'RUNNING' && item.latest_runtime.health_status" :value="item.latest_runtime.health_status" />
            </div>
          </div>

          <div class="svc-meta">
            <div v-if="endpointFor(item)" class="endpoint-live">
              <a :href="endpointFor(item)!" target="_blank" rel="noopener noreferrer">
                {{ endpointFor(item) }} <ExternalLink :size="13" />
              </a>
              <a
                v-for="extra in extraEndpointsFor(item)"
                :key="extra.url"
                :href="extra.url"
                target="_blank"
                rel="noopener noreferrer"
                class="extra-endpoint-link"
              >
                <Globe :size="12" />{{ extra.label }}: {{ extra.url }} <ExternalLink :size="11" />
              </a>
              <el-tag v-if="item.latest_runtime?.is_temporary_port" size="small" type="warning" data-testid="temporary-port-badge">
                {{ t('Temporary Port') }} :{{ item.latest_runtime.target_port }} ({{ t('Default Port') }} :{{ item.service.launch_profile_json.port }})
              </el-tag>
              <el-tag v-if="item.latest_runtime?.observed_port && item.latest_runtime.observed_port === item.latest_runtime.target_port" size="small" type="success">
                {{ t('Verified Listening') }} :{{ item.latest_runtime.observed_port }}
              </el-tag>
              <span v-if="item.latest_runtime?.os_pid" class="meta">PID {{ item.latest_runtime.os_pid }}</span>
            </div>
            <div v-else class="meta">
              {{ t('Default Port') }} <code>:{{ item.service.launch_profile_json.port }}</code>
              <el-tag v-if="bindScopeBadge(item.service.launch_profile_json)" size="small" type="info" class="bind-badge">
                <Globe :size="11" /> {{ bindScopeBadge(item.service.launch_profile_json) }}
              </el-tag>
              <template v-if="item.latest_runtime?.is_temporary_port && item.latest_runtime?.target_port">
                · {{ t('Temporary Port') }} <code>:{{ item.latest_runtime.target_port }}</code>
              </template>
              <template v-if="item.latest_runtime?.observed_port && item.latest_runtime.observed_port !== item.latest_runtime.target_port">
                · {{ t('Observed Port') }} <code>:{{ item.latest_runtime.observed_port }}</code>
              </template>
              · <code>{{ commandLabel(item.service.launch_profile_json) }}</code>
            </div>
            <div class="meta">
              {{ binding.root_display_label }} / <code>{{ displayRelPath(binding.binding.relative_path, item.service.relative_root) }}</code>
              <span v-if="item.service.health_probe_json">
                · <Activity :size="12" /> {{ item.service.health_probe_json.kind }} {{ item.service.health_probe_json.kind === 'HTTP' ? item.service.health_probe_json.path : '' }}
              </span>
            </div>
            <div
              v-if="!isLive(item.latest_runtime) && portStatusFor(item)"
              class="port-check-row"
            >
              <el-tag
                size="small"
                :type="portStatusFor(item)!.available ? 'success' : 'warning'"
              >
                {{ t(portStatusFor(item)!.available ? 'Port Available' : 'Port Occupied Externally') }}
              </el-tag>
              <span
                v-if="!portStatusFor(item)!.available"
                class="meta port-owner-text"
              >
                {{ portOwnerLabel(portStatusFor(item)) }}
              </span>
              <el-button
                v-if="!portStatusFor(item)!.available && item.service.confirmed_at && !isArchived"
                size="small"
                type="warning"
                plain
                data-testid="resolve-port-conflict-btn"
                @click="openConflictResolver(item, false)"
              >
                <AlertTriangle :size="13" />{{ t('Resolve Port Conflict') }}
              </el-button>
            </div>
          </div>

          <el-alert
            v-if="hasActiveFailure(item)"
            type="error"
            :closable="false"
            :title="failureTitle(item.latest_runtime!.failure_reason)"
          >
            <p v-if="failureCode(item.latest_runtime!.failure_reason)" class="failure-meta">
              <span>{{ t('Error Code') }}: <code>{{ failureCode(item.latest_runtime!.failure_reason) }}</code></span>
            </p>
            <div class="failure-card-actions">
              <el-button
                v-if="['PORT_IN_USE_EXTERNAL', 'PORT_LEASE_CONFLICT'].includes(item.latest_runtime!.failure_reason!) && item.service.confirmed_at && !isArchived"
                size="small"
                type="warning"
                plain
                @click="openConflictResolver(item, true)"
              >
                <AlertTriangle :size="13" />{{ t('Resolve Port Conflict') }}
              </el-button>
              <el-button
                v-else-if="failureCode(item.latest_runtime!.failure_reason) === 'LISTENING_PORT_MISMATCH' && item.latest_runtime!.observed_port && !isArchived && binding.host_status === 'ONLINE' && !binding.root_revoked_at"
                size="small"
                type="primary"
                plain
                data-testid="use-observed-port-btn"
                :loading="busyServiceId === item.service.id"
                @click="applyObservedPortAndRestart(item, item.latest_runtime!.observed_port!)"
              >
                <RotateCw v-if="busyServiceId !== item.service.id" :size="13" />
                {{ t('Use observed port :{port} & Restart').replace('{port}', String(item.latest_runtime!.observed_port)) }}
              </el-button>
              <el-button
                v-if="!exitDiagnoses[item.service.id]"
                size="small"
                type="primary"
                data-testid="quick-fix-ai-diagnose-btn"
                @click="openRuntimeTroubleshoot(binding, item, false)"
              >
                <Sparkles :size="13" />{{ t('AI Root-Cause Diagnosis') }}
              </el-button>
            </div>
          </el-alert>
          <el-alert
            v-else-if="isFailureSuperseded(item)"
            type="info"
            :closable="false"
            show-icon
            data-testid="config-updated-notice"
            :title="t('Service config updated — previous failure cleared. Click Start to run with the new config.')"
          />
          <div
            v-if="hasActiveFailure(item) && item.latest_runtime?.failure_reason === 'PROCESS_EXITED_NONZERO' && exitDiagnoses[item.service.id]"
            class="quick-fix-box"
            data-testid="exit-quick-fix-box"
          >
            <p class="quick-fix-text">
              <Wrench :size="13" />
              {{ diagnosisSummaryText(exitDiagnoses[item.service.id]!) }}
            </p>
            <div class="quick-fix-actions">
              <el-button
                v-if="exitDiagnoses[item.service.id]?.action === 'SWITCH_PROJECT_VENV' && !isArchived"
                size="small"
                type="primary"
                data-testid="quick-fix-venv-btn"
                :loading="busyServiceId === item.service.id"
                @click="applyQuickFixProjectVenv(item, exitDiagnoses[item.service.id]!.suggestedVenvDir!)"
              >
                <Wrench v-if="busyServiceId !== item.service.id" :size="13" />{{ t('Switch to Project .venv & Restart') }}
              </el-button>
              <el-button
                v-else-if="exitDiagnoses[item.service.id]?.action === 'PORT_CONFLICT' && item.service.confirmed_at && !isArchived"
                size="small"
                type="warning"
                plain
                @click="openConflictResolver(item, true)"
              >
                <AlertTriangle :size="13" />{{ t('Resolve Port Conflict') }}
              </el-button>
              <el-button
                size="small"
                :type="exitDiagnoses[item.service.id]?.action === 'AI_DIAGNOSE' ? 'primary' : 'default'"
                :plain="exitDiagnoses[item.service.id]?.action !== 'AI_DIAGNOSE'"
                data-testid="quick-fix-ai-diagnose-btn"
                @click="openRuntimeTroubleshoot(binding, item, false)"
              >
                <Sparkles :size="13" />{{ t('AI Root-Cause Diagnosis') }}
              </el-button>
            </div>
          </div>
          <el-alert
            v-else-if="item.latest_runtime?.status === 'RUNNING' && item.latest_runtime.health_status === 'UNHEALTHY'"
            type="warning"
            :closable="false"
            data-testid="unhealthy-probe-hint"
            :title="unhealthyProbeHint(item)"
          />
          <el-alert
            v-else-if="binding.host_status !== 'ONLINE'"
            type="warning"
            :closable="false"
            :title="hostOfflineTitle"
          />

          <div class="svc-actions">
            <template v-if="!item.service.confirmed_at">
              <el-button
                size="small"
                type="primary"
                data-testid="quick-confirm-start-btn"
                :loading="busyServiceId === item.service.id"
                :disabled="binding.host_status !== 'ONLINE' || !!binding.root_revoked_at || isArchived"
                @click="quickConfirmAndStart(item)"
              >
                <Play v-if="busyServiceId !== item.service.id" :size="14" />{{ t('Confirm & Start') }}
              </el-button>
              <el-button size="small" :disabled="isArchived" @click="openConfigureService(item.service)">
                <CheckCircle2 :size="14" />{{ t('Review & Confirm') }}
              </el-button>
              <el-button size="small" text type="danger" :disabled="isArchived" @click="removeService(item.service)">
                <Trash2 :size="14" />{{ t('Delete Service') }}
              </el-button>
            </template>
            <template v-else-if="isLive(item.latest_runtime)">
              <el-button
                v-if="item.latest_runtime?.status !== 'UNKNOWN' || (binding.host_status === 'ONLINE' && !binding.root_revoked_at)"
                size="small"
                type="danger"
                plain
                :loading="busyServiceId === item.service.id"
                @click="item.latest_runtime && stopOne(item.latest_runtime, item.service.id)"
              >
                <Square v-if="busyServiceId !== item.service.id" :size="14" />{{ t('Stop') }}
              </el-button>
              <el-button
                v-if="item.latest_runtime?.status === 'UNKNOWN' && canForceRelease && !isArchived"
                size="small"
                type="warning"
                plain
                data-testid="force-release-runtime-btn"
                :loading="busyServiceId === item.service.id"
                @click="openForceRelease(binding, item)"
              >
                <AlertTriangle v-if="busyServiceId !== item.service.id" :size="14" />{{ t('Force Mark Exited & Release Lease') }}
              </el-button>
              <el-button
                v-if="item.latest_runtime?.status === 'RUNNING'"
                size="small"
                :loading="busyServiceId === item.service.id"
                :disabled="binding.host_status !== 'ONLINE' || !!binding.root_revoked_at || isArchived"
                @click="restartOne(item)"
              >
                <RotateCw v-if="busyServiceId !== item.service.id" :size="14" />{{ item.latest_runtime?.is_temporary_port ? t('Restart (Keep Temporary Port)') : t('Restart') }}
              </el-button>
            </template>
            <template v-else>
              <el-button
                size="small"
                type="primary"
                :loading="busyServiceId === item.service.id"
                :disabled="binding.host_status !== 'ONLINE' || !!binding.root_revoked_at || isArchived"
                @click="startOne(item)"
              >
                <Play v-if="busyServiceId !== item.service.id" :size="14" />{{ t('Start') }}
              </el-button>
              <el-button size="small" @click="openConfigureService(item.service)">
                <Settings :size="14" />{{ t('Configure') }}
              </el-button>
              <el-button size="small" text type="danger" :disabled="isArchived" @click="removeService(item.service)">
                <Trash2 :size="14" />
              </el-button>
            </template>
            <el-button
              v-if="workspace.local_runtime_logs_enabled && item.latest_runtime"
              size="small"
              plain
              data-testid="view-logs-btn"
              @click="openLogs(item)"
            >
              <Terminal :size="14" />{{ t('View Logs') }}
            </el-button>
          </div>
        </article>
      </div>

      <p class="meta logs-note section-gap">
        {{
          workspace.local_runtime_logs_enabled
            ? t('Local runtime logs are bounded and automatically redacted (authoritative CI/CD logs remain in Pipeline Runs).')
            : t('Local runtime logs are disabled in this build (authoritative logs are available in CI/CD Pipeline Runs).')
        }}
      </p>
    </template>

    <el-dialog
      v-model="serviceDialog"
      :title="editingService ? `${t('Confirm Launch Profile')} · ${editingService.name}` : t('Add Service')"
      width="600px"
      :close-on-click-modal="false"
    >
      <Failure :error="saving.error.value || redetecting.error.value" />
      <form class="form-stack" @submit.prevent="saveAndConfirmService">
        <div class="launch-preview-box" data-testid="launch-preview-box">
          <div class="launch-preview-head">
            <span class="meta">{{ t('Launch Preview') }}</span>
            <el-button
              v-if="editingService && canRedetect"
              size="small"
              text
              type="primary"
              data-testid="dialog-redetect-btn"
              :loading="redetecting.busy.value"
              @click="redetectSingleServiceInDialog"
            >
              <Sparkles v-if="!redetecting.busy.value" :size="13" />{{ t('Re-detect this service') }}
            </el-button>
          </div>
          <code class="launch-preview-cmd">{{ formCommandPreview }}</code>
        </div>

        <div class="two-col">
          <label>{{ t('Default Port') }}
            <ElInputNumber v-model="svcForm.port" :min="1" :max="65535" controls-position="right" style="width: 100%" />
          </label>
          <label>{{ t('Network Access (--host)') }}
            <el-select v-model="svcForm.bind_scope" data-testid="bind-scope-select">
              <el-option value="local" :label="t('Local Only (127.0.0.1)')" />
              <el-option
                value="tailscale"
                :label="knownTailscaleIps.length ? `${t('Tailscale Only')} (${knownTailscaleIps[0]})` : t('Tailscale Only')"
              />
              <el-option value="lan" :label="t('LAN & Mobile (0.0.0.0)')" />
              <el-option value="custom" :label="t('Custom IP Address')" />
            </el-select>
          </label>
        </div>

        <template v-if="svcForm.bind_scope === 'tailscale'">
          <label>{{ t('Tailscale IP') }}
            <el-select
              v-if="knownTailscaleIps.length"
              v-model="svcForm.tailscale_ip"
              filterable
              allow-create
              default-first-option
              data-testid="tailscale-ip-select"
            >
              <el-option v-for="ip in knownTailscaleIps" :key="ip" :value="ip" :label="ip" />
            </el-select>
            <el-input
              v-else
              v-model="svcForm.tailscale_ip"
              data-testid="tailscale-ip-input"
              placeholder="100.64.0.10"
            />
          </label>
          <p v-if="!knownTailscaleIps.length" class="meta port-hint">
            {{ t('No Tailscale IP detected automatically; enter your Tailscale 100.x IP below.') }}
          </p>
        </template>
        <label v-else-if="svcForm.bind_scope === 'custom'">{{ t('Listen IP Address') }}
          <el-input
            v-model="svcForm.custom_bind_ip"
            data-testid="custom-bind-ip-input"
            placeholder="100.64.0.10"
          />
        </label>
        <el-alert
          v-else-if="svcForm.bind_scope === 'lan'"
          type="warning"
          :closable="false"
          :title="t('Listening on 0.0.0.0 allows other devices on your LAN or Tailscale network to reach this dev service. Make sure your app has appropriate access control.')"
        />

        <template v-if="svcForm.runtime_mode === 'python_script' || svcForm.runtime_mode === 'python_module' || svcForm.runtime_mode === 'uvicorn'">
          <div class="two-col">
            <label>{{ t('Python Environment') }}
              <el-select v-model="svcForm.python_env_kind" data-testid="python-env-kind-select">
                <el-option
                  value="project_venv"
                  :label="detectedProjectVenvs.length ? `${t('Project Virtualenv (.venv / venv)')} · ${t('Detected in project')}` : t('Project Virtualenv (.venv / venv)')"
                />
                <el-option value="conda" :label="t('Conda Environment')" />
                <el-option value="external_venv" :label="t('External Shared Virtualenv')" />
                <el-option value="uv" :label="t('uv (uv run --no-sync)')" />
                <el-option value="host_default" :label="t('Host Default Python')" />
              </el-select>
            </label>
            <label v-if="svcForm.python_env_kind === 'project_venv'">{{ t('Venv Relative Directory') }}
              <el-input v-model="svcForm.python_venv_dir" placeholder=".venv" required />
            </label>
            <label v-else-if="svcForm.python_env_kind === 'external_venv'">{{ t('External Venv Path') }}
              <div class="input-with-action">
                <el-input
                  v-model="svcForm.external_venv_path"
                  data-testid="external-venv-path-input"
                  :placeholder="t('e.g. C:\\path\\to\\shared\\.venv or /path/to/.venv')"
                  required
                />
                <el-button v-if="canBrowseExternalVenv" data-testid="pick-external-venv-btn" @click="pickExternalVenvDir">
                  {{ t('Browse Folder') }}
                </el-button>
              </div>
            </label>
            <label v-else-if="svcForm.python_env_kind === 'conda'">{{ t('Conda Env Name') }}
              <el-select
                v-if="knownCondaEnvs.length"
                v-model="svcForm.conda_env_name"
                filterable
                allow-create
                default-first-option
              >
                <el-option v-for="envName in knownCondaEnvs" :key="envName" :value="envName" :label="envName" />
              </el-select>
              <el-input v-else v-model="svcForm.conda_env_name" placeholder="langchain_env" required />
            </label>
          </div>
          <label v-if="svcForm.runtime_mode === 'uvicorn'" class="inline-check">
            <el-checkbox v-model="svcForm.uvicorn_reload" data-testid="uvicorn-reload-checkbox">
              {{ t('Auto-reload on Python code changes (uvicorn --reload)') }}
            </el-checkbox>
          </label>
        </template>

        <el-alert
          v-if="svcForm.runtime_mode === 'package_script'"
          type="warning"
          :closable="false"
          :title="t('Package scripts run project-defined commands under your local OS user (trusted local projects only). script_sha256 pins the confirmed script against silent drift and is not an OS sandbox.')"
        />

        <p class="meta port-hint">{{ formPortHint }}</p>

        <div>
          <el-button size="small" text data-testid="toggle-advanced-config-btn" @click="showAdvancedConfig = !showAdvancedConfig">
            <component :is="showAdvancedConfig ? ChevronUp : ChevronDown" :size="14" />
            {{ t(showAdvancedConfig ? 'Hide Custom Launch & Advanced Options' : 'Custom Launch Command & Advanced Options') }}
          </el-button>
        </div>

        <div v-if="showAdvancedConfig" class="adv-config-box">
          <div class="two-col">
            <label>{{ t('Service Name') }}
              <el-input v-model="svcForm.name" placeholder="backend-api" required />
            </label>
            <label>{{ t('Working Directory') }}
              <el-input v-model="svcForm.relative_root" placeholder="." required />
            </label>
          </div>
          <div class="two-col">
            <label>{{ t('Runtime Type') }}
              <el-select v-model="svcForm.runtime_mode">
                <el-option value="python_script" :label="t('Python Script (.py)')" />
                <el-option value="python_module" :label="t('Python Module (python -m)')" />
                <el-option value="uvicorn" :label="t('Python Uvicorn (ASGI)')" />
                <el-option value="node_script" :label="t('Node.js Script (.js/.mjs/.cjs)')" />
                <el-option value="package_script" :label="t('Node Package Script (npm/pnpm/yarn)')" />
              </el-select>
            </label>
            <label>{{ t('Service Role') }}
              <el-select v-model="svcForm.service_kind">
                <el-option v-for="k in ['FRONTEND', 'BACKEND', 'FULLSTACK', 'WORKER', 'AGENT', 'OTHER']" :key="k" :value="k" :label="t(k)" />
              </el-select>
            </label>
          </div>

          <template v-if="svcForm.runtime_mode === 'python_script' || svcForm.runtime_mode === 'python_module' || svcForm.runtime_mode === 'uvicorn'">
            <label>{{ t('Entrypoint') }}
              <el-input
                v-model="svcForm.entrypoint"
                :placeholder="svcForm.runtime_mode === 'uvicorn' ? (svcForm.uvicorn_factory ? 'app.factory:create_app' : 'api.main:app') : svcForm.runtime_mode === 'python_module' ? 'my_package' : 'main.py'"
                required
              />
            </label>
            <label v-if="svcForm.runtime_mode === 'uvicorn'" class="inline-check">
              <el-checkbox v-model="svcForm.uvicorn_factory" data-testid="uvicorn-factory-checkbox">
                {{ t('App factory mode (--factory, e.g. create_app)') }}
              </el-checkbox>
            </label>
          </template>

          <template v-else-if="svcForm.runtime_mode === 'node_script'">
            <label>{{ t('Entrypoint') }}
              <el-input v-model="svcForm.entrypoint" placeholder="server.js" required />
            </label>
          </template>

          <template v-else>
            <div class="two-col">
              <label>{{ t('Package Manager') }}
                <el-select v-model="svcForm.package_manager">
                  <el-option value="npm" label="npm" />
                  <el-option value="pnpm" label="pnpm" />
                  <el-option value="yarn" label="yarn" />
                </el-select>
              </label>
              <label>{{ t('Script Name') }}
                <el-input v-model="svcForm.script_name" placeholder="dev" required />
              </label>
            </div>
            <label>{{ t('Confirmed Script Command') }}
              <el-input v-model="svcForm.script_command" placeholder="vite" required />
            </label>
          </template>

          <label>{{ t('Extra CLI Arguments') }}
            <el-input
              v-model="svcForm.extra_args_text"
              data-testid="extra-args-input"
              :placeholder="t('e.g. --config configs/app.yaml --log-level debug')"
            />
          </label>
          <label>{{ t('Dev Environment Variables (KEY=VALUE per line)') }}
            <el-input
              v-model="svcForm.env_vars_text"
              type="textarea"
              :rows="3"
              data-testid="env-vars-input"
              placeholder="LOG_LEVEL=debug"
            />
            <span class="meta">{{ t('For non-secret dev flags only (e.g. LOG_LEVEL=debug). Do not store API keys or passwords here.') }}</span>
          </label>

          <div class="two-col">
            <label>{{ t('Health Check') }}
              <el-select v-model="svcForm.probe_kind">
                <el-option value="HTTP" label="HTTP" />
                <el-option value="TCP" label="TCP" />
                <el-option value="NONE" :label="t('No Health Probe')" />
              </el-select>
            </label>
            <label v-if="svcForm.probe_kind === 'HTTP'">{{ t('Probe Path') }}
              <el-input v-model="svcForm.probe_path" placeholder="/health" />
            </label>
          </div>
        </div>
        <p class="meta">{{ t('Trusted local project only (shell=False, no shell command execution).') }}</p>
      </form>
      <template #footer>
        <div class="toolbar dialog-footer">
          <el-button :disabled="saving.busy.value" @click="serviceDialog = false">{{ t('Cancel') }}</el-button>
          <el-button type="primary" :loading="saving.busy.value" @click="saveAndConfirmService">{{ t('Save & Confirm') }}</el-button>
        </div>
      </template>
    </el-dialog>

    <!-- Re-detect Services Preview Dialog -->
    <el-dialog
      v-model="redetectDialog"
      :title="t('Re-detect Services')"
      width="620px"
      :close-on-click-modal="false"
    >
      <div v-if="redetectResult" class="form-stack" data-testid="redetect-dialog">
        <Failure :error="applyingRedetect.error.value" />
        <p class="meta">
          {{
            redetectResult.items.length
              ? t('Auto-detected {count} service(s) using the latest static analyzer (zero code execution). Review and apply below.')
                .replace('{count}', String(redetectResult.items.length))
              : t('No runnable services were detected in this directory.')
          }}
        </p>
        <div
          v-for="(row, idx) in redetectResult.items"
          :key="row.discovered.name + idx"
          class="redetect-item"
          :class="{ 'is-live-blocked': isRedetectRowLive(row) }"
          :data-testid="'redetect-item-' + row.discovered.name"
        >
          <div class="redetect-item-head">
            <el-checkbox v-model="row.selected" :disabled="isRedetectRowLive(row)">
              <strong>{{ row.discovered.name }}</strong>
            </el-checkbox>
            <div class="svc-badges">
              <el-tag v-if="isRedetectRowLive(row)" size="small" type="danger" data-testid="redetect-live-blocked-tag">
                {{ t('Stop service before applying') }}
              </el-tag>
              <el-tag size="small" :type="row.existing ? 'warning' : 'success'">
                {{ t(row.existing ? 'Update Existing' : 'Add New') }}
              </el-tag>
              <el-tag v-if="row.discovered.env_match && row.discovered.env_match.total > 0" size="small" type="info">
                {{
                  t('Matched {matched}/{total} deps')
                    .replace('{matched}', String(row.discovered.env_match.matched))
                    .replace('{total}', String(row.discovered.env_match.total))
                }}
              </el-tag>
            </div>
          </div>
          <div v-if="row.discovered.launch_profile_json" class="meta">
            <code>:{{ row.discovered.launch_profile_json.port }}</code>
            · <code>{{ commandLabel(row.discovered.launch_profile_json) }}</code>
            · {{ row.discovered.relative_root }}
          </div>
        </div>
      </div>
      <template #footer>
        <div class="toolbar dialog-footer">
          <el-button :disabled="applyingRedetect.busy.value" @click="redetectDialog = false">{{ t('Cancel') }}</el-button>
          <el-button
            plain
            data-testid="apply-redetect-btn"
            :loading="applyingRedetect.busy.value"
            :disabled="!redetectResult?.items.some(i => i.selected && !isRedetectRowLive(i))"
            @click="applyRedetectSelection(false)"
          >
            <Sparkles v-if="!applyingRedetect.busy.value" :size="14" />{{ t('Apply Detected Config') }}
          </el-button>
          <el-button
            type="primary"
            data-testid="apply-and-start-redetect-btn"
            :loading="applyingRedetect.busy.value"
            :disabled="!redetectResult?.items.some(i => i.selected && !isRedetectRowLive(i))"
            @click="applyRedetectSelection(true)"
          >
            <Play v-if="!applyingRedetect.busy.value" :size="14" />{{ t('Apply & Start') }}
          </el-button>
        </div>
      </template>
    </el-dialog>

    <!-- Port Conflict Resolution Dialog -->
    <el-dialog
      v-model="conflictDialog"
      :title="conflictTarget ? `${t('Port Conflict Detected')} · ${conflictTarget.service.name}` : t('Port Conflict Detected')"
      width="560px"
      :close-on-click-modal="false"
    >
      <div v-if="conflictTarget" class="form-stack" data-testid="port-conflict-dialog">
        <Failure :error="acting.error.value" />
        <div class="conflict-summary">
          <div><strong>{{ t('Conflicted Port') }}:</strong> <code data-testid="conflict-port-address">{{ serviceBindAddress(conflictTarget.service) }}:{{ conflictTarget.service.launch_profile_json.port }}</code></div>
          <div><strong>{{ t('Occupied By') }}:</strong> {{ portOwnerLabel(conflictPortInfo) || t('External process (platform will never terminate it)') }}</div>
        </div>

        <el-alert
          v-if="conflictCapability?.downstream_impact_hint"
          type="warning"
          :closable="false"
          :title="t('Backend port changes may affect frontend proxy, API Base URL, or CORS settings. AgentOpsFlow will not automatically rewrite your project code.')"
        />

        <template v-if="conflictCapability && !conflictCapability.supported">
          <el-alert
            type="error"
            :closable="false"
            :title="t('Dynamic Port Override Not Supported')"
            :description="t(conflictCapability.reason_code)"
          />
        </template>

        <template v-else>
          <p class="meta">{{ t('Temporary port applies only to this running instance and never modifies your source code or default launch profile.') }}</p>
          <p v-if="conflictCapability" class="meta port-hint">{{ t(conflictCapability.reason_code) }}</p>

          <div class="conflict-actions-box">
            <el-button
              v-if="conflictPortInfo?.recommended_port"
              type="primary"
              data-testid="start-recommended-port-btn"
              :loading="acting.busy.value"
              @click="startWithRecommendedPort"
            >
              <Play v-if="!acting.busy.value" :size="14" />{{ t('Start Temporarily on Recommended Port') }} (:{{ conflictPortInfo.recommended_port }})
            </el-button>
            <p v-else class="meta">{{ t('No nearby free port found automatically; enter a custom port below.') }}</p>

            <div class="custom-port-row">
              <ElInputNumber v-model="conflictCustomPort" :min="1" :max="65535" controls-position="right" style="width: 150px" />
              <el-button
                data-testid="start-custom-port-btn"
                :loading="acting.busy.value"
                @click="startWithCustomPort"
              >
                <Play v-if="!acting.busy.value" :size="14" />{{ t('Start on Custom Temporary Port') }}
              </el-button>
            </div>
          </div>
        </template>
      </div>
      <template #footer>
        <div class="toolbar dialog-footer">
          <el-button :disabled="acting.busy.value" @click="conflictDialog = false">{{ t('Cancel') }}</el-button>
          <el-button :disabled="acting.busy.value" @click="editPermanentFromConflict">
            <Settings :size="14" />{{ t('Edit Permanent Config') }}
          </el-button>
        </div>
      </template>
    </el-dialog>

    <el-dialog
      v-model="forceReleaseOpen"
      :title="forceReleaseTarget ? `${t('Force Mark Exited & Release Lease')} · ${forceReleaseTarget.item.service.name}` : t('Force Mark Exited & Release Lease')"
      width="520px"
      :close-on-click-modal="false"
      @closed="forceReleaseTarget = null; forceReleaseDraft.reason = ''; forceReleaseDraft.confirmed = false"
    >
      <form v-if="forceReleaseTarget" class="form-stack" data-testid="force-release-dialog" @submit.prevent="submitForceRelease">
        <el-alert
          type="warning"
          show-icon
          :closable="false"
          :title="t('This audited action marks the UNKNOWN runtime as EXITED in AgentOpsFlow and releases its active port lease so the service, directory binding, or project can be managed or retired. It does NOT connect to the host or terminate any external OS process.')"
        />
        <div class="conflict-summary">
          <div>
            <strong>{{ t('Host') }}:</strong>
            {{ forceReleaseTarget.binding.host_name }} ({{ t(forceReleaseTarget.binding.host_status) }})
            <el-tag v-if="forceReleaseTarget.binding.root_revoked_at" size="small" type="danger">{{ t('REVOKED') }}</el-tag>
          </div>
          <div v-if="forceReleaseTarget.runtime.port_lease">
            <strong>{{ t('Active Port Lease') }}:</strong>
            <code>{{ forceReleaseTarget.runtime.port_lease.bind_address }}:{{ forceReleaseTarget.runtime.port_lease.port }}</code>
          </div>
        </div>
        <label>{{ t('Audit Reason (Optional)') }}
          <el-input
            v-model="forceReleaseDraft.reason"
            data-testid="force-release-reason-input"
            type="textarea"
            :rows="2"
            :maxlength="256"
            :placeholder="t('Optional reason (3-256 characters), or leave blank for default')"
          />
          <span v-if="forceReleaseReasonTooShort" class="invalid">{{ t('Reason must be at least 3 characters or left blank.') }}</span>
        </label>
        <el-checkbox v-model="forceReleaseDraft.confirmed" data-testid="force-release-confirm-checkbox">
          {{ t('I confirm the host is offline/revoked or the process is no longer managed here, and I want to force-mark this runtime exited and release its port lease.') }}
        </el-checkbox>
        <Failure :error="acting.error.value" />
        <div class="toolbar dialog-footer">
          <el-button :disabled="acting.busy.value" @click="forceReleaseOpen = false">{{ t('Cancel') }}</el-button>
          <el-button
            native-type="submit"
            type="danger"
            data-testid="confirm-force-release-btn"
            :loading="acting.busy.value"
            :disabled="!canSubmitForceRelease"
          >{{ t('Force Mark Exited & Release Lease') }}</el-button>
        </div>
      </form>
    </el-dialog>

    <el-dialog
      :model-value="!!unbinding"
      :title="t('Unbind Directory')"
      width="460px"
      :close-on-click-modal="false"
      @close="unbinding = null"
    >
      <p v-if="unbinding">
        {{ t('Local Binding') }}: <code>{{ unbinding.root_display_label }} / {{ unbinding.binding.relative_path }}</code>
      </p>
      <p class="meta">{{ t("Unbinding removes only AgentOpsFlow's local directory binding and inactive service records. Your local files and Project history are preserved.") }}</p>
      <Failure :error="acting.error.value" />
      <template #footer>
        <div class="toolbar dialog-footer">
          <el-button :disabled="acting.busy.value" @click="unbinding = null">{{ t('Cancel') }}</el-button>
          <el-button type="danger" :loading="acting.busy.value" @click="confirmUnbind">{{ t('Unbind Directory') }}</el-button>
        </div>
      </template>
    </el-dialog>

    <el-drawer
      v-model="logsOpen"
      :title="logsTarget ? `${t('Runtime Logs')} · ${logsTarget.serviceName}` : t('Runtime Logs')"
      size="min(720px, 94vw)"
      @close="closeLogs"
    >
      <div class="logs-drawer-body" data-testid="local-runtime-logs-drawer">
        <div class="logs-toolbar">
          <div class="logs-meta-tags">
            <Status v-if="logsData?.status || logsTarget?.status" :value="logsData?.status ?? logsTarget?.status ?? 'UNKNOWN'" />
            <el-tag v-if="logsData" size="small" type="info">
              {{ t('Lines') }}: {{ logsData.total_retained_lines }} / {{ logsData.max_lines }}
            </el-tag>
            <el-tag v-if="logsData && logsData.dropped_lines > 0" size="small" type="warning" data-testid="logs-dropped-badge">
              {{ t('Dropped') }}: {{ logsData.dropped_lines }}
            </el-tag>
          </div>
          <div class="toolbar">
            <el-checkbox v-model="logsAutoRefresh" size="small">{{ t('Auto-refresh') }}</el-checkbox>
            <el-button
              size="small"
              data-testid="refresh-logs-btn"
              :loading="logsLoading.busy.value"
              @click="fetchRuntimeLogs(logsCursor > 0, false)"
            >
              <RefreshCw v-if="!logsLoading.busy.value" :size="13" />{{ t('Refresh') }}
            </el-button>
          </div>
        </div>

        <p class="meta">{{ t('Bounded redacted tail (secrets automatically masked, capped per runtime).') }}</p>
        <Failure :error="logsLoading.error.value" />
        <el-alert
          v-if="logsData?.truncated"
          type="warning"
          :closable="false"
          data-testid="logs-truncated-alert"
          :title="t('Older log lines were evicted to stay within the bounded buffer limit.')"
        />

        <div ref="logsConsoleEl" v-loading="logsLoading.busy.value && !logsLines.length" class="logs-console" data-testid="local-runtime-logs-console">
          <p v-if="!logsLoading.busy.value && !logsLines.length" class="meta logs-empty">
            {{ t('No runtime logs captured yet.') }}
          </p>
          <div
            v-for="entry in logsLines"
            :key="entry.seq"
            class="log-row"
            :class="'log-stream-' + entry.stream"
          >
            <span class="log-seq">{{ entry.seq }}</span>
            <span class="log-ts">{{ time(entry.ts) }}</span>
            <span class="log-stream">{{ entry.stream }}</span>
            <span class="log-text">{{ entry.text }}</span>
          </div>
        </div>
      </div>
    </el-drawer>

    <ProjectContextDrawer v-model="contextOpen" :project-id="projectId" />

    <el-dialog
      v-model="customizeDepsOpen"
      :title="t('Customize Local Docker Dependencies')"
      width="620px"
      :close-on-click-modal="false"
    >
      <div class="form-stack" data-testid="compose-deps-customize-dialog">
        <p class="meta">
          {{ t('Select which Compose services should be managed as local dev dependencies. App/build/gateway services are excluded by default so they never steal your local debug ports; your choice is saved per project.') }}
        </p>
        <Failure :error="savingDepsConfig.error.value || depsInspecting.error.value" />

        <div v-if="(customizeDialogInspection?.available_compose_files.length ?? 0) > 1" class="two-col">
          <label>{{ t('Compose File') }}
            <el-select
              v-model="customizeDepsDraft.composeFile"
              @change="(val: unknown) => onCustomizeComposeFileChange(String(val))"
            >
              <el-option
                v-for="fname in customizeDialogInspection?.available_compose_files ?? []"
                :key="fname"
                :label="fname"
                :value="fname"
              />
            </el-select>
          </label>
        </div>

        <label class="deps-autostart-toggle">
          <el-checkbox v-model="customizeDepsDraft.autoStart">
            {{ t('Auto-start with app') }}
          </el-checkbox>
        </label>

        <div v-if="customizeDialogInspection" class="deps-customize-list">
          <div
            v-for="svc in customizeDialogInspection.services"
            :key="svc.name"
            class="redetect-item"
            :data-testid="'compose-dep-option-' + svc.name"
          >
            <div class="redetect-item-head">
              <el-checkbox
                :model-value="isDraftDepSelected(svc.name)"
                @change="(val: unknown) => setDraftDepSelected(svc.name, Boolean(val))"
              >
                <strong>{{ svc.name }}</strong>
                <span v-if="svc.engine_label" class="meta"> · {{ svc.engine_label }}</span>
              </el-checkbox>
              <div class="svc-badges">
                <el-tag
                  size="small"
                  :type="svc.role === 'INFRA' ? 'success' : svc.role === 'DEV_TOOL' ? 'info' : 'warning'"
                >
                  {{ composeRoleLabel(svc.role) }}
                </el-tag>
                <el-tag v-for="prof in svc.profiles" :key="prof" size="small" type="info">
                  profile: {{ prof }}
                </el-tag>
                <el-tag v-if="svc.host_ports.length" size="small" type="info">
                  :{{ svc.host_ports.join(', :') }}
                </el-tag>
              </div>
            </div>
            <div class="meta">
              {{ composeReasonLabel(svc.reason_code) }}
              <template v-if="svc.image"> · <code>{{ svc.image }}</code></template>
              <template v-if="svc.runtime_detail"> · {{ svc.runtime_detail }}</template>
            </div>
          </div>
        </div>
      </div>
      <template #footer>
        <div class="toolbar dialog-footer">
          <el-button :disabled="savingDepsConfig.busy.value" @click="resetDraftDepsToDefaults">
            {{ t('Reset to Smart Defaults') }}
          </el-button>
          <el-button :disabled="savingDepsConfig.busy.value" @click="customizeDepsOpen = false">
            {{ t('Cancel') }}
          </el-button>
          <el-button
            type="primary"
            data-testid="save-compose-deps-config-btn"
            :loading="savingDepsConfig.busy.value"
            @click="saveCustomizeComposeDeps"
          >
            {{ t('Save Selection') }}
          </el-button>
        </div>
      </template>
    </el-dialog>
  </section>
</template>

<style scoped>
.local-dev-panel { display: grid; gap: 6px; }
.title-group { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; min-width: 0; flex: 1 1 260px; }
.title-group h2 { display: inline-flex; align-items: center; gap: 8px; margin: 0; font-size: 16px; }
.overview-strip { display: flex; flex-wrap: wrap; gap: 12px; }
.stat-pill { padding: 10px 14px; border-radius: 10px; background: var(--subtle); border: 1px solid var(--border); display: grid; gap: 3px; min-width: 120px; }
.stat-pill strong { font-variant-numeric: tabular-nums; }
.endpoints-pill { flex: 1 1 240px; min-width: 0; }
.endpoint-links { display: flex; flex-wrap: wrap; gap: 10px; }
.endpoint-links a, .endpoint-live a { display: inline-flex; align-items: center; gap: 4px; color: var(--accent); text-decoration: none; font-weight: 600; font-size: 13px; white-space: nowrap; }
.endpoint-links a:hover, .endpoint-live a:hover { text-decoration: underline; }
.deps-bar { display: grid; gap: 8px; padding: 10px 12px; border-radius: 8px; background: var(--subtle); border: 1px dashed var(--border); }
.deps-bar-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; }
.deps-bar-title { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; min-width: 0; }
.deps-bar-controls { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.deps-chip-row { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.deps-compose-file { font-size: 12px; }
.deps-autostart-toggle { display: inline-flex; align-items: center; gap: 6px; cursor: pointer; }
.deps-hint-line { margin: 0; font-size: 12px; }
.deps-customize-list { display: grid; gap: 8px; max-height: 52vh; overflow: auto; padding-right: 2px; }
.topology-bar { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; padding: 8px 12px; border-radius: 8px; background: var(--subtle); font-size: 13px; }
.topo-node { padding: 2px 8px; border-radius: 999px; font-weight: 600; font-size: 12px; white-space: nowrap; font-variant-numeric: tabular-nums; }
.topo-fe { background: var(--success-bg); color: var(--success); }
.topo-be { background: var(--active); color: var(--accent); }
.topo-arrow { color: var(--muted); }
.service-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 340px), 1fr)); gap: 12px; }
.service-card { display: grid; gap: 10px; padding: 14px; border: 1px solid var(--border); border-radius: 10px; background: var(--surface); min-width: 0; transition: border-color .18s var(--ease), box-shadow .18s var(--ease); }
.service-card:hover { border-color: var(--el-color-primary-light-5); }
.svc-title { display: inline-flex; align-items: center; gap: 8px; min-width: 0; flex: 1 1 150px; }
.svc-title strong { overflow-wrap: break-word; min-width: 0; }
.svc-badges { display: inline-flex; align-items: center; gap: 6px; flex-wrap: wrap; flex-shrink: 0; }
.svc-meta { display: grid; gap: 4px; font-size: 13px; min-width: 0; }
.svc-meta .meta { overflow-wrap: break-word; }
.svc-meta code { word-break: break-word; }
.endpoint-live { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.port-check-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-top: 2px; }
.port-owner-text { font-size: 12px; }
.port-hint { font-size: 12px; margin-top: -6px; }
.adv-config-box { display: grid; gap: 10px; padding: 10px; border-radius: 8px; background: var(--subtle); border: 1px dashed var(--border); }
.launch-preview-box { display: grid; gap: 6px; padding: 10px 12px; border-radius: 8px; background: var(--subtle); border: 1px solid var(--border); }
.launch-preview-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.launch-preview-cmd { font-size: 12px; word-break: break-all; }
.bind-badge { margin-left: 4px; vertical-align: middle; }
.extra-endpoint-link { font-size: 12px; opacity: 0.9; }
.quick-fix-box { display: grid; gap: 6px; padding: 10px 12px; border-radius: 8px; border: 1px solid color-mix(in srgb, var(--warning) 36%, transparent); background: var(--warning-bg); }
.quick-fix-text { margin: 0; font-size: 12.5px; line-height: 1.5; color: var(--ink); display: flex; align-items: flex-start; gap: 6px; }
.quick-fix-text svg { margin-top: 2px; flex-shrink: 0; color: var(--warning); }
.quick-fix-actions { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
.failure-card-actions { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin-top: 6px; }
.dropdown-item-label { display: inline-flex; align-items: center; gap: 6px; }
:deep(.dropdown-item-danger) { color: var(--danger); }
:deep(.dropdown-item-danger.is-disabled) { color: var(--el-text-color-placeholder); }
.redetect-item { display: grid; gap: 4px; padding: 10px 12px; border-radius: 8px; border: 1px solid var(--border); background: var(--subtle); }
.redetect-item.is-live-blocked { border-color: color-mix(in srgb, var(--danger) 35%, var(--border)); opacity: .82; }
.redetect-item-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; }
.conflict-summary { display: grid; gap: 6px; padding: 10px 12px; border-radius: 8px; background: var(--subtle); font-size: 13px; }
.conflict-actions-box { display: grid; gap: 10px; padding: 12px; border-radius: 8px; border: 1px solid var(--border); background: var(--surface); }
.custom-port-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.svc-actions { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
.logs-note { font-size: 12px; opacity: 0.85; }
.logs-drawer-body { display: grid; gap: 10px; }
.logs-toolbar { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; }
.logs-meta-tags { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.logs-console { min-height: 220px; max-height: 62vh; overflow: auto; scrollbar-width: thin; padding: 10px 12px; border-radius: 8px; border: 1px solid var(--border); background: var(--subtle); font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; line-height: 1.5; display: grid; gap: 2px; align-content: start; }
.logs-empty { margin: 8px 0; }
.log-row { display: grid; grid-template-columns: minmax(36px, auto) auto 52px minmax(0, 1fr); gap: 8px; align-items: baseline; word-break: break-word; }
.log-seq, .log-ts { color: var(--muted); font-size: 11px; white-space: nowrap; font-variant-numeric: tabular-nums; }
.log-stream { font-weight: 600; text-transform: uppercase; font-size: 10px; }
.log-stream-stderr .log-stream, .log-stream-stderr .log-text { color: var(--danger); }
.log-stream-stdout .log-stream { color: var(--accent); }
.log-text { white-space: pre-wrap; }
.two-col { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
.input-with-action { display: flex; gap: 8px; align-items: center; }
.input-with-action > .el-input { flex: 1; min-width: 0; }
@media (width <= 640px) {
  .two-col { grid-template-columns: minmax(0, 1fr); }
}
</style>
