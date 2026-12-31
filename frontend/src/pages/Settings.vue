<script setup lang="ts">
import { ElTable, ElTableColumn } from 'element-plus'
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Activity, Boxes, Cpu, History, KeyRound, Laptop, Network, RefreshCw, Server, ShieldCheck } from 'lucide-vue-next'
import { useApi } from '../api'
import { useAction } from '../async'
import type { AuditEntry, BillingCurrency, Credential, Dependency, DiagnosticRouting, GitSettings, JenkinsSettings, ModelConnectionTestRequest, ModelConnectionTestResult, ModelProfile, ModelProtocol, ModelSettings, ObservabilityConnectionView, ObservabilitySettings, Page, ThinkingMode } from '../contracts'
import { isDesktopRuntime } from '../desktop'
import { t, time } from '../i18n'
import AccountLoginPanel from '../components/AccountLoginPanel.vue'
import AgentTokensPanel from '../components/AgentTokensPanel.vue'
import Failure from '../components/Failure.vue'
import LocalHostsPanel from '../components/LocalHostsPanel.vue'
import Pager from '../components/Pager.vue'
import Status from '../components/Status.vue'

const CredentialColumn = ElTableColumn<Credential>
const AuditEntryColumn = ElTableColumn<AuditEntry>

const sections = [
  { key: 'jenkins', label: 'jenkins', icon: Server },
  { key: 'git', label: 'Git & Network', icon: Network },
  { key: 'local-hosts', label: 'Local Hosts', icon: Laptop },
  { key: 'agent-tokens', label: 'Agent MCP', icon: Cpu },
  { key: 'account', label: 'Account & Login', icon: ShieldCheck },
  { key: 'models', label: 'Models', icon: Boxes },
  { key: 'observability', label: 'Observability', icon: Activity },
  { key: 'credentials', label: 'Credentials', icon: KeyRound },
  { key: 'audit', label: 'Audit', icon: History },
]
const route = useRoute()
const router = useRouter()
const validSections = new Set(sections.map(s => s.key))
function resolveSection(raw: unknown): string {
  return typeof raw === 'string' && validSections.has(raw) ? raw : 'jenkins'
}
const section = ref(resolveSection(route?.query?.section))
watch(() => route?.query?.section, next => {
  if (typeof next === 'string' && validSections.has(next)) {
    section.value = next
  }
})
function selectSection(next: string) {
  section.value = next
  if (router && route && route.query?.section !== next) {
    void router.replace({ query: { ...route.query, section: next } }).catch(() => {})
  }
}
const api = useApi()
const jenkinsLoad = useAction(), jenkinsSave = useAction(), dependency = useAction()
const gitLoad = useAction(), gitSave = useAction()
const modelLoad = useAction(), modelSave = useAction(), modelTest = useAction(), obsLoad = useAction(), obsSave = useAction(), obsTest = useAction()
const vault = useAction(), credentialSave = useAction(), auditLoad = useAction()
const jenkins = ref<JenkinsSettings>(), model = ref<ModelSettings>(), obs = ref<ObservabilitySettings>(), obsTestResult = ref<ObservabilityConnectionView>()
const gitLoaded = ref(false), gitSaved = ref(false)
const gitForm = reactive({
  allowed_hosts_text: '',
  allow_insecure_http_hosts_text: '',
  ssh_known_hosts: '',
  ca_bundle_pem: '',
})
const dependencyRows = ref<Dependency[]>()
const credentials = ref<Credential[]>(), entries = ref<Page<AuditEntry>>()
const auditPage = ref(1), size = 20
const operation = ref(''), correlation = ref('')
let auditFilters = new URLSearchParams()
const jenkinsSaved = ref(false), modelSaved = ref(false), obsSaved = ref(false)
const profiles = ref<ModelProfile[]>([]), selectedProfile = ref(0), defaultProfile = ref<string | null>(null)
const savedProfileIds = ref<Set<string>>(new Set())
const modelTestResults = ref<Record<string, ModelConnectionTestResult>>({})
const currentModelTestResult = computed(() =>
  currentProfile.value ? modelTestResults.value[currentProfile.value.id] : undefined,
)
const diagnosticRouting = reactive<DiagnosticRouting>({ fast_profile_id: null, deep_profile_id: null })
const routingChanged = ref(false)
const routingFields = { fast_profile_id: 'Fast Diagnostic Profile', deep_profile_id: 'Deep Diagnostic Profile' } as const
interface PricingPreset {
  currency?: BillingCurrency
  tiered: boolean
  input: string
  output: string
  offPeakInput?: string
  offPeakOutput?: string
  peakWindow?: string
}
const DEEPSEEK_PEAK_WINDOW = 'UTC+8 Mon-Fri 09:00-12:00, 14:00-18:00'
const pricingPresets: Record<string, PricingPreset> = {
  'deepseek-flash (CNY)': {
    currency: 'CNY', tiered: true,
    input: '2.00', output: '8.00',
    offPeakInput: '1.00', offPeakOutput: '4.00',
    peakWindow: DEEPSEEK_PEAK_WINDOW,
  },
  'deepseek-flash (USD)': {
    currency: 'USD', tiered: true,
    input: '0.30', output: '1.20',
    offPeakInput: '0.15', offPeakOutput: '0.60',
    peakWindow: DEEPSEEK_PEAK_WINDOW,
  },
  'deepseek-v4-pro (CNY)': {
    currency: 'CNY', tiered: true,
    input: '9.00', output: '27.00',
    offPeakInput: '4.50', offPeakOutput: '13.50',
    peakWindow: DEEPSEEK_PEAK_WINDOW,
  },
  'deepseek-v4-pro (USD)': {
    currency: 'USD', tiered: true,
    input: '1.32', output: '3.96',
    offPeakInput: '0.66', offPeakOutput: '1.98',
    peakWindow: DEEPSEEK_PEAK_WINDOW,
  },
  'gpt-4.1': { currency: 'USD', tiered: false, input: '2.00', output: '8.00' },
  'gpt-4.1-mini': { currency: 'USD', tiered: false, input: '0.40', output: '1.60' },
  'claude-sonnet-4': { currency: 'USD', tiered: false, input: '3.00', output: '15.00' },
  'gemini-2.5-pro': { currency: 'USD', tiered: false, input: '1.25', output: '10.00' },
  'Local / Free': { tiered: false, input: '0', output: '0' },
}
const thinkingModes: { value: ThinkingMode; label: string }[] = [
  { value: 'default', label: 'Model Default (Omit Parameter)' },
  { value: 'enabled', label: 'Thinking Mode (Enabled)' },
  { value: 'disabled', label: 'Non-Thinking Mode (Disabled)' },
]
const billingCurrencies: { value: BillingCurrency; label: string }[] = [
  { value: 'USD', label: 'USD ($)' },
  { value: 'CNY', label: 'CNY (¥)' },
]
const protocols: ModelProtocol[] = ['openai_compatible', 'anthropic_messages', 'gemini_generate_content']
const vendorPresets: Record<string, { protocol?: ModelProtocol; endpoint?: string; placeholder?: string; local?: boolean }> = {
  deepseek: { endpoint: 'https://api.deepseek.com', placeholder: 'deepseek-flash' },
  openai: { endpoint: 'https://api.openai.com/v1', placeholder: 'gpt-4.1' },
  qwen: { endpoint: 'https://dashscope.aliyuncs.com/compatible-mode/v1', placeholder: 'qwen-plus' },
  zhipu: { endpoint: 'https://open.bigmodel.cn/api/paas/v4', placeholder: 'glm-4-plus' },
  moonshot: { endpoint: 'https://api.moonshot.cn/v1', placeholder: 'kimi-k2' },
  doubao: { endpoint: 'https://ark.cn-beijing.volces.com/api/v3', placeholder: 'doubao-pro' },
  siliconflow: { endpoint: 'https://api.siliconflow.cn/v1', placeholder: 'Qwen/Qwen2.5-72B-Instruct' },
  anthropic: { protocol: 'anthropic_messages', endpoint: 'https://api.anthropic.com', placeholder: 'claude-sonnet-4-5' },
  gemini: { protocol: 'gemini_generate_content', endpoint: 'https://generativelanguage.googleapis.com/v1beta', placeholder: 'gemini-2.5-pro' },
  ollama: { endpoint: 'http://host.docker.internal:11434/v1', local: true },
  custom: {},
}
const currentProfile = computed(() => profiles.value[selectedProfile.value])
const currentCurrency = computed<BillingCurrency>(() => currentProfile.value?.billing_currency === 'CNY' ? 'CNY' : 'USD')
const inputCostLabel = computed(() => {
  const cny = currentCurrency.value === 'CNY'
  if (currentProfile.value?.tiered_pricing_enabled) {
    return t(cny ? 'Peak Input Cost (CNY per 1M tokens)' : 'Peak Input Cost (USD per 1M tokens)')
  }
  return t(cny ? 'Input Cost (CNY per 1M tokens)' : 'Input Cost (USD per 1M tokens)')
})
const outputCostLabel = computed(() => {
  const cny = currentCurrency.value === 'CNY'
  if (currentProfile.value?.tiered_pricing_enabled) {
    return t(cny ? 'Peak Output Cost (CNY per 1M tokens)' : 'Peak Output Cost (USD per 1M tokens)')
  }
  return t(cny ? 'Output Cost (CNY per 1M tokens)' : 'Output Cost (USD per 1M tokens)')
})
const offPeakInputCostLabel = computed(() =>
  t(currentCurrency.value === 'CNY' ? 'Off-Peak Input Cost (CNY per 1M tokens)' : 'Off-Peak Input Cost (USD per 1M tokens)'))
const offPeakOutputCostLabel = computed(() =>
  t(currentCurrency.value === 'CNY' ? 'Off-Peak Output Cost (CNY per 1M tokens)' : 'Off-Peak Output Cost (USD per 1M tokens)'))
const modelCredentials = computed(() => credentials.value?.filter(item => ['model', 'llm'].includes(item.kind.toLowerCase())) ?? [])
const langfuseCredentials = computed(() => credentials.value?.filter(item => item.kind.toLowerCase() === 'langfuse') ?? [])
const validDecimal = (cost?: string | null) => !cost?.trim() || /^\d+(\.\d+)?$/.test(cost.trim())
const normalizedProfileNames = computed(() => profiles.value.map(profile => profile.name.trim().toLowerCase()))
const duplicateProfileNames = computed(() => {
  const counts = new Map<string, number>()
  for (const name of normalizedProfileNames.value) {
    if (name) counts.set(name, (counts.get(name) ?? 0) + 1)
  }
  return new Set([...counts.entries()].filter(([, count]) => count > 1).map(([name]) => name))
})
const currentNameDuplicated = computed(() => {
  const key = currentProfile.value?.name.trim().toLowerCase() ?? ''
  return Boolean(key && duplicateProfileNames.value.has(key))
})
const validProfiles = computed(() => {
  const ids = profiles.value.map(profile => profile.id.trim())
  return new Set(ids).size === ids.length && duplicateProfileNames.value.size === 0 && profiles.value.every(profile =>
    profile.id.trim() && profile.name.trim() && profile.endpoint.trim() && profile.model.trim() &&
    validDecimal(profile.input_cost_per_1m) && validDecimal(profile.output_cost_per_1m) &&
    (!profile.tiered_pricing_enabled || (
      validDecimal(profile.off_peak_input_cost_per_1m) && validDecimal(profile.off_peak_output_cost_per_1m)
    )))
})
function profileOptionLabel(profile: ModelProfile): string {
  const display = profile.name?.trim() || profile.id
  const apiModel = profile.model?.trim()
  return apiModel && apiModel !== display ? `${display} · ${apiModel}` : display
}
function pricingPresetLabel(name: string, preset: PricingPreset): string {
  const sym = preset.currency === 'CNY' ? '¥' : preset.currency === 'USD' ? '$' : (currentCurrency.value === 'CNY' ? '¥' : '$')
  if (preset.tiered && preset.offPeakInput != null && preset.offPeakOutput != null) {
    return `${t(name)} · ${t('Peak')} ${sym}${preset.input}/${sym}${preset.output} · ${t('Off-Peak')} ${sym}${preset.offPeakInput}/${sym}${preset.offPeakOutput}`
  }
  return `${t(name)} · ${sym}${preset.input} / ${sym}${preset.output}`
}
const obsSlugPattern = /^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}$/
const validObservability = computed(() => {
  const cur = obs.value
  if (!cur) return false
  if (cur.provider === 'none') return !cur.enabled
  const baseUrl = cur.base_url?.trim() ?? ''
  const slug = cur.project_slug?.trim() ?? ''
  if (cur.enabled && (!baseUrl || !cur.credential_id)) return false
  if (cur.credential_id && !baseUrl) return false
  if (slug && !obsSlugPattern.test(slug)) return false
  return true
})
const dialog = ref(false), rotation = ref<Credential>()
const assignCredentialToProfile = ref(false)
const credential = reactive({ name: '', kind: 'git', secret: '' })
const kinds = ['git', 'github', 'gitee', 'gitlab', 'gitea', 'git_ssh', 'jenkins', 'ssh', 'webhook', 'model', 'llm', 'langfuse', 'knowledge_http', 'knowledge_mysql', 'knowledge_milvus']
function parseLines(text: string): string[] {
  return [...new Set(text.split(/\r?\n/).map(line => line.trim()).filter(Boolean))]
}
function applyGitSettings(raw: Partial<GitSettings> | null | undefined) {
  gitForm.allowed_hosts_text = Array.isArray(raw?.allowed_hosts) ? raw.allowed_hosts.join('\n') : ''
  gitForm.allow_insecure_http_hosts_text = Array.isArray(raw?.allow_insecure_http_hosts) ? raw.allow_insecure_http_hosts.join('\n') : ''
  gitForm.ssh_known_hosts = typeof raw?.ssh_known_hosts === 'string' ? raw.ssh_known_hosts : ''
  gitForm.ca_bundle_pem = typeof raw?.ca_bundle_pem === 'string' ? raw.ca_bundle_pem : ''
  gitLoaded.value = true
}
function loadGitSettings() {
  return gitLoad.run(async () => {
    const res = await api.json<Partial<GitSettings>>('/settings/git')
    applyGitSettings(res)
  })
}
function saveGitSettings() {
  return gitSave.run(async () => {
    gitSaved.value = false
    const body: GitSettings = {
      allowed_hosts: parseLines(gitForm.allowed_hosts_text),
      allow_insecure_http_hosts: parseLines(gitForm.allow_insecure_http_hosts_text),
      ssh_known_hosts: gitForm.ssh_known_hosts.trim() || null,
      ca_bundle_pem: gitForm.ca_bundle_pem.trim() || null,
    }
    const res = await api.json<GitSettings>('/settings/git', { method: 'PUT', body })
    applyGitSettings(res)
    gitSaved.value = true
    void audit(auditPage.value)
  })
}
watch(section, next => {
  if (next === 'git' && !gitLoaded.value && !gitLoad.busy.value) {
    void loadGitSettings()
  }
}, { immediate: true })
function dependencies() {
  return dependency.run(async () => { dependencyRows.value = (await api.json<{ items: Dependency[] }>('/system/dependencies')).items })
}
function loadVault() {
  return vault.run(async () => { credentials.value = await api.all<Credential>('/credentials') })
}
function audit(page = 1, apply = false) {
  auditPage.value = page
  if (apply) {
    auditFilters = new URLSearchParams()
    if (operation.value.trim()) auditFilters.set('operation', operation.value.trim())
    if (correlation.value.trim()) auditFilters.set('correlation_id', correlation.value.trim())
  }
  return auditLoad.run(async () => {
    const query = new URLSearchParams(auditFilters)
    query.set('page', String(page))
    query.set('page_size', String(size))
    entries.value = await api.json<Page<AuditEntry>>('/audit-entries?' + query)
  })
}
onMounted(() => {
  void jenkinsLoad.run(async () => { jenkins.value = await api.json<JenkinsSettings>('/settings/jenkins') })
  void modelLoad.run(async () => { loadModel(await api.json<ModelSettings>('/settings/models')) })
  void obsLoad.run(async () => { loadObservability(await api.json<Partial<ObservabilitySettings>>('/settings/observability')) })
  void dependencies()
  void loadVault()
  void audit()
})
function loadObservability(raw: Partial<ObservabilitySettings> | null | undefined) {
  const provider = raw?.provider === 'langfuse' ? 'langfuse' : 'none'
  obs.value = {
    provider,
    enabled: provider === 'langfuse' && raw?.enabled === true,
    base_url: typeof raw?.base_url === 'string' ? raw.base_url : null,
    credential_id: typeof raw?.credential_id === 'string' ? raw.credential_id : null,
    project_slug: typeof raw?.project_slug === 'string' ? raw.project_slug : null,
    emit_eval_scores: raw?.emit_eval_scores !== false,
    enable_trace_import: raw?.enable_trace_import === true,
  }
}
function onObsProviderChange(next: ObservabilitySettings['provider']) {
  if (!obs.value) return
  obs.value.provider = next
  if (next === 'none') obs.value.enabled = false
  obsSaved.value = false
  obsTestResult.value = undefined
}
function saveObservability() {
  return obsSave.run(async () => {
    if (!obs.value || !validObservability.value) return
    obsSaved.value = false
    const isLangfuse = obs.value.provider === 'langfuse'
    const body: ObservabilitySettings = {
      provider: obs.value.provider,
      enabled: isLangfuse && obs.value.enabled,
      base_url: isLangfuse ? (obs.value.base_url?.trim() || null) : null,
      credential_id: isLangfuse ? (obs.value.credential_id || null) : null,
      project_slug: isLangfuse ? (obs.value.project_slug?.trim() || null) : null,
      emit_eval_scores: isLangfuse ? obs.value.emit_eval_scores : true,
      enable_trace_import: isLangfuse ? obs.value.enable_trace_import : false,
    }
    const response = await api.json<ObservabilitySettings>('/settings/observability', { method: 'PUT', body })
    loadObservability(response)
    obsSaved.value = true
    void audit(auditPage.value)
  })
}
function testObservability() {
  return obsTest.run(async () => {
    obsTestResult.value = await api.json<ObservabilityConnectionView>('/settings/observability/test', { method: 'POST' })
  })
}
function saveJenkins() {
  return jenkinsSave.run(async () => {
    if (!jenkins.value) return
    jenkinsSaved.value = false
    jenkins.value = await api.json<JenkinsSettings>('/settings/jenkins', { method: 'PUT', body: {
      url: jenkins.value.url?.trim() || null, credential_id: jenkins.value.credential_id || null,
    } })
    jenkinsSaved.value = true
    void dependencies()
    void audit(auditPage.value)
  })
}
function normalizeProfile(profile: ModelProfile): ModelProfile {
  const currency: BillingCurrency = profile.billing_currency === 'CNY' ? 'CNY' : 'USD'
  const inputCost = profile.input_cost_per_1m ?? (currency === 'USD' ? (profile.input_cost_per_1m_usd ?? null) : null)
  const outputCost = profile.output_cost_per_1m ?? (currency === 'USD' ? (profile.output_cost_per_1m_usd ?? null) : null)
  return {
    ...profile,
    is_local: Boolean(profile.is_local),
    supports_json_mode: profile.supports_json_mode ?? true,
    thinking_mode: profile.thinking_mode ?? 'default',
    billing_currency: currency,
    input_cost_per_1m: inputCost,
    output_cost_per_1m: outputCost,
    tiered_pricing_enabled: Boolean(profile.tiered_pricing_enabled),
    off_peak_input_cost_per_1m: profile.off_peak_input_cost_per_1m ?? null,
    off_peak_output_cost_per_1m: profile.off_peak_output_cost_per_1m ?? null,
    peak_hours_window: profile.peak_hours_window ?? null,
    input_cost_per_1m_usd: currency === 'USD' ? inputCost : null,
    output_cost_per_1m_usd: currency === 'USD' ? outputCost : null,
  }
}
function loadModel(settings: ModelSettings) {
  model.value = settings
  diagnosticRouting.fast_profile_id = settings.diagnostic_routing?.fast_profile_id ?? null
  diagnosticRouting.deep_profile_id = settings.diagnostic_routing?.deep_profile_id ?? null
  routingChanged.value = false
  profiles.value = (settings.profiles ?? []).map(normalizeProfile)
  savedProfileIds.value = new Set(profiles.value.map(profile => profile.id))
  modelTestResults.value = {}
  modelTest.error.value = undefined
  defaultProfile.value = settings.default_profile_id ?? null
  selectedProfile.value = Math.max(0, profiles.value.findIndex(profile => profile.id === defaultProfile.value))
}
function testModelProfile() {
  return modelTest.run(async () => {
    const profile = currentProfile.value
    if (!profile || !profile.endpoint.trim()) return
    const body: ModelConnectionTestRequest = {
      ...(savedProfileIds.value.has(profile.id) ? { profile_id: profile.id } : {}),
      protocol: profile.protocol,
      endpoint: profile.endpoint.trim(),
      ...(profile.model.trim() ? { model: profile.model.trim() } : {}),
      credential_id: profile.credential_id || null,
      is_local: Boolean(profile.is_local),
      vendor: profile.vendor,
    }
    const result = await api.json<ModelConnectionTestResult>('/settings/models/test', { method: 'POST', body })
    modelTestResults.value = { ...modelTestResults.value, [profile.id]: result }
  })
}
function addProfile() {
  const existing = new Set(profiles.value.map(p => p.id))
  let idx = profiles.value.length + 1
  while (existing.has(`profile-${idx}`)) idx += 1
  const id = `profile-${idx}`
  if (!profiles.value.length) defaultProfile.value = id
  selectedProfile.value = profiles.value.push(normalizeProfile({
    id, name: '', vendor: 'custom', protocol: 'openai_compatible', endpoint: '', model: '',
  })) - 1
  modelSaved.value = false
}
function removeProfile() {
  const [removed] = profiles.value.splice(selectedProfile.value, 1)
  selectedProfile.value = Math.max(0, Math.min(selectedProfile.value, profiles.value.length - 1))
  if (removed?.id === defaultProfile.value) defaultProfile.value = currentProfile.value?.id ?? null
  if (removed) {
    for (const field of ['fast_profile_id', 'deep_profile_id'] as const) {
      if (diagnosticRouting[field] === removed.id) setRouting(field, null)
    }
  }
  modelSaved.value = false
}
function applyPreset(vendor: string) {
  const profile = currentProfile.value, preset = vendorPresets[vendor]
  if (!preset) return
  const endpoint = vendor === 'ollama' && isDesktopRuntime() ? 'http://127.0.0.1:11434/v1' : preset.endpoint
  if (profile.vendor !== vendor || (endpoint && profile.endpoint !== endpoint)) profile.credential_id = null
  profile.vendor = vendor
  profile.protocol = preset.protocol ?? 'openai_compatible'
  if (endpoint) profile.endpoint = endpoint
  profile.is_local = preset.local ?? false
  modelSaved.value = false
}
function setRouting(field: keyof DiagnosticRouting, id: string | null) {
  diagnosticRouting[field] = id
  routingChanged.value = true
  modelSaved.value = false
}
function setBillingCurrency(currency: BillingCurrency) {
  const profile = currentProfile.value
  if (!profile) return
  profile.billing_currency = currency
  profile.input_cost_per_1m_usd = currency === 'USD' ? (profile.input_cost_per_1m ?? null) : null
  profile.output_cost_per_1m_usd = currency === 'USD' ? (profile.output_cost_per_1m ?? null) : null
  modelSaved.value = false
}
function applyPricingPreset(name: string) {
  const preset = pricingPresets[name]
  const profile = currentProfile.value
  if (!preset || !profile) return
  const currency: BillingCurrency = preset.currency ?? (profile.billing_currency === 'CNY' ? 'CNY' : 'USD')
  profile.billing_currency = currency
  profile.tiered_pricing_enabled = preset.tiered
  profile.input_cost_per_1m = preset.input
  profile.output_cost_per_1m = preset.output
  profile.off_peak_input_cost_per_1m = preset.tiered ? (preset.offPeakInput ?? null) : null
  profile.off_peak_output_cost_per_1m = preset.tiered ? (preset.offPeakOutput ?? null) : null
  profile.peak_hours_window = preset.tiered ? (preset.peakWindow ?? null) : null
  profile.input_cost_per_1m_usd = currency === 'USD' ? preset.input : null
  profile.output_cost_per_1m_usd = currency === 'USD' ? preset.output : null
  modelSaved.value = false
}
function saveModel() {
  return modelSave.run(async () => {
    if (!model.value || !validProfiles.value) return
    modelSaved.value = false
    const nextProfiles = profiles.value.map(profile => {
      const currency: BillingCurrency = profile.billing_currency === 'CNY' ? 'CNY' : 'USD'
      const inputCost = profile.input_cost_per_1m?.trim() || null
      const outputCost = profile.output_cost_per_1m?.trim() || null
      const tiered = Boolean(profile.tiered_pricing_enabled)
      return {
        ...profile,
        id: profile.id.trim(),
        name: profile.name.trim(),
        endpoint: profile.endpoint.trim(),
        model: profile.model.trim(),
        credential_id: profile.credential_id || null,
        is_local: Boolean(profile.is_local),
        supports_json_mode: profile.supports_json_mode ?? true,
        thinking_mode: profile.thinking_mode ?? 'default',
        billing_currency: currency,
        input_cost_per_1m: inputCost,
        output_cost_per_1m: outputCost,
        tiered_pricing_enabled: tiered,
        off_peak_input_cost_per_1m: tiered ? (profile.off_peak_input_cost_per_1m?.trim() || null) : null,
        off_peak_output_cost_per_1m: tiered ? (profile.off_peak_output_cost_per_1m?.trim() || null) : null,
        peak_hours_window: tiered ? (profile.peak_hours_window?.trim() || null) : null,
        input_cost_per_1m_usd: currency === 'USD' ? inputCost : null,
        output_cost_per_1m_usd: currency === 'USD' ? outputCost : null,
      }
    })
    const chosen = nextProfiles.find(profile => profile.id === defaultProfile.value?.trim())
    const routing = routingChanged.value || diagnosticRouting.fast_profile_id || diagnosticRouting.deep_profile_id
      ? {
        fast_profile_id: diagnosticRouting.fast_profile_id?.trim() || null,
        deep_profile_id: diagnosticRouting.deep_profile_id?.trim() || null,
      }
      : undefined
    const response = await api.json<ModelSettings>('/settings/models', { method: 'PUT', body: {
      endpoint: chosen?.endpoint ?? null,
      model: chosen?.model ?? null,
      credential_id: chosen?.credential_id ?? null,
      profiles: nextProfiles,
      default_profile_id: chosen?.id ?? null,
      ...(routing && { diagnostic_routing: routing }),
    } })
    loadModel(response)
    modelSaved.value = true
    void audit(auditPage.value)
  })
}
function open(item?: Credential) {
  rotation.value = item
  assignCredentialToProfile.value = false
  Object.assign(credential, { name: '', kind: 'git', secret: '' })
  credentialSave.error.value = undefined
  dialog.value = true
}
function openNewModelCredential() {
  rotation.value = undefined
  assignCredentialToProfile.value = true
  const suggested = currentProfile.value?.vendor && currentProfile.value.vendor !== 'custom'
    ? `${currentProfile.value.vendor}-api-key`
    : ''
  Object.assign(credential, { name: suggested, kind: 'model', secret: '' })
  credentialSave.error.value = undefined
  dialog.value = true
}
function saveCredential() {
  return credentialSave.run(async () => {
    const current = rotation.value
    const saved = await api.json<Credential>(current ? '/credentials/' + encodeURIComponent(current.id) : '/credentials', {
      method: current ? 'PUT' : 'POST',
      body: current ? { secret: credential.secret } : { ...credential, name: credential.name.trim() },
    })
    if (!current && assignCredentialToProfile.value && currentProfile.value && saved?.id) {
      currentProfile.value.credential_id = saved.id
      modelSaved.value = false
    }
    assignCredentialToProfile.value = false
    credential.secret = ''
    dialog.value = false
    void loadVault()
    void audit(auditPage.value)
  })
}
</script>
<template>
  <section class="page">
    <h1>{{ t('Settings & Security') }}</h1>
    <nav class="section-nav" :aria-label="t('Settings sections')">
      <button v-for="item in sections" :key="item.key" type="button" :aria-pressed="section === item.key" @click="selectSection(item.key)">
        <component :is="item.icon" :size="16" />{{ t(item.label) }}
      </button>
    </nav>
    <section v-show="section === 'jenkins'" class="panel jenkins" v-loading="jenkinsLoad.busy.value && !jenkins">
      <div class="section-head">
        <h2>{{ t('Jenkins Execution Engine') }}</h2>
        <div class="toolbar"><Status v-if="dependencyRows?.find(item => item.name.toLowerCase() === 'jenkins')" :value="dependencyRows.find(item => item.name.toLowerCase() === 'jenkins')!.status" /><el-button :loading="dependency.busy.value" @click="dependencies"><RefreshCw v-if="!dependency.busy.value" :size="15" />{{ t('Refresh') }}</el-button></div>
      </div>
      <Failure :error="jenkinsLoad.error.value || jenkinsSave.error.value" /><Failure :error="dependency.error.value" />
      <form v-if="jenkins" class="form-stack" @submit.prevent="saveJenkins" @input="jenkinsSaved = false">
        <label>{{ t('Endpoint URL') }}<el-input v-model="jenkins.url" type="url" /></label>
        <label>{{ t('Credential') }}<el-select v-model="jenkins.credential_id" :loading="vault.busy.value" :placeholder="t('None')" clearable :value-on-clear="null" @change="jenkinsSaved = false"><el-option v-for="item in credentials?.filter(item => ['jenkins'].includes(item.kind.toLowerCase()))" :key="item.id" :label="item.name" :value="item.id" /></el-select></label>
        <div class="toolbar">
          <el-button link type="primary" @click="selectSection('credentials')">{{ t('Credentials Vault') }}</el-button>
          <el-button type="primary" native-type="submit" :loading="jenkinsSave.busy.value">{{ t('Save') }}</el-button><span v-if="jenkinsSaved" role="status">{{ t('Saved') }}</span></div>
      </form>
    </section>
    <section v-show="section === 'git'" class="panel git-network" data-testid="git-network-settings" v-loading="gitLoad.busy.value && !gitLoaded">
      <div class="section-head">
        <h2>{{ t('Git & Network Policy') }}</h2>
        <el-button :loading="gitLoad.busy.value" @click="loadGitSettings">
          <RefreshCw v-if="!gitLoad.busy.value" :size="15" />{{ t('Refresh') }}
        </el-button>
      </div>
      <el-alert
        type="info"
        show-icon
        :closable="false"
        data-testid="git-ssrf-denylist-note"
        :title="t('Strict SSRF Denylist Always Enforced')"
        :description="t('Loopback (127.0.0.0/8, ::1, localhost), link-local (169.254.0.0/16), cloud metadata (169.254.169.254, 100.100.100.200), own platform services, and internal infra/control-plane ports remain unconditionally blocked even if allowlisted. TLS verification is never skipped (upload an internal CA PEM instead).')"
      />
      <Failure :error="gitLoad.error.value || gitSave.error.value" />
      <form class="form-stack section-gap" data-testid="git-settings-form" @submit.prevent="saveGitSettings" @input="gitSaved = false">
        <label>{{ t('Allowed Internal Git Hosts & CIDRs') }}
          <el-input
            v-model="gitForm.allowed_hosts_text"
            type="textarea"
            :rows="3"
            data-testid="git-allowed-hosts-input"
            :placeholder="t('One host, host:port, *.corp.internal, or RFC1918/ULA CIDR per line (e.g. gitlab.corp.internal, 10.20.0.0/24)')"
            :disabled="gitSave.busy.value"
          />
          <span class="meta">{{ t('Required for private/self-hosted GitLab, Gitea/Forgejo, or Generic Git servers resolving to internal private IPs.') }}</span>
        </label>
        <label>{{ t('Allow Plaintext HTTP Hosts (Internal Only)') }}
          <el-input
            v-model="gitForm.allow_insecure_http_hosts_text"
            type="textarea"
            :rows="2"
            data-testid="git-insecure-http-hosts-input"
            :placeholder="t('Optional subset of Allowed Internal Git Hosts permitted to use http:// (never allowed for public IPs)')"
            :disabled="gitSave.busy.value"
          />
        </label>
        <label>{{ t('Workspace Shared SSH known_hosts') }}
          <el-input
            v-model="gitForm.ssh_known_hosts"
            type="textarea"
            :rows="4"
            class="mono-input"
            data-testid="git-ssh-known-hosts-input"
            :placeholder="t('Paste ssh-keyscan lines shared across all SSH Git repositories in this workspace (StrictHostKeyChecking=yes; @cert-authority / @revoked rejected)')"
            :disabled="gitSave.busy.value"
          />
        </label>
        <label>{{ t('Internal Root / Intermediate CA Bundle (PEM, Optional)') }}
          <el-input
            v-model="gitForm.ca_bundle_pem"
            type="textarea"
            :rows="4"
            class="mono-input"
            data-testid="git-ca-bundle-input"
            :placeholder="t('Paste -----BEGIN CERTIFICATE----- X.509 PEM certificate(s) for internal TLS verification (private keys rejected)')"
            :disabled="gitSave.busy.value"
          />
        </label>
        <div class="toolbar">
          <el-button link type="primary" @click="selectSection('credentials')">{{ t('Credentials Vault') }}</el-button>
          <el-button type="primary" native-type="submit" data-testid="git-settings-save-btn" :loading="gitSave.busy.value">{{ t('Save') }}</el-button>
          <span v-if="gitSaved" role="status">{{ t('Saved') }}</span>
        </div>
      </form>
    </section>
    <LocalHostsPanel v-if="section === 'local-hosts'" />
    <AgentTokensPanel v-if="section === 'agent-tokens'" />
    <AccountLoginPanel v-if="section === 'account'" />
    <section v-show="section === 'models'" class="panel" v-loading="modelLoad.busy.value && !model">
      <div class="section-head"><h2>{{ t('Model Endpoints & Multi-Vendor Profiles') }}</h2>
        <el-button :disabled="!model || modelSave.busy.value" @click="addProfile">{{ t('Add Model Profile') }}</el-button>
      </div>
      <Failure :error="modelLoad.error.value || modelSave.error.value" />
      <form v-if="model" data-testid="model-settings" class="form-stack" @submit.prevent="saveModel" @input="modelSaved = false" @change="modelSaved = false">
        <template v-if="currentProfile">
          <div class="profile-fields">
            <label>{{ t('Model Profile') }}
              <el-select v-model="selectedProfile" :disabled="modelSave.busy.value">
                <el-option v-for="(profile, index) in profiles" :key="index" :value="index" :label="profileOptionLabel(profile)" />
              </el-select>
            </label>
            <label>{{ t('Default Model Profile') }}
              <el-select v-model="defaultProfile" clearable :value-on-clear="null" :placeholder="t('None')" :disabled="modelSave.busy.value" @change="modelSaved = false">
                <el-option v-for="(profile, index) in profiles" :key="index" :value="profile.id" :label="profileOptionLabel(profile)" />
              </el-select>
            </label>
          </div>
          <fieldset class="profile-fields profile-card" :disabled="modelSave.busy.value">
            <div class="profile-group">
              <div class="profile-group-head">
                <strong>{{ t('API Connection & Model Parameters') }}</strong>
              </div>
              <div class="profile-grid">
                <label>{{ t('Display Name (Alias)') }}
                  <el-input v-model="currentProfile.name" data-testid="profile-name-input" :placeholder="t('e.g. DeepSeek Judge (Prod)')" required />
                  <span v-if="currentNameDuplicated" class="field-error" data-testid="duplicate-profile-name-error">{{ t('A model profile with this name already exists.') }}</span>
                </label>
                <label>{{ t('Vendor Preset') }}
                  <el-select :model-value="currentProfile.vendor" :disabled="modelSave.busy.value" @change="applyPreset">
                    <el-option v-if="!Object.hasOwn(vendorPresets, currentProfile.vendor)" :value="currentProfile.vendor" :label="currentProfile.vendor" />
                    <el-option v-for="(_, vendor) in vendorPresets" :key="vendor" :value="vendor" :label="t(vendor)" />
                  </el-select>
                </label>
                <label>{{ t('Protocol') }}
                  <el-select v-model="currentProfile.protocol" :disabled="modelSave.busy.value" @change="modelSaved = false">
                    <el-option v-for="protocol in protocols" :key="protocol" :value="protocol" :label="t(protocol)" />
                  </el-select>
                </label>
                <label>{{ t('Endpoint URL') }}
                  <el-input v-model="currentProfile.endpoint" type="url" required />
                </label>
                <label class="field-highlight">
                  <span class="field-label-row">
                    <span>{{ t('API Model Name (Sent in Request)') }}</span>
                    <code class="field-tag">model</code>
                  </span>
                  <el-input
                    v-model="currentProfile.model"
                    class="mono-input"
                    data-testid="api-model-name-input"
                    :placeholder="vendorPresets[currentProfile.vendor]?.placeholder"
                    required
                  />
                  <span class="field-hint">{{ t('Exact model ID required by the provider API docs (e.g. deepseek-flash, deepseek-v4-pro, gpt-4.1).') }}</span>
                </label>
                <label>{{ t('Thinking Mode') }}
                  <el-select v-model="currentProfile.thinking_mode" :disabled="modelSave.busy.value" data-testid="profile-thinking-mode-select" @change="modelSaved = false">
                    <el-option v-for="opt in thinkingModes" :key="opt.value" :value="opt.value" :label="t(opt.label)" />
                  </el-select>
                </label>
                <label>{{ t('API Key Credential') }}
                  <div class="input-with-action">
                    <el-select v-model="currentProfile.credential_id" :loading="vault.busy.value" :placeholder="t('None (Local / Unauthenticated)')" clearable :value-on-clear="null" :disabled="modelSave.busy.value" @change="modelSaved = false">
                      <el-option v-if="currentProfile.credential_id && !modelCredentials.some(item => item.id === currentProfile?.credential_id)" :value="currentProfile.credential_id" :label="currentProfile.credential_id" />
                      <el-option v-for="item in modelCredentials" :key="item.id" :label="item.name" :value="item.id" />
                    </el-select>
                    <el-button plain :disabled="modelSave.busy.value" data-testid="quick-new-model-credential" @click="openNewModelCredential">{{ t('+ New API Key') }}</el-button>
                  </div>
                </label>
                <div class="profile-options">
                  <el-checkbox v-model="currentProfile.is_local">{{ t('Local Endpoint') }}</el-checkbox>
                  <el-checkbox v-model="currentProfile.supports_json_mode">{{ t('Supports JSON Mode') }}</el-checkbox>
                </div>
              </div>
            </div>

            <div class="profile-group">
              <div class="profile-group-head">
                <strong>{{ t('Pricing & Billing (Optional)') }}</strong>
              </div>
              <div class="profile-grid">
                <label>{{ t('Billing Currency') }}
                  <el-select :model-value="currentCurrency" :disabled="modelSave.busy.value" data-testid="billing-currency-select" @change="setBillingCurrency">
                    <el-option v-for="opt in billingCurrencies" :key="opt.value" :value="opt.value" :label="t(opt.label)" />
                  </el-select>
                </label>
                <label>{{ t('Pricing Preset') }}
                  <el-select model-value="" :placeholder="t('Select a pricing preset')" :disabled="modelSave.busy.value" @change="applyPricingPreset">
                    <el-option v-for="(preset, name) in pricingPresets" :key="name" :value="name" :label="pricingPresetLabel(name, preset)" />
                  </el-select>
                </label>
                <div class="pricing-tier-toggle full-span">
                  <el-checkbox v-model="currentProfile.tiered_pricing_enabled" data-testid="tiered-pricing-toggle" @change="modelSaved = false">
                    {{ t('Enable Peak / Off-Peak Tiered Pricing (Optional)') }}
                  </el-checkbox>
                </div>
                <label>{{ inputCostLabel }}
                  <el-input v-model="currentProfile.input_cost_per_1m" inputmode="decimal" data-testid="input-cost-input" />
                </label>
                <label>{{ outputCostLabel }}
                  <el-input v-model="currentProfile.output_cost_per_1m" inputmode="decimal" data-testid="output-cost-input" />
                </label>
                <template v-if="currentProfile.tiered_pricing_enabled">
                  <label>{{ offPeakInputCostLabel }}
                    <el-input v-model="currentProfile.off_peak_input_cost_per_1m" inputmode="decimal" data-testid="off-peak-input-cost-input" />
                  </label>
                  <label>{{ offPeakOutputCostLabel }}
                    <el-input v-model="currentProfile.off_peak_output_cost_per_1m" inputmode="decimal" data-testid="off-peak-output-cost-input" />
                  </label>
                  <label class="full-span">{{ t('Peak Hours Window (Optional)') }}
                    <el-input v-model="currentProfile.peak_hours_window" placeholder="UTC+8 Mon-Fri 09:00-12:00, 14:00-18:00" data-testid="peak-hours-window-input" />
                  </label>
                </template>
              </div>
            </div>

            <Failure :error="modelTest.error.value" />
            <el-alert
              v-if="currentModelTestResult"
              :type="currentModelTestResult.ok ? 'success' : 'error'"
              show-icon
              :closable="true"
              data-testid="model-test-result"
              :title="`${t(currentModelTestResult.ok ? 'Connection OK' : 'Connection Failed')} · ${currentModelTestResult.message}`"
              @close="if (currentProfile) { const next = { ...modelTestResults }; delete next[currentProfile.id]; modelTestResults = next }"
            >
              <div class="meta model-test-meta">
                <span>{{ t('Latency') }}: {{ currentModelTestResult.latency_ms }} ms</span>
                <span v-if="currentModelTestResult.status_code != null">· {{ t('HTTP Status') }}: {{ currentModelTestResult.status_code }}</span>
                <span v-if="currentModelTestResult.resolved_endpoint">· {{ t('Resolved Endpoint') }}: <code>{{ currentModelTestResult.resolved_endpoint }}</code></span>
              </div>
            </el-alert>
            <div class="profile-footer">
              <el-button
                plain
                type="primary"
                data-testid="model-test-btn"
                :loading="modelTest.busy.value"
                :disabled="!currentProfile.endpoint.trim() || modelSave.busy.value"
                @click="testModelProfile"
              >{{ t('Test Model Connection') }}</el-button>
              <el-button type="danger" plain :disabled="modelSave.busy.value" @click="removeProfile">{{ t('Remove Model Profile') }}</el-button>
            </div>
          </fieldset>
        </template>
        <p v-else class="meta">{{ t('No model profiles configured') }}</p>
        <fieldset class="profile-fields" :disabled="modelSave.busy.value">
          <legend>{{ t('Diagnostic Routing') }}</legend>
          <label v-for="(label, field) in routingFields" :key="field">{{ t(label) }}
            <el-select :model-value="diagnosticRouting[field]" clearable :value-on-clear="null"
              :placeholder="t('Use default model profile')" :disabled="modelSave.busy.value" @change="setRouting(field, $event)">
              <el-option v-for="(profile, index) in profiles" :key="index" :value="profile.id" :label="profile.name || profile.id" />
            </el-select>
          </label>
        </fieldset>
        <el-alert v-if="duplicateProfileNames.size > 0" :title="t('Profile display names must be unique. Rename duplicate entries before saving.')" type="warning" :closable="false" />
        <el-alert v-else-if="!validProfiles" :title="t('Enter unique profile names, endpoints, and API model names. Costs must be non-negative decimals.')" type="warning" :closable="false" />
        <div class="toolbar"><el-button type="primary" native-type="submit" :loading="modelSave.busy.value" :disabled="!validProfiles">{{ t('Save') }}</el-button><span v-if="modelSaved" role="status">{{ t('Saved') }}</span></div>
      </form>
    </section>
    <section v-show="section === 'observability'" class="panel jenkins" v-loading="obsLoad.busy.value && !obs">
      <div class="section-head">
        <h2>{{ t('Observability (Langfuse)') }}</h2>
        <div class="toolbar">
          <el-tag v-if="obsTestResult" :type="obsTestResult.connected ? 'success' : 'danger'" effect="plain" data-testid="obs-test-status">
            {{ t(obsTestResult.connected ? 'Connected' : 'Disconnected') }}
          </el-tag>
          <el-button :loading="obsTest.busy.value" :disabled="!obs || obs.provider === 'none' || !obs.enabled" data-testid="obs-test-btn" @click="testObservability">
            {{ t('Test Connection') }}
          </el-button>
        </div>
      </div>
      <p class="meta">{{ t('Optional external tracing & score export. Disabled by default; never blocks CI runs or quality gates.') }}</p>
      <Failure :error="obsLoad.error.value || obsSave.error.value || obsTest.error.value" />
      <el-alert v-if="obsTestResult?.detail" :type="obsTestResult.connected ? 'success' : 'warning'" :closable="false" :title="obsTestResult.detail" />
      <form v-if="obs" data-testid="observability-settings" class="form-stack section-gap" @submit.prevent="saveObservability" @input="obsSaved = false" @change="obsSaved = false">
        <div class="profile-fields">
          <label>{{ t('Observability Provider') }}
            <el-select :model-value="obs.provider" :disabled="obsSave.busy.value" @change="onObsProviderChange">
              <el-option value="none" :label="t('None (Disabled)')" />
              <el-option value="langfuse" :label="t('Langfuse (External)')" />
            </el-select>
          </label>
          <div class="profile-options">
            <el-switch v-model="obs.enabled" :active-text="t('Enabled')" :disabled="obs.provider === 'none' || obsSave.busy.value" />
          </div>
        </div>
        <template v-if="obs.provider === 'langfuse'">
          <label>{{ t('Langfuse Base URL') }}
            <el-input v-model="obs.base_url" type="url" placeholder="https://cloud.langfuse.com" :disabled="obsSave.busy.value" />
          </label>
          <label>{{ t('Langfuse Credential') }}
            <el-select v-model="obs.credential_id" :loading="vault.busy.value" :placeholder="t('None')" clearable :value-on-clear="null" :disabled="obsSave.busy.value" @change="obsSaved = false">
              <el-option v-if="obs.credential_id && !langfuseCredentials.some(item => item.id === obs?.credential_id)" :value="obs.credential_id" :label="obs.credential_id" />
              <el-option v-for="item in langfuseCredentials" :key="item.id" :label="item.name" :value="item.id" />
            </el-select>
          </label>
          <label>{{ t('Project Slug (Optional)') }}
            <el-input v-model="obs.project_slug" placeholder="my-agent-project" :disabled="obsSave.busy.value" />
          </label>
          <div class="profile-options">
            <el-checkbox v-model="obs.emit_eval_scores" :disabled="obsSave.busy.value">{{ t('Emit Evaluation Scores to Langfuse') }}</el-checkbox>
            <el-checkbox v-model="obs.enable_trace_import" :disabled="obsSave.busy.value">{{ t('Enable Failed-Trace Import into Datasets') }}</el-checkbox>
          </div>
          <el-alert v-if="!validObservability" type="warning" :closable="false"
            :title="t('Enabled Langfuse requires a Base URL and a langfuse Vault credential. Project slug must use letters, digits, dots, hyphens, or underscores.')" />
        </template>
        <div class="toolbar">
          <el-button link type="primary" @click="selectSection('credentials')">{{ t('Credentials Vault') }}</el-button>
          <el-button type="primary" native-type="submit" :loading="obsSave.busy.value" :disabled="!validObservability">{{ t('Save') }}</el-button>
          <span v-if="obsSaved" role="status">{{ t('Saved') }}</span>
        </div>
      </form>
    </section>
    <section v-show="section === 'credentials'" class="panel" v-loading="vault.busy.value && !credentials">
      <div class="section-head"><h2>{{ t('Credentials Vault') }}</h2><el-button :disabled="!credentials" @click="open()">{{ t('New Credential') }}</el-button></div>
      <Failure :error="vault.error.value" />
      <el-table v-if="credentials" :data="credentials" :empty-text="t('No Credentials found')" size="small">
        <CredentialColumn :label="t('Name')" prop="name" min-width="160" />
        <CredentialColumn :label="t('Kind')" min-width="140"><template #default="{ row }">{{ t(row.kind) }}</template></CredentialColumn>
        <CredentialColumn :label="t('Secret')" min-width="110"><template #default><code>********</code></template></CredentialColumn>
        <CredentialColumn :label="t('Action')" width="110"><template #default="{ row }"><el-button text @click="open(row)">{{ t('Rotate') }}</el-button></template></CredentialColumn>
      </el-table>
    </section>
    <section v-show="section === 'audit'" class="panel" v-loading="auditLoad.busy.value && !entries">
      <div class="section-head"><h2>{{ t('Immutable Audit Log') }}</h2></div>
      <form class="filters section-gap" @submit.prevent="audit(1, true)">
        <label class="filter-label">{{ t('Operation') }}<el-input v-model="operation" /></label>
        <label class="filter-label">{{ t('Correlation ID') }}<el-input v-model="correlation" /></label>
        <el-button native-type="submit" :loading="auditLoad.busy.value">{{ t('Search') }}</el-button>
      </form>
      <Failure :error="auditLoad.error.value" />
      <el-table v-if="entries" class="section-gap" :data="entries.items" :empty-text="t('No Audit Entries found')" size="small">
        <AuditEntryColumn :label="t('Time')" min-width="155"><template #default="{ row }">{{ time(row.created_at) }}</template></AuditEntryColumn>
        <AuditEntryColumn :label="t('Operation')" prop="operation" min-width="150" />
        <AuditEntryColumn :label="t('Resource')" min-width="155"><template #default="{ row }">{{ row.resource_type }} <code>{{ row.resource_id }}</code></template></AuditEntryColumn>
        <AuditEntryColumn :label="t('Correlation ID')" min-width="235"><template #default="{ row }"><code>{{ row.correlation_id }}</code></template></AuditEntryColumn>
      </el-table>
      <Pager :page="auditPage" :size="size" :total="entries?.total ?? 0" :busy="auditLoad.busy.value" @change="audit" />
    </section>
    <el-dialog v-model="dialog" :close-on-click-modal="false" :title="t(rotation ? 'Rotate' : 'New Credential')" width="460" @closed="credential.secret = ''; assignCredentialToProfile = false">
      <Failure :error="credentialSave.error.value" />
      <form class="form-stack" @submit.prevent="saveCredential">
        <template v-if="!rotation">
          <label>{{ t('Name') }}<el-input v-model="credential.name" required /></label>
          <label>{{ t('Kind') }}<el-select v-model="credential.kind"><el-option v-for="kind in kinds" :key="kind" :label="t(kind)" :value="kind" /></el-select></label>
        </template>
        <p v-else>{{ rotation.name }}</p>
        <label>{{ t('Secret') }}
          <el-input
            v-if="['ssh', 'git_ssh'].includes(rotation ? rotation.kind : credential.kind)"
            v-model="credential.secret"
            type="textarea"
            :rows="6"
            :placeholder="t((rotation ? rotation.kind : credential.kind) === 'git_ssh' ? 'Paste unencrypted OpenSSH / PEM private key for Git checkout (separate from deploy SSH keys)' : 'Paste full PEM / OpenSSH private key')"
            required
          />
          <el-input v-else-if="(rotation ? rotation.kind : credential.kind) === 'langfuse'" v-model="credential.secret" type="password" autocomplete="new-password" placeholder='{"public_key":"pk-lf-...","secret_key":"sk-lf-..."}' required />
          <el-input v-else v-model="credential.secret" type="password" autocomplete="new-password" required />
        </label>
        <div class="toolbar dialog-footer">
          <el-button :disabled="credentialSave.busy.value" @click="dialog = false">{{ t('Cancel') }}</el-button>
          <el-button native-type="submit" type="primary" :loading="credentialSave.busy.value">{{ t('Save') }}</el-button>
        </div>
      </form>
    </el-dialog>
  </section>
</template>

<style scoped>
.panel { animation: appear .18s var(--ease-out); }
.jenkins .form-stack, .git-network .form-stack { max-width: 720px; }
.mono-input :deep(textarea), .mono-input :deep(input) { font-family: var(--mono); font-size: 13px; }
.profile-options { display: flex; flex-wrap: wrap; gap: 18px; align-items: center; align-self: end; min-height: var(--el-component-size); }
.profile-options .el-checkbox { margin-right: 0; }
.profile-fields { display: grid; align-items: end; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 18px; min-width: 0; }
.profile-card { display: grid; grid-template-columns: minmax(0, 1fr); gap: 18px; align-items: stretch; }
.profile-group { display: grid; gap: 12px; padding-bottom: 16px; border-bottom: 1px dashed var(--el-border-color-lighter); }
.profile-group:last-of-type { padding-bottom: 4px; border-bottom: none; }
.profile-group-head { display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: 6px 12px; }
.profile-group-head strong { font-size: 13.5px; color: var(--el-text-color-primary); }
.profile-grid { display: grid; align-items: start; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px 18px; min-width: 0; }
.input-with-action { display: flex; gap: 8px; align-items: center; width: 100%; }
.input-with-action :deep(.el-select) { flex: 1; min-width: 0; }
.full-span { grid-column: 1 / -1; }
.field-label-row { display: inline-flex; align-items: center; gap: 6px; font-weight: 600; color: var(--el-text-color-primary); }
.field-tag { padding: 1px 6px; border-radius: 4px; font-size: 11px; font-weight: 600; background: var(--el-color-primary-light-9); color: var(--el-color-primary); }
.field-hint { display: block; margin-top: 2px; font-size: 11.5px; line-height: 1.45; font-weight: 400; color: var(--el-text-color-secondary); }
.field-error { display: block; margin-top: 2px; font-size: 11.5px; line-height: 1.45; font-weight: 500; color: var(--el-color-danger); }
.pricing-tier-toggle { padding-top: 2px; }
.profile-footer { display: flex; justify-content: flex-end; gap: 10px; flex-wrap: wrap; padding-top: 4px; }
.model-test-meta { display: flex; flex-wrap: wrap; gap: 4px 8px; font-size: 12px; margin-top: 2px; }
@media (width <= 680px) {
  .profile-fields, .profile-grid { grid-template-columns: minmax(0, 1fr); }
}
fieldset.profile-fields { margin: 0; padding: 16px; border: 1px solid var(--el-border-color); border-radius: 8px; }
</style>
