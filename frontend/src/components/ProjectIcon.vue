<script setup lang="ts">
import { computed } from 'vue'
import { FolderGit2, GitBranch, Github, Gitlab, Globe, HardDrive, Laptop } from 'lucide-vue-next'
import type { Provider } from '../contracts'

const props = defineProps<{ provider?: Provider | null }>()
const iconComponent = computed(() => {
  switch (props.provider) {
    case null:
    case undefined:
      return Laptop
    case 'local':
      return HardDrive
    case 'github':
      return Github
    case 'gitlab':
      return Gitlab
    case 'gitea':
      return GitBranch
    case 'generic_git':
      return Globe
    default:
      return FolderGit2
  }
})
</script>

<template>
  <span class="provider-icon" :class="provider ?? 'local-only'" aria-hidden="true">
    <component :is="iconComponent" :size="19" />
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
.gitlab { color: #d9531e; background: color-mix(in srgb, #fc6d26 14%, var(--surface)); }
.gitea { color: #3a7a22; background: color-mix(in srgb, #609926 15%, var(--surface)); }
.generic_git { color: var(--accent); background: color-mix(in srgb, var(--accent) 13%, var(--surface)); }
.local, .local-only { color: var(--success); background: var(--success-bg); }
</style>
