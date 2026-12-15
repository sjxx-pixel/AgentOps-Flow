import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia } from 'pinia'
import { nextTick } from 'vue'
import { afterEach, expect, it, vi } from 'vitest'
import DiagnosticCard from '../components/DiagnosticCard.vue'
import Deployments from '../pages/Deployments.vue'
import Settings from '../pages/Settings.vue'
import { locale } from '../i18n'

const page = (items: unknown[]) => Response.json({ items, total: items.length, page: 1, page_size: 100 })

afterEach(() => {
  vi.unstubAllGlobals()
  locale.value = 'en-US'
})

it('translates Phase 6 multi-container Compose, SSH, credential kinds, and diagnostic labels between zh-CN and en-US', async () => {
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    const path = new URL(url, 'http://localhost').pathname
    if (path.endsWith('/projects')) return page([{ id: 'p1', name: 'Demo Compose Stack' }])
    if (path.endsWith('/stack-profile')) {
      return Response.json({
        commit_sha: 'abc123456789',
        detected: null,
        overrides: {},
        effective: {
          languages: ['Python'], frameworks: ['FastAPI'], package_managers: ['pip'],
          test_runners: ['Pytest'], container_manifests: ['Docker Compose'],
          compose_files: ['docker-compose.yml'], compose_services: ['nginx', 'backend', 'mysql', 'redis'],
          detected_port: 80, container_port: 80, entry_service: 'nginx',
        },
        version_no: 1,
      })
    }
    if (path.endsWith('/environments')) {
      return page([{
        id: 'env1', name: 'prod-ssh', compose_project_name: 'aof-target-1-1-prod',
        deploy_mode: 'REPO_COMPOSE', target_type: 'REMOTE_SSH_COMPOSE',
        compose_file: 'docker-compose.yml', entry_service: 'nginx', container_port: 80,
        probe_mode: 'HTTP', health_path: '/health', ready_path: null,
        ssh_host: '203.0.113.10', ssh_port: 22, ssh_user: 'ubuntu',
        env_keys: ['DEEPSEEK_API_KEY'], require_manual_approval: true,
        locked_by_release_id: null, current_healthy_release_id: null, version_no: 1,
      }])
    }
    if (path.endsWith('/releases') || path.endsWith('/credentials') || path.endsWith('/audit-entries')) return page([])
    if (path.endsWith('/dependencies')) return Response.json({ items: [] })
    if (path.endsWith('/settings/jenkins')) return Response.json({ url: null, credential_id: null })
    if (path.endsWith('/settings/models')) return Response.json({ endpoint: null, model: null, credential_id: null })
    return page([])
  }))

  const dep = mount(Deployments, { global: { plugins: [createPinia(), ElementPlus], stubs: { RouterLink: true } } })
  await flushPromises()
  dep.getComponent({ name: 'ElSelect' }).vm.$emit('update:modelValue', 'p1')
  await flushPromises()

  expect(dep.text()).toContain('Repository Multi-Container Compose')
  expect(dep.text()).toContain('Remote Linux SSH')
  expect(dep.text()).toContain('ubuntu@203.0.113.10:22')

  locale.value = 'zh-CN'
  await nextTick()
  expect(dep.text()).toContain('仓库多容器 Compose')
  expect(dep.text()).toContain('远端 Linux SSH')
  expect(dep.text()).toContain('新建环境')
  dep.unmount()

  const diag = mount(DiagnosticCard, {
    props: {
      busy: false,
      report: {
        id: 'd1', created_at: '2026-12-12T00:00:00Z', eval_run_id: null,
        facts_json: { run_status: 'FAILED', untrusted_console_tail: 'log line' },
        hypotheses_json: [], confidence: null, root_cause_category: null,
        recommended_fixes_json: [], suggested_cases_json: [], feedback_status: 'UNRATED',
      },
    },
    global: { plugins: [ElementPlus] },
  })
  expect(diag.text()).toContain('不可信控制台日志摘要（已脱敏）')
  locale.value = 'en-US'
  await nextTick()
  expect(diag.text()).toContain('Untrusted Console Excerpt (Redacted)')
  diag.unmount()

  const settings = mount(Settings, { global: { plugins: [createPinia(), ElementPlus] } })
  await flushPromises()
  locale.value = 'zh-CN'
  await nextTick()
  expect(settings.text()).toContain('凭据库')
  settings.unmount()
})
