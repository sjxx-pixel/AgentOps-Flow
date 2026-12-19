<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import { Check, Copy, FolderPlus, Laptop, RefreshCw, Search, ShieldOff } from 'lucide-vue-next'
import { useApi } from '../api'
import { useAction } from '../async'
import type { AuthorizedRoot, DevelopmentHost, HostOS, PairingTokenView } from '../contracts'
import { t, time } from '../i18n'
import Failure from './Failure.vue'
import Status from './Status.vue'

const api = useApi()
const router = useRouter()
const loading = useAction(), pairing = useAction(), mutating = useAction()
const hosts = ref<DevelopmentHost[]>([])
const rootsByHost = reactive<Record<string, AuthorizedRoot[]>>({})
const pairForm = reactive<{ name: string; os_family: HostOS }>({ name: '', os_family: 'WINDOWS' })
const issuedToken = ref<PairingTokenView>()
const copied = ref('')

const rootDialogHost = ref<DevelopmentHost>()
const rootForm = reactive({ display_label: '', opaque_root_key: '' })
const lastAddedRoot = ref<{ key: string; label: string }>()

const originUrl = computed(() => {
  if (typeof window !== 'undefined' && window.location.origin.startsWith('http://')) {
    if (window.location.port === '15173') return 'http://127.0.0.1:18000'
    return window.location.origin
  }
  return 'http://127.0.0.1:18000'
})

const pairCommand = computed(() =>
  issuedToken.value
    ? `python -m aof_hostd pair --url ${originUrl.value} --token ${issuedToken.value.pairing_token}`
    : '',
)

async function copyText(key: string, text: string) {
  try {
    await navigator.clipboard?.writeText(text)
    copied.value = key
    window.setTimeout(() => { if (copied.value === key) copied.value = '' }, 1800)
  } catch { /* ignore clipboard errors in restricted environments */ }
}

function load() {
  return loading.run(async () => {
    const list = await api.json<DevelopmentHost[]>('/local-workspace/hosts')
    hosts.value = list
    await Promise.all(
      list.map(async host => {
        try {
          rootsByHost[host.id] = await api.json<AuthorizedRoot[]>(`/local-workspace/hosts/${encodeURIComponent(host.id)}/roots`)
        } catch {
          rootsByHost[host.id] = []
        }
      }),
    )
  })
}

onMounted(() => void load())

function issuePairingToken() {
  return pairing.run(async () => {
    if (!pairForm.name.trim()) return
    issuedToken.value = await api.json<PairingTokenView>('/local-workspace/hosts/pairing-token', {
      method: 'POST',
      body: { name: pairForm.name.trim(), os_family: pairForm.os_family },
    })
    pairForm.name = ''
    await load()
  })
}

function revokeHost(host: DevelopmentHost) {
  return mutating.run(async () => {
    await api.json<DevelopmentHost>(`/local-workspace/hosts/${encodeURIComponent(host.id)}/revoke`, {
      method: 'POST',
      body: { version_no: host.version_no },
    })
    await load()
  })
}

function openAddRoot(host: DevelopmentHost) {
  rootDialogHost.value = host
  rootForm.display_label = ''
  rootForm.opaque_root_key = ''
  lastAddedRoot.value = undefined
  mutating.error.value = undefined
}

function addRoot() {
  return mutating.run(async () => {
    const host = rootDialogHost.value
    if (!host || !rootForm.display_label.trim() || !rootForm.opaque_root_key.trim()) return
    const key = rootForm.opaque_root_key.trim()
    const label = rootForm.display_label.trim()
    await api.json<AuthorizedRoot>(`/local-workspace/hosts/${encodeURIComponent(host.id)}/roots`, {
      method: 'POST',
      body: { opaque_root_key: key, display_label: label },
    })
    lastAddedRoot.value = { key, label }
    rootDialogHost.value = undefined
    await load()
  })
}

function revokeRoot(root: AuthorizedRoot) {
  return mutating.run(async () => {
    await api.json<AuthorizedRoot>(`/local-workspace/roots/${encodeURIComponent(root.id)}/revoke`, {
      method: 'POST',
      body: { version_no: root.version_no },
    })
    await load()
  })
}

function openDiscovery() {
  void router.push({ path: '/projects', query: { discover: '1' } })
}
</script>

<template>
  <section class="panel local-hosts" v-loading="loading.busy.value && !hosts.length">
    <div class="section-head">
      <h2><Laptop :size="18" /> {{ t('Local Hosts') }}</h2>
      <div class="toolbar">
        <el-button size="small" type="primary" plain @click="openDiscovery">
          <Search :size="14" />{{ t('Discover Local Projects') }}
        </el-button>
        <el-button size="small" :loading="loading.busy.value" @click="load">
          <RefreshCw v-if="!loading.busy.value" :size="14" />{{ t('Refresh') }}
        </el-button>
      </div>
    </div>
    <p class="meta">{{ t('Windows-native companion is supported in v1.5 (Linux/macOS deferred to P10-D).') }}</p>
    <Failure :error="loading.error.value || pairing.error.value || mutating.error.value" />

    <form class="pair-form section-gap" @submit.prevent="issuePairingToken">
      <label>{{ t('Host Name') }}
        <el-input v-model="pairForm.name" placeholder="win-dev-box" required />
      </label>
      <label>{{ t('Operating System') }}
        <el-select v-model="pairForm.os_family">
          <el-option value="WINDOWS" label="Windows" />
          <el-option value="WSL2" label="WSL2" />
          <el-option value="LINUX" label="Linux (P10-D)" />
          <el-option value="MACOS" label="macOS (P10-D)" />
        </el-select>
      </label>
      <el-button type="primary" native-type="submit" :loading="pairing.busy.value" :disabled="!pairForm.name.trim()">
        {{ t('Generate Pairing Token') }}
      </el-button>
    </form>

    <div v-if="issuedToken" class="callout section-gap" data-testid="pairing-token-callout">
      <div class="section-head">
        <strong>{{ t('One-Time Pairing Token') }} · {{ issuedToken.name }}</strong>
        <el-button size="small" @click="copyText('pair', pairCommand)">
          <component :is="copied === 'pair' ? Check : Copy" :size="14" />{{ t(copied === 'pair' ? 'Copied' : 'Copy') }}
        </el-button>
      </div>
      <p class="meta">{{ t('Token is shown once and expires in 10 minutes. Run the companion commands on your local machine:') }}</p>
      <pre class="cli-box"><code>{{ pairCommand }}
python -m aof_hostd run</code></pre>
    </div>

    <div v-if="lastAddedRoot" class="callout section-gap" data-testid="root-cli-callout">
      <strong>{{ t('Also register this local folder on your companion host:') }}</strong>
      <pre class="cli-box"><code>python -m aof_hostd root add {{ lastAddedRoot.key }} &lt;your-local-folder-path&gt;</code></pre>
    </div>

    <h3 class="section-gap">{{ t('Connected Hosts') }}</h3>
    <p v-if="!hosts.length && !loading.busy.value" class="meta">{{ t('No local hosts paired yet') }}</p>

    <div class="host-grid section-gap">
      <article v-for="host in hosts" :key="host.id" class="host-card" :data-testid="'host-card-' + host.name">
        <div class="section-head">
          <div class="host-title">
            <strong>{{ host.name }}</strong>
            <Status :value="host.status" />
            <el-tag size="small" type="info">{{ host.os_family }}</el-tag>
          </div>
          <div class="toolbar">
            <el-button
              v-if="host.status === 'ONLINE' || host.status === 'OFFLINE'"
              size="small"
              @click="openAddRoot(host)"
            >
              <FolderPlus :size="14" />{{ t('Add Authorized Directory') }}
            </el-button>
            <el-button
              v-if="host.status !== 'REVOKED'"
              size="small"
              type="danger"
              plain
              :loading="mutating.busy.value"
              @click="revokeHost(host)"
            >
              <ShieldOff :size="14" />{{ t('Revoke Host') }}
            </el-button>
          </div>
        </div>
        <div class="meta">{{ t('Last seen') }}: {{ time(host.last_seen_at) }}</div>

        <div class="roots-block">
          <div class="roots-head">{{ t('Authorized Directories') }}</div>
          <p v-if="!(rootsByHost[host.id]?.length)" class="meta">{{ t('No authorized directories yet') }}</p>
          <div v-for="root in rootsByHost[host.id] ?? []" :key="root.id" class="root-row">
            <div>
              <strong>{{ root.display_label }}</strong>
              <code class="root-key">{{ root.opaque_root_key }}</code>
              <Status v-if="root.revoked_at" value="REVOKED" />
            </div>
            <el-button
              v-if="!root.revoked_at && host.status !== 'REVOKED'"
              size="small"
              text
              type="danger"
              :loading="mutating.busy.value"
              @click="revokeRoot(root)"
            >
              {{ t('Revoke Directory') }}
            </el-button>
          </div>
        </div>
      </article>
    </div>

    <el-dialog
      :model-value="!!rootDialogHost"
      :title="t('Add Authorized Directory') + (rootDialogHost ? ' · ' + rootDialogHost.name : '')"
      width="480"
      :close-on-click-modal="false"
      @close="rootDialogHost = undefined"
    >
      <Failure :error="mutating.error.value" />
      <form class="form-stack" @submit.prevent="addRoot">
        <label>{{ t('Directory Label') }}
          <el-input v-model="rootForm.display_label" placeholder="Dev Projects" required />
        </label>
        <label>{{ t('Root Key') }}
          <el-input v-model="rootForm.opaque_root_key" placeholder="my-projects" required />
        </label>
        <p class="meta">{{ t('Also register this local folder on your companion host:') }} <code>python -m aof_hostd root add {{ rootForm.opaque_root_key || '&lt;key&gt;' }} &lt;path&gt;</code></p>
        <div class="toolbar dialog-footer">
          <el-button :disabled="mutating.busy.value" @click="rootDialogHost = undefined">{{ t('Cancel') }}</el-button>
          <el-button type="primary" native-type="submit" :loading="mutating.busy.value">{{ t('Save') }}</el-button>
        </div>
      </form>
    </el-dialog>
  </section>
</template>

<style scoped>
.local-hosts h2 { display: inline-flex; align-items: center; gap: 8px; }
.pair-form { display: grid; grid-template-columns: minmax(180px, 1.3fr) minmax(150px, 1fr) auto; gap: 12px; align-items: end; }
.callout { padding: 14px; border-radius: 10px; background: var(--subtle); border: 1px solid var(--border); }
.cli-box { margin: 8px 0 0; padding: 10px 12px; border-radius: 8px; background: var(--surface); border: 1px solid var(--border); overflow-x: auto; font-size: 12px; }
.host-grid { display: grid; gap: 14px; }
.host-card { padding: 16px; border-radius: 12px; border: 1px solid var(--border); background: var(--surface); display: grid; gap: 10px; }
.host-title { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.roots-block { border-top: 1px solid var(--border); padding-top: 10px; display: grid; gap: 8px; }
.roots-head { font-size: 12px; font-weight: 600; color: var(--muted); text-transform: uppercase; letter-spacing: .04em; }
.root-row { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 6px 10px; border-radius: 8px; background: var(--subtle); }
.root-key { margin-left: 8px; font-size: 12px; color: var(--muted); }
@media (width <= 720px) {
  .pair-form { grid-template-columns: minmax(0, 1fr); }
}
</style>
