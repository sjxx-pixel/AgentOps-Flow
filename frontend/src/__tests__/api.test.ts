import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useApi } from '../api'
import { useSession } from '../session'

beforeEach(() => {
  sessionStorage.clear()
  setActivePinia(createPinia())
  useSession().start('test-token', 'workspace-a', '2099-01-01T00:00:00Z')
})
afterEach(() => vi.unstubAllGlobals())

describe('API transport', () => {
  it('adds auth, workspace, and command idempotency headers', async () => {
    const fetcher = vi.fn(async (_: string, _options: RequestInit) => Response.json({ id: 'run-a' }))
    vi.stubGlobal('fetch', fetcher)
    await expect(useApi().json('/projects/project-a/runs', {
      method: 'POST', body: { blueprint_id: 'revision-a' }, idempotencyKey: 'operation-a',
    })).resolves.toEqual({ id: 'run-a' })
    const [path, options] = fetcher.mock.calls[0]
    const headers = new Headers(options.headers)
    expect(path).toBe('/api/v1/projects/project-a/runs')
    expect(headers.get('Authorization')).toBe('Bearer test-token')
    expect(headers.get('X-Workspace-Id')).toBe('workspace-a')
    expect(headers.get('Idempotency-Key')).toBe('operation-a')
    expect(headers.get('Content-Type')).toBe('application/json')
  })

  it('sends auth on streaming fetch and normalizes the structured error', async () => {
    const fetcher = vi.fn(async (_: string, _options: RequestInit) => Response.json({
      error: { code: 'OFFSET_EXPIRED', message: 'Cursor unavailable', correlation_id: 'correlation-a', details: { earliest_offset: 7 } },
    }, { status: 410 }))
    vi.stubGlobal('fetch', fetcher)
    await expect(useApi().request('/runs/run-a/logs/stream?offset=2', { accept: 'text/event-stream' })).rejects.toMatchObject({
      status: 410, code: 'OFFSET_EXPIRED', message: 'Cursor unavailable', correlationId: 'correlation-a',
      details: { earliest_offset: 7 },
    })
    const headers = new Headers(fetcher.mock.calls[0][1].headers)
    expect(headers.get('Accept')).toBe('text/event-stream')
    expect(headers.get('Authorization')).toBe('Bearer test-token')
    expect(headers.get('X-Workspace-Id')).toBe('workspace-a')
    expect(headers.has('Idempotency-Key')).toBe(false)
  })

  it('uses the chosen login workspace without attaching an existing token', async () => {
    const fetcher = vi.fn(async (_: string, _options: RequestInit) => Response.json({}))
    vi.stubGlobal('fetch', fetcher)
    const api = useApi()
    await api.json('/auth/bootstrap-context', { public: true })
    await api.json('/auth/login', { public: true, workspace: 'workspace-b', method: 'POST', body: {} })
    const bootstrap = new Headers(fetcher.mock.calls[0][1].headers)
    const login = new Headers(fetcher.mock.calls[1][1].headers)
    expect(bootstrap.has('X-Workspace-Id')).toBe(false)
    expect(login.has('Authorization')).toBe(false)
    expect(login.get('X-Workspace-Id')).toBe('workspace-b')
  })
})