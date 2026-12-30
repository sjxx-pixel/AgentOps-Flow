<script setup lang="ts">
import { computed } from 'vue'
import type { EvalProviderId } from '../contracts'
import { t } from '../i18n'
import {
  applySutPresetToForm,
  validateSutHttpFormJson,
  type EngineHttpFormState,
  type EngineSseFormState,
  type SutHttpPreset,
} from '../sutMapping'
import type { SutProtocol } from '../contracts'

const props = defineProps<{
  provider: EvalProviderId
  sutProtocol: SutProtocol
  sutSse: EngineSseFormState
  sutHttp: EngineHttpFormState
}>()

const jsonError = computed(() => validateSutHttpFormJson(props.sutHttp))
const isActiveHttpMapping = computed(() => {
  const h = props.sutHttp
  return (
    h.preset !== 'passthrough' ||
    h.method !== 'POST' ||
    Boolean(
      h.request_template_json.trim() ||
        h.output_path.trim() ||
        h.auth_env.trim() ||
        h.headers_json.trim() ||
        h.contexts_path.trim() ||
        h.tools_path.trim(),
    )
  )
})

function onPresetChange(next: SutHttpPreset) {
  applySutPresetToForm(props.sutHttp, next)
}

const placeholderHintKey =
  'Placeholders: {{prompt}}, {{messages}}, {{history}}, {{session_id}}, {{server_session_id}}, {{input_json}}, {{input.field:-default}}'
</script>

<template>
  <details class="version-override" :data-testid="`sut-http-config-${provider}`">
    <summary>
      {{ t('Zero-Code SUT Request / Response Mapping (Optional)') }}
      <span v-if="isActiveHttpMapping" class="meta">({{ t(sutHttp.preset) }})</span>
    </summary>
    <div class="form-stack">
      <div class="grid">
        <label>{{ t('API Adapter Preset') }}
          <el-select
            :model-value="sutHttp.preset"
            :data-testid="`sut-preset-${provider}`"
            @change="onPresetChange"
          >
            <el-option value="passthrough" :label="t('passthrough')" />
            <el-option value="openai_chat" :label="t('openai_chat')" />
            <el-option value="langserve_invoke" :label="t('langserve_invoke')" />
            <el-option value="dify_chat" :label="t('dify_chat')" />
            <el-option value="custom" :label="t('custom_sut_mapping')" />
          </el-select>
        </label>
        <label>{{ t('HTTP Method') }}
          <el-select v-model="sutHttp.method" :data-testid="`sut-method-${provider}`">
            <el-option value="POST" label="POST" />
            <el-option value="PUT" label="PUT" />
          </el-select>
        </label>
      </div>

      <label>{{ t('Request Body JSON Template') }}
        <el-input
          v-model="sutHttp.request_template_json"
          type="textarea"
          :rows="4"
          :data-testid="`sut-request-template-${provider}`"
          placeholder='{"query": "{{prompt}}", "session_id": "{{session_id}}"}'
        />
        <span class="meta">{{ t(placeholderHintKey) }}</span>
      </label>

      <div class="grid">
        <label>{{ t('Input Prompt Path (Optional)') }}
          <el-input v-model="sutHttp.input_prompt_path" placeholder="question / payload.query" />
        </label>
        <label>{{ t('JSON Response Output Path') }}
          <el-input
            v-model="sutHttp.output_path"
            :data-testid="`sut-output-path-${provider}`"
            placeholder="choices.0.message.content / data.answer"
          />
        </label>
        <label>{{ t('Contexts Path') }}
          <el-input v-model="sutHttp.contexts_path" placeholder="data.sources / metadata.retriever_resources" />
        </label>
        <label>{{ t('Context Text Field') }}
          <el-input v-model="sutHttp.context_text_field" placeholder="content / page_content" />
        </label>
        <label>{{ t('Tools Path') }}
          <el-input v-model="sutHttp.tools_path" placeholder="choices.0.message.tool_calls / data.tool_calls" />
        </label>
        <label>{{ t('Usage Path') }}
          <el-input v-model="sutHttp.usage_path" placeholder="usage / metadata.usage" />
        </label>
        <label>{{ t('Trace ID Path') }}
          <el-input v-model="sutHttp.trace_id_path" placeholder="trace_id / message_id" />
        </label>
        <label>{{ t('Server Session ID Path (Multi-Turn)') }}
          <el-input v-model="sutHttp.response_session_id_path" placeholder="conversation_id / thread_id" />
        </label>
      </div>

      <div class="grid">
        <label>{{ t('Auth Secret Env Var (AOF_SUT_*)') }}
          <el-input
            v-model="sutHttp.auth_env"
            :data-testid="`sut-auth-env-${provider}`"
            placeholder="AOF_SUT_API_KEY"
          />
        </label>
        <label>{{ t('Auth Header & Scheme') }}
          <div class="grid">
            <el-input v-model="sutHttp.auth_header" placeholder="Authorization" />
            <el-input v-model="sutHttp.auth_scheme" placeholder="Bearer" />
          </div>
        </label>
      </div>

      <label>{{ t('Custom Non-Secret Headers (JSON)') }}
        <el-input
          v-model="sutHttp.headers_json"
          placeholder='{"X-Tenant-Id": "eval"}'
        />
      </label>

      <span v-if="jsonError" class="invalid" :data-testid="`sut-json-error-${provider}`">{{ t(jsonError) }}</span>
    </div>
  </details>

  <details v-if="sutProtocol !== 'json'" class="version-override" :data-testid="`sse-config-${provider}`">
    <summary>{{ t('SSE Protocol Mapping (Optional)') }}</summary>
    <div class="grid">
      <label>{{ t('Delta Text Path') }}
        <el-input v-model="sutSse.text_path" placeholder="text / choices.0.delta.content" />
      </label>
      <label>{{ t('Final Output Path') }}
        <el-input v-model="sutSse.final_output_path" placeholder="answer / actual_output" />
      </label>
      <label v-if="provider !== 'promptfoo'">{{ t('Contexts Path') }}
        <el-input v-model="sutSse.contexts_path" placeholder="sources / retrieved_contexts" />
      </label>
      <label v-if="provider !== 'promptfoo'">{{ t('Context Text Field') }}
        <el-input v-model="sutSse.context_text_field" placeholder="snippet / text" />
      </label>
      <label v-if="provider === 'deterministic'">{{ t('Tools Path') }}
        <el-input v-model="sutSse.tools_path" placeholder="tool_calls / actual_tools" />
      </label>
      <label>{{ t('Session ID Field') }}
        <el-input v-model="sutSse.session_id_field" placeholder="session_id / conversationId" />
      </label>
      <label>{{ t('Delta Events') }}
        <el-input v-model="sutSse.delta_events" placeholder="message, delta, token" />
      </label>
      <label v-if="provider === 'deterministic'">{{ t('Done Events') }}
        <el-input v-model="sutSse.done_events" placeholder="done, end, complete" />
      </label>
    </div>
  </details>
</template>
