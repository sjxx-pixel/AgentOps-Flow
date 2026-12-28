<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import {
  BookOpen, Camera, CheckCircle2, Eye, Plus, RefreshCw, ShieldAlert, Sparkles, Trash2,
} from 'lucide-vue-next'
import { useRouter } from 'vue-router'
import { useApi } from '../api'
import { useAction } from '../async'
import type {
  AuthorityConflictReport,
  AuthorizedRoot,
  Credential,
  DevelopmentHost,
  KnowledgeAuthorityTier,
  KnowledgeConnectionTestResult,
  KnowledgeConnectorKind,
  KnowledgeSensitivityLevel,
  KnowledgeSnapshot,
  KnowledgeSnapshotDetail,
  KnowledgeSource,
  Project,
} from '../contracts'
import { t, time } from '../i18n'
import { useProjectContext } from '../projectContext'
import Failure from '../components/Failure.vue'

const api = useApi()
const router = useRouter()
const projectContext = useProjectContext()
const loading = useAction(), saving = useAction(), testing = useAction(), capturing = useAction(), checking = useAction()

const sources = ref<KnowledgeSource[]>([])
const snapshots = ref<KnowledgeSnapshot[]>([])
const credentials = ref<Credential[]>([])
const hosts = ref<DevelopmentHost[]>([])
const roots = ref<AuthorizedRoot[]>([])
const projectFilter = ref('')
const testResult = ref<KnowledgeConnectionTestResult | null>(null)
const detailSnapshot = ref<KnowledgeSnapshotDetail | null>(null)
const detailOpen = ref(false)
const createOpen = ref(false)
const captureOpen = ref(false)
const captureTarget = ref<KnowledgeSource | null>(null)
const conflictRefId = ref('')
const conflictCmpId = ref('')
const conflictReport = ref<AuthorityConflictReport | null>(null)

const activeProjects = computed<Project[]>(() => projectContext.activeProjects)
const activeHosts = computed<DevelopmentHost[]>(() => hosts.value.filter(h => h.status !== 'REVOKED'))
const activeRoots = computed<AuthorizedRoot[]>(() => roots.value.filter(r => !r.revoked_at))
const filteredSnapshots = computed(() =>
  projectFilter.value
    ? snapshots.value.filter(s => !s.project_id || s.project_id === projectFilter.value)
    : snapshots.value,
)
const referenceSnapshots = computed(() =>
  snapshots.value.filter(s => s.authority_tier === 'T1' || s.authority_tier === 'T2'),
)

const form = reactive({
  name: '',
  project_id: '',
  connector_kind: 'LOCAL_FILE' as KnowledgeConnectorKind,
  authority_tier: 'T1' as KnowledgeAuthorityTier,
  sensitivity_level: 'INTERNAL' as KnowledgeSensitivityLevel,
  allow_external_llm: false,
  credential_id: '',
  // LOCAL_FILE
  file_boundary_kind: 'CONTROL_PLANE_ROOT' as 'CONTROL_PLANE_ROOT' | 'HOST_COMPANION_ROOT',
  root_name: '',
  host_id: '',
  authorized_root_id: '',
  relative_path: '.',
  // HTTP_API
  base_url: '',
  allow_local_or_private_network: false,
  default_path: '/items',
  auth_scheme: 'none' as 'none' | 'bearer' | 'header',
  auth_header_name: 'Authorization',
  // MYSQL_VIEW
  mysql_host: '127.0.0.1',
  mysql_port: 3306,
  mysql_database: '',
  mysql_view: '',
  mysql_id_col: 'id',
  mysql_content_cols: 'content',
  // MILVUS_REST
  milvus_collection: '',
  milvus_id_field: 'id',
  milvus_content_field: 'text',
  // Budget
  max_items: 50,
})

const captureForm = reactive({
  project_id: '',
  query: '',
  limit: 20,
})

const eligibleCredentials = computed(() => {
  const map: Record<KnowledgeConnectorKind, string> = {
    LOCAL_FILE: '',
    HTTP_API: 'knowledge_http',
    MYSQL_VIEW: 'knowledge_mysql',
    MILVUS_REST: 'knowledge_milvus',
  }
  const wanted = map[form.connector_kind]
  if (!wanted) return []
  return credentials.value.filter(c => c.kind.toLowerCase() === wanted)
})

async function loadAll() {
  await loading.run(async () => {
    await projectContext.loadProjects(api)
    const params = projectFilter.value
      ? `?project_id=${encodeURIComponent(projectFilter.value)}&include_shared=true`
      : ''
    const [srcs, snaps, creds, hostRows] = await Promise.all([
      api.json<KnowledgeSource[]>(`/knowledge/sources${params}`),
      api.json<KnowledgeSnapshot[]>(`/knowledge/snapshots${params}`),
      api.all<Credential>('/credentials').catch(() => []),
      api.json<DevelopmentHost[]>('/local-workspace/hosts').catch(() => []),
    ])
    sources.value = srcs
    snapshots.value = snaps
    credentials.value = creds
    hosts.value = Array.isArray(hostRows) ? hostRows : []
  })
}

async function onHostChange(hostId: string) {
  form.authorized_root_id = ''
  if (!hostId) {
    roots.value = []
    return
  }
  roots.value = await api
    .json<AuthorizedRoot[]>(`/local-workspace/hosts/${encodeURIComponent(hostId)}/roots`)
    .catch(() => [])
}

function onSensitivityChange() {
  if (form.sensitivity_level === 'RESTRICTED') {
    form.allow_external_llm = false
  }
}

function openCreateDialog() {
  saving.error.value = undefined
  createOpen.value = true
}

function onConnectorKindChange() {
  form.credential_id = ''
  form.auth_scheme = 'none'
  form.auth_header_name = 'Authorization'
  form.base_url = ''
}

function onCredentialChange(credId: string) {
  if (form.connector_kind === 'HTTP_API') {
    if (credId && form.auth_scheme === 'none') form.auth_scheme = 'bearer'
    if (!credId) form.auth_scheme = 'none'
  }
}

function buildConfigPayload(): Record<string, unknown> {
  if (form.connector_kind === 'LOCAL_FILE') {
    if (form.file_boundary_kind === 'HOST_COMPANION_ROOT') {
      return {
        file_boundary_kind: 'HOST_COMPANION_ROOT',
        host_id: form.host_id,
        authorized_root_id: form.authorized_root_id,
        relative_path: form.relative_path || '.',
      }
    }
    return {
      file_boundary_kind: 'CONTROL_PLANE_ROOT',
      ...(form.root_name.trim() ? { root_name: form.root_name.trim() } : {}),
      relative_path: form.relative_path || '.',
    }
  }
  if (form.connector_kind === 'HTTP_API') {
    return {
      base_url: form.base_url.trim(),
      allow_local_or_private_network: form.allow_local_or_private_network,
      allowed_paths: [form.default_path.trim()],
      default_path: form.default_path.trim(),
      auth_scheme: form.auth_scheme,
      auth_header_name: form.auth_header_name.trim() || 'Authorization',
    }
  }
  if (form.connector_kind === 'MYSQL_VIEW') {
    return {
      host: form.mysql_host.trim(),
      port: form.mysql_port,
      database: form.mysql_database.trim(),
      view_name: form.mysql_view.trim(),
      id_column: form.mysql_id_col.trim(),
      content_columns: form.mysql_content_cols.split(',').map(s => s.trim()).filter(Boolean),
      allow_local_or_private_network: form.allow_local_or_private_network,
    }
  }
  return {
    base_url: form.base_url.trim(),
    allow_local_or_private_network: form.allow_local_or_private_network,
    collection_name: form.milvus_collection.trim(),
    id_field: form.milvus_id_field.trim(),
    content_field: form.milvus_content_field.trim(),
  }
}

async function createSource() {
  await saving.run(async () => {
    await api.json<KnowledgeSource>('/knowledge/sources', {
      method: 'POST',
      body: {
        project_id: form.project_id || null,
        name: form.name.trim(),
        connector_kind: form.connector_kind,
        authority_tier: form.authority_tier,
        sensitivity_level: form.sensitivity_level,
        allow_external_llm: form.allow_external_llm,
        credential_id: form.connector_kind === 'LOCAL_FILE' ? null : (form.credential_id || null),
        config_json: buildConfigPayload(),
        read_budget: { max_items: form.max_items },
      },
    })
    createOpen.value = false
    form.name = ''
    await loadAll()
  })
}

async function runTest(src: KnowledgeSource) {
  testResult.value = null
  await testing.run(async () => {
    testResult.value = await api.json<KnowledgeConnectionTestResult>(
      `/knowledge/sources/${encodeURIComponent(src.id)}/test-connection`,
      { method: 'POST' },
    )
  })
}

function openCapture(src: KnowledgeSource) {
  capturing.error.value = undefined
  captureTarget.value = src
  captureForm.project_id = src.project_id ?? ''
  captureForm.query = ''
  captureForm.limit = Math.min(src.read_budget_json?.max_items ?? 50, 20)
  captureOpen.value = true
}

async function submitCapture() {
  if (!captureTarget.value) return
  await capturing.run(async () => {
    const detail = await api.json<KnowledgeSnapshotDetail>(
      `/knowledge/sources/${encodeURIComponent(captureTarget.value!.id)}/snapshots`,
      {
        method: 'POST',
        body: {
          project_id: captureForm.project_id || null,
          query: captureForm.query.trim() || null,
          limit: captureForm.limit,
        },
      },
    )
    captureOpen.value = false
    detailSnapshot.value = detail
    detailOpen.value = true
    await loadAll()
  })
}

async function inspectSnapshot(snap: KnowledgeSnapshot) {
  await loading.run(async () => {
    detailSnapshot.value = await api.json<KnowledgeSnapshotDetail>(
      `/knowledge/snapshots/${encodeURIComponent(snap.id)}`,
    )
    detailOpen.value = true
  })
}

function generateFromSnapshot(snap: KnowledgeSnapshot) {
  const query: Record<string, string> = { snapshot_id: snap.id }
  if (snap.project_id) query.project_id = snap.project_id
  else if (projectFilter.value) query.project_id = projectFilter.value
  detailOpen.value = false
  void router.push({ path: '/datasets', query })
}

async function removeSource(src: KnowledgeSource) {
  await saving.run(async () => {
    await api.json(`/knowledge/sources/${encodeURIComponent(src.id)}`, { method: 'DELETE' })
    await loadAll()
  })
}

async function runConflictCheck() {
  if (!conflictRefId.value || !conflictCmpId.value) return
  await checking.run(async () => {
    conflictReport.value = await api.json<AuthorityConflictReport>(
      '/knowledge/authority-conflicts/check',
      {
        method: 'POST',
        body: {
          reference_snapshot_id: conflictRefId.value,
          comparison_snapshot_id: conflictCmpId.value,
        },
      },
    )
  })
}

onMounted(() => void loadAll())
</script>

<template>
  <section class="page" data-testid="knowledge-page">
    <div class="page-head">
      <div>
        <h1><BookOpen :size="20" /> {{ t('Knowledge') }}</h1>
        <p class="meta">{{ t('Read-only external knowledge sources, immutable snapshots, and T1–T5 authority verification.') }}</p>
      </div>
      <div class="toolbar">
        <el-select v-model="projectFilter" clearable size="small" :placeholder="t('All Projects')" style="width: 200px" @change="loadAll">
          <el-option v-for="p in activeProjects" :key="p.id" :label="p.name" :value="p.id" />
        </el-select>
        <el-button :loading="loading.busy.value" @click="loadAll"><RefreshCw :size="15" />{{ t('Refresh') }}</el-button>
        <el-button type="primary" data-testid="add-knowledge-source-btn" @click="openCreateDialog">
          <Plus :size="16" />{{ t('Add Knowledge Source') }}
        </el-button>
      </div>
    </div>

    <Failure :error="loading.error.value || (createOpen ? undefined : saving.error.value) || testing.error.value || (captureOpen ? undefined : capturing.error.value) || checking.error.value" />

    <el-alert
      v-if="testResult"
      :type="testResult.ok ? 'success' : 'error'"
      show-icon
      closable
      :title="`${t('Test Connection')}: ${testResult.detail || (testResult.ok ? 'OK' : 'Failed')} (${testResult.version_strength})`"
      @close="testResult = null"
    />

    <section class="panel">
      <div class="section-head">
        <h2>{{ t('Knowledge Sources') }} ({{ sources.length }})</h2>
      </div>
      <div v-if="!sources.length" class="empty-msg meta">{{ t('No knowledge sources configured yet.') }}</div>
      <div v-else class="k-list">
        <article v-for="src in sources" :key="src.id" class="k-row" :data-testid="'knowledge-source-' + src.name">
          <div class="k-info">
            <div class="k-title">
              <strong>{{ src.name }}</strong>
              <el-tag size="small">{{ t(src.connector_kind) }}</el-tag>
              <el-tag size="small" :type="src.authority_tier === 'T1' || src.authority_tier === 'T2' ? 'success' : src.authority_tier === 'T5' ? 'danger' : 'warning'">
                {{ src.authority_tier }}
              </el-tag>
              <el-tag size="small" type="info">{{ t(src.ownership_scope) }}</el-tag>
              <el-tag v-if="!src.allow_external_llm" size="small" type="warning">{{ t('EXTERNAL_LLM_DISALLOWED') }}</el-tag>
            </div>
            <div class="meta k-sub">
              <span v-if="src.config_json.file_boundary_kind">{{ t(String(src.config_json.file_boundary_kind)) }}</span>
              <span v-if="src.config_json.base_url">{{ src.config_json.base_url }}</span>
              <span v-if="src.config_json.view_name">{{ src.config_json.database }}.{{ src.config_json.view_name }}</span>
              <span v-if="src.config_json.collection_name">{{ src.config_json.collection_name }}</span>
            </div>
          </div>
          <div class="toolbar">
            <el-button size="small" :loading="testing.busy.value" @click="runTest(src)">
              <CheckCircle2 :size="13" />{{ t('Test Connection') }}
            </el-button>
            <el-button size="small" type="primary" plain @click="openCapture(src)">
              <Camera :size="13" />{{ t('Capture Snapshot') }}
            </el-button>
            <el-button size="small" text type="danger" :title="t('Delete')" @click="removeSource(src)">
              <Trash2 :size="14" />
            </el-button>
          </div>
        </article>
      </div>
    </section>

    <section class="panel">
      <div class="section-head">
        <h2>{{ t('Knowledge Snapshots') }} ({{ filteredSnapshots.length }})</h2>
      </div>
      <div v-if="!filteredSnapshots.length" class="empty-msg meta">{{ t('No snapshots captured yet.') }}</div>
      <div v-else class="k-list">
        <article v-for="snap in filteredSnapshots" :key="snap.id" class="k-row">
          <div class="k-info">
            <div class="k-title">
              <code>{{ snap.content_sha256.slice(0, 12) }}</code>
              <el-tag size="small">{{ snap.authority_tier }}</el-tag>
              <el-tag size="small" type="info">{{ t(snap.coverage_status) }} ({{ snap.captured_item_count }})</el-tag>
              <el-tag size="small" type="info">{{ snap.version_strength }}</el-tag>
              <el-tag v-for="b in snap.limitation_badges_json" :key="b" size="small" type="warning">{{ t(b) }}</el-tag>
            </div>
            <div class="meta k-sub">
              <span>{{ t(snap.ownership_scope) }}</span>
              <span>· {{ snap.captured_bytes }} B</span>
              <span>· {{ time(snap.created_at) }}</span>
            </div>
          </div>
          <div class="toolbar">
            <el-button
              v-if="snap.authority_tier === 'T1' || snap.authority_tier === 'T2'"
              size="small"
              type="primary"
              plain
              data-testid="generate-from-snapshot-btn"
              @click="generateFromSnapshot(snap)"
            >
              <Sparkles :size="13" />{{ t('Generate Test Cases') }}
            </el-button>
            <el-button size="small" @click="inspectSnapshot(snap)"><Eye :size="13" />{{ t('View') }}</el-button>
          </div>
        </article>
      </div>
    </section>

    <section v-if="snapshots.length >= 2" class="panel">
      <div class="section-head">
        <h2><ShieldAlert :size="16" /> {{ t('Authority Conflict Check') }}</h2>
      </div>
      <div class="toolbar">
        <el-select v-model="conflictRefId" class="conflict-select" size="small" :placeholder="t('Reference (T1/T2)')">
          <el-option v-for="s in referenceSnapshots" :key="s.id" :value="s.id" :label="`${s.authority_tier} · ${s.content_sha256.slice(0, 10)}`" />
        </el-select>
        <el-select v-model="conflictCmpId" class="conflict-select" size="small" :placeholder="t('Comparison (T2/T3/T4/T5)')">
          <el-option v-for="s in snapshots" :key="s.id" :value="s.id" :label="`${s.authority_tier} · ${s.content_sha256.slice(0, 10)}`" />
        </el-select>
        <el-button size="small" type="primary" :loading="checking.busy.value" :disabled="!conflictRefId || !conflictCmpId" @click="runConflictCheck">
          {{ t('Run Conflict Check') }}
        </el-button>
      </div>
      <div v-if="conflictReport" class="conflict-result" data-testid="authority-conflict-result">
        <el-alert
          :type="conflictReport.has_blocking_conflict ? 'warning' : 'success'"
          :closable="false"
          show-icon
          :title="`${conflictReport.reference_authority_tier} vs ${conflictReport.comparison_authority_tier} · ${conflictReport.authoritative_winner}`"
        />
        <div v-for="(f, idx) in conflictReport.findings" :key="idx" class="finding-row meta">
          <el-tag size="small" :type="f.severity === 'BLOCKING' ? 'danger' : 'warning'">{{ f.code }}</el-tag>
          <span>{{ f.message }}</span>
        </div>
      </div>
    </section>

    <el-dialog v-model="createOpen" :title="t('Add Knowledge Source')" width="620px" @close="saving.error.value = undefined">
      <Failure :error="saving.error.value" />
      <div class="form-stack">
        <label>{{ t('Name') }}<el-input v-model="form.name" /></label>
        <div class="two-col">
          <label>{{ t('Ownership Scope') }}
            <el-select v-model="form.project_id" clearable :placeholder="t('WORKSPACE_SHARED')">
              <el-option v-for="p in activeProjects" :key="p.id" :value="p.id" :label="p.name" />
            </el-select>
          </label>
          <label>{{ t('Connector') }}
            <el-select v-model="form.connector_kind" @change="onConnectorKindChange">
              <el-option value="LOCAL_FILE" :label="t('LOCAL_FILE')" />
              <el-option value="HTTP_API" :label="t('HTTP_API')" />
              <el-option value="MYSQL_VIEW" :label="t('MYSQL_VIEW')" />
              <el-option value="MILVUS_REST" :label="t('MILVUS_REST')" />
            </el-select>
          </label>
        </div>
        <div class="two-col">
          <label>{{ t('Authority Tier') }}
            <el-select v-model="form.authority_tier">
              <el-option v-for="tier in ['T1', 'T2', 'T3', 'T4', 'T5']" :key="tier" :value="tier" :label="tier" />
            </el-select>
          </label>
          <label>{{ t('Sensitivity') }}
            <el-select v-model="form.sensitivity_level" data-testid="knowledge-sensitivity-select" @change="onSensitivityChange">
              <el-option value="PUBLIC" :label="t('PUBLIC')" />
              <el-option value="INTERNAL" :label="t('INTERNAL')" />
              <el-option value="RESTRICTED" :label="t('RESTRICTED')" />
            </el-select>
          </label>
        </div>

        <template v-if="form.connector_kind === 'LOCAL_FILE'">
          <label>{{ t('Boundary') }}
            <el-select v-model="form.file_boundary_kind">
              <el-option value="CONTROL_PLANE_ROOT" :label="t('CONTROL_PLANE_ROOT')" />
              <el-option value="HOST_COMPANION_ROOT" :label="t('HOST_COMPANION_ROOT')" />
            </el-select>
          </label>
          <label v-if="form.file_boundary_kind === 'CONTROL_PLANE_ROOT'">{{ t('Root Name') }}<el-input v-model="form.root_name" placeholder="knowledge-roots" /></label>
          <div v-else class="two-col">
            <label>{{ t('Host') }}
              <el-select v-model="form.host_id" data-testid="knowledge-host-select" @change="onHostChange">
                <el-option v-for="h in activeHosts" :key="h.id" :value="h.id" :label="`${h.name} (${t(h.status)})`" />
              </el-select>
            </label>
            <label>{{ t('Authorized Root') }}
              <el-select v-model="form.authorized_root_id" data-testid="knowledge-root-select">
                <el-option v-for="r in activeRoots" :key="r.id" :value="r.id" :label="r.display_label" />
              </el-select>
            </label>
          </div>
          <label>{{ t('Relative Path') }}<el-input v-model="form.relative_path" /></label>
        </template>

        <template v-else-if="form.connector_kind === 'HTTP_API'">
          <label>{{ t('Base URL') }}<el-input v-model="form.base_url" placeholder="http://127.0.0.1:8080" /></label>
          <label>{{ t('Default Path') }}<el-input v-model="form.default_path" placeholder="/items" /></label>
          <div class="two-col">
            <label>{{ t('Auth Scheme') }}
              <el-select v-model="form.auth_scheme">
                <el-option value="none" :label="t('None')" />
                <el-option value="bearer" :label="t('Bearer Token')" />
                <el-option value="header" :label="t('Custom Header')" />
              </el-select>
            </label>
            <label v-if="form.auth_scheme !== 'none'">{{ t('Auth Header') }}
              <el-input v-model="form.auth_header_name" placeholder="Authorization" />
            </label>
          </div>
          <el-checkbox v-model="form.allow_local_or_private_network">{{ t('Allow Local / Private Network') }}</el-checkbox>
        </template>

        <template v-else-if="form.connector_kind === 'MYSQL_VIEW'">
          <div class="two-col">
            <label>{{ t('Host') }}<el-input v-model="form.mysql_host" /></label>
            <label>{{ t('Port') }}<el-input-number v-model="form.mysql_port" :min="1" :max="65535" /></label>
          </div>
          <div class="two-col">
            <label>{{ t('Database') }}<el-input v-model="form.mysql_database" /></label>
            <label>{{ t('View Name') }}<el-input v-model="form.mysql_view" /></label>
          </div>
          <div class="two-col">
            <label>{{ t('ID Column') }}<el-input v-model="form.mysql_id_col" /></label>
            <label>{{ t('Content Columns (comma)') }}<el-input v-model="form.mysql_content_cols" /></label>
          </div>
          <el-checkbox v-model="form.allow_local_or_private_network">{{ t('Allow Local / Private Network') }}</el-checkbox>
        </template>

        <template v-else>
          <label>{{ t('Milvus REST Base URL') }}<el-input v-model="form.base_url" placeholder="http://127.0.0.1:19530" /></label>
          <div class="two-col">
            <label>{{ t('Collection') }}<el-input v-model="form.milvus_collection" /></label>
            <label>{{ t('Content Field') }}<el-input v-model="form.milvus_content_field" /></label>
          </div>
          <el-checkbox v-model="form.allow_local_or_private_network">{{ t('Allow Local / Private Network') }}</el-checkbox>
        </template>

        <label v-if="form.connector_kind !== 'LOCAL_FILE'">{{ t('Credential') }}
          <el-select v-model="form.credential_id" clearable @change="onCredentialChange">
            <el-option v-for="c in eligibleCredentials" :key="c.id" :value="c.id" :label="`${c.name} (${c.kind})`" />
          </el-select>
        </label>
        <el-checkbox
          v-model="form.allow_external_llm"
          :disabled="form.sensitivity_level === 'RESTRICTED'"
          data-testid="knowledge-allow-external-llm"
        >{{ t('Allow External LLM') }}</el-checkbox>
      </div>
      <template #footer>
        <el-button @click="createOpen = false">{{ t('Cancel') }}</el-button>
        <el-button type="primary" :loading="saving.busy.value" :disabled="!form.name.trim()" @click="createSource">{{ t('Save') }}</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="captureOpen" :title="t('Capture Snapshot')" width="480px" @close="capturing.error.value = undefined">
      <Failure :error="capturing.error.value" />
      <div class="form-stack">
        <label>{{ t('Query (Optional)') }}<el-input v-model="captureForm.query" /></label>
        <label>{{ t('Max Items') }}<el-input-number v-model="captureForm.limit" :min="1" :max="200" /></label>
      </div>
      <template #footer>
        <el-button @click="captureOpen = false">{{ t('Cancel') }}</el-button>
        <el-button type="primary" :loading="capturing.busy.value" @click="submitCapture">{{ t('Capture Snapshot') }}</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="detailOpen" :title="t('Knowledge Snapshots')" width="760px">
      <div v-if="detailSnapshot" class="form-stack">
        <div class="k-title">
          <code>{{ detailSnapshot.content_sha256 }}</code>
          <el-tag size="small">{{ detailSnapshot.authority_tier }}</el-tag>
          <el-tag size="small" type="info">{{ t(detailSnapshot.coverage_status) }}</el-tag>
          <el-tag v-for="b in detailSnapshot.limitation_badges_json" :key="b" size="small" type="warning">{{ t(b) }}</el-tag>
        </div>
        <div v-for="it in detailSnapshot.items" :key="it.id" class="snap-item">
          <div class="k-title">
            <strong>{{ it.title || it.external_id }}</strong>
            <code class="meta">{{ it.locator }}</code>
          </div>
          <pre class="item-body">{{ it.content_text }}</pre>
        </div>
      </div>
      <template v-if="detailSnapshot && (detailSnapshot.authority_tier === 'T1' || detailSnapshot.authority_tier === 'T2')" #footer>
        <el-button type="primary" @click="generateFromSnapshot(detailSnapshot)">
          <Sparkles :size="14" />{{ t('Generate Test Cases') }}
        </el-button>
      </template>
    </el-dialog>
  </section>
</template>

<style scoped>
.k-list { display: grid; gap: 10px; }
.k-row { display: flex; justify-content: space-between; align-items: center; gap: 12px; padding: 12px; border: 1px solid var(--border); border-radius: 10px; background: var(--surface); flex-wrap: wrap; }
.k-info { display: grid; gap: 4px; min-width: 0; flex: 1 1 280px; }
.k-title { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.k-sub { display: flex; flex-wrap: wrap; gap: 4px 8px; font-size: 12.5px; overflow-wrap: break-word; }
.conflict-select { width: min(260px, 100%); }
.empty-msg { padding: 18px 0; text-align: center; }
.two-col { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
@media (width <= 640px) {
  .two-col { grid-template-columns: minmax(0, 1fr); }
}
.conflict-result { display: grid; gap: 8px; margin-top: 12px; }
.finding-row { display: flex; align-items: center; gap: 8px; }
.snap-item { display: grid; gap: 6px; padding: 10px; border: 1px solid var(--border); border-radius: 8px; background: var(--subtle); }
.item-body { margin: 0; white-space: pre-wrap; max-height: 180px; overflow-y: auto; font-size: 12px; }
</style>
