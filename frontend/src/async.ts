import { ref, shallowRef } from 'vue'
import { ApiError } from './api'

export function useAction() {
  const busy = ref(false)
  const error = shallowRef<ApiError>()
  async function run<T>(action: () => Promise<T>): Promise<T | undefined> {
    if (busy.value) return
    busy.value = true
    error.value = undefined
    try { return await action() } catch (cause) {
      error.value = cause instanceof ApiError
        ? cause
        : new ApiError(0, 'CLIENT_ERROR', cause instanceof Error ? cause.message : typeof cause === 'string' ? cause : '')
    } finally { busy.value = false }
  }
  return { busy, error, run }
}
export function parseParameters(value: string): Record<string, unknown> {
  try {
    const parsed: unknown = JSON.parse(value || '{}')
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) return parsed as Record<string, unknown>
  } catch { /* The form reports a localized validation error below. */ }
  throw new ApiError(0, 'INVALID_JSON', '')
}