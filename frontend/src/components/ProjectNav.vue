<script setup lang="ts">
import { computed } from 'vue'
import { useRoute } from 'vue-router'
import { activeProjectSection, projectSectionPath, projectSections, type ProjectSectionKey } from '../navigation'
import { t } from '../i18n'

const props = defineProps<{ id: string; section?: ProjectSectionKey }>()
const route = useRoute()
const currentKey = computed(() => props.section ?? activeProjectSection(route?.path ?? ''))
const links = computed(() => projectSections.map((item, index) => ({
  key: item.key,
  step: index + 1,
  to: projectSectionPath(props.id, item.key),
  label: item.title,
  icon: item.icon,
})))
</script>

<template>
  <nav class="section-nav project-flow-nav" :aria-label="t('Project')">
    <RouterLink v-for="link in links" :key="link.key" :to="link.to"
      :class="{ current: currentKey === link.key }">
      <span class="step-num">{{ link.step }}</span>
      <component :is="link.icon" :size="15" />
      <span>{{ t(link.label) }}</span>
    </RouterLink>
  </nav>
</template>
