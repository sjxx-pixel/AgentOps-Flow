<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { ArrowRight, Boxes, LockKeyhole, ShieldCheck, UserRound } from 'lucide-vue-next'
import FlowIllustration from '../components/FlowIllustration.vue'
import { useRoute, useRouter } from 'vue-router'
import { ApiError, useApi } from '../api'
import { useAction } from '../async'
import { t } from '../i18n'
import { useSession } from '../session'
import Failure from '../components/Failure.vue'

const api = useApi()
const session = useSession()
const router = useRouter()
const route = useRoute()
const workspace = ref('')
const subject = ref('')
const password = ref('')
const bootstrap = useAction()
const login = useAction()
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
onMounted(loadWorkspace)
function submit() {
  return login.run(async () => {
    if (!workspace.value.trim()) throw new ApiError(0, 'WORKSPACE_REQUIRED', '')
    const grant = await api.json<{ access_token: string; expires_at: string }>('/auth/login', {
      method: 'POST', public: true, workspace: workspace.value.trim(),
      body: { subject: subject.value.trim(), password: password.value },
    })
    session.start(grant.access_token, workspace.value.trim(), grant.expires_at)
    password.value = ''
    const next = route.query.next
    await router.replace(typeof next === 'string' && /^\/(?!\/)/.test(next) ? next : '/')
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
        <el-button native-type="submit" type="primary" :loading="login.busy.value">
          {{ t('Sign In') }}<ArrowRight v-if="!login.busy.value" :size="17" />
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
  align-items: center;
  gap: 18px;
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
