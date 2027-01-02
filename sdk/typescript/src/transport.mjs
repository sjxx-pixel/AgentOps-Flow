import crypto from 'node:crypto'
import fs from 'node:fs'
import net from 'node:net'
import os from 'node:os'
import path from 'node:path'

import { toDatasetCaseWire } from './canonical.mjs'

const MAX_IPC_FRAME_BYTES = 16 * 1024 * 1024
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

export function isLoopbackHost(hostname) {
  if (!hostname) return false
  const clean = hostname.trim().toLowerCase().replace(/^\[|\]$/g, '')
  return clean === '127.0.0.1' || clean === 'localhost' || clean === '::1' || clean.startsWith('127.')
}

function defaultDesktopDataDir() {
  if (process.env.AOF_DESKTOP_DATA_DIR?.trim()) {
    return path.resolve(process.env.AOF_DESKTOP_DATA_DIR.trim())
  }
  if (process.platform === 'win32') {
    const localApp = process.env.LOCALAPPDATA || path.join(os.homedir(), 'AppData', 'Local')
    return path.join(localApp, 'AgentOpsFlow')
  }
  const xdg = process.env.XDG_DATA_HOME || path.join(os.homedir(), '.local', 'share')
  return path.join(xdg, 'agentopsflow')
}

export function resolveDefaultPipePath() {
  const envPipe = (process.env.AOF_DESKTOP_PIPE || '').trim()
  if (envPipe && envPipe !== 'auto') return envPipe
  const base = defaultDesktopDataDir()
  for (const candidate of [
    path.join(base, 'runtime', 'desktop_runtime.json'),
    path.join(base, 'desktop_runtime.json'),
  ]) {
    try {
      const doc = JSON.parse(fs.readFileSync(candidate, 'utf8'))
      if (doc && typeof doc.pipe === 'string' && doc.pipe.trim()) return doc.pipe.trim()
    } catch {
      // ignore missing runtime file
    }
  }
  const user = process.env.USERNAME || process.env.USER || os.userInfo().username || 'local'
  const digest = crypto.createHash('sha256').update(`agentopsflow:${user.toLowerCase()}`, 'utf8').digest('hex').slice(0, 12)
  if (process.platform === 'win32') {
    return `\\\\.\\pipe\\agentopsflow-${digest}`
  }
  const rtDir = process.env.XDG_RUNTIME_DIR
    ? path.join(process.env.XDG_RUNTIME_DIR, 'agentopsflow')
    : path.join(base, 'run')
  return path.join(rtDir, `aof-${digest}.sock`)
}

export function ipcRequest(pipePath, method, apiPath, headers, bodyBuf, timeoutMs = 30000) {
  const frameJson = Buffer.from(
    JSON.stringify({
      method: method.toUpperCase(),
      path: apiPath,
      headers,
      body_b64: bodyBuf && bodyBuf.length ? bodyBuf.toString('base64') : '',
      stream: false,
    }),
    'utf8',
  )
  if (frameJson.length > MAX_IPC_FRAME_BYTES) {
    return Promise.reject(new Error('Outgoing IPC frame exceeds 16 MiB'))
  }
  const headerBuf = Buffer.alloc(4)
  headerBuf.writeUInt32BE(frameJson.length, 0)
  const packet = Buffer.concat([headerBuf, frameJson])

  return new Promise((resolve, reject) => {
    let settled = false
    let acc = Buffer.alloc(0)
    const sock = net.createConnection(pipePath)
    sock.setTimeout(timeoutMs)

    const finishErr = (err) => {
      if (!settled) {
        settled = true
        sock.destroy()
        reject(err)
      }
    }

    sock.on('connect', () => {
      sock.write(packet)
    })
    sock.on('timeout', () => finishErr(new Error(`IPC request timed out (${timeoutMs}ms)`)))
    sock.on('error', finishErr)
    sock.on('data', (chunk) => {
      acc = Buffer.concat([acc, chunk])
      if (acc.length >= 4) {
        const respLen = acc.readUInt32BE(0)
        if (respLen > MAX_IPC_FRAME_BYTES) {
          finishErr(new Error('IPC response frame exceeds 16 MiB'))
          return
        }
        if (acc.length >= 4 + respLen && !settled) {
          settled = true
          sock.end()
          try {
            const parsed = JSON.parse(acc.subarray(4, 4 + respLen).toString('utf8'))
            const status = Number(parsed.status ?? 500)
            const respBytes = parsed.body_b64 ? Buffer.from(parsed.body_b64, 'base64') : Buffer.alloc(0)
            resolve({ status, body: respBytes })
          } catch (err) {
            reject(err)
          }
        }
      }
    })
    sock.on('close', () => {
      if (!settled) {
        finishErr(new Error('IPC connection closed before response frame completed'))
      }
    })
  })
}

export class ControlPlaneClient {
  constructor(options = {}) {
    this.timeoutMs = options.timeoutMs ?? 30000
    this.token = (
      options.token ||
      process.env.AOF_API_TOKEN ||
      process.env.AOF_MCP_TOKEN ||
      ''
    ).trim()
    this.workspaceId = (options.workspaceId || process.env.AOF_WORKSPACE_ID || '').trim() || null
    const allowRemote = Boolean(options.allowRemote)

    const rawPipe = (options.pipe || '').trim()
    const rawUrl = (options.apiUrl || '').trim()
    if (rawPipe) {
      this.pipe = rawPipe === 'auto' ? resolveDefaultPipePath() : rawPipe
      this.apiUrl = null
    } else if (rawUrl) {
      this.pipe = null
      this.apiUrl = ControlPlaneClient.validateApiUrl(rawUrl, allowRemote)
    } else if (process.env.AOF_DESKTOP_PIPE?.trim()) {
      const ep = process.env.AOF_DESKTOP_PIPE.trim()
      this.pipe = ep === 'auto' ? resolveDefaultPipePath() : ep
      this.apiUrl = null
    } else if (process.env.AOF_API_URL?.trim()) {
      this.pipe = null
      this.apiUrl = ControlPlaneClient.validateApiUrl(process.env.AOF_API_URL.trim(), allowRemote)
    } else {
      this.pipe = null
      this.apiUrl = 'http://127.0.0.1:18000'
    }
  }

  static validateApiUrl(rawUrl, allowRemote) {
    let clean = rawUrl.replace(/\/+$/, '')
    if (clean.endsWith('/api/v1')) clean = clean.slice(0, -'/api/v1'.length)
    const parsed = new URL(clean)
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
      throw new Error('apiUrl must use http:// or https://')
    }
    if (!allowRemote && !isLoopbackHost(parsed.hostname)) {
      throw new Error(
        'ControlPlaneClient restricts apiUrl to loopback (127.0.0.1 / localhost / ::1) by default; pass allowRemote: true or --allow-remote-control-plane to opt in',
      )
    }
    return clean
  }

  async request(method, apiPath, { bodyObj = undefined, extraHeaders = {}, requireWorkspace = true } = {}) {
    if (requireWorkspace && !this.workspaceId) {
      await this.discoverWorkspaceId()
    }
    const headers = { Accept: 'application/json', ...extraHeaders }
    if (this.token) headers.Authorization = `Bearer ${this.token}`
    if (this.workspaceId) headers['X-Workspace-Id'] = this.workspaceId

    let bodyBuf = Buffer.alloc(0)
    if (bodyObj !== undefined) {
      headers['Content-Type'] = 'application/json'
      bodyBuf = Buffer.from(JSON.stringify(bodyObj), 'utf8')
    }

    const fullPath = `/api/v1${apiPath}`
    let status
    let respText
    if (this.pipe) {
      const out = await ipcRequest(this.pipe, method, fullPath, headers, bodyBuf, this.timeoutMs)
      status = out.status
      respText = out.body.toString('utf8')
    } else {
      const resp = await fetch(`${this.apiUrl}${fullPath}`, {
        method: method.toUpperCase(),
        headers,
        body: method.toUpperCase() === 'GET' ? undefined : bodyBuf,
        signal: AbortSignal.timeout(this.timeoutMs),
      })
      status = resp.status
      respText = await resp.text()
    }

    const doc = respText.trim() ? JSON.parse(respText) : {}
    if (status >= 400) {
      const code = doc?.error?.code || 'HTTP_ERROR'
      const msg = doc?.error?.message || respText
      throw new Error(`[${status} ${code}] ${msg}`)
    }
    return doc
  }

  async discoverWorkspaceId() {
    const doc = await this.request('GET', '/auth/bootstrap-context', { requireWorkspace: false })
    if (!doc?.single_workspace_id) {
      throw new Error('Multiple workspaces exist; specify --workspace-id or AOF_WORKSPACE_ID')
    }
    this.workspaceId = String(doc.single_workspace_id)
    return this.workspaceId
  }

  async resolveProjectId(projectRef) {
    const ref = String(projectRef || '').trim()
    if (UUID_RE.test(ref)) return ref
    let page = 1
    while (true) {
      const doc = await this.request('GET', `/projects?page=${page}&page_size=100`)
      const items = doc?.items || []
      const match = items.find((p) => p.slug === ref || p.id === ref)
      if (match) return String(match.id)
      if (items.length < 100 || page * 100 >= Number(doc?.total || 0)) break
      page += 1
    }
    throw new Error(`[404 PROJECT_NOT_FOUND] Project '${ref}' not found in workspace`)
  }

  async submitLocalEval(result, options = {}) {
    const targetProj = options.project || result.project
    if (!targetProj) {
      throw new Error('Project slug or ID is required to push results (`project`, `--project`, or `AOF_PROJECT`)')
    }
    const projectId = await this.resolveProjectId(targetProj)
    const payload = {
      suite_name: result.suiteName,
      branch: options.branch || 'local',
      commit_sha: options.commitSha ?? null,
      base_eval_run_id: options.baseEvalRunId ?? null,
      dataset: {
        name: result.suiteName,
        cases: result.cases.map(toDatasetCaseWire),
      },
      report: result.report,
    }
    const idem = options.idempotencyKey || `local-sdk-ts-${crypto.randomUUID()}`
    const submission = await this.request('POST', `/projects/${projectId}/local-eval-runs`, {
      bodyObj: payload,
      extraHeaders: { 'Idempotency-Key': idem },
    })
    result.submission = submission
    return submission
  }
}
