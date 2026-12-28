<script setup lang="ts">
import { computed, watch } from 'vue'
import { KeyRound, Network } from 'lucide-vue-next'
import type { ApiError } from '../api'
import {
  gitHttpCredentialKinds,
  gitSshCredentialKinds,
  isSshGitUrl,
  type Credential,
  type Provider,
} from '../contracts'
import { isDesktopRuntime } from '../desktop'
import { t } from '../i18n'
import Failure from './Failure.vue'

const provider = defineModel<Provider>('provider', { required: true })
const repositoryUrl = defineModel<string>('repositoryUrl', { required: true })
const defaultBranch = defineModel<string>('defaultBranch', { required: true })
const credentialId = defineModel<string | null>('credentialId', { required: true })

const props = withDefaults(defineProps<{
  credentials: Credential[]
  credentialsLoading?: boolean
  credentialsError?: ApiError
  inDesktop?: boolean
  disabled?: boolean
}>(), {
  credentialsLoading: false,
  credentialsError: undefined,
  inDesktop: undefined,
  disabled: false,
})

const emit = defineEmits<{ navigateSettings: [section: 'git' | 'credentials'] }>()

const desktopMode = computed(() => props.inDesktop ?? isDesktopRuntime())

const providerOptions = computed<{ value: Provider; label: string }[]>(() => {
  const list: { value: Provider; label: string }[] = [
    { value: 'github', label: t('github') },
    { value: 'gitee', label: t('gitee') },
    { value: 'gitlab', label: t('gitlab') },
    { value: 'gitea', label: t('gitea') },
    { value: 'generic_git', label: t('generic_git') },
  ]
  if (!desktopMode.value || provider.value === 'local') {
    list.push({ value: 'local', label: t('Local Git (Server Mount)') })
  }
  return list
})

const isRawSsh = computed(() => provider.value !== 'local' && isSshGitUrl(repositoryUrl.value))
const sshUnsupportedOnProvider = computed(() => isRawSsh.value && provider.value !== 'generic_git')
const isSsh = computed(() => provider.value === 'generic_git' && isSshGitUrl(repositoryUrl.value))
const isSelfHostedProvider = computed(() => ['gitlab', 'gitea', 'generic_git'].includes(provider.value))

const allowedCredentialKinds = computed<readonly string[]>(() =>
  isSsh.value ? gitSshCredentialKinds : gitHttpCredentialKinds,
)

const filteredCredentials = computed(() =>
  props.credentials.filter(item => allowedCredentialKinds.value.includes(item.kind.toLowerCase())),
)

const urlPlaceholder = computed(() => {
  switch (provider.value) {
    case 'local':
      return desktopMode.value ? 'D:\\Work\\my-repo' : '/mnt/demo-repos/…'
    case 'github':
      return 'https://github.com/org/repo.git'
    case 'gitee':
      return 'https://gitee.com/org/repo.git'
    case 'gitlab':
      return 'https://gitlab.company.internal/group/repo.git'
    case 'gitea':
      return 'https://git.company.internal/org/repo.git'
    case 'generic_git':
      return 'https://git.internal/org/repo.git  /  git@git.internal:org/repo.git'
  }
})

function switchToGenericGit() {
  provider.value = 'generic_git'
}

watch([provider, isSsh], () => {
  if (provider.value === 'local') {
    credentialId.value = null
    return
  }
  if (credentialId.value && !filteredCredentials.value.some(item => item.id === credentialId.value)) {
    credentialId.value = null
  }
})
</script>

<template>
  <div class="git-source-fields form-stack" data-testid="git-source-fields">
    <div class="grid">
      <label>{{ t('Provider') }}
        <el-select v-model="provider" :disabled="disabled" data-testid="git-provider-select">
          <el-option v-for="item in providerOptions" :key="item.value" :label="item.label" :value="item.value" />
        </el-select>
      </label>
      <label>{{ t('Default branch') }}
        <el-input v-model="defaultBranch" :disabled="disabled" required />
      </label>
    </div>

    <label>{{ t('Repository') }}
      <el-input
        v-model="repositoryUrl"
        :disabled="disabled"
        required
        data-testid="git-repo-url-input"
        :placeholder="urlPlaceholder"
      />
    </label>

    <el-alert
      v-if="sshUnsupportedOnProvider"
      type="warning"
      show-icon
      :closable="false"
      data-testid="git-ssh-provider-warning"
      :title="t('SSH URLs are only supported with the Generic Git (HTTPS / SSH) provider')"
    >
      <div class="ssh-switch-row">
        <span>{{ t('REST providers (GitHub, Gitee, GitLab, Gitea) require an HTTPS/HTTP URL. Switch to Generic Git to use SSH + git_ssh keys.') }}</span>
        <el-button
          size="small"
          type="primary"
          plain
          data-testid="switch-to-generic-git-btn"
          :disabled="disabled"
          @click="switchToGenericGit"
        >
          {{ t('Switch to Generic Git (HTTPS / SSH)') }}
        </el-button>
      </div>
    </el-alert>

    <template v-if="provider !== 'local'">
      <label>
        <span class="cred-label-row">
          <span>{{ t(isSsh ? 'Git SSH Private Key Credential' : 'Credential') }}</span>
          <el-tag v-if="isSsh" size="small" type="info" effect="plain" data-testid="git-ssh-mode-tag">SSH · git_ssh</el-tag>
        </span>
        <el-select
          v-model="credentialId"
          :disabled="disabled"
          :placeholder="t(isSsh ? 'Select a git_ssh private key credential' : 'None')"
          clearable
          filterable
          :value-on-clear="null"
          :loading="credentialsLoading"
          data-testid="git-credential-select"
        >
          <el-option
            v-for="item in filteredCredentials"
            :key="item.id"
            :label="`${item.name} (${t(item.kind)})`"
            :value="item.id"
          />
        </el-select>
      </label>

      <div class="git-policy-hint" data-testid="git-network-inline-hint">
        <span class="meta">
          <template v-if="isSsh">
            {{ t('SSH checkout uses dedicated git_ssh keys (separate from deployment server keys) and workspace ssh_known_hosts.') }}
          </template>
          <template v-else-if="isSelfHostedProvider">
            {{ t('Internal / self-hosted Git servers must be allowlisted in Git & Network settings (custom CA PEM also supported; no insecure TLS skip).') }}
          </template>
          <template v-else>
            {{ t('Use an HTTPS URL with a PAT credential here, or choose Generic Git (HTTPS / SSH) for SSH URLs. Manage internal hosts & ssh_known_hosts in Git & Network settings.') }}
          </template>
        </span>
        <div class="hint-links">
          <RouterLink
            :to="{ path: '/settings', query: { section: 'git' } }"
            class="inline-settings-link"
            data-testid="git-settings-inline-link"
            @click="emit('navigateSettings', 'git')"
          >
            <Network :size="13" />{{ t('Settings -> Git & Network') }}
          </RouterLink>
          <RouterLink
            :to="{ path: '/settings', query: { section: 'credentials' } }"
            class="inline-settings-link"
            data-testid="git-creds-inline-link"
            @click="emit('navigateSettings', 'credentials')"
          >
            <KeyRound :size="13" />{{ t('Credentials Vault') }}
          </RouterLink>
        </div>
      </div>

      <Failure v-if="credentialsError?.status !== 403" :error="credentialsError" />
    </template>
  </div>
</template>

<style scoped>
.cred-label-row {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.git-policy-hint {
  display: grid;
  gap: 6px;
  padding: 10px 12px;
  border-radius: 9px;
  background: var(--subtle);
  border: 1px solid var(--border);
  font-size: 12.5px;
}
.hint-links {
  display: flex;
  flex-wrap: wrap;
  gap: 14px;
}
.inline-settings-link {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 12.5px;
  font-weight: 550;
}
.ssh-switch-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-top: 4px;
}
@media (width > 540px) {
  .grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
</style>
