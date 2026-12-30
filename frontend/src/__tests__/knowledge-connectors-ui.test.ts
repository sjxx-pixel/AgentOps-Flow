import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import { locale } from '../i18n'
import Knowledge from '../pages/Knowledge.vue'
import { useSession } from '../session'

const overlay = { props: ['modelValue', 'title'], template: '<div v-if="modelValue"><slot /><slot name="footer" /></div>' }

function makeRouter() {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/', component: { template: '<div />' } },
      { path: '/knowledge', component: Knowledge },
    ],
  })
  void router.push('/knowledge')
  return router
}

describe('v1.6-A P11-A Knowledge Sources, Snapshots, and Authority Conflict UI', () => {
  const wrappers: VueWrapper[] = []

  beforeEach(() => {
    locale.value = 'zh-CN'
    localStorage.clear()
  })

  afterEach(() => {
    while (wrappers.length) wrappers.pop()?.unmount()
    vi.unstubAllGlobals()
  })

  it('renders ownership scope, honest T4 limitation badges, connection test, and authority conflict check', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    useSession(pinia).start('tok', 'ws-1', '2099-01-01T00:00:00Z')
    const router = makeRouter()
    await router.isReady()

    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.includes('/projects')) {
        return Response.json({ items: [], total: 0, page: 1, page_size: 100 })
      }
      if (url.endsWith('/knowledge/sources')) {
        return Response.json([
          {
            id: 'src-1', created_at: '2026-12-16T10:00:00Z', workspace_id: 'ws-1', project_id: null,
            ownership_scope: 'WORKSPACE_SHARED', version_no: 1, name: 'Refund Specs',
            connector_kind: 'LOCAL_FILE', authority_tier: 'T1', sensitivity_level: 'INTERNAL',
            allow_external_llm: false, credential_id: null,
            config_json: { file_boundary_kind: 'CONTROL_PLANE_ROOT', relative_path: '.' },
            enabled_capabilities_json: ['TEST_CONNECTION', 'READ_ITEMS'],
            effective_capabilities: ['TEST_CONNECTION', 'READ_ITEMS'],
            read_budget_json: { max_items: 50, max_bytes: 524288, max_item_bytes: 32768, timeout_seconds: 10 },
            status: 'ACTIVE',
          },
        ])
      }
      if (url.endsWith('/knowledge/snapshots')) {
        return Response.json([
          {
            id: 'snap-t1', created_at: '2026-12-16T10:01:00Z', workspace_id: 'ws-1', source_id: 'src-1',
            project_id: null, ownership_scope: 'WORKSPACE_SHARED', connector_kind: 'LOCAL_FILE',
            authority_tier: 'T1', sensitivity_level: 'INTERNAL', allow_external_llm: false,
            version_strength: 'OBSERVED_HASH', coverage_status: 'COMPLETE', observed_total_items: 2,
            captured_item_count: 2, captured_bytes: 256, truncated: false, source_version_label: 'cp-fs:1',
            retrieval_config_json: {}, retrieval_config_sha256: 'a'.repeat(64), content_sha256: '1'.repeat(64),
            limitation_badges_json: ['EXTERNAL_LLM_DISALLOWED'], provenance_json: {},
          },
          {
            id: 'snap-t4', created_at: '2026-12-16T10:02:00Z', workspace_id: 'ws-1', source_id: 'src-2',
            project_id: null, ownership_scope: 'WORKSPACE_SHARED', connector_kind: 'MILVUS_REST',
            authority_tier: 'T4', sensitivity_level: 'INTERNAL', allow_external_llm: false,
            version_strength: 'OBSERVED_HASH', coverage_status: 'UNKNOWN', observed_total_items: null,
            captured_item_count: 1, captured_bytes: 128, truncated: false, source_version_label: 'milvus:1',
            retrieval_config_json: {}, retrieval_config_sha256: 'b'.repeat(64), content_sha256: '2'.repeat(64),
            limitation_badges_json: ['RUNTIME_GROUNDEDNESS_ONLY', 'COVERAGE_UNKNOWN'], provenance_json: {},
          },
        ])
      }
      if (url.endsWith('/sources/src-1/test-connection') && init?.method === 'POST') {
        return Response.json({
          source_id: 'src-1', ok: true, version_strength: 'OBSERVED_HASH',
          source_version_label: 'cp-root:kb', observed_total_items: 2, detail: 'Verified', provenance_json: {},
        })
      }
      if (url.includes('/credentials')) {
        return Response.json({
          items: [
            { id: 'cred-http-1', name: 'HTTP Read-Only Token', kind: 'knowledge_http', created_at: '2026-12-16T10:00:00Z' },
          ],
          total: 1,
          page: 1,
          page_size: 20,
        })
      }
      if (url.includes('/local-workspace/hosts')) {
        return Response.json({ items: [], total: 0, page: 1, page_size: 20 })
      }
      return Response.json([])
    }))

    const wrapper = mount(Knowledge, {
      global: { plugins: [pinia, router, ElementPlus], stubs: { ElDialog: overlay } },
    })
    wrappers.push(wrapper)
    await flushPromises()

    expect(wrapper.text()).toContain('Refund Specs')
    expect(wrapper.text()).toContain('工作区共享')
    expect(wrapper.text()).toContain('控制面授权目录')
    expect(wrapper.text()).toContain('仅运行时忠实度（非权威真值）')
    expect(wrapper.text()).toContain('覆盖率未知')

    const testBtn = wrapper.findAll('button').find(b => b.text().includes('测试只读连接'))
    expect(testBtn).toBeDefined()
    await testBtn!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('Verified')

    // F-15: Open source dialog, switch to HTTP_API, verify auth_scheme selector is exposed and auto-enables bearer on credential selection
    const createBtn = wrapper.find('[data-testid="add-knowledge-source-btn"]')
    expect(createBtn.exists()).toBe(true)
    await createBtn.trigger('click')
    await flushPromises()

    const vm = wrapper.vm as unknown as {
      form: { connector_kind: string; credential_id: string; auth_scheme: string }
      onConnectorKindChange: () => void
      onCredentialChange: (id: string) => void
    }
    vm.form.connector_kind = 'HTTP_API'
    vm.onConnectorKindChange()
    await flushPromises()
    expect(wrapper.text()).toContain('认证方式')
    expect(vm.form.auth_scheme).toBe('none')

    vm.form.credential_id = 'cred-http-1'
    vm.onCredentialChange('cred-http-1')
    await flushPromises()
    expect(vm.form.auth_scheme).toBe('bearer')
  })
})
