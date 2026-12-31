<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch, watchEffect } from 'vue'
import { BookOpen, Boxes, Container, Menu, Moon, PanelLeft, Search, ShieldCheck, Sun } from 'lucide-vue-next'
import en from 'element-plus/es/locale/lang/en'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import { useRouter, useRoute } from 'vue-router'
import {
  desktopGetStatus,
  desktopListenCiStackChanged,
  isDesktopRuntime,
  setDesktopPasswordlessSession,
  type DesktopStatus,
} from './desktop'
import { dark, locale, t } from './i18n'
import { pageTitleForPath, projectIdFromPath } from './navigation'
import { useProjectContext } from './projectContext'
import { useSession } from './session'
import CiEngineDialog from './components/CiEngineDialog.vue'
import ErrorTroubleshootDialog from './components/ErrorTroubleshootDialog.vue'
import Sidebar from './components/Sidebar.vue'
import QuickJump from './components/QuickJump.vue'
import UserGuideDrawer from './components/UserGuideDrawer.vue'
import { closeTroubleshoot } from './troubleshoot'
import { openUserGuide, userGuideChapter, userGuideOpen } from './userGuide'
import './shell.css'

const router = useRouter()
const route = useRoute()
const session = useSession()
const projectContext = useProjectContext()
const isLogin = computed(() => route.path === '/login')
const collapsed = ref(localStorage.getItem('aof.sidebar') === 'compact')
const menuOpen = ref(false)
const jumpOpen = ref(false)
const inDesktop = isDesktopRuntime()
const desktopStatus = ref<DesktopStatus | null>(null)
const ciDialogOpen = ref(false)
const shortcut = /Mac|iPhone|iPad/.test(navigator.platform) ? '⌘ K' : 'Ctrl K'
watch(collapsed, compact => localStorage.setItem('aof.sidebar', compact ? 'compact' : 'full'))
watch(() => route.fullPath, () => {
  menuOpen.value = false
  jumpOpen.value = false
  userGuideOpen.value = false
  closeTroubleshoot()
})
watch(() => route.path, path => {
  const id = projectIdFromPath(path)
  if (id) projectContext.setActive(id)
}, { immediate: true })
watchEffect(() => {
  document.title = t(pageTitleForPath(route.path)) + ' · AgentOpsFlow'
})
function signOut() {
  if (inDesktop) {
    sessionStorage.setItem('aof.desktop.manual_signout', '1')
    setDesktopPasswordlessSession(false)
  }
  projectContext.reset()
  session.end()
  void router.replace('/login')
}
function onCiStatusChange(running: boolean) {
  if (desktopStatus.value) {
    desktopStatus.value = { ...desktopStatus.value, ci_stack_running: running }
  }
}
function onShortcut(event: KeyboardEvent) {
  if (!(event.ctrlKey || event.metaKey) || event.key.toLowerCase() !== 'k' || isLogin.value || event.isComposing) return
  if (!jumpOpen.value && Array.from(document.querySelectorAll('[aria-modal="true"]')).some(dialog => dialog.getClientRects().length)) return
  event.preventDefault()
  jumpOpen.value = !jumpOpen.value
}
function onOpenCiEngine() {
  if (inDesktop) ciDialogOpen.value = true
}
function refreshDesktopStatus() {
  if (!inDesktop || unmounted) return
  void desktopGetStatus().then(s => { if (!unmounted) desktopStatus.value = s })
}
let unlistenCiEvent: (() => void) | null = null
let unmounted = false
onMounted(() => {
  window.addEventListener('keydown', onShortcut)
  window.addEventListener('aof:open-ci-engine', onOpenCiEngine)
  window.addEventListener('aof:ci-status-changed', refreshDesktopStatus)
  window.addEventListener('focus', refreshDesktopStatus)
  if (inDesktop) {
    refreshDesktopStatus()
    void desktopListenCiStackChanged((running) => {
      if (desktopStatus.value) {
        desktopStatus.value = { ...desktopStatus.value, ci_stack_running: running }
      } else {
        refreshDesktopStatus()
      }
      window.dispatchEvent(new CustomEvent('aof:ci-status-changed'))
    }).then(fn => {
      if (unmounted) fn?.()
      else unlistenCiEvent = fn
    })
  }
})
onBeforeUnmount(() => {
  unmounted = true
  unlistenCiEvent?.()
  unlistenCiEvent = null
  window.removeEventListener('keydown', onShortcut)
  window.removeEventListener('aof:open-ci-engine', onOpenCiEngine)
  window.removeEventListener('aof:ci-status-changed', refreshDesktopStatus)
  window.removeEventListener('focus', refreshDesktopStatus)
})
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
        <CiEngineDialog v-if="inDesktop" v-model:open="ciDialogOpen" @status-change="onCiStatusChange" />
        <UserGuideDrawer
          v-model:open="userGuideOpen"
          v-model:chapter="userGuideChapter"
          :in-desktop="inDesktop"
          :ci-running="Boolean(desktopStatus?.ci_stack_running)"
          @open-ci-engine="ciDialogOpen = true"
        />
      </template>
      <ErrorTroubleshootDialog />
      <div class="shell-body">
        <header class="topbar">
          <div class="topbar-inner">
            <span v-if="isLogin" class="brand"><img src="/mark.svg" alt="" width="34" height="34">AgentOpsFlow</span>
            <template v-else>
              <button type="button" class="icon-button desktop-toggle" :title="t(collapsed ? 'Expand sidebar' : 'Collapse sidebar')"
                :aria-label="t(collapsed ? 'Expand sidebar' : 'Collapse sidebar')" @click="collapsed = !collapsed"><PanelLeft /></button>
              <button type="button" class="icon-button mobile-toggle" :aria-label="t('Navigation')" @click="menuOpen = true"><Menu /></button>
              <span class="workspace" :title="session.workspace">
                <Boxes :size="16" />{{ t('Workspace') }}<span class="workspace-id">{{ session.workspace }}</span>
              </span>
            </template>
            <div class="preferences">
              <template v-if="inDesktop && !isLogin">
                <span
                  class="desktop-pill"
                  data-testid="desktop-zero-port-badge"
                  :title="t('0-Port Desktop') + (desktopStatus?.pipe_path ? ' · ' + desktopStatus.pipe_path : '')"
                >
                  <ShieldCheck :size="15" /><span>{{ t('0-Port Desktop') }}</span>
                </span>
                <button
                  type="button"
                  class="desktop-ci-toggle"
                  data-testid="desktop-ci-toggle"
                  @click="ciDialogOpen = true"
                >
                  <Container :size="15" />
                  <span>{{ t(desktopStatus?.ci_stack_running ? 'CI Engine: Running' : 'Start CI Engine') }}</span>
                </button>
              </template>
              <button v-if="!isLogin" class="quick-trigger" type="button" :aria-label="t('Find pages or projects')"
                aria-keyshortcuts="Control+k Meta+k" @click="jumpOpen = true">
                <Search :size="15" /><span>{{ t('Find pages or projects') }}</span><kbd>{{ shortcut }}</kbd>
              </button>
              <button
                v-if="!isLogin"
                type="button"
                class="guide-trigger"
                data-testid="topbar-user-guide-btn"
                :title="t('User Guide')"
                :aria-label="t('User Guide')"
                @click="openUserGuide()"
              >
                <BookOpen :size="15" />
                <span>{{ t('User Guide') }}</span>
              </button>
              <div class="languages" role="group" :aria-label="t('Language')">
                <button type="button" lang="zh-CN" :aria-pressed="locale === 'zh-CN'" @click="locale = 'zh-CN'">中文</button>
                <button type="button" lang="en-US" :aria-pressed="locale === 'en-US'" @click="locale = 'en-US'">English</button>
              </div>
              <button type="button" class="icon-button theme-toggle" :title="t(dark ? 'Light' : 'Dark')" @click="dark = !dark">
                <component :is="dark ? Sun : Moon" /><span class="visually-hidden">{{ t(dark ? 'Light' : 'Dark') }}</span>
              </button>
            </div>
          </div>
        </header>
        <main id="main" class="content" tabindex="-1"><RouterView :key="route.path" /></main>
      </div>
    </div>
  </el-config-provider>
</template>

<style scoped>
.guide-trigger {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 34px;
  padding: 0 11px;
  color: var(--text);
  background: var(--canvas);
  font-size: 12.5px;
  font-weight: 550;
  line-height: 1;
  border: 1px solid var(--border);
  border-radius: 9px;
  white-space: nowrap;
  cursor: pointer;
  transition: border-color .16s, color .16s, background-color .16s, transform .16s var(--ease);
}

.guide-trigger svg { color: var(--accent); }
.guide-trigger:hover {
  border-color: var(--focus);
  color: var(--accent);
  background: var(--active);
}
.guide-trigger:active { transform: scale(.98); }

@media (width <= 1200px) {
  .guide-trigger {
    padding: 0 9px;
  }
  .guide-trigger span { display: none; }
}

@media (width <= 640px) {
  .guide-trigger {
    padding: 0 8px;
    border-color: transparent;
    background: transparent;
  }
  .guide-trigger span { display: none; }
}
</style>
