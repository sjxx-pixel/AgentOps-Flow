<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { ElTable, ElTableColumn } from 'element-plus'
import { Check, Copy, KeyRound, Plus, RefreshCw, ShieldOff } from 'lucide-vue-next'
import { useApi } from '../api'
import { useAction } from '../async'
import type { AgentApiToken, AgentApiTokenIssued } from '../contracts'
import { desktopInstallMcpConfig, isDesktopRuntime } from '../desktop'
import { t, time } from '../i18n'
import Failure from './Failure.vue'
import Status from './Status.vue'

const TokenColumn = ElTableColumn<AgentApiToken>

const api = useApi()
const loading = useAction(), issuing = useAction(), revoking = useAction(), installing = useAction()
const tokens = ref<AgentApiToken[]>([])
const loaded = ref(false)
const dialog = ref(false)
const form = reactive<{ name: string; role: 'viewer' | 'operator'; expires_in_days: number }>({
  name: '',
  role: 'operator',
  expires_in_days: 90,
})
const issued = ref<AgentApiTokenIssued>()
const copied = ref('')
const inDesktop = isDesktopRuntime()
const installedMsg = ref('')
const installingClient = ref('')

const mcpUrl = computed(() => {
  if (inDesktop) return ''
  if (typeof window !== 'undefined' && window.location.origin.startsWith('http://')) {
    if (window.location.hostname.endsWith('tauri.localhost')) return 'http://127.0.0.1:18000/mcp'
    if (window.location.port === '15173') return 'http://127.0.0.1:18000/mcp'
    return `${window.location.origin}/mcp`
  }
  return 'http://127.0.0.1:18000/mcp'
})

const claudeCodeCommand = computed(() => {
  const tok = issued.value?.token ?? '<YOUR_AOF_TOKEN>'
  return `claude mcp add --transport http agentopsflow ${mcpUrl.value} --header "Authorization: Bearer ${tok}"`
})

const httpJsonSnippet = computed(() => {
  const tok = issued.value?.token ?? '<YOUR_AOF_TOKEN>'
  return JSON.stringify(
    {
      mcpServers: {
        agentopsflow: {
          type: 'http',
          url: mcpUrl.value,
          headers: { Authorization: `Bearer ${tok}` },
        },
      },
    },
    null,
    2,
  )
})

const stdioJsonSnippet = computed(() => {
  const tok = issued.value?.token ?? '<YOUR_AOF_TOKEN>'
  const command = inDesktop ? 'aof-sidecar.exe' : 'python'
  const args = inDesktop
    ? ['mcp', '--pipe', 'auto']
    : ['-m', 'app.mcp', '--url', mcpUrl.value]
  return JSON.stringify(
    {
      mcpServers: {
        agentopsflow: {
          command,
          args,
          env: {
            AOF_MCP_TOKEN: tok,
            ...(inDesktop ? { PYTHONUTF8: '1', PYTHONIOENCODING: 'utf-8' } : {}),
          },
        },
      },
    },
    null,
    2,
  )
})

async function installForClient(client: 'antigravity' | 'cursor' | 'claude') {
  if (!issued.value?.token) return
  installingClient.value = client
  installedMsg.value = ''
  try {
    await installing.run(async () => {
      const res = await desktopInstallMcpConfig(client, issued.value!.token)
      if (res) {
        installedMsg.value = `${res.client}: ${res.config_path}`
      }
    })
  } finally {
    installingClient.value = ''
  }
}

async function copyText(key: string, text: string) {
  try {
    await navigator.clipboard?.writeText(text)
    copied.value = key
    window.setTimeout(() => {
      if (copied.value === key) copied.value = ''
    }, 1800)
  } catch { /* ignore clipboard errors in restricted environments */ }
}

function load() {
  return loading.run(async () => {
    tokens.value = await api.json<AgentApiToken[]>('/agent-tokens')
    loaded.value = true
  })
}

onMounted(() => void load())

function closeIssued() {
  issued.value = undefined
  installedMsg.value = ''
  installing.error.value = undefined
}

function openCreate() {
  form.name = ''
  form.role = 'operator'
  form.expires_in_days = 90
  installedMsg.value = ''
  installing.error.value = undefined
  dialog.value = true
}

function createToken() {
  return issuing.run(async () => {
    if (!form.name.trim()) return
    installedMsg.value = ''
    installing.error.value = undefined
    issued.value = await api.json<AgentApiTokenIssued>('/agent-tokens', {
      method: 'POST',
      body: {
        name: form.name.trim(),
        role: form.role,
        expires_in_days: form.expires_in_days,
      },
    })
    dialog.value = false
    await load()
  })
}

function revoke(item: AgentApiToken) {
  return revoking.run(async () => {
    await api.json<AgentApiToken>(`/agent-tokens/${encodeURIComponent(item.id)}/revoke`, {
      method: 'POST',
    })
    await load()
  })
}

function tokenStatus(item: AgentApiToken): string {
  if (item.revoked_at) return 'REVOKED'
  if (item.expires_at && Date.parse(item.expires_at) <= Date.now()) return 'EXPIRED'
  return 'ACTIVE'
}
</script>

<template>
  <section class="panel" v-loading="loading.busy.value && !loaded">
    <div class="section-head">
      <div>
        <h2>{{ t('Agent MCP Server & Tokens') }}</h2>
        <p class="meta">
          {{ t('Connect Claude Code, Cursor, or Antigravity via Anthropic MCP (Streamable HTTP /mcp or stdio bridge). Scoped tokens are restricted to viewer/operator and cannot read secrets, waive gates, self-approve, or deploy releases.') }}
        </p>
      </div>
      <div class="toolbar">
        <el-button size="small" :loading="loading.busy.value" @click="load">
          <RefreshCw v-if="!loading.busy.value" :size="14" />{{ t('Refresh') }}
        </el-button>
        <el-button type="primary" size="small" @click="openCreate">
          <Plus :size="14" />{{ t('New Agent Token') }}
        </el-button>
      </div>
    </div>

    <Failure :error="loading.error.value || issuing.error.value || revoking.error.value" />

    <el-alert v-if="issued" type="success" :closable="true" class="section-gap" @close="closeIssued">
      <template #title>
        <KeyRound :size="14" style="vertical-align: -2px; margin-right: 6px" />
        {{ t('Agent token created — copy now, it will not be shown again') }}
      </template>
      <div class="token-reveal">
        <div class="snippet-row">
          <code data-testid="issued-agent-token">{{ issued.token }}</code>
          <el-button size="small" @click="copyText('token', issued.token)">
            <Check v-if="copied === 'token'" :size="14" /><Copy v-else :size="14" />{{ t('Copy') }}
          </el-button>
        </div>
        <div v-if="inDesktop" class="snippet-block" data-testid="desktop-mcp-oneclick">
          <div class="snippet-head">
            <strong>{{ t('One-Click Zero-Port MCP Setup (Desktop)') }}</strong>
          </div>
          <div class="snippet-row">
            <el-button size="small" type="primary" plain :loading="installingClient === 'antigravity'" @click="installForClient('antigravity')">
              {{ t('Install into Antigravity') }}
            </el-button>
            <el-button size="small" plain :loading="installingClient === 'cursor'" @click="installForClient('cursor')">
              {{ t('Install into Cursor') }}
            </el-button>
            <el-button size="small" plain :loading="installingClient === 'claude'" @click="installForClient('claude')">
              {{ t('Install into Claude Desktop') }}
            </el-button>
          </div>
          <p v-if="installedMsg" class="meta" data-testid="desktop-mcp-installed">{{ t('Written') }} · <code>{{ installedMsg }}</code></p>
          <Failure :error="installing.error.value" />
        </div>
        <div v-if="!inDesktop" class="snippet-block" data-testid="mcp-http-claude-block">
          <div class="snippet-head">
            <strong>{{ t('Claude Code (Streamable HTTP)') }}</strong>
            <el-button size="small" text @click="copyText('claude', claudeCodeCommand)">
              <Check v-if="copied === 'claude'" :size="14" /><Copy v-else :size="14" />{{ t('Copy') }}
            </el-button>
          </div>
          <pre><code>{{ claudeCodeCommand }}</code></pre>
        </div>
        <div class="snippet-grid" :class="{ 'single-col': inDesktop }">
          <div v-if="!inDesktop" class="snippet-block" data-testid="mcp-http-json-block">
            <div class="snippet-head">
              <strong>{{ t('MCP JSON (Streamable HTTP)') }}</strong>
              <el-button size="small" text @click="copyText('http', httpJsonSnippet)">
                <Check v-if="copied === 'http'" :size="14" /><Copy v-else :size="14" />{{ t('Copy') }}
              </el-button>
            </div>
            <pre><code>{{ httpJsonSnippet }}</code></pre>
          </div>
          <div class="snippet-block">
            <div class="snippet-head">
              <strong>{{ t('MCP JSON (stdio Bridge)') }}</strong>
              <el-button size="small" text @click="copyText('stdio', stdioJsonSnippet)">
                <Check v-if="copied === 'stdio'" :size="14" /><Copy v-else :size="14" />{{ t('Copy') }}
              </el-button>
            </div>
            <pre><code>{{ stdioJsonSnippet }}</code></pre>
          </div>
        </div>
      </div>
    </el-alert>

    <div class="endpoint-strip section-gap">
      <span v-if="inDesktop">{{ t('Zero-Port Desktop IPC') }}: <code>aof-sidecar.exe mcp --pipe auto</code></span>
      <template v-else>
        <span>{{ t('Streamable HTTP Endpoint') }}: <code>{{ mcpUrl }}</code></span>
        <span>{{ t('stdio Bridge') }}: <code>python -m app.mcp --url {{ mcpUrl }}</code></span>
      </template>
    </div>

    <el-table class="section-gap" :data="tokens" :empty-text="t('No Agent API Tokens yet')" size="small">
      <TokenColumn :label="t('Name')" prop="name" min-width="140" />
      <TokenColumn :label="t('Prefix')" min-width="140">
        <template #default="{ row }"><code>{{ row.token_prefix }}...</code></template>
      </TokenColumn>
      <TokenColumn :label="t('Role')" min-width="105">
        <template #default="{ row }">{{ t(row.role) }}</template>
      </TokenColumn>
      <TokenColumn :label="t('Status')" min-width="115">
        <template #default="{ row }"><Status :value="tokenStatus(row)" /></template>
      </TokenColumn>
      <TokenColumn :label="t('Last Used')" min-width="145">
        <template #default="{ row }">{{ time(row.last_used_at) }}</template>
      </TokenColumn>
      <TokenColumn :label="t('Expires')" min-width="145">
        <template #default="{ row }">{{ time(row.expires_at) }}</template>
      </TokenColumn>
      <TokenColumn :label="t('Action')" width="110">
        <template #default="{ row }">
          <el-button
            v-if="!row.revoked_at"
            text
            type="danger"
            :disabled="revoking.busy.value"
            @click="revoke(row)"
          >
            <ShieldOff :size="14" />{{ t('Revoke') }}
          </el-button>
        </template>
      </TokenColumn>
    </el-table>

    <el-dialog v-model="dialog" :close-on-click-modal="false" :title="t('New Agent Token')" width="460">
      <Failure :error="issuing.error.value" />
      <form data-testid="agent-token-form" class="form-stack" @submit.prevent="createToken">
        <label>{{ t('Name') }}<el-input v-model="form.name" :placeholder="t('e.g. Claude Code Local')" required /></label>
        <label>{{ t('Role') }}
          <el-select v-model="form.role">
            <el-option value="operator" :label="t('operator (read + local services, trigger runs, diagnose, draft candidates)')" />
            <el-option value="viewer" :label="t('viewer (strictly read-only inspection)')" />
          </el-select>
        </label>
        <label>{{ t('Expires in (days)') }}
          <el-input-number v-model="form.expires_in_days" :min="1" :max="365" />
        </label>
        <div class="toolbar dialog-footer">
          <el-button :disabled="issuing.busy.value" @click="dialog = false">{{ t('Cancel') }}</el-button>
          <el-button type="primary" native-type="submit" :loading="issuing.busy.value">{{ t('Create Token') }}</el-button>
        </div>
      </form>
    </el-dialog>
  </section>
</template>

<style scoped>
.endpoint-strip {
  display: flex;
  flex-wrap: wrap;
  gap: 16px;
  font-size: 13px;
  color: var(--muted);
}
.token-reveal {
  display: grid;
  gap: 10px;
  margin-top: 8px;
}
.snippet-row {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.snippet-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}
.snippet-grid.single-col {
  grid-template-columns: minmax(0, 1fr);
}
@media (width <= 760px) {
  .snippet-grid { grid-template-columns: minmax(0, 1fr); }
}
.snippet-block {
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 8px 10px;
  background: var(--surface);
}
.snippet-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 6px;
  font-size: 12px;
}
pre {
  margin: 0;
  overflow-x: auto;
  font-size: 12px;
  white-space: pre-wrap;
  word-break: break-all;
}
</style>
