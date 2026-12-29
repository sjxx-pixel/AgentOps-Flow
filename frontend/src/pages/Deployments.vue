<script setup lang="ts">
import { ElInputNumber, ElPopover, ElTable, ElTableColumn } from 'element-plus'
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ApiError, useApi } from '../api'
import { useAction } from '../async'
import {
  environmentPath,
  isSnapshotRun,
  projectPath,
  releasePath,
  type BackupTargetType,
  type ComposeDeploymentOptions,
  type ComposeManifestServiceItem,
  type ComposeManifestServicesResponse,
  type Credential,
  type DataBootstrapJob,
  type DeploymentEnvironment,
  type DeploymentEnvironmentWritePayload,
  type EnvironmentDecommissionRequest,
  type Project,
  type ProtectionLevel,
  type Release,
  type ReleaseCancelRequest,
  type ReleaseLineage,
  type Run,
  type StackProfile,
} from '../contracts'
import { useLatest } from '../evaluation'
import { t, time } from '../i18n'
import { projectSectionPath } from '../navigation'
import { useProjectContext } from '../projectContext'
import { CircleHelp, Database, Plus, RefreshCw } from 'lucide-vue-next'
import ProjectChoices from '../components/ProjectChoices.vue'
import ProjectHeader from '../components/ProjectHeader.vue'
import Failure from '../components/Failure.vue'
import ReleaseLineageDrawer from '../components/ReleaseLineage.vue'
import Status from '../components/Status.vue'

const DeploymentEnvironmentColumn = ElTableColumn<DeploymentEnvironment>
const ReleaseColumn = ElTableColumn<Release>

const props = defineProps<{ id?: string; initialProject?: string }>()
const api = useApi()
const route = useRoute()
const router = useRouter()
const projectContext = useProjectContext()
const project = ref(props.id ?? props.initialProject ?? ''), revision = ref(0), lineageId = ref(''), lineageRevision = ref(0)
const environmentOpen = ref(false), releaseOpen = ref(false), drawerOpen = ref(false), decommissionOpen = ref(false), cancelReleaseOpen = ref(false)
const rollbackCompatOpen = ref(false), bootstrapOpen = ref(false)
const editingId = ref<string | null>(null), editingVersion = ref(1)
const decommissionTarget = ref<DeploymentEnvironment | null>(null)
const decommissionDraft = reactive({ reason: '', confirm_external_stopped: false })
const cancelReleaseTarget = ref<Release | null>(null)
const cancelReleaseDraft = reactive({ reason: '' })
const rollbackCompatTarget = ref<Release | null>(null)
const rollbackCompatConfirmed = ref(false)
const bootstrapTarget = ref<DeploymentEnvironment | null>(null)
const bootstrapJobs = ref<DataBootstrapJob[]>([])
const bootstrapLoading = ref(false)
const bootstrapFile = ref<File | null>(null)
const bootstrapDraft = reactive({
  source_kind: 'HOST_PATH' as 'HOST_PATH' | 'DIRECT_UPLOAD',
  payload_kind: 'SQLITE_DB' as 'SQLITE_DB' | 'DIRECTORY_ARCHIVE' | 'SQL_DUMP',
  mode: 'IF_EMPTY' as 'IF_EMPTY' | 'BACKUP_AND_REPLACE',
  target_service: '',
  target_path: '/var/lib/aof-data/app.sqlite3',
  source_relative_path: '',
  confirm_environment_name: '',
  reason: '',
})
const environment = reactive({
  name: '',
  require_manual_approval: false,
  protection_level: 'STANDARD' as ProtectionLevel,
  deploy_mode: 'REPO_COMPOSE' as 'MANAGED_IMAGE' | 'REPO_COMPOSE',
  target_type: 'LOCAL_COMPOSE' as 'LOCAL_COMPOSE' | 'REMOTE_SSH_COMPOSE',
  compose_file: 'docker-compose.yml',
  entry_service: '',
  container_port: 8080,
  probe_mode: 'HTTP' as 'HTTP' | 'TCP',
  health_path: '/health',
  ready_path: '',
  env_text: '',
  existing_env_keys: [] as string[],
  removed_env_keys: [] as string[],
  bind_prefixes_text: '',
  ssh_host: '',
  ssh_port: 22,
  ssh_user: 'root',
  ssh_credential_id: null as string | null,
  ssh_known_hosts: '',
  remote_deploy_dir: '',
  migration_enabled: false,
  migration_service: '',
  migration_command_text: '',
  migration_timeout_seconds: 120,
  migration_backup_before_run: true,
  migration_backup_target_type: 'NONE' as BackupTargetType,
  migration_backup_target_path: '',
})
const _SHELL_LAUNCHERS = new Set(['sh', 'bash', 'dash', 'zsh', 'ash', 'ksh', 'cmd', 'cmd.exe', 'powershell', 'powershell.exe', 'pwsh', 'pwsh.exe'])
function parseMigrationArgv(raw: string): string[] {
  const tokens: string[] = []
  const re = /"([^"]*)"|'([^']*)'|(\S+)/g
  let match: RegExpExecArray | null
  while ((match = re.exec(raw)) !== null) {
    const val = (match[1] ?? match[2] ?? match[3] ?? '').trim()
    if (val) tokens.push(val)
  }
  return tokens
}
const parsedMigrationArgv = computed(() => parseMigrationArgv(environment.migration_command_text))
const migrationCommandWarning = computed(() => {
  if (!environment.migration_enabled || !environment.migration_command_text.trim()) return ''
  const raw = environment.migration_command_text.trim()
  if (/&&|\|\||[;|`]|\$\(|\$\{/.test(raw)) {
    return t('Chained shell syntax (&&, ;, |, $()) is blocked for security. Encapsulate multi-step migration logic into a versioned repository script (e.g. python scripts/migrate.py) and invoke it directly.')
  }
  const first = (parsedMigrationArgv.value[0] ?? '').replace(/\\/g, '/').split('/').pop()?.toLowerCase() ?? ''
  if (_SHELL_LAUNCHERS.has(first)) {
    return t('Shell launchers (sh / bash / cmd / powershell) are forbidden. Call your migration tool directly (e.g. alembic upgrade head) or put multi-step logic into scripts/migrate.py in your repository.')
  }
  return ''
})
const isProdEnvName = computed(() => ['prod', 'production'].includes(environment.name.trim().toLowerCase()))
watch(isProdEnvName, isProd => {
  if (isProd) {
    environment.protection_level = 'PROTECTED'
    environment.require_manual_approval = true
  }
})
const draft = reactive({ environment_id: '', pipeline_run_id: '', image_tag: '', image_digest: '' })
const action = useAction()
const membership = useLatest(
  () => '',
  (_, signal) => api.json<{ role?: string }>('/auth/me', { signal }).catch(() => undefined),
)
const isAdmin = computed(() => membership.data.value?.role === 'admin')
const projects = useLatest(() => '', (_, signal) => projectContext.loadProjects(api, { signal }))
watch(projects.data, list => {
  if (!project.value && list?.length && route && route.path === '/deployments') {
    const active = projectContext.activeProjects
    const preferred = active.find(p => p.id === projectContext.resolvedId)?.id ?? active[0]?.id ?? ''
    if (!preferred) return
    project.value = preferred
    if (router) void router.replace(projectSectionPath(preferred, 'deployments'))
  }
})
const sshCredentials = useLatest(
  () => (environmentOpen.value ? 'vault' : ''),
  async (flag, signal) => (flag ? (await api.all<Credential>('/credentials', signal)).filter(c => c.kind === 'ssh') : []),
)
const stackInfo = useLatest(
  () => project.value,
  (id, signal) => (id ? api.json<StackProfile>(projectPath(id) + '/stack-profile', { signal }).catch(() => undefined) : Promise.resolve(undefined)),
)
const scope = () => [project.value, revision.value] as const
const sameProject = {
  keepPrevious: (next: ReturnType<typeof scope>, previous?: ReturnType<typeof scope>) => Boolean(previous && next[0] === previous[0]),
}
const environments = useLatest(scope,
  ([id], signal) => id ? api.all<DeploymentEnvironment>(projectPath(id) + '/environments', signal) : Promise.resolve([]), sameProject)
const releases = useLatest(scope,
  ([id], signal) => id ? api.all<Release>(projectPath(id) + '/releases', signal) : Promise.resolve([]), sameProject)
const runs = useLatest(() => releaseOpen.value ? project.value : '', async (id, signal) =>
  id ? (await api.all<Run>(projectPath(id) + '/runs', signal))
    .filter(item => item.trigger_type !== 'REMEDIATION' && item.commit_sha && (item.status === 'SUCCEEDED' || item.status === 'WAIVED')) : [])
const lineage = useLatest(() => [drawerOpen.value ? lineageId.value : '', lineageRevision.value] as const,
  ([id], signal) => id ? api.json<ReleaseLineage>(releasePath(id) + '/lineage', { signal }) : Promise.resolve(undefined),
  { keepPrevious: (next, previous) => Boolean(previous && next[0] && next[0] === previous[0]) })
const selectedRun = computed(() => runs.data.value?.find(run => run.id === draft.pipeline_run_id))
const environmentById = computed(() => new Map(environments.data.value?.map(item => [item.id, item])))
const selectedEnv = computed(() => environmentById.value.get(draft.environment_id))
const isRepoComposeRelease = computed(() => selectedEnv.value?.deploy_mode === 'REPO_COMPOSE')

const DIGEST_LOCKED_IMAGE_RE = /@sha256:[0-9a-f]{64}$/
const PROFILE_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/
const SERVICE_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/
const KNOWN_INFRA_NAMES = new Set(['postgres', 'postgresql', 'db', 'mysql', 'mariadb', 'redis', 'mongodb', 'mongo', 'minio', 'qdrant', 'rabbitmq', 'milvus', 'etcd'])

const composeManifest = ref<ComposeManifestServicesResponse | null>(null)
const composeManifestBusy = ref(false)
let composeManifestSeq = 0
const composeOptionsMode = ref<'ALL_DEFAULT' | 'CUSTOM_SUBSET'>('ALL_DEFAULT')
const checkedComposeServices = ref<string[]>([])
const activeComposeProfiles = ref<string[]>([])
const composeImageOverrides = ref<Record<string, string>>({})
const customProfileInput = ref('')
const manualOverrideService = ref('')

const effectiveProtectionLevel = computed<ProtectionLevel>(() =>
  isProdEnvName.value ? 'PROTECTED' : environment.protection_level,
)

const displayedComposeServices = computed<ComposeManifestServiceItem[]>(() => {
  const byName = new Map<string, ComposeManifestServiceItem>()
  for (const svc of composeManifest.value?.services ?? []) {
    if (svc && typeof svc.name === 'string' && svc.name.trim()) {
      byName.set(svc.name, {
        name: svc.name,
        image: svc.image ?? null,
        has_build: Boolean(svc.has_build),
        is_infra: Boolean(svc.is_infra),
        profiles: Array.isArray(svc.profiles) ? svc.profiles : [],
        ports: Array.isArray(svc.ports) ? svc.ports : [],
      })
    }
  }
  const fallbackNames = new Set<string>()
  if (byName.size === 0) {
    for (const s of stackInfo.data.value?.effective.compose_services ?? []) {
      if (s.trim()) fallbackNames.add(s.trim())
    }
  }
  for (const s of checkedComposeServices.value) {
    if (s.trim()) fallbackNames.add(s.trim())
  }
  for (const s of Object.keys(composeImageOverrides.value)) {
    if (s.trim()) fallbackNames.add(s.trim())
  }
  const entry = environment.entry_service.trim()
  if (entry && (byName.size === 0 || composeOptionsMode.value === 'CUSTOM_SUBSET')) {
    fallbackNames.add(entry)
  }
  for (const name of fallbackNames) {
    if (!byName.has(name)) {
      byName.set(name, {
        name,
        image: null,
        has_build: false,
        is_infra: KNOWN_INFRA_NAMES.has(name.toLowerCase()),
        profiles: [],
        ports: [],
      })
    }
  }
  return Array.from(byName.values())
})

const detectedServices = computed(() => {
  const merged = new Set<string>(stackInfo.data.value?.effective.compose_services ?? [])
  for (const svc of composeManifest.value?.services ?? []) {
    if (svc?.name) merged.add(svc.name)
  }
  return Array.from(merged)
})

const allAvailableProfiles = computed<string[]>(() => {
  const set = new Set<string>(composeManifest.value?.available_profiles ?? [])
  for (const svc of composeManifest.value?.services ?? []) {
    for (const p of svc.profiles ?? []) {
      if (p) set.add(p)
    }
  }
  for (const p of activeComposeProfiles.value) {
    if (p) set.add(p)
  }
  return Array.from(set)
})

const defaultActiveServiceNames = computed<string[]>(() => {
  const entry = environment.entry_service.trim()
  return displayedComposeServices.value
    .filter(svc =>
      svc.name === entry
      || svc.profiles.length === 0
      || svc.profiles.some(p => activeComposeProfiles.value.includes(p)),
    )
    .map(svc => svc.name)
})

function isEntryService(name: string): boolean {
  const entry = environment.entry_service.trim()
  return Boolean(entry) && name === entry
}

function isComposeServiceChecked(name: string): boolean {
  if (isEntryService(name)) return true
  if (composeOptionsMode.value === 'ALL_DEFAULT') {
    return defaultActiveServiceNames.value.includes(name)
  }
  return checkedComposeServices.value.includes(name)
}

function syncComposeSelectionMode(nextChecked: string[]) {
  const entry = environment.entry_service.trim()
  const normalized = Array.from(new Set(entry ? [...nextChecked, entry] : nextChecked))
  const defaults = defaultActiveServiceNames.value
  const sameAsDefaults =
    defaults.length > 0
    && normalized.length === defaults.length
    && defaults.every(s => normalized.includes(s))
  if (sameAsDefaults) {
    composeOptionsMode.value = 'ALL_DEFAULT'
    checkedComposeServices.value = []
  } else {
    composeOptionsMode.value = 'CUSTOM_SUBSET'
    checkedComposeServices.value = normalized
  }
}

function toggleComposeService(name: string, checked: boolean) {
  if (isEntryService(name)) return
  const current = composeOptionsMode.value === 'ALL_DEFAULT'
    ? [...defaultActiveServiceNames.value]
    : [...checkedComposeServices.value]
  const next = checked
    ? Array.from(new Set([...current, name]))
    : current.filter(item => item !== name)
  syncComposeSelectionMode(next)
}

function toggleComposeProfile(profile: string, checked: boolean) {
  const nextProfiles = checked
    ? Array.from(new Set([...activeComposeProfiles.value, profile]))
    : activeComposeProfiles.value.filter(p => p !== profile)
  activeComposeProfiles.value = nextProfiles
  if (composeOptionsMode.value === 'CUSTOM_SUBSET') {
    let nextChecked = [...checkedComposeServices.value]
    for (const svc of displayedComposeServices.value) {
      if (!svc.profiles.includes(profile)) continue
      if (checked) {
        if (!nextChecked.includes(svc.name)) nextChecked.push(svc.name)
      } else if (!isEntryService(svc.name) && !svc.profiles.some(p => nextProfiles.includes(p))) {
        nextChecked = nextChecked.filter(s => s !== svc.name)
      }
    }
    syncComposeSelectionMode(nextChecked)
  }
}

function addCustomComposeProfile() {
  const raw = customProfileInput.value.trim()
  if (!raw || !PROFILE_NAME_RE.test(raw)) return
  customProfileInput.value = ''
  toggleComposeProfile(raw, true)
}

function addManualOverrideService() {
  const raw = manualOverrideService.value.trim()
  if (!raw || !SERVICE_NAME_RE.test(raw)) return
  if (!(raw in composeImageOverrides.value)) {
    composeImageOverrides.value = { ...composeImageOverrides.value, [raw]: '' }
  }
  manualOverrideService.value = ''
}

const cleanedImageOverrides = computed<Record<string, string>>(() => {
  const out: Record<string, string> = {}
  for (const [svc, img] of Object.entries(composeImageOverrides.value)) {
    const k = svc.trim()
    const v = (img ?? '').trim()
    if (k && v) out[k] = v
  }
  return out
})

const invalidProtectedOverrideServices = computed<string[]>(() => {
  if (effectiveProtectionLevel.value !== 'PROTECTED') return []
  return Object.entries(cleanedImageOverrides.value)
    .filter(([, img]) => !DIGEST_LOCKED_IMAGE_RE.test(img))
    .map(([svc]) => svc)
})

function buildComposeOptionsPayload(): ComposeDeploymentOptions {
  const entry = environment.entry_service.trim()
  let selected_services: string[] = []
  if (composeOptionsMode.value === 'CUSTOM_SUBSET') {
    const ordered = displayedComposeServices.value
      .map(s => s.name)
      .filter(name => checkedComposeServices.value.includes(name) || name === entry)
    for (const extra of checkedComposeServices.value) {
      if (extra && !ordered.includes(extra)) ordered.push(extra)
    }
    if (entry && !ordered.includes(entry)) ordered.push(entry)
    selected_services = ordered
  }
  return {
    selected_services,
    compose_profiles: Array.from(new Set(activeComposeProfiles.value.filter(Boolean))),
    image_overrides: { ...cleanedImageOverrides.value },
  }
}

function hasActiveComposeOptions(env?: DeploymentEnvironment | null): boolean {
  const opts = env?.compose_options
  if (!opts) return false
  return (
    (opts.selected_services?.length ?? 0) > 0
    || (opts.compose_profiles?.length ?? 0) > 0
    || Object.keys(opts.image_overrides ?? {}).length > 0
  )
}

function formatImageBadge(image: string): string {
  const digestIdx = image.indexOf('@sha256:')
  if (digestIdx >= 0 && image.length > digestIdx + 20) {
    return `${image.slice(0, digestIdx + 20)}…`
  }
  return image
}

async function loadComposeManifest() {
  if (!project.value || environment.deploy_mode !== 'REPO_COMPOSE') return
  const seq = ++composeManifestSeq
  composeManifestBusy.value = true
  try {
    const cf = environment.compose_file.trim() || 'docker-compose.yml'
    const data = await api.json<ComposeManifestServicesResponse>(
      `${projectPath(project.value)}/compose-manifest-services?compose_file=${encodeURIComponent(cf)}`,
    )
    if (seq !== composeManifestSeq || !environmentOpen.value || environment.deploy_mode !== 'REPO_COMPOSE') return
    if (
      data
      && typeof data === 'object'
      && Array.isArray(data.services)
    ) {
      composeManifest.value = {
        compose_file: typeof data.compose_file === 'string' ? data.compose_file : cf,
        exists: Boolean(data.exists),
        services: data.services,
        available_profiles: Array.isArray(data.available_profiles) ? data.available_profiles : [],
        detected_dependencies: Array.isArray(data.detected_dependencies) ? data.detected_dependencies : [],
      }
      if (!environment.entry_service.trim()) {
        const firstApp = data.services.find(s => !s.is_infra)?.name ?? data.services[0]?.name ?? ''
        if (firstApp) environment.entry_service = firstApp
      }
    } else {
      composeManifest.value = null
    }
  } catch {
    if (seq !== composeManifestSeq) return
    composeManifest.value = null
  } finally {
    if (seq === composeManifestSeq) composeManifestBusy.value = false
  }
}

watch(() => environment.deploy_mode, mode => {
  if (environmentOpen.value && mode === 'REPO_COMPOSE') {
    void loadComposeManifest()
  }
})

watch(() => environment.entry_service, entryRaw => {
  const entry = entryRaw.trim()
  if (entry && composeOptionsMode.value === 'CUSTOM_SUBSET' && !checkedComposeServices.value.includes(entry)) {
    checkedComposeServices.value = [...checkedComposeServices.value, entry]
  }
})

const keys = new Map<string, string>()

function parseEnvLines(raw: string): Record<string, string> | undefined {
  const lines = raw.split(/\r?\n/).map(line => line.trim()).filter(line => line && !line.startsWith('#'))
  if (!lines.length) return undefined
  const out: Record<string, string> = {}
  for (const line of lines) {
    const eq = line.indexOf('=')
    if (eq <= 0) throw new ApiError(422, 'VALIDATION_ERROR', t('Invalid environment variable. Use KEY=VALUE on each line.'))
    const key = line.slice(0, eq).trim()
    let val = line.slice(eq + 1)
    if ((val.startsWith('"') && val.endsWith('"')) || (val.startsWith("'") && val.endsWith("'"))) {
      val = val.slice(1, -1)
    }
    out[key] = val
  }
  return out
}

const silentPoll = ref(false), silentLineage = ref(false)
const refreshing = computed(() => !silentPoll.value && (environments.busy.value || releases.busy.value))
function refreshLists(silent = false) {
  silentPoll.value = silent
  revision.value++
}
function refreshLineage() {
  silentLineage.value = false
  lineageRevision.value++
}
function showLineage(id: string) {
  lineageId.value = id
  refreshLineage()
  drawerOpen.value = true
}
function toggleRemoveEnvKey(key: string) {
  const idx = environment.removed_env_keys.indexOf(key)
  if (idx >= 0) environment.removed_env_keys.splice(idx, 1)
  else environment.removed_env_keys.push(key)
}

function openEnvironment(existing?: DeploymentEnvironment) {
  action.error.value = undefined
  if (existing) {
    editingId.value = existing.id
    editingVersion.value = existing.version_no ?? 1
    Object.assign(environment, {
      name: existing.name,
      require_manual_approval: existing.require_manual_approval,
      protection_level: existing.protection_level ?? 'STANDARD',
      deploy_mode: existing.deploy_mode ?? 'MANAGED_IMAGE',
      target_type: existing.target_type ?? 'LOCAL_COMPOSE',
      compose_file: existing.compose_file ?? 'docker-compose.yml',
      entry_service: existing.entry_service ?? '',
      container_port: existing.container_port ?? 8080,
      probe_mode: existing.probe_mode ?? 'HTTP',
      health_path: existing.health_path ?? '/health',
      ready_path: existing.ready_path ?? '',
      env_text: '',
      existing_env_keys: existing.env_keys ?? [],
      removed_env_keys: [],
      bind_prefixes_text: (existing.allowed_bind_prefixes_json ?? []).join('\n'),
      ssh_host: existing.ssh_host ?? '',
      ssh_port: existing.ssh_port ?? 22,
      ssh_user: existing.ssh_user ?? 'root',
      ssh_credential_id: existing.ssh_credential_id ?? null,
      ssh_known_hosts: '',
      remote_deploy_dir: existing.remote_deploy_dir ?? '',
      migration_enabled: Boolean(existing.persistence_policy_json?.pre_deploy_migration?.enabled),
      migration_service: existing.persistence_policy_json?.pre_deploy_migration?.service ?? existing.entry_service ?? '',
      migration_command_text: (existing.persistence_policy_json?.pre_deploy_migration?.command ?? []).join(' '),
      migration_timeout_seconds: existing.persistence_policy_json?.pre_deploy_migration?.timeout_seconds ?? 120,
      migration_backup_before_run: existing.persistence_policy_json?.pre_deploy_migration?.backup_before_run ?? true,
      migration_backup_target_type: existing.persistence_policy_json?.pre_deploy_migration?.backup_target_type ?? 'NONE',
      migration_backup_target_path: existing.persistence_policy_json?.pre_deploy_migration?.backup_target_path ?? '',
    })
    const existingOpts = existing.compose_options
    const existingSelected = existingOpts?.selected_services ?? []
    composeOptionsMode.value = existingSelected.length > 0 ? 'CUSTOM_SUBSET' : 'ALL_DEFAULT'
    checkedComposeServices.value = [...existingSelected]
    activeComposeProfiles.value = [...(existingOpts?.compose_profiles ?? [])]
    composeImageOverrides.value = { ...(existingOpts?.image_overrides ?? {}) }
    customProfileInput.value = ''
    manualOverrideService.value = ''
  } else {
    editingId.value = null
    const eff = stackInfo.data.value?.effective
    const hasCompose = (eff?.compose_files?.length ?? 0) > 0
    Object.assign(environment, {
      name: '',
      require_manual_approval: false,
      protection_level: 'STANDARD',
      deploy_mode: hasCompose ? 'REPO_COMPOSE' : 'MANAGED_IMAGE',
      target_type: 'LOCAL_COMPOSE',
      compose_file: eff?.compose_files?.[0] ?? 'docker-compose.yml',
      entry_service: eff?.entry_service ?? eff?.compose_services?.[0] ?? '',
      container_port: eff?.container_port ?? 8080,
      probe_mode: 'HTTP',
      health_path: '/health',
      ready_path: hasCompose ? '' : '/ready',
      env_text: '',
      existing_env_keys: [],
      removed_env_keys: [],
      bind_prefixes_text: '',
      ssh_host: '',
      ssh_port: 22,
      ssh_user: 'root',
      ssh_credential_id: null,
      ssh_known_hosts: '',
      remote_deploy_dir: '',
      migration_enabled: false,
      migration_service: eff?.entry_service ?? eff?.compose_services?.[0] ?? 'app',
      migration_command_text: '',
      migration_timeout_seconds: 120,
      migration_backup_before_run: true,
      migration_backup_target_type: 'NONE',
      migration_backup_target_path: '',
    })
    composeOptionsMode.value = 'ALL_DEFAULT'
    checkedComposeServices.value = []
    activeComposeProfiles.value = []
    composeImageOverrides.value = {}
    customProfileInput.value = ''
    manualOverrideService.value = ''
  }
  composeManifestSeq++
  composeManifest.value = null
  environmentOpen.value = true
  if (environment.deploy_mode === 'REPO_COMPOSE') {
    void loadComposeManifest()
  }
}
function openRelease() {
  Object.assign(draft, { environment_id: '', pipeline_run_id: '', image_tag: '', image_digest: '' })
  action.error.value = undefined
  releaseOpen.value = true
}
function saveEnvironment() {
  if (!project.value || (!editingId.value && !environment.name.trim())) return
  return action.run(async () => {
    const envVars = parseEnvLines(environment.env_text)
    const removedKeys = [...environment.removed_env_keys]
    if (envVars && removedKeys.length) {
      const overlap = Object.keys(envVars).find(key => removedKeys.includes(key))
      if (overlap) {
        throw new ApiError(
          422,
          'VALIDATION_ERROR',
          t('Environment variable "{key}" cannot be both updated and marked for removal.').replace('{key}', overlap),
        )
      }
    }
    const prefixes = environment.bind_prefixes_text.split(/\r?\n/).map(s => s.trim()).filter(Boolean)
    const effectiveProtection: ProtectionLevel = isProdEnvName.value ? 'PROTECTED' : environment.protection_level
    const effectiveManualApproval = isProdEnvName.value ? true : environment.require_manual_approval
    if (environment.deploy_mode === 'REPO_COMPOSE' && invalidProtectedOverrideServices.value.length > 0) {
      throw new ApiError(
        422,
        'VALIDATION_ERROR',
        t('PROTECTED environment requires @sha256:<64-hex> digest on every image override. Missing digest on: {services}')
          .replace('{services}', invalidProtectedOverrideServices.value.join(', ')),
      )
    }
    const payload: DeploymentEnvironmentWritePayload = {
      require_manual_approval: effectiveManualApproval,
      protection_level: effectiveProtection,
      deploy_mode: environment.deploy_mode,
      target_type: environment.target_type,
      compose_file: environment.compose_file.trim() || 'docker-compose.yml',
      entry_service: environment.deploy_mode === 'REPO_COMPOSE' ? environment.entry_service.trim() : null,
      container_port: Number(environment.container_port),
      probe_mode: environment.probe_mode,
      health_path: environment.health_path.trim() || '/health',
      ready_path: environment.ready_path.trim() || null,
      allowed_bind_prefixes: prefixes,
    }
    if (environment.deploy_mode === 'REPO_COMPOSE') {
      payload.compose_options = buildComposeOptionsPayload()
    } else if (editingId.value && environmentById.value.get(editingId.value)?.compose_options) {
      payload.compose_options = null
    }
    if (editingId.value) {
      if (envVars) {
        payload.env_vars = envVars
        payload.env_vars_mode = 'MERGE'
      }
      if (removedKeys.length) {
        payload.remove_env_keys = removedKeys
      }
    } else if (envVars) {
      payload.env_vars = envVars
    }
    if (environment.target_type === 'REMOTE_SSH_COMPOSE') {
      payload.ssh_host = environment.ssh_host.trim()
      payload.ssh_port = Number(environment.ssh_port)
      payload.ssh_user = environment.ssh_user.trim()
      payload.ssh_credential_id = environment.ssh_credential_id
      if (environment.ssh_known_hosts.trim()) payload.ssh_known_hosts = environment.ssh_known_hosts.trim()
      payload.remote_deploy_dir = environment.remote_deploy_dir.trim() || null
    }
    if (environment.migration_enabled) {
      if (migrationCommandWarning.value) {
        throw new ApiError(422, 'VALIDATION_ERROR', migrationCommandWarning.value)
      }
      const argv = parsedMigrationArgv.value
      if (!argv.length) {
        throw new ApiError(422, 'VALIDATION_ERROR', t('Pre-deploy migration command is required when enabled.'))
      }
      const existingMounts = editingId.value
        ? (environmentById.value.get(editingId.value)?.persistence_policy_json?.declared_mounts ?? [])
        : []
      payload.persistence_policy = {
        declared_mounts: existingMounts,
        pre_deploy_migration: {
          enabled: true,
          service: (environment.migration_service.trim() || environment.entry_service.trim() || 'app'),
          command: argv,
          timeout_seconds: Number(environment.migration_timeout_seconds) || 120,
          backup_before_run: environment.migration_backup_before_run,
          backup_target_type: environment.migration_backup_before_run ? environment.migration_backup_target_type : 'NONE',
          backup_target_path:
            environment.migration_backup_before_run && environment.migration_backup_target_type !== 'NONE'
              ? environment.migration_backup_target_path.trim() || null
              : null,
        },
      }
    } else if (editingId.value && environmentById.value.get(editingId.value)?.persistence_policy_json?.pre_deploy_migration?.enabled) {
      const existingMounts = environmentById.value.get(editingId.value)?.persistence_policy_json?.declared_mounts ?? []
      payload.persistence_policy = {
        declared_mounts: existingMounts,
        pre_deploy_migration: null,
      }
    }
    if (editingId.value) {
      await api.json<DeploymentEnvironment>('/environments/' + encodeURIComponent(editingId.value), {
        method: 'PATCH',
        body: { version_no: editingVersion.value, ...payload },
      })
    } else {
      await api.json<DeploymentEnvironment>(projectPath(project.value) + '/environments', {
        method: 'POST',
        body: { name: environment.name.trim(), ...payload },
      })
    }
    environmentOpen.value = false
    refreshLists()
  })
}
async function postRelease(path: string, body: object) {
  const command = JSON.stringify([path, body])
  const key = keys.get(command) ?? crypto.randomUUID()
  keys.set(command, key)
  try {
    const result = await api.json<Release>(path, { method: 'POST', body, idempotencyKey: key })
    keys.delete(command)
    refreshLists()
    return result
  } catch (error) {
    if (error instanceof ApiError && error.status >= 400 && error.status < 500 && error.status !== 408 && error.status !== 429) keys.delete(command)
    throw error
  }
}
function createRelease() {
  if (!project.value || !selectedRun.value || !draft.environment_id) return
  if (!isRepoComposeRelease.value && (!draft.image_tag.trim() || !draft.image_digest.trim())) return
  return action.run(async () => {
    const body: Record<string, unknown> = {
      environment_id: draft.environment_id,
      pipeline_run_id: draft.pipeline_run_id,
    }
    if (!isRepoComposeRelease.value || draft.image_tag.trim()) body.image_tag = draft.image_tag.trim()
    if (!isRepoComposeRelease.value || draft.image_digest.trim()) body.image_digest = draft.image_digest.trim()
    const release = await postRelease(projectPath(project.value) + '/releases', body)
    releaseOpen.value = false
    showLineage(release.id)
  })
}
function releaseAction(release: Release, command: 'approve' | 'rollback') {
  return action.run(async () => {
    try {
      const result = await postRelease(releasePath(release.id) + '/' + command, command === 'approve' ? { version_no: release.version_no } : {})
      showLineage(result.id)
    } catch (error) {
      if (command === 'rollback' && error instanceof ApiError && error.code === 'SCHEMA_MIGRATION_COMPATIBILITY_CONFIRM_REQUIRED') {
        rollbackCompatTarget.value = release
        rollbackCompatConfirmed.value = false
        rollbackCompatOpen.value = true
        return
      }
      throw error
    }
  })
}

function submitRollbackCompat() {
  const target = rollbackCompatTarget.value
  if (!target || !rollbackCompatConfirmed.value) return
  return action.run(async () => {
    const result = await postRelease(releasePath(target.id) + '/rollback', { confirm_schema_compatibility: true })
    rollbackCompatOpen.value = false
    rollbackCompatTarget.value = null
    showLineage(result.id)
  })
}

async function loadBootstrapJobs(envId: string) {
  bootstrapLoading.value = true
  try {
    bootstrapJobs.value = await api.all<DataBootstrapJob>(`${environmentPath(envId)}/data-bootstrap`)
  } catch {
    bootstrapJobs.value = []
  } finally {
    bootstrapLoading.value = false
  }
}

function openBootstrap(target: DeploymentEnvironment) {
  action.error.value = undefined
  bootstrapTarget.value = target
  bootstrapFile.value = null
  Object.assign(bootstrapDraft, {
    source_kind: 'HOST_PATH',
    payload_kind: 'SQLITE_DB',
    mode: 'IF_EMPTY',
    target_service: target.entry_service || 'app',
    target_path: '/var/lib/aof-data/app.sqlite3',
    source_relative_path: '',
    confirm_environment_name: '',
    reason: '',
  })
  bootstrapOpen.value = true
  void loadBootstrapJobs(target.id)
}

function onBootstrapFileChange(event: Event) {
  const input = event.target as HTMLInputElement
  bootstrapFile.value = input.files?.[0] ?? null
}

function submitBootstrap() {
  const target = bootstrapTarget.value
  if (!target) return
  return action.run(async () => {
    if (bootstrapDraft.source_kind === 'DIRECT_UPLOAD') {
      if (!bootstrapFile.value) {
        throw new ApiError(422, 'VALIDATION_ERROR', t('Please select a seed data file to upload.'))
      }
      const fd = new FormData()
      fd.append('payload_kind', bootstrapDraft.payload_kind)
      fd.append('mode', bootstrapDraft.mode)
      fd.append('target_service', bootstrapDraft.target_service.trim())
      fd.append('target_path', bootstrapDraft.target_path.trim())
      if (bootstrapDraft.confirm_environment_name.trim()) fd.append('confirm_environment_name', bootstrapDraft.confirm_environment_name.trim())
      if (bootstrapDraft.reason.trim()) fd.append('reason', bootstrapDraft.reason.trim())
      fd.append('file', bootstrapFile.value)
      await api.json<DataBootstrapJob>(`${environmentPath(target.id)}/data-bootstrap/upload`, {
        method: 'POST',
        body: fd,
        idempotencyKey: crypto.randomUUID(),
      })
    } else {
      await api.json<DataBootstrapJob>(`${environmentPath(target.id)}/data-bootstrap`, {
        method: 'POST',
        body: {
          source_kind: 'HOST_PATH',
          payload_kind: bootstrapDraft.payload_kind,
          mode: bootstrapDraft.mode,
          target_service: bootstrapDraft.target_service.trim(),
          target_path: bootstrapDraft.target_path.trim(),
          source_relative_path: bootstrapDraft.source_relative_path.trim(),
          confirm_environment_name: bootstrapDraft.mode === 'BACKUP_AND_REPLACE' ? bootstrapDraft.confirm_environment_name.trim() : null,
          reason: bootstrapDraft.reason.trim() || null,
        },
        idempotencyKey: crypto.randomUUID(),
      })
    }
    refreshLists()
    await loadBootstrapJobs(target.id)
  })
}

function abortBootstrapJob(job: DataBootstrapJob) {
  return action.run(async () => {
    await api.json<DataBootstrapJob>(`/data-bootstrap/${encodeURIComponent(job.id)}/abort`, {
      method: 'POST',
      body: { version_no: job.version_no, reason: 'Aborted from console' },
    })
    refreshLists()
    if (bootstrapTarget.value) await loadBootstrapJobs(bootstrapTarget.value.id)
  })
}

function openCancelRelease(target: Release) {
  action.error.value = undefined
  cancelReleaseTarget.value = target
  cancelReleaseDraft.reason = ''
  cancelReleaseOpen.value = true
}

function submitCancelRelease() {
  const target = cancelReleaseTarget.value
  if (!target) return
  const reason = cancelReleaseDraft.reason.trim()
  return action.run(async () => {
    const body: ReleaseCancelRequest = {
      version_no: target.version_no,
      ...(reason ? { reason } : {}),
    }
    const result = await postRelease(releasePath(target.id) + '/cancel', body)
    cancelReleaseOpen.value = false
    cancelReleaseTarget.value = null
    if (drawerOpen.value && lineageId.value === result.id) {
      refreshLineage()
    }
  })
}

function openDecommission(target: DeploymentEnvironment) {
  action.error.value = undefined
  decommissionTarget.value = target
  decommissionDraft.reason = ''
  decommissionDraft.confirm_external_stopped = false
  decommissionOpen.value = true
}
const canSubmitDecommission = computed(
  () =>
    Boolean(decommissionTarget.value) &&
    decommissionDraft.confirm_external_stopped &&
    decommissionDraft.reason.trim().length >= 3 &&
    !action.busy.value,
)
function submitDecommission() {
  const target = decommissionTarget.value
  const reason = decommissionDraft.reason.trim()
  if (!target || !decommissionDraft.confirm_external_stopped || reason.length < 3) return
  return action.run(async () => {
    const payload: EnvironmentDecommissionRequest = {
      version_no: target.version_no ?? 1,
      reason,
      confirm_external_stopped: true,
    }
    await api.json<DeploymentEnvironment>(environmentPath(target.id) + '/decommission', {
      method: 'POST',
      body: payload,
    })
    decommissionOpen.value = false
    decommissionTarget.value = null
    refreshLists()
  })
}

const inProgress = (release: Release) =>
  ['ACQUIRING_LOCK', 'DEPLOYING', 'VERIFYING_HEALTH', 'ROLLING_BACK'].includes(release.status)
const activeReleaseStatuses = new Set(['PENDING_APPROVAL', 'ACQUIRING_LOCK', 'DEPLOYING', 'VERIFYING_HEALTH', 'ROLLING_BACK'])
const hasActiveRelease = (envId: string) =>
  Boolean(releases.data.value?.some(item => item.environment_id === envId && activeReleaseStatuses.has(item.status)))

let poll: ReturnType<typeof setInterval>
onMounted(() => {
  poll = setInterval(() => {
    if (action.busy.value) return
    const active = releases.data.value?.filter(inProgress) ?? []
    if (!environments.busy.value && !releases.busy.value &&
      (active.length || environments.data.value?.some(item => item.locked_by_release_id))) {
      refreshLists(true)
    }
    if (drawerOpen.value && !lineage.busy.value &&
      (active.some(item => item.id === lineageId.value) || (lineage.data.value && inProgress(lineage.data.value.release)))) {
      silentLineage.value = true
      lineageRevision.value++
    }
  }, 5000)
})
onUnmounted(() => clearInterval(poll))
</script>

<template>
  <section class="page">
    <ProjectHeader :project-id="project" :projects="projects.data.value" section="deployments" fallback-title="Deployments"
      :disabled="action.busy.value" :route-scoped="Boolean(props.id)"
      @select="project = $event; drawerOpen = false; silentPoll = false; action.error.value = undefined">
      <template #actions>
        <el-button v-if="project" :loading="refreshing" @click="refreshLists()">
          <RefreshCw v-if="!refreshing" :size="15" />{{ t('Refresh') }}
        </el-button>
      </template>
    </ProjectHeader>
    <Failure :error="projects.error.value || (!environmentOpen && !releaseOpen && !decommissionOpen && !cancelReleaseOpen ? action.error.value : undefined)" />
    <ProjectChoices v-if="!project && projects.data.value?.length === 0" :projects="projects.data.value"
      hint="Choose a project to manage its deployment environments and releases." @select="project = $event" />
    <template v-if="project">
      <section class="panel">
        <div class="section-head"><h2>{{ t('Deployment Environments') }}</h2>
          <el-button :disabled="action.busy.value" @click="openEnvironment()"><Plus :size="16" />{{ t('New Environment') }}</el-button>
        </div>
        <Failure :error="environments.error.value" />
        <el-table v-loading="environments.busy.value && environments.data.value === undefined" :data="environments.data.value ?? []" :empty-text="t('No deployment environments yet')" size="small" row-key="id">
          <DeploymentEnvironmentColumn prop="name" :label="t('Name')" min-width="110" />
          <DeploymentEnvironmentColumn :label="t('Deploy Mode')" min-width="195"><template #default="{ row }">
            <div>{{ t(row.deploy_mode ?? 'MANAGED_IMAGE') }}</div>
            <div v-if="hasActiveComposeOptions(row)" class="badge-row compose-opt-badges" data-testid="env-compose-options-badges">
              <el-tag
                v-if="row.compose_options?.selected_services?.length"
                size="small"
                type="info"
                effect="plain"
                :title="row.compose_options.selected_services.join(', ')"
                data-testid="env-badge-selected-services"
              >{{ t('{count} service(s)').replace('{count}', String(row.compose_options.selected_services.length)) }} ({{ row.compose_options.selected_services.join(', ') }})</el-tag>
              <el-tag
                v-if="row.compose_options?.compose_profiles?.length"
                size="small"
                type="primary"
                effect="plain"
                data-testid="env-badge-compose-profiles"
              >{{ t('Profiles') }}: {{ row.compose_options.compose_profiles.join(', ') }}</el-tag>
              <el-tag
                v-for="[svc, img] in Object.entries(row.compose_options?.image_overrides ?? {})"
                :key="svc"
                size="small"
                type="warning"
                effect="plain"
                :title="`${svc}=${img}`"
                :data-testid="`env-badge-override-${svc}`"
              >{{ svc }} → {{ formatImageBadge(img) }}</el-tag>
            </div>
          </template></DeploymentEnvironmentColumn>
          <DeploymentEnvironmentColumn :label="t('Target & Probe')" min-width="210"><template #default="{ row }">
            <span>{{ t(row.target_type ?? 'LOCAL_COMPOSE') }}</span>
            <span v-if="row.ssh_host" class="meta"> · {{ row.ssh_user }}@{{ row.ssh_host }}:{{ row.ssh_port ?? 22 }}</span>
            <div class="meta">
              <span v-if="row.entry_service">{{ row.entry_service }} · </span>:{{ row.container_port ?? 8080 }}{{ row.probe_mode === 'TCP' ? ' (TCP)' : (row.health_path ?? '/health') }}
            </div>
          </template></DeploymentEnvironmentColumn>
          <DeploymentEnvironmentColumn :label="t('Manual Approval')" min-width="145"><template #default="{ row }">
            <div class="badge-row">
              <span>{{ t(row.require_manual_approval ? 'Required' : 'Automatic') }}</span>
              <el-tag
                size="small"
                :type="(row.protection_level ?? 'STANDARD') === 'PROTECTED' ? 'warning' : 'info'"
                effect="plain"
                data-testid="env-protection-badge"
              >{{ t(row.protection_level ?? 'STANDARD') }}</el-tag>
            </div>
          </template></DeploymentEnvironmentColumn>
          <DeploymentEnvironmentColumn :label="t('Deployment Lock')" min-width="125"><template #default="{ row }">
            <el-button v-if="row.locked_by_release_id" link @click="showLineage(row.locked_by_release_id)">
              <el-tag type="warning" :title="row.locked_by_release_id">{{ t('Locked') }}</el-tag>
            </el-button>
            <el-tag v-else-if="row.locked_by_bootstrap_job_id" type="warning" :title="row.locked_by_bootstrap_job_id">{{ t('Bootstrap Locked') }}</el-tag>
            <el-tag v-else type="success">{{ t('Available') }}</el-tag>
          </template></DeploymentEnvironmentColumn>
          <DeploymentEnvironmentColumn :label="t('Current Healthy Release')" min-width="155"><template #default="{ row }">
            <el-button v-if="row.current_healthy_release_id" link type="primary" :title="row.current_healthy_release_id"
              @click="showLineage(row.current_healthy_release_id)">{{ row.current_healthy_release_id.slice(0, 12) }}</el-button>
            <span v-else>—</span>
          </template></DeploymentEnvironmentColumn>
          <DeploymentEnvironmentColumn :label="t('Action')" min-width="310"><template #default="{ row }">
            <div class="toolbar">
              <el-button size="small" plain :disabled="!!row.locked_by_release_id || !!row.locked_by_bootstrap_job_id" @click="openEnvironment(row)">{{ t('Edit') }}</el-button>
              <el-button
                size="small"
                plain
                data-testid="data-bootstrap-btn"
                :disabled="action.busy.value"
                @click="openBootstrap(row)"
              ><Database :size="13" />{{ t('Data Bootstrap') }}</el-button>
              <el-button
                v-if="isAdmin && row.current_healthy_release_id"
                size="small"
                type="danger"
                plain
                data-testid="decommission-env-btn"
                :disabled="!!row.locked_by_release_id || !!row.locked_by_bootstrap_job_id || hasActiveRelease(row.id) || action.busy.value"
                @click="openDecommission(row)"
              >{{ t('Decommission Environment') }}</el-button>
            </div>
          </template></DeploymentEnvironmentColumn>
        </el-table>
      </section>
      <section class="panel">
        <div class="section-head"><h2>{{ t('Releases History') }}</h2>
          <el-button type="primary" :disabled="!environments.data.value?.length || action.busy.value" @click="openRelease">{{ t('New Release') }}</el-button>
        </div>
        <Failure :error="releases.error.value" />
        <el-table v-loading="releases.busy.value && releases.data.value === undefined" :data="releases.data.value ?? []" :empty-text="t('No releases yet')" size="small" row-key="id">
          <ReleaseColumn :label="t('Environment')" min-width="115"><template #default="{ row }">{{ environmentById.get(row.environment_id)?.name ?? row.environment_id }}</template></ReleaseColumn>
          <ReleaseColumn prop="image_tag" :label="t('Image Tag')" min-width="135" show-overflow-tooltip />
          <ReleaseColumn :label="t('Status')" min-width="115"><template #default="{ row }">
            <div class="badge-row"><Status :value="row.status" /><el-tag v-if="row.is_rollback" type="warning" size="small">{{ t('Rollback') }}</el-tag></div>
          </template></ReleaseColumn>
          <ReleaseColumn :label="t('Time')" min-width="138"><template #default="{ row }">{{ time(row.created_at) }}</template></ReleaseColumn>
          <ReleaseColumn :label="t('Action')" min-width="210"><template #default="{ row }">
            <div class="toolbar">
              <el-button size="small" type="primary" plain @click="showLineage(row.id)">{{ t('Lineage & Health') }}</el-button>
              <el-button v-if="row.status === 'PENDING_APPROVAL'" size="small" type="success" plain :disabled="action.busy.value"
                @click="releaseAction(row, 'approve')">{{ t('Approve Release') }}</el-button>
              <el-button
                v-if="row.status === 'PENDING_APPROVAL' && isAdmin"
                size="small"
                type="danger"
                plain
                data-testid="cancel-release-btn"
                :disabled="action.busy.value"
                @click="openCancelRelease(row)"
              >{{ t('Cancel / Reject') }}</el-button>
              <el-button v-if="row.status === 'HEALTHY' || row.status === 'DEGRADED'" size="small" type="warning" plain :disabled="action.busy.value"
                @click="releaseAction(row, 'rollback')">{{ t('Rollback') }}</el-button>
            </div>
          </template></ReleaseColumn>
        </el-table>
      </section>
    </template>

    <el-dialog v-model="environmentOpen" :close-on-click-modal="false"
      @closed="environment.env_text = ''; environment.removed_env_keys = []; environment.ssh_known_hosts = ''" :title="t(editingId ? 'Edit Environment' : 'New Environment')" width="640px">
      <form class="form-stack" @submit.prevent="saveEnvironment">
        <label v-if="!editingId">{{ t('Name') }}<el-input v-model="environment.name" placeholder="staging / production" required /></label>
        <div class="grid form-stack">
          <label>{{ t('Deploy Mode') }}
            <el-select v-model="environment.deploy_mode">
              <el-option value="REPO_COMPOSE" :label="t('REPO_COMPOSE')" />
              <el-option value="MANAGED_IMAGE" :label="t('MANAGED_IMAGE')" />
            </el-select>
          </label>
          <label>{{ t('Target Type') }}
            <el-select v-model="environment.target_type">
              <el-option value="LOCAL_COMPOSE" :label="t('LOCAL_COMPOSE')" />
              <el-option value="REMOTE_SSH_COMPOSE" :label="t('REMOTE_SSH_COMPOSE')" />
            </el-select>
          </label>
        </div>

        <div v-if="environment.deploy_mode === 'REPO_COMPOSE'" class="grid form-stack">
          <label>
            <span class="compose-file-label-row">
              <span>{{ t('Compose File') }}</span>
              <el-button
                size="small"
                link
                type="primary"
                :loading="composeManifestBusy"
                data-testid="refresh-compose-manifest-btn"
                @click="loadComposeManifest()"
              >
                <RefreshCw v-if="!composeManifestBusy" :size="12" />{{ t('Reload Services') }}
              </el-button>
            </span>
            <el-input v-model="environment.compose_file" placeholder="docker-compose.yml" required @change="loadComposeManifest()" />
          </label>
          <label>{{ t('Entry Service') }}
            <el-select v-model="environment.entry_service" filterable allow-create default-first-option placeholder="nginx / backend">
              <el-option v-for="svc in detectedServices" :key="svc" :value="svc" :label="svc" />
            </el-select>
          </label>
        </div>

        <div
          v-if="environment.deploy_mode === 'REPO_COMPOSE'"
          class="compose-options-box"
          data-testid="env-compose-options-section"
        >
          <div class="env-keys-head">
            <strong>{{ t('Compose Services & Dependency Versions') }}</strong>
            <span class="meta">
              {{ composeOptionsMode === 'ALL_DEFAULT'
                ? t('All default services enabled')
                : t('{count} service(s) selected').replace('{count}', String(buildComposeOptionsPayload().selected_services.length)) }}
            </span>
          </div>
          <p class="meta">
            {{ t('Uncheck local infra containers (e.g. postgres) when using external cloud services, enable optional Compose profiles, or override image version tags per environment without editing repository files.') }}
          </p>

          <el-alert
            v-if="effectiveProtectionLevel === 'PROTECTED'"
            :type="invalidProtectedOverrideServices.length ? 'error' : 'warning'"
            :closable="false"
            show-icon
            data-testid="env-protected-digest-hint"
            :title="invalidProtectedOverrideServices.length
              ? t('PROTECTED environment requires @sha256:<64-hex> digest on every image override. Missing digest on: {services}').replace('{services}', invalidProtectedOverrideServices.join(', '))
              : t('PROTECTED environment: any custom image override must include an immutable @sha256:<64-hex> digest (e.g. redis:7.4-alpine@sha256:...).')"
          />

          <div v-if="displayedComposeServices.length" class="compose-services-list">
            <div
              v-for="svc in displayedComposeServices"
              :key="svc.name"
              class="compose-service-row"
              :data-testid="`env-compose-service-row-${svc.name}`"
            >
              <div class="compose-service-info">
                <el-checkbox
                  :model-value="isComposeServiceChecked(svc.name)"
                  :disabled="isEntryService(svc.name)"
                  :data-testid="`env-service-check-${svc.name}`"
                  @change="toggleComposeService(svc.name, Boolean($event))"
                >
                  <strong>{{ svc.name }}</strong>
                </el-checkbox>
                <el-tag size="small" :type="svc.is_infra ? 'warning' : 'success'" effect="plain">
                  {{ t(svc.is_infra ? 'Infra' : 'App') }}
                </el-tag>
                <el-tag v-if="isEntryService(svc.name)" size="small" type="primary" effect="plain">
                  {{ t('Entry') }}
                </el-tag>
                <code v-if="svc.image || svc.has_build" class="svc-image-code">
                  {{ svc.image || 'build:' }}
                </code>
                <el-tag
                  v-for="prof in svc.profiles"
                  :key="prof"
                  size="small"
                  type="info"
                  effect="plain"
                >profile: {{ prof }}</el-tag>
              </div>
              <div class="compose-service-override">
                <el-input
                  v-model="composeImageOverrides[svc.name]"
                  size="small"
                  clearable
                  :data-testid="`env-image-override-${svc.name}`"
                  :placeholder="effectiveProtectionLevel === 'PROTECTED'
                    ? t('Override image@sha256:...')
                    : t('Override image / version tag (optional)')"
                />
              </div>
            </div>
          </div>
          <div v-else class="meta">
            {{ t('No services parsed from Compose manifest yet. You can still add profiles or service image overrides below.') }}
          </div>

          <div class="compose-manual-override-row">
            <el-input
              v-model="manualOverrideService"
              size="small"
              style="max-width: 190px"
              data-testid="env-manual-override-service"
              :placeholder="t('Add service name (optional)')"
              @keydown.enter.prevent="addManualOverrideService"
            />
            <el-button size="small" plain data-testid="env-manual-override-add-btn" @click="addManualOverrideService">
              {{ t('Add Service Row') }}
            </el-button>
          </div>

          <div class="compose-profiles-block">
            <span class="meta">{{ t('Compose Profiles') }}:</span>
            <el-checkbox
              v-for="prof in allAvailableProfiles"
              :key="prof"
              :model-value="activeComposeProfiles.includes(prof)"
              :data-testid="`env-profile-check-${prof}`"
              @change="toggleComposeProfile(prof, Boolean($event))"
            >
              <code>{{ prof }}</code>
            </el-checkbox>
            <el-input
              v-model="customProfileInput"
              size="small"
              style="max-width: 150px"
              data-testid="env-custom-profile-input"
              :placeholder="t('Custom profile (e.g. full)')"
              @keydown.enter.prevent="addCustomComposeProfile"
            />
            <el-button size="small" plain data-testid="env-add-profile-btn" @click="addCustomComposeProfile">
              {{ t('Add Profile') }}
            </el-button>
          </div>
        </div>

        <div class="grid form-stack">
          <label>{{ t('Container Port') }}<el-input-number v-model="environment.container_port" :min="1" :max="65535" /></label>
          <label>{{ t('Probe Mode') }}
            <el-select v-model="environment.probe_mode">
              <el-option value="HTTP" :label="t('HTTP')" />
              <el-option value="TCP" :label="t('TCP')" />
            </el-select>
          </label>
        </div>

        <div v-if="environment.probe_mode === 'HTTP'" class="grid form-stack">
          <label>{{ t('Health Path') }}<el-input v-model="environment.health_path" placeholder="/health" required /></label>
          <label>{{ t('Ready Path (Optional)') }}<el-input v-model="environment.ready_path" :placeholder="t('Leave blank to skip /ready')" /></label>
        </div>

        <template v-if="environment.target_type === 'REMOTE_SSH_COMPOSE'">
          <div class="grid form-stack">
            <label>{{ t('SSH Host') }}<el-input v-model="environment.ssh_host" placeholder="203.0.113.10" required /></label>
            <label>{{ t('SSH Port') }}<el-input-number v-model="environment.ssh_port" :min="1" :max="65535" /></label>
          </div>
          <div class="grid form-stack">
            <label>{{ t('SSH User') }}<el-input v-model="environment.ssh_user" placeholder="root / ubuntu" required /></label>
            <label>{{ t('SSH Private Key Credential') }}
              <el-select v-model="environment.ssh_credential_id" :loading="sshCredentials.busy.value">
                <el-option v-for="cred in sshCredentials.data.value" :key="cred.id" :value="cred.id" :label="cred.name" />
              </el-select>
            </label>
          </div>
          <label>{{ t('SSH Known Hosts Fingerprint') }}
            <el-input v-model="environment.ssh_known_hosts" type="textarea" :rows="2" :placeholder="t('Paste ssh-keyscan line(s) for StrictHostKeyChecking')" :required="!editingId" />
          </label>
          <label>{{ t('Remote Deploy Directory') }}<el-input v-model="environment.remote_deploy_dir" placeholder="/opt/agentopsflow/my-project" /></label>
        </template>

        <div v-if="environment.existing_env_keys.length" class="env-keys-box" data-testid="existing-env-keys-list">
          <div class="env-keys-head">
            <span class="meta">{{ t('Configured Env Keys') }} ({{ environment.existing_env_keys.length }})</span>
            <span v-if="environment.removed_env_keys.length" class="meta env-remove-count" data-testid="env-remove-count">
              {{ t('{count} key(s) marked for removal').replace('{count}', String(environment.removed_env_keys.length)) }}
            </span>
          </div>
          <div class="env-keys-grid">
            <div
              v-for="key in environment.existing_env_keys"
              :key="key"
              class="env-key-row"
              :class="{ 'is-removed': environment.removed_env_keys.includes(key) }"
              :data-testid="'env-key-row-' + key"
            >
              <el-tag size="small" :type="environment.removed_env_keys.includes(key) ? 'danger' : 'info'">
                {{ key }}=********
              </el-tag>
              <el-button
                v-if="editingId"
                size="small"
                link
                :type="environment.removed_env_keys.includes(key) ? 'primary' : 'danger'"
                :data-testid="'env-key-toggle-' + key"
                @click="toggleRemoveEnvKey(key)"
              >{{ t(environment.removed_env_keys.includes(key) ? 'Keep' : 'Remove') }}</el-button>
            </div>
          </div>
        </div>
        <label>{{ t(editingId ? 'Add or Update Encrypted Environment Variables (.env)' : 'Encrypted Environment Variables (.env)') }}
          <el-input v-model="environment.env_text" data-testid="env-vars-textarea" type="textarea" :rows="3" :placeholder="t('One KEY=VALUE per line (encrypted via AES-GCM, auto-redacted in logs)')" />
          <span v-if="editingId" class="meta">{{ t('Entered keys are merged into existing encrypted secrets; unmentioned keys are preserved unless marked Remove above.') }}</span>
        </label>
        <label>{{ t('Allowed Host Bind Prefixes') }}
          <el-input v-model="environment.bind_prefixes_text" type="textarea" :rows="2" :placeholder="t('One absolute Linux path per line (e.g. /data/models, /opt/storage)')" />
        </label>

        <div class="persistence-box" data-testid="persistence-migration-box">
          <div class="env-keys-head">
            <el-checkbox v-model="environment.migration_enabled" :disabled="!isAdmin" data-testid="migration-enabled-checkbox">
              <strong>{{ t('Pre-Deploy Schema Migration (Fail-Closed)') }}</strong>
            </el-checkbox>
            <el-popover placement="top-start" :width="380" trigger="click">
              <template #reference>
                <el-button size="small" link type="primary" data-testid="migration-script-help-btn">
                  <CircleHelp :size="14" />{{ t('Why single argv command?') }}
                </el-button>
              </template>
              <div class="popover-help" data-testid="migration-script-help-popover">
                <p><strong>{{ t('Multi-Step Migration Best Practice') }}</strong></p>
                <p>{{ t('For security, pre-deploy migrations execute directly as an argv list (shell=False) without sh -c, &&, ;, or |. If you have multi-step migration logic, encapsulate it in a versioned repository script (e.g. scripts/migrate.py) and run "python scripts/migrate.py" — safer, reviewable, and auditable.') }}</p>
              </div>
            </el-popover>
          </div>
          <template v-if="environment.migration_enabled">
            <div class="grid form-stack">
              <label>{{ t('Migration Service') }}
                <el-input v-model="environment.migration_service" placeholder="backend / app" data-testid="migration-service-input" />
              </label>
              <label>{{ t('Timeout (seconds)') }}
                <el-input-number v-model="environment.migration_timeout_seconds" :min="10" :max="600" />
              </label>
            </div>
            <label>{{ t('Migration Command (argv, shell=False)') }}
              <el-input
                v-model="environment.migration_command_text"
                data-testid="migration-command-input"
                placeholder="alembic upgrade head  /  python scripts/migrate.py"
              />
              <span v-if="parsedMigrationArgv.length" class="meta">argv: <code>{{ JSON.stringify(parsedMigrationArgv) }}</code></span>
            </label>
            <el-alert
              v-if="migrationCommandWarning"
              type="warning"
              :closable="false"
              show-icon
              data-testid="migration-command-warning"
              :title="migrationCommandWarning"
            />
            <div class="grid form-stack">
              <el-checkbox v-model="environment.migration_backup_before_run" data-testid="migration-backup-checkbox">
                {{ t('Take atomic backup before running migration') }}
              </el-checkbox>
              <label v-if="environment.migration_backup_before_run">{{ t('Backup Target Type') }}
                <el-select v-model="environment.migration_backup_target_type" data-testid="migration-backup-type-select">
                  <el-option value="NONE" :label="t('None')" />
                  <el-option value="SQLITE_PATH" :label="t('SQLite File (WAL-safe backup)')" />
                  <el-option value="VOLUME_DIR" :label="t('Volume Directory (.tar.gz)')" />
                  <el-option value="MYSQL_DUMP" :label="t('MySQL Dump (service)')" />
                  <el-option value="POSTGRES_DUMP" :label="t('PostgreSQL Dump (service)')" />
                </el-select>
              </label>
            </div>
            <label v-if="environment.migration_backup_before_run && environment.migration_backup_target_type !== 'NONE'">
              {{ t(environment.migration_backup_target_type === 'MYSQL_DUMP' || environment.migration_backup_target_type === 'POSTGRES_DUMP' ? 'Database Service Name' : 'Container Target Path') }}
              <el-input
                v-model="environment.migration_backup_target_path"
                data-testid="migration-backup-path-input"
                :placeholder="environment.migration_backup_target_type === 'SQLITE_PATH' ? '/var/lib/aof-data/app.sqlite3' : '/var/lib/aof-data'"
              />
            </label>
          </template>
        </div>

        <div class="grid form-stack">
          <label>{{ t('Protection Level') }}
            <el-select
              v-model="environment.protection_level"
              :disabled="isProdEnvName"
              data-testid="env-protection-level-select"
            >
              <el-option value="STANDARD" :label="t('STANDARD · Allows Compose build: & tag references')" />
              <el-option value="PROTECTED" :label="t('PROTECTED · Digest-locked @sha256 images only, no build:')" />
            </el-select>
          </label>
          <div class="approval-field">
            <el-checkbox
              v-model="environment.require_manual_approval"
              :disabled="isProdEnvName"
              data-testid="env-manual-approval-checkbox"
            >{{ t('Require Manual Approval') }}</el-checkbox>
            <span v-if="isProdEnvName" class="meta">{{ t('prod / production environments always require PROTECTED mode and manual approval.') }}</span>
          </div>
        </div>
        <el-alert
          v-if="environment.protection_level === 'PROTECTED'"
          type="info"
          :closable="false"
          data-testid="protection-level-hint"
          :title="t('PROTECTED enforces strict supply-chain rules: all REPO_COMPOSE services must use @sha256 digest-locked images, Compose build: directives are forbidden, and skipped quality gates are blocked.')"
        />
        <p v-else class="meta" data-testid="protection-level-hint">
          {{ t('STANDARD allows Compose build: directives and non-digest image tags, and can be combined independently with Manual Approval.') }}
        </p>
        <Failure :error="action.error.value" />
        <div class="toolbar dialog-footer">
          <el-button :disabled="action.busy.value" @click="environmentOpen = false">{{ t('Cancel') }}</el-button>
          <el-button native-type="submit" type="primary" :loading="action.busy.value"
            :disabled="(!editingId && !environment.name.trim()) || (environment.deploy_mode === 'REPO_COMPOSE' && !environment.entry_service.trim())">
            {{ t(editingId ? 'Save' : 'Create') }}
          </el-button>
        </div>
      </form>
    </el-dialog>

    <el-dialog v-model="releaseOpen" :close-on-click-modal="false" :title="t('New Release')" width="520px">
      <form class="form-stack" @submit.prevent="createRelease">
        <label>{{ t('Environment') }}<el-select v-model="draft.environment_id" filterable>
          <el-option v-for="item in environments.data.value" :key="item.id" :value="item.id" :label="`${item.name} (${t(item.deploy_mode ?? 'MANAGED_IMAGE')})`" :disabled="!!item.locked_by_release_id" />
        </el-select></label>
        <label>{{ t('Pipeline Run') }}<el-select v-model="draft.pipeline_run_id" filterable :loading="runs.busy.value">
          <el-option v-for="item in runs.data.value" :key="item.id" :value="item.id"
            :label="[t(item.status), isSnapshotRun(item) ? t('Snapshot') : item.branch, item.commit_sha?.slice(0, 8) ?? '—', time(item.created_at)].join(' · ')" />
        </el-select></label>
        <code v-if="selectedRun" class="sha">{{ selectedRun.commit_sha }}</code>
        <el-alert v-if="isRepoComposeRelease" type="info" :closable="false" :title="t('Commit-Pinned Repository Compose Bundle')" />
        <template v-else>
          <label>{{ t('Commit-Tagged Image') }}<el-input v-model="draft.image_tag" required /></label>
          <label>{{ t('Image Digest') }}<el-input v-model="draft.image_digest" required /></label>
        </template>
        <Failure :error="runs.error.value || action.error.value" />
        <div class="toolbar dialog-footer">
          <el-button :disabled="action.busy.value" @click="releaseOpen = false">{{ t('Cancel') }}</el-button>
          <el-button native-type="submit" type="primary" :loading="action.busy.value"
            :disabled="!draft.environment_id || !selectedRun || (!isRepoComposeRelease && (!draft.image_tag.trim() || !draft.image_digest.trim()))">{{ t('Create') }}</el-button>
        </div>
      </form>
    </el-dialog>

    <el-dialog v-model="decommissionOpen" :close-on-click-modal="false"
      @closed="decommissionTarget = null; decommissionDraft.reason = ''; decommissionDraft.confirm_external_stopped = false"
      :title="t('Decommission Environment') + (decommissionTarget ? ` · ${decommissionTarget.name}` : '')" width="520px">
      <form class="form-stack" @submit.prevent="submitDecommission">
        <el-alert
          type="warning"
          :closable="false"
          show-icon
          :title="t('Decommissioning clears this environment\'s active healthy release pointer in AgentOpsFlow so the environment or project can be retired safely. Historical release records are preserved, and external containers or services are NEVER stopped automatically.')"
        />
        <div v-if="decommissionTarget?.current_healthy_release_id" class="meta">
          {{ t('Current Healthy Release') }}: <code>{{ decommissionTarget.current_healthy_release_id.slice(0, 12) }}</code>
        </div>
        <label>{{ t('Decommission Reason') }}
          <el-input
            v-model="decommissionDraft.reason"
            data-testid="decommission-reason-input"
            type="textarea"
            :rows="2"
            :maxlength="256"
            :placeholder="t('Describe how external containers/services were stopped or handed off')"
            required
          />
        </label>
        <el-checkbox v-model="decommissionDraft.confirm_external_stopped" data-testid="decommission-confirm-checkbox">
          {{ t('I confirm that external containers/services for this environment have been stopped or safely handed off.') }}
        </el-checkbox>
        <Failure :error="action.error.value" />
        <div class="toolbar dialog-footer">
          <el-button :disabled="action.busy.value" @click="decommissionOpen = false">{{ t('Cancel') }}</el-button>
          <el-button
            native-type="submit"
            type="danger"
            data-testid="confirm-decommission-btn"
            :loading="action.busy.value"
            :disabled="!canSubmitDecommission"
          >{{ t('Confirm Decommission') }}</el-button>
        </div>
      </form>
    </el-dialog>

    <el-dialog
      v-model="cancelReleaseOpen"
      :close-on-click-modal="false"
      @closed="cancelReleaseTarget = null; cancelReleaseDraft.reason = ''"
      :title="t('Cancel / Reject Release') + (cancelReleaseTarget ? ` · ${cancelReleaseTarget.id.slice(0, 12)}` : '')"
      width="500px"
    >
      <form v-if="cancelReleaseTarget" class="form-stack" data-testid="cancel-release-dialog" @submit.prevent="submitCancelRelease">
        <el-alert
          type="warning"
          :closable="false"
          show-icon
          :title="t('Cancelling or rejecting this pending-approval release records an audited termination and removes it from active releases so the environment can be decommissioned or new releases created.')"
        />
        <div class="meta">
          {{ t('Environment') }}: <strong>{{ environmentById.get(cancelReleaseTarget.environment_id)?.name ?? cancelReleaseTarget.environment_id }}</strong>
          · {{ t('Image Tag') }}: <code>{{ cancelReleaseTarget.image_tag }}</code>
        </div>
        <label>{{ t('Cancellation / Rejection Reason (Optional)') }}
          <el-input
            v-model="cancelReleaseDraft.reason"
            data-testid="cancel-release-reason-input"
            type="textarea"
            :rows="2"
            :maxlength="256"
            :placeholder="t('Optional audit reason (e.g. environment config changed or superseded release)')"
          />
        </label>
        <Failure :error="action.error.value" />
        <div class="toolbar dialog-footer">
          <el-button :disabled="action.busy.value" @click="cancelReleaseOpen = false">{{ t('Cancel') }}</el-button>
          <el-button
            native-type="submit"
            type="danger"
            data-testid="confirm-cancel-release-btn"
            :loading="action.busy.value"
          >{{ t('Confirm Cancel / Reject') }}</el-button>
        </div>
      </form>
    </el-dialog>

    <el-dialog
      v-model="rollbackCompatOpen"
      :close-on-click-modal="false"
      @closed="rollbackCompatTarget = null; rollbackCompatConfirmed = false"
      :title="t('Confirm Schema Compatibility Before Rollback')"
      width="520px"
    >
      <form v-if="rollbackCompatTarget" class="form-stack" data-testid="rollback-compat-dialog" @submit.prevent="submitRollbackCompat">
        <el-alert
          type="warning"
          :closable="false"
          show-icon
          :title="t('The target release has a different schema migration digest than the current release. Persistent volumes are preserved and downgrade migrations are NEVER executed automatically. Confirm that the older application code is compatible with the current database schema.')"
        />
        <el-checkbox v-model="rollbackCompatConfirmed" data-testid="rollback-compat-checkbox">
          {{ t('I confirm forward schema compatibility and want to roll back code while preserving persistent data.') }}
        </el-checkbox>
        <Failure :error="action.error.value" />
        <div class="toolbar dialog-footer">
          <el-button :disabled="action.busy.value" @click="rollbackCompatOpen = false">{{ t('Cancel') }}</el-button>
          <el-button native-type="submit" type="warning" data-testid="confirm-rollback-compat-btn" :loading="action.busy.value" :disabled="!rollbackCompatConfirmed">
            {{ t('Proceed with Rollback') }}
          </el-button>
        </div>
      </form>
    </el-dialog>

    <el-dialog
      v-model="bootstrapOpen"
      :close-on-click-modal="false"
      @closed="bootstrapTarget = null; bootstrapFile = null"
      :title="t('One-Time Data Bootstrap') + (bootstrapTarget ? ` · ${bootstrapTarget.name}` : '')"
      width="min(640px, 94vw)"
    >
      <form v-if="bootstrapTarget" class="form-stack" data-testid="data-bootstrap-dialog" @submit.prevent="submitBootstrap">
        <el-alert
          type="info"
          :closable="false"
          :title="t('Decoupled from Source Snapshot & untrusted CI. SQLite files are packaged via WAL-safe sqlite3.backup(); default IF_EMPTY refuses overwriting non-empty targets.')"
        />
        <div class="grid form-stack">
          <label>{{ t('Source Kind') }}
            <el-select v-model="bootstrapDraft.source_kind" data-testid="bootstrap-source-kind">
              <el-option value="HOST_PATH" :label="t('Local Project Path (via aof-hostd)')" />
              <el-option value="DIRECT_UPLOAD" :label="t('Direct File Upload (<= 128 MiB)')" />
            </el-select>
          </label>
          <label>{{ t('Payload Kind') }}
            <el-select v-model="bootstrapDraft.payload_kind" data-testid="bootstrap-payload-kind">
              <el-option value="SQLITE_DB" :label="t('SQLite Database (WAL-safe)')" />
              <el-option value="DIRECTORY_ARCHIVE" :label="t('Directory Archive (.tar.gz / Vector / JSON)')" />
              <el-option value="SQL_DUMP" :label="t('SQL Dump (.sql / .sql.gz)')" />
            </el-select>
          </label>
        </div>
        <div class="grid form-stack">
          <label>{{ t('Target Service') }}
            <el-input v-model="bootstrapDraft.target_service" required data-testid="bootstrap-target-service" />
          </label>
          <label>{{ t('Target Container Path') }}
            <el-input v-model="bootstrapDraft.target_path" required data-testid="bootstrap-target-path" placeholder="/var/lib/aof-data/app.sqlite3" />
          </label>
        </div>
        <label v-if="bootstrapDraft.source_kind === 'HOST_PATH'">{{ t('Source Relative Path (Inside Local Project)') }}
          <el-input v-model="bootstrapDraft.source_relative_path" required data-testid="bootstrap-source-relpath" placeholder="data/app.sqlite3" />
        </label>
        <label v-else>{{ t('Seed Data File') }}
          <input type="file" data-testid="bootstrap-file-input" @change="onBootstrapFileChange" />
        </label>
        <label>{{ t('Conflict Guard Mode') }}
          <el-select v-model="bootstrapDraft.mode" data-testid="bootstrap-mode-select">
            <el-option value="IF_EMPTY" :label="t('IF_EMPTY · Safe default (abort if target already has data)')" />
            <el-option value="BACKUP_AND_REPLACE" :disabled="!isAdmin" :label="t('BACKUP_AND_REPLACE · Admin-only (atomic backup before replace)')" />
          </el-select>
        </label>
        <template v-if="bootstrapDraft.mode === 'BACKUP_AND_REPLACE'">
          <el-alert
            type="warning"
            :closable="false"
            show-icon
            :title="t('BACKUP_AND_REPLACE is restricted to human workspace admins. An atomic backup is verified before replacing existing target data.')"
          />
          <label>{{ t('Confirm Environment Name') }} (<code>{{ bootstrapTarget.name }}</code>)
            <el-input v-model="bootstrapDraft.confirm_environment_name" required data-testid="bootstrap-confirm-env-input" :placeholder="bootstrapTarget.name" />
          </label>
          <label>{{ t('Audit Reason') }}
            <el-input v-model="bootstrapDraft.reason" required data-testid="bootstrap-reason-input" :placeholder="t('Explain why existing data is being replaced')" />
          </label>
        </template>
        <Failure :error="action.error.value" />
        <div class="toolbar dialog-footer">
          <el-button :disabled="action.busy.value" @click="bootstrapOpen = false">{{ t('Cancel') }}</el-button>
          <el-button
            native-type="submit"
            :type="bootstrapDraft.mode === 'BACKUP_AND_REPLACE' ? 'danger' : 'primary'"
            data-testid="submit-bootstrap-btn"
            :loading="action.busy.value"
            :disabled="
              !bootstrapDraft.target_service.trim() ||
              !bootstrapDraft.target_path.trim() ||
              (bootstrapDraft.source_kind === 'HOST_PATH' && !bootstrapDraft.source_relative_path.trim()) ||
              (bootstrapDraft.mode === 'BACKUP_AND_REPLACE' && (bootstrapDraft.confirm_environment_name.trim() !== bootstrapTarget.name || bootstrapDraft.reason.trim().length < 3))
            "
          >{{ t('Start Data Bootstrap') }}</el-button>
        </div>

        <div v-if="bootstrapJobs.length" class="persistence-box" data-testid="bootstrap-jobs-list">
          <strong class="meta">{{ t('Recent Data Bootstrap Jobs') }}</strong>
          <div v-for="job in bootstrapJobs.slice(0, 5)" :key="job.id" class="env-keys-head">
            <span class="meta">
              <code>{{ job.id.slice(0, 8) }}</code> · {{ job.payload_kind }} · {{ job.mode }} · <Status :value="job.status" />
            </span>
            <el-button
              v-if="!['SUCCEEDED', 'FAILED', 'ABORTED'].includes(job.status)"
              size="small"
              type="danger"
              link
              data-testid="abort-bootstrap-btn"
              @click="abortBootstrapJob(job)"
            >{{ t('Abort & Release Lock') }}</el-button>
          </div>
        </div>
      </form>
    </el-dialog>

    <el-drawer v-model="drawerOpen" :title="t('Release Lineage')" size="min(690px, 94vw)">
      <div class="section-head drawer-toolbar">
        <div class="badge-row">
          <code :title="lineageId">{{ lineageId.slice(0, 12) }}</code>
          <Status v-if="lineage.data.value" :value="lineage.data.value.release.status" />
        </div>
        <el-button size="small" :loading="lineage.busy.value && !silentLineage" @click="refreshLineage">
          <RefreshCw v-if="!(lineage.busy.value && !silentLineage)" :size="14" />{{ t('Refresh') }}
        </el-button>
      </div>
      <Failure :error="lineage.error.value" />
      <div v-loading="lineage.busy.value && !lineage.data.value" class="lineage-body">
        <ReleaseLineageDrawer v-if="lineage.data.value" :lineage="lineage.data.value" @release="showLineage" />
      </div>
    </el-drawer>
  </section>
</template>

<style scoped>
.lineage-body { min-height: 160px; }
.env-keys-box { display: grid; gap: 8px; padding: 10px 12px; border-radius: 8px; border: 1px solid var(--border); background: var(--subtle); }
.env-keys-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; }
.env-remove-count { color: var(--danger); font-weight: 500; }
.env-keys-grid { display: flex; flex-wrap: wrap; gap: 8px; }
.env-key-row { display: inline-flex; align-items: center; gap: 6px; padding: 3px 8px 3px 4px; border-radius: 6px; border: 1px solid var(--border); background: var(--surface); }
.env-key-row.is-removed { border-color: color-mix(in srgb, var(--danger) 40%, var(--border)); opacity: 0.78; }
.env-key-row.is-removed :deep(.el-tag) { text-decoration: line-through; }
.approval-field { display: flex; flex-direction: column; justify-content: center; gap: 4px; padding-top: 18px; }
.persistence-box { display: grid; gap: 10px; padding: 10px 12px; border-radius: 8px; border: 1px solid var(--border); background: var(--subtle); }
.compose-options-box { display: grid; gap: 10px; padding: 10px 12px; border-radius: 8px; border: 1px solid color-mix(in srgb, var(--accent) 28%, var(--border)); background: var(--subtle); }
.compose-options-box p.meta { margin: 0; }
.compose-file-label-row { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
.compose-services-list { display: grid; gap: 7px; }
.compose-service-row {
  display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px 10px;
  padding: 7px 9px; border-radius: 6px; border: 1px solid var(--border); background: var(--surface);
}
.compose-service-info { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; flex: 1 1 250px; min-width: 0; }
.compose-service-override { flex: 1 1 210px; min-width: 180px; }
.svc-image-code { font-size: 11.5px; padding: 1px 5px; border-radius: 4px; background: var(--subtle); border: 1px solid var(--border); }
.compose-manual-override-row, .compose-profiles-block { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.compose-opt-badges { margin-top: 4px; gap: 4px; }
.popover-help { display: grid; gap: 6px; font-size: 13px; line-height: 1.5; }
.popover-help p { margin: 0; }
</style>
