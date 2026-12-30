import { sutProtocols, type SutProtocol } from './contracts'

export const sutHttpPresets = [
  'passthrough',
  'openai_chat',
  'langserve_invoke',
  'dify_chat',
  'custom',
] as const
export type SutHttpPreset = (typeof sutHttpPresets)[number]

export interface EngineSseFormState {
  text_path: string
  final_output_path: string
  contexts_path: string
  context_text_field: string
  tools_path: string
  usage_path: string
  session_id_field: string
  delta_events: string
  done_events: string
  error_events: string
  done_sentinel: string
}

export interface EngineHttpFormState {
  preset: SutHttpPreset
  method: 'POST' | 'PUT'
  auth_env: string
  auth_header: string
  auth_scheme: string
  headers_json: string
  input_prompt_path: string
  request_template_json: string
  output_path: string
  contexts_path: string
  context_text_field: string
  tools_path: string
  usage_path: string
  trace_id_path: string
  session_id_field: string
  response_session_id_path: string
}

export function emptySseForm(): EngineSseFormState {
  return {
    text_path: '',
    final_output_path: '',
    contexts_path: '',
    context_text_field: '',
    tools_path: '',
    usage_path: '',
    session_id_field: '',
    delta_events: '',
    done_events: '',
    error_events: '',
    done_sentinel: '',
  }
}

export function emptyHttpForm(): EngineHttpFormState {
  return {
    preset: 'passthrough',
    method: 'POST',
    auth_env: '',
    auth_header: '',
    auth_scheme: '',
    headers_json: '',
    input_prompt_path: '',
    request_template_json: '',
    output_path: '',
    contexts_path: '',
    context_text_field: '',
    tools_path: '',
    usage_path: '',
    trace_id_path: '',
    session_id_field: '',
    response_session_id_path: '',
  }
}

export const SUT_PRESET_TEMPLATES: Record<
  Exclude<SutHttpPreset, 'passthrough' | 'custom'>,
  Partial<EngineHttpFormState>
> = {
  openai_chat: {
    request_template_json: JSON.stringify(
      { model: '{{input.model:-default}}', messages: '{{messages}}' },
      null,
      2,
    ),
    output_path: 'choices.0.message.content',
    tools_path: 'choices.0.message.tool_calls',
    usage_path: 'usage',
    trace_id_path: 'id',
  },
  langserve_invoke: {
    request_template_json: JSON.stringify(
      {
        input: '{{input_json}}',
        config: { configurable: { session_id: '{{session_id}}' } },
      },
      null,
      2,
    ),
    output_path: 'output',
    trace_id_path: 'metadata.run_id',
  },
  dify_chat: {
    request_template_json: JSON.stringify(
      {
        inputs: {},
        query: '{{prompt}}',
        response_mode: 'blocking',
        user: '{{session_id}}',
        conversation_id: '{{server_session_id}}',
      },
      null,
      2,
    ),
    output_path: 'answer',
    contexts_path: 'metadata.retriever_resources',
    context_text_field: 'content',
    usage_path: 'metadata.usage',
    trace_id_path: 'message_id',
    response_session_id_path: 'conversation_id',
  },
}

export function applySutPresetToForm(form: EngineHttpFormState, nextPreset: SutHttpPreset): void {
  form.preset = nextPreset
  if (nextPreset === 'passthrough') {
    Object.assign(form, emptyHttpForm())
    return
  }
  if (nextPreset === 'custom') return
  const defaults = SUT_PRESET_TEMPLATES[nextPreset]
  form.request_template_json = defaults.request_template_json ?? ''
  form.output_path = defaults.output_path ?? ''
  form.contexts_path = defaults.contexts_path ?? ''
  form.context_text_field = defaults.context_text_field ?? ''
  form.tools_path = defaults.tools_path ?? ''
  form.usage_path = defaults.usage_path ?? ''
  form.trace_id_path = defaults.trace_id_path ?? ''
  form.response_session_id_path = defaults.response_session_id_path ?? ''
}

export function validateSutHttpFormJson(form: EngineHttpFormState): string | null {
  const tplRaw = form.request_template_json.trim()
  if (tplRaw) {
    try {
      const parsed = JSON.parse(tplRaw)
      if (!parsed || typeof parsed !== 'object') {
        return 'Request template must be a JSON object or array.'
      }
    } catch {
      return 'Request template is not valid JSON.'
    }
  }
  const hdrRaw = form.headers_json.trim()
  if (hdrRaw) {
    try {
      const parsed = JSON.parse(hdrRaw)
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        return 'Custom headers must be a JSON object.'
      }
    } catch {
      return 'Custom headers are not valid JSON.'
    }
  }
  return null
}

const HTTP_STRING_FIELDS = [
  'auth_env',
  'auth_header',
  'auth_scheme',
  'input_prompt_path',
  'output_path',
  'contexts_path',
  'context_text_field',
  'tools_path',
  'usage_path',
  'trace_id_path',
  'session_id_field',
  'response_session_id_path',
] as const

export function hydrateSutConfig(
  target: { sut_protocol: SutProtocol; sut_sse: EngineSseFormState; sut_http: EngineHttpFormState },
  cfg: Record<string, unknown>,
): void {
  target.sut_protocol =
    typeof cfg.sut_protocol === 'string' && (sutProtocols as readonly string[]).includes(cfg.sut_protocol)
      ? (cfg.sut_protocol as SutProtocol)
      : 'auto'

  const sseForm = emptySseForm()
  const rawSse =
    cfg.sut_sse && typeof cfg.sut_sse === 'object' && !Array.isArray(cfg.sut_sse)
      ? (cfg.sut_sse as Record<string, unknown>)
      : null
  if (rawSse) {
    for (const k of [
      'text_path',
      'final_output_path',
      'contexts_path',
      'context_text_field',
      'tools_path',
      'usage_path',
      'session_id_field',
      'done_sentinel',
    ] as const) {
      if (typeof rawSse[k] === 'string') sseForm[k] = rawSse[k]
    }
    for (const k of ['delta_events', 'done_events', 'error_events'] as const) {
      if (Array.isArray(rawSse[k])) {
        sseForm[k] = rawSse[k]
          .filter((v): v is string => typeof v === 'string' && v.trim().length > 0)
          .join(', ')
      }
    }
  }
  target.sut_sse = sseForm

  const httpForm = emptyHttpForm()
  const rawHttp =
    cfg.sut_http && typeof cfg.sut_http === 'object' && !Array.isArray(cfg.sut_http)
      ? (cfg.sut_http as Record<string, unknown>)
      : null
  if (rawHttp) {
    if (
      typeof rawHttp.preset === 'string' &&
      (sutHttpPresets as readonly string[]).includes(rawHttp.preset)
    ) {
      httpForm.preset = rawHttp.preset as SutHttpPreset
    } else {
      httpForm.preset = 'custom'
    }
    if (rawHttp.method === 'POST' || rawHttp.method === 'PUT') {
      httpForm.method = rawHttp.method
    }
    for (const k of HTTP_STRING_FIELDS) {
      if (typeof rawHttp[k] === 'string') httpForm[k] = rawHttp[k]
    }
    if (rawHttp.request_template && typeof rawHttp.request_template === 'object') {
      httpForm.request_template_json = JSON.stringify(rawHttp.request_template, null, 2)
    }
    if (rawHttp.headers && typeof rawHttp.headers === 'object' && !Array.isArray(rawHttp.headers)) {
      httpForm.headers_json = JSON.stringify(rawHttp.headers, null, 2)
    }
  }
  target.sut_http = httpForm
}

export function serializeSutConfig(
  source: { sut_protocol: SutProtocol; sut_sse: EngineSseFormState; sut_http: EngineHttpFormState },
  config: Record<string, unknown>,
): void {
  if (source.sut_protocol !== 'auto') config.sut_protocol = source.sut_protocol

  if (source.sut_protocol !== 'json') {
    const sse: Record<string, unknown> = {}
    for (const k of [
      'text_path',
      'final_output_path',
      'contexts_path',
      'context_text_field',
      'tools_path',
      'usage_path',
      'session_id_field',
      'done_sentinel',
    ] as const) {
      const val = source.sut_sse[k].trim()
      if (val) sse[k] = val
    }
    for (const k of ['delta_events', 'done_events', 'error_events'] as const) {
      const parts = source.sut_sse[k]
        .split(',')
        .map(s => s.trim())
        .filter(Boolean)
      if (parts.length) sse[k] = parts
    }
    if (Object.keys(sse).length) config.sut_sse = sse
  }

  const http: Record<string, unknown> = {}
  const hf = source.sut_http
  if (hf.preset !== 'passthrough') http.preset = hf.preset
  if (hf.method !== 'POST') http.method = hf.method
  for (const k of HTTP_STRING_FIELDS) {
    const val = hf[k].trim()
    if (val) http[k] = val
  }
  const tplRaw = hf.request_template_json.trim()
  if (tplRaw) {
    http.request_template = JSON.parse(tplRaw)
  }
  const hdrRaw = hf.headers_json.trim()
  if (hdrRaw) {
    http.headers = JSON.parse(hdrRaw)
  }
  if (Object.keys(http).length) config.sut_http = http
}
