<script setup lang="ts">
import { FolderGit2, Github, HardDrive } from 'lucide-vue-next'
import type { Provider } from '../contracts'
defineProps<{ provider?: Provider }>()
</script>

<template>
  <span class="provider-icon" :class="provider" aria-hidden="true">
    <component :is="provider === 'local' ? HardDrive : provider === 'github' ? Github : FolderGit2" :size="19" />
  </span>
</template>

<style scoped>
.provider-icon {
  width: 37px;
  height: 37px;
  border-radius: 10px;
  background: var(--active);
  color: var(--accent);
  flex: none;
  display: grid;
  place-items: center;
}

.github { color: var(--ink); background: var(--subtle); }
.local { color: var(--success); background: var(--success-bg); }
</style>
