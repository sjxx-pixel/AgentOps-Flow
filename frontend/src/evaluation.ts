import { watch, shallowRef, ref, type WatchSource } from 'vue'
import { ApiError } from './api'
import type { EngineVersionSource, EvalRun, Measurements } from './contracts'
import { number } from './i18n'

export const datasetPath = (id: string) => '/datasets/' + encodeURIComponent(id)
export const evaluationPath = (id: string) => '/evaluations/' + encodeURIComponent(id)
export const evalRunPath = (id: string) => '/eval-runs/' + encodeURIComponent(id)

export interface EvalEngineChip {
  provider: string
  version: string | null
  versionSource?: EngineVersionSource
  status?: string
  label: string
}

export function evalEngineChips(run?: Pick<EvalRun, 'evaluator_type' | 'engines_json' | 'engine_versions_json'> | null): EvalEngineChip[] {
  if (!run) return []
  if (Array.isArray(run.engines_json) && run.engines_json.length) {
    return run.engines_json.map(item => ({
      provider: item.provider,
      version: item.version || null,
      versionSource: item.version_source,
      status: item.status,
      label: item.version ? `${item.provider}@${item.version}` : item.provider,
    }))
  }
  const versions = run.engine_versions_json
  if (versions && Object.keys(versions).length) {
    return Object.entries(versions).map(([provider, version]) => ({
      provider,
      version: version || null,
      label: version ? `${provider}@${version}` : provider,
    }))
  }
  const fallback = (run.evaluator_type ?? '').split('+').map(part => part.trim()).filter(Boolean)
  return fallback.map(provider => ({ provider, version: null, label: provider }))
}

export function engineFingerprint(run?: Pick<EvalRun, 'evaluator_type' | 'engines_json' | 'engine_versions_json'> | null): string {
  const chips = evalEngineChips(run)
  return chips.length ? chips.map(chip => chip.label).join(' + ') : (run?.evaluator_type || '—')
}

export function safeExternalUrl(raw?: string | null): string | null {
  if (!raw || typeof raw !== 'string') return null
  const trimmed = raw.trim()
  if (!trimmed) return null
  try {
    const parsed = new URL(trimmed)
    return parsed.protocol === 'http:' || parsed.protocol === 'https:' ? parsed.toString() : null
  } catch {
    return null
  }
}

export function parseDatasetCases(text: string): Record<string, unknown>[] {
  const source = text.trim()
  try {
    if (!source) throw new Error()
    let cases: unknown
    try {
      const parsed = JSON.parse(source)
      cases = Array.isArray(parsed) ? parsed
        : parsed && typeof parsed.version_tag === 'string' && Array.isArray(parsed.cases) ? parsed.cases : [parsed]
    } catch {
      cases = source.split(/\r?\n/).filter(line => line.trim()).map(line => JSON.parse(line))
    }
    if (Array.isArray(cases) && cases.every(item => item && typeof item === 'object' && !Array.isArray(item))) return cases
  } catch { /* The import dialog presents the validation error. */ }
  throw new ApiError(0, 'INVALID_CASES', '')
}

export function metricSummary(metrics: Measurements | null) {
  return Object.entries(metrics ?? {}).map(([key, value]) => key + ' ' + number(value)).join(' · ') || '—'
}

export function caseCanBePromoted(status: string) {
  return status === 'FAIL' || status === 'ERROR'
}

export function useLatest<T, K>(
  source: WatchSource<K>,
  load: (key: K, signal: AbortSignal) => Promise<T>,
  options?: { keepPrevious?: boolean | ((next: K, previous: K | undefined) => boolean) },
) {
  const data = shallowRef<T>()
  const error = shallowRef<ApiError>()
  const busy = ref(false)
  watch(source, async (key, previous, cleanup) => {
    const controller = new AbortController()
    cleanup(() => controller.abort())
    const keep = options?.keepPrevious
    if (!(typeof keep === 'function' ? keep(key, previous) : keep)) data.value = undefined
    error.value = undefined
    busy.value = true
    try {
      const response = await load(key, controller.signal)
      if (!controller.signal.aborted) data.value = response
    } catch (cause) {
      if (!controller.signal.aborted) error.value = cause as ApiError
    } finally {
      if (!controller.signal.aborted) busy.value = false
    }
  }, { immediate: true })
  return { data, error, busy }
}

export function useIdempotencyKey() {
  let pending: { payload: string; key: string } | undefined
  return {
    forBody(body: object) {
      const payload = JSON.stringify(body)
      if (pending?.payload !== payload) pending = { payload, key: crypto.randomUUID() }
      return pending.key
    },
    clear() { pending = undefined },
  }
}
