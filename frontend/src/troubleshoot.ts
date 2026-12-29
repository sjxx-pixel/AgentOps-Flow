/** Global reactive state for the unified Root-Cause & Troubleshooting Guide dialog. */

import { ref } from 'vue'
import type { ErrorQuickAction } from './errorGuidance'

export type TroubleshootSource =
  | 'local_runtime'
  | 'pipeline'
  | 'deployment'
  | 'knowledge'
  | 'snapshot'
  | 'api'
  | 'other'

export interface TroubleshootPayload {
  key?: string
  title: string
  detail?: string
  code?: string
  correlationId?: string
  cause: string
  steps: string[]
  copyCommands?: string[]
  quickAction?: ErrorQuickAction
  source?: TroubleshootSource
  projectId?: string
  context?: Record<string, unknown>
  logLines?: string[]
  canAiDiagnose?: boolean
}

export const troubleshootOpen = ref(false)
export const troubleshootPayload = ref<TroubleshootPayload | null>(null)
let lastAutoOpenedKey = ''

function computeKey(payload: TroubleshootPayload): string {
  if (payload.key) return payload.key
  return [
    payload.source ?? 'api',
    payload.code ?? '',
    payload.title,
    payload.detail ?? '',
    payload.correlationId ?? '',
  ].join('|')
}

export function openTroubleshoot(
  payload: TroubleshootPayload,
  options?: { auto?: boolean },
): void {
  const key = computeKey(payload)
  if (options?.auto) {
    if (key === lastAutoOpenedKey) return
    lastAutoOpenedKey = key
  }
  troubleshootPayload.value = { ...payload, key }
  troubleshootOpen.value = true
}

export function closeTroubleshoot(): void {
  troubleshootOpen.value = false
}

export function resetTroubleshootDedup(): void {
  lastAutoOpenedKey = ''
}
