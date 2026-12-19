<script setup lang="ts">
import { FolderGit2, Github, HardDrive, Laptop } from 'lucide-vue-next'
import type { Provider } from '../contracts'
defineProps<{ provider?: Provider | null }>()
</script>

<template>
  <span class="provider-icon" :class="provider ?? 'local-only'" aria-hidden="true">
    <component :is="!provider ? Laptop : provider === 'local' ? HardDrive : provider === 'github' ? Github : FolderGit2" :size="19" />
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
.local, .local-only { color: var(--success); background: var(--success-bg); }
</style>
