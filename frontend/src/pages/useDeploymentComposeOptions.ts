import { computed, ref, watch, type ComputedRef, type Ref } from 'vue'
import type { useApi } from '../api'
import {
  projectPath,
  type ComposeDeploymentOptions,
  type ComposeManifestServiceItem,
  type ComposeManifestServicesResponse,
  type DeploymentEnvironment,
  type ProtectionLevel,
  type StackProfile,
} from '../contracts'

export interface EnvironmentComposeFields {
  protection_level: ProtectionLevel
  deploy_mode: 'MANAGED_IMAGE' | 'REPO_COMPOSE'
  compose_file: string
  entry_service: string
}

export function useDeploymentComposeOptions(deps: {
  api: ReturnType<typeof useApi>
  project: Ref<string>
  environment: EnvironmentComposeFields
  environmentOpen: Ref<boolean>
  isProdEnvName: ComputedRef<boolean>
  stackData: Ref<StackProfile | undefined>
}) {
  const { api, project, environment, environmentOpen, isProdEnvName } = deps
  const stackInfo = { data: deps.stackData }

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

  function resetOrHydrateComposeOptions(existing?: DeploymentEnvironment) {
    if (existing) {
      const existingOpts = existing.compose_options
      const existingSelected = existingOpts?.selected_services ?? []
      composeOptionsMode.value = existingSelected.length > 0 ? 'CUSTOM_SUBSET' : 'ALL_DEFAULT'
      checkedComposeServices.value = [...existingSelected]
      activeComposeProfiles.value = [...(existingOpts?.compose_profiles ?? [])]
      composeImageOverrides.value = { ...(existingOpts?.image_overrides ?? {}) }
    } else {
      composeOptionsMode.value = 'ALL_DEFAULT'
      checkedComposeServices.value = []
      activeComposeProfiles.value = []
      composeImageOverrides.value = {}
    }
    customProfileInput.value = ''
    manualOverrideService.value = ''
    composeManifestSeq++
    composeManifest.value = null
  }

  return {
    DIGEST_LOCKED_IMAGE_RE,
    composeManifest,
    composeManifestBusy,
    composeOptionsMode,
    checkedComposeServices,
    activeComposeProfiles,
    composeImageOverrides,
    customProfileInput,
    manualOverrideService,
    effectiveProtectionLevel,
    displayedComposeServices,
    detectedServices,
    allAvailableProfiles,
    defaultActiveServiceNames,
    isEntryService,
    isComposeServiceChecked,
    toggleComposeService,
    toggleComposeProfile,
    addCustomComposeProfile,
    addManualOverrideService,
    cleanedImageOverrides,
    invalidProtectedOverrideServices,
    buildComposeOptionsPayload,
    hasActiveComposeOptions,
    formatImageBadge,
    loadComposeManifest,
    resetOrHydrateComposeOptions,
  }
}
