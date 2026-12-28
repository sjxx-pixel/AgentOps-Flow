<script setup lang="ts">
import { reactive, ref, watch } from 'vue'
import { Archive, FlaskConical, FolderGit2, FolderSearch } from 'lucide-vue-next'
import { useApi } from '../api'
import { useAction } from '../async'
import type { Credential, Project, Provider } from '../contracts'
import { isDesktopRuntime } from '../desktop'
import { t } from '../i18n'
import Failure from './Failure.vue'
import GitSourceFields from './GitSourceFields.vue'

const open = defineModel<boolean>({ required: true })
const emit = defineEmits<{ created: [project: Project] }>()
const api = useApi()
const inDesktop = isDesktopRuntime()
const vault = useAction(), create = useAction()
const credentials = ref<Credential[]>([])
const sourceMode = ref<'git' | 'local'>('git')
const form = reactive({
  name: '', slug: '', provider: 'github' as Provider, repository_url: '',
  default_branch: 'main', credential_id: null as string | null,
})
let editedSlug = false

watch(open, shown => {
  if (!shown) return
  create.error.value = undefined
  editedSlug = false
  sourceMode.value = 'git'
  Object.assign(form, {
    name: '', slug: '', provider: 'github', repository_url: '', default_branch: 'main', credential_id: null,
  })
  void vault.run(async () => { credentials.value = await api.all<Credential>('/credentials') })
}, { immediate: true })

function suggestSlug(name: string) {
  if (editedSlug) return
  const ascii = name.toLowerCase().replace(/[^a-z0-9_-]+/g, '-').replace(/^[-_]+|-+$/g, '').slice(0, 80)
  if (ascii && /^[a-z0-9]/.test(ascii)) {
    form.slug = ascii
    return
  }
  const trimmed = name.trim()
  if (!trimmed) {
    form.slug = ''
    return
  }
  let hash = 0
  for (let i = 0; i < trimmed.length; i++) hash = ((hash << 5) - hash + trimmed.charCodeAt(i)) >>> 0
  form.slug = `proj-${hash.toString(36).slice(0, 6)}`
}

function demo() {
  sourceMode.value = 'git'
  editedSlug = false
  Object.assign(form, {
    name: 'Order Support Agent',
    slug: 'order-support-agent',
    provider: 'local',
    repository_url: '/mnt/demo-repos/order-support-agent',
    default_branch: 'main',
    credential_id: null,
  })
}

function openDiscoveryShortcut() {
  open.value = false
  window.dispatchEvent(new CustomEvent('aof:open-local-discovery'))
}

function save() {
  return create.run(async () => {
    const body = sourceMode.value === 'local'
      ? { name: form.name.trim(), slug: form.slug.trim() }
      : {
          name: form.name.trim(),
          slug: form.slug.trim(),
          provider: form.provider,
          repository_url: form.repository_url.trim(),
          default_branch: form.default_branch.trim() || 'main',
          credential_id: form.provider === 'local' ? null : (form.credential_id || null),
        }
    const project = await api.json<Project>('/projects', { method: 'POST', body })
    open.value = false
    emit('created', project)
  })
}
</script>

<template>
  <el-dialog v-model="open" :title="t('New Project')" width="580px" :close-on-click-modal="false"
    :close-on-press-escape="!create.busy.value" :show-close="!create.busy.value">
    <div class="mode-switch" role="tablist" :aria-label="t('Project Source Mode')" data-testid="new-project-mode-toggle">
      <button
        type="button"
        role="tab"
        class="mode-btn"
        :class="{ active: sourceMode === 'git' }"
        :aria-selected="sourceMode === 'git'"
        data-testid="new-project-mode-git"
        @click="sourceMode = 'git'"
      >
        <FolderGit2 :size="15" />{{ t('Git Repository') }}
      </button>
      <button
        type="button"
        role="tab"
        class="mode-btn"
        :class="{ active: sourceMode === 'local' }"
        :aria-selected="sourceMode === 'local'"
        data-testid="new-project-mode-local"
        @click="sourceMode = 'local'"
      >
        <Archive :size="15" />{{ t('Local / Snapshot Project') }}
      </button>
    </div>

    <Failure :error="create.error.value" />
    <form class="form-stack" @submit.prevent="save">
      <div class="grid">
        <label>{{ t('Name') }}<el-input v-model="form.name" required @input="suggestSlug" /></label>
        <label>{{ t('Slug') }}
          <el-input v-model="form.slug" required maxlength="80" pattern="[a-z0-9][a-z0-9_\-]*"
            :title="t('Use lowercase letters, numbers, underscores and hyphens.')" @input="editedSlug = true" />
        </label>
      </div>

      <GitSourceFields
        v-if="sourceMode === 'git'"
        v-model:provider="form.provider"
        v-model:repository-url="form.repository_url"
        v-model:default-branch="form.default_branch"
        v-model:credential-id="form.credential_id"
        :credentials="credentials"
        :credentials-loading="vault.busy.value"
        :credentials-error="vault.error.value"
        :in-desktop="inDesktop"
        :disabled="create.busy.value"
        @navigate-settings="open = false"
      />

      <div v-else class="local-snapshot-callout form-stack" data-testid="new-project-local-callout">
        <p class="meta">
          {{ t('Creates a LOCAL_ONLY project with zero Git setup. Run CI, AI Eval, Quality Gates, and Compose deployments via immutable Source Snapshots (capture from bound local folder or upload .tar.gz / .zip), and attach a Git repository anytime later while keeping the same Project ID.') }}
        </p>
        <div class="toolbar">
          <el-button size="small" plain data-testid="new-project-discover-shortcut" @click="openDiscoveryShortcut">
            <FolderSearch :size="14" />{{ t('Discover Local Projects') }}
          </el-button>
        </div>
      </div>

      <div class="section-head dialog-actions">
        <el-button v-if="sourceMode === 'git' && !inDesktop" link type="primary" @click="demo">
          <FlaskConical :size="15" />{{ t('Use demo repository') }}
        </el-button>
        <span v-else-if="inDesktop" class="meta" data-testid="desktop-new-project-hint">
          {{ t('For local folders without Git, use Discover Local Projects.') }}
        </span>
        <span v-else />
        <div class="toolbar">
          <el-button :disabled="create.busy.value" @click="open = false">{{ t('Cancel') }}</el-button>
          <el-button type="primary" native-type="submit" :loading="create.busy.value">{{ t('Create') }}</el-button>
        </div>
      </div>
    </form>
  </el-dialog>
</template>

<style scoped>
.mode-switch {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 6px;
  padding: 4px;
  margin-bottom: 16px;
  border-radius: 10px;
  background: var(--subtle);
  border: 1px solid var(--border);
}
.mode-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 7px;
  min-height: 34px;
  padding: 6px 10px;
  border: 1px solid transparent;
  border-radius: 7px;
  background: transparent;
  color: var(--muted);
  font-size: 13px;
  font-weight: 550;
  transition: background-color .15s, color .15s, border-color .15s;
}
.mode-btn:hover { color: var(--ink); }
.mode-btn.active {
  background: var(--surface);
  color: var(--accent);
  border-color: color-mix(in srgb, var(--accent) 32%, var(--border));
  box-shadow: var(--shadow);
}
.local-snapshot-callout {
  padding: 12px 14px;
  border-radius: 10px;
  background: var(--subtle);
  border: 1px solid var(--border);
  gap: 10px;
}
.dialog-actions { padding-top: 16px; border-top: 1px solid var(--border); }
@media (width > 540px) {
  .grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
</style>
