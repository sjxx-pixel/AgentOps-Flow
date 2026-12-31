<script setup lang="ts">
import { ElInputNumber } from 'element-plus'
import {
  Activity, AlertTriangle, Archive, ArrowRight, CheckCircle2, ChevronDown, ChevronUp, Container,
  ExternalLink, FileCode2, Globe, Laptop, MoreHorizontal, Play, Plus, Radar, RefreshCw, RotateCw,
  Settings, Sparkles, Square, Terminal, Trash2, Unlink, Wrench,
} from 'lucide-vue-next'
import type { ProjectLocalWorkspace } from '../contracts'
import { formatFailureReason } from '../errorFormat'
import { t, time } from '../i18n'
import Failure from './Failure.vue'
import ProjectContextDrawer from './ProjectContextDrawer.vue'
import Status from './Status.vue'
import { useLocalWorkspaceOperations } from './localWorkspace/useLocalWorkspaceOperations'

const props = defineProps<{ projectId: string; isArchived?: boolean; showSnapshotCta?: boolean }>()
const emit = defineEmits<{
  (event: 'loaded', workspace: ProjectLocalWorkspace): void
  (event: 'snapshot-run-ci'): void
  (event: 'open-readiness'): void
}>()

const {
  api,
  loading,
  acting,
  saving,
  checkingPorts,
  logsLoading,
  redetecting,
  applyingRedetect,
  depsActing,
  depsInspecting,
  savingDepsConfig,
  workspace,
  userRole,
  canForceRelease,
  forceReleaseTarget,
  forceReleaseOpen,
  forceReleaseDraft,
  busyServiceId,
  contextOpen,
  unbinding,
  portStatusByPort,
  showAdvancedConfig,
  conflictDialog,
  conflictTarget,
  conflictCustomPort,
  redetectDialog,
  redetectResult,
  exitDiagnoses,
  exitLogLines,
  supersededRuntimeIds,
  redetectFeedback,
  composeDepsByBinding,
  probedComposeBindingKeys,
  customizeDepsOpen,
  customizeDepsDraft,
  startedInSessionIds,
  probedRuntimeIds,
  emptyLogProbeRetried,
  retryProbeTimers,
  logsOpen,
  logsTarget,
  logsData,
  logsLines,
  logsCursor,
  logsAutoRefresh,
  logsConsoleEl,
  serviceDialog,
  editingService,
  targetBindingId,
  svcForm,
  allItems,
  frontendServices,
  backendServices,
  externalDependencies,
  bindingEvidenceObj,
  bindingHasComposeCandidate,
  bindingHasAnyDependencySignals,
  primaryDepsBinding,
  primaryDepsInspection,
  showDepsBar,
  isComposeDepsMode,
  displayedComposeServices,
  displayedCodeDependencies,
  canStartComposeDeps,
  canStopComposeDeps,
  primaryAutoStartEnabled,
  bindingAutoStartEnabled,
  bindingForService,
  depTagType,
  depStatusShortLabel,
  composeRoleLabel,
  composeReasonLabel,
  awaitHostCommand,
  inspectBindingComposeDeps,
  maybeProbeWorkspaceDependencies,
  ensureComposeDepsReadyBeforeStart,
  startComposeDepsManual,
  stopComposeDepsManual,
  toggleAutoStartDeps,
  openCustomizeComposeDeps,
  customizeDialogInspection,
  isDraftDepSelected,
  setDraftDepSelected,
  resetDraftDepsToDefaults,
  onCustomizeComposeFileChange,
  saveCustomizeComposeDeps,
  knownCondaEnvs,
  knownTailscaleIps,
  knownLanIps,
  detectedProjectVenvs,
  canRedetect,
  hasUnconfirmedServices,
  hasActiveOrTransitioning,
  canStartAny,
  canStopAny,
  isLive,
  displayRelPath,
  commandLabel,
  bindScopeBadge,
  endpointFor,
  extraEndpointsFor,
  resolvedFormBindAddress,
  formCommandPreview,
  failureTitle,
  failureCode,
  markServiceConfigUpdated,
  isFailureSuperseded,
  hasActiveFailure,
  diagnosisSummaryText,
  openRuntimeTroubleshoot,
  hostOfflineTitle,
  unhealthyProbeHint,
  load,
  probeExitedRuntimes,
  syncTimer,
  stopLogsTimer,
  syncLogsTimer,
  isLogsNearBottom,
  fetchRuntimeLogs,
  openLogs,
  closeLogs,
  freshKey,
  sleep,
  inferPortOverride,
  formPortHint,
  serviceBindAddress,
  portStatusKey,
  portStatusFor,
  conflictPortInfo,
  conflictCapability,
  portOwnerLabel,
  effectivePort,
  checkPorts,
  openConflictResolver,
  startOne,
  quickConfirmAndStart,
  applyQuickFixProjectVenv,
  runInspectBinding,
  launchSignature,
  matchDiscoveredServices,
  isRedetectRowLive,
  redetectWorkspace,
  applyRedetectSelection,
  redetectSingleServiceInDialog,
  startWithRecommendedPort,
  startWithCustomPort,
  editPermanentFromConflict,
  stopOne,
  applyObservedPortAndRestart,
  restartOne,
  removeService,
  startAll,
  stopAllIncludingDeps,
  stopAll,
  detectMode,
  buildPythonEnv,
  canBrowseExternalVenv,
  pickExternalVenvDir,
  buildLaunchProfile,
  buildHealthProbe,
  openCreateService,
  openConfigureService,
  validateServiceFormBeforeSubmit,
  saveAndConfirmService,
  openForceRelease,
  forceReleaseReasonTooShort,
  canSubmitForceRelease,
  submitForceRelease,
  handleToolbarCommand,
  confirmUnbind,
} = useLocalWorkspaceOperations(props, emit)
</script>

<template>
  <section class="panel local-dev-panel" data-testid="local-dev-workspace" v-loading="loading.busy.value && !workspace">
    <div class="section-head">
      <div class="title-group">
        <h2><Laptop :size="18" /> {{ t('Local Dev Workspace') }}</h2>
        <Status v-if="workspace?.summary?.overall_status" :value="workspace.summary.overall_status" />
        <el-tag v-if="workspace?.summary.host_name" size="small" :type="workspace.summary.host_status === 'ONLINE' ? 'success' : 'danger'">
          {{ workspace.summary.host_name }} · {{ t(workspace.summary.host_status ?? 'UNKNOWN') }}
        </el-tag>
      </div>
      <div class="toolbar">
        <el-button
          v-if="showSnapshotCta && !isArchived && workspace?.bindings.some(b => b.host_status === 'ONLINE' && !b.root_revoked_at)"
          size="small"
          type="primary"
          plain
          data-testid="local-workbench-snapshot-run-btn"
          @click="emit('snapshot-run-ci')"
        >
          <Archive :size="14" />{{ t('Snapshot & Run CI') }}
        </el-button>
        <el-button v-if="canStartAny" size="small" type="primary" :loading="acting.busy.value" @click="startAll">
          <Play v-if="!acting.busy.value" :size="14" />{{ t('Start All') }}
        </el-button>
        <el-button v-if="canStopAny" size="small" type="danger" plain :loading="acting.busy.value" @click="stopAll">
          <Square v-if="!acting.busy.value" :size="14" />{{ t('Stop All') }}
        </el-button>
        <el-dropdown trigger="click" :teleported="false" @command="handleToolbarCommand">
          <el-button
            size="small"
            data-testid="workspace-more-actions-btn"
            :loading="redetecting.busy.value || checkingPorts.busy.value"
          >
            <MoreHorizontal v-if="!redetecting.busy.value && !checkingPorts.busy.value" :size="14" />{{ t('More') }}
          </el-button>
          <template #dropdown>
            <el-dropdown-menu>
              <el-dropdown-item
                v-if="canRedetect"
                command="redetect"
                :disabled="redetecting.busy.value"
                data-testid="redetect-services-btn"
              >
                <span class="dropdown-item-label"><Sparkles :size="14" />{{ t('Re-detect') }}</span>
              </el-dropdown-item>
              <el-dropdown-item
                v-if="!isArchived && allItems.length && workspace?.summary.host_status === 'ONLINE'"
                command="check-ports"
                :disabled="checkingPorts.busy.value"
                data-testid="check-ports-btn"
              >
                <span class="dropdown-item-label"><Radar :size="14" />{{ t('Check Ports') }}</span>
              </el-dropdown-item>
              <el-dropdown-item
                v-if="!isArchived && workspace?.bindings.length"
                command="add-service"
                data-testid="add-service-btn"
              >
                <span class="dropdown-item-label"><Plus :size="14" />{{ t('Add Service') }}</span>
              </el-dropdown-item>
              <el-dropdown-item command="project-context" data-testid="project-context-btn">
                <span class="dropdown-item-label"><FileCode2 :size="14" />{{ t('Project Context') }}</span>
              </el-dropdown-item>
              <el-dropdown-item
                v-if="!isArchived && (canStopAny || canStopComposeDeps)"
                command="stop-all-with-deps"
                divided
                class="dropdown-item-danger"
                :disabled="acting.busy.value || depsActing.busy.value"
                data-testid="stop-all-with-deps-btn"
              >
                <span class="dropdown-item-label"><Square :size="14" />{{ t('Stop All (incl. Dependencies)') }}</span>
              </el-dropdown-item>
              <el-dropdown-item
                v-if="workspace?.bindings.length"
                command="unbind"
                divided
                class="dropdown-item-danger"
                :disabled="canStopAny || acting.busy.value"
                data-testid="unbind-directory-btn"
              >
                <span class="dropdown-item-label"><Unlink :size="14" />{{ t('Unbind Directory') }}</span>
              </el-dropdown-item>
            </el-dropdown-menu>
          </template>
        </el-dropdown>
        <el-button
          size="small"
          data-testid="refresh-workspace-btn"
          :title="t('Refresh')"
          :aria-label="t('Refresh')"
          :loading="loading.busy.value"
          @click="load(false)"
        >
          <RefreshCw v-if="!loading.busy.value" :size="14" />
        </el-button>
      </div>
    </div>

    <Failure
      :error="loading.error.value || acting.error.value || depsActing.error.value || checkingPorts.error.value || redetecting.error.value"
      source="local_runtime"
      :project-id="props.projectId"
    />

    <el-alert
      v-if="redetectFeedback"
      type="success"
      show-icon
      closable
      class="section-gap"
      data-testid="redetect-feedback-banner"
      :title="redetectFeedback"
      @close="redetectFeedback = ''"
    />

    <template v-if="workspace">
      <el-alert
        v-if="hasUnconfirmedServices"
        type="info"
        :closable="false"
        show-icon
        class="section-gap"
        data-testid="unconfirmed-onboarding-guide"
        :title="t('Step 1: Click Review & Confirm on each unconfirmed service to verify runtime environment and port. Step 2: Click Start or Start All to launch.')"
      />

      <div v-if="workspace.summary.total_services > 0" class="overview-strip section-gap">
        <div class="stat-pill">
          <span class="meta">{{ t('Services running') }}</span>
          <strong>{{ workspace.summary.running_services }} / {{ workspace.summary.total_services }}</strong>
        </div>
        <div class="stat-pill">
          <span class="meta">{{ t('Healthy') }}</span>
          <strong>{{ workspace.summary.healthy_services }} / {{ workspace.summary.running_services }}</strong>
        </div>
        <div v-if="workspace.summary.active_endpoints.length" class="stat-pill endpoints-pill">
          <span class="meta">{{ t('Active Endpoints') }}</span>
          <div class="endpoint-links">
            <a v-for="url in workspace.summary.active_endpoints" :key="url" :href="url" target="_blank" rel="noopener noreferrer">
              {{ url }} <ExternalLink :size="12" />
            </a>
          </div>
        </div>
      </div>

      <div v-if="showDepsBar" class="deps-bar section-gap" data-testid="external-deps-bar">
        <template v-if="isComposeDepsMode">
          <div class="deps-bar-head">
            <div class="deps-bar-title">
              <Container :size="15" />
              <strong>{{ t('Docker Dependencies') }}</strong>
              <code v-if="primaryDepsInspection?.compose_file" class="deps-compose-file">{{ primaryDepsInspection.compose_file }}</code>
              <el-tag
                v-if="primaryDepsInspection"
                size="small"
                :type="primaryDepsInspection.docker_status === 'READY' ? 'success' : 'warning'"
              >
                {{
                  primaryDepsInspection.docker_status === 'READY'
                    ? t('Docker Ready')
                    : primaryDepsInspection.docker_status === 'NOT_INSTALLED'
                      ? t('Docker Not Installed')
                      : t('Docker Stopped')
                }}
              </el-tag>
            </div>
            <div v-if="!isArchived && primaryDepsBinding" class="deps-bar-controls">
              <label class="deps-autostart-toggle">
                <el-switch
                  size="small"
                  :model-value="primaryAutoStartEnabled"
                  :loading="savingDepsConfig.busy.value"
                  data-testid="compose-deps-autostart-switch"
                  @change="(val: unknown) => toggleAutoStartDeps(Boolean(val))"
                />
                <span class="meta">{{ t('Auto-start with app') }}</span>
              </label>
              <el-button
                v-if="canStartComposeDeps"
                size="small"
                type="primary"
                plain
                data-testid="start-compose-deps-btn"
                :loading="depsActing.busy.value"
                @click="startComposeDepsManual"
              >
                <Play v-if="!depsActing.busy.value" :size="13" />{{ t('Start Dependencies') }}
              </el-button>
              <el-button
                v-if="canStopComposeDeps"
                size="small"
                type="warning"
                plain
                data-testid="stop-compose-deps-btn"
                :loading="depsActing.busy.value"
                @click="stopComposeDepsManual"
              >
                <Square v-if="!depsActing.busy.value" :size="13" />{{ t('Stop Dependencies') }}
              </el-button>
              <el-button
                size="small"
                data-testid="customize-compose-deps-btn"
                :disabled="primaryDepsBinding.host_status !== 'ONLINE' || !!primaryDepsBinding.root_revoked_at"
                :loading="depsInspecting.busy.value"
                @click="openCustomizeComposeDeps"
              >
                <Settings v-if="!depsInspecting.busy.value" :size="13" />{{ t('Customize Dependencies') }}
              </el-button>
            </div>
          </div>

          <div v-if="displayedComposeServices.length" class="deps-chip-row">
            <el-tag
              v-for="svc in displayedComposeServices"
              :key="svc.name"
              size="small"
              :type="depTagType(svc)"
              :title="[svc.engine_label || svc.image || svc.name, composeReasonLabel(svc.reason_code), svc.runtime_detail, svc.warning_code === 'NO_HOST_PORT_PUBLISHED' ? t('No host port published in Compose — host-native apps on 127.0.0.1 cannot reach this container directly.') : ''].filter(Boolean).join(' · ')"
            >
              {{ svc.name }}<template v-if="svc.host_ports.length"> :{{ svc.host_ports[0] }}</template> · {{ depStatusShortLabel(svc) }}<template v-if="svc.warning_code === 'NO_HOST_PORT_PUBLISHED'"> · {{ t('No Host Port') }}</template>
            </el-tag>
          </div>
          <div v-else-if="!primaryDepsInspection && externalDependencies.length" class="deps-chip-row">
            <el-tag v-for="dep in externalDependencies" :key="dep.name" size="small" type="info">
              {{ dep.name }} ({{ dep.source }})
            </el-tag>
          </div>
        </template>

        <template v-else>
          <div class="deps-bar-head">
            <div class="deps-bar-title">
              <span class="meta">{{ t('External Dependencies (Manual)') }}:</span>
              <el-tag
                v-for="dep in displayedCodeDependencies"
                :key="dep.engine_kind + ':' + dep.name"
                size="small"
                :type="dep.runtime_status === 'SATISFIED_EXTERNAL' ? 'success' : 'warning'"
                :title="[dep.source, dep.runtime_detail].filter(Boolean).join(' · ')"
              >
                {{ dep.engine_label }}<template v-if="dep.default_port"> :{{ dep.default_port }}</template> · {{ dep.runtime_status === 'SATISFIED_EXTERNAL' ? t('External Ready') : t('Not Running') }}
              </el-tag>
            </div>
            <el-button
              v-if="!isArchived && displayedCodeDependencies.some(d => d.runtime_status !== 'SATISFIED_EXTERNAL')"
              size="small"
              plain
              data-testid="open-starter-compose-cta"
              @click="emit('open-readiness')"
            >
              <Container :size="13" />{{ t('Generate Starter Compose') }}
            </el-button>
          </div>
          <p v-if="displayedCodeDependencies.some(d => d.runtime_status !== 'SATISFIED_EXTERNAL')" class="meta deps-hint-line">
            {{ t('No Compose manifest found in project directory. Active local services are auto-detected; use Onboarding Readiness to generate a starter docker-compose.yml without altering existing files.') }}
          </p>
        </template>
      </div>

      <div v-if="frontendServices.length && backendServices.length" class="topology-bar section-gap" data-testid="service-topology">
        <span class="meta">{{ t('Service Topology') }}:</span>
        <span v-for="fe in frontendServices" :key="fe.item.service.id" class="topo-node topo-fe">
          {{ fe.item.service.name }} :{{ effectivePort(fe.item) }}
        </span>
        <ArrowRight :size="14" class="topo-arrow" />
        <span v-for="be in backendServices" :key="be.item.service.id" class="topo-node topo-be">
          {{ be.item.service.name }} :{{ effectivePort(be.item) }}
        </span>
      </div>

      <p v-if="!allItems.length" class="meta section-gap">
        {{ t('No services configured yet. Add a frontend or backend service to start managing it here.') }}
      </p>

      <div v-else class="service-grid section-gap">
        <article
          v-for="{ binding, item } in allItems"
          :key="item.service.id"
          class="service-card"
          :data-testid="'service-card-' + item.service.name"
        >
          <div class="section-head">
            <div class="svc-title">
              <el-tag size="small" :type="item.service.service_kind === 'FRONTEND' ? 'success' : 'primary'">
                {{ t(item.service.service_kind) }}
              </el-tag>
              <strong>{{ item.service.name }}</strong>
            </div>
            <div class="svc-badges">
              <Status :value="item.latest_runtime?.status ?? (item.service.confirmed_at ? 'STOPPED' : 'NEEDS_CONFIRMATION')" />
              <Status v-if="item.latest_runtime?.status === 'RUNNING' && item.latest_runtime.health_status" :value="item.latest_runtime.health_status" />
            </div>
          </div>

          <div class="svc-meta">
            <div v-if="endpointFor(item)" class="endpoint-live">
              <a :href="endpointFor(item)!" target="_blank" rel="noopener noreferrer">
                {{ endpointFor(item) }} <ExternalLink :size="13" />
              </a>
              <a
                v-for="extra in extraEndpointsFor(item)"
                :key="extra.url"
                :href="extra.url"
                target="_blank"
                rel="noopener noreferrer"
                class="extra-endpoint-link"
              >
                <Globe :size="12" />{{ extra.label }}: {{ extra.url }} <ExternalLink :size="11" />
              </a>
              <el-tag v-if="item.latest_runtime?.is_temporary_port" size="small" type="warning" data-testid="temporary-port-badge">
                {{ t('Temporary Port') }} :{{ item.latest_runtime.target_port }} ({{ t('Default Port') }} :{{ item.service.launch_profile_json.port }})
              </el-tag>
              <el-tag v-if="item.latest_runtime?.observed_port && item.latest_runtime.observed_port === item.latest_runtime.target_port" size="small" type="success">
                {{ t('Verified Listening') }} :{{ item.latest_runtime.observed_port }}
              </el-tag>
              <span v-if="item.latest_runtime?.os_pid" class="meta">PID {{ item.latest_runtime.os_pid }}</span>
            </div>
            <div v-else class="meta">
              {{ t('Default Port') }} <code>:{{ item.service.launch_profile_json.port }}</code>
              <el-tag v-if="bindScopeBadge(item.service.launch_profile_json)" size="small" type="info" class="bind-badge">
                <Globe :size="11" /> {{ bindScopeBadge(item.service.launch_profile_json) }}
              </el-tag>
              <template v-if="item.latest_runtime?.is_temporary_port && item.latest_runtime?.target_port">
                · {{ t('Temporary Port') }} <code>:{{ item.latest_runtime.target_port }}</code>
              </template>
              <template v-if="item.latest_runtime?.observed_port && item.latest_runtime.observed_port !== item.latest_runtime.target_port">
                · {{ t('Observed Port') }} <code>:{{ item.latest_runtime.observed_port }}</code>
              </template>
              · <code>{{ commandLabel(item.service.launch_profile_json) }}</code>
            </div>
            <div class="meta">
              {{ binding.root_display_label }} / <code>{{ displayRelPath(binding.binding.relative_path, item.service.relative_root) }}</code>
              <span v-if="item.service.health_probe_json">
                · <Activity :size="12" /> {{ item.service.health_probe_json.kind }} {{ item.service.health_probe_json.kind === 'HTTP' ? item.service.health_probe_json.path : '' }}
              </span>
            </div>
            <div
              v-if="!isLive(item.latest_runtime) && portStatusFor(item)"
              class="port-check-row"
            >
              <el-tag
                size="small"
                :type="portStatusFor(item)!.available ? 'success' : 'warning'"
              >
                {{ t(portStatusFor(item)!.available ? 'Port Available' : 'Port Occupied Externally') }}
              </el-tag>
              <span
                v-if="!portStatusFor(item)!.available"
                class="meta port-owner-text"
              >
                {{ portOwnerLabel(portStatusFor(item)) }}
              </span>
              <el-button
                v-if="!portStatusFor(item)!.available && item.service.confirmed_at && !isArchived"
                size="small"
                type="warning"
                plain
                data-testid="resolve-port-conflict-btn"
                @click="openConflictResolver(item, false)"
              >
                <AlertTriangle :size="13" />{{ t('Resolve Port Conflict') }}
              </el-button>
            </div>
          </div>

          <el-alert
            v-if="hasActiveFailure(item)"
            type="error"
            :closable="false"
            :title="failureTitle(item.latest_runtime!.failure_reason)"
          >
            <p v-if="failureCode(item.latest_runtime!.failure_reason)" class="failure-meta">
              <span>{{ t('Error Code') }}: <code>{{ failureCode(item.latest_runtime!.failure_reason) }}</code></span>
            </p>
            <div class="failure-card-actions">
              <el-button
                v-if="['PORT_IN_USE_EXTERNAL', 'PORT_LEASE_CONFLICT'].includes(item.latest_runtime!.failure_reason!) && item.service.confirmed_at && !isArchived"
                size="small"
                type="warning"
                plain
                @click="openConflictResolver(item, true)"
              >
                <AlertTriangle :size="13" />{{ t('Resolve Port Conflict') }}
              </el-button>
              <el-button
                v-else-if="failureCode(item.latest_runtime!.failure_reason) === 'LISTENING_PORT_MISMATCH' && item.latest_runtime!.observed_port && !isArchived && binding.host_status === 'ONLINE' && !binding.root_revoked_at"
                size="small"
                type="primary"
                plain
                data-testid="use-observed-port-btn"
                :loading="busyServiceId === item.service.id"
                @click="applyObservedPortAndRestart(item, item.latest_runtime!.observed_port!)"
              >
                <RotateCw v-if="busyServiceId !== item.service.id" :size="13" />
                {{ t('Use observed port :{port} & Restart').replace('{port}', String(item.latest_runtime!.observed_port)) }}
              </el-button>
              <el-button
                v-if="!exitDiagnoses[item.service.id]"
                size="small"
                type="primary"
                data-testid="quick-fix-ai-diagnose-btn"
                @click="openRuntimeTroubleshoot(binding, item, false)"
              >
                <Sparkles :size="13" />{{ t('AI Root-Cause Diagnosis') }}
              </el-button>
            </div>
          </el-alert>
          <el-alert
            v-else-if="isFailureSuperseded(item)"
            type="info"
            :closable="false"
            show-icon
            data-testid="config-updated-notice"
            :title="t('Service config updated — previous failure cleared. Click Start to run with the new config.')"
          />
          <div
            v-if="hasActiveFailure(item) && item.latest_runtime?.failure_reason === 'PROCESS_EXITED_NONZERO' && exitDiagnoses[item.service.id]"
            class="quick-fix-box"
            data-testid="exit-quick-fix-box"
          >
            <p class="quick-fix-text">
              <Wrench :size="13" />
              {{ diagnosisSummaryText(exitDiagnoses[item.service.id]!) }}
            </p>
            <div class="quick-fix-actions">
              <el-button
                v-if="exitDiagnoses[item.service.id]?.action === 'SWITCH_PROJECT_VENV' && !isArchived"
                size="small"
                type="primary"
                data-testid="quick-fix-venv-btn"
                :loading="busyServiceId === item.service.id"
                @click="applyQuickFixProjectVenv(item, exitDiagnoses[item.service.id]!.suggestedVenvDir!)"
              >
                <Wrench v-if="busyServiceId !== item.service.id" :size="13" />{{ t('Switch to Project .venv & Restart') }}
              </el-button>
              <el-button
                v-else-if="exitDiagnoses[item.service.id]?.action === 'PORT_CONFLICT' && item.service.confirmed_at && !isArchived"
                size="small"
                type="warning"
                plain
                @click="openConflictResolver(item, true)"
              >
                <AlertTriangle :size="13" />{{ t('Resolve Port Conflict') }}
              </el-button>
              <el-button
                size="small"
                :type="exitDiagnoses[item.service.id]?.action === 'AI_DIAGNOSE' ? 'primary' : 'default'"
                :plain="exitDiagnoses[item.service.id]?.action !== 'AI_DIAGNOSE'"
                data-testid="quick-fix-ai-diagnose-btn"
                @click="openRuntimeTroubleshoot(binding, item, false)"
              >
                <Sparkles :size="13" />{{ t('AI Root-Cause Diagnosis') }}
              </el-button>
            </div>
          </div>
          <el-alert
            v-else-if="item.latest_runtime?.status === 'RUNNING' && item.latest_runtime.health_status === 'UNHEALTHY'"
            type="warning"
            :closable="false"
            data-testid="unhealthy-probe-hint"
            :title="unhealthyProbeHint(item)"
          />
          <el-alert
            v-else-if="binding.host_status !== 'ONLINE'"
            type="warning"
            :closable="false"
            :title="hostOfflineTitle"
          />

          <div class="svc-actions">
            <template v-if="!item.service.confirmed_at">
              <el-button
                size="small"
                type="primary"
                data-testid="quick-confirm-start-btn"
                :loading="busyServiceId === item.service.id"
                :disabled="binding.host_status !== 'ONLINE' || !!binding.root_revoked_at || isArchived"
                @click="quickConfirmAndStart(item)"
              >
                <Play v-if="busyServiceId !== item.service.id" :size="14" />{{ t('Confirm & Start') }}
              </el-button>
              <el-button size="small" :disabled="isArchived" @click="openConfigureService(item.service)">
                <CheckCircle2 :size="14" />{{ t('Review & Confirm') }}
              </el-button>
              <el-button size="small" text type="danger" :disabled="isArchived" @click="removeService(item.service)">
                <Trash2 :size="14" />{{ t('Delete Service') }}
              </el-button>
            </template>
            <template v-else-if="isLive(item.latest_runtime)">
              <el-button
                v-if="item.latest_runtime?.status !== 'UNKNOWN' || (binding.host_status === 'ONLINE' && !binding.root_revoked_at)"
                size="small"
                type="danger"
                plain
                :loading="busyServiceId === item.service.id"
                @click="item.latest_runtime && stopOne(item.latest_runtime, item.service.id)"
              >
                <Square v-if="busyServiceId !== item.service.id" :size="14" />{{ t('Stop') }}
              </el-button>
              <el-button
                v-if="item.latest_runtime?.status === 'UNKNOWN' && canForceRelease && !isArchived"
                size="small"
                type="warning"
                plain
                data-testid="force-release-runtime-btn"
                :loading="busyServiceId === item.service.id"
                @click="openForceRelease(binding, item)"
              >
                <AlertTriangle v-if="busyServiceId !== item.service.id" :size="14" />{{ t('Force Mark Exited & Release Lease') }}
              </el-button>
              <el-button
                v-if="item.latest_runtime?.status === 'RUNNING'"
                size="small"
                :loading="busyServiceId === item.service.id"
                :disabled="binding.host_status !== 'ONLINE' || !!binding.root_revoked_at || isArchived"
                @click="restartOne(item)"
              >
                <RotateCw v-if="busyServiceId !== item.service.id" :size="14" />{{ item.latest_runtime?.is_temporary_port ? t('Restart (Keep Temporary Port)') : t('Restart') }}
              </el-button>
            </template>
            <template v-else>
              <el-button
                size="small"
                type="primary"
                :loading="busyServiceId === item.service.id"
                :disabled="binding.host_status !== 'ONLINE' || !!binding.root_revoked_at || isArchived"
                @click="startOne(item)"
              >
                <Play v-if="busyServiceId !== item.service.id" :size="14" />{{ t('Start') }}
              </el-button>
              <el-button size="small" @click="openConfigureService(item.service)">
                <Settings :size="14" />{{ t('Configure') }}
              </el-button>
              <el-button size="small" text type="danger" :disabled="isArchived" @click="removeService(item.service)">
                <Trash2 :size="14" />
              </el-button>
            </template>
            <el-button
              v-if="workspace.local_runtime_logs_enabled && item.latest_runtime"
              size="small"
              plain
              data-testid="view-logs-btn"
              @click="openLogs(item)"
            >
              <Terminal :size="14" />{{ t('View Logs') }}
            </el-button>
          </div>
        </article>
      </div>

      <p class="meta logs-note section-gap">
        {{
          workspace.local_runtime_logs_enabled
            ? t('Local runtime logs are bounded and automatically redacted (authoritative CI/CD logs remain in Pipeline Runs).')
            : t('Local runtime logs are disabled in this build (authoritative logs are available in CI/CD Pipeline Runs).')
        }}
      </p>
    </template>

    <el-dialog
      v-model="serviceDialog"
      :title="editingService ? `${t('Confirm Launch Profile')} · ${editingService.name}` : t('Add Service')"
      width="600px"
      :close-on-click-modal="false"
    >
      <Failure :error="saving.error.value || redetecting.error.value" />
      <form class="form-stack" @submit.prevent="saveAndConfirmService">
        <div class="launch-preview-box" data-testid="launch-preview-box">
          <div class="launch-preview-head">
            <span class="meta">{{ t('Launch Preview') }}</span>
            <el-button
              v-if="editingService && canRedetect"
              size="small"
              text
              type="primary"
              data-testid="dialog-redetect-btn"
              :loading="redetecting.busy.value"
              @click="redetectSingleServiceInDialog"
            >
              <Sparkles v-if="!redetecting.busy.value" :size="13" />{{ t('Re-detect this service') }}
            </el-button>
          </div>
          <code class="launch-preview-cmd">{{ formCommandPreview }}</code>
        </div>

        <div class="two-col">
          <label>{{ t('Default Port') }}
            <ElInputNumber v-model="svcForm.port" :min="1" :max="65535" controls-position="right" style="width: 100%" />
          </label>
          <label>{{ t('Network Access (--host)') }}
            <el-select v-model="svcForm.bind_scope" data-testid="bind-scope-select">
              <el-option value="local" :label="t('Local Only (127.0.0.1)')" />
              <el-option
                value="tailscale"
                :label="knownTailscaleIps.length ? `${t('Tailscale Only')} (${knownTailscaleIps[0]})` : t('Tailscale Only')"
              />
              <el-option value="lan" :label="t('LAN & Mobile (0.0.0.0)')" />
              <el-option value="custom" :label="t('Custom IP Address')" />
            </el-select>
          </label>
        </div>

        <template v-if="svcForm.bind_scope === 'tailscale'">
          <label>{{ t('Tailscale IP') }}
            <el-select
              v-if="knownTailscaleIps.length"
              v-model="svcForm.tailscale_ip"
              filterable
              allow-create
              default-first-option
              data-testid="tailscale-ip-select"
            >
              <el-option v-for="ip in knownTailscaleIps" :key="ip" :value="ip" :label="ip" />
            </el-select>
            <el-input
              v-else
              v-model="svcForm.tailscale_ip"
              data-testid="tailscale-ip-input"
              placeholder="100.64.0.10"
            />
          </label>
          <p v-if="!knownTailscaleIps.length" class="meta port-hint">
            {{ t('No Tailscale IP detected automatically; enter your Tailscale 100.x IP below.') }}
          </p>
        </template>
        <label v-else-if="svcForm.bind_scope === 'custom'">{{ t('Listen IP Address') }}
          <el-input
            v-model="svcForm.custom_bind_ip"
            data-testid="custom-bind-ip-input"
            placeholder="100.64.0.10"
          />
        </label>
        <el-alert
          v-else-if="svcForm.bind_scope === 'lan'"
          type="warning"
          :closable="false"
          :title="t('Listening on 0.0.0.0 allows other devices on your LAN or Tailscale network to reach this dev service. Make sure your app has appropriate access control.')"
        />

        <template v-if="svcForm.runtime_mode === 'python_script' || svcForm.runtime_mode === 'python_module' || svcForm.runtime_mode === 'uvicorn'">
          <div class="two-col">
            <label>{{ t('Python Environment') }}
              <el-select v-model="svcForm.python_env_kind" data-testid="python-env-kind-select">
                <el-option
                  value="project_venv"
                  :label="detectedProjectVenvs.length ? `${t('Project Virtualenv (.venv / venv)')} · ${t('Detected in project')}` : t('Project Virtualenv (.venv / venv)')"
                />
                <el-option value="conda" :label="t('Conda Environment')" />
                <el-option value="external_venv" :label="t('External Shared Virtualenv')" />
                <el-option value="uv" :label="t('uv (uv run --no-sync)')" />
                <el-option value="host_default" :label="t('Host Default Python')" />
              </el-select>
            </label>
            <label v-if="svcForm.python_env_kind === 'project_venv'">{{ t('Venv Relative Directory') }}
              <el-input v-model="svcForm.python_venv_dir" placeholder=".venv" required />
            </label>
            <label v-else-if="svcForm.python_env_kind === 'external_venv'">{{ t('External Venv Path') }}
              <div class="input-with-action">
                <el-input
                  v-model="svcForm.external_venv_path"
                  data-testid="external-venv-path-input"
                  :placeholder="t('e.g. C:\\path\\to\\shared\\.venv or /path/to/.venv')"
                  required
                />
                <el-button v-if="canBrowseExternalVenv" data-testid="pick-external-venv-btn" @click="pickExternalVenvDir">
                  {{ t('Browse Folder') }}
                </el-button>
              </div>
            </label>
            <label v-else-if="svcForm.python_env_kind === 'conda'">{{ t('Conda Env Name') }}
              <el-select
                v-if="knownCondaEnvs.length"
                v-model="svcForm.conda_env_name"
                filterable
                allow-create
                default-first-option
              >
                <el-option v-for="envName in knownCondaEnvs" :key="envName" :value="envName" :label="envName" />
              </el-select>
              <el-input v-else v-model="svcForm.conda_env_name" placeholder="langchain_env" required />
            </label>
          </div>
          <label v-if="svcForm.runtime_mode === 'uvicorn'" class="inline-check">
            <el-checkbox v-model="svcForm.uvicorn_reload" data-testid="uvicorn-reload-checkbox">
              {{ t('Auto-reload on Python code changes (uvicorn --reload)') }}
            </el-checkbox>
          </label>
        </template>

        <el-alert
          v-if="svcForm.runtime_mode === 'package_script'"
          type="warning"
          :closable="false"
          :title="t('Package scripts run project-defined commands under your local OS user (trusted local projects only). script_sha256 pins the confirmed script against silent drift and is not an OS sandbox.')"
        />

        <p class="meta port-hint">{{ formPortHint }}</p>

        <div>
          <el-button size="small" text data-testid="toggle-advanced-config-btn" @click="showAdvancedConfig = !showAdvancedConfig">
            <component :is="showAdvancedConfig ? ChevronUp : ChevronDown" :size="14" />
            {{ t(showAdvancedConfig ? 'Hide Custom Launch & Advanced Options' : 'Custom Launch Command & Advanced Options') }}
          </el-button>
        </div>

        <div v-if="showAdvancedConfig" class="adv-config-box">
          <div class="two-col">
            <label>{{ t('Service Name') }}
              <el-input v-model="svcForm.name" placeholder="backend-api" required />
            </label>
            <label>{{ t('Working Directory') }}
              <el-input v-model="svcForm.relative_root" placeholder="." required />
            </label>
          </div>
          <div class="two-col">
            <label>{{ t('Runtime Type') }}
              <el-select v-model="svcForm.runtime_mode">
                <el-option value="python_script" :label="t('Python Script (.py)')" />
                <el-option value="python_module" :label="t('Python Module (python -m)')" />
                <el-option value="uvicorn" :label="t('Python Uvicorn (ASGI)')" />
                <el-option value="node_script" :label="t('Node.js Script (.js/.mjs/.cjs)')" />
                <el-option value="package_script" :label="t('Node Package Script (npm/pnpm/yarn)')" />
              </el-select>
            </label>
            <label>{{ t('Service Role') }}
              <el-select v-model="svcForm.service_kind">
                <el-option v-for="k in ['FRONTEND', 'BACKEND', 'FULLSTACK', 'WORKER', 'AGENT', 'OTHER']" :key="k" :value="k" :label="t(k)" />
              </el-select>
            </label>
          </div>

          <template v-if="svcForm.runtime_mode === 'python_script' || svcForm.runtime_mode === 'python_module' || svcForm.runtime_mode === 'uvicorn'">
            <label>{{ t('Entrypoint') }}
              <el-input
                v-model="svcForm.entrypoint"
                :placeholder="svcForm.runtime_mode === 'uvicorn' ? (svcForm.uvicorn_factory ? 'app.factory:create_app' : 'api.main:app') : svcForm.runtime_mode === 'python_module' ? 'my_package' : 'main.py'"
                required
              />
            </label>
            <label v-if="svcForm.runtime_mode === 'uvicorn'" class="inline-check">
              <el-checkbox v-model="svcForm.uvicorn_factory" data-testid="uvicorn-factory-checkbox">
                {{ t('App factory mode (--factory, e.g. create_app)') }}
              </el-checkbox>
            </label>
          </template>

          <template v-else-if="svcForm.runtime_mode === 'node_script'">
            <label>{{ t('Entrypoint') }}
              <el-input v-model="svcForm.entrypoint" placeholder="server.js" required />
            </label>
          </template>

          <template v-else>
            <div class="two-col">
              <label>{{ t('Package Manager') }}
                <el-select v-model="svcForm.package_manager">
                  <el-option value="npm" label="npm" />
                  <el-option value="pnpm" label="pnpm" />
                  <el-option value="yarn" label="yarn" />
                </el-select>
              </label>
              <label>{{ t('Script Name') }}
                <el-input v-model="svcForm.script_name" placeholder="dev" required />
              </label>
            </div>
            <label>{{ t('Confirmed Script Command') }}
              <el-input v-model="svcForm.script_command" placeholder="vite" required />
            </label>
          </template>

          <label>{{ t('Extra CLI Arguments') }}
            <el-input
              v-model="svcForm.extra_args_text"
              data-testid="extra-args-input"
              :placeholder="t('e.g. --config configs/app.yaml --log-level debug')"
            />
          </label>
          <label>{{ t('Dev Environment Variables (KEY=VALUE per line)') }}
            <el-input
              v-model="svcForm.env_vars_text"
              type="textarea"
              :rows="3"
              data-testid="env-vars-input"
              placeholder="LOG_LEVEL=debug"
            />
            <span class="meta">{{ t('For non-secret dev flags only (e.g. LOG_LEVEL=debug). Do not store API keys or passwords here.') }}</span>
          </label>

          <div class="two-col">
            <label>{{ t('Health Check') }}
              <el-select v-model="svcForm.probe_kind">
                <el-option value="HTTP" label="HTTP" />
                <el-option value="TCP" label="TCP" />
                <el-option value="NONE" :label="t('No Health Probe')" />
              </el-select>
            </label>
            <label v-if="svcForm.probe_kind === 'HTTP'">{{ t('Probe Path') }}
              <el-input v-model="svcForm.probe_path" placeholder="/health" />
            </label>
          </div>
        </div>
        <p class="meta">{{ t('Trusted local project only (shell=False, no shell command execution).') }}</p>
      </form>
      <template #footer>
        <div class="toolbar dialog-footer">
          <el-button :disabled="saving.busy.value" @click="serviceDialog = false">{{ t('Cancel') }}</el-button>
          <el-button type="primary" :loading="saving.busy.value" @click="saveAndConfirmService">{{ t('Save & Confirm') }}</el-button>
        </div>
      </template>
    </el-dialog>

    <!-- Re-detect Services Preview Dialog -->
    <el-dialog
      v-model="redetectDialog"
      :title="t('Re-detect Services')"
      width="620px"
      :close-on-click-modal="false"
    >
      <div v-if="redetectResult" class="form-stack" data-testid="redetect-dialog">
        <Failure :error="applyingRedetect.error.value" />
        <p class="meta">
          {{
            redetectResult.items.length
              ? t('Auto-detected {count} service(s) using the latest static analyzer (zero code execution). Review and apply below.')
                .replace('{count}', String(redetectResult.items.length))
              : t('No runnable services were detected in this directory.')
          }}
        </p>
        <div
          v-for="(row, idx) in redetectResult.items"
          :key="row.discovered.name + idx"
          class="redetect-item"
          :class="{ 'is-live-blocked': isRedetectRowLive(row) }"
          :data-testid="'redetect-item-' + row.discovered.name"
        >
          <div class="redetect-item-head">
            <el-checkbox v-model="row.selected" :disabled="isRedetectRowLive(row)">
              <strong>{{ row.discovered.name }}</strong>
            </el-checkbox>
            <div class="svc-badges">
              <el-tag v-if="isRedetectRowLive(row)" size="small" type="danger" data-testid="redetect-live-blocked-tag">
                {{ t('Stop service before applying') }}
              </el-tag>
              <el-tag size="small" :type="row.existing ? 'warning' : 'success'">
                {{ t(row.existing ? 'Update Existing' : 'Add New') }}
              </el-tag>
              <el-tag v-if="row.discovered.env_match && row.discovered.env_match.total > 0" size="small" type="info">
                {{
                  t('Matched {matched}/{total} deps')
                    .replace('{matched}', String(row.discovered.env_match.matched))
                    .replace('{total}', String(row.discovered.env_match.total))
                }}
              </el-tag>
            </div>
          </div>
          <div v-if="row.discovered.launch_profile_json" class="meta">
            <code>:{{ row.discovered.launch_profile_json.port }}</code>
            · <code>{{ commandLabel(row.discovered.launch_profile_json) }}</code>
            · {{ row.discovered.relative_root }}
          </div>
        </div>
      </div>
      <template #footer>
        <div class="toolbar dialog-footer">
          <el-button :disabled="applyingRedetect.busy.value" @click="redetectDialog = false">{{ t('Cancel') }}</el-button>
          <el-button
            plain
            data-testid="apply-redetect-btn"
            :loading="applyingRedetect.busy.value"
            :disabled="!redetectResult?.items.some(i => i.selected && !isRedetectRowLive(i))"
            @click="applyRedetectSelection(false)"
          >
            <Sparkles v-if="!applyingRedetect.busy.value" :size="14" />{{ t('Apply Detected Config') }}
          </el-button>
          <el-button
            type="primary"
            data-testid="apply-and-start-redetect-btn"
            :loading="applyingRedetect.busy.value"
            :disabled="!redetectResult?.items.some(i => i.selected && !isRedetectRowLive(i))"
            @click="applyRedetectSelection(true)"
          >
            <Play v-if="!applyingRedetect.busy.value" :size="14" />{{ t('Apply & Start') }}
          </el-button>
        </div>
      </template>
    </el-dialog>

    <!-- Port Conflict Resolution Dialog -->
    <el-dialog
      v-model="conflictDialog"
      :title="conflictTarget ? `${t('Port Conflict Detected')} · ${conflictTarget.service.name}` : t('Port Conflict Detected')"
      width="560px"
      :close-on-click-modal="false"
    >
      <div v-if="conflictTarget" class="form-stack" data-testid="port-conflict-dialog">
        <Failure :error="acting.error.value" />
        <div class="conflict-summary">
          <div><strong>{{ t('Conflicted Port') }}:</strong> <code data-testid="conflict-port-address">{{ serviceBindAddress(conflictTarget.service) }}:{{ conflictTarget.service.launch_profile_json.port }}</code></div>
          <div><strong>{{ t('Occupied By') }}:</strong> {{ portOwnerLabel(conflictPortInfo) || t('External process (platform will never terminate it)') }}</div>
        </div>

        <el-alert
          v-if="conflictCapability?.downstream_impact_hint"
          type="warning"
          :closable="false"
          :title="t('Backend port changes may affect frontend proxy, API Base URL, or CORS settings. AgentOpsFlow will not automatically rewrite your project code.')"
        />

        <template v-if="conflictCapability && !conflictCapability.supported">
          <el-alert
            type="error"
            :closable="false"
            :title="t('Dynamic Port Override Not Supported')"
            :description="t(conflictCapability.reason_code)"
          />
        </template>

        <template v-else>
          <p class="meta">{{ t('Temporary port applies only to this running instance and never modifies your source code or default launch profile.') }}</p>
          <p v-if="conflictCapability" class="meta port-hint">{{ t(conflictCapability.reason_code) }}</p>

          <div class="conflict-actions-box">
            <el-button
              v-if="conflictPortInfo?.recommended_port"
              type="primary"
              data-testid="start-recommended-port-btn"
              :loading="acting.busy.value"
              @click="startWithRecommendedPort"
            >
              <Play v-if="!acting.busy.value" :size="14" />{{ t('Start Temporarily on Recommended Port') }} (:{{ conflictPortInfo.recommended_port }})
            </el-button>
            <p v-else class="meta">{{ t('No nearby free port found automatically; enter a custom port below.') }}</p>

            <div class="custom-port-row">
              <ElInputNumber v-model="conflictCustomPort" :min="1" :max="65535" controls-position="right" style="width: 150px" />
              <el-button
                data-testid="start-custom-port-btn"
                :loading="acting.busy.value"
                @click="startWithCustomPort"
              >
                <Play v-if="!acting.busy.value" :size="14" />{{ t('Start on Custom Temporary Port') }}
              </el-button>
            </div>
          </div>
        </template>
      </div>
      <template #footer>
        <div class="toolbar dialog-footer">
          <el-button :disabled="acting.busy.value" @click="conflictDialog = false">{{ t('Cancel') }}</el-button>
          <el-button :disabled="acting.busy.value" @click="editPermanentFromConflict">
            <Settings :size="14" />{{ t('Edit Permanent Config') }}
          </el-button>
        </div>
      </template>
    </el-dialog>

    <el-dialog
      v-model="forceReleaseOpen"
      :title="forceReleaseTarget ? `${t('Force Mark Exited & Release Lease')} · ${forceReleaseTarget.item.service.name}` : t('Force Mark Exited & Release Lease')"
      width="520px"
      :close-on-click-modal="false"
      @closed="forceReleaseTarget = null; forceReleaseDraft.reason = ''; forceReleaseDraft.confirmed = false"
    >
      <form v-if="forceReleaseTarget" class="form-stack" data-testid="force-release-dialog" @submit.prevent="submitForceRelease">
        <el-alert
          type="warning"
          show-icon
          :closable="false"
          :title="t('This audited action marks the UNKNOWN runtime as EXITED in AgentOpsFlow and releases its active port lease so the service, directory binding, or project can be managed or retired. It does NOT connect to the host or terminate any external OS process.')"
        />
        <div class="conflict-summary">
          <div>
            <strong>{{ t('Host') }}:</strong>
            {{ forceReleaseTarget.binding.host_name }} ({{ t(forceReleaseTarget.binding.host_status) }})
            <el-tag v-if="forceReleaseTarget.binding.root_revoked_at" size="small" type="danger">{{ t('REVOKED') }}</el-tag>
          </div>
          <div v-if="forceReleaseTarget.runtime.port_lease">
            <strong>{{ t('Active Port Lease') }}:</strong>
            <code>{{ forceReleaseTarget.runtime.port_lease.bind_address }}:{{ forceReleaseTarget.runtime.port_lease.port }}</code>
          </div>
        </div>
        <label>{{ t('Audit Reason (Optional)') }}
          <el-input
            v-model="forceReleaseDraft.reason"
            data-testid="force-release-reason-input"
            type="textarea"
            :rows="2"
            :maxlength="256"
            :placeholder="t('Optional reason (3-256 characters), or leave blank for default')"
          />
          <span v-if="forceReleaseReasonTooShort" class="invalid">{{ t('Reason must be at least 3 characters or left blank.') }}</span>
        </label>
        <el-checkbox v-model="forceReleaseDraft.confirmed" data-testid="force-release-confirm-checkbox">
          {{ t('I confirm the host is offline/revoked or the process is no longer managed here, and I want to force-mark this runtime exited and release its port lease.') }}
        </el-checkbox>
        <Failure :error="acting.error.value" />
        <div class="toolbar dialog-footer">
          <el-button :disabled="acting.busy.value" @click="forceReleaseOpen = false">{{ t('Cancel') }}</el-button>
          <el-button
            native-type="submit"
            type="danger"
            data-testid="confirm-force-release-btn"
            :loading="acting.busy.value"
            :disabled="!canSubmitForceRelease"
          >{{ t('Force Mark Exited & Release Lease') }}</el-button>
        </div>
      </form>
    </el-dialog>

    <el-dialog
      :model-value="!!unbinding"
      :title="t('Unbind Directory')"
      width="460px"
      :close-on-click-modal="false"
      @close="unbinding = null"
    >
      <p v-if="unbinding">
        {{ t('Local Binding') }}: <code>{{ unbinding.root_display_label }} / {{ unbinding.binding.relative_path }}</code>
      </p>
      <p class="meta">{{ t("Unbinding removes only AgentOpsFlow's local directory binding and inactive service records. Your local files and Project history are preserved.") }}</p>
      <Failure :error="acting.error.value" />
      <template #footer>
        <div class="toolbar dialog-footer">
          <el-button :disabled="acting.busy.value" @click="unbinding = null">{{ t('Cancel') }}</el-button>
          <el-button type="danger" :loading="acting.busy.value" @click="confirmUnbind">{{ t('Unbind Directory') }}</el-button>
        </div>
      </template>
    </el-dialog>

    <el-drawer
      v-model="logsOpen"
      :title="logsTarget ? `${t('Runtime Logs')} · ${logsTarget.serviceName}` : t('Runtime Logs')"
      size="min(720px, 94vw)"
      @close="closeLogs"
    >
      <div class="logs-drawer-body" data-testid="local-runtime-logs-drawer">
        <div class="logs-toolbar">
          <div class="logs-meta-tags">
            <Status v-if="logsData?.status || logsTarget?.status" :value="logsData?.status ?? logsTarget?.status ?? 'UNKNOWN'" />
            <el-tag v-if="logsData" size="small" type="info">
              {{ t('Lines') }}: {{ logsData.total_retained_lines }} / {{ logsData.max_lines }}
            </el-tag>
            <el-tag v-if="logsData && logsData.dropped_lines > 0" size="small" type="warning" data-testid="logs-dropped-badge">
              {{ t('Dropped') }}: {{ logsData.dropped_lines }}
            </el-tag>
          </div>
          <div class="toolbar">
            <el-checkbox v-model="logsAutoRefresh" size="small">{{ t('Auto-refresh') }}</el-checkbox>
            <el-button
              size="small"
              data-testid="refresh-logs-btn"
              :loading="logsLoading.busy.value"
              @click="fetchRuntimeLogs(logsCursor > 0, false)"
            >
              <RefreshCw v-if="!logsLoading.busy.value" :size="13" />{{ t('Refresh') }}
            </el-button>
          </div>
        </div>

        <p class="meta">{{ t('Bounded redacted tail (secrets automatically masked, capped per runtime).') }}</p>
        <Failure :error="logsLoading.error.value" />
        <el-alert
          v-if="logsData?.truncated"
          type="warning"
          :closable="false"
          data-testid="logs-truncated-alert"
          :title="t('Older log lines were evicted to stay within the bounded buffer limit.')"
        />

        <div ref="logsConsoleEl" v-loading="logsLoading.busy.value && !logsLines.length" class="logs-console" data-testid="local-runtime-logs-console">
          <p v-if="!logsLoading.busy.value && !logsLines.length" class="meta logs-empty">
            {{ t('No runtime logs captured yet.') }}
          </p>
          <div
            v-for="entry in logsLines"
            :key="entry.seq"
            class="log-row"
            :class="'log-stream-' + entry.stream"
          >
            <span class="log-seq">{{ entry.seq }}</span>
            <span class="log-ts">{{ time(entry.ts) }}</span>
            <span class="log-stream">{{ entry.stream }}</span>
            <span class="log-text">{{ entry.text }}</span>
          </div>
        </div>
      </div>
    </el-drawer>

    <ProjectContextDrawer v-model="contextOpen" :project-id="projectId" />

    <el-dialog
      v-model="customizeDepsOpen"
      :title="t('Customize Local Docker Dependencies')"
      width="620px"
      :close-on-click-modal="false"
    >
      <div class="form-stack" data-testid="compose-deps-customize-dialog">
        <p class="meta">
          {{ t('Select which Compose services should be managed as local dev dependencies. App/build/gateway services are excluded by default so they never steal your local debug ports; your choice is saved per project.') }}
        </p>
        <Failure :error="savingDepsConfig.error.value || depsInspecting.error.value" />

        <div v-if="(customizeDialogInspection?.available_compose_files.length ?? 0) > 1" class="two-col">
          <label>{{ t('Compose File') }}
            <el-select
              v-model="customizeDepsDraft.composeFile"
              @change="(val: unknown) => onCustomizeComposeFileChange(String(val))"
            >
              <el-option
                v-for="fname in customizeDialogInspection?.available_compose_files ?? []"
                :key="fname"
                :label="fname"
                :value="fname"
              />
            </el-select>
          </label>
        </div>

        <label class="deps-autostart-toggle">
          <el-checkbox v-model="customizeDepsDraft.autoStart">
            {{ t('Auto-start with app') }}
          </el-checkbox>
        </label>

        <div v-if="customizeDialogInspection" class="deps-customize-list">
          <div
            v-for="svc in customizeDialogInspection.services"
            :key="svc.name"
            class="redetect-item"
            :data-testid="'compose-dep-option-' + svc.name"
          >
            <div class="redetect-item-head">
              <el-checkbox
                :model-value="isDraftDepSelected(svc.name)"
                @change="(val: unknown) => setDraftDepSelected(svc.name, Boolean(val))"
              >
                <strong>{{ svc.name }}</strong>
                <span v-if="svc.engine_label" class="meta"> · {{ svc.engine_label }}</span>
              </el-checkbox>
              <div class="svc-badges">
                <el-tag
                  size="small"
                  :type="svc.role === 'INFRA' ? 'success' : svc.role === 'DEV_TOOL' ? 'info' : 'warning'"
                >
                  {{ composeRoleLabel(svc.role) }}
                </el-tag>
                <el-tag v-for="prof in svc.profiles" :key="prof" size="small" type="info">
                  profile: {{ prof }}
                </el-tag>
                <el-tag v-if="svc.host_ports.length" size="small" type="info">
                  :{{ svc.host_ports.join(', :') }}
                </el-tag>
              </div>
            </div>
            <div class="meta">
              {{ composeReasonLabel(svc.reason_code) }}
              <template v-if="svc.image"> · <code>{{ svc.image }}</code></template>
              <template v-if="svc.runtime_detail"> · {{ svc.runtime_detail }}</template>
            </div>
          </div>
        </div>
      </div>
      <template #footer>
        <div class="toolbar dialog-footer">
          <el-button :disabled="savingDepsConfig.busy.value" @click="resetDraftDepsToDefaults">
            {{ t('Reset to Smart Defaults') }}
          </el-button>
          <el-button :disabled="savingDepsConfig.busy.value" @click="customizeDepsOpen = false">
            {{ t('Cancel') }}
          </el-button>
          <el-button
            type="primary"
            data-testid="save-compose-deps-config-btn"
            :loading="savingDepsConfig.busy.value"
            @click="saveCustomizeComposeDeps"
          >
            {{ t('Save Selection') }}
          </el-button>
        </div>
      </template>
    </el-dialog>
  </section>
</template>

<style scoped>
.local-dev-panel { display: grid; gap: 6px; }
.title-group { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; min-width: 0; flex: 1 1 260px; }
.title-group h2 { display: inline-flex; align-items: center; gap: 8px; margin: 0; font-size: 16px; }
.overview-strip { display: flex; flex-wrap: wrap; gap: 12px; }
.stat-pill { padding: 10px 14px; border-radius: 10px; background: var(--subtle); border: 1px solid var(--border); display: grid; gap: 3px; min-width: 120px; }
.stat-pill strong { font-variant-numeric: tabular-nums; }
.endpoints-pill { flex: 1 1 240px; min-width: 0; }
.endpoint-links { display: flex; flex-wrap: wrap; gap: 10px; }
.endpoint-links a, .endpoint-live a { display: inline-flex; align-items: center; gap: 4px; color: var(--accent); text-decoration: none; font-weight: 600; font-size: 13px; white-space: nowrap; }
.endpoint-links a:hover, .endpoint-live a:hover { text-decoration: underline; }
.deps-bar { display: grid; gap: 8px; padding: 10px 12px; border-radius: 8px; background: var(--subtle); border: 1px dashed var(--border); }
.deps-bar-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; }
.deps-bar-title { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; min-width: 0; }
.deps-bar-controls { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.deps-chip-row { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.deps-compose-file { font-size: 12px; }
.deps-autostart-toggle { display: inline-flex; align-items: center; gap: 6px; cursor: pointer; }
.deps-hint-line { margin: 0; font-size: 12px; }
.deps-customize-list { display: grid; gap: 8px; max-height: 52vh; overflow: auto; padding-right: 2px; }
.topology-bar { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; padding: 8px 12px; border-radius: 8px; background: var(--subtle); font-size: 13px; }
.topo-node { padding: 2px 8px; border-radius: 999px; font-weight: 600; font-size: 12px; white-space: nowrap; font-variant-numeric: tabular-nums; }
.topo-fe { background: var(--success-bg); color: var(--success); }
.topo-be { background: var(--active); color: var(--accent); }
.topo-arrow { color: var(--muted); }
.service-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 340px), 1fr)); gap: 12px; align-items: stretch; }
.service-card { display: flex; flex-direction: column; gap: 10px; padding: 14px; border: 1px solid var(--border); border-radius: 10px; background: var(--surface); min-width: 0; transition: border-color .18s var(--ease), box-shadow .18s var(--ease); }
.service-card:hover { border-color: var(--el-color-primary-light-5); }
.svc-title { display: inline-flex; align-items: center; gap: 8px; min-width: 0; flex: 1 1 150px; }
.svc-title strong { overflow-wrap: break-word; min-width: 0; }
.svc-badges { display: inline-flex; align-items: center; gap: 6px; flex-wrap: wrap; flex-shrink: 0; }
.svc-meta { display: grid; gap: 4px; font-size: 13px; min-width: 0; }
.svc-meta .meta { overflow-wrap: break-word; }
.svc-meta code { word-break: break-word; }
.endpoint-live { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.port-check-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-top: 2px; }
.port-owner-text { font-size: 12px; }
.port-hint { font-size: 12px; margin-top: -6px; }
.adv-config-box { display: grid; gap: 10px; padding: 10px; border-radius: 8px; background: var(--subtle); border: 1px dashed var(--border); }
.launch-preview-box { display: grid; gap: 6px; padding: 10px 12px; border-radius: 8px; background: var(--subtle); border: 1px solid var(--border); }
.launch-preview-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.launch-preview-cmd { font-size: 12px; word-break: break-all; }
.bind-badge { margin-left: 4px; vertical-align: middle; }
.extra-endpoint-link { font-size: 12px; opacity: 0.9; }
.quick-fix-box { display: grid; gap: 6px; padding: 10px 12px; border-radius: 8px; border: 1px solid color-mix(in srgb, var(--warning) 36%, transparent); background: var(--warning-bg); }
.quick-fix-text { margin: 0; font-size: 12.5px; line-height: 1.5; color: var(--ink); display: flex; align-items: flex-start; gap: 6px; }
.quick-fix-text svg { margin-top: 2px; flex-shrink: 0; color: var(--warning); }
.quick-fix-actions { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
.failure-card-actions { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin-top: 6px; }
.dropdown-item-label { display: inline-flex; align-items: center; gap: 6px; }
:deep(.dropdown-item-danger) { color: var(--danger); }
:deep(.dropdown-item-danger.is-disabled) { color: var(--el-text-color-placeholder); }
.redetect-item { display: grid; gap: 4px; padding: 10px 12px; border-radius: 8px; border: 1px solid var(--border); background: var(--subtle); }
.redetect-item.is-live-blocked { border-color: color-mix(in srgb, var(--danger) 35%, var(--border)); opacity: .82; }
.redetect-item-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; }
.conflict-summary { display: grid; gap: 6px; padding: 10px 12px; border-radius: 8px; background: var(--subtle); font-size: 13px; }
.conflict-actions-box { display: grid; gap: 10px; padding: 12px; border-radius: 8px; border: 1px solid var(--border); background: var(--surface); }
.custom-port-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.svc-actions { margin-top: auto; padding-top: 2px; display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
.logs-note { font-size: 12px; opacity: 0.85; }
.logs-drawer-body { display: grid; gap: 10px; }
.logs-toolbar { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; }
.logs-meta-tags { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.logs-console { min-height: 220px; max-height: 62vh; overflow: auto; scrollbar-width: thin; padding: 10px 12px; border-radius: 8px; border: 1px solid var(--border); background: var(--subtle); font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; line-height: 1.5; display: grid; gap: 2px; align-content: start; }
.logs-empty { margin: 8px 0; }
.log-row { display: grid; grid-template-columns: minmax(36px, auto) auto 52px minmax(0, 1fr); gap: 8px; align-items: baseline; word-break: break-word; }
.log-seq, .log-ts { color: var(--muted); font-size: 11px; white-space: nowrap; font-variant-numeric: tabular-nums; }
.log-stream { font-weight: 600; text-transform: uppercase; font-size: 10px; }
.log-stream-stderr .log-stream, .log-stream-stderr .log-text { color: var(--danger); }
.log-stream-stdout .log-stream { color: var(--accent); }
.log-text { white-space: pre-wrap; }
.two-col { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
.input-with-action { display: flex; gap: 8px; align-items: center; }
.input-with-action > .el-input { flex: 1; min-width: 0; }
@media (width <= 640px) {
  .two-col { grid-template-columns: minmax(0, 1fr); }
}
</style>
