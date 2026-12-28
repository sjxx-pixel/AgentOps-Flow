import { defineStore } from 'pinia'
import { ref } from 'vue'

export const useSession = defineStore('session', () => {
  const token = ref(sessionStorage.getItem('aof.token') || '')
  const workspace = ref(sessionStorage.getItem('aof.workspace') || '')
  const expiresAt = ref(sessionStorage.getItem('aof.expires') || '')
  function start(accessToken: string, workspaceId: string, expiry: string) {
    token.value = accessToken
    workspace.value = workspaceId
    expiresAt.value = expiry
    sessionStorage.setItem('aof.token', accessToken)
    sessionStorage.setItem('aof.workspace', workspaceId)
    sessionStorage.setItem('aof.expires', expiry)
  }
  function end() {
    token.value = workspace.value = expiresAt.value = ''
    for (const key of ['token', 'workspace', 'expires']) sessionStorage.removeItem('aof.' + key)
  }
  function authenticated() {
    return !!token.value && !!workspace.value && Date.parse(expiresAt.value) > Date.now()
  }
  return { token, workspace, expiresAt, start, end, authenticated }
})