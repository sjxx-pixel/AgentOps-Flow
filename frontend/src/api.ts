import type { Page } from './contracts'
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
export function useApi() {
  const session = useSession()
  async function request(path: string, options: Options = {}) {
    const headers = new Headers({ Accept: options.accept ?? 'application/json' })
    if (!options.public && session.token) headers.set('Authorization', 'Bearer ' + session.token)
    const workspace = options.workspace ?? (options.public ? '' : session.workspace)
    if (workspace) headers.set('X-Workspace-Id', workspace)
    if (options.idempotencyKey) headers.set('Idempotency-Key', options.idempotencyKey)
    if (options.body !== undefined) headers.set('Content-Type', 'application/json')
    let response: Response
    try {
      response = await fetch('/api/v1' + path, {
        method: options.method, headers, body: JSON.stringify(options.body), signal: options.signal,
      })
    } catch (error) {
      if (options.signal?.aborted) throw error
      throw new ApiError(0, 'NETWORK_ERROR', '')
    }
    if (!response.ok) {
      const envelope = await response.json().catch(() => null)
      const error = envelope?.error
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