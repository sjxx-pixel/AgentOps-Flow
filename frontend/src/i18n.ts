import { ref, watchEffect } from 'vue'
import { desktopSetTrayLocale } from './desktop'

import { english } from './locales/enUS'
import { chinesePart1 } from './locales/zhCN_part1'
import { chinesePart2 } from './locales/zhCN_part2'
import { chinesePart3 } from './locales/zhCN_part3'
import { chinesePart4 } from './locales/zhCN_part4'

const chinese: Record<string, string> = { ...chinesePart1, ...chinesePart2, ...chinesePart3, ...chinesePart4 }

function initialLocale(): 'zh-CN' | 'en-US' {
  const saved = localStorage.getItem('aof.locale')
  if (saved === 'zh-CN' || saved === 'en-US') return saved
  return typeof navigator !== 'undefined' && navigator.language?.toLowerCase().startsWith('zh') ? 'zh-CN' : 'en-US'
}
export const locale = ref<'zh-CN' | 'en-US'>(initialLocale())
export const dark = ref(localStorage.getItem('aof.theme') === 'dark')
watchEffect(() => {
  document.documentElement.lang = locale.value
  localStorage.setItem('aof.locale', locale.value)
  document.documentElement.classList.toggle('dark', dark.value)
  localStorage.setItem('aof.theme', dark.value ? 'dark' : 'light')
  void desktopSetTrayLocale(locale.value)
})
export function t(key: string) {
  if (locale.value === 'zh-CN' && chinese[key]) return chinese[key]
  return english[key] ?? key
}
export function time(value?: string | null) {
  return value ? new Intl.DateTimeFormat(locale.value, { dateStyle: 'medium', timeStyle: 'medium' }).format(new Date(value)) : '—'
}
export function number(value: number | string | null) {
  return value === null ? '—' : new Intl.NumberFormat(locale.value, { maximumFractionDigits: 6 }).format(Number(value))
}
