<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import {
  AlertTriangle, BookOpen, Check, Copy, ExternalLink, RefreshCw, ShieldAlert, ShieldCheck,
  Sparkles, Terminal, Wrench,
} from 'lucide-vue-next'
import { useApi } from '../api'
import { useAction } from '../async'
import type { DiagnosticModelReadiness, ErrorExplainResult } from '../contracts'
import { formatApiError } from '../errorFormat'
import { number, t } from '../i18n'
import { useSession } from '../session'
import { closeTroubleshoot, troubleshootOpen, troubleshootPayload } from '../troubleshoot'
import { openUserGuide } from '../userGuide'

const api = useApi()
const session = useSession()
const router = useRouter()

const readiness = ref<DiagnosticModelReadiness | null>(null)
const readinessLoading = ref(false)
const selectedProfileId = ref<string>('')
const aiAction = useAction()
const previewAction = useAction()
const aiResult = ref<ErrorExplainResult | null>(null)
const cloudPreview = ref<ErrorExplainResult | null>(null)
const copiedKey = ref('')

const payload = computed(() => troubleshootPayload.value)
const aiEnabled = computed(() => Boolean(session.token && payload.value?.canAiDiagnose !== false))

const allProfiles = computed(() => {
  if (!readiness.value) return []
  return [...readiness.value.local_profiles, ...readiness.value.cloud_profiles]
})

const activeProfile = computed(() => {
  if (!readiness.value) return null
  if (selectedProfileId.value) {
    return allProfiles.value.find(p => p.id === selectedProfileId.value) ?? readiness.value.recommended_profile
  }
  return readiness.value.recommended_profile
})

const aiErrorText = computed(() => {
  const err = aiAction.error.value || previewAction.error.value
  if (!err) return ''
  const fmt = formatApiError(err)
  return fmt ? (fmt.detail ? `${fmt.title} (${fmt.detail})` : fmt.title) : err.message
})

watch(
  [troubleshootOpen, troubleshootPayload],
  ([open]) => {
    if (!open) return
    aiResult.value = null
    cloudPreview.value = null
    aiAction.error.value = undefined
    previewAction.error.value = undefined
    copiedKey.value = ''
    if (aiEnabled.value) {
      void loadReadiness()
    } else {
      readiness.value = null
      selectedProfileId.value = ''
    }
  },
)

watch(selectedProfileId, () => {
  cloudPreview.value = null
  aiAction.error.value = undefined
  previewAction.error.value = undefined
})

async function loadReadiness() {
  if (!session.token) return
  readinessLoading.value = true
  try {
    const pid = payload.value?.projectId
    const qs = pid ? `?project_id=${encodeURIComponent(pid)}` : ''
    const data = await api.json<DiagnosticModelReadiness>(`/diagnostics/model-readiness${qs}`)
    readiness.value = data
    selectedProfileId.value = data.recommended_profile?.id ?? ''
  } catch {
    readiness.value = null
  } finally {
    readinessLoading.value = false
  }
}

function buildExplainBody(opts: { previewOnly?: boolean; allowCloudSend?: boolean }) {
  const p = payload.value!
  return {
    error_code: p.code ?? null,
    title: p.title,
    detail: p.detail ?? null,
    source: p.source ?? 'api',
    project_id: p.projectId ?? null,
    profile_id: activeProfile.value?.id ?? null,
    preview_only: Boolean(opts.previewOnly),
    allow_cloud_send: Boolean(opts.allowCloudSend),
    context_json: p.context ?? {},
    log_lines: (p.logLines ?? []).slice(-80),
  }
}

async function runAiDiagnosis() {
  if (!payload.value || !activeProfile.value) return
  if (!activeProfile.value.is_local) {
    // Cloud model: always fetch exact backend-scrubbed preview first for explicit user confirmation.
    await previewAction.run(async () => {
      cloudPreview.value = await api.json<ErrorExplainResult>('/diagnostics/explain-error', {
        method: 'POST',
        body: buildExplainBody({ previewOnly: true }),
      })
    })
    return
  }
  await aiAction.run(async () => {
    aiResult.value = await api.json<ErrorExplainResult>('/diagnostics/explain-error', {
      method: 'POST',
      body: buildExplainBody({ allowCloudSend: false }),
    })
  })
}

async function confirmCloudDiagnosis() {
  if (!payload.value || !activeProfile.value) return
  await aiAction.run(async () => {
    aiResult.value = await api.json<ErrorExplainResult>('/diagnostics/explain-error', {
      method: 'POST',
      body: buildExplainBody({ allowCloudSend: true }),
    })
    cloudPreview.value = null
  })
}

async function previewRedactedLocal() {
  if (!payload.value) return
  await previewAction.run(async () => {
    cloudPreview.value = await api.json<ErrorExplainResult>('/diagnostics/explain-error', {
      method: 'POST',
      body: buildExplainBody({ previewOnly: true }),
    })
  })
}

async function copyText(text: string, key: string) {
  try {
    await navigator.clipboard.writeText(text)
    copiedKey.value = key
    window.setTimeout(() => {
      if (copiedKey.value === key) copiedKey.value = ''
    }, 1800)
  } catch {
    // Clipboard unavailable in restricted context.
  }
}

function copySummary() {
  const p = payload.value
  if (!p) return
  const lines = [
    `Title: ${p.title}`,
    p.code ? `Code: ${p.code}` : '',
    p.correlationId ? `Correlation ID: ${p.correlationId}` : '',
    p.detail ? `Detail: ${p.detail}` : '',
    `Cause: ${p.cause}`,
  ].filter(Boolean)
  void copyText(lines.join('\n'), 'summary')
}

function runQuickAction() {
  const action = payload.value?.quickAction
  if (!action) return
  if (action.kind === 'REFRESH') {
    closeTroubleshoot()
    window.location.reload()
    return
  }
  if (action.kind === 'GUIDE') {
    closeTroubleshoot()
    openUserGuide(action.guideChapter ?? 'troubleshooting')
    return
  }
  if (action.route) {
    closeTroubleshoot()
    void router.push(action.query ? { path: action.route, query: action.query } : action.route)
  }
}

function goConfigureModels() {
  closeTroubleshoot()
  void router.push({ path: '/settings', query: { section: 'models' } })
}

function openModelGuide() {
  closeTroubleshoot()
  openUserGuide('troubleshooting')
}
</script>

<template>
  <el-dialog
    v-model="troubleshootOpen"
    :title="t('Root Cause & Troubleshooting Guide')"
    width="min(700px, 95vw)"
    destroy-on-close
    data-testid="error-troubleshoot-dialog"
    @close="closeTroubleshoot"
  >
    <div v-if="payload" class="ts-stack">
      <!-- 1. What happened -->
      <section class="ts-summary">
        <div class="ts-summary-head">
          <div class="ts-summary-title">
            <AlertTriangle :size="17" class="ts-icon-err" />
            <strong>{{ payload.title }}</strong>
          </div>
          <el-button size="small" plain data-testid="ts-copy-summary-btn" @click="copySummary">
            <Check v-if="copiedKey === 'summary'" :size="13" />
            <Copy v-else :size="13" />
            {{ t(copiedKey === 'summary' ? 'Copied' : 'Copy Summary') }}
          </el-button>
        </div>
        <p v-if="payload.detail" class="ts-detail">{{ payload.detail }}</p>
        <div v-if="payload.code || payload.correlationId" class="ts-meta">
          <span v-if="payload.code">{{ t('Error Code') }}: <code>{{ payload.code }}</code></span>
          <span v-if="payload.code && payload.correlationId">·</span>
          <span v-if="payload.correlationId">{{ t('Correlation ID') }}: <code>{{ payload.correlationId }}</code></span>
        </div>
      </section>

      <!-- 2. Why it happened -->
      <section class="ts-section">
        <h3><ShieldAlert :size="15" /> {{ t('Why This Happened (Root Cause)') }}</h3>
        <p class="ts-cause">{{ payload.cause }}</p>
        <details v-if="payload.logLines?.length" class="ts-details">
          <summary><Terminal :size="13" /> {{ t('View Recent Log Excerpt') }} ({{ payload.logLines.length }})</summary>
          <pre class="ts-pre">{{ payload.logLines.slice(-25).join('\n') }}</pre>
        </details>
      </section>

      <!-- 3. How to fix -->
      <section class="ts-section">
        <h3><Wrench :size="15" /> {{ t('How to Try Resolving It') }}</h3>
        <ol class="ts-steps">
          <li v-for="(step, idx) in payload.steps" :key="idx">{{ step }}</li>
        </ol>
        <div v-if="payload.copyCommands?.length" class="ts-commands">
          <div v-for="(cmd, idx) in payload.copyCommands" :key="idx" class="ts-cmd-row">
            <code>{{ cmd }}</code>
            <el-button size="small" plain @click="copyText(cmd, 'cmd-' + idx)">
              <Check v-if="copiedKey === 'cmd-' + idx" :size="12" />
              <Copy v-else :size="12" />
            </el-button>
          </div>
        </div>
        <div v-if="payload.quickAction" class="ts-quick-bar">
          <el-button size="small" type="primary" plain data-testid="ts-quick-action-btn" @click="runQuickAction">
            <RefreshCw v-if="payload.quickAction.kind === 'REFRESH'" :size="13" />
            <BookOpen v-else-if="payload.quickAction.kind === 'GUIDE'" :size="13" />
            <ExternalLink v-else :size="13" />
            {{ payload.quickAction.label }}
          </el-button>
        </div>
      </section>

      <!-- 4. AI Root-Cause Diagnosis -->
      <section v-if="aiEnabled" class="ts-section ts-ai-box" data-testid="ts-ai-section">
        <div class="ts-ai-head">
          <h3><Sparkles :size="15" /> {{ t('AI Root-Cause Diagnosis') }}</h3>
          <el-tag v-if="activeProfile?.is_local" size="small" type="success">
            <ShieldCheck :size="12" /> {{ t('Local Model · Offline & Private') }}
          </el-tag>
          <el-tag v-else-if="activeProfile && !activeProfile.is_local" size="small" type="warning">
            {{ t('Cloud Model · Redacted & Confirmed') }}
          </el-tag>
          <el-tag v-else-if="readiness?.status === 'UNCONFIGURED'" size="small" type="info">
            {{ t('No Model Configured') }}
          </el-tag>
        </div>

        <p v-if="readinessLoading" class="meta">{{ t('Checking workspace AI model configuration...') }}</p>

        <!-- Unconfigured onboarding guidance -->
        <div v-else-if="!readiness || readiness.status === 'UNCONFIGURED'" class="ts-unconfigured" data-testid="ts-ai-unconfigured">
          <p class="ts-cause">
            {{ t('No AI model is configured yet. We recommend setting up a local model first (e.g. Ollama) so logs never leave your machine with zero privacy risk. You can also configure a cloud model — sensitive secrets and host paths are automatically redacted and shown for your confirmation before sending.') }}
          </p>
          <div class="ts-ai-actions">
            <el-button size="small" type="primary" data-testid="ts-go-models-btn" @click="goConfigureModels">
              <Sparkles :size="13" />{{ t('Configure Local / Cloud AI Model') }}
            </el-button>
            <el-button size="small" plain data-testid="ts-open-model-guide-btn" @click="openModelGuide">
              <BookOpen :size="13" />{{ t('View Setup Guide') }}
            </el-button>
          </div>
        </div>

        <!-- Configured: Local or Cloud -->
        <div v-else class="ts-ai-ready">
          <div class="ts-model-row">
            <el-select
              v-if="allProfiles.length > 1"
              v-model="selectedProfileId"
              size="small"
              class="ts-model-select"
              data-testid="ts-model-select"
            >
              <el-option
                v-for="prof in allProfiles"
                :key="prof.id"
                :value="prof.id"
                :label="`${prof.label} (${prof.model}) · ${prof.is_local ? t('Local') : t('Cloud')}`"
              />
            </el-select>
            <span v-else-if="activeProfile" class="meta">
              {{ t('Model') }}: <strong>{{ activeProfile.label }}</strong> (<code>{{ activeProfile.model }}</code>)
            </span>

            <div class="ts-ai-actions">
              <el-button
                v-if="activeProfile?.is_local"
                size="small"
                type="primary"
                data-testid="ts-run-ai-btn"
                :loading="aiAction.busy.value"
                @click="runAiDiagnosis"
              >
                <Sparkles v-if="!aiAction.busy.value" :size="13" />{{ t('Run AI Root-Cause Diagnosis') }}
              </el-button>
              <el-button
                v-else-if="activeProfile && readiness.external_llm_allowed"
                size="small"
                type="primary"
                data-testid="ts-preview-cloud-btn"
                :loading="previewAction.busy.value"
                @click="runAiDiagnosis"
              >
                <Sparkles v-if="!previewAction.busy.value" :size="13" />{{ t('Preview & Diagnose with Cloud AI') }}
              </el-button>
              <el-button
                v-if="activeProfile?.is_local && !cloudPreview"
                size="small"
                plain
                :loading="previewAction.busy.value"
                @click="previewRedactedLocal"
              >
                {{ t('Inspect Redacted Payload') }}
              </el-button>
            </div>
          </div>

          <el-alert
            v-if="activeProfile && !activeProfile.is_local && !readiness.external_llm_allowed"
            type="warning"
            :closable="false"
            data-testid="ts-egress-blocked-alert"
            :title="t('External cloud AI is blocked because this project contains restricted data. Configure a local model (Ollama) to diagnose offline.')"
          >
            <el-button size="small" plain style="margin-top: 6px" @click="goConfigureModels">
              {{ t('Configure Local Model') }}
            </el-button>
          </el-alert>

          <el-alert v-if="aiErrorText" type="error" :closable="false" :title="aiErrorText" />

          <!-- Redacted payload preview + explicit cloud confirmation -->
          <div v-if="cloudPreview" class="ts-preview-box" data-testid="ts-redacted-preview">
            <p class="ts-preview-note">
              <ShieldCheck :size="14" />
              {{
                activeProfile?.is_local
                  ? t('Exact redacted evidence that will be sent to your local model (no .env, secrets masked, host paths stripped):')
                  : t('Review the exact redacted payload below before sending to the cloud model (no .env, secrets masked, host paths stripped):')
              }}
            </p>
            <pre class="ts-pre">{{ JSON.stringify(cloudPreview.redacted_payload_preview, null, 2) }}</pre>
            <div v-if="activeProfile && !activeProfile.is_local" class="ts-ai-actions">
              <el-button
                size="small"
                type="primary"
                data-testid="ts-confirm-cloud-btn"
                :loading="aiAction.busy.value"
                @click="confirmCloudDiagnosis"
              >
                <Sparkles v-if="!aiAction.busy.value" :size="13" />{{ t('Confirm & Send to Cloud Model') }}
              </el-button>
              <el-button size="small" plain @click="cloudPreview = null">{{ t('Cancel') }}</el-button>
            </div>
          </div>

          <!-- AI Diagnosis Result -->
          <div v-if="aiResult" class="ts-ai-result" data-testid="ts-ai-result">
            <div class="ts-result-meta">
              <el-tag size="small" :type="aiResult.is_local ? 'success' : 'warning'">
                {{ aiResult.is_local ? t('Local AI Analysis') : t('Cloud AI Analysis') }}
              </el-tag>
              <span v-if="aiResult.root_cause_category" class="meta">
                {{ t('Root Cause Category') }}: <code>{{ aiResult.root_cause_category }}</code>
              </span>
              <span v-if="aiResult.confidence != null" class="meta">
                {{ t('Confidence') }}: <strong>{{ number(aiResult.confidence) }}</strong>
              </span>
            </div>
            <div v-if="aiResult.hypotheses.length" class="ts-result-block">
              <strong>{{ t('Likely Root Causes') }}</strong>
              <ul>
                <li v-for="(h, idx) in aiResult.hypotheses" :key="idx">{{ h }}</li>
              </ul>
            </div>
            <div v-if="aiResult.recommended_fixes.length" class="ts-result-block">
              <strong>{{ t('Recommended Fixes') }}</strong>
              <ol>
                <li v-for="(f, idx) in aiResult.recommended_fixes" :key="idx">{{ f }}</li>
              </ol>
            </div>
            <details class="ts-details">
              <summary>{{ t('View Redacted Evidence Sent to Model') }}</summary>
              <pre class="ts-pre">{{ JSON.stringify(aiResult.redacted_payload_preview, null, 2) }}</pre>
            </details>
          </div>
        </div>
      </section>
    </div>

    <template #footer>
      <div class="toolbar dialog-footer">
        <el-button @click="closeTroubleshoot">{{ t('Close') }}</el-button>
      </div>
    </template>
  </el-dialog>
</template>

<style scoped>
.ts-stack { display: grid; gap: 14px; }
.ts-summary {
  display: grid; gap: 6px; padding: 12px 14px; border-radius: 10px;
  border: 1px solid color-mix(in srgb, var(--danger) 35%, var(--border));
  background: color-mix(in srgb, var(--danger) 6%, var(--surface));
}
.ts-summary-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 10px; }
.ts-summary-title { display: flex; align-items: flex-start; gap: 8px; font-size: 14px; line-height: 1.45; color: var(--ink); }
.ts-icon-err { color: var(--danger); flex-shrink: 0; margin-top: 2px; }
.ts-detail { margin: 0; font-size: 13px; color: var(--text); word-break: break-word; }
.ts-meta { display: flex; flex-wrap: wrap; gap: 8px; font-size: 12px; color: var(--muted); }
.ts-section { display: grid; gap: 8px; padding: 12px 14px; border-radius: 10px; border: 1px solid var(--border); background: var(--surface); }
.ts-section h3 { margin: 0; font-size: 13.5px; display: inline-flex; align-items: center; gap: 6px; color: var(--ink); }
.ts-cause { margin: 0; font-size: 13px; line-height: 1.6; color: var(--text); }
.ts-steps { margin: 0; padding-left: 18px; display: grid; gap: 5px; font-size: 13px; line-height: 1.55; color: var(--text); }
.ts-commands { display: grid; gap: 6px; }
.ts-cmd-row {
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
  padding: 6px 10px; border-radius: 8px; background: var(--subtle); border: 1px solid var(--border);
  font-size: 12px; word-break: break-all;
}
.ts-quick-bar { display: flex; gap: 8px; flex-wrap: wrap; }
.ts-ai-box { background: var(--subtle); }
.ts-ai-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; }
.ts-unconfigured, .ts-ai-ready { display: grid; gap: 10px; }
.ts-model-row { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
.ts-model-select { min-width: 240px; max-width: 100%; }
.ts-ai-actions { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
.ts-preview-box {
  display: grid; gap: 8px; padding: 10px 12px; border-radius: 8px;
  border: 1px solid color-mix(in srgb, var(--accent) 30%, var(--border)); background: var(--surface);
}
.ts-preview-note { margin: 0; font-size: 12.5px; display: flex; align-items: center; gap: 6px; color: var(--ink); }
.ts-ai-result {
  display: grid; gap: 10px; padding: 12px; border-radius: 8px;
  border: 1px solid color-mix(in srgb, var(--success) 35%, var(--border)); background: var(--surface);
}
.ts-result-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
.ts-result-block { display: grid; gap: 4px; font-size: 13px; }
.ts-result-block ul, .ts-result-block ol { margin: 0; padding-left: 18px; display: grid; gap: 4px; line-height: 1.55; }
.ts-details summary { cursor: pointer; font-size: 12px; color: var(--muted); display: inline-flex; align-items: center; gap: 5px; }
.ts-pre {
  margin: 6px 0 0; padding: 8px 10px; border-radius: 8px; background: var(--subtle);
  border: 1px solid var(--border); font-size: 11.5px; line-height: 1.45;
  max-height: 200px; overflow: auto; white-space: pre-wrap; word-break: break-word;
}
</style>
