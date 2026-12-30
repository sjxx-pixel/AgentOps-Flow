import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import { locale } from '../i18n'
import Datasets from '../pages/Datasets.vue'
import { useSession } from '../session'

const overlay = {
  props: ['modelValue', 'title'],
  template: '<div v-if="modelValue"><slot /><slot name="footer" /></div>',
}

describe('v1.7 Test Agent independent NATIVE_LLM generation parameter controls', () => {
  const wrappers: VueWrapper[] = []

  beforeEach(() => {
    locale.value = 'en-US'
    localStorage.clear()
  })

  afterEach(() => {
    while (wrappers.length) wrappers.pop()?.unmount()
    vi.unstubAllGlobals()
  })

  it('defaults NATIVE_LLM to 4/8192/120, exposes collapsible advanced controls, and isolates NATIVE_TEMPLATE payloads', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    useSession(pinia).start('tok', 'ws-1', '2099-01-01T00:00:00Z')

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/', component: { template: '<div />' } },
        { path: '/datasets', component: Datasets },
      ],
    })
    await router.push('/datasets')
    await router.isReady()

    const generateCalls: Record<string, unknown>[] = []

    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.includes('/projects')) {
        return Response.json({
          items: [{ id: 'proj-1', name: 'Order Support', status: 'ACTIVE', source_kind: 'GIT_BOUND' }],
          total: 1, page: 1, page_size: 100,
        })
      }
      if (url.includes('/playbooks')) {
        return Response.json([
          {
            playbook_id: 'core-agent-eval',
            version: '1.0.1',
            name: 'Core Agent Evaluation Playbook',
            description: 'Static playbook',
            schema_version: 1,
            version_sha256: 'a'.repeat(64),
            source_attribution: [],
            methodology_tags: ['istqb_bva'],
            required_inputs: ['project_context'],
            allowed_operations: [],
            grader_selection_rules: {},
            anti_circularity_checks: [],
            probes: [],
            bundled_files: {},
          },
        ])
      }
      if (url.includes('/knowledge/snapshots')) {
        return Response.json([])
      }
      if (url.includes('/settings/models')) {
        return Response.json({
          endpoint: null,
          model: null,
          credential_id: null,
          default_profile_id: 'p-openai',
          profiles: [
            {
              id: 'p-openai',
              name: 'OpenAI Compat',
              vendor: 'openai',
              protocol: 'openai_compatible',
              endpoint: 'https://llm.example.test/v1',
              model: 'gpt-test',
            },
          ],
        })
      }
      if (url.includes('/datasets?') && (!init?.method || init.method === 'GET')) {
        return Response.json({
          items: [{ id: 'ds-1', project_id: 'proj-1', name: 'Support Suite', sensitivity_level: 'INTERNAL', allow_external_llm: true }],
          total: 1, page: 1, page_size: 100,
        })
      }
      if (url.endsWith('/datasets/ds-1/generate-candidates') && init?.method === 'POST') {
        const body = JSON.parse(String(init.body)) as Record<string, unknown>
        generateCalls.push(body)
        return Response.json(
          {
            generation_run: {
              id: 'gr-1',
              created_at: '2026-12-25T00:00:00Z',
              workspace_id: 'ws-1',
              project_id: 'proj-1',
              dataset_id: 'ds-1',
              version_no: 1,
              requested_by: 'u-1',
              producer: body.producer,
              status: 'SUCCEEDED',
              playbook_id: 'core-agent-eval',
              playbook_version: '1.0.1',
              playbook_sha256: 'a'.repeat(64),
              context_sha256: 'b'.repeat(64),
              generation_config_json: body,
              source_manifest_json: {},
              probe_applicability_json: [],
              egress_json: {},
              request_sha256: 'c'.repeat(64),
              candidate_count: 0,
              rejected_draft_count: 0,
              cost_usd: null,
              error_message: null,
              finished_at: '2026-12-25T00:00:01Z',
            },
            candidates: [],
            rejected: [],
          },
          { status: 201 },
        )
      }
      if (url.includes('/datasets/ds-1/versions')) {
        return Response.json({ items: [], total: 0, page: 1, page_size: 100 })
      }
      return Response.json([])
    }))

    const wrapper = mount(Datasets, {
      global: { plugins: [pinia, router, ElementPlus], stubs: { ElDialog: overlay, ElDrawer: overlay } },
    })
    wrappers.push(wrapper)
    await flushPromises()

    await wrapper.find('[data-testid="open-candidates-btn"]').trigger('click')
    await flushPromises()
    await wrapper.find('[data-testid="generate-candidates-btn"]').trigger('click')
    await flushPromises()

    const vm = wrapper.vm as unknown as {
      genForm: {
        producer: 'NATIVE_TEMPLATE' | 'NATIVE_LLM'
        max_candidates: number
        max_tokens: number
        timeout_seconds: number
      }
      openGenerateDialog: () => void
      submit: () => Promise<void>
    }

    // 1. Default NATIVE_TEMPLATE hides advanced LLM params and omits max_tokens/timeout_seconds
    expect(vm.genForm.producer).toBe('NATIVE_TEMPLATE')
    expect(vm.genForm.max_candidates).toBe(12)
    expect(wrapper.find('[data-testid="toggle-advanced-gen-params"]').exists()).toBe(false)

    await vm.submit()
    await flushPromises()
    expect(generateCalls).toHaveLength(1)
    expect(generateCalls[0]).toMatchObject({ producer: 'NATIVE_TEMPLATE', max_candidates: 12 })
    expect(generateCalls[0]).not.toHaveProperty('max_tokens')
    expect(generateCalls[0]).not.toHaveProperty('timeout_seconds')

    // 2. Reopen and switch to NATIVE_LLM -> defaults shift to 4 / 8192 / 120 and panel starts collapsed
    vm.openGenerateDialog()
    await flushPromises()
    vm.genForm.producer = 'NATIVE_LLM'
    await flushPromises()

    expect(vm.genForm.max_candidates).toBe(4)
    expect(vm.genForm.max_tokens).toBe(8192)
    expect(vm.genForm.timeout_seconds).toBe(120)
    const toggleBtn = wrapper.find('[data-testid="toggle-advanced-gen-params"]')
    expect(toggleBtn.exists()).toBe(true)
    expect(wrapper.find('[data-testid="advanced-gen-params-panel"]').exists()).toBe(false)

    // 3. Expand advanced panel -> inspect controls & scope disclaimer
    await toggleBtn.trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="advanced-gen-params-panel"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="gen-max-tokens"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="gen-timeout-seconds"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('Diagnostics, remediation, and Judge defaults remain unaffected')

    // 4. Customize overrides and submit -> payload includes max_candidates, max_tokens, timeout_seconds
    vm.genForm.max_candidates = 6
    vm.genForm.max_tokens = 4096
    vm.genForm.timeout_seconds = 90
    await vm.submit()
    await flushPromises()

    expect(generateCalls).toHaveLength(2)
    expect(generateCalls[1]).toMatchObject({
      producer: 'NATIVE_LLM',
      max_candidates: 6,
      max_tokens: 4096,
      timeout_seconds: 90,
    })

    // 5. Reset Defaults restores 4 / 8192 / 120
    vm.openGenerateDialog()
    await flushPromises()
    vm.genForm.producer = 'NATIVE_LLM'
    await flushPromises()
    await wrapper.find('[data-testid="toggle-advanced-gen-params"]').trigger('click')
    await flushPromises()
    vm.genForm.max_candidates = 9
    vm.genForm.max_tokens = 16384
    vm.genForm.timeout_seconds = 240
    await wrapper.find('[data-testid="reset-gen-defaults-btn"]').trigger('click')
    await flushPromises()
    expect(vm.genForm.max_candidates).toBe(4)
    expect(vm.genForm.max_tokens).toBe(8192)
    expect(vm.genForm.timeout_seconds).toBe(120)
  })
})
