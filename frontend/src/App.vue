<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch, watchEffect } from 'vue'
import { Boxes, Menu, Moon, PanelLeft, Search, Sun } from 'lucide-vue-next'
import en from 'element-plus/es/locale/lang/en'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import { useRouter, useRoute } from 'vue-router'
import { dark, locale, t } from './i18n'
import { pageTitleForPath, projectIdFromPath } from './navigation'
import { useProjectContext } from './projectContext'
import { useSession } from './session'
import Sidebar from './components/Sidebar.vue'
import QuickJump from './components/QuickJump.vue'
import './shell.css'

const router = useRouter()
const route = useRoute()
const session = useSession()
const projectContext = useProjectContext()
const isLogin = computed(() => route.path === '/login')
const collapsed = ref(localStorage.getItem('aof.sidebar') === 'compact')
const menuOpen = ref(false)
const jumpOpen = ref(false)
const shortcut = /Mac|iPhone|iPad/.test(navigator.platform) ? '⌘ K' : 'Ctrl K'
watch(collapsed, compact => localStorage.setItem('aof.sidebar', compact ? 'compact' : 'full'))
watch(() => route.fullPath, () => {
  menuOpen.value = false
  jumpOpen.value = false
})
watch(() => route.path, path => {
  const id = projectIdFromPath(path)
  if (id) projectContext.setActive(id)
}, { immediate: true })
watchEffect(() => {
  document.title = t(pageTitleForPath(route.path)) + ' · AgentOpsFlow'
})
function signOut() {
  projectContext.reset()
  session.end()
  void router.replace('/login')
}
function onShortcut(event: KeyboardEvent) {
  if (!(event.ctrlKey || event.metaKey) || event.key.toLowerCase() !== 'k' || isLogin.value || event.isComposing) return
  if (!jumpOpen.value && Array.from(document.querySelectorAll('[aria-modal="true"]')).some(dialog => dialog.getClientRects().length)) return
  event.preventDefault()
  jumpOpen.value = !jumpOpen.value
}
onMounted(() => window.addEventListener('keydown', onShortcut))
onBeforeUnmount(() => window.removeEventListener('keydown', onShortcut))
</script>

<template>
  <el-config-provider :locale="locale === 'zh-CN' ? zhCn : en">
    <div class="shell" :class="{ 'public-shell': isLogin, compact: !isLogin && collapsed }">
      <template v-if="!isLogin">
        <a class="skip-link" href="#main">{{ t('Skip to content') }}</a>
        <aside class="desktop-sidebar"><Sidebar @sign-out="signOut" /></aside>
        <el-drawer v-model="menuOpen" class="mobile-menu" direction="ltr" size="min(284px, 85vw)"
          :title="t('Navigation')" :with-header="false" destroy-on-close>
          <Sidebar @navigate="menuOpen = false" @sign-out="signOut" />
        </el-drawer>
        <QuickJump v-if="jumpOpen" @close="jumpOpen = false" />
      </template>
      <div class="shell-body">
        <header class="topbar">
          <span v-if="isLogin" class="brand"><img src="/mark.svg" alt="" width="34" height="34">AgentOpsFlow</span>
          <template v-else>
            <button type="button" class="icon-button desktop-toggle" :title="t(collapsed ? 'Expand sidebar' : 'Collapse sidebar')"
              :aria-label="t(collapsed ? 'Expand sidebar' : 'Collapse sidebar')" @click="collapsed = !collapsed"><PanelLeft /></button>
            <button type="button" class="icon-button mobile-toggle" :aria-label="t('Navigation')" @click="menuOpen = true"><Menu /></button>
            <span class="workspace" :title="session.workspace">
              <Boxes :size="17" />{{ t('Workspace') }}<span class="workspace-id">{{ session.workspace }}</span>
            </span>
          </template>
          <div class="preferences">
            <button v-if="!isLogin" class="quick-trigger" type="button" :aria-label="t('Find pages or projects')"
              aria-keyshortcuts="Control+k Meta+k" @click="jumpOpen = true">
              <Search :size="16" /><span>{{ t('Find pages or projects') }}</span><kbd>{{ shortcut }}</kbd>
            </button>
            <div class="languages" role="group" :aria-label="t('Language')">
              <button type="button" lang="zh-CN" :aria-pressed="locale === 'zh-CN'" @click="locale = 'zh-CN'">中文</button>
              <button type="button" lang="en-US" :aria-pressed="locale === 'en-US'" @click="locale = 'en-US'">English</button>
            </div>
            <button type="button" class="icon-button theme-toggle" :title="t(dark ? 'Light' : 'Dark')" @click="dark = !dark">
              <component :is="dark ? Sun : Moon" /><span class="visually-hidden">{{ t(dark ? 'Light' : 'Dark') }}</span>
            </button>
          </div>
        </header>
        <main id="main" class="content" tabindex="-1"><RouterView :key="route.fullPath.split('#')[0]" /></main>
      </div>
    </div>
  </el-config-provider>
</template>
