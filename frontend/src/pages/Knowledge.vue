<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, shallowRef } from 'vue'
import {
  BookOpen, Camera, CheckCircle2, Edit3, Eye, Plus, Power, RefreshCw, ShieldAlert, Sparkles, Trash2,
} from 'lucide-vue-next'
import { useRouter } from 'vue-router'
import { ApiError, useApi } from '../api'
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
const saving = useAction(), testing = useAction(), capturing = useAction(), checking = useAction()
const loadingBusy = ref(false)
const loadError = shallowRef<ApiError>()
let loadController: AbortController | null = null
let loadSeq = 0
const testingSourceId = ref('')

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
const editingSource = ref<KnowledgeSource | null>(null)
const deleteTarget = ref<KnowledgeSource | null>(null)
const togglingSourceId = ref('')
const captureOpen = ref(false)
const captureTarget = ref<KnowledgeSource | null>(null)
const conflictRefId = ref('')
const conflictCmpId = ref('')
const conflictReport = ref<AuthorityConflictReport | null>(null)

const activeProjects = computed<Project[]>(() => projectContext.activeProjects)
const activeHosts = computed<DevelopmentHost[]>(() => hosts.value.filter(h => h.status !== 'REVOKED'))
const onlineHosts = computed<DevelopmentHost[]>(() => activeHosts.value.filter(h => h.status === 'ONLINE'))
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
  loadController?.abort()
  const controller = new AbortController()
  loadController = controller
  const seq = ++loadSeq
  loadingBusy.value = true
  loadError.value = undefined
  try {
    await projectContext.loadProjects(api, { signal: controller.signal })
    const params = projectFilter.value
      ? `?project_id=${encodeURIComponent(projectFilter.value)}&include_shared=true`
      : ''
    const [srcs, snaps, creds, hostRows] = await Promise.all([
      api.json<KnowledgeSource[]>(`/knowledge/sources${params}`, { signal: controller.signal }),
      api.json<KnowledgeSnapshot[]>(`/knowledge/snapshots${params}`, { signal: controller.signal }),
      api.all<Credential>('/credentials', controller.signal).catch(() => []),
      api.json<DevelopmentHost[]>('/local-workspace/hosts', { signal: controller.signal }).catch(() => []),
    ])
    if (controller.signal.aborted || seq !== loadSeq) return
    sources.value = srcs
    snapshots.value = snaps
    credentials.value = creds
    hosts.value = Array.isArray(hostRows) ? hostRows : []
  } catch (cause) {
    if (controller.signal.aborted || seq !== loadSeq) return
    loadError.value = cause instanceof ApiError
      ? cause
      : new ApiError(0, 'CLIENT_ERROR', cause instanceof Error ? cause.message : typeof cause === 'string' ? cause : '')
  } finally {
    if (seq === loadSeq) loadingBusy.value = false
  }
}

async function onHostChange(hostId: string, keepRootId?: string) {
  form.authorized_root_id = keepRootId ?? ''
  if (!hostId) {
    roots.value = []
    return
  }
  roots.value = await api
    .json<AuthorizedRoot[]>(`/local-workspace/hosts/${encodeURIComponent(hostId)}/roots`)
    .catch(() => [])
  if (!keepRootId) {
    const firstActive = roots.value.find(r => !r.revoked_at)
    if (firstActive && roots.value.filter(r => !r.revoked_at).length === 1) {
      form.authorized_root_id = firstActive.id
    }
  }
}

function onSensitivityChange() {
  if (form.sensitivity_level === 'RESTRICTED') {
    form.allow_external_llm = false
  }
}

function resetFormDefaults() {
  form.name = ''
  form.project_id = projectFilter.value || ''
  form.connector_kind = 'LOCAL_FILE'
  form.authority_tier = 'T1'
  form.sensitivity_level = 'INTERNAL'
  form.allow_external_llm = false
  form.credential_id = ''
  form.root_name = ''
  form.relative_path = '.'
  form.base_url = ''
  form.allow_local_or_private_network = false
  form.default_path = '/items'
  form.auth_scheme = 'none'
  form.auth_header_name = 'Authorization'
  form.mysql_host = '127.0.0.1'
  form.mysql_port = 3306
  form.mysql_database = ''
  form.mysql_view = ''
  form.mysql_id_col = 'id'
  form.mysql_content_cols = 'content'
  form.milvus_collection = ''
  form.milvus_id_field = 'id'
  form.milvus_content_field = 'text'
  form.max_items = 50
  const preferredHost = onlineHosts.value[0]
  if (preferredHost) {
    form.file_boundary_kind = 'HOST_COMPANION_ROOT'
    form.host_id = preferredHost.id
    form.authorized_root_id = ''
    void onHostChange(preferredHost.id)
  } else {
    form.file_boundary_kind = 'CONTROL_PLANE_ROOT'
    form.host_id = ''
    form.authorized_root_id = ''
    roots.value = []
  }
}

function openCreateDialog() {
  saving.error.value = undefined
  editingSource.value = null
  resetFormDefaults()
  createOpen.value = true
}

function openEditDialog(src: KnowledgeSource) {
  saving.error.value = undefined
  editingSource.value = src
  const cfg = src.config_json ?? {}
  form.name = src.name
  form.project_id = src.project_id ?? ''
  form.connector_kind = src.connector_kind
  form.authority_tier = src.authority_tier
  form.sensitivity_level = src.sensitivity_level
  form.allow_external_llm = Boolean(src.allow_external_llm)
  form.credential_id = src.credential_id ?? ''
  form.max_items = Number(src.read_budget_json?.max_items ?? 50)
  if (src.connector_kind === 'LOCAL_FILE') {
    const boundary = cfg.file_boundary_kind === 'HOST_COMPANION_ROOT' ? 'HOST_COMPANION_ROOT' : 'CONTROL_PLANE_ROOT'
    form.file_boundary_kind = boundary
    form.root_name = typeof cfg.root_name === 'string' ? cfg.root_name : ''
    form.relative_path = typeof cfg.relative_path === 'string' ? cfg.relative_path : '.'
    form.host_id = typeof cfg.host_id === 'string' ? cfg.host_id : ''
    const rootId = typeof cfg.authorized_root_id === 'string' ? cfg.authorized_root_id : ''
    form.authorized_root_id = rootId
    if (boundary === 'HOST_COMPANION_ROOT' && form.host_id) {
      void onHostChange(form.host_id, rootId)
    } else {
      roots.value = []
    }
  } else if (src.connector_kind === 'HTTP_API') {
    form.base_url = typeof cfg.base_url === 'string' ? cfg.base_url : ''
    form.allow_local_or_private_network = Boolean(cfg.allow_local_or_private_network)
    form.default_path = typeof cfg.default_path === 'string' ? cfg.default_path : '/items'
    form.auth_scheme = cfg.auth_scheme === 'bearer' || cfg.auth_scheme === 'header' ? cfg.auth_scheme : 'none'
    form.auth_header_name = typeof cfg.auth_header_name === 'string' ? cfg.auth_header_name : 'Authorization'
  } else if (src.connector_kind === 'MYSQL_VIEW') {
    form.mysql_host = typeof cfg.host === 'string' ? cfg.host : '127.0.0.1'
    form.mysql_port = Number(cfg.port ?? 3306)
    form.mysql_database = typeof cfg.database === 'string' ? cfg.database : ''
    form.mysql_view = typeof cfg.view_name === 'string' ? cfg.view_name : ''
    form.mysql_id_col = typeof cfg.id_column === 'string' ? cfg.id_column : 'id'
    form.mysql_content_cols = Array.isArray(cfg.content_columns) ? cfg.content_columns.join(', ') : 'content'
    form.allow_local_or_private_network = Boolean(cfg.allow_local_or_private_network)
  } else {
    form.base_url = typeof cfg.base_url === 'string' ? cfg.base_url : ''
    form.allow_local_or_private_network = Boolean(cfg.allow_local_or_private_network)
    form.milvus_collection = typeof cfg.collection_name === 'string' ? cfg.collection_name : ''
    form.milvus_id_field = typeof cfg.id_field === 'string' ? cfg.id_field : 'id'
    form.milvus_content_field = typeof cfg.content_field === 'string' ? cfg.content_field : 'text'
  }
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

async function saveSource() {
  await saving.run(async () => {
    const editing = editingSource.value
    if (editing) {
      const nextCred = form.connector_kind === 'LOCAL_FILE' ? null : (form.credential_id || null)
      const clearedCred = Boolean(editing.credential_id && !nextCred)
      await api.json<KnowledgeSource>(`/knowledge/sources/${encodeURIComponent(editing.id)}`, {
        method: 'PATCH',
        body: {
          version_no: editing.version_no,
          name: form.name.trim(),
          authority_tier: form.authority_tier,
          sensitivity_level: form.sensitivity_level,
          allow_external_llm: form.allow_external_llm,
          ...(nextCred ? { credential_id: nextCred } : {}),
          ...(clearedCred ? { clear_credential: true } : {}),
          config_json: buildConfigPayload(),
          read_budget: { max_items: form.max_items },
        },
      })
    } else {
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
    }
    createOpen.value = false
    editingSource.value = null
    form.name = ''
    await loadAll()
  })
}

async function toggleSourceStatus(src: KnowledgeSource) {
  togglingSourceId.value = src.id
  try {
    await saving.run(async () => {
      const nextStatus = src.status === 'ACTIVE' ? 'DISABLED' : 'ACTIVE'
      await api.json<KnowledgeSource>(`/knowledge/sources/${encodeURIComponent(src.id)}`, {
        method: 'PATCH',
        body: { version_no: src.version_no, status: nextStatus },
      })
      await loadAll()
    })
  } finally {
    togglingSourceId.value = ''
  }
}

async function runTest(src: KnowledgeSource) {
  testResult.value = null
  testingSourceId.value = src.id
  try {
    await testing.run(async () => {
      testResult.value = await api.json<KnowledgeConnectionTestResult>(
        `/knowledge/sources/${encodeURIComponent(src.id)}/test-connection`,
        { method: 'POST' },
      )
    })
  } finally {
    testingSourceId.value = ''
  }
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
  loadError.value = undefined
  try {
    detailSnapshot.value = await api.json<KnowledgeSnapshotDetail>(
      `/knowledge/snapshots/${encodeURIComponent(snap.id)}`,
    )
    detailOpen.value = true
  } catch (cause) {
    loadError.value = cause instanceof ApiError
      ? cause
      : new ApiError(0, 'CLIENT_ERROR', cause instanceof Error ? cause.message : typeof cause === 'string' ? cause : '')
  }
}

function generateFromSnapshot(snap: KnowledgeSnapshot) {
  const query: Record<string, string> = { snapshot_id: snap.id }
  if (snap.project_id) query.project_id = snap.project_id
  else if (projectFilter.value) query.project_id = projectFilter.value
  detailOpen.value = false
  void router.push({ path: '/datasets', query })
}

function requestDeleteSource(src: KnowledgeSource) {
  saving.error.value = undefined
  deleteTarget.value = src
}

async function confirmDeleteSource() {
  const src = deleteTarget.value
  if (!src) return
  await saving.run(async () => {
    await api.json(`/knowledge/sources/${encodeURIComponent(src.id)}`, { method: 'DELETE' })
    deleteTarget.value = null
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
onBeforeUnmount(() => {
  loadController?.abort()
  loadController = null
})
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
        <el-button :loading="loadingBusy" @click="loadAll"><RefreshCw v-if="!loadingBusy" :size="15" />{{ t('Refresh') }}</el-button>
        <el-button type="primary" data-testid="add-knowledge-source-btn" @click="openCreateDialog">
          <Plus :size="16" />{{ t('Add Knowledge Source') }}
        </el-button>
      </div>
    </div>

    <Failure :error="loadError || (createOpen || deleteTarget ? undefined : saving.error.value) || testing.error.value || (captureOpen ? undefined : capturing.error.value) || checking.error.value" />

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
              <el-tag v-if="src.status === 'DISABLED'" size="small" type="info" :data-testid="'knowledge-status-disabled-' + src.name">{{ t('DISABLED') }}</el-tag>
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
            <el-button size="small" :loading="testingSourceId === src.id && testing.busy.value" :disabled="testing.busy.value" @click="runTest(src)">
              <CheckCircle2 v-if="!(testingSourceId === src.id && testing.busy.value)" :size="13" />{{ t('Test Connection') }}
            </el-button>
            <el-button size="small" type="primary" plain :disabled="src.status === 'DISABLED'" :title="src.status === 'DISABLED' ? t('Disabled sources cannot capture new snapshots.') : undefined" @click="openCapture(src)">
              <Camera :size="13" />{{ t('Capture Snapshot') }}
            </el-button>
            <el-button size="small" plain :data-testid="'edit-knowledge-source-' + src.name" @click="openEditDialog(src)">
              <Edit3 :size="13" />{{ t('Edit') }}
            </el-button>
            <el-button
              size="small"
              plain
              :type="src.status === 'ACTIVE' ? 'warning' : 'success'"
              :loading="togglingSourceId === src.id && saving.busy.value"
              :disabled="saving.busy.value"
              :data-testid="'toggle-knowledge-source-' + src.name"
              @click="toggleSourceStatus(src)"
            >
              <Power v-if="!(togglingSourceId === src.id && saving.busy.value)" :size="13" />{{ t(src.status === 'ACTIVE' ? 'Disable' : 'Enable') }}
            </el-button>
            <el-button size="small" text type="danger" :title="t('Delete')" :data-testid="'delete-knowledge-source-' + src.name" @click="requestDeleteSource(src)">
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

    <el-dialog v-model="createOpen" :title="t(editingSource ? 'Edit Knowledge Source' : 'Add Knowledge Source')" width="min(620px, 94vw)" @close="saving.error.value = undefined; editingSource = null">
      <Failure :error="saving.error.value" />
      <div class="form-stack">
        <label>{{ t('Name') }}<el-input v-model="form.name" /></label>
        <div class="two-col">
          <label>{{ t('Ownership Scope') }}
            <el-select v-model="form.project_id" clearable :disabled="Boolean(editingSource)" :placeholder="t('WORKSPACE_SHARED')">
              <el-option v-for="p in activeProjects" :key="p.id" :value="p.id" :label="p.name" />
            </el-select>
          </label>
          <label>{{ t('Connector') }}
            <el-select v-model="form.connector_kind" :disabled="Boolean(editingSource)" @change="onConnectorKindChange">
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
        <div class="toolbar dialog-footer">
          <el-button :disabled="saving.busy.value" @click="createOpen = false">{{ t('Cancel') }}</el-button>
          <el-button type="primary" data-testid="save-knowledge-source-btn" :loading="saving.busy.value" :disabled="!form.name.trim()" @click="saveSource">{{ t('Save') }}</el-button>
        </div>
      </template>
    </el-dialog>

    <el-dialog :model-value="!!deleteTarget" :title="t('Delete Knowledge Source')" width="min(460px, 94vw)" @close="deleteTarget = null; saving.error.value = undefined">
      <Failure :error="saving.error.value" />
      <p v-if="deleteTarget" class="meta"><strong>{{ deleteTarget.name }}</strong></p>
      <p class="meta">{{ t('Are you sure you want to delete this knowledge source? Sources with captured snapshots cannot be deleted and should be disabled instead.') }}</p>
      <template #footer>
        <div class="toolbar dialog-footer">
          <el-button :disabled="saving.busy.value" @click="deleteTarget = null">{{ t('Cancel') }}</el-button>
          <el-button type="danger" data-testid="confirm-delete-knowledge-source-btn" :loading="saving.busy.value" @click="confirmDeleteSource">{{ t('Confirm Delete') }}</el-button>
        </div>
      </template>
    </el-dialog>

    <el-dialog v-model="captureOpen" :title="t('Capture Snapshot')" width="min(480px, 94vw)" @close="capturing.error.value = undefined">
      <Failure :error="capturing.error.value" />
      <div class="form-stack">
        <label>{{ t('Query (Optional)') }}<el-input v-model="captureForm.query" /></label>
        <label>{{ t('Max Items') }}<el-input-number v-model="captureForm.limit" :min="1" :max="200" /></label>
      </div>
      <template #footer>
        <div class="toolbar dialog-footer">
          <el-button :disabled="capturing.busy.value" @click="captureOpen = false">{{ t('Cancel') }}</el-button>
          <el-button type="primary" :loading="capturing.busy.value" @click="submitCapture">{{ t('Capture Snapshot') }}</el-button>
        </div>
      </template>
    </el-dialog>

    <el-dialog v-model="detailOpen" :title="t('Knowledge Snapshots')" width="min(760px, 94vw)">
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
        <div class="toolbar dialog-footer">
          <el-button type="primary" @click="generateFromSnapshot(detailSnapshot)">
            <Sparkles :size="14" />{{ t('Generate Test Cases') }}
          </el-button>
        </div>
      </template>
    </el-dialog>
  </section>
</template>

<style scoped>
h1, h2 { display: inline-flex; align-items: center; gap: 8px; }
.k-list { display: grid; gap: 10px; }
.k-row { display: flex; justify-content: space-between; align-items: center; gap: 12px; padding: 12px; border: 1px solid var(--border); border-radius: 10px; background: var(--surface); flex-wrap: wrap; transition: border-color .16s var(--ease); }
.k-row:hover { border-color: var(--el-color-primary-light-5); }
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
.item-body { margin: 0; white-space: pre-wrap; max-height: 180px; overflow-y: auto; scrollbar-width: thin; font-size: 12px; }
</style>
