import { ref } from 'vue'

export type GuideChapterId =
  | 'quickstart'
  | 'local-dev'
  | 'eval-gate'
  | 'ci-mcp'
  | 'troubleshooting'

export const QUICK_START_DISMISSED_KEY = 'aof.quickstart.dismissed'

function readDismissed(): boolean {
  try {
    return localStorage.getItem(QUICK_START_DISMISSED_KEY) === '1'
  } catch {
    return false
  }
}

export const userGuideOpen = ref(false)
export const userGuideChapter = ref<GuideChapterId>('quickstart')
export const quickStartDismissed = ref<boolean>(readDismissed())

export function openUserGuide(chapter?: GuideChapterId) {
  if (chapter) userGuideChapter.value = chapter
  userGuideOpen.value = true
}

export function closeUserGuide() {
  userGuideOpen.value = false
}

export function syncQuickStartDismissed(): boolean {
  const next = readDismissed()
  quickStartDismissed.value = next
  return next
}

export function dismissQuickStart() {
  quickStartDismissed.value = true
  try {
    localStorage.setItem(QUICK_START_DISMISSED_KEY, '1')
  } catch {
    // Ignore storage restrictions.
  }
}

export function restoreQuickStart() {
  quickStartDismissed.value = false
  try {
    localStorage.removeItem(QUICK_START_DISMISSED_KEY)
  } catch {
    // Ignore storage restrictions.
  }
}

export function resetUserGuideState() {
  userGuideOpen.value = false
  userGuideChapter.value = 'quickstart'
  syncQuickStartDismissed()
}
