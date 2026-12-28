import { ApiError } from './api'
import type { AuthorizedRoot } from './contracts'
import {
  desktopPickFolder,
  desktopRegisterHostRoot,
  desktopUnregisterHostRoot,
} from './desktop'

interface JsonApiClient {
  json<T>(path: string, options?: { method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'; body?: unknown }): Promise<T>
}

export interface AuthorizeHostRootResult {
  root: AuthorizedRoot
  key: string
  label: string
  localPath?: string
  autoRegistered: boolean
}

export function folderBaseName(folderPath: string): string {
  const cleaned = folderPath.trim().replace(/[\\/]+$/, '')
  if (!cleaned) return ''
  const parts = cleaned.split(/[\\/]/)
  return parts[parts.length - 1] || cleaned
}

export function slugifyRootKey(name: string): string {
  const slug = name
    .toLowerCase()
    .replace(/[^a-z0-9._-]+/g, '-')
    .replace(/^[^a-z0-9]+/, '')
    .replace(/-+$/, '')
    .slice(0, 64)
  return slug || 'local-root'
}

export function deriveUniqueRootKey(
  labelOrPath: string,
  existingRoots: readonly Pick<AuthorizedRoot, 'opaque_root_key'>[],
): string {
  const taken = new Set(existingRoots.map(r => r.opaque_root_key.toLowerCase()))
  const base = slugifyRootKey(labelOrPath)
  if (!taken.has(base.toLowerCase())) return base
  let suffix = 2
  while (suffix < 10_000) {
    const tail = `-${suffix}`
    const candidate = `${base.slice(0, 128 - tail.length)}${tail}`
    if (!taken.has(candidate.toLowerCase())) return candidate
    suffix += 1
  }
  return `${base.slice(0, 110)}-${Date.now().toString(36)}`
}

export function normalizeDesktopRootError(cause: unknown): ApiError {
  if (cause instanceof ApiError) return cause
  const raw = cause instanceof Error
    ? cause.message
    : typeof cause === 'string'
      ? cause
      : ''
  if (/UNSAFE_ROOT/.test(raw)) {
    return new ApiError(422, 'UNSAFE_ROOT', '')
  }
  if (/UNSAFE_PATH/.test(raw)) {
    return new ApiError(422, 'UNSAFE_PATH', '')
  }
  if (/State directory in use/i.test(raw)) {
    return new ApiError(409, 'HOSTD_LOCKED', '')
  }
  if (/Root already exists/i.test(raw)) {
    return new ApiError(409, 'ROOT_KEY_CONFLICT', '')
  }
  if (/Invalid opaque root key/i.test(raw)) {
    return new ApiError(422, 'INVALID_ROOT_KEY', '')
  }
  const summary = raw
    .split(/\r?\n/)
    .map(line => line.trim())
    .filter(line => line && !line.startsWith('File ') && !line.startsWith('Traceback') && !line.startsWith('[PYI-'))
    .pop() ?? raw.trim()
  return new ApiError(0, 'DESKTOP_HOST_ERROR', summary)
}

export async function authorizeHostRoot(options: {
  api: JsonApiClient
  hostId: string
  label: string
  key: string
  localPath?: string
  isBuiltInDesktop: boolean
}): Promise<AuthorizeHostRootResult> {
  const key = options.key.trim()
  const label = options.label.trim()
  const localPath = options.localPath?.trim() ?? ''

  let registeredOnHostd = false
  if (localPath && options.isBuiltInDesktop) {
    try {
      const reg = await desktopRegisterHostRoot(key, localPath)
      registeredOnHostd = Boolean(reg)
    } catch (cause) {
      throw normalizeDesktopRootError(cause)
    }
  }

  try {
    const root = await options.api.json<AuthorizedRoot>(
      `/local-workspace/hosts/${encodeURIComponent(options.hostId)}/roots`,
      {
        method: 'POST',
        body: { opaque_root_key: key, display_label: label },
      },
    )
    return {
      root,
      key,
      label,
      localPath: localPath || undefined,
      autoRegistered: registeredOnHostd,
    }
  } catch (cause) {
    if (registeredOnHostd) {
      try {
        await desktopUnregisterHostRoot(key)
      } catch {
        // Best-effort rollback: preserve the original Control Plane error.
      }
    }
    throw normalizeDesktopRootError(cause)
  }
}

export async function pickAndAuthorizeDesktopFolder(options: {
  api: JsonApiClient
  hostId: string
  existingRoots: readonly Pick<AuthorizedRoot, 'opaque_root_key'>[]
  isBuiltInDesktop: boolean
}): Promise<AuthorizeHostRootResult | null> {
  let picked: string | null
  try {
    picked = await desktopPickFolder()
  } catch (cause) {
    throw normalizeDesktopRootError(cause)
  }
  if (!picked) return null
  const label = folderBaseName(picked) || picked.trim()
  const key = deriveUniqueRootKey(label, options.existingRoots)
  return await authorizeHostRoot({
    api: options.api,
    hostId: options.hostId,
    label,
    key,
    localPath: picked,
    isBuiltInDesktop: options.isBuiltInDesktop,
  })
}
