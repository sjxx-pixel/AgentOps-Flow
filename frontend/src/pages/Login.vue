<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { ArrowRight, Boxes, KeyRound, LockKeyhole, ShieldCheck, UserRound } from 'lucide-vue-next'
import FlowIllustration from '../components/FlowIllustration.vue'
import { useRoute, useRouter } from 'vue-router'
import { ApiError, useApi } from '../api'
import { useAction } from '../async'
import {
  desktopBootstrapSessionDetailed,
  desktopEnsureHostdReady,
  getDesktopAutoLogin,
  getSavedLoginUsername,
  isDesktopRuntime,
  saveLoginUsername,
  setDesktopAutoLogin,
  setDesktopPasswordlessSession,
} from '../desktop'
import { t } from '../i18n'
import { useSession } from '../session'
import Failure from '../components/Failure.vue'

const api = useApi()
const session = useSession()
const router = useRouter()
const route = useRoute()
const inDesktop = isDesktopRuntime()
const savedLogin = getSavedLoginUsername()
const workspace = ref('')
const subject = ref(savedLogin.username)
const password = ref('')
const rememberUsername = ref(savedLogin.remember)
const desktopAutoLogin = ref(getDesktopAutoLogin())
const passwordlessNote = ref('')
const bootstrap = useAction()
const login = useAction()
const passwordless = useAction()
const subjectInput = ref<HTMLInputElement>()
const workspaceInput = ref<HTMLInputElement>()
const loadWorkspace = () => bootstrap.run(async () => {
  const result = await api.json<{ single_workspace_id: string | null }>('/auth/bootstrap-context', { public: true })
  if (!workspace.value && result.single_workspace_id) workspace.value = result.single_workspace_id
  if (document.activeElement === document.body) {
    if (workspace.value) subjectInput.value?.focus()
    else workspaceInput.value?.focus()
  }
})
function nextDestination() {
  const next = route.query.next
  return typeof next === 'string' && /^\/(?!\/)/.test(next) ? next : '/'
}
onMounted(async () => {
  if (inDesktop && getDesktopAutoLogin() && sessionStorage.getItem('aof.desktop.manual_signout') !== '1') {
    const auto = await desktopBootstrapSessionDetailed()
    if (auto.ok) {
      setDesktopPasswordlessSession(true)
      session.start(auto.session.access_token, auto.session.workspace_id, auto.session.expires_at)
      await router.replace(nextDestination())
      return
    }
    if (auto.reason === 'CUSTOM_PASSWORD_ACTIVE') {
      setDesktopAutoLogin(false)
      desktopAutoLogin.value = false
    } else if (auto.reason === 'RATE_LIMITED') {
      passwordlessNote.value = t('Too many sign-in attempts. Please wait a moment and try again.')
    } else if (auto.reason === 'TRANSPORT_ERROR') {
      passwordlessNote.value = auto.message
        ? `${t('Desktop sign-in bridge failed')}: ${auto.message}`
        : t('Desktop sign-in bridge failed. Please try again or sign in with password.')
    }
  }
  await loadWorkspace()
})
function submit() {
  return login.run(async () => {
    passwordlessNote.value = ''
    if (!workspace.value.trim()) throw new ApiError(0, 'WORKSPACE_REQUIRED', '')
    const targetWorkspace = workspace.value.trim()
    const grant = await api.json<{ access_token: string; expires_at: string }>('/auth/login', {
      method: 'POST', public: true, workspace: targetWorkspace,
      body: { subject: subject.value.trim(), password: password.value },
    })
    saveLoginUsername(rememberUsername.value, subject.value)
    if (inDesktop) {
      setDesktopAutoLogin(desktopAutoLogin.value)
      setDesktopPasswordlessSession(false)
    }
    session.start(grant.access_token, targetWorkspace, grant.expires_at)
    sessionStorage.removeItem('aof.desktop.manual_signout')
    password.value = ''
    if (inDesktop) {
      void desktopEnsureHostdReady({
        accessToken: grant.access_token,
        workspaceId: targetWorkspace,
      })
    }
    await router.replace(nextDestination())
  })
}
function quickPasswordlessSignIn() {
  return passwordless.run(async () => {
    passwordlessNote.value = ''
    const auto = await desktopBootstrapSessionDetailed()
    if (!auto.ok) {
      if (auto.reason === 'CUSTOM_PASSWORD_ACTIVE') {
        setDesktopAutoLogin(false)
        desktopAutoLogin.value = false
        passwordlessNote.value = t('Custom password is active on this device. Please sign in with your username and password.')
      } else if (auto.reason === 'RATE_LIMITED') {
        passwordlessNote.value = t('Too many sign-in attempts. Please wait a moment and try again.')
      } else {
        passwordlessNote.value = auto.message
          ? `${t('Desktop sign-in bridge failed')}: ${auto.message}`
          : t('Desktop sign-in bridge failed. Please try again or sign in with password.')
      }
      return
    }
    if (rememberUsername.value) saveLoginUsername(true, subject.value.trim() || 'admin')
    else saveLoginUsername(false, '')
    setDesktopAutoLogin(desktopAutoLogin.value)
    setDesktopPasswordlessSession(true)
    session.start(auto.session.access_token, auto.session.workspace_id, auto.session.expires_at)
    sessionStorage.removeItem('aof.desktop.manual_signout')
    await router.replace(nextDestination())
  })
}
</script>
<template>
  <section class="login-page">
    <div class="login-art">
      <FlowIllustration />
      <div class="flow-caption">
        <span>{{ t('Continuous integration') }}</span><span>{{ t('AI evaluation') }}</span><span>{{ t('Controlled delivery') }}</span>
      </div>
    </div>
    <div class="login-form">
      <form class="form-stack" @submit.prevent="submit">
        <div class="login-heading">
          <h1>{{ t('Sign in to your workspace') }}</h1>
          <p>{{ t('Use your local account to access AgentOpsFlow.') }}</p>
        </div>
        <div v-if="bootstrap.error.value" class="bootstrap-warning" role="alert">
          {{ t('Cannot load the workspace. Check the API connection.') }}
          <el-button link type="primary" :loading="bootstrap.busy.value" @click="loadWorkspace">{{ t('Try again') }}</el-button>
        </div>
        <Failure :error="login.error.value" />
        <label>{{ t('Workspace ID') }}
          <el-input ref="workspaceInput" v-model="workspace" name="workspace" autocomplete="off" required
            :disabled="login.busy.value" :prefix-icon="Boxes" :placeholder="t(bootstrap.busy.value ? 'Loading' : 'Enter workspace ID')" />
        </label>
        <label>{{ t('Subject') }}
          <el-input ref="subjectInput" v-model="subject" name="subject" autocomplete="username" required
            :disabled="login.busy.value" :prefix-icon="UserRound" :placeholder="t('Enter username')" />
        </label>
        <label>{{ t('Password') }}
          <el-input v-model="password" name="password" type="password" autocomplete="current-password" required show-password
            :disabled="login.busy.value" :prefix-icon="LockKeyhole" :placeholder="t('Enter password')" />
        </label>
        <div class="login-options">
          <el-checkbox v-model="rememberUsername" data-testid="remember-username-checkbox">
            {{ t('Remember username') }}
          </el-checkbox>
          <el-checkbox v-if="inDesktop" v-model="desktopAutoLogin" data-testid="desktop-auto-login-checkbox">
            {{ t('Auto sign-in on this PC') }}
          </el-checkbox>
        </div>
        <div v-if="passwordlessNote" class="bootstrap-warning" role="status" data-testid="desktop-passwordless-note">
          {{ passwordlessNote }}
        </div>
        <el-button native-type="submit" type="primary" :loading="login.busy.value">
          {{ t('Sign In') }}<ArrowRight v-if="!login.busy.value" :size="17" />
        </el-button>
        <el-button
          v-if="inDesktop"
          type="default"
          class="passwordless-btn"
          data-testid="desktop-passwordless-btn"
          :loading="passwordless.busy.value"
          :disabled="login.busy.value"
          @click="quickPasswordlessSignIn"
        >
          <KeyRound v-if="!passwordless.busy.value" :size="15" />{{ t('Quick Passwordless Sign-In (This PC)') }}
        </el-button>
        <p class="session-note"><ShieldCheck :size="15" />{{ t('Sign-in details stay in this tab.') }}</p>
      </form>
    </div>
  </section>
</template>

<style scoped>
.login-page {
  display: grid;
  min-height: 100vh;
  min-height: 100dvh;
  grid-template-columns: 51% 49%;
}

.login-art {
  display: grid;
  position: relative;
  justify-items: center;
  align-content: center;
  overflow: hidden;
  background: radial-gradient(ellipse at 34% 16%, #f8fbff, transparent 68%),
    linear-gradient(150deg, #e8f1ff, #e3ecff 55%, #edf0ff);
}

:root.dark .login-art { background: radial-gradient(ellipse at 42% 46%, #253a6e, #10192f 72%); }

.login-art::before {
  content: "";
  position: absolute;
  inset: 0;
  background: radial-gradient(#7390db 1px, transparent 1px) center / 22px 22px;
  opacity: .28;
  mask-image: linear-gradient(transparent 3%, black 35%, black 70%, transparent);
}

.login-art svg {
  position: relative;
  width: min(102%, 94vh, 930px);
  mask-image: linear-gradient(transparent, black 12%, black 89%, transparent);
  margin-bottom: 13px;
}

.flow-caption {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  align-items: center;
  gap: 8px 18px;
  padding-inline: 16px;
  color: #536b9f;
  font-size: 14px;
  font-weight: 550;
  position: relative;
}

:root.dark .flow-caption { color: #bbccf7; }
.flow-caption span + span::before {
  display: inline-block;
  content: "";
  width: 4px;
  height: 4px;
  background: currentcolor;
  opacity: .65;
  margin: 0 18px 3px 0;
  border-radius: 50%;
}

.login-form { display: grid; place-items: center; padding: 110px 44px 70px; }
.login-form form { width: min(100%, 390px); gap: 21px; animation: appear .28s var(--ease); }
.login-heading { margin-bottom: 11px; }
.login-heading h1 { font-size: clamp(26px, 2.2vw, 34px); letter-spacing: -.035em; }
.login-heading p { margin-top: 10px; color: var(--muted); }
.login-form label { font-size: 14px; gap: 8px; }
.login-form :deep(.el-input__wrapper) { min-height: 46px; padding-inline: 14px; border-radius: 9px; }
.login-form :deep(.el-input__prefix-inner svg) { width: 17px; height: 17px; color: var(--muted); }
.login-form :deep(.el-input__prefix .el-icon) { font-size: 17px; margin-right: 11px; }
.login-form .el-button--primary:not(.is-link) { margin-top: 6px; min-height: 46px; font-size: 15px; width: 100%; }
.login-options { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px 16px; }
.login-options :deep(.el-checkbox) { height: auto; margin-right: 0; }
.passwordless-btn { width: 100%; min-height: 42px; margin-left: 0 !important; gap: 7px; }
.login-form .session-note { display: flex; align-items: center; justify-content: center; gap: 6px; font-size: 12px; color: var(--muted); }
.bootstrap-warning { border-radius: 8px; padding: 9px 13px; color: var(--warning); font-size: 13px; background: var(--warning-bg); }
.bootstrap-warning .el-button { font-size: inherit; margin-left: 6px; }
.login-form .failure { margin: 0; }

@media (width <= 960px) {
  .login-page { grid-template-columns: 46% 54%; }
  .flow-caption { font-size: 12px; gap: 10px; }
  .flow-caption span + span::before { margin-right: 10px; }
}

@media (width <= 800px) {
  .login-art { display: none; }
  .login-page { grid-template-columns: minmax(0, 1fr); }
  .login-form { padding: 96px 24px 44px; }
}
</style>
