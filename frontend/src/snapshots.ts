import { ApiError, type useApi } from './api'
import {
  formatBytes,
  projectPath,
  type CaptureLocalSnapshotResponse,
  type HostCommand,
  type Page,
  type SourceSnapshot,
} from './contracts'
import { isDesktopRuntime } from './desktop'
import { t, time } from './i18n'

type ApiClient = ReturnType<typeof useApi>

/** Max raw archive size for single-frame base64 Desktop IPC uploads (< 16 MiB frame cap). */
export const DESKTOP_DIRECT_UPLOAD_MAX_BYTES = 11 * 1024 * 1024

export async function listProjectSnapshots(
  api: ApiClient,
  projectId: string,
  signal?: AbortSignal,
): Promise<SourceSnapshot[]> {
  const res = await api.json<Partial<Page<SourceSnapshot>>>(
    `${projectPath(projectId)}/snapshots?page=1&page_size=50`,
    { signal },
  )
  return Array.isArray(res?.items) ? res.items : []
}

export async function uploadProjectSnapshot(
  api: ApiClient,
  projectId: string,
  file: File,
  options: { label?: string; idempotencyKey?: string; signal?: AbortSignal } = {},
): Promise<SourceSnapshot> {
  if (isDesktopRuntime() && file.size > DESKTOP_DIRECT_UPLOAD_MAX_BYTES) {
    throw new ApiError(
      413,
      'DESKTOP_UPLOAD_TOO_LARGE',
      'Archive exceeds Desktop direct upload limit (11 MiB). Use Capture Local Snapshot (aof-hostd 4 MiB chunked upload, up to 50 MiB).',
    )
  }
  const form = new FormData()
  form.append('file', file, file.name)
  const trimmedLabel = options.label?.trim()
  if (trimmedLabel) form.append('label', trimmedLabel)
  const qs = trimmedLabel ? `?label=${encodeURIComponent(trimmedLabel)}` : ''
  return await api.json<SourceSnapshot>(
    `${projectPath(projectId)}/snapshots/upload${qs}`,
    {
      method: 'POST',
      body: form,
      idempotencyKey: options.idempotencyKey ?? crypto.randomUUID(),
      signal: options.signal,
    },
  )
}

function sleep(ms: number) {
  return new Promise(resolve => setTimeout(resolve, ms))
}

export async function captureLocalProjectSnapshot(
  api: ApiClient,
  projectId: string,
  options: {
    bindingId?: string | null
    label?: string
    idempotencyKey?: string
    pollIntervalMs?: number
    timeoutMs?: number
    signal?: AbortSignal
  } = {},
): Promise<SourceSnapshot> {
  const body: Record<string, unknown> = {}
  if (options.bindingId) body.binding_id = options.bindingId
  if (options.label?.trim()) body.label = options.label.trim()
  const accepted = await api.json<CaptureLocalSnapshotResponse>(
    `${projectPath(projectId)}/snapshots/capture-local`,
    {
      method: 'POST',
      body,
      idempotencyKey: options.idempotencyKey ?? crypto.randomUUID(),
      signal: options.signal,
    },
  )
  const pollMs = options.pollIntervalMs ?? 400
  const deadline = Date.now() + (options.timeoutMs ?? 60_000)
  let command: HostCommand | null = null
  while (Date.now() < deadline) {
    if (options.signal?.aborted) throw new DOMException('Aborted', 'AbortError')
    command = await api.json<HostCommand>(
      `/local-workspace/commands/${encodeURIComponent(accepted.command_id)}`,
      { signal: options.signal },
    )
    if (!['PENDING', 'CLAIMED'].includes(command.status)) break
    await sleep(pollMs)
  }
  if (!command || command.status !== 'SUCCEEDED') {
    const code = command?.error_code || (command && ['PENDING', 'CLAIMED'].includes(command.status) ? 'SNAPSHOT_CAPTURE_TIMEOUT' : 'SNAPSHOT_CAPTURE_FAILED')
    throw new ApiError(422, code, command?.error_code ?? '')
  }
  const result = command.result_json as { snapshot_id?: string } | null
  const snapshots = await listProjectSnapshots(api, projectId, options.signal)
  const matched = (result?.snapshot_id && snapshots.find(item => item.id === result.snapshot_id)) || snapshots[0]
  if (!matched) {
    throw new ApiError(404, 'SNAPSHOT_NOT_FOUND', 'Captured snapshot was not found')
  }
  return matched
}

export function snapshotShortLabel(snapshot: SourceSnapshot): string {
  const sha = snapshot.content_sha256.slice(0, 8)
  const base = `snap ${sha} · ${snapshot.file_count} ${t('files')} · ${formatBytes(snapshot.size_bytes)}`
  return snapshot.label ? `${base} · ${snapshot.label}` : base
}

export function snapshotOptionLabel(snapshot: SourceSnapshot): string {
  return `${snapshotShortLabel(snapshot)} · ${time(snapshot.created_at)}`
}
