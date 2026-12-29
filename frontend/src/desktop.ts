/**
 * Zero-port Tauri 2 Desktop IPC transport & native desktop capability bridge.
 *
 * When running inside the AgentOpsFlow Tauri Desktop App (`window.__TAURI__.core.invoke`),
 * all `/api/v1/*` requests and SSE streams route over local Windows Named Pipe / Linux UDS
 * with ZERO TCP ports bound. In standard Web / Docker mode, every helper cleanly no-ops so
 * the browser build remains 100% unchanged.
 */

export interface DesktopStatus {
  pipe_path: string
  data_dir: string
  workspace_id: string | null
  host_id: string | null
  hostd_running: boolean
  sidecar_mode: 'bundled' | 'dev'
  http_url: string | null
  ci_stack_running: boolean
  cd_agent_running?: boolean
  desktop_exe: string | null
}

export interface DesktopRegisterRootResult {
  key: string
  path: string
  hostd_restarted: boolean
}

export type DesktopCdAgentStatus = 'RUNNING' | 'STARTING' | 'STOPPED' | 'UNAVAILABLE'

export interface DesktopCiPreflightStatus {
  docker_installed: boolean
  docker_version: string | null
  docker_running: boolean
  docker_desktop_exe: string | null
  winget_available: boolean
  ci_stack_running: boolean
  jenkins_healthy: boolean
  jenkins_url: string
  cd_agent_running?: boolean
  cd_profile_active?: boolean
  cd_agent_name?: string
  cd_agent_status?: DesktopCdAgentStatus
  state: 'NO_DOCKER' | 'DOCKER_STOPPED' | 'READY_TO_START' | 'RUNNING_UNHEALTHY' | 'RUNNING_HEALTHY'
  detail: string
}

export interface DesktopCiStackResult {
  running: boolean
  healthy: boolean
  auto_configured: boolean
  jenkins_url: string
  cd_agent_running?: boolean
  cd_profile_active?: boolean
  cd_agent_name?: string
  cd_agent_status?: DesktopCdAgentStatus
  message: string
}

export interface DesktopBootstrapSession {
  workspace_id: string
  access_token: string
  expires_at: string
}

export type DesktopBootstrapOutcome =
  | { ok: true; session: DesktopBootstrapSession }
  | {
      ok: false
      reason: 'UNAVAILABLE' | 'CUSTOM_PASSWORD_ACTIVE' | 'RATE_LIMITED' | 'TRANSPORT_ERROR'
      message: string
    }

export interface DesktopInstallMcpResult {
  client: string
  config_path: string
  pipe_path: string
}

interface TauriCoreApi {
  invoke<T = unknown>(cmd: string, args?: Record<string, unknown>): Promise<T>
}

interface TauriEventApi {
  listen<T = unknown>(
    event: string,
    handler: (event: { payload: T }) => void,
  ): Promise<() => void>
}

interface TauriGlobal {
  core?: TauriCoreApi
  event?: TauriEventApi
}

declare global {
  interface Window {
    __TAURI__?: TauriGlobal
  }
}

interface DesktopIpcResponse {
  status: number
  headers: Record<string, string>
  body_b64: string
}

interface DesktopSseEventPayload {
  type: 'headers' | 'chunk' | 'end' | 'error'
  status?: number
  headers?: Record<string, string>
  data_b64?: string
  message?: string
}

function getTauri(): TauriGlobal | null {
  if (typeof window === 'undefined') return null
  const g = window.__TAURI__
  return g?.core?.invoke ? g : null
}

export function isDesktopRuntime(): boolean {
  return getTauri() !== null
}

function bytesToBase64(bytes: Uint8Array): string {
  let binary = ''
  const chunkSize = 0x8000
  for (let i = 0; i < bytes.length; i += chunkSize) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunkSize))
  }
  return btoa(binary)
}

function base64ToBytes(b64: string): Uint8Array {
  if (!b64) return new Uint8Array(0)
  const binary = atob(b64)
  const out = new Uint8Array(binary.length)
  for (let i = 0; i < binary.length; i++) {
    out[i] = binary.charCodeAt(i)
  }
  return out
}

export async function desktopFetch(
  fullPath: string,
  init: {
    method?: string
    headers: Headers
    body?: string | Uint8Array
    signal?: AbortSignal
  },
): Promise<Response> {
  const tauri = getTauri()
  if (!tauri?.core) {
    throw new Error('Desktop runtime unavailable')
  }
  const headerMap: Record<string, string> = {}
  init.headers.forEach((value, key) => {
    headerMap[key] = value
  })
  const method = (init.method ?? 'GET').toUpperCase()
  const accept = init.headers.get('Accept') ?? ''

  if (accept.includes('text/event-stream') && tauri.event?.listen) {
    return desktopSseFetch(tauri, fullPath, method, headerMap, init.signal)
  }

  const bodyB64 = init.body instanceof Uint8Array
    ? bytesToBase64(init.body)
    : init.body
      ? bytesToBase64(new TextEncoder().encode(init.body))
      : ''
  const resp = await tauri.core.invoke<DesktopIpcResponse>('desktop_api_request', {
    method,
    path: fullPath,
    headers: headerMap,
    bodyB64,
  })
  const raw = base64ToBytes(resp.body_b64)
  const responseBody: ArrayBuffer | null =
    resp.status === 204 || resp.status === 304
      ? null
      : (raw.buffer.slice(raw.byteOffset, raw.byteOffset + raw.byteLength) as ArrayBuffer)
  return new Response(responseBody, {
    status: resp.status,
    headers: resp.headers,
  })
}

async function desktopSseFetch(
  tauri: TauriGlobal,
  fullPath: string,
  method: string,
  headers: Record<string, string>,
  signal?: AbortSignal,
): Promise<Response> {
  const streamId = `s-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`
  let unlisten: (() => void) | null = null
  let closed = false

  const cleanup = () => {
    if (closed) return
    closed = true
    if (unlisten) {
      try {
        unlisten()
      } catch {
        /* ignore */
      }
      unlisten = null
    }
    void tauri.core?.invoke('desktop_sse_close', { streamId }).catch(() => {})
  }

  return await new Promise<Response>((resolve, reject) => {
    let streamController: ReadableStreamDefaultController<Uint8Array> | null = null
    let resolved = false

    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        streamController = controller
      },
      cancel() {
        cleanup()
      },
    })

    const onAbort = () => {
      cleanup()
      try {
        streamController?.close()
      } catch {
        /* ignore */
      }
      if (!resolved) {
        resolved = true
        reject(new DOMException('Aborted', 'AbortError'))
      }
    }
    if (signal?.aborted) {
      onAbort()
      return
    }
    signal?.addEventListener('abort', onAbort, { once: true })

    void tauri.event!
      .listen<DesktopSseEventPayload>(`aof-sse-${streamId}`, (ev) => {
        const msg = ev.payload
        if (!msg) return
        if (msg.type === 'headers' && !resolved) {
          resolved = true
          const status = msg.status ?? 200
          const responseBody = status === 204 || status === 304 ? null : body
          resolve(
            new Response(responseBody, {
              status,
              headers: msg.headers ?? { 'content-type': 'text/event-stream' },
            }),
          )
          if (responseBody === null) {
            cleanup()
          }
          return
        }
        if (msg.type === 'chunk' && msg.data_b64) {
          try {
            streamController?.enqueue(base64ToBytes(msg.data_b64))
          } catch {
            cleanup()
          }
          return
        }
        if (msg.type === 'end') {
          try {
            streamController?.close()
          } catch {
            /* ignore */
          }
          cleanup()
          return
        }
        if (msg.type === 'error') {
          const err = new Error(msg.message || 'Desktop SSE stream error')
          if (!resolved) {
            resolved = true
            reject(err)
          } else {
            try {
              streamController?.error(err)
            } catch {
              /* ignore */
            }
          }
          cleanup()
        }
      })
      .then((fn) => {
        if (closed) {
          try {
            fn()
          } catch {
            /* ignore */
          }
          return
        }
        unlisten = fn
        return tauri.core!.invoke('desktop_sse_open', {
          streamId,
          method,
          path: fullPath,
          headers,
        })
      })
      .catch((err) => {
        cleanup()
        if (!resolved) {
          resolved = true
          reject(err)
        }
      })
  })
}

export async function desktopBootstrapSessionDetailed(): Promise<DesktopBootstrapOutcome> {
  const tauri = getTauri()
  if (!tauri?.core) {
    return { ok: false, reason: 'UNAVAILABLE', message: 'Desktop runtime unavailable' }
  }
  try {
    const session = await tauri.core.invoke<DesktopBootstrapSession | null>('desktop_bootstrap_session')
    if (session?.access_token && session.workspace_id) {
      setDesktopCustomPasswordHint(false)
      return { ok: true, session }
    }
    return { ok: false, reason: 'TRANSPORT_ERROR', message: 'Desktop session response was empty' }
  } catch (cause) {
    const message = cause instanceof Error ? cause.message : typeof cause === 'string' ? cause : String(cause ?? '')
    if (/\b401\b/.test(message)) {
      setDesktopCustomPasswordHint(true)
      return { ok: false, reason: 'CUSTOM_PASSWORD_ACTIVE', message }
    }
    if (/\b429\b/.test(message)) {
      return { ok: false, reason: 'RATE_LIMITED', message }
    }
    return { ok: false, reason: 'TRANSPORT_ERROR', message }
  }
}

export async function desktopBootstrapSession(): Promise<DesktopBootstrapSession | null> {
  const outcome = await desktopBootstrapSessionDetailed()
  return outcome.ok ? outcome.session : null
}

export async function desktopEnsureHostdReady(
  auth?: { accessToken?: string; workspaceId?: string },
): Promise<string | null> {
  const tauri = getTauri()
  if (!tauri?.core) return null
  try {
    return await tauri.core.invoke<string>('desktop_ensure_hostd_ready', {
      accessToken: auth?.accessToken ?? null,
      workspaceId: auth?.workspaceId ?? null,
    })
  } catch {
    return null
  }
}

export async function desktopListenCiStackChanged(
  handler: (running: boolean) => void,
): Promise<(() => void) | null> {
  const tauri = getTauri()
  if (!tauri?.event?.listen) return null
  try {
    return await tauri.event.listen<{ running?: boolean }>('aof-ci-stack-changed', (ev) => {
      handler(Boolean(ev.payload?.running))
    })
  } catch {
    return null
  }
}

export async function desktopGetStatus(): Promise<DesktopStatus | null> {
  const tauri = getTauri()
  if (!tauri?.core) return null
  try {
    return await tauri.core.invoke<DesktopStatus>('desktop_get_status')
  } catch {
    return null
  }
}

export async function desktopCiPreflight(): Promise<DesktopCiPreflightStatus | null> {
  const tauri = getTauri()
  if (!tauri?.core) return null
  return await tauri.core.invoke<DesktopCiPreflightStatus>('desktop_ci_preflight')
}

export async function desktopControlCiStack(
  action: 'start' | 'stop' | 'restart' | 'status',
  auth?: { accessToken?: string; workspaceId?: string; enableCd?: boolean | null },
): Promise<DesktopCiStackResult | null> {
  const tauri = getTauri()
  if (!tauri?.core) return null
  return await tauri.core.invoke<DesktopCiStackResult>('desktop_control_ci_stack', {
    action,
    accessToken: auth?.accessToken ?? null,
    workspaceId: auth?.workspaceId ?? null,
    enableCd: auth?.enableCd ?? null,
  })
}

export async function desktopLaunchDockerDesktop(): Promise<string | null> {
  const tauri = getTauri()
  if (!tauri?.core) return null
  return await tauri.core.invoke<string>('desktop_launch_docker_desktop')
}

export async function desktopInstallDockerWinget(): Promise<string | null> {
  const tauri = getTauri()
  if (!tauri?.core) return null
  return await tauri.core.invoke<string>('desktop_install_docker_winget')
}

export async function desktopOpenDockerDownload(): Promise<string | null> {
  const tauri = getTauri()
  if (!tauri?.core) return null
  return await tauri.core.invoke<string>('desktop_open_docker_download')
}

export async function desktopInstallMcpConfig(
  client: 'antigravity' | 'claude' | 'cursor',
  token: string,
): Promise<DesktopInstallMcpResult | null> {
  const tauri = getTauri()
  if (!tauri?.core) return null
  return await tauri.core.invoke<DesktopInstallMcpResult>('desktop_install_mcp_config', {
    client,
    token,
  })
}

export async function desktopPickFolder(): Promise<string | null> {
  const tauri = getTauri()
  if (!tauri?.core) return null
  return await tauri.core.invoke<string | null>('desktop_pick_folder')
}

export async function desktopRegisterHostRoot(
  key: string,
  path: string,
): Promise<DesktopRegisterRootResult | null> {
  const tauri = getTauri()
  if (!tauri?.core) return null
  return await tauri.core.invoke<DesktopRegisterRootResult>('desktop_register_host_root', {
    key,
    path,
  })
}

export async function desktopUnregisterHostRoot(
  key: string,
): Promise<DesktopRegisterRootResult | null> {
  const tauri = getTauri()
  if (!tauri?.core) return null
  return await tauri.core.invoke<DesktopRegisterRootResult>('desktop_unregister_host_root', {
    key,
  })
}

const DESKTOP_AUTO_LOGIN_KEY = 'aof.desktop.auto_login'
const DESKTOP_PASSWORDLESS_SESSION_KEY = 'aof.desktop.passwordless_session'
const DESKTOP_MANUAL_SIGNOUT_KEY = 'aof.desktop.manual_signout'
const DESKTOP_CUSTOM_PASSWORD_KEY = 'aof.desktop.custom_password'
const LOGIN_REMEMBER_USER_KEY = 'aof.login.remember_username'
const LOGIN_SAVED_USER_KEY = 'aof.login.saved_username'

export function getDesktopPasswordlessSession(): boolean {
  try {
    return sessionStorage.getItem(DESKTOP_PASSWORDLESS_SESSION_KEY) === '1'
  } catch {
    return false
  }
}

export async function desktopSetTrayLocale(locale: 'zh-CN' | 'en-US'): Promise<void> {
  const tauri = getTauri()
  if (!tauri?.core?.invoke) return
  try {
    await tauri.core.invoke('desktop_set_tray_locale', { locale })
  } catch {
    /* ignore in mock/older runtimes */
  }
}

export function setDesktopPasswordlessSession(active: boolean): void {
  try {
    if (active) sessionStorage.setItem(DESKTOP_PASSWORDLESS_SESSION_KEY, '1')
    else sessionStorage.removeItem(DESKTOP_PASSWORDLESS_SESSION_KEY)
  } catch {
    /* ignore storage errors */
  }
}

export function canSilentlyRefreshDesktopSession(): boolean {
  if (!isDesktopRuntime()) return false
  try {
    if (sessionStorage.getItem(DESKTOP_MANUAL_SIGNOUT_KEY) === '1') return false
  } catch {
    /* ignore storage errors */
  }
  return getDesktopAutoLogin() || getDesktopPasswordlessSession()
}

export function getDesktopCustomPasswordHint(): boolean {
  try {
    return localStorage.getItem(DESKTOP_CUSTOM_PASSWORD_KEY) === '1'
  } catch {
    return false
  }
}

export function setDesktopCustomPasswordHint(active: boolean): void {
  try {
    if (active) localStorage.setItem(DESKTOP_CUSTOM_PASSWORD_KEY, '1')
    else localStorage.removeItem(DESKTOP_CUSTOM_PASSWORD_KEY)
  } catch {
    /* ignore storage errors */
  }
}

export function getDesktopAutoLogin(): boolean {
  try {
    return localStorage.getItem(DESKTOP_AUTO_LOGIN_KEY) === '1'
  } catch {
    return false
  }
}

export function setDesktopAutoLogin(enabled: boolean): void {
  try {
    if (enabled) localStorage.setItem(DESKTOP_AUTO_LOGIN_KEY, '1')
    else localStorage.removeItem(DESKTOP_AUTO_LOGIN_KEY)
  } catch {
    /* ignore storage errors */
  }
}

export function getSavedLoginUsername(): { remember: boolean; username: string } {
  try {
    const remember = localStorage.getItem(LOGIN_REMEMBER_USER_KEY) === '1'
    const username = remember ? (localStorage.getItem(LOGIN_SAVED_USER_KEY) ?? '') : ''
    return { remember, username }
  } catch {
    return { remember: false, username: '' }
  }
}

export function saveLoginUsername(remember: boolean, username: string): void {
  try {
    if (remember && username.trim()) {
      localStorage.setItem(LOGIN_REMEMBER_USER_KEY, '1')
      localStorage.setItem(LOGIN_SAVED_USER_KEY, username.trim())
    } else {
      localStorage.removeItem(LOGIN_REMEMBER_USER_KEY)
      localStorage.removeItem(LOGIN_SAVED_USER_KEY)
    }
  } catch {
    /* ignore storage errors */
  }
}
