<script setup lang="ts">
import { ChevronRight } from 'lucide-vue-next'
import type { Project } from '../contracts'
import { t } from '../i18n'
import ProjectIcon from './ProjectIcon.vue'

defineProps<{ projects?: Project[]; hint: string }>()
defineEmits<{ select: [id: string] }>()
</script>

<template>
  <section v-if="projects" class="panel">
    <template v-if="projects.length">
      <h2>{{ t('Select a Project') }}</h2>
      <p class="meta">{{ t(hint) }}</p>
      <div class="options">
        <button v-for="item in projects.slice(0, 6)" :key="item.id" type="button" @click="$emit('select', item.id)">
          <ProjectIcon :provider="item.provider" />
          <span>
            <strong>{{ item.name }}</strong>
            <small>{{ item.slug }}</small>
          </span>
          <ChevronRight :size="16" />
        </button>
      </div>
    </template>
    <div v-else class="toolbar">
      <span class="meta">{{ t('No projects found') }}</span>
      <RouterLink to="/projects">{{ t('Projects') }}</RouterLink>
    </div>
  </section>
</template>

<style scoped>
p { margin-top: 6px; }
.options {
  display: grid;
  gap: 12px;
  margin-top: 18px;
  grid-template-columns: repeat(auto-fill, minmax(min(100%, 245px), 1fr));
}

button {
  display: flex;
  gap: 12px;
  align-items: center;
  border: 1px solid var(--border);
  border-radius: 10px;
  color: var(--ink);
  background: var(--surface);
  padding: 12px;
  text-align: start;
  font-size: 14px;
  transition: border-color .16s, background-color .16s, transform .16s var(--ease);
}

button:hover { border-color: var(--focus); background: var(--canvas); }
button:active { transform: scale(.99); }
button > span { min-width: 0; }
button > svg { color: var(--muted); margin-left: auto; }
strong, small { display: block; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
small { margin-top: 4px; color: var(--muted); }
</style>
