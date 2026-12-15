<script setup lang="ts">
import { reactive, ref, watch } from 'vue'
import { FlaskConical } from 'lucide-vue-next'
import { useApi } from '../api'
import { useAction } from '../async'
import type { Credential, Project, Provider } from '../contracts'
import { t } from '../i18n'
import Failure from './Failure.vue'

const open = defineModel<boolean>({ required: true })
const emit = defineEmits<{ created: [project: Project] }>()
const api = useApi()
const vault = useAction(), create = useAction()
const credentials = ref<Credential[]>([])
const providers: Provider[] = ['github', 'gitee', 'local']
const form = reactive({
  name: '', slug: '', provider: 'github' as Provider, repository_url: '',
  default_branch: 'main', credential_id: null as string | null,
})
let editedSlug = false
watch(open, shown => {
  if (!shown) return
  create.error.value = undefined
  editedSlug = false
  Object.assign(form, { name: '', slug: '', provider: 'github', repository_url: '', default_branch: 'main', credential_id: null })
  void vault.run(async () => { credentials.value = await api.all<Credential>('/credentials') })
})
watch(() => form.provider, () => { form.credential_id = null })
function suggestSlug(name: string) {
  if (editedSlug) return
  form.slug = name.toLowerCase().replace(/[^a-z0-9_-]+/g, '-').replace(/^[-_]+|-+$/g, '').slice(0, 80)
}
function demo() {
  editedSlug = false
  Object.assign(form, { name: 'Order Support Agent', slug: 'order-support-agent', provider: 'local',
    repository_url: '/mnt/demo-repos/order-support-agent', default_branch: 'main', credential_id: null })
}
function save() {
  return create.run(async () => {
    const project = await api.json<Project>('/projects', { method: 'POST', body: { ...form } })
    open.value = false
    emit('created', project)
  })
}
</script>

<template>
  <el-dialog v-model="open" :title="t('New Project')" width="560px" :close-on-click-modal="false"
    :close-on-press-escape="!create.busy.value" :show-close="!create.busy.value">
    <Failure :error="create.error.value" />
    <form class="form-stack" @submit.prevent="save">
      <div class="grid">
        <label>{{ t('Name') }}<el-input v-model="form.name" required @input="suggestSlug" /></label>
        <label>{{ t('Slug') }}
          <el-input v-model="form.slug" required maxlength="80" pattern="[a-z0-9][a-z0-9_\-]*"
            :title="t('Use lowercase letters, numbers, underscores and hyphens.')" @input="editedSlug = true" />
        </label>
      </div>
      <div class="grid">
        <label>{{ t('Provider') }}
          <el-select v-model="form.provider">
            <el-option v-for="provider in providers" :key="provider" :label="t(provider)" :value="provider" />
          </el-select>
        </label>
        <label>{{ t('Default branch') }}<el-input v-model="form.default_branch" required /></label>
      </div>
      <label>{{ t('Repository') }}
        <el-input v-model="form.repository_url" required
          :placeholder="form.provider === 'local' ? '/mnt/demo-repos/…' : 'https://' + form.provider + '.com/…'" />
      </label>
      <template v-if="form.provider !== 'local'">
        <label>{{ t('Credential') }}
          <el-select v-model="form.credential_id" :placeholder="t('None')" clearable filterable :value-on-clear="null" :loading="vault.busy.value">
            <el-option v-for="item in credentials.filter(item => ['git', 'github', 'gitee'].includes(item.kind.toLowerCase()))"
              :key="item.id" :label="item.name" :value="item.id" />
          </el-select>
        </label>
        <Failure v-if="vault.error.value?.status !== 403" :error="vault.error.value" />
      </template>
      <div class="section-head dialog-actions">
        <el-button link type="primary" @click="demo"><FlaskConical :size="15" />{{ t('Use demo repository') }}</el-button>
        <div class="toolbar">
          <el-button :disabled="create.busy.value" @click="open = false">{{ t('Cancel') }}</el-button>
          <el-button type="primary" native-type="submit" :loading="create.busy.value">{{ t('Create') }}</el-button>
        </div>
      </div>
    </form>
  </el-dialog>
</template>

<style scoped>
.dialog-actions { padding-top: 16px; border-top: 1px solid var(--border); }
@media (width > 540px) {
  .grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
</style>
