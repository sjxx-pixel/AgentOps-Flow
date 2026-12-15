<script setup lang="ts">
import type { ApiError } from '../api'
import { t } from '../i18n'
defineProps<{ error?: ApiError }>()
</script>
<template>
  <el-alert v-if="error" class="failure" type="error" :closable="false" show-icon role="alert">
    <template #title>{{ error.code }} · {{ error.message || t(error.code === 'NETWORK_ERROR' ? 'Network request failed' : error.code === 'INVALID_JSON' ? 'Enter a valid JSON object.' : error.code === 'INVALID_CASES' ? 'Enter a JSON array or one case object per line.' : error.code === 'WORKSPACE_REQUIRED' ? 'Enter a Workspace ID to sign in.' : 'Request failed') }}</template>
    <span v-if="error.correlationId">{{ t('Correlation ID') }} <code>{{ error.correlationId }}</code></span>
  </el-alert>
</template>
