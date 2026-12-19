<script setup lang="ts">
import { ElTable, ElTableColumn } from 'element-plus'
import { computed, onMounted, reactive, ref } from 'vue'
import { Boxes, History, KeyRound, Laptop, RefreshCw, Server } from 'lucide-vue-next'
import { ApiError, useApi } from '../api'
import { useAction } from '../async'
import type { AuditEntry, Credential, Dependency, DiagnosticRouting, JenkinsSettings, ModelProfile, ModelProtocol, ModelSettings, Page } from '../contracts'
import { t, time } from '../i18n'
import Failure from '../components/Failure.vue'
import LocalHostsPanel from '../components/LocalHostsPanel.vue'
import Pager from '../components/Pager.vue'
import Status from '../components/Status.vue'

const CredentialColumn = ElTableColumn<Credential>
const AuditEntryColumn = ElTableColumn<AuditEntry>

const sections = [
  { key: 'jenkins', label: 'jenkins', icon: Server },
  { key: 'local-hosts', label: 'Local Hosts', icon: Laptop },
  { key: 'models', label: 'Models', icon: Boxes },
  { key: 'credentials', label: 'Credentials', icon: KeyRound },
  { key: 'audit', label: 'Audit', icon: History },
]
const section = ref('jenkins')
const api = useApi()
const jenkinsLoad = useAction(), jenkinsSave = useAction(), dependency = useAction()
const modelLoad = useAction(), modelSave = useAction(), vault = useAction(), credentialSave = useAction(), auditLoad = useAction()
const jenkins = ref<JenkinsSettings>(), model = ref<ModelSettings>(), dependencyRows = ref<Dependency[]>()
const credentials = ref<Credential[]>(), entries = ref<Page<AuditEntry>>()
const auditPage = ref(1), size = 20
const operation = ref(''), correlation = ref('')
let auditFilters = new URLSearchParams()
const jenkinsSaved = ref(false), modelSaved = ref(false)
const profiles = ref<ModelProfile[]>([]), selectedProfile = ref(0), defaultProfile = ref<string | null>(null)
const diagnosticRouting = reactive<DiagnosticRouting>({ fast_profile_id: null, deep_profile_id: null })
const routingChanged = ref(false)
const routingFields = { fast_profile_id: 'Fast Diagnostic Profile', deep_profile_id: 'Deep Diagnostic Profile' } as const
const pricingPresets: Record<string, [input: string, output: string]> = {
  'deepseek-v4-pro (peak)': ['1.32', '3.96'],
  'deepseek-v4-pro (off-peak)': ['0.66', '1.98'],
  'deepseek-flash (peak)': ['0.30', '1.20'],
  'gpt-4.1': ['2.00', '8.00'],
  'gpt-4.1-mini': ['0.40', '1.60'],
  'claude-sonnet-4': ['3.00', '15.00'],
  'gemini-2.5-pro': ['1.25', '10.00'],
  'Local / Free': ['0', '0'],
}
const protocols: ModelProtocol[] = ['openai_compatible', 'anthropic_messages', 'gemini_generate_content']
const vendorPresets: Record<string, { protocol?: ModelProtocol; endpoint?: string; placeholder?: string; local?: boolean }> = {
  deepseek: { endpoint: 'https://api.deepseek.com', placeholder: 'deepseek-v4-pro' },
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
const modelCredentials = computed(() => credentials.value?.filter(item => ['model', 'llm'].includes(item.kind.toLowerCase())) ?? [])
function usesLegacyName(profile: ModelProfile) {
  return model.value?.profiles === undefined && profile.id.trim() === 'legacy' && profile.vendor === 'custom'
}
const validProfiles = computed(() => {
  const ids = profiles.value.map(profile => profile.id.trim())
  return new Set(ids).size === ids.length && profiles.value.every(profile =>
    profile.id.trim() && (profile.name.trim() || usesLegacyName(profile)) && profile.endpoint.trim() && profile.model.trim() &&
    [profile.input_cost_per_1m_usd, profile.output_cost_per_1m_usd].every(cost => !cost?.trim() || /^\d+(\.\d+)?$/.test(cost.trim())))
})
const dialog = ref(false), rotation = ref<Credential>()
const credential = reactive({ name: '', kind: 'git', secret: '' })
const kinds = ['git', 'github', 'gitee', 'jenkins', 'ssh', 'webhook', 'model', 'llm']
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
  void dependencies()
  void loadVault()
  void audit()
})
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
function loadModel(settings: ModelSettings) {
  model.value = settings
  diagnosticRouting.fast_profile_id = settings.diagnostic_routing?.fast_profile_id ?? null
  diagnosticRouting.deep_profile_id = settings.diagnostic_routing?.deep_profile_id ?? null
  routingChanged.value = false
  profiles.value = settings.profiles?.map(profile => ({ ...profile })) ?? (settings.endpoint && settings.model ? [{
    id: 'legacy', name: settings.model, vendor: 'custom', protocol: 'openai_compatible',
    endpoint: settings.endpoint, model: settings.model, credential_id: settings.credential_id,
  }] : [])
  defaultProfile.value = settings.profiles === undefined ? profiles.value[0]?.id ?? null : settings.default_profile_id ?? null
  selectedProfile.value = Math.max(0, profiles.value.findIndex(profile => profile.id === defaultProfile.value))
}
function addProfile() {
  const id = !profiles.value.length && model.value?.profiles === undefined ? 'legacy' : crypto.randomUUID()
  if (!profiles.value.length) defaultProfile.value = id
  selectedProfile.value = profiles.value.push({ id, name: '', vendor: 'custom', protocol: 'openai_compatible', endpoint: '', model: '' }) - 1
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
function renameProfileId(id: string) {
  const profile = currentProfile.value
  if (defaultProfile.value === profile.id) defaultProfile.value = id
  for (const field of ['fast_profile_id', 'deep_profile_id'] as const) {
    if (diagnosticRouting[field] === profile.id) setRouting(field, id)
  }
  profile.id = id
  modelSaved.value = false
}
function applyPreset(vendor: string) {
  const profile = currentProfile.value, preset = vendorPresets[vendor]
  if (!preset) return
  if (profile.vendor !== vendor || (preset.endpoint && profile.endpoint !== preset.endpoint)) profile.credential_id = null
  profile.vendor = vendor
  profile.protocol = preset.protocol ?? 'openai_compatible'
  if (preset.endpoint) profile.endpoint = preset.endpoint
  profile.is_local = preset.local ?? false
  modelSaved.value = false
}
function setRouting(field: keyof DiagnosticRouting, id: string | null) {
  diagnosticRouting[field] = id
  routingChanged.value = true
  modelSaved.value = false
}
function applyPricingPreset(name: string) {
  const preset = pricingPresets[name]
  const profile = currentProfile.value
  if (!preset || !profile) return
  const [input, output] = preset
  profile.input_cost_per_1m_usd = input
  profile.output_cost_per_1m_usd = output
  modelSaved.value = false
}
function saveModel() {
  return modelSave.run(async () => {
    if (!model.value || !validProfiles.value) return
    modelSaved.value = false
    const nextProfiles = profiles.value.map(profile => ({
      ...profile, id: profile.id.trim(), name: profile.name.trim() || profile.model.trim(), endpoint: profile.endpoint.trim(), model: profile.model.trim(),
      credential_id: profile.credential_id || null,
      input_cost_per_1m_usd: profile.input_cost_per_1m_usd?.trim() || null,
      output_cost_per_1m_usd: profile.output_cost_per_1m_usd?.trim() || null,
    }))
    const chosen = nextProfiles.find(profile => profile.id === defaultProfile.value?.trim())
    const legacy = { endpoint: chosen?.endpoint ?? null, model: chosen?.model ?? null, credential_id: chosen?.credential_id ?? null }
    const routing = routingChanged.value || diagnosticRouting.fast_profile_id || diagnosticRouting.deep_profile_id
      ? {
        fast_profile_id: diagnosticRouting.fast_profile_id?.trim() || null,
        deep_profile_id: diagnosticRouting.deep_profile_id?.trim() || null,
      }
      : undefined
    const legacyResponse = model.value.profiles === undefined
    const fitsLegacy = !nextProfiles.length || (nextProfiles.length === 1 && chosen?.id === 'legacy' &&
      (chosen.name === model.value.model || chosen.name === chosen.model) && chosen.vendor === 'custom' && chosen.protocol === 'openai_compatible' &&
      !chosen.is_local && !chosen.supports_json_mode && !chosen.input_cost_per_1m_usd && !chosen.output_cost_per_1m_usd)
    let response: ModelSettings
    try {
      response = await api.json<ModelSettings>('/settings/models', { method: 'PUT', body: {
        ...legacy, profiles: nextProfiles, default_profile_id: chosen?.id ?? null,
        ...(routing && { diagnostic_routing: routing }),
      } })
    } catch (error) {
      if (routing || !legacyResponse || !(error instanceof ApiError) || error.status !== 422 || error.message !== 'Invalid request') throw error
      if (!fitsLegacy) throw new ApiError(422, 'VALIDATION_ERROR', t('This server supports only a single model endpoint. Upgrade the server to save multi-vendor profiles.'))
      response = await api.json<ModelSettings>('/settings/models', { method: 'PUT', body: legacy })
    }
    if (response.profiles === undefined && !fitsLegacy) {
      throw new ApiError(422, 'VALIDATION_ERROR', t('This server supports only a single model endpoint. Upgrade the server to save multi-vendor profiles.'))
    }
    if (routing && !response.diagnostic_routing) {
      throw new ApiError(422, 'VALIDATION_ERROR', t('The server did not save diagnostic routing.'))
    }
    loadModel(response)
    modelSaved.value = true
    void audit(auditPage.value)
  })
}
function open(item?: Credential) {
  rotation.value = item
  Object.assign(credential, { name: '', kind: 'git', secret: '' })
  credentialSave.error.value = undefined
  dialog.value = true
}
function saveCredential() {
  return credentialSave.run(async () => {
    const current = rotation.value
    await api.json<Credential>(current ? '/credentials/' + encodeURIComponent(current.id) : '/credentials', {
      method: current ? 'PUT' : 'POST',
      body: current ? { secret: credential.secret } : { ...credential, name: credential.name.trim() },
    })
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
      <button v-for="item in sections" :key="item.key" type="button" :aria-pressed="section === item.key" @click="section = item.key">
        <component :is="item.icon" :size="16" />{{ t(item.label) }}
      </button>
    </nav>
    <section v-show="section === 'jenkins'" class="panel jenkins" v-loading="jenkinsLoad.busy.value">
      <div class="section-head">
        <h2>{{ t('Jenkins Execution Engine') }}</h2>
        <div class="toolbar"><Status v-if="dependencyRows?.find(item => item.name.toLowerCase() === 'jenkins')" :value="dependencyRows.find(item => item.name.toLowerCase() === 'jenkins')!.status" /><el-button size="small" :loading="dependency.busy.value" @click="dependencies"><RefreshCw v-if="!dependency.busy.value" :size="14" />{{ t('Refresh') }}</el-button></div>
      </div>
      <Failure :error="jenkinsLoad.error.value || jenkinsSave.error.value" /><Failure :error="dependency.error.value" />
      <form v-if="jenkins" class="form-stack" @submit.prevent="saveJenkins" @input="jenkinsSaved = false">
        <label>{{ t('Endpoint URL') }}<el-input v-model="jenkins.url" type="url" /></label>
        <label>{{ t('Credential') }}<el-select v-model="jenkins.credential_id" :loading="vault.busy.value" :placeholder="t('None')" clearable :value-on-clear="null" @change="jenkinsSaved = false"><el-option v-for="item in credentials?.filter(item => ['jenkins'].includes(item.kind.toLowerCase()))" :key="item.id" :label="item.name" :value="item.id" /></el-select></label>
        <div class="toolbar">
          <el-button link type="primary" @click="section = 'credentials'">{{ t('Credentials Vault') }}</el-button>
          <el-button type="primary" native-type="submit" :loading="jenkinsSave.busy.value">{{ t('Save') }}</el-button><span v-if="jenkinsSaved" role="status">{{ t('Saved') }}</span></div>
      </form>
    </section>
    <LocalHostsPanel v-if="section === 'local-hosts'" />
    <section v-show="section === 'models'" class="panel" v-loading="modelLoad.busy.value">
      <div class="section-head"><h2>{{ t('Model Endpoints & Multi-Vendor Profiles') }}</h2>
        <el-button :disabled="!model || modelSave.busy.value" @click="addProfile">{{ t('Add Model Profile') }}</el-button>
      </div>
      <Failure :error="modelLoad.error.value || modelSave.error.value" />
      <form v-if="model" data-testid="model-settings" class="form-stack" @submit.prevent="saveModel" @input="modelSaved = false" @change="modelSaved = false">
        <template v-if="currentProfile">
          <div class="profile-fields">
            <label>{{ t('Model Profile') }}
              <el-select v-model="selectedProfile" :disabled="modelSave.busy.value">
                <el-option v-for="(profile, index) in profiles" :key="index" :value="index" :label="profile.name || profile.id" />
              </el-select>
            </label>
            <label>{{ t('Default Model Profile') }}
              <el-select v-model="defaultProfile" clearable :value-on-clear="null" :placeholder="t('None')" :disabled="modelSave.busy.value" @change="modelSaved = false">
                <el-option v-for="(profile, index) in profiles" :key="index" :value="profile.id" :label="profile.name || profile.id" />
              </el-select>
            </label>
          </div>
          <fieldset class="profile-fields" :disabled="modelSave.busy.value">
            <label>{{ t('Model Profile ID') }}<el-input :model-value="currentProfile.id" required @update:model-value="renameProfileId" /></label>
            <label>{{ t('Name') }}<el-input v-model="currentProfile.name" :required="!usesLegacyName(currentProfile)" :placeholder="usesLegacyName(currentProfile) ? t('Defaults to model name') : undefined" /></label>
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
            <label>{{ t('Endpoint URL') }}<el-input v-model="currentProfile.endpoint" type="url" required /></label>
            <label>{{ t('Model') }}<el-input v-model="currentProfile.model" :placeholder="vendorPresets[currentProfile.vendor]?.placeholder" required /></label>
            <label>{{ t('Credential') }}
              <el-select v-model="currentProfile.credential_id" :loading="vault.busy.value" :placeholder="t('None')" clearable :value-on-clear="null" :disabled="modelSave.busy.value" @change="modelSaved = false">
                <el-option v-if="currentProfile.credential_id && !modelCredentials.some(item => item.id === currentProfile?.credential_id)" :value="currentProfile.credential_id" :label="currentProfile.credential_id" />
                <el-option v-for="item in modelCredentials" :key="item.id" :label="item.name" :value="item.id" />
              </el-select>
            </label>
            <div class="profile-options">
              <el-checkbox v-model="currentProfile.is_local">{{ t('Local Endpoint') }}</el-checkbox>
              <el-checkbox v-model="currentProfile.supports_json_mode">{{ t('Supports JSON Mode') }}</el-checkbox>
            </div>
            <label>{{ t('Pricing Preset') }}
              <el-select model-value="" :placeholder="t('Select a pricing preset')" :disabled="modelSave.busy.value" @change="applyPricingPreset">
                <el-option v-for="([input, output], name) in pricingPresets" :key="name" :value="name"
                  :label="t(name) + ' · $' + input + ' / $' + output" />
              </el-select>
            </label>
            <label>{{ t('Input Cost (USD per 1M tokens)') }}<el-input v-model="currentProfile.input_cost_per_1m_usd" inputmode="decimal" /></label>
            <label>{{ t('Output Cost (USD per 1M tokens)') }}<el-input v-model="currentProfile.output_cost_per_1m_usd" inputmode="decimal" /></label>
            <el-button type="danger" plain :disabled="modelSave.busy.value" @click="removeProfile">{{ t('Remove Model Profile') }}</el-button>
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
        <el-alert v-if="!validProfiles" :title="t('Enter unique profile IDs, names, endpoints, and model names. Costs must be non-negative decimals.')" type="warning" :closable="false" />
        <div class="toolbar"><el-button type="primary" native-type="submit" :loading="modelSave.busy.value" :disabled="!validProfiles">{{ t('Save') }}</el-button><span v-if="modelSaved" role="status">{{ t('Saved') }}</span></div>
      </form>
    </section>
    <section v-show="section === 'credentials'" class="panel" v-loading="vault.busy.value">
      <div class="section-head"><h2>{{ t('Credentials Vault') }}</h2><el-button :disabled="!credentials" @click="open()">{{ t('New Credential') }}</el-button></div>
      <Failure :error="vault.error.value" />
      <el-table v-if="credentials" :data="credentials" :empty-text="t('No Credentials found')" size="small">
        <CredentialColumn :label="t('Name')" prop="name" min-width="130" />
        <CredentialColumn :label="t('Kind')" min-width="135"><template #default="{ row }">{{ t(row.kind) }}</template></CredentialColumn>
        <CredentialColumn :label="t('Secret')"><template #default><code>********</code></template></CredentialColumn>
        <CredentialColumn :label="t('Action')" width="100"><template #default="{ row }"><el-button text @click="open(row)">{{ t('Rotate') }}</el-button></template></CredentialColumn>
      </el-table>
    </section>
    <section v-show="section === 'audit'" class="panel" v-loading="auditLoad.busy.value">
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
    <el-dialog v-model="dialog" :close-on-click-modal="false" :title="t(rotation ? 'Rotate' : 'New Credential')" width="460" @closed="credential.secret = ''">
      <Failure :error="credentialSave.error.value" />
      <form class="form-stack" @submit.prevent="saveCredential">
        <template v-if="!rotation">
          <label>{{ t('Name') }}<el-input v-model="credential.name" required /></label>
          <label>{{ t('Kind') }}<el-select v-model="credential.kind"><el-option v-for="kind in kinds" :key="kind" :label="t(kind)" :value="kind" /></el-select></label>
        </template>
        <p v-else>{{ rotation.name }}</p>
        <label>{{ t('Secret') }}
          <el-input v-if="(rotation ? rotation.kind : credential.kind) === 'ssh'" v-model="credential.secret" type="textarea" :rows="6" :placeholder="t('Paste full PEM / OpenSSH private key')" required />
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
.panel { animation: appear .18s var(--ease); }
.jenkins .form-stack { max-width: 680px; }
.profile-options { display: grid; gap: 8px; align-self: center; }
.profile-options .el-checkbox { margin-right: 0; }
.profile-fields { display: grid; align-items: end; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 18px; min-width: 0; }
@media (width <= 680px) {
  .profile-fields { grid-template-columns: minmax(0, 1fr); }
}
fieldset.profile-fields { margin: 0; padding: 12px; border: 1px solid var(--el-border-color); border-radius: 6px; }
</style>
