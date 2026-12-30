import { computed, nextTick, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { ApiError, useApi } from '../../api'
import { useAction } from '../../async'
import type {
  CheckPortsResult,
  CodeDependencyProbeStatus,
  ComposeDepServiceStatus,
  ComposeDepsActionResult,
  ComposeDepsInspectionResult,
  ComposeServiceRole,
  DevelopmentRuntime,
  DevelopmentService,
  DiscoveredProject,
  DiscoveredService,
  ExternalDependencyHint,
  HealthProbeSpec,
  HostCommand,
  HostEnvironments,
  InspectProjectResult,
  LaunchProfile,
  LocalBindingRuntime,
  LocalServiceStatus,
  PortCheckEntry,
  PortOverrideCapability,
  ProjectLocalWorkspace,
  PythonEnvSpec,
  RuntimeForceReleaseRequest,
  RuntimeLogLine,
  RuntimeLogsResponse,
  ServiceKind,
} from '../../contracts'
import { desktopPickFolder, isDesktopRuntime } from '../../desktop'
import { formatErrorCode, formatFailureReason } from '../../errorFormat'
import { t } from '../../i18n'
import {
  classifyBindAddress,
  diagnoseExitLogs,
  formatEnvVarsInput,
  formatExtraArgsInput,
  isRuntimeFailureSuperseded,
  isValidBindIp,
  parseEnvVarsInput,
  parseExtraArgsInput,
  type BindScopeKind,
  type ExitDiagnosis,
} from '../../localDiagnostics'
import { sha256Hex } from '../../sha256'
import { openTroubleshoot } from '../../troubleshoot'

import {
  useLocalWorkspaceBase,
  type LocalWorkspaceEmit,
  type LocalWorkspaceProps,
  type PythonEnvKind,
  type RedetectItem,
  type RuntimeMode,
} from './useLocalWorkspaceBase'

export function useLocalWorkspaceOperations(props: LocalWorkspaceProps, emit: LocalWorkspaceEmit) {
  const base = useLocalWorkspaceBase(props, emit)
  const {
    isUnmounted,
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
  } = base

  function inferPortOverride(item: LocalServiceStatus): PortOverrideCapability {
    if (item.port_override) return item.port_override
    const lp = item.service.launch_profile_json
    const downstream = ['BACKEND', 'FULLSTACK', 'AGENT'].includes(item.service.service_kind)
    if (lp.kind === 'package_script') {
      const cmd = (lp.script_command ?? '').trim()
      const tokens = cmd.split(/\s+/)
      const isKnown = tokens[0] === 'vite'
        || (tokens[0] === 'vue-cli-service' && tokens[1] === 'serve')
        || (tokens[0] === 'next' && tokens[1] === 'dev')
      if (isKnown && !/[&|;<>`]/.test(cmd)) {
        const hasExplicit = tokens.some(tok => tok === '--port' || tok === '-p' || tok.startsWith('--port=') || tok.startsWith('-p='))
        if (hasExplicit) {
          return { mode: 'UNSUPPORTED', supported: false, reason_code: 'PORT_FIXED_IN_SCRIPT', downstream_impact_hint: downstream }
        }
        const code = tokens[0] === 'vite' ? 'PORT_OVERRIDE_CLI_VITE' : tokens[0] === 'next' ? 'PORT_OVERRIDE_CLI_NEXT' : 'PORT_OVERRIDE_CLI_VUE_CLI'
        return { mode: 'CLI_FLAG', supported: true, reason_code: code, downstream_impact_hint: downstream }
      }
      return { mode: 'ENV_PORT', supported: true, reason_code: 'PORT_OVERRIDE_ENV_BEST_EFFORT', downstream_impact_hint: downstream }
    }
    const args = lp.args ?? []
    if (lp.executable.toLowerCase().startsWith('python') && args[0] === '-m' && args[1] === 'uvicorn') {
      return { mode: 'CLI_FLAG', supported: true, reason_code: 'PORT_OVERRIDE_CLI_UVICORN', downstream_impact_hint: downstream }
    }
    return { mode: 'ENV_PORT', supported: true, reason_code: 'PORT_OVERRIDE_ENV_BEST_EFFORT', downstream_impact_hint: downstream }
  }

  const formPortHint = computed(() => {
    if (svcForm.runtime_mode === 'uvicorn') return t('PORT_OVERRIDE_CLI_UVICORN')
    if (svcForm.runtime_mode === 'package_script') {
      const cmd = svcForm.script_command.trim()
      const tokens = cmd.split(/\s+/)
      const isKnown = tokens[0] === 'vite'
        || (tokens[0] === 'vue-cli-service' && tokens[1] === 'serve')
        || (tokens[0] === 'next' && tokens[1] === 'dev')
      if (isKnown && !/[&|;<>`]/.test(cmd)) {
        const hasExplicit = tokens.some(tok => tok === '--port' || tok === '-p' || tok.startsWith('--port=') || tok.startsWith('-p='))
        if (hasExplicit) return t('PORT_FIXED_IN_SCRIPT')
        if (tokens[0] === 'vite') return t('PORT_OVERRIDE_CLI_VITE')
        if (tokens[0] === 'next') return t('PORT_OVERRIDE_CLI_NEXT')
        return t('PORT_OVERRIDE_CLI_VUE_CLI')
      }
      return t('PORT_OVERRIDE_ENV_BEST_EFFORT')
    }
    return t('PORT_OVERRIDE_ENV_BEST_EFFORT')
  })

  function serviceBindAddress(service: DevelopmentService): string {
    return (service.launch_profile_json.bind_address || '127.0.0.1').trim() || '127.0.0.1'
  }

  function portStatusKey(bindAddress: string, port: number): string {
    return `${bindAddress}:${port}`
  }

  function portStatusFor(item: LocalServiceStatus): PortCheckEntry | undefined {
    const addr = serviceBindAddress(item.service)
    const port = item.service.launch_profile_json.port
    return portStatusByPort.value[portStatusKey(addr, port)] ?? portStatusByPort.value[String(port)]
  }

  const conflictPortInfo = computed<PortCheckEntry | null>(() => {
    const target = conflictTarget.value
    if (!target) return null
    return portStatusFor(target) ?? null
  })

  const conflictCapability = computed<PortOverrideCapability | null>(() =>
    conflictTarget.value ? inferPortOverride(conflictTarget.value) : null,
  )

  function portOwnerLabel(info?: PortCheckEntry | null): string {
    if (!info || info.available) return ''
    const proc = info.pid
      ? `${info.process_name ? `${info.process_name} · ` : ''}PID ${info.pid}`
      : ''
    if (info.owner_kind === 'MANAGED') {
      return proc ? `${t('Managed by AgentOpsFlow')} (${proc})` : t('Managed by AgentOpsFlow')
    }
    if (info.owner_kind === 'EXTERNAL') {
      return proc
        ? `${t('External process (platform will never terminate it)')} · ${proc}`
        : t('External process (platform will never terminate it)')
    }
    return t('Unknown process (permission restricted)')
  }

  function effectivePort(item: LocalServiceStatus): number {
    return item.latest_runtime?.port_lease?.port
      ?? item.latest_runtime?.target_port
      ?? item.service.launch_profile_json.port
  }

  async function checkPorts(extraPorts: number[] = [], targetBindAddress?: string) {
    await checkingPorts.run(async () => {
      const bindAddresses = targetBindAddress
        ? [targetBindAddress]
        : [...new Set(allItems.value.map(({ item }) => serviceBindAddress(item.service)))]
      const addressesToCheck = bindAddresses.length ? bindAddresses : ['127.0.0.1']
      const merged: Record<string, PortCheckEntry> = { ...portStatusByPort.value }
      for (const addr of addressesToCheck) {
        const cmds = await api.json<HostCommand[]>(
          `/local-workspace/projects/${encodeURIComponent(props.projectId)}/check-ports`,
          { method: 'POST', body: { bind_address: addr, ...(extraPorts.length ? { extra_ports: extraPorts } : {}) } },
        )
        for (const cmd of cmds) {
          let current = cmd
          const deadline = Date.now() + 10_000
          while (['PENDING', 'CLAIMED'].includes(current.status) && Date.now() < deadline) {
            await sleep(300)
            current = await api.json<HostCommand>(`/local-workspace/commands/${encodeURIComponent(cmd.id)}`)
          }
          const res = current.result_json as CheckPortsResult | null
          if (current.status === 'SUCCEEDED' && res?.ports) {
            const resultAddr = (res.bind_address || addr).trim() || addr
            for (const [portKey, entry] of Object.entries(res.ports)) {
              merged[portStatusKey(resultAddr, Number(portKey))] = entry
            }
          }
        }
      }
      portStatusByPort.value = merged
    })
  }

  async function openConflictResolver(item: LocalServiceStatus, refreshPorts = false) {
    conflictTarget.value = item
    const bindAddr = serviceBindAddress(item.service)
    if (refreshPorts || !portStatusFor(item)) {
      await checkPorts([], bindAddr).catch(() => {})
    }
    const info = portStatusFor(item)
    conflictCustomPort.value = info?.recommended_port ?? Math.min(65535, item.service.launch_profile_json.port + 1)
    acting.error.value = undefined
    conflictDialog.value = true
  }

  async function startOne(item: LocalServiceStatus, overridePort?: number) {
    const service = item.service
    const bindAddress = serviceBindAddress(service)
    const known = portStatusFor(item)
    if (overridePort === undefined && known && !known.available) {
      await openConflictResolver(item, false)
      return
    }
    busyServiceId.value = service.id
    startedInSessionIds.add(service.id)
    redetectFeedback.value = ''
    try {
      await acting.run(async () => {
        await ensureComposeDepsReadyBeforeStart(bindingForService(service.id))
        const body: Record<string, unknown> = { bind_address: bindAddress }
        if (overridePort !== undefined) body.override_port = overridePort
        await api.json<DevelopmentRuntime>(`/local-workspace/services/${encodeURIComponent(service.id)}/start`, {
          method: 'POST',
          idempotencyKey: freshKey('start'),
          body,
        })
        conflictDialog.value = false
        await load(true)
      })
      const err = acting.error.value
      if (err instanceof ApiError && ['PORT_LEASE_CONFLICT', 'PORT_IN_USE_EXTERNAL'].includes(err.code)) {
        await openConflictResolver(item, true)
        if (overridePort !== undefined) {
          acting.error.value = err
        }
      }
    } finally {
      busyServiceId.value = ''
    }
  }

  async function quickConfirmAndStart(item: LocalServiceStatus) {
    busyServiceId.value = item.service.id
    startedInSessionIds.add(item.service.id)
    redetectFeedback.value = ''
    try {
      await acting.run(async () => {
        await ensureComposeDepsReadyBeforeStart(bindingForService(item.service.id))
        const confirmed = await api.json<DevelopmentService>(
          `/local-workspace/services/${encodeURIComponent(item.service.id)}/confirm`,
          {
            method: 'POST',
            body: { version_no: item.service.version_no },
          },
        )
        const bindAddress = confirmed.launch_profile_json.bind_address || '127.0.0.1'
        await api.json<DevelopmentRuntime>(
          `/local-workspace/services/${encodeURIComponent(confirmed.id)}/start`,
          {
            method: 'POST',
            idempotencyKey: freshKey('quick-start'),
            body: { bind_address: bindAddress },
          },
        )
        await load(true)
      })
    } finally {
      busyServiceId.value = ''
    }
  }

  async function applyQuickFixProjectVenv(item: LocalServiceStatus, venvDir: string) {
    busyServiceId.value = item.service.id
    try {
      await acting.run(async () => {
        const nextProfile: LaunchProfile = {
          ...item.service.launch_profile_json,
          python_env: { kind: 'project_venv', relative_dir: venvDir },
        }
        const confirmed = await api.json<DevelopmentService>(
          `/local-workspace/services/${encodeURIComponent(item.service.id)}/confirm`,
          {
            method: 'POST',
            body: {
              version_no: item.service.version_no,
              launch_profile_json: nextProfile,
              health_probe_json: item.service.health_probe_json,
            },
          },
        )
        const bindAddress = confirmed.launch_profile_json.bind_address || '127.0.0.1'
        await api.json<DevelopmentRuntime>(
          `/local-workspace/services/${encodeURIComponent(confirmed.id)}/start`,
          {
            method: 'POST',
            idempotencyKey: freshKey('quick-fix-venv'),
            body: { bind_address: bindAddress },
          },
        )
        await load(true)
      })
    } finally {
      busyServiceId.value = ''
    }
  }

  async function runInspectBinding(binding: LocalBindingRuntime): Promise<InspectProjectResult> {
    const cmd = await api.json<HostCommand>(
      `/local-workspace/roots/${encodeURIComponent(binding.binding.authorized_root_id)}/discover`,
      {
        method: 'POST',
        body: { mode: 'inspect', relative_path: binding.binding.relative_path },
      },
    )
    let current = cmd
    const deadline = Date.now() + 25_000
    while (['PENDING', 'CLAIMED'].includes(current.status) && Date.now() < deadline) {
      await sleep(350)
      current = await api.json<HostCommand>(`/local-workspace/commands/${encodeURIComponent(cmd.id)}`)
    }
    if (current.status !== 'SUCCEEDED' || !current.result_json) {
      throw new ApiError(409, current.error_code ?? 'DISCOVERY_FAILED', current.error_code ?? 'Discovery did not succeed')
    }
    return current.result_json as unknown as InspectProjectResult
  }

  function launchSignature(lp: LaunchProfile | null | undefined): string {
    if (!lp) return ''
    if (lp.kind === 'package_script') return `pkg:${lp.executable ?? ''}:${lp.script_name ?? ''}`
    return `cmd:${lp.executable ?? ''}:${(lp.args ?? []).join(' ')}`
  }

  function matchDiscoveredServices(
    discoveredList: DiscoveredService[],
    existingList: DevelopmentService[],
  ): Array<DevelopmentService | undefined> {
    const matched: Array<DevelopmentService | undefined> = discoveredList.map(() => undefined)
    const claimed = new Set<string>()

    const claim = (idx: number, svc: DevelopmentService | undefined) => {
      if (!svc || claimed.has(svc.id)) return false
      matched[idx] = svc
      claimed.add(svc.id)
      return true
    }

    // Pass 1: exact service name match
    discoveredList.forEach((d, idx) => {
      claim(idx, existingList.find(s => !claimed.has(s.id) && s.name === d.name))
    })
    // Pass 2: exact service_kind + relative_root + launch signature match
    discoveredList.forEach((d, idx) => {
      if (matched[idx]) return
      const sig = launchSignature(d.launch_profile_json)
      if (!sig) return
      claim(
        idx,
        existingList.find(
          s =>
            !claimed.has(s.id)
            && s.service_kind === d.service_kind
            && s.relative_root === d.relative_root
            && launchSignature(s.launch_profile_json) === sig,
        ),
      )
    })
    // Pass 3: same service_kind + relative_root among remaining unclaimed services
    discoveredList.forEach((d, idx) => {
      if (matched[idx]) return
      claim(
        idx,
        existingList.find(
          s => !claimed.has(s.id) && s.service_kind === d.service_kind && s.relative_root === d.relative_root,
        ),
      )
    })
    // Pass 4: sole remaining unclaimed service of the same kind
    discoveredList.forEach((d, idx) => {
      if (matched[idx]) return
      const candidates = existingList.filter(s => !claimed.has(s.id) && s.service_kind === d.service_kind)
      if (candidates.length === 1) claim(idx, candidates[0])
    })

    return matched
  }

  function isRedetectRowLive(row: RedetectItem): boolean {
    if (!row.existing) return false
    const liveItem = allItems.value.find(entry => entry.item.service.id === row.existing!.id)?.item
    return liveItem ? isLive(liveItem.latest_runtime) : row.blockedLive
  }

  async function redetectWorkspace() {
    const binding = (workspace.value?.bindings ?? []).find(b => b.host_status === 'ONLINE' && !b.root_revoked_at)
    if (!binding) return
    await redetecting.run(async () => {
      const inspected = await runInspectBinding(binding)
      const proj = inspected.project
      const nextEvidence: Record<string, unknown> = {
        ...(binding.binding.local_stack_evidence_json ?? {}),
        languages: proj.languages,
        frameworks: proj.frameworks,
        package_managers: proj.package_managers,
        python_envs_detected: proj.python_envs_detected,
        external_dependencies: proj.external_dependencies,
        service_relations: proj.service_relations,
        ...(inspected.host_environments ? { host_environments: inspected.host_environments } : {}),
      }
      try {
        await api.json(`/local-workspace/bindings/${encodeURIComponent(binding.binding.id)}/evidence`, {
          method: 'PATCH',
          body: {
            version_no: binding.binding.version_no,
            discovery_digest: proj.discovery_digest,
            local_stack_evidence_json: nextEvidence,
          },
        })
        await load(true)
      } catch {
        // Evidence refresh is best-effort; still show re-detected services.
      }
      const latestBinding = workspace.value?.bindings.find(b => b.binding.id === binding.binding.id) ?? binding
      const existingList = latestBinding.services.map(s => s.service)
      const statusById = new Map(latestBinding.services.map(s => [s.service.id, s]))
      const discoveredServices = proj.services ?? []
      const matchedExisting = matchDiscoveredServices(discoveredServices, existingList)
      redetectResult.value = {
        binding: latestBinding,
        project: proj,
        hostEnvs: inspected.host_environments,
        items: discoveredServices.map((discovered, idx) => {
          const existing = matchedExisting[idx]
          const blockedLive = Boolean(existing && isLive(statusById.get(existing.id)?.latest_runtime ?? null))
          return {
            discovered,
            existing,
            selected: !blockedLive,
            blockedLive,
          }
        }),
      }
      applyingRedetect.error.value = undefined
      redetectDialog.value = true
    })
  }

  async function applyRedetectSelection(autoStart = false) {
    const res = redetectResult.value
    if (!res) return
    let mutated = false
    const appliedLabels: string[] = []
    const startCandidates: DevelopmentService[] = []
    await applyingRedetect.run(async () => {
      const updatedServiceIds = new Set<string>()
      try {
        for (const row of res.items) {
          if (!row.selected || isRedetectRowLive(row) || !row.discovered.launch_profile_json) continue
          const liveSvc = row.existing
            ? allItems.value.find(entry => entry.item.service.id === row.existing!.id)?.item.service
            : undefined
          const existing = liveSvc ?? row.existing
          const existingLp = existing?.launch_profile_json
          const detectedLp = row.discovered.launch_profile_json
          const preservedBind = existingLp?.bind_address
          const preservedExtraArgs = existingLp?.extra_args?.length ? [...existingLp.extra_args] : undefined
          const preservedEnvVars = existingLp?.env_vars && Object.keys(existingLp.env_vars).length
            ? { ...existingLp.env_vars }
            : undefined
          const preservedReload = detectedLp.kind !== 'package_script' && detectMode(detectedLp).mode === 'uvicorn' && existingLp?.reload ? true : undefined
          const nextProfile: LaunchProfile = {
            ...detectedLp,
            ...(preservedBind && preservedBind !== '127.0.0.1' ? { bind_address: preservedBind } : {}),
            ...(preservedExtraArgs ? { extra_args: preservedExtraArgs } : {}),
            ...(preservedEnvVars ? { env_vars: preservedEnvVars } : {}),
            ...(preservedReload ? { reload: true } : {}),
          }
          if (existing && !updatedServiceIds.has(existing.id)) {
            let current = existing
            const metaChanged =
              row.discovered.relative_root !== current.relative_root
              || row.discovered.service_kind !== current.service_kind
            if (metaChanged) {
              current = await api.json<DevelopmentService>(
                `/local-workspace/services/${encodeURIComponent(current.id)}`,
                {
                  method: 'PATCH',
                  body: {
                    version_no: current.version_no,
                    relative_root: row.discovered.relative_root,
                    service_kind: row.discovered.service_kind,
                  },
                },
              )
              row.existing = current
              mutated = true
            }
            const confirmed = await api.json<DevelopmentService>(
              `/local-workspace/services/${encodeURIComponent(current.id)}/confirm`,
              {
                method: 'POST',
                body: {
                  version_no: current.version_no,
                  launch_profile_json: nextProfile,
                  health_probe_json: row.discovered.health_probe_json ?? null,
                },
              },
            )
            row.existing = confirmed
            updatedServiceIds.add(confirmed.id)
            markServiceConfigUpdated(confirmed.id)
            appliedLabels.push(`${confirmed.name} :${nextProfile.port}`)
            startCandidates.push(confirmed)
            mutated = true
          } else {
            const created = await api.json<DevelopmentService>(
              `/local-workspace/bindings/${encodeURIComponent(res.binding.binding.id)}/services`,
              {
                method: 'POST',
                body: {
                  name: row.discovered.name,
                  service_kind: row.discovered.service_kind,
                  relative_root: row.discovered.relative_root,
                  launch_profile_json: nextProfile,
                  health_probe_json: row.discovered.health_probe_json ?? null,
                },
              },
            )
            const confirmed = await api.json<DevelopmentService>(
              `/local-workspace/services/${encodeURIComponent(created.id)}/confirm`,
              { method: 'POST', body: { version_no: created.version_no } },
            )
            row.existing = confirmed
            updatedServiceIds.add(confirmed.id)
            appliedLabels.push(`${confirmed.name} :${nextProfile.port}`)
            startCandidates.push(confirmed)
            mutated = true
          }
        }
        if (autoStart && startCandidates.length) {
          await ensureComposeDepsReadyBeforeStart(res.binding)
          for (const svc of startCandidates) {
            startedInSessionIds.add(svc.id)
            const bindAddress = svc.launch_profile_json?.bind_address || '127.0.0.1'
            await api.json<DevelopmentRuntime>(
              `/local-workspace/services/${encodeURIComponent(svc.id)}/start`,
              {
                method: 'POST',
                idempotencyKey: freshKey('redetect-start'),
                body: { bind_address: bindAddress },
              },
            )
          }
        }
        if (appliedLabels.length) {
          redetectFeedback.value = autoStart
            ? t('Applied detected config and started: {items}.').replace('{items}', appliedLabels.join(', '))
            : t('Updated service config ({items}). Previous errors cleared — click Start to run with the new config.').replace('{items}', appliedLabels.join(', '))
        }
        redetectDialog.value = false
      } finally {
        if (mutated) await load(true)
      }
    })
  }

  async function redetectSingleServiceInDialog() {
    const binding = workspace.value?.bindings.find(b => b.binding.id === targetBindingId.value)
      ?? workspace.value?.bindings[0]
    if (!binding) return
    await redetecting.run(async () => {
      const inspected = await runInspectBinding(binding)
      const target = editingService.value
      const found = (inspected.project.services ?? []).find(s => target && s.name === target.name)
        ?? (inspected.project.services ?? []).find(s => s.service_kind === svcForm.service_kind)
        ?? inspected.project.services?.[0]
      if (!found?.launch_profile_json) return
      const lp = found.launch_profile_json
      const parsed = detectMode(lp)
      svcForm.relative_root = found.relative_root
      svcForm.service_kind = found.service_kind
      svcForm.runtime_mode = parsed.mode
      svcForm.entrypoint = parsed.entrypoint
      svcForm.uvicorn_factory = parsed.uvicornFactory
      svcForm.uvicorn_reload = parsed.mode === 'uvicorn' ? (Boolean(lp.reload) || svcForm.uvicorn_reload) : false
      if (lp.kind === 'package_script') {
        const pm = lp.executable.toLowerCase()
        svcForm.package_manager = (['npm', 'pnpm', 'yarn'].includes(pm) ? pm : 'npm') as 'npm' | 'pnpm' | 'yarn'
        svcForm.script_name = lp.script_name ?? 'dev'
        svcForm.script_command = lp.script_command ?? 'vite'
      }
      svcForm.port = lp.port
      svcForm.python_env_kind = lp.python_env?.kind ?? 'host_default'
      svcForm.python_venv_dir = lp.python_env?.kind === 'project_venv' ? lp.python_env.relative_dir : '.venv'
      svcForm.external_venv_path = lp.python_env?.kind === 'external_venv' ? lp.python_env.venv_path : ''
      svcForm.conda_env_name = lp.python_env?.kind === 'conda' ? lp.python_env.env_name : (knownCondaEnvs.value[0] ?? '')
      svcForm.probe_kind = found.health_probe_json?.kind ?? 'TCP'
      svcForm.probe_path = found.health_probe_json?.path ?? '/health'
    })
  }

  async function startWithRecommendedPort() {
    const target = conflictTarget.value
    const rec = conflictPortInfo.value?.recommended_port
    if (!target || !rec) return
    await startOne(target, rec)
  }

  async function startWithCustomPort() {
    const target = conflictTarget.value
    const port = Number(conflictCustomPort.value)
    if (!target || !Number.isInteger(port) || port < 1 || port > 65535) return
    await startOne(target, port)
  }

  function editPermanentFromConflict() {
    const target = conflictTarget.value
    conflictDialog.value = false
    if (target) openConfigureService(target.service)
  }

  async function stopOne(runtime: DevelopmentRuntime, serviceId: string) {
    busyServiceId.value = serviceId
    try {
      await acting.run(async () => {
        await api.json<DevelopmentRuntime>(`/local-workspace/runtimes/${encodeURIComponent(runtime.id)}/stop`, {
          method: 'POST',
          idempotencyKey: freshKey('stop'),
          body: {},
        })
        await load(true)
      })
    } finally {
      busyServiceId.value = ''
    }
  }

  async function applyObservedPortAndRestart(item: LocalServiceStatus, observedPort: number) {
    if (!Number.isInteger(observedPort) || observedPort < 1 || observedPort > 65535) return
    busyServiceId.value = item.service.id
    try {
      await acting.run(async () => {
        const nextProfile: LaunchProfile = {
          ...item.service.launch_profile_json,
          port: observedPort,
        }
        const confirmed = await api.json<DevelopmentService>(
          `/local-workspace/services/${encodeURIComponent(item.service.id)}/confirm`,
          {
            method: 'POST',
            body: {
              version_no: item.service.version_no,
              launch_profile_json: nextProfile,
              health_probe_json: item.service.health_probe_json,
            },
          },
        )
        const bindAddress = serviceBindAddress(confirmed)
        await api.json<DevelopmentRuntime>(
          `/local-workspace/services/${encodeURIComponent(confirmed.id)}/start`,
          {
            method: 'POST',
            idempotencyKey: freshKey('use-observed-port'),
            body: { bind_address: bindAddress },
          },
        )
        await load(true)
      })
    } finally {
      busyServiceId.value = ''
    }
  }

  async function restartOne(item: LocalServiceStatus) {
    busyServiceId.value = item.service.id
    try {
      await acting.run(async () => {
        const rt = item.latest_runtime
        if (rt && isLive(rt)) {
          await api.json<DevelopmentRuntime>(`/local-workspace/runtimes/${encodeURIComponent(rt.id)}/stop`, {
            method: 'POST',
            idempotencyKey: freshKey('stop-before-restart'),
            body: {},
          })
          let stopped = false
          const deadline = Date.now() + 15_000
          while (Date.now() < deadline) {
            await sleep(400)
            const check = await api.json<DevelopmentRuntime>(`/local-workspace/runtimes/${encodeURIComponent(rt.id)}`)
            if (['STOPPED', 'EXITED', 'FAILED'].includes(check.status)) {
              stopped = true
              break
            }
          }
          if (!stopped) {
            await load(true)
            throw new ApiError(
              409,
              'RESTART_STOP_TIMEOUT',
              t('Service did not finish stopping within 15 seconds. Refresh to verify status before starting again.'),
            )
          }
        }
        const restartBody: Record<string, unknown> = {
          bind_address: serviceBindAddress(item.service),
        }
        if (rt?.is_temporary_port && rt.target_port) {
          restartBody.override_port = rt.target_port
        }
        await ensureComposeDepsReadyBeforeStart(bindingForService(item.service.id))
        await api.json<DevelopmentRuntime>(`/local-workspace/services/${encodeURIComponent(item.service.id)}/restart`, {
          method: 'POST',
          idempotencyKey: freshKey('restart'),
          body: restartBody,
        })
        await load(true)
      })
    } finally {
      busyServiceId.value = ''
    }
  }

  async function removeService(service: DevelopmentService) {
    busyServiceId.value = service.id
    startedInSessionIds.add(service.id)
    redetectFeedback.value = ''
    try {
      await acting.run(async () => {
        await api.request(`/local-workspace/services/${encodeURIComponent(service.id)}`, {
          method: 'DELETE',
        })
        await load(true)
      })
    } finally {
      busyServiceId.value = ''
    }
  }

  async function startAll() {
    await acting.run(async () => {
      try {
        const ensuredBindings = new Set<string>()
        for (const { binding, item } of allItems.value) {
          if (binding.host_status === 'ONLINE' && !binding.root_revoked_at && item.service.confirmed_at && !isLive(item.latest_runtime)) {
            if (!ensuredBindings.has(binding.binding.id)) {
              ensuredBindings.add(binding.binding.id)
              await ensureComposeDepsReadyBeforeStart(binding)
            }
            await api.json(`/local-workspace/services/${encodeURIComponent(item.service.id)}/start`, {
              method: 'POST',
              idempotencyKey: freshKey('start-all'),
              body: { bind_address: serviceBindAddress(item.service) },
            })
          }
        }
      } finally {
        await load(true)
      }
    })
  }

  async function stopAllIncludingDeps() {
    await stopAll()
    if (canStopComposeDeps.value) {
      await stopComposeDepsManual()
    }
  }

  async function stopAll() {
    await acting.run(async () => {
      for (const { item } of allItems.value) {
        if (item.latest_runtime && isLive(item.latest_runtime)) {
          await api.json(`/local-workspace/runtimes/${encodeURIComponent(item.latest_runtime.id)}/stop`, {
            method: 'POST',
            idempotencyKey: freshKey('stop-all'),
            body: {},
          })
        }
      }
      await load(true)
    })
  }

  function detectMode(lp: LaunchProfile): { mode: RuntimeMode; entrypoint: string; uvicornFactory: boolean } {
    if (lp.kind === 'package_script') {
      return { mode: 'package_script', entrypoint: lp.script_name ?? 'dev', uvicornFactory: false }
    }
    const args = lp.args ?? []
    if (lp.executable.toLowerCase().startsWith('node')) {
      return { mode: 'node_script', entrypoint: args[0] ?? 'index.js', uvicornFactory: false }
    }
    if (args[0] === '-m' && args[1] === 'uvicorn') {
      return { mode: 'uvicorn', entrypoint: args[2] ?? 'main:app', uvicornFactory: args[3] === '--factory' }
    }
    if (args[0] === '-m' && args.length === 2) {
      return { mode: 'python_module', entrypoint: args[1] ?? 'app', uvicornFactory: false }
    }
    return { mode: 'python_script', entrypoint: args[0] ?? 'main.py', uvicornFactory: false }
  }

  function buildPythonEnv(): PythonEnvSpec | undefined {
    if (svcForm.python_env_kind === 'host_default') return undefined
    if (svcForm.python_env_kind === 'uv') return { kind: 'uv' }
    if (svcForm.python_env_kind === 'project_venv') {
      return { kind: 'project_venv', relative_dir: svcForm.python_venv_dir.trim() || '.venv' }
    }
    if (svcForm.python_env_kind === 'external_venv') {
      return { kind: 'external_venv', venv_path: svcForm.external_venv_path.trim() }
    }
    return { kind: 'conda', env_name: svcForm.conda_env_name.trim() }
  }

  const canBrowseExternalVenv = computed(() => isDesktopRuntime())
  async function pickExternalVenvDir() {
    const picked = await desktopPickFolder()
    if (picked) svcForm.external_venv_path = picked
  }

  async function buildLaunchProfile(): Promise<LaunchProfile> {
    const bindAddr = resolvedFormBindAddress()
    const bindPatch = bindAddr && bindAddr !== '127.0.0.1' ? { bind_address: bindAddr } : {}
    const extraArgs = parseExtraArgsInput(svcForm.extra_args_text)
    const extraPatch = extraArgs.length ? { extra_args: extraArgs } : {}
    const { envVars } = parseEnvVarsInput(svcForm.env_vars_text)
    const envPatch = Object.keys(envVars).length ? { env_vars: envVars } : {}

    if (svcForm.runtime_mode === 'package_script') {
      const cmd = svcForm.script_command.trim()
      const sha = await sha256Hex(cmd)
      return {
        kind: 'package_script',
        executable: svcForm.package_manager,
        script_name: svcForm.script_name.trim() || 'dev',
        script_command: cmd,
        script_sha256: sha,
        port: Number(svcForm.port),
        shell: false,
        ...bindPatch,
        ...extraPatch,
        ...envPatch,
      }
    }
    const entry = svcForm.entrypoint.trim()
    if (svcForm.runtime_mode === 'node_script') {
      return {
        executable: 'node',
        args: [entry],
        port: Number(svcForm.port),
        shell: false,
        ...bindPatch,
        ...extraPatch,
        ...envPatch,
      }
    }
    const pyEnv = buildPythonEnv()
    if (svcForm.runtime_mode === 'uvicorn') {
      const uvArgs = svcForm.uvicorn_factory
        ? ['-m', 'uvicorn', entry, '--factory']
        : ['-m', 'uvicorn', entry]
      return {
        executable: 'python',
        args: uvArgs,
        port: Number(svcForm.port),
        shell: false,
        ...(pyEnv ? { python_env: pyEnv } : {}),
        ...(svcForm.uvicorn_reload ? { reload: true } : {}),
        ...bindPatch,
        ...extraPatch,
        ...envPatch,
      }
    }
    if (svcForm.runtime_mode === 'python_module') {
      return {
        executable: 'python',
        args: ['-m', entry],
        port: Number(svcForm.port),
        shell: false,
        ...(pyEnv ? { python_env: pyEnv } : {}),
        ...bindPatch,
        ...extraPatch,
        ...envPatch,
      }
    }
    return {
      executable: 'python',
      args: [entry],
      port: Number(svcForm.port),
      shell: false,
      ...(pyEnv ? { python_env: pyEnv } : {}),
      ...bindPatch,
      ...extraPatch,
      ...envPatch,
    }
  }

  function buildHealthProbe(): HealthProbeSpec | null {
    if (svcForm.probe_kind === 'NONE') return null
    return {
      kind: svcForm.probe_kind,
      path: svcForm.probe_kind === 'HTTP' ? (svcForm.probe_path.trim() || '/health') : null,
      interval_seconds: Number(svcForm.probe_interval),
      timeout_seconds: Number(svcForm.probe_timeout),
    }
  }

  function openCreateService() {
    editingService.value = undefined
    targetBindingId.value = workspace.value?.bindings[0]?.binding.id ?? ''
    const defaultProjectVenv = detectedProjectVenvs.value[0]
    Object.assign(svcForm, {
      name: '',
      service_kind: 'BACKEND',
      relative_root: '.',
      runtime_mode: 'python_script',
      entrypoint: 'main.py',
      uvicorn_factory: false,
      uvicorn_reload: false,
      python_env_kind: defaultProjectVenv?.kind === 'project_venv' ? 'project_venv' : 'host_default',
      python_venv_dir: defaultProjectVenv?.kind === 'project_venv' ? defaultProjectVenv.relative_dir : '.venv',
      external_venv_path: '',
      conda_env_name: knownCondaEnvs.value[0] ?? '',
      package_manager: 'npm',
      script_name: 'dev',
      script_command: 'vite',
      port: 8100,
      bind_scope: 'local' as BindScopeKind,
      tailscale_ip: knownTailscaleIps.value[0] ?? '',
      custom_bind_ip: '',
      extra_args_text: '',
      env_vars_text: '',
      probe_kind: 'TCP',
      probe_path: '/health',
      probe_interval: 5,
      probe_timeout: 2,
    })
    showAdvancedConfig.value = true
    saving.error.value = undefined
    serviceDialog.value = true
  }

  function openConfigureService(service: DevelopmentService) {
    editingService.value = service
    targetBindingId.value = service.binding_id
    const lp = service.launch_profile_json
    const parsed = detectMode(lp)
    const pyEnv = lp.python_env
    const classifiedBind = classifyBindAddress(lp.bind_address, knownTailscaleIps.value)
    Object.assign(svcForm, {
      name: service.name,
      service_kind: service.service_kind,
      relative_root: service.relative_root,
      runtime_mode: parsed.mode,
      entrypoint: parsed.entrypoint,
      uvicorn_factory: parsed.uvicornFactory,
      uvicorn_reload: Boolean(lp.reload),
      python_env_kind: pyEnv?.kind ?? 'host_default',
      python_venv_dir: pyEnv?.kind === 'project_venv' ? pyEnv.relative_dir : '.venv',
      external_venv_path: pyEnv?.kind === 'external_venv' ? pyEnv.venv_path : '',
      conda_env_name: pyEnv?.kind === 'conda' ? pyEnv.env_name : (knownCondaEnvs.value[0] ?? ''),
      package_manager: (lp.kind === 'package_script' && ['npm', 'pnpm', 'yarn'].includes(lp.executable) ? lp.executable : 'npm') as 'npm' | 'pnpm' | 'yarn',
      script_name: lp.script_name ?? 'dev',
      script_command: lp.script_command ?? 'vite',
      port: lp.port,
      bind_scope: classifiedBind.scope,
      tailscale_ip: classifiedBind.tailscaleIp,
      custom_bind_ip: classifiedBind.customIp,
      extra_args_text: formatExtraArgsInput(lp.extra_args),
      env_vars_text: formatEnvVarsInput(lp.env_vars),
      probe_kind: service.health_probe_json?.kind ?? 'NONE',
      probe_path: service.health_probe_json?.path ?? '/health',
      probe_interval: service.health_probe_json?.interval_seconds ?? 5,
      probe_timeout: service.health_probe_json?.timeout_seconds ?? 2,
    })
    showAdvancedConfig.value = false
    saving.error.value = undefined
    serviceDialog.value = true
  }

  function validateServiceFormBeforeSubmit(): void {
    if (!svcForm.name.trim()) {
      throw new ApiError(422, 'VALIDATION_ERROR', 'Service name is required')
    }
    const port = Number(svcForm.port)
    if (!Number.isInteger(port) || port < 1 || port > 65535) {
      throw new ApiError(422, 'INVALID_PORT', 'Expected a valid TCP port')
    }
    const bindAddr = resolvedFormBindAddress()
    if (!isValidBindIp(bindAddr)) {
      throw new ApiError(422, 'INVALID_ADDRESS', t('Invalid bind IP address. Enter a valid IPv4 or IPv6 address (e.g. 100.64.0.10 or 0.0.0.0).'))
    }
    const envParsed = parseEnvVarsInput(svcForm.env_vars_text)
    if (envParsed.invalidLine) {
      throw new ApiError(
        422,
        'INVALID_LAUNCH_PROFILE',
        t('Invalid environment variable line: {line}. Use KEY=VALUE format.').replace('{line}', envParsed.invalidLine),
      )
    }
    const extraArgs = parseExtraArgsInput(svcForm.extra_args_text)
    if (extraArgs.length > 16 || extraArgs.some(a => /[&|;<>`]/.test(a))) {
      throw new ApiError(
        422,
        'INVALID_LAUNCH_PROFILE',
        'Extra CLI arguments cannot contain control characters or shell metacharacters (& | ; < > `)',
      )
    }
    if (svcForm.runtime_mode === 'package_script') {
      if (!svcForm.script_command.trim()) {
        throw new ApiError(422, 'INVALID_LAUNCH_PROFILE', 'Package script command is required')
      }
      return
    }
    const entry = svcForm.entrypoint.trim()
    if (svcForm.runtime_mode === 'uvicorn') {
      const colonIdx = entry.indexOf(':')
      const mod = colonIdx >= 0 ? entry.slice(0, colonIdx) : ''
      const attr = colonIdx >= 0 ? entry.slice(colonIdx + 1) : ''
      const ident = /^[A-Za-z_][A-Za-z0-9_]*$/
      if (
        colonIdx <= 0
        || !mod.split('.').every(p => ident.test(p))
        || !attr.split('.').every(p => ident.test(p))
      ) {
        throw new ApiError(422, 'INVALID_LAUNCH_PROFILE', "Uvicorn entrypoint must be in 'module:app' format (e.g. app.main:app)")
      }
    } else if (svcForm.runtime_mode === 'python_module') {
      const ident = /^[A-Za-z_][A-Za-z0-9_]*$/
      if (!entry || !entry.split('.').every(p => ident.test(p))) {
        throw new ApiError(
          422,
          'INVALID_LAUNCH_PROFILE',
          'Python module entrypoint must be a valid dotted module name (e.g. my_package)',
        )
      }
    } else if (svcForm.runtime_mode === 'python_script') {
      if (!entry || !entry.endsWith('.py')) {
        throw new ApiError(422, 'INVALID_LAUNCH_PROFILE', 'Script entrypoint must be a relative file path matching the selected runtime')
      }
    } else if (svcForm.runtime_mode === 'node_script') {
      if (!entry || !/\.(js|mjs|cjs)$/i.test(entry)) {
        throw new ApiError(422, 'INVALID_LAUNCH_PROFILE', 'Script entrypoint must be a relative file path matching the selected runtime')
      }
    }
    if (svcForm.runtime_mode === 'python_script' || svcForm.runtime_mode === 'python_module' || svcForm.runtime_mode === 'uvicorn') {
      if (svcForm.python_env_kind === 'external_venv') {
        const venvPath = svcForm.external_venv_path.trim()
        if (!venvPath) {
          throw new ApiError(422, 'INVALID_LAUNCH_PROFILE', 'External virtualenv path is required')
        }
        const isWinAbs = /^[A-Za-z]:[\\/].+/.test(venvPath)
        const isPosixAbs = venvPath.startsWith('/') && !venvPath.startsWith('//') && venvPath.length > 1
        const hasDotDot = venvPath.split(/[\\/]+/).includes('..')
        if ((!isWinAbs && !isPosixAbs) || venvPath.startsWith('\\\\') || hasDotDot) {
          throw new ApiError(
            422,
            'INVALID_LAUNCH_PROFILE',
            "External virtualenv path must be an absolute local directory path without '..'",
          )
        }
      } else if (svcForm.python_env_kind === 'conda') {
        const condaEnv = svcForm.conda_env_name.trim()
        if (!condaEnv) {
          throw new ApiError(422, 'INVALID_LAUNCH_PROFILE', 'Conda environment name is required')
        }
        if (!/^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(condaEnv)) {
          throw new ApiError(
            422,
            'INVALID_LAUNCH_PROFILE',
            'Conda environment name must start with a letter or digit and contain only letters, digits, dots, underscores, or hyphens',
          )
        }
      } else if (svcForm.python_env_kind === 'project_venv') {
        const rel = svcForm.python_venv_dir.trim()
        if (!rel || rel === '.') {
          throw new ApiError(
            422,
            'INVALID_LAUNCH_PROFILE',
            'Project virtualenv directory must be a safe relative subdirectory (e.g. .venv)',
          )
        }
      }
    }
  }

  function saveAndConfirmService() {
    return saving.run(async () => {
      validateServiceFormBeforeSubmit()
      const launch_profile_json = await buildLaunchProfile()
      const health_probe_json = buildHealthProbe()
      if (editingService.value) {
        let current = editingService.value
        const metaChanged =
          svcForm.name.trim() !== current.name ||
          svcForm.service_kind !== current.service_kind ||
          (svcForm.relative_root.trim() || '.') !== current.relative_root
        if (metaChanged) {
          current = await api.json<DevelopmentService>(
            `/local-workspace/services/${encodeURIComponent(current.id)}`,
            {
              method: 'PATCH',
              body: {
                version_no: current.version_no,
                name: svcForm.name.trim(),
                service_kind: svcForm.service_kind,
                relative_root: svcForm.relative_root.trim() || '.',
              },
            },
          )
        }
        await api.json<DevelopmentService>(
          `/local-workspace/services/${encodeURIComponent(current.id)}/confirm`,
          {
            method: 'POST',
            body: {
              version_no: current.version_no,
              launch_profile_json,
              health_probe_json,
            },
          },
        )
        markServiceConfigUpdated(current.id)
      } else if (targetBindingId.value) {
        const created = await api.json<DevelopmentService>(
          `/local-workspace/bindings/${encodeURIComponent(targetBindingId.value)}/services`,
          {
            method: 'POST',
            body: {
              name: svcForm.name.trim(),
              service_kind: svcForm.service_kind,
              relative_root: svcForm.relative_root.trim() || '.',
              launch_profile_json,
              health_probe_json,
            },
          },
        )
        await api.json<DevelopmentService>(
          `/local-workspace/services/${encodeURIComponent(created.id)}/confirm`,
          { method: 'POST', body: { version_no: created.version_no } },
        )
      }
      serviceDialog.value = false
      await load(true)
    })
  }

  function openForceRelease(binding: LocalBindingRuntime, item: LocalServiceStatus) {
    const rt = item.latest_runtime
    if (!rt || rt.status !== 'UNKNOWN') return
    acting.error.value = undefined
    forceReleaseTarget.value = { binding, item, runtime: rt }
    forceReleaseDraft.reason = ''
    forceReleaseDraft.confirmed = false
    forceReleaseOpen.value = true
  }

  const forceReleaseReasonTooShort = computed(() => {
    const trimmed = forceReleaseDraft.reason.trim()
    return trimmed.length > 0 && trimmed.length < 3
  })

  const canSubmitForceRelease = computed(
    () =>
      Boolean(forceReleaseTarget.value)
      && forceReleaseDraft.confirmed
      && !forceReleaseReasonTooShort.value
      && !acting.busy.value,
  )

  function submitForceRelease() {
    const target = forceReleaseTarget.value
    if (!target || !forceReleaseDraft.confirmed || forceReleaseReasonTooShort.value) return
    const reason = forceReleaseDraft.reason.trim()
    busyServiceId.value = target.item.service.id
    return acting.run(async () => {
      const body: RuntimeForceReleaseRequest = {
        version_no: target.runtime.version_no,
        ...(reason ? { reason } : {}),
      }
      await api.json<DevelopmentRuntime>(
        `/local-workspace/runtimes/${encodeURIComponent(target.runtime.id)}/force-release`,
        {
          method: 'POST',
          body,
        },
      )
      forceReleaseOpen.value = false
      forceReleaseTarget.value = null
      await load(true)
    }).finally(() => {
      busyServiceId.value = ''
    })
  }

  function handleToolbarCommand(cmd: string) {
    if (cmd === 'redetect' && canRedetect.value && !redetecting.busy.value) {
      void redetectWorkspace()
    } else if (cmd === 'check-ports' && !checkingPorts.busy.value) {
      void checkPorts()
    } else if (cmd === 'stop-all-with-deps' && (canStopAny.value || canStopComposeDeps.value) && !acting.busy.value && !depsActing.busy.value) {
      void stopAllIncludingDeps()
    } else if (cmd === 'add-service' && !props.isArchived && workspace.value?.bindings.length) {
      openCreateService()
    } else if (cmd === 'project-context') {
      contextOpen.value = true
    } else if (cmd === 'unbind' && workspace.value?.bindings.length && !canStopAny.value && !acting.busy.value) {
      unbinding.value = workspace.value.bindings[0]
    }
  }

  function confirmUnbind() {
    if (!unbinding.value) return
    return acting.run(async () => {
      await api.request(
        `/local-workspace/bindings/${encodeURIComponent(unbinding.value!.binding.id)}`,
        { method: 'DELETE' },
      )
      unbinding.value = null
      await load(true)
    })
  }

  return {
    ...base,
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
  }
}
