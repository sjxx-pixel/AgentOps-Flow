<script setup lang="ts">
import { reactive, ref } from 'vue'
import { KeyRound, ShieldCheck } from 'lucide-vue-next'
import { ApiError, useApi } from '../api'
import { useAction } from '../async'
import {
  desktopBootstrapSessionDetailed,
  getDesktopAutoLogin,
  getDesktopCustomPasswordHint,
  isDesktopRuntime,
  setDesktopAutoLogin,
  setDesktopCustomPasswordHint,
} from '../desktop'
import { t } from '../i18n'
import Failure from './Failure.vue'

const api = useApi()
const inDesktop = isDesktopRuntime()
const customPasswordActive = ref(inDesktop && getDesktopCustomPasswordHint())
const autoLogin = ref(!customPasswordActive.value && getDesktopAutoLogin())
const checkingAutoLogin = ref(false)
const autoLoginNotice = ref('')
const saving = useAction()
const savedMsg = ref('')
const form = reactive({
  current_password: '',
  new_password: '',
  confirm_password: '',
})

async function onToggleAutoLogin(val: boolean | string | number) {
  const enabled = Boolean(val)
  autoLoginNotice.value = ''
  if (!enabled) {
    autoLogin.value = false
    setDesktopAutoLogin(false)
    return
  }
  if (!inDesktop) return
  checkingAutoLogin.value = true
  try {
    const outcome = await desktopBootstrapSessionDetailed()
    if (outcome.ok) {
      customPasswordActive.value = false
      autoLogin.value = true
      setDesktopAutoLogin(true)
      return
    }
    autoLogin.value = false
    setDesktopAutoLogin(false)
    if (outcome.reason === 'CUSTOM_PASSWORD_ACTIVE') {
      customPasswordActive.value = true
      autoLoginNotice.value = t('Custom password is active on this device; passwordless auto sign-in cannot be enabled.')
    } else if (outcome.reason === 'RATE_LIMITED') {
      autoLoginNotice.value = t('Too many sign-in attempts. Please wait a moment and try again.')
    } else {
      autoLoginNotice.value = outcome.message || t('Desktop sign-in bridge failed. Please try again or sign in with password.')
    }
  } finally {
    checkingAutoLogin.value = false
  }
}

function submitPassword() {
  return saving.run(async () => {
    savedMsg.value = ''
    autoLoginNotice.value = ''
    if (form.new_password.length < 8) {
      throw new ApiError(422, 'PASSWORD_TOO_SHORT', t('Password must be at least 8 characters.'))
    }
    if (form.new_password !== form.confirm_password) {
      throw new ApiError(422, 'PASSWORD_MISMATCH', t('The two passwords do not match.'))
    }
    const body: Record<string, string> = { new_password: form.new_password }
    if (form.current_password) body.current_password = form.current_password
    await api.json<{ updated: boolean }>('/auth/password', {
      method: 'POST',
      body,
    })
    form.current_password = ''
    form.new_password = ''
    form.confirm_password = ''
    if (inDesktop) {
      customPasswordActive.value = true
      setDesktopCustomPasswordHint(true)
      autoLogin.value = false
      setDesktopAutoLogin(false)
    }
    savedMsg.value = t('Local admin password updated. Please use your new password next time you sign in.')
  })
}
</script>

<template>
  <section class="panel account-security">
    <div class="section-head">
      <h2><ShieldCheck :size="18" /> {{ t('Account & Login') }}</h2>
    </div>

    <div v-if="inDesktop" class="pref-card section-gap" data-testid="desktop-auto-login-setting">
      <div class="pref-row">
        <div>
          <strong>{{ t('Auto sign-in on this PC') }}</strong>
          <p class="meta">
            {{ t('Optional convenience for single-user personal PCs (OFF by default). Works only while using the local installation key; setting a custom password automatically turns this off.') }}
          </p>
        </div>
        <el-switch
          :model-value="autoLogin"
          :disabled="customPasswordActive || checkingAutoLogin"
          :loading="checkingAutoLogin"
          data-testid="desktop-auto-login-switch"
          @change="onToggleAutoLogin"
        />
      </div>
      <p
        v-if="customPasswordActive || autoLoginNotice"
        class="pref-warn"
        role="status"
        data-testid="desktop-auto-login-notice"
      >
        {{ autoLoginNotice || t('Custom password is active on this device; passwordless auto sign-in cannot be enabled.') }}
      </p>
    </div>

    <div class="section-gap">
      <h3><KeyRound :size="16" /> {{ t('Set or Change Local Admin Password') }}</h3>
      <p class="meta">
        {{ t('Leave current password blank on first-time setup when signed in via the default Desktop installation key. Once a custom password is set, changing it again requires your current password.') }}
      </p>
    </div>

    <Failure :error="saving.error.value" />
    <div v-if="savedMsg" class="callout section-gap" role="status" data-testid="password-updated-banner">
      {{ savedMsg }}
    </div>

    <form class="form-stack section-gap password-form" data-testid="change-password-form" @submit.prevent="submitPassword">
      <label>{{ t('Current Password (optional on first Desktop setup)') }}
        <el-input v-model="form.current_password" type="password" autocomplete="current-password" show-password />
      </label>
      <label>{{ t('New Password (at least 8 characters)') }}
        <el-input v-model="form.new_password" type="password" autocomplete="new-password" required show-password />
      </label>
      <label>{{ t('Confirm New Password') }}
        <el-input v-model="form.confirm_password" type="password" autocomplete="new-password" required show-password />
      </label>
      <div class="toolbar">
        <el-button type="primary" native-type="submit" :loading="saving.busy.value">
          {{ t('Update Password') }}
        </el-button>
      </div>
    </form>
  </section>
</template>

<style scoped>
.account-security h2, .account-security h3 { display: inline-flex; align-items: center; gap: 8px; }
.pref-card { padding: 14px 16px; border-radius: 10px; border: 1px solid var(--border); background: var(--subtle); display: grid; gap: 8px; }
.pref-row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px 16px; }
.pref-row > div { flex: 1 1 260px; min-width: 0; }
.pref-warn { font-size: 12.5px; color: var(--warning); background: var(--warning-bg); padding: 8px 10px; border-radius: 7px; }
.password-form { max-width: 460px; }
.callout { padding: 12px 14px; border-radius: 10px; background: var(--el-color-success-light-9, rgba(47, 133, 90, 0.12)); border: 1px solid var(--el-color-success-light-5, rgba(47, 133, 90, 0.25)); color: var(--el-color-success-dark-2, #2f855a); font-size: 13px; }
</style>
