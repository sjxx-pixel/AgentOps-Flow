<script setup lang="ts">
import { ElInputNumber } from 'element-plus'
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import {
  Activity, AlertTriangle, Archive, ArrowRight, CheckCircle2, ChevronDown, ChevronUp,
  ExternalLink, FileCode2, Laptop, Play, Plus, Radar, RefreshCw, RotateCw,
  Settings, Square, Terminal, Trash2, Unlink,
} from 'lucide-vue-next'
import { ApiError, useApi } from '../api'
import { useAction } from '../async'
import type {
  CheckPortsResult,
  DevelopmentRuntime,
  DevelopmentService,
  ExternalDependencyHint,
  HealthProbeSpec,
  HostCommand,
  HostEnvironments,
  LaunchProfile,
  LocalBindingRuntime,
  LocalServiceStatus,
  PortCheckEntry,
  PortOverrideCapability,
  ProjectLocalWorkspace,
  PythonEnvSpec,
  RuntimeLogLine,
  RuntimeLogsResponse,
  ServiceKind,
} from '../contracts'
import { t, time } from '../i18n'
import { sha256Hex } from '../sha256'
import Failure from './Failure.vue'
import ProjectContextDrawer from './ProjectContextDrawer.vue'
import Status from './Status.vue'

type RuntimeMode = 'python_script' | 'uvicorn' | 'node_script' | 'package_script'
type PythonEnvKind = 'host_default' | 'project_venv' | 'conda' | 'uv'

const props = defineProps<{ projectId: string; isArchived?: boolean; showSnapshotCta?: boolean }>()
const emit = defineEmits<{
  (event: 'loaded', workspace: ProjectLocalWorkspace): void
  (event: 'snapshot-run-ci'): void
}>()

const api = useApi()
const loading = useAction(), acting = useAction(), saving = useAction(), checkingPorts = useAction(), logsLoading = useAction()
const workspace = ref<ProjectLocalWorkspace>()
const busyServiceId = ref('')
const contextOpen = ref(false)
const unbinding = ref<LocalBindingRuntime | null>(null)
const portStatusByPort = ref<Record<string, PortCheckEntry>>({})
const showAdvancedConfig = ref(false)
const conflictDialog = ref(false)
const conflictTarget = ref<LocalServiceStatus | null>(null)
const conflictCustomPort = ref<number>(8081)
const logsOpen = ref(false)
const logsTarget = ref<{ serviceName: string; runtimeId: string; status: string } | null>(null)
const logsData = ref<RuntimeLogsResponse | null>(null)
const logsLines = ref<RuntimeLogLine[]>([])
const logsCursor = ref(0)
const logsAutoRefresh = ref(true)
let timer: number | undefined
let logsTimer: number | undefined

const serviceDialog = ref(false)
const editingService = ref<DevelopmentService>()
const targetBindingId = ref('')
const svcForm = reactive({
  name: '',
  service_kind: 'BACKEND' as ServiceKind,
  relative_root: '.',
  runtime_mode: 'python_script' as RuntimeMode,
  entrypoint: 'main.py',
  python_env_kind: 'host_default' as PythonEnvKind,
  python_venv_dir: '.venv',
  conda_env_name: '',
  package_manager: 'npm' as 'npm' | 'pnpm' | 'yarn',
  script_name: 'dev',
  script_command: 'vite',
  port: 8000,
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
const knownCondaEnvs = computed<string[]>(() => {
  const names = new Set<string>()
  for (const b of workspace.value?.bindings ?? []) {
    const envs = (b.binding.local_stack_evidence_json as { host_environments?: HostEnvironments } | null)?.host_environments
    for (const n of envs?.conda_envs ?? []) names.add(n)
  }
  return [...names].sort()
})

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
  if (lp.kind === 'package_script') {
    return `${lp.executable} run ${lp.script_name ?? 'dev'}`
  }
  const args = (lp.args ?? []).join(' ')
  if (lp.python_env && lp.python_env.kind !== 'host_default') {
    const tag = lp.python_env.kind === 'project_venv'
      ? lp.python_env.relative_dir
      : lp.python_env.kind === 'conda'
        ? `conda:${lp.python_env.env_name}`
        : lp.python_env.kind
    return `[${tag}] ${lp.executable} ${args}`
  }
  return `${lp.executable} ${args}`
}

function endpointFor(item: LocalServiceStatus): string | null {
  const lease = item.latest_runtime?.port_lease
  if (!lease || item.latest_runtime?.status !== 'RUNNING') return null
  const host = lease.bind_address.includes(':') ? `[${lease.bind_address}]` : lease.bind_address
  return `http://${host}:${lease.port}`
}

function friendlyFailure(code?: string | null): string {
  if (!code) return ''
  const translated = t(code)
  return translated === code ? code : `${code} · ${translated}`
}

function load(silent = false) {
  const run = async () => {
    const result = await api.json<ProjectLocalWorkspace>(
      `/local-workspace/projects/${encodeURIComponent(props.projectId)}/workspace`,
    )
    workspace.value = result
    emit('loaded', result)
  }
  if (silent) return run().catch(() => {})
  return loading.run(run)
}

function syncTimer() {
  if (timer !== undefined) {
    window.clearInterval(timer)
    timer = undefined
  }
  if (hasActiveOrTransitioning.value) {
    timer = window.setInterval(() => { void load(true) }, 2000)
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
  const activeStatus = logsData.value?.status ?? logsTarget.value?.status ?? ''
  if (logsOpen.value && logsAutoRefresh.value && ['STARTING', 'RUNNING', 'STOPPING', 'UNKNOWN'].includes(activeStatus)) {
    logsTimer = window.setInterval(() => { void fetchRuntimeLogs(true, true) }, 2000)
  }
}

function fetchRuntimeLogs(incremental = false, silent = false) {
  const target = logsTarget.value
  if (!target) return Promise.resolve()
  const run = async () => {
    const useCursor = incremental && logsCursor.value > 0
    const query = useCursor
      ? `?cursor=${encodeURIComponent(String(logsCursor.value))}&limit=200`
      : '?tail=200'
    const res = await api.json<RuntimeLogsResponse>(
      `/local-workspace/runtimes/${encodeURIComponent(target.runtimeId)}/logs${query}`,
    )
    logsData.value = res
    if (logsTarget.value && logsTarget.value.runtimeId === target.runtimeId) {
      logsTarget.value.status = res.status
    }
    if (useCursor) {
      if (res.lines.length > 0) {
        const merged = [...logsLines.value, ...res.lines]
        const cap = res.max_lines || 500
        logsLines.value = merged.length > cap ? merged.slice(-cap) : merged
      }
    } else {
      logsLines.value = res.lines
    }
    logsCursor.value = res.next_cursor
    syncLogsTimer()
  }
  if (silent) return run().catch(() => {})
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
  if (timer !== undefined) window.clearInterval(timer)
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

const conflictPortInfo = computed<PortCheckEntry | null>(() => {
  const target = conflictTarget.value
  if (!target) return null
  return portStatusByPort.value[String(target.service.launch_profile_json.port)] ?? null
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

async function checkPorts(extraPorts: number[] = []) {
  await checkingPorts.run(async () => {
    const cmds = await api.json<HostCommand[]>(
      `/local-workspace/projects/${encodeURIComponent(props.projectId)}/check-ports`,
      { method: 'POST', body: { bind_address: '127.0.0.1', ...(extraPorts.length ? { extra_ports: extraPorts } : {}) } },
    )
    const merged: Record<string, PortCheckEntry> = { ...portStatusByPort.value }
    for (const cmd of cmds) {
      let current = cmd
      const deadline = Date.now() + 10_000
      while (['PENDING', 'CLAIMED'].includes(current.status) && Date.now() < deadline) {
        await sleep(300)
        current = await api.json<HostCommand>(`/local-workspace/commands/${encodeURIComponent(cmd.id)}`)
      }
      const res = current.result_json as CheckPortsResult | null
      if (current.status === 'SUCCEEDED' && res?.ports) {
        Object.assign(merged, res.ports)
      }
    }
    portStatusByPort.value = merged
  })
}

async function openConflictResolver(item: LocalServiceStatus, refreshPorts = false) {
  conflictTarget.value = item
  if (refreshPorts || !portStatusByPort.value[String(item.service.launch_profile_json.port)]) {
    await checkPorts().catch(() => {})
  }
  const info = portStatusByPort.value[String(item.service.launch_profile_json.port)]
  conflictCustomPort.value = info?.recommended_port ?? Math.min(65535, item.service.launch_profile_json.port + 1)
  acting.error.value = undefined
  conflictDialog.value = true
}

async function startOne(item: LocalServiceStatus, overridePort?: number) {
  const service = item.service
  const defaultPort = service.launch_profile_json.port
  const known = portStatusByPort.value[String(defaultPort)]
  if (overridePort === undefined && known && !known.available) {
    await openConflictResolver(item, false)
    return
  }
  busyServiceId.value = service.id
  try {
    await acting.run(async () => {
      const body: Record<string, unknown> = { bind_address: '127.0.0.1' }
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
        const deadline = Date.now() + 15_000
        while (Date.now() < deadline) {
          await sleep(400)
          const check = await api.json<DevelopmentRuntime>(`/local-workspace/runtimes/${encodeURIComponent(rt.id)}`)
          if (['STOPPED', 'EXITED', 'FAILED'].includes(check.status)) break
        }
      }
      const restartBody: Record<string, unknown> = { bind_address: '127.0.0.1' }
      if (rt?.is_temporary_port && rt.target_port) {
        restartBody.override_port = rt.target_port
      }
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
    for (const { binding, item } of allItems.value) {
      if (binding.host_status === 'ONLINE' && !binding.root_revoked_at && item.service.confirmed_at && !isLive(item.latest_runtime)) {
        await api.json(`/local-workspace/services/${encodeURIComponent(item.service.id)}/start`, {
          method: 'POST',
          idempotencyKey: freshKey('start-all'),
          body: { bind_address: '127.0.0.1' },
        })
      }
    }
    await load(true)
  })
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

function detectMode(lp: LaunchProfile): { mode: RuntimeMode; entrypoint: string } {
  if (lp.kind === 'package_script') {
    return { mode: 'package_script', entrypoint: lp.script_name ?? 'dev' }
  }
  const args = lp.args ?? []
  if (lp.executable.toLowerCase().startsWith('node')) {
    return { mode: 'node_script', entrypoint: args[0] ?? 'index.js' }
  }
  if (args[0] === '-m' && args[1] === 'uvicorn') {
    return { mode: 'uvicorn', entrypoint: args[2] ?? 'main:app' }
  }
  return { mode: 'python_script', entrypoint: args[0] ?? 'main.py' }
}

function buildPythonEnv(): PythonEnvSpec | undefined {
  if (svcForm.python_env_kind === 'host_default') return undefined
  if (svcForm.python_env_kind === 'uv') return { kind: 'uv' }
  if (svcForm.python_env_kind === 'project_venv') {
    return { kind: 'project_venv', relative_dir: svcForm.python_venv_dir.trim() || '.venv' }
  }
  return { kind: 'conda', env_name: svcForm.conda_env_name.trim() }
}

async function buildLaunchProfile(): Promise<LaunchProfile> {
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
    }
  }
  const entry = svcForm.entrypoint.trim()
  if (svcForm.runtime_mode === 'node_script') {
    return { executable: 'node', args: [entry], port: Number(svcForm.port), shell: false }
  }
  const pyEnv = buildPythonEnv()
  if (svcForm.runtime_mode === 'uvicorn') {
    return {
      executable: 'python',
      args: ['-m', 'uvicorn', entry],
      port: Number(svcForm.port),
      shell: false,
      ...(pyEnv ? { python_env: pyEnv } : {}),
    }
  }
  return {
    executable: 'python',
    args: [entry],
    port: Number(svcForm.port),
    shell: false,
    ...(pyEnv ? { python_env: pyEnv } : {}),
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
  Object.assign(svcForm, {
    name: '',
    service_kind: 'BACKEND',
    relative_root: '.',
    runtime_mode: 'python_script',
    entrypoint: 'main.py',
    python_env_kind: 'host_default',
    python_venv_dir: '.venv',
    conda_env_name: knownCondaEnvs.value[0] ?? '',
    package_manager: 'npm',
    script_name: 'dev',
    script_command: 'vite',
    port: 8100,
    probe_kind: 'HTTP',
    probe_path: '/health',
    probe_interval: 5,
    probe_timeout: 2,
  })
  showAdvancedConfig.value = false
  saving.error.value = undefined
  serviceDialog.value = true
}

function openConfigureService(service: DevelopmentService) {
  editingService.value = service
  targetBindingId.value = service.binding_id
  const lp = service.launch_profile_json
  const parsed = detectMode(lp)
  const pyEnv = lp.python_env
  Object.assign(svcForm, {
    name: service.name,
    service_kind: service.service_kind,
    relative_root: service.relative_root,
    runtime_mode: parsed.mode,
    entrypoint: parsed.entrypoint,
    python_env_kind: pyEnv?.kind ?? 'host_default',
    python_venv_dir: pyEnv?.kind === 'project_venv' ? pyEnv.relative_dir : '.venv',
    conda_env_name: pyEnv?.kind === 'conda' ? pyEnv.env_name : (knownCondaEnvs.value[0] ?? ''),
    package_manager: (lp.kind === 'package_script' && ['npm', 'pnpm', 'yarn'].includes(lp.executable) ? lp.executable : 'npm') as 'npm' | 'pnpm' | 'yarn',
    script_name: lp.script_name ?? 'dev',
    script_command: lp.script_command ?? 'vite',
    port: lp.port,
    probe_kind: service.health_probe_json?.kind ?? 'NONE',
    probe_path: service.health_probe_json?.path ?? '/health',
    probe_interval: service.health_probe_json?.interval_seconds ?? 5,
    probe_timeout: service.health_probe_json?.timeout_seconds ?? 2,
  })
  showAdvancedConfig.value = false
  saving.error.value = undefined
  serviceDialog.value = true
}

function saveAndConfirmService() {
  return saving.run(async () => {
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
        <Status v-if="workspace" :value="workspace.summary.overall_status" />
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
          <Play :size="14" />{{ t('Start All') }}
        </el-button>
        <el-button v-if="canStopAny" size="small" type="danger" plain :loading="acting.busy.value" @click="stopAll">
          <Square :size="14" />{{ t('Stop All') }}
        </el-button>
        <el-button
          v-if="!isArchived && allItems.length && workspace?.summary.host_status === 'ONLINE'"
          size="small"
          :loading="checkingPorts.busy.value"
          @click="checkPorts()"
        >
          <Radar v-if="!checkingPorts.busy.value" :size="14" />{{ t('Check Ports') }}
        </el-button>
        <el-button v-if="!isArchived && workspace?.bindings.length" size="small" @click="openCreateService">
          <Plus :size="14" />{{ t('Add Service') }}
        </el-button>
        <el-button
          v-if="workspace?.bindings.length"
          size="small"
          type="danger"
          plain
          data-testid="unbind-directory-btn"
          :disabled="canStopAny || acting.busy.value"
          @click="unbinding = workspace.bindings[0]"
        >
          <Unlink :size="14" />{{ t('Unbind Directory') }}
        </el-button>
        <el-button size="small" @click="contextOpen = true">
          <FileCode2 :size="14" />{{ t('Project Context') }}
        </el-button>
        <el-button size="small" :loading="loading.busy.value" @click="load(false)">
          <RefreshCw v-if="!loading.busy.value" :size="14" />{{ t('Refresh') }}
        </el-button>
      </div>
    </div>

    <Failure :error="loading.error.value || acting.error.value || checkingPorts.error.value" />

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

      <div v-if="externalDependencies.length" class="deps-bar section-gap" data-testid="external-deps-bar">
        <span class="meta">{{ t('External Dependencies (Manual)') }}:</span>
        <el-tag v-for="dep in externalDependencies" :key="dep.name" size="small" type="warning">
          {{ dep.name }} ({{ dep.source }})
        </el-tag>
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
              <Status v-if="item.latest_runtime?.status === 'RUNNING'" :value="item.latest_runtime.health_status" />
            </div>
          </div>

          <div class="svc-meta">
            <div v-if="endpointFor(item)" class="endpoint-live">
              <a :href="endpointFor(item)!" target="_blank" rel="noopener noreferrer">
                {{ endpointFor(item) }} <ExternalLink :size="13" />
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
              v-if="!isLive(item.latest_runtime) && portStatusByPort[String(item.service.launch_profile_json.port)]"
              class="port-check-row"
            >
              <el-tag
                size="small"
                :type="portStatusByPort[String(item.service.launch_profile_json.port)].available ? 'success' : 'warning'"
              >
                {{ t(portStatusByPort[String(item.service.launch_profile_json.port)].available ? 'Port Available' : 'Port Occupied Externally') }}
              </el-tag>
              <span
                v-if="!portStatusByPort[String(item.service.launch_profile_json.port)].available"
                class="meta port-owner-text"
              >
                {{ portOwnerLabel(portStatusByPort[String(item.service.launch_profile_json.port)]) }}
              </span>
              <el-button
                v-if="!portStatusByPort[String(item.service.launch_profile_json.port)].available && item.service.confirmed_at && !isArchived"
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
            v-if="item.latest_runtime?.failure_reason"
            type="error"
            :closable="false"
            :title="friendlyFailure(item.latest_runtime.failure_reason)"
          >
            <template
              v-if="['PORT_IN_USE_EXTERNAL', 'PORT_LEASE_CONFLICT'].includes(item.latest_runtime.failure_reason) && item.service.confirmed_at && !isArchived"
              #default
            >
              <el-button size="small" type="warning" plain style="margin-top: 6px" @click="openConflictResolver(item, true)">
                <AlertTriangle :size="13" />{{ t('Resolve Port Conflict') }}
              </el-button>
            </template>
          </el-alert>
          <el-alert
            v-else-if="binding.host_status !== 'ONLINE'"
            type="warning"
            :closable="false"
            :title="t('HOST_UNAVAILABLE')"
          />

          <div class="svc-actions">
            <template v-if="!item.service.confirmed_at">
              <el-button size="small" type="primary" :disabled="isArchived" @click="openConfigureService(item.service)">
                <CheckCircle2 :size="14" />{{ t('Review & Confirm') }}
              </el-button>
              <el-button size="small" text type="danger" :disabled="isArchived" @click="removeService(item.service)">
                <Trash2 :size="14" />{{ t('Delete Service') }}
              </el-button>
            </template>
            <template v-else-if="isLive(item.latest_runtime)">
              <el-button
                size="small"
                type="danger"
                plain
                :loading="busyServiceId === item.service.id"
                @click="item.latest_runtime && stopOne(item.latest_runtime, item.service.id)"
              >
                <Square :size="14" />{{ t('Stop') }}
              </el-button>
              <el-button
                v-if="item.latest_runtime?.status === 'RUNNING'"
                size="small"
                :loading="busyServiceId === item.service.id"
                :disabled="binding.host_status !== 'ONLINE' || !!binding.root_revoked_at || isArchived"
                @click="restartOne(item)"
              >
                <RotateCw :size="14" />{{ item.latest_runtime?.is_temporary_port ? t('Restart (Keep Temporary Port)') : t('Restart') }}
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
                <Play :size="14" />{{ t('Start') }}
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
      width="580px"
      :close-on-click-modal="false"
    >
      <Failure :error="saving.error.value" />
      <form class="form-stack" @submit.prevent="saveAndConfirmService">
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
              <el-option value="uvicorn" :label="t('Python Uvicorn (ASGI)')" />
              <el-option value="node_script" :label="t('Node.js Script (.js/.mjs/.cjs)')" />
              <el-option value="package_script" :label="t('Node Package Script (npm/pnpm/yarn)')" />
            </el-select>
          </label>
          <label>{{ t('Default Port') }}
            <ElInputNumber v-model="svcForm.port" :min="1" :max="65535" controls-position="right" style="width: 100%" />
          </label>
        </div>
        <p class="meta port-hint">{{ formPortHint }}</p>

        <template v-if="svcForm.runtime_mode === 'python_script' || svcForm.runtime_mode === 'uvicorn'">
          <label>{{ t('Entrypoint') }}
            <el-input
              v-model="svcForm.entrypoint"
              :placeholder="svcForm.runtime_mode === 'uvicorn' ? 'api.main:app' : 'main.py'"
              required
            />
          </label>
          <div class="two-col">
            <label>{{ t('Python Environment') }}
              <el-select v-model="svcForm.python_env_kind">
                <el-option value="host_default" :label="t('Host Default Python')" />
                <el-option value="project_venv" :label="t('Project Virtualenv (.venv / venv)')" />
                <el-option value="conda" :label="t('Conda Environment')" />
                <el-option value="uv" :label="t('uv (uv run --no-sync)')" />
              </el-select>
            </label>
            <label v-if="svcForm.python_env_kind === 'project_venv'">{{ t('Venv Relative Directory') }}
              <el-input v-model="svcForm.python_venv_dir" placeholder=".venv" required />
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
          <el-alert
            type="warning"
            :closable="false"
            :title="t('Package scripts run project-defined commands under your local OS user (trusted local projects only). script_sha256 pins the confirmed script against silent drift and is not an OS sandbox.')"
          />
        </template>

        <div>
          <el-button size="small" text @click="showAdvancedConfig = !showAdvancedConfig">
            <component :is="showAdvancedConfig ? ChevronUp : ChevronDown" :size="14" />
            {{ t(showAdvancedConfig ? 'Hide Advanced' : 'Advanced Options') }}
          </el-button>
        </div>

        <div v-if="showAdvancedConfig" class="adv-config-box">
          <div class="two-col">
            <label>{{ t('Service Role') }}
              <el-select v-model="svcForm.service_kind">
                <el-option v-for="k in ['FRONTEND', 'BACKEND', 'FULLSTACK', 'WORKER', 'AGENT', 'OTHER']" :key="k" :value="k" :label="t(k)" />
              </el-select>
            </label>
            <label>{{ t('Health Check') }}
              <el-select v-model="svcForm.probe_kind">
                <el-option value="HTTP" label="HTTP" />
                <el-option value="TCP" label="TCP" />
                <el-option value="NONE" :label="t('No Health Probe')" />
              </el-select>
            </label>
          </div>
          <label v-if="svcForm.probe_kind === 'HTTP'">{{ t('Probe Path') }}
            <el-input v-model="svcForm.probe_path" placeholder="/health" />
          </label>
        </div>
        <p class="meta">{{ t('Trusted local project only (shell=False, no shell command execution).') }}</p>
      </form>
      <template #footer>
        <div class="toolbar">
          <el-button :disabled="saving.busy.value" @click="serviceDialog = false">{{ t('Cancel') }}</el-button>
          <el-button type="primary" :loading="saving.busy.value" @click="saveAndConfirmService">{{ t('Save & Confirm') }}</el-button>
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
          <div><strong>{{ t('Conflicted Port') }}:</strong> <code>127.0.0.1:{{ conflictTarget.service.launch_profile_json.port }}</code></div>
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
              <Play :size="14" />{{ t('Start Temporarily on Recommended Port') }} (:{{ conflictPortInfo.recommended_port }})
            </el-button>
            <p v-else class="meta">{{ t('No nearby free port found automatically; enter a custom port below.') }}</p>

            <div class="custom-port-row">
              <ElInputNumber v-model="conflictCustomPort" :min="1" :max="65535" controls-position="right" style="width: 150px" />
              <el-button
                data-testid="start-custom-port-btn"
                :loading="acting.busy.value"
                @click="startWithCustomPort"
              >
                <Play :size="14" />{{ t('Start on Custom Temporary Port') }}
              </el-button>
            </div>
          </div>
        </template>
      </div>
      <template #footer>
        <div class="toolbar">
          <el-button :disabled="acting.busy.value" @click="conflictDialog = false">{{ t('Cancel') }}</el-button>
          <el-button :disabled="acting.busy.value" @click="editPermanentFromConflict">
            <Settings :size="14" />{{ t('Edit Permanent Config') }}
          </el-button>
        </div>
      </template>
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

        <div v-loading="logsLoading.busy.value && !logsLines.length" class="logs-console" data-testid="local-runtime-logs-console">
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
  </section>
</template>

<style scoped>
.local-dev-panel { display: grid; gap: 6px; }
.title-group { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; min-width: 0; flex: 1 1 260px; }
.title-group h2 { display: inline-flex; align-items: center; gap: 8px; margin: 0; font-size: 16px; }
.overview-strip { display: flex; flex-wrap: wrap; gap: 12px; }
.stat-pill { padding: 10px 14px; border-radius: 10px; background: var(--subtle); border: 1px solid var(--border); display: grid; gap: 3px; min-width: 120px; }
.endpoints-pill { flex: 1 1 240px; min-width: 0; }
.endpoint-links { display: flex; flex-wrap: wrap; gap: 10px; }
.endpoint-links a, .endpoint-live a { display: inline-flex; align-items: center; gap: 4px; color: var(--primary, #2563eb); text-decoration: none; font-weight: 600; font-size: 13px; white-space: nowrap; }
.endpoint-links a:hover, .endpoint-live a:hover { text-decoration: underline; }
.deps-bar { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; padding: 8px 12px; border-radius: 8px; background: var(--subtle); border: 1px dashed var(--border); }
.topology-bar { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; padding: 8px 12px; border-radius: 8px; background: var(--subtle); font-size: 13px; }
.topo-node { padding: 2px 8px; border-radius: 999px; font-weight: 600; font-size: 12px; white-space: nowrap; }
.topo-fe { background: rgba(16, 185, 129, 0.14); color: var(--success, #059669); }
.topo-be { background: rgba(37, 99, 235, 0.12); color: var(--primary, #2563eb); }
.topo-arrow { color: var(--muted); }
.service-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 340px), 1fr)); gap: 12px; }
.service-card { display: grid; gap: 10px; padding: 14px; border: 1px solid var(--border); border-radius: 10px; background: var(--surface); min-width: 0; }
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
.conflict-summary { display: grid; gap: 6px; padding: 10px 12px; border-radius: 8px; background: var(--subtle); font-size: 13px; }
.conflict-actions-box { display: grid; gap: 10px; padding: 12px; border-radius: 8px; border: 1px solid var(--border); background: var(--surface); }
.custom-port-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.svc-actions { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
.logs-note { font-size: 12px; opacity: 0.85; }
.logs-drawer-body { display: grid; gap: 10px; }
.logs-toolbar { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; }
.logs-meta-tags { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.logs-console { min-height: 220px; max-height: 62vh; overflow: auto; padding: 10px 12px; border-radius: 8px; border: 1px solid var(--border); background: var(--subtle); font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; line-height: 1.5; display: grid; gap: 2px; align-content: start; }
.logs-empty { margin: 8px 0; }
.log-row { display: grid; grid-template-columns: 36px auto 52px minmax(0, 1fr); gap: 8px; align-items: baseline; word-break: break-word; }
.log-seq, .log-ts { color: var(--muted); font-size: 11px; white-space: nowrap; }
.log-stream { font-weight: 600; text-transform: uppercase; font-size: 10px; }
.log-stream-stderr .log-stream, .log-stream-stderr .log-text { color: var(--danger, #dc2626); }
.log-stream-stdout .log-stream { color: var(--primary, #2563eb); }
.log-text { white-space: pre-wrap; }
.two-col { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
@media (width <= 640px) {
  .two-col { grid-template-columns: minmax(0, 1fr); }
}
</style>
