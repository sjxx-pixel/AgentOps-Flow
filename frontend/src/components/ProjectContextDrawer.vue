<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { Check, Copy, FileCode2, ShieldAlert, ShieldCheck } from 'lucide-vue-next'
import { useApi } from '../api'
import { useAction } from '../async'
import { projectPath, type ProjectContextView } from '../contracts'
import { t, time } from '../i18n'
import Failure from './Failure.vue'
import Status from './Status.vue'

const props = defineProps<{ modelValue: boolean; projectId: string }>()
const emit = defineEmits<{ (event: 'update:modelValue', value: boolean): void }>()

const api = useApi()
const loading = useAction()
const context = ref<ProjectContextView>()
const copied = ref(false)

const formattedJson = computed(() => (context.value ? JSON.stringify(context.value, null, 2) : ''))

function load() {
  return loading.run(async () => {
    context.value = await api.json<ProjectContextView>(projectPath(props.projectId) + '/context')
  })
}

watch(() => props.modelValue, open => {
  if (open) void load()
})

async function copyJson() {
  if (!formattedJson.value) return
  try {
    await navigator.clipboard?.writeText(formattedJson.value)
    copied.value = true
    window.setTimeout(() => { copied.value = false }, 1800)
  } catch { /* ignore */ }
}
</script>

<template>
  <el-dialog
    :model-value="modelValue"
    :title="t('Project Context') + ' (schema_version=1)'"
    width="680px"
    @close="emit('update:modelValue', false)"
  >
    <div v-loading="loading.busy.value" class="ctx-body">
      <Failure :error="loading.error.value" />
      <template v-if="context">
        <div class="ctx-meta-grid">
          <div class="ctx-tile">
            <span class="meta">{{ t('Schema Version') }}</span>
            <strong>v{{ context.schema_version }} · {{ context.consumer_role }}</strong>
          </div>
          <div class="ctx-tile">
            <span class="meta">{{ t('Provenance Digest') }}</span>
            <code :title="context.provenance.digest_sha256">{{ context.provenance.digest_sha256.slice(0, 16) }}…</code>
          </div>
        </div>

        <div class="egress-banner" :class="context.effective_egress.external_llm_allowed ? 'allowed' : 'blocked'">
          <component :is="context.effective_egress.external_llm_allowed ? ShieldCheck : ShieldAlert" :size="18" />
          <div>
            <strong>{{ t('External LLM Egress') }} · {{ t(context.effective_egress.external_llm_allowed ? 'Allowed' : 'Blocked') }}</strong>
            <div class="meta">{{ t(context.effective_egress.reason) }}</div>
          </div>
        </div>

        <div class="ctx-section">
          <div class="badge-row">
            <strong>{{ context.projection.identity.name }}</strong>
            <el-tag size="small">{{ t(context.projection.identity.source_kind) }}</el-tag>
            <Status :value="context.projection.local_workspace_summary.overall_status" />
            <el-tag size="small" type="info">{{ t('LOCAL_LOGS_DISABLED') }}</el-tag>
          </div>
          <div class="meta">
            {{ t('Services running') }}: {{ context.projection.local_workspace_summary.running_services }} / {{ context.projection.local_workspace_summary.total_services }}
            · {{ t('Last updated') }}: {{ time(context.provenance.generated_at) }}
          </div>
          <div
            v-if="context.projection.local_bindings.some(b => (b.external_dependencies?.length ?? 0) > 0)"
            class="badge-row"
          >
            <span class="meta">{{ t('External Dependencies (Manual)') }}:</span>
            <el-tag
              v-for="dep in context.projection.local_bindings.flatMap(b => b.external_dependencies ?? [])"
              :key="dep.name + dep.source"
              size="small"
              type="warning"
            >
              {{ dep.name }}
            </el-tag>
          </div>
        </div>

        <details class="ctx-json" open>
          <summary><FileCode2 :size="14" /> {{ t('Raw JSON Preview') }}</summary>
          <pre class="json-box" data-testid="project-context-json"><code>{{ formattedJson }}</code></pre>
        </details>
      </template>
    </div>

    <template #footer>
      <div class="toolbar">
        <el-button v-if="context" @click="copyJson">
          <component :is="copied ? Check : Copy" :size="14" />{{ t(copied ? 'Copied' : 'Copy JSON') }}
        </el-button>
        <el-button type="primary" @click="emit('update:modelValue', false)">{{ t('Close') }}</el-button>
      </div>
    </template>
  </el-dialog>
</template>

<style scoped>
.ctx-body { display: grid; gap: 14px; min-width: 0; }
.ctx-body > * { min-width: 0; max-width: 100%; box-sizing: border-box; }
.ctx-meta-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
.ctx-tile { padding: 10px 12px; border-radius: 8px; background: var(--subtle); display: grid; gap: 4px; min-width: 0; overflow: hidden; }
.egress-banner { display: flex; align-items: flex-start; gap: 10px; padding: 12px; border-radius: 10px; border: 1px solid var(--border); min-width: 0; }
.egress-banner.blocked { background: var(--warning-bg); color: var(--warning); }
.egress-banner.allowed { background: var(--success-bg); color: var(--success); }
.ctx-section { display: grid; gap: 6px; min-width: 0; }
.ctx-json { min-width: 0; }
.ctx-json summary { display: inline-flex; align-items: center; gap: 6px; cursor: pointer; font-weight: 600; }
.json-box { margin: 8px 0 0; padding: 12px; border-radius: 8px; background: var(--subtle); border: 1px solid var(--border); max-height: 280px; max-width: 100%; overflow: auto; font-size: 12px; box-sizing: border-box; }
</style>
