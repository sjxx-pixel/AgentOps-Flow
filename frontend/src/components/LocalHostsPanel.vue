<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import { Check, Copy, FolderOpen, FolderPlus, Laptop, RefreshCw, Search, ShieldOff } from 'lucide-vue-next'
import { useApi } from '../api'
import { useAction } from '../async'
import type { AuthorizedRoot, DevelopmentHost, HostOS, PairingTokenView } from '../contracts'
import {
  desktopGetStatus,
  desktopPickFolder,
  desktopUnregisterHostRoot,
  isDesktopRuntime,
  type DesktopStatus,
} from '../desktop'
import {
  authorizeHostRoot,
  deriveUniqueRootKey,
  folderBaseName,
  normalizeDesktopRootError,
} from '../desktopAuthorizedRoot'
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
const revokingHost = ref<DevelopmentHost>()
const busyTargetId = ref('')
const rootForm = reactive({ display_label: '', opaque_root_key: '' })
const selectedFolderPath = ref('')
const lastAutoDerived = reactive({ label: '', key: '' })
const pickingFolder = ref(false)
const lastAddedRoot = ref<{ key: string; label: string; autoRegistered?: boolean; localPath?: string }>()
const inDesktop = isDesktopRuntime()
const desktopStatus = ref<DesktopStatus | null>(null)

const originUrl = computed(() => {
  if (inDesktop) {
    return desktopStatus.value?.pipe_path ? `pipe://${desktopStatus.value.pipe_path}` : 'pipe://auto'
  }
  if (typeof window !== 'undefined' && window.location.origin.startsWith('http://')) {
    if (window.location.hostname.endsWith('tauri.localhost')) return 'http://127.0.0.1:18000'
    if (window.location.port === '15173') return 'http://127.0.0.1:18000'
    return window.location.origin
  }
  return 'http://127.0.0.1:18000'
})

const desktopRootRequiresFolder = computed(() =>
  isBuiltInDesktopHost(rootDialogHost.value) && !selectedFolderPath.value.trim(),
)

function isBuiltInDesktopHost(host: DevelopmentHost | undefined): boolean {
  return Boolean(inDesktop && host && desktopStatus.value?.host_id && host.id === desktopStatus.value.host_id)
}

async function browseLocalFolder() {
  if (!inDesktop || pickingFolder.value) return
  pickingFolder.value = true
  mutating.error.value = undefined
  try {
    const picked = await desktopPickFolder()
    if (!picked) return
    selectedFolderPath.value = picked
    const base = folderBaseName(picked)
    const existing = rootDialogHost.value ? (rootsByHost[rootDialogHost.value.id] ?? []) : []
    const derivedKey = deriveUniqueRootKey(base, existing)
    if (!rootForm.display_label.trim() || rootForm.display_label === lastAutoDerived.label) {
      rootForm.display_label = base
      lastAutoDerived.label = base
    }
    if (!rootForm.opaque_root_key.trim() || rootForm.opaque_root_key === lastAutoDerived.key) {
      rootForm.opaque_root_key = derivedKey
      lastAutoDerived.key = derivedKey
    }
  } catch (cause) {
    mutating.error.value = normalizeDesktopRootError(cause)
  } finally {
    pickingFolder.value = false
  }
}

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
    if (inDesktop) {
      desktopStatus.value = await desktopGetStatus()
    }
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

onMounted(() => {
  void load()
  if (inDesktop) void desktopGetStatus().then(s => { desktopStatus.value = s })
})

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

function requestRevokeHost(host: DevelopmentHost) {
  mutating.error.value = undefined
  revokingHost.value = host
}

async function confirmRevokeHost() {
  const host = revokingHost.value
  if (!host) return
  busyTargetId.value = host.id
  try {
    await mutating.run(async () => {
      await api.json<DevelopmentHost>(`/local-workspace/hosts/${encodeURIComponent(host.id)}/revoke`, {
        method: 'POST',
        body: { version_no: host.version_no },
      })
      revokingHost.value = undefined
      await load()
    })
  } finally {
    busyTargetId.value = ''
  }
}

function openAddRoot(host: DevelopmentHost) {
  rootDialogHost.value = host
  rootForm.display_label = ''
  rootForm.opaque_root_key = ''
  selectedFolderPath.value = ''
  lastAutoDerived.label = ''
  lastAutoDerived.key = ''
  lastAddedRoot.value = undefined
  mutating.error.value = undefined
}

function closeRootDialog() {
  rootDialogHost.value = undefined
  selectedFolderPath.value = ''
  mutating.error.value = undefined
}

function addRoot() {
  return mutating.run(async () => {
    const host = rootDialogHost.value
    if (!host || !rootForm.display_label.trim() || !rootForm.opaque_root_key.trim()) return
    const builtIn = isBuiltInDesktopHost(host)
    if (builtIn && !selectedFolderPath.value.trim()) {
      throw new Error(t('Please click Browse Folder... to choose a local folder for the built-in Desktop host.'))
    }
    const result = await authorizeHostRoot({
      api,
      hostId: host.id,
      label: rootForm.display_label.trim(),
      key: rootForm.opaque_root_key.trim(),
      localPath: selectedFolderPath.value.trim(),
      isBuiltInDesktop: builtIn,
    })
    lastAddedRoot.value = {
      key: result.key,
      label: result.label,
      autoRegistered: result.autoRegistered,
      localPath: result.localPath,
    }
    rootDialogHost.value = undefined
    selectedFolderPath.value = ''
    await load()
  })
}

async function revokeRoot(root: AuthorizedRoot) {
  busyTargetId.value = root.id
  try {
    await mutating.run(async () => {
      await api.json<AuthorizedRoot>(`/local-workspace/roots/${encodeURIComponent(root.id)}/revoke`, {
        method: 'POST',
        body: { version_no: root.version_no },
      })
      const owner = hosts.value.find(h => h.id === root.host_id)
      if (isBuiltInDesktopHost(owner)) {
        try {
          await desktopUnregisterHostRoot(root.opaque_root_key)
        } catch {
          // Best-effort cleanup of local hostd entry after Control Plane revocation.
        }
      }
      await load()
    })
  } finally {
    busyTargetId.value = ''
  }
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
    <Failure :error="loading.error.value || pairing.error.value || (rootDialogHost || revokingHost ? undefined : mutating.error.value)" />

    <form v-if="!inDesktop" class="pair-form section-gap" @submit.prevent="issuePairingToken">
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
      <template v-if="lastAddedRoot.autoRegistered">
        <strong>{{ t('Authorized directory registered on built-in Desktop host') }}</strong>
        <p class="meta"><code>{{ lastAddedRoot.key }}</code> → <code>{{ lastAddedRoot.localPath }}</code></p>
      </template>
      <template v-else>
        <strong>{{ t('Also register this local folder on your companion host:') }}</strong>
        <pre class="cli-box"><code>python -m aof_hostd root add {{ lastAddedRoot.key }} {{ lastAddedRoot.localPath || '&lt;your-local-folder-path&gt;' }}</code></pre>
      </template>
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
            <el-tag v-if="isBuiltInDesktopHost(host)" size="small" type="success" data-testid="desktop-builtin-host-tag">
              {{ t('Built-in Desktop Host (0-Port)') }}
            </el-tag>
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
              :data-testid="'revoke-host-btn-' + host.name"
              :loading="busyTargetId === host.id && mutating.busy.value"
              :disabled="mutating.busy.value"
              @click="requestRevokeHost(host)"
            >
              <ShieldOff v-if="!(busyTargetId === host.id && mutating.busy.value)" :size="14" />{{ t('Revoke Host') }}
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
              :loading="busyTargetId === root.id && mutating.busy.value"
              :disabled="mutating.busy.value"
              @click="revokeRoot(root)"
            >
              {{ t('Revoke Directory') }}
            </el-button>
          </div>
        </div>
      </article>
    </div>

    <details v-if="inDesktop" class="manual-pair-details section-gap" data-testid="desktop-manual-pair-details">
      <summary>{{ t('Pair an additional external companion host (Advanced)') }}</summary>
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
    </details>

    <el-dialog
      :model-value="!!rootDialogHost"
      :title="t('Add Authorized Directory') + (rootDialogHost ? ' · ' + rootDialogHost.name : '')"
      width="480"
      :close-on-click-modal="false"
      @close="closeRootDialog"
    >
      <Failure :error="mutating.error.value" />
      <form class="form-stack" @submit.prevent="addRoot">
        <div v-if="inDesktop" class="folder-picker-row">
          <el-button
            type="primary"
            plain
            size="small"
            data-testid="desktop-pick-folder-btn"
            :loading="pickingFolder"
            @click="browseLocalFolder"
          >
            <FolderOpen v-if="!pickingFolder" :size="14" />{{ t('Browse Folder...') }}
          </el-button>
          <code v-if="selectedFolderPath" class="picked-path" data-testid="desktop-picked-folder-path">{{ selectedFolderPath }}</code>
        </div>
        <p v-if="desktopRootRequiresFolder" class="meta folder-required-hint" data-testid="desktop-folder-required-hint">
          {{ t('Please click Browse Folder... to choose a local folder for the built-in Desktop host.') }}
        </p>
        <label>{{ t('Directory Label') }}
          <el-input v-model="rootForm.display_label" placeholder="Dev Projects" required />
        </label>
        <label>{{ t('Root Key') }}
          <el-input v-model="rootForm.opaque_root_key" placeholder="my-projects" required />
        </label>
        <p v-if="isBuiltInDesktopHost(rootDialogHost) && selectedFolderPath" class="meta">
          {{ t('This folder will be automatically registered with the built-in Desktop companion on save.') }}
        </p>
        <p v-else-if="!isBuiltInDesktopHost(rootDialogHost)" class="meta">{{ t('Also register this local folder on your companion host:') }} <code>python -m aof_hostd root add {{ rootForm.opaque_root_key || '&lt;key&gt;' }} {{ selectedFolderPath || '&lt;path&gt;' }}</code></p>
        <div class="toolbar dialog-footer">
          <el-button :disabled="mutating.busy.value" @click="closeRootDialog">{{ t('Cancel') }}</el-button>
          <el-button
            type="primary"
            native-type="submit"
            data-testid="save-authorized-root-btn"
            :loading="mutating.busy.value"
            :disabled="desktopRootRequiresFolder"
          >{{ t('Save') }}</el-button>
        </div>
      </form>
    </el-dialog>

    <el-dialog
      :model-value="!!revokingHost"
      :title="t('Revoke Host') + (revokingHost ? ' · ' + revokingHost.name : '')"
      width="460"
      :close-on-click-modal="false"
      @close="revokingHost = undefined; mutating.error.value = undefined"
    >
      <Failure :error="mutating.error.value" />
      <p v-if="isBuiltInDesktopHost(revokingHost)" class="meta" data-testid="revoke-builtin-warning">
        {{ t('Revoking the built-in Desktop host will disconnect local project discovery and service management until it is paired again. Are you sure you want to continue?') }}
      </p>
      <p v-else class="meta">
        {{ t('Revoking this host disconnects its companion daemon and blocks future local workspace commands until re-paired.') }}
      </p>
      <template #footer>
        <div class="toolbar dialog-footer">
          <el-button :disabled="mutating.busy.value" @click="revokingHost = undefined; mutating.error.value = undefined">{{ t('Cancel') }}</el-button>
          <el-button
            type="danger"
            data-testid="confirm-revoke-host-btn"
            :loading="mutating.busy.value"
            @click="confirmRevokeHost"
          >{{ t('Revoke Host') }}</el-button>
        </div>
      </template>
    </el-dialog>
  </section>
</template>

<style scoped>
.local-hosts h2 { display: inline-flex; align-items: center; gap: 8px; }
.pair-form { display: grid; grid-template-columns: minmax(180px, 1.3fr) minmax(150px, 1fr) auto; gap: 12px; align-items: end; }
.manual-pair-details { padding: 12px 14px; border-radius: 10px; border: 1px solid var(--border); background: var(--subtle); }
.manual-pair-details summary { cursor: pointer; font-weight: 600; font-size: 13px; color: var(--text); }
.folder-required-hint { color: var(--warning); }
.callout { padding: 14px; border-radius: 10px; background: var(--subtle); border: 1px solid var(--border); }
.cli-box { margin: 8px 0 0; padding: 10px 12px; border-radius: 8px; background: var(--surface); border: 1px solid var(--border); overflow-x: auto; font-size: 12px; }
.host-grid { display: grid; gap: 14px; }
.host-card { padding: 16px; border-radius: 12px; border: 1px solid var(--border); background: var(--surface); display: grid; gap: 10px; min-width: 0; transition: border-color .16s var(--ease); }
.host-card:hover { border-color: var(--el-color-primary-light-5); }
.host-title { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; min-width: 0; flex: 1 1 240px; }
.roots-block { border-top: 1px solid var(--border); padding-top: 10px; display: grid; gap: 8px; }
.roots-head { font-size: 12px; font-weight: 600; color: var(--muted); text-transform: uppercase; letter-spacing: .04em; }
.root-row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px 10px; padding: 6px 10px; border-radius: 8px; background: var(--subtle); }
.root-row > div { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 8px; min-width: 0; flex: 1 1 200px; }
.root-key { margin-left: 0; font-size: 12px; color: var(--muted); }
.folder-picker-row { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
.picked-path { font-size: 12px; color: var(--text); background: var(--subtle); padding: 4px 8px; border-radius: 6px; word-break: break-all; }
@media (width <= 960px) {
  .pair-form { grid-template-columns: minmax(0, 1fr); }
}
</style>
