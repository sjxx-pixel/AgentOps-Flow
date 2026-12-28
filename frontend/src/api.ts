import type { Page } from './contracts'
import {
  canSilentlyRefreshDesktopSession,
  desktopBootstrapSessionDetailed,
  desktopFetch,
  isDesktopRuntime,
  setDesktopAutoLogin,
  setDesktopPasswordlessSession,
} from './desktop'
import { useSession } from './session'

export class ApiError extends Error {
  constructor(public status: number, public code: string, message: string,
    public correlationId?: string, public details?: Record<string, unknown>) {
    super(message)
  }
}

interface Options {
  method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'
  body?: unknown
  workspace?: string
  public?: boolean
  idempotencyKey?: string
  signal?: AbortSignal
  accept?: string
}

const SLIDING_REFRESH_WINDOW_MS = 10 * 60 * 1000

let unauthorizedHandler: (() => void) | null = null
let inflightDesktopRefresh: Promise<boolean> | null = null
let inflightSlidingRefresh: Promise<boolean> | null = null

export function setUnauthorizedHandler(handler: (() => void) | null) {
  unauthorizedHandler = handler
}

export async function refreshDesktopSession(session: ReturnType<typeof useSession>): Promise<boolean> {
  if (inflightDesktopRefresh) return inflightDesktopRefresh
  inflightDesktopRefresh = (async () => {
    const outcome = await desktopBootstrapSessionDetailed()
    if (outcome.ok) {
      session.start(outcome.session.access_token, outcome.session.workspace_id, outcome.session.expires_at)
      setDesktopPasswordlessSession(true)
      return true
    }
    if (outcome.reason === 'CUSTOM_PASSWORD_ACTIVE') {
      setDesktopAutoLogin(false)
      setDesktopPasswordlessSession(false)
    }
    return false
  })().finally(() => {
    inflightDesktopRefresh = null
  })
  return inflightDesktopRefresh
}

async function refreshSlidingSession(session: ReturnType<typeof useSession>): Promise<boolean> {
  if (inflightSlidingRefresh) return inflightSlidingRefresh
  if (!session.token || !session.workspace) return false
  inflightSlidingRefresh = (async () => {
    try {
      const headers = new Headers({
        Accept: 'application/json',
        Authorization: 'Bearer ' + session.token,
        'X-Workspace-Id': session.workspace,
      })
      const resp = isDesktopRuntime()
        ? await desktopFetch('/api/v1/auth/refresh', { method: 'POST', headers })
        : await fetch('/api/v1/auth/refresh', { method: 'POST', headers })
      if (!resp.ok) return false
      const grant = await resp.json().catch(() => null) as { access_token?: string; expires_at?: string } | null
      if (grant?.access_token && grant?.expires_at) {
        session.start(grant.access_token, session.workspace, grant.expires_at)
        return true
      }
      return false
    } catch {
      return false
    }
  })().finally(() => {
    inflightSlidingRefresh = null
  })
  return inflightSlidingRefresh
}

export function useApi() {
  const session = useSession()
  async function request(path: string, options: Options = {}, retrying = false): Promise<Response> {
    const hadSessionToken = !options.public && Boolean(session.token)
    if (hadSessionToken && path !== '/auth/refresh') {
      const expiryMs = Date.parse(session.expiresAt)
      if (!session.authenticated()) {
        if (!retrying && canSilentlyRefreshDesktopSession()) {
          await refreshDesktopSession(session)
        }
      } else if (Number.isFinite(expiryMs) && expiryMs - Date.now() < SLIDING_REFRESH_WINDOW_MS) {
        if (canSilentlyRefreshDesktopSession()) {
          void refreshDesktopSession(session)
        } else {
          void refreshSlidingSession(session)
        }
      }
    }
    const headers = new Headers({ Accept: options.accept ?? 'application/json' })
    const sentSessionToken = !options.public && Boolean(session.token)
    if (sentSessionToken) headers.set('Authorization', 'Bearer ' + session.token)
    const workspace = options.workspace ?? (options.public ? '' : session.workspace)
    if (workspace) headers.set('X-Workspace-Id', workspace)
    if (options.idempotencyKey) headers.set('Idempotency-Key', options.idempotencyKey)
    const isFormData = typeof FormData !== 'undefined' && options.body instanceof FormData
    if (options.body !== undefined && !isFormData) headers.set('Content-Type', 'application/json')
    let response: Response
    try {
      if (isDesktopRuntime()) {
        let payload: string | Uint8Array | undefined
        if (isFormData) {
          const encoded = new Response(options.body as FormData)
          const contentType = encoded.headers.get('content-type')
          if (contentType) headers.set('Content-Type', contentType)
          payload = new Uint8Array(await encoded.arrayBuffer())
        } else if (options.body !== undefined) {
          payload = JSON.stringify(options.body)
        }
        response = await desktopFetch('/api/v1' + path, {
          method: options.method, headers, body: payload, signal: options.signal,
        })
      } else {
        const payload = isFormData ? (options.body as FormData) : JSON.stringify(options.body)
        response = await fetch('/api/v1' + path, {
          method: options.method, headers, body: payload, signal: options.signal,
        })
      }
    } catch (error) {
      if (options.signal?.aborted) throw error
      throw new ApiError(0, 'NETWORK_ERROR', '')
    }
    if (!response.ok) {
      const envelope = await response.json().catch(() => null)
      const error = envelope?.error
      const isWrongCurrentPassword =
        response.status === 401
        && path === '/auth/password'
        && error?.message === 'Current password is incorrect'
      if (response.status === 401 && !options.public && !isWrongCurrentPassword) {
        if (!retrying && canSilentlyRefreshDesktopSession()) {
          const refreshed = await refreshDesktopSession(session)
          if (refreshed) {
            return request(path, options, true)
          }
        }
        if (sentSessionToken) {
          session.end()
          unauthorizedHandler?.()
        }
      }
      throw new ApiError(response.status, error?.code ?? 'HTTP_' + response.status,
        error?.message ?? '', error?.correlation_id ?? response.headers.get('X-Correlation-Id') ?? undefined, error?.details)
    }
    return response
  }
  async function json<T>(path: string, options?: Options): Promise<T> {
    return (await request(path, options)).json()
  }
  async function all<T>(path: string, signal?: AbortSignal): Promise<T[]> {
    const items: T[] = []
    for (let page = 1; ; page++) {
      const query = new URLSearchParams({ page: String(page), page_size: '100' })
      const result = await json<Page<T>>(path + (path.includes('?') ? '&' : '?') + query, { signal })
      items.push(...result.items)
      if (!result.items.length || items.length >= result.total) return items
    }
  }
  return { request, json, all }
}