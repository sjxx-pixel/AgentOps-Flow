<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { CheckCircle2, Container, Download, ExternalLink, Play, RefreshCw, RotateCw, Square, Terminal, XCircle } from 'lucide-vue-next'
import {
  desktopCiPreflight,
  desktopControlCiStack,
  desktopInstallDockerWinget,
  desktopLaunchDockerDesktop,
  desktopOpenDockerDownload,
  type DesktopCdAgentStatus,
  type DesktopCiPreflightStatus,
} from '../desktop'
import { t } from '../i18n'
import { useSession } from '../session'

const props = defineProps<{ open: boolean }>()
const emit = defineEmits<{
  'update:open': [value: boolean]
  'status-change': [running: boolean]
}>()

const session = useSession()
const preflight = ref<DesktopCiPreflightStatus | null>(null)
const checking = ref(false)
const actionBusy = ref(false)
const waitingDocker = ref(false)
const elapsedSec = ref(0)
const enableCd = ref(false)
const feedback = ref('')
const errorMsg = ref('')

const cdAgentName = computed(() => preflight.value?.cd_agent_name || 'trusted-cd-1')
const cdAgentRunning = computed(() => Boolean(preflight.value?.cd_agent_running || preflight.value?.cd_profile_active))
const cdAgentStatus = computed<DesktopCdAgentStatus>(() => {
  if (preflight.value?.cd_agent_status) return preflight.value.cd_agent_status
  if (!preflight.value?.docker_running) return 'UNAVAILABLE'
  return cdAgentRunning.value ? 'RUNNING' : 'STOPPED'
})
const canConfigureCdToggle = computed(() =>
  preflight.value?.state === 'READY_TO_START'
  || preflight.value?.state === 'RUNNING_HEALTHY'
  || preflight.value?.state === 'RUNNING_UNHEALTHY',
)
const cdStatusTagType = computed<'success' | 'warning' | 'info' | 'danger'>(() => {
  if (cdAgentStatus.value === 'RUNNING') return 'success'
  if (cdAgentStatus.value === 'STARTING') return 'warning'
  if (cdAgentStatus.value === 'UNAVAILABLE') return 'danger'
  return 'info'
})

let elapsedTimer: number | undefined
let pollTimer: number | undefined

function stopTimers() {
  if (elapsedTimer !== undefined) {
    window.clearInterval(elapsedTimer)
    elapsedTimer = undefined
  }
  if (pollTimer !== undefined) {
    window.clearTimeout(pollTimer)
    pollTimer = undefined
  }
  waitingDocker.value = false
}

async function refreshPreflight() {
  checking.value = true
  errorMsg.value = ''
  try {
    const res = await desktopCiPreflight()
    preflight.value = res
    if (res) {
      if (res.ci_stack_running) {
        enableCd.value = Boolean(res.cd_profile_active || res.cd_agent_running)
      }
      emit('status-change', res.ci_stack_running)
    }
  } catch (err) {
    errorMsg.value = String(err)
  } finally {
    checking.value = false
  }
}

watch(() => props.open, (isOpen) => {
  if (isOpen) {
    feedback.value = ''
    errorMsg.value = ''
    void refreshPreflight()
  } else {
    stopTimers()
  }
}, { immediate: true })

onBeforeUnmount(() => stopTimers())

async function launchDocker() {
  errorMsg.value = ''
  feedback.value = ''
  try {
    await desktopLaunchDockerDesktop()
    stopTimers()
    waitingDocker.value = true
    feedback.value = t('Starting Docker Desktop... waiting for Docker engine to become ready.')
    let attempts = 0
    const pollOnce = async () => {
      if (!waitingDocker.value) return
      attempts += 1
      const st = await desktopCiPreflight().catch(() => null)
      if (!waitingDocker.value) return
      if (st) {
        preflight.value = st
        if (st.docker_running) {
          stopTimers()
          feedback.value = t('Docker engine is now running. You can start the built-in CI Engine.')
          return
        }
      }
      if (attempts >= 30) {
        stopTimers()
        feedback.value = t('Docker Desktop is still starting. Click Re-check once Docker finishes launching.')
        return
      }
      pollTimer = window.setTimeout(() => { void pollOnce() }, 2000)
    }
    pollTimer = window.setTimeout(() => { void pollOnce() }, 2000)
  } catch (err) {
    errorMsg.value = String(err)
  }
}

async function installViaWinget() {
  errorMsg.value = ''
  feedback.value = ''
  try {
    await desktopInstallDockerWinget()
    feedback.value = t('Opened Windows winget installer for Docker Desktop. After installation finishes, launch Docker Desktop and click Re-check.')
  } catch (err) {
    errorMsg.value = String(err)
  }
}

async function openDownload() {
  errorMsg.value = ''
  try {
    await desktopOpenDockerDownload()
  } catch (err) {
    errorMsg.value = String(err)
  }
}

async function startCi(overrideEnableCd?: boolean) {
  if (actionBusy.value) return
  actionBusy.value = true
  errorMsg.value = ''
  feedback.value = ''
  elapsedSec.value = 0
  elapsedTimer = window.setInterval(() => { elapsedSec.value += 1 }, 1000)
  const useCd = overrideEnableCd ?? enableCd.value
  try {
    const res = await desktopControlCiStack('start', {
      accessToken: session.token || undefined,
      workspaceId: session.workspace || undefined,
      enableCd: useCd,
    })
    await refreshPreflight()
    if (res) {
      emit('status-change', res.running)
      feedback.value = res.auto_configured
        ? t('CI Engine is running and Jenkins has been auto-configured for this workspace.')
        : res.message
      window.dispatchEvent(new CustomEvent('aof:ci-status-changed'))
    }
  } catch (err) {
    errorMsg.value = String(err)
  } finally {
    stopTimers()
    actionBusy.value = false
  }
}

async function restartCiWithoutCd() {
  if (actionBusy.value) return
  actionBusy.value = true
  errorMsg.value = ''
  feedback.value = ''
  elapsedSec.value = 0
  elapsedTimer = window.setInterval(() => { elapsedSec.value += 1 }, 1000)
  try {
    const res = await desktopControlCiStack('restart', {
      accessToken: session.token || undefined,
      workspaceId: session.workspace || undefined,
      enableCd: false,
    })
    await refreshPreflight()
    if (res) {
      emit('status-change', res.running)
      feedback.value = res.message || t('CI Engine restarted without Trusted CD Agent.')
      window.dispatchEvent(new CustomEvent('aof:ci-status-changed'))
    }
  } catch (err) {
    errorMsg.value = String(err)
  } finally {
    stopTimers()
    actionBusy.value = false
  }
}

async function stopCi() {
  if (actionBusy.value) return
  actionBusy.value = true
  errorMsg.value = ''
  feedback.value = ''
  try {
    const res = await desktopControlCiStack('stop')
    await refreshPreflight()
    if (res) {
      emit('status-change', res.running)
      feedback.value = t('CI Engine stopped and memory released.')
      window.dispatchEvent(new CustomEvent('aof:ci-status-changed'))
    }
  } catch (err) {
    errorMsg.value = String(err)
  } finally {
    actionBusy.value = false
  }
}
</script>

<template>
  <el-dialog
    :model-value="open"
    :title="t('Built-in CI Execution Engine (Docker + Jenkins)')"
    width="560"
    :close-on-click-modal="!actionBusy"
    @close="emit('update:open', false)"
  >
    <div class="ci-dialog" data-testid="ci-engine-dialog">
      <p class="meta">
        {{ t('Local project discovery, datasets, knowledge sources, and zero-port MCP work without Docker. Start the built-in CI Engine whenever you want isolated Jenkins builds, container evaluation, or controlled deployments.') }}
      </p>

      <div class="check-list" v-loading="checking && !preflight">
        <div class="check-row" data-testid="ci-check-docker-installed">
          <CheckCircle2 v-if="preflight?.docker_installed" :size="17" class="ok" />
          <XCircle v-else :size="17" class="warn" />
          <div class="check-text">
            <strong>{{ t('1. Docker Desktop Installation') }}</strong>
            <span>{{ preflight?.docker_installed ? (preflight.docker_version || t('Installed')) : t('Not installed') }}</span>
          </div>
        </div>

        <div class="check-row" data-testid="ci-check-docker-running">
          <CheckCircle2 v-if="preflight?.docker_running" :size="17" class="ok" />
          <XCircle v-else :size="17" class="warn" />
          <div class="check-text">
            <strong>{{ t('2. Docker Engine Status') }}</strong>
            <span>{{ preflight?.docker_running ? t('Running') : t('Not running') }}</span>
          </div>
        </div>

        <div class="check-row" data-testid="ci-check-jenkins">
          <CheckCircle2 v-if="preflight?.jenkins_healthy" :size="17" class="ok" />
          <Container v-else :size="17" class="muted" />
          <div class="check-text">
            <strong>{{ t('3. Built-in Jenkins Controller & Eval Agent') }}</strong>
            <span>
              <template v-if="preflight?.jenkins_healthy">{{ t('Running & Healthy') }} · <code>{{ preflight.jenkins_url }}</code></template>
              <template v-else-if="preflight?.ci_stack_running">{{ t('Starting up...') }}</template>
              <template v-else>{{ t('Stopped (0 containers running)') }}</template>
            </span>
          </div>
        </div>

        <div class="check-row" data-testid="ci-check-cd-agent">
          <CheckCircle2 v-if="cdAgentStatus === 'RUNNING'" :size="17" class="ok" />
          <Container v-else :size="17" :class="cdAgentStatus === 'STARTING' ? 'warn' : 'muted'" />
          <div class="check-text">
            <div class="cd-row-head">
              <strong>{{ t('4. Trusted CD Agent') }} (<code>{{ cdAgentName }}</code>)</strong>
              <el-tag size="small" :type="cdStatusTagType" data-testid="ci-cd-agent-status-badge">
                {{ t(cdAgentStatus) }}
              </el-tag>
            </div>
            <span>
              <template v-if="cdAgentStatus === 'RUNNING'">{{ t('Running & Ready for Controlled Deployments (--profile cd active)') }}</template>
              <template v-else-if="cdAgentStatus === 'STARTING'">{{ t('Starting Trusted CD Agent container...') }}</template>
              <template v-else-if="cdAgentStatus === 'UNAVAILABLE'">{{ t('Unavailable while Docker engine is offline') }}</template>
              <template v-else>{{ t('Stopped (opt-in via --profile cd; required for local Compose CD deployments)') }}</template>
            </span>
          </div>
        </div>
      </div>

      <div v-if="canConfigureCdToggle" class="cd-toggle-box" data-testid="ci-enable-cd-toggle">
        <div class="cd-toggle-head">
          <el-switch
            v-model="enableCd"
            :disabled="actionBusy"
            :aria-label="t('Enable Trusted CD Agent (--profile cd)')"
            data-testid="ci-enable-cd-switch"
          />
          <strong>{{ t('Enable Trusted CD Agent (--profile cd)') }}</strong>
        </div>
        <p class="meta">
          {{ t('Starts the isolated trusted-cd-1 agent with local Docker Compose deployment access. Required for controlled CD deployments; kept off by default for CI-only workloads.') }}
        </p>
      </div>

      <div v-if="actionBusy" class="notice info" data-testid="ci-progress-banner">
        {{ t('Initializing built-in Jenkins & isolated evaluation agent containers... First-time image pull/build takes 1–3 minutes; subsequent starts take seconds.') }}
        <strong>({{ elapsedSec }}s)</strong>
      </div>
      <div v-if="feedback" class="notice success" role="status" data-testid="ci-feedback-banner">{{ feedback }}</div>
      <div v-if="errorMsg" class="notice danger" role="alert" data-testid="ci-error-banner">{{ errorMsg }}</div>

      <div class="ci-actions">
        <template v-if="preflight?.state === 'NO_DOCKER'">
          <el-button
            v-if="preflight.winget_available"
            type="primary"
            data-testid="ci-install-winget-btn"
            @click="installViaWinget"
          >
            <Terminal :size="15" />{{ t('Install Docker Desktop (winget)') }}
          </el-button>
          <el-button data-testid="ci-download-docker-btn" @click="openDownload">
            <ExternalLink :size="15" />{{ t('Open Docker Download Page') }}
          </el-button>
        </template>

        <template v-else-if="preflight?.state === 'DOCKER_STOPPED'">
          <el-button
            v-if="preflight.docker_desktop_exe"
            type="primary"
            data-testid="ci-launch-docker-btn"
            :loading="waitingDocker"
            @click="launchDocker"
          >
            <Play v-if="!waitingDocker" :size="15" />{{ t('Launch Docker Desktop') }}
          </el-button>
          <el-button v-else data-testid="ci-download-docker-btn" @click="openDownload">
            <Download :size="15" />{{ t('Open Docker Download Page') }}
          </el-button>
        </template>

        <template v-else-if="preflight?.state === 'READY_TO_START'">
          <el-button
            type="primary"
            data-testid="ci-start-btn"
            :loading="actionBusy"
            @click="startCi()"
          >
            <Play v-if="!actionBusy" :size="15" />{{ t('Start & Auto-Configure CI Engine') }}
          </el-button>
        </template>

        <template v-else-if="preflight?.state === 'RUNNING_HEALTHY' || preflight?.state === 'RUNNING_UNHEALTHY'">
          <el-button
            v-if="enableCd && !cdAgentRunning"
            type="primary"
            data-testid="ci-apply-cd-btn"
            :loading="actionBusy"
            @click="startCi(true)"
          >
            <Play v-if="!actionBusy" :size="14" />{{ t('Start Trusted CD Agent') }}
          </el-button>
          <el-button
            v-else-if="!enableCd && cdAgentRunning"
            type="warning"
            plain
            data-testid="ci-restart-without-cd-btn"
            :loading="actionBusy"
            @click="restartCiWithoutCd"
          >
            <RotateCw v-if="!actionBusy" :size="14" />{{ t('Restart Without Trusted CD Agent') }}
          </el-button>
          <el-button
            type="danger"
            plain
            data-testid="ci-stop-btn"
            :loading="actionBusy"
            @click="stopCi"
          >
            <Square v-if="!actionBusy" :size="14" />{{ t('Stop CI Engine (Release RAM)') }}
          </el-button>
        </template>

        <el-button :loading="checking" :disabled="actionBusy" data-testid="ci-recheck-btn" @click="refreshPreflight">
          <RefreshCw v-if="!checking" :size="14" />{{ t('Re-check') }}
        </el-button>
      </div>
    </div>
  </el-dialog>
</template>

<style scoped>
.ci-dialog { display: grid; gap: 14px; }
.check-list { display: grid; gap: 8px; }
.check-row { display: flex; align-items: flex-start; gap: 10px; padding: 10px 12px; border-radius: 9px; border: 1px solid var(--border); background: var(--subtle); }
.check-text { display: grid; gap: 2px; font-size: 13px; flex: 1; min-width: 0; }
.check-text span { color: var(--muted); font-size: 12.5px; }
.cd-row-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
.cd-toggle-box { display: grid; gap: 6px; padding: 10px 12px; border-radius: 9px; border: 1px solid var(--border); background: var(--surface); }
.cd-toggle-head { display: flex; align-items: center; gap: 10px; font-size: 13px; }
.cd-toggle-box .meta { margin: 0; font-size: 12px; line-height: 1.5; }
.ok { color: var(--success); flex: none; margin-top: 2px; }
.warn { color: var(--warning); flex: none; margin-top: 2px; }
.muted { color: var(--muted); flex: none; margin-top: 2px; }
.notice { padding: 10px 12px; border-radius: 8px; font-size: 13px; line-height: 1.5; font-variant-numeric: tabular-nums; }
.notice.info { background: var(--subtle); border: 1px solid var(--border); color: var(--text); }
.notice.success { background: var(--success-bg); border: 1px solid color-mix(in srgb, var(--success) 32%, transparent); color: var(--success); }
.notice.danger { background: var(--danger-bg); border: 1px solid color-mix(in srgb, var(--danger) 32%, transparent); color: var(--danger); word-break: break-word; }
.ci-actions { display: flex; flex-wrap: wrap; gap: 8px; justify-content: flex-end; padding-top: 12px; border-top: 1px solid var(--border); }
</style>
