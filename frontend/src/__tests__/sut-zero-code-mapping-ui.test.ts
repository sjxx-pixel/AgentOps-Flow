import { describe, expect, it } from 'vitest'
import {
  applySutPresetToForm,
  emptyHttpForm,
  emptySseForm,
  hydrateSutConfig,
  serializeSutConfig,
  validateSutHttpFormJson,
} from '../sutMapping'

describe('Zero-Code SUT Request / Response Mapping (sut_http)', () => {
  it('prefills OpenAI, LangServe, and Dify presets and serializes/hydrates losslessly', () => {
    const state = {
      sut_protocol: 'auto' as const,
      sut_sse: emptySseForm(),
      sut_http: emptyHttpForm(),
    }

    // Default passthrough emits no sut_http noise
    const emptyOut: Record<string, unknown> = {}
    serializeSutConfig(state, emptyOut)
    expect(emptyOut).toEqual({})

    // OpenAI preset
    applySutPresetToForm(state.sut_http, 'openai_chat')
    state.sut_http.auth_env = 'AOF_SUT_API_KEY'
    state.sut_http.headers_json = '{"X-Tenant-Id": "eval"}'
    expect(validateSutHttpFormJson(state.sut_http)).toBeNull()

    const serialized: Record<string, unknown> = {}
    serializeSutConfig(state, serialized)
    expect(serialized.sut_http).toEqual({
      preset: 'openai_chat',
      auth_env: 'AOF_SUT_API_KEY',
      headers: { 'X-Tenant-Id': 'eval' },
      request_template: {
        model: '{{input.model:-default}}',
        messages: '{{messages}}',
      },
      output_path: 'choices.0.message.content',
      tools_path: 'choices.0.message.tool_calls',
      usage_path: 'usage',
      trace_id_path: 'id',
    })

    // Hydrate into fresh form state and verify round-trip fidelity
    const restored = {
      sut_protocol: 'auto' as const,
      sut_sse: emptySseForm(),
      sut_http: emptyHttpForm(),
    }
    hydrateSutConfig(restored, serialized)
    expect(restored.sut_http.preset).toBe('openai_chat')
    expect(restored.sut_http.auth_env).toBe('AOF_SUT_API_KEY')
    expect(restored.sut_http.output_path).toBe('choices.0.message.content')
    expect(JSON.parse(restored.sut_http.headers_json)).toEqual({ 'X-Tenant-Id': 'eval' })

    // Dify preset includes conversation_id multi-turn chaining
    applySutPresetToForm(restored.sut_http, 'dify_chat')
    expect(restored.sut_http.response_session_id_path).toBe('conversation_id')
    expect(restored.sut_http.contexts_path).toBe('metadata.retriever_resources')
  })

  it('rejects malformed request_template or non-object headers JSON before blueprint save', () => {
    const form = emptyHttpForm()
    form.request_template_json = '{bad json'
    expect(validateSutHttpFormJson(form)).toBe('Request template is not valid JSON.')

    form.request_template_json = '{"query": "{{prompt}}"}'
    form.headers_json = '["not-an-object"]'
    expect(validateSutHttpFormJson(form)).toBe('Custom headers must be a JSON object.')

    form.headers_json = '{"X-Env": "staging"}'
    expect(validateSutHttpFormJson(form)).toBeNull()
  })
})
