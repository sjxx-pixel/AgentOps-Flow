import type { DevelopmentRuntime, DevelopmentService, PythonEnvSpec, RuntimeLogLine } from './contracts'

export type BindScopeKind = 'local' | 'tailscale' | 'lan' | 'custom'

export interface ExitDiagnosis {
  kind: 'MISSING_MODULE' | 'RELATIVE_IMPORT' | 'PORT_IN_USE' | 'DEPENDENCY_REFUSED' | 'MISSING_ENV_VAR'
  moduleName?: string
  dependencyHint?: string
  envVarName?: string
  action: 'SWITCH_PROJECT_VENV' | 'AI_DIAGNOSE' | 'PORT_CONFLICT'
  suggestedVenvDir?: string
  copyCommands?: string[]
}

const TAILSCALE_RE = /^100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}$/
const MISSING_MOD_RE = /(?:ModuleNotFoundError|ImportError):\s+No module named ['"]([A-Za-z0-9_.-]+)['"]/
const RELATIVE_IMPORT_RE = /ImportError:\s+attempted relative import/i
const PORT_IN_USE_RE = /(?:Address already in use|Errno\s+10048|EADDRINUSE|error while attempting to bind on address)/i
const CONN_REFUSED_RE = /(?:ConnectionRefusedError|ECONNREFUSED|Errno\s+10061|could not connect to server|Connection refused)/i
const ENV_VAR_RE = /(?:KeyError:\s*['"]([A-Z][A-Z0-9_]{2,})['"]|Environment variable ['"]?([A-Z][A-Z0-9_]{2,})['"]?\s+(?:is not set|missing|required))/

export function isRuntimeFailureSuperseded(
  service: DevelopmentService,
  runtime: DevelopmentRuntime | null | undefined,
  clearedRuntimeIds?: ReadonlySet<string>,
): boolean {
  if (!runtime?.failure_reason) return false
  if (['STARTING', 'RUNNING', 'STOPPING'].includes(runtime.status)) return false
  if (clearedRuntimeIds?.has(runtime.id)) return true
  if (!service.confirmed_at) return false
  const confirmedMs = Date.parse(service.confirmed_at)
  const runtimeTs = runtime.finished_at || runtime.started_at
  if (!runtimeTs || Number.isNaN(confirmedMs)) return false
  const runtimeMs = Date.parse(runtimeTs)
  return !Number.isNaN(runtimeMs) && confirmedMs > runtimeMs
}

function detectDependencyHint(text: string): string {
  const low = text.toLowerCase()
  if (low.includes('5432') || low.includes('postgres') || low.includes('psycopg')) return 'PostgreSQL (:5432)'
  if (low.includes('6379') || low.includes('redis')) return 'Redis (:6379)'
  if (low.includes('3306') || low.includes('mysql')) return 'MySQL (:3306)'
  if (low.includes('27017') || low.includes('mongo')) return 'MongoDB (:27017)'
  if (low.includes('7233') || low.includes('temporal')) return 'Temporal (:7233)'
  return ''
}

export function classifyBindAddress(
  bindAddress: string | undefined | null,
  tailscaleIps: string[],
): { scope: BindScopeKind; tailscaleIp: string; customIp: string } {
  const addr = (bindAddress || '127.0.0.1').trim()
  const defaultTs = tailscaleIps[0] ?? ''
  if (!addr || addr === '127.0.0.1' || addr === '::1') {
    return { scope: 'local', tailscaleIp: defaultTs, customIp: '' }
  }
  if (addr === '0.0.0.0' || addr === '::') {
    return { scope: 'lan', tailscaleIp: defaultTs, customIp: '' }
  }
  if (tailscaleIps.includes(addr) || TAILSCALE_RE.test(addr)) {
    return { scope: 'tailscale', tailscaleIp: addr, customIp: '' }
  }
  return { scope: 'custom', tailscaleIp: defaultTs, customIp: addr }
}

export function isValidBindIp(raw: string): boolean {
  const cleaned = raw.trim()
  if (!cleaned || cleaned.length > 64 || cleaned.includes('%') || cleaned.includes('/')) {
    return false
  }
  const v4 = cleaned.split('.')
  if (v4.length === 4 && v4.every(part => /^\d{1,3}$/.test(part) && Number(part) >= 0 && Number(part) <= 255)) {
    return Number(v4[0]) < 224 || Number(v4[0]) > 239
  }
  // Minimal IPv6 literal syntax check (backend validates exact canonical IPv6 via ipaddress).
  return cleaned.includes(':') && /^[0-9a-fA-F:.]+$/.test(cleaned) && !cleaned.toLowerCase().startsWith('ff')
}

export function parseExtraArgsInput(raw: string): string[] {
  const tokens: string[] = []
  let current = ''
  let quote: '"' | "'" | null = null
  for (let i = 0; i < raw.length; i += 1) {
    const ch = raw[i]
    if (quote) {
      if (ch === quote) quote = null
      else current += ch
    } else if (ch === '"' || ch === "'") {
      quote = ch
    } else if (/\s/.test(ch)) {
      if (current) {
        tokens.push(current)
        current = ''
      }
    } else {
      current += ch
    }
  }
  if (current) tokens.push(current)
  return tokens
}

export function formatExtraArgsInput(args?: string[] | null): string {
  if (!args?.length) return ''
  return args.map(tok => (/\s/.test(tok) ? `"${tok}"` : tok)).join(' ')
}

export function parseEnvVarsInput(raw: string): { envVars: Record<string, string>; invalidLine?: string } {
  const out: Record<string, string> = {}
  for (const rawLine of raw.split(/\r?\n/)) {
    const line = rawLine.trim()
    if (!line || line.startsWith('#')) continue
    const eq = line.indexOf('=')
    if (eq <= 0) return { envVars: out, invalidLine: line }
    const key = line.slice(0, eq).trim()
    const val = line.slice(eq + 1).trim()
    if (!/^[A-Za-z_][A-Za-z0-9_]{0,63}$/.test(key)) {
      return { envVars: out, invalidLine: line }
    }
    out[key] = val
  }
  return { envVars: out }
}

export function formatEnvVarsInput(envVars?: Record<string, string> | null): string {
  if (!envVars) return ''
  return Object.entries(envVars)
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([k, v]) => `${k}=${v}`)
    .join('\n')
}

export function diagnoseExitLogs(
  lines: RuntimeLogLine[],
  service: DevelopmentService,
  detectedProjectVenvs: PythonEnvSpec[],
): ExitDiagnosis | null {
  if (!lines.length) return null
  const combined = lines.map(l => l.text).join('\n')
  const modMatch = combined.match(MISSING_MOD_RE)
  if (modMatch) {
    const moduleName = modMatch[1]
    const currentEnv = service.launch_profile_json.python_env
    const projectVenv = detectedProjectVenvs.find(
      (e): e is { kind: 'project_venv'; relative_dir: string } => e.kind === 'project_venv',
    )
    if (projectVenv && currentEnv?.kind !== 'project_venv') {
      return {
        kind: 'MISSING_MODULE',
        moduleName,
        action: 'SWITCH_PROJECT_VENV',
        suggestedVenvDir: projectVenv.relative_dir,
      }
    }
    return {
      kind: 'MISSING_MODULE',
      moduleName,
      action: 'AI_DIAGNOSE',
      copyCommands: [`pip install ${moduleName}`],
    }
  }
  if (RELATIVE_IMPORT_RE.test(combined)) {
    return { kind: 'RELATIVE_IMPORT', action: 'AI_DIAGNOSE' }
  }
  if (PORT_IN_USE_RE.test(combined)) {
    return { kind: 'PORT_IN_USE', action: 'PORT_CONFLICT' }
  }
  if (CONN_REFUSED_RE.test(combined)) {
    const dep = detectDependencyHint(combined)
    return {
      kind: 'DEPENDENCY_REFUSED',
      dependencyHint: dep || undefined,
      action: 'AI_DIAGNOSE',
      copyCommands: ['docker compose up -d'],
    }
  }
  const envMatch = combined.match(ENV_VAR_RE)
  if (envMatch) {
    const envVarName = envMatch[1] || envMatch[2]
    return {
      kind: 'MISSING_ENV_VAR',
      envVarName,
      action: 'AI_DIAGNOSE',
    }
  }
  return null
}
