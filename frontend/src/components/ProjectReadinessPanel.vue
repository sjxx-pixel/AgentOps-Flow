<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { useApi } from '../api'
import { useAction } from '../async'
import {
  projectPath,
  type DeploymentEnvironment,
  type ProjectReadinessView,
  type ReadinessTarget,
} from '../contracts'
import { t } from '../i18n'
import Failure from './Failure.vue'
import { CheckCircle2, ClipboardCopy, ExternalLink, RefreshCw, ShieldAlert, Wrench } from 'lucide-vue-next'

const props = defineProps<{
  projectId: string
  projectName?: string
  environments?: DeploymentEnvironment[]
  sourceSnapshotId?: string | null
}>()

const api = useApi()
const router = useRouter()
const loader = useAction()

const target = ref<ReadinessTarget>('cd_local_compose')
const enableEval = ref(false)
const enableRepair = ref(false)
const selectedEnvId = ref<string>('')
const report = ref<ProjectReadinessView | null>(null)
const copiedKey = ref('')

const overallTagType = computed(() => {
  if (!report.value) return 'info'
  if (report.value.overall_status === 'READY') return 'success'
  if (report.value.overall_status === 'NEEDS_ATTENTION') return 'warning'
  return 'danger'
})

const aiPrompt = computed(() => {
  const name = props.projectName || props.projectId
  const snapArg = props.sourceSnapshotId ? `, source_snapshot_id="${props.sourceSnapshotId}"` : ''
  return [
    `Use the agentopsflow-onboarding skill to check and onboard project "${name}" (${props.projectId}).`,
    `Call get_project_readiness(project_id="${props.projectId}", target="${target.value}", enable_eval=${enableEval.value}, enable_repair=${enableRepair.value}${snapArg}).`,
    `Ask non-sensitive missing inputs in chat, list every missing_sensitive_items entry with its console path (never ask for plaintext secrets), prepare local repository gaps for review, and trigger CI once ready.`,
  ].join(' ')
})

async function loadReadiness() {
  await loader.run(async () => {
    const qs = new URLSearchParams({
      target: target.value,
      enable_eval: String(enableEval.value),
      enable_repair: String(enableRepair.value),
      include_templates: 'true',
    })
    if (selectedEnvId.value) qs.set('environment_id', selectedEnvId.value)
    if (props.sourceSnapshotId) qs.set('source_snapshot_id', props.sourceSnapshotId)
    const data = await api.json<ProjectReadinessView>(
      `${projectPath(props.projectId)}/readiness?${qs.toString()}`,
    )
    report.value = data && data.summary && Array.isArray(data.checks) ? data : null
  })
}

watch(target, () => {
  selectedEnvId.value = ''
})

watch([target, enableEval, enableRepair, selectedEnvId, () => props.sourceSnapshotId], () => {
  void loadReadiness()
})

onMounted(() => {
  void loadReadiness()
})

async function copyText(key: string, text: string) {
  try {
    await navigator.clipboard.writeText(text)
    copiedKey.value = key
    setTimeout(() => {
      if (copiedKey.value === key) copiedKey.value = ''
    }, 1800)
  } catch {
    copiedKey.value = ''
  }
}

function go(path: string | null) {
  if (path) void router.push(path)
}

function statusTagType(status: 'PASS' | 'WARNING' | 'BLOCKED') {
  if (status === 'PASS') return 'success'
  if (status === 'WARNING') return 'warning'
  return 'danger'
}
</script>

<template>
  <section class="panel" data-testid="readiness-panel" v-loading="loader.busy.value">
    <div class="section-head">
      <div>
        <h2>{{ t('CI/CD Onboarding Readiness') }}</h2>
        <p class="meta">
          {{ t('Deterministic pre-flight check for first-time CI/CD, compose_guard compliance, missing sensitive env keys, and opt-in Eval/Repair switches.') }}
        </p>
      </div>
      <div class="toolbar">
        <el-button size="small" @click="copyText('ai-prompt', aiPrompt)">
          <ClipboardCopy :size="14" />{{ copiedKey === 'ai-prompt' ? t('Copied') : t('Copy AI Onboarding Prompt') }}
        </el-button>
        <el-button size="small" :loading="loader.busy.value" @click="loadReadiness">
          <RefreshCw v-if="!loader.busy.value" :size="14" />{{ t('Re-check') }}
        </el-button>
      </div>
    </div>

    <div class="readiness-controls section-gap">
      <label class="control-item">
        <span class="meta">{{ t('Target Stage') }}</span>
        <el-select v-model="target" size="small" data-testid="readiness-target">
          <el-option value="ci_only" :label="t('CI Only (No Docker)')" />
          <el-option value="cd_local_compose" :label="t('CI + Local Compose CD')" />
          <el-option value="cd_remote_ssh" :label="t('CI + Remote SSH Compose CD')" />
        </el-select>
      </label>
      <label v-if="target !== 'ci_only' && (environments?.length ?? 0) > 0" class="control-item">
        <span class="meta">{{ t('Target Environment') }}</span>
        <el-select v-model="selectedEnvId" size="small" clearable :placeholder="t('Auto-select')">
          <el-option v-for="env in environments" :key="env.id" :value="env.id" :label="`${env.name} (${env.target_type})`" />
        </el-select>
      </label>
      <label class="switch-item">
        <el-switch v-model="enableEval" size="small" data-testid="readiness-eval-switch" />
        <span>{{ t('Enable Evaluation Agent') }}</span>
      </label>
      <label class="switch-item">
        <el-switch v-model="enableRepair" size="small" data-testid="readiness-repair-switch" />
        <span>{{ t('Enable Repair Agent (Bounded 1-Pass)') }}</span>
      </label>
    </div>

    <Failure :error="loader.error.value" />

    <template v-if="report">
      <div class="badge-row section-gap">
        <el-tag :type="overallTagType" effect="dark" data-testid="readiness-overall-status">
          {{ t(report.overall_status) }}
        </el-tag>
        <el-tag
          size="small"
          effect="plain"
          :type="report.repo_scan_status === 'HOST_NOT_ALLOWED' || report.repo_scan_status === 'AUTH_REQUIRED' ? 'danger' : 'info'"
          data-testid="readiness-scan-status"
        >
          {{ t(report.repo_scan_status) }}
        </el-tag>
        <el-button
          v-if="report.repo_scan_status === 'HOST_NOT_ALLOWED'"
          size="small"
          link
          type="primary"
          data-testid="readiness-open-git-settings"
          @click="go('/settings?section=git')"
        >
          {{ t('Settings -> Git & Network') }} →
        </el-button>
        <el-tag type="success" size="small">{{ t('Passed') }} · {{ report.summary.passed }}</el-tag>
        <el-tag v-if="report.summary.warnings" type="warning" size="small">{{ t('Warnings') }} · {{ report.summary.warnings }}</el-tag>
        <el-tag v-if="report.summary.blocked" type="danger" size="small">{{ t('Blocked') }} · {{ report.summary.blocked }}</el-tag>
        <span class="meta">
          {{ t('Agent Auto-Fix') }}: {{ report.summary.agent_auto_fix_count }} ·
          {{ t('Chat Confirm') }}: {{ report.summary.user_input_count }} ·
          {{ t('Console Action') }}: {{ report.summary.user_ui_action_count }}
        </span>
      </div>

      <div
        v-if="report.missing_sensitive_items.length"
        class="sensitive-callout section-gap"
        data-testid="readiness-sensitive-box"
      >
        <div class="callout-head">
          <ShieldAlert :size="16" />
          <strong>{{ t('Missing Sensitive Credentials & Secrets (Configure in Console — Never Paste in Chat)') }}</strong>
        </div>
        <ul class="sensitive-list">
          <li v-for="item in report.missing_sensitive_items" :key="item.id" class="sensitive-item">
            <div>
              <strong>{{ item.title }}</strong>
              <el-tag v-for="k in item.missing_keys" :key="k" size="small" type="danger" class="key-tag"><code>{{ k }}</code></el-tag>
              <p class="meta">{{ item.instruction }}</p>
            </div>
            <el-button size="small" type="primary" plain @click="go(item.console_path)">
              <ExternalLink :size="13" />{{ t('Open Console Page') }}
            </el-button>
          </li>
        </ul>
      </div>

      <div class="checks-list section-gap">
        <div v-for="chk in report.checks" :key="chk.id" class="check-row" :data-testid="`readiness-check-${chk.id}`">
          <div class="check-main">
            <div class="badge-row">
              <CheckCircle2 v-if="chk.status === 'PASS'" :size="15" class="pass-icon" />
              <Wrench v-else-if="chk.action_owner === 'AGENT_AUTO_FIX'" :size="15" class="warn-icon" />
              <ShieldAlert v-else :size="15" class="block-icon" />
              <strong>{{ chk.title }}</strong>
              <el-tag size="small" :type="statusTagType(chk.status)">{{ chk.status }}</el-tag>
              <el-tag v-if="chk.action_owner !== 'NONE'" size="small" type="info">{{ t(chk.action_owner) }}</el-tag>
            </div>
            <p class="meta">{{ chk.summary }}</p>
            <p v-if="chk.console_action && chk.status !== 'PASS'" class="meta action-hint">{{ chk.console_action }}</p>
          </div>
          <el-button
            v-if="chk.console_path && chk.status !== 'PASS'"
            size="small"
            link
            type="primary"
            @click="go(chk.console_path)"
          >
            {{ t('Configure') }} →
          </el-button>
        </div>
      </div>

      <details v-if="report.recommended_templates.length" class="section-gap" data-testid="readiness-templates">
        <summary>{{ t('Recommended Starter Templates') }} ({{ report.recommended_templates.length }})</summary>
        <div class="template-stack section-gap">
          <div v-for="tpl in report.recommended_templates" :key="tpl.path" class="template-card">
            <div class="section-head">
              <div>
                <code>{{ tpl.path }}</code>
                <span class="meta"> · {{ tpl.reason }}</span>
              </div>
              <el-button size="small" @click="copyText(tpl.path, tpl.content)">
                <ClipboardCopy :size="13" />{{ copiedKey === tpl.path ? t('Copied') : t('Copy') }}
              </el-button>
            </div>
            <pre class="template-code">{{ tpl.content }}</pre>
          </div>
        </div>
      </details>
    </template>
  </section>
</template>

<style scoped>
.readiness-controls { display: flex; flex-wrap: wrap; align-items: center; gap: 12px 14px; }
.control-item { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.control-item .meta { white-space: nowrap; }
.switch-item { display: inline-flex; align-items: center; gap: 6px; font-size: 13px; cursor: pointer; white-space: nowrap; }
.sensitive-callout {
  border: 1px solid var(--el-color-warning-light-3, #e6a23c);
  background: var(--el-color-warning-light-9, rgba(230, 162, 60, 0.08));
  border-radius: 10px;
  padding: 12px 14px;
}
.callout-head { display: flex; align-items: center; gap: 8px; color: var(--el-color-warning-dark-2, #b88230); margin-bottom: 8px; }
.sensitive-list { list-style: none; margin: 0; padding: 0; display: grid; gap: 10px; }
.sensitive-item { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; }
.sensitive-item > div { flex: 1 1 260px; min-width: 0; }
.key-tag { margin-left: 6px; }
.checks-list { display: grid; gap: 8px; }
.check-row {
  display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-start; gap: 10px 12px;
  padding: 10px 12px; border: 1px solid var(--line, #e5e7eb); border-radius: 8px;
}
.check-main { display: grid; gap: 4px; flex: 1 1 280px; min-width: 0; }
.action-hint { color: var(--accent); }
.pass-icon { color: var(--el-color-success, #67c23a); }
.warn-icon { color: var(--el-color-warning, #e6a23c); }
.block-icon { color: var(--el-color-danger, #f56c6c); }
.template-stack { display: grid; gap: 12px; }
.template-card { border: 1px solid var(--line, #e5e7eb); border-radius: 8px; padding: 10px 12px; }
.template-code {
  margin: 8px 0 0; padding: 10px; border-radius: 6px;
  background: var(--surface-alt, rgba(127, 127, 127, 0.08));
  font-size: 12px; overflow-x: auto; white-space: pre;
}
</style>
