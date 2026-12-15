<script setup lang="ts">
import { t, number } from '../i18n'
defineProps<{ page: number; size: number; total: number; busy?: boolean }>()
const emit = defineEmits<{ change: [number] }>()
</script>
<template>
  <div v-if="total > size" class="pager">
    <el-button size="small" :disabled="busy || page <= 1" @click="emit('change', page - 1)">{{ t('Previous') }}</el-button>
    <span>{{ number(page) }} / {{ number(Math.ceil(total / size)) }}</span>
    <el-button size="small" :disabled="busy || page * size >= total" @click="emit('change', page + 1)">{{ t('Next') }}</el-button>
  </div>
</template>