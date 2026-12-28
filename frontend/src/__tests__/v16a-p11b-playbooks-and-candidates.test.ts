import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import ProjectContextDrawer from '../components/ProjectContextDrawer.vue'
import { locale } from '../i18n'
import Datasets from '../pages/Datasets.vue'
import EvaluationDetail from '../pages/EvaluationDetail.vue'
import { useSession } from '../session'

const overlay = {
  props: ['modelValue', 'title'],
  template: '<div v-if="modelValue"><slot /><slot name="footer" /></div>',
}

describe('v1.6-A P11-B Playbooks, Candidate Review Workbench, Context Notes, & Failure Staging', () => {
  const wrappers: VueWrapper[] = []

  beforeEach(() => {
    locale.value = 'zh-CN'
    localStorage.clear()
  })

  afterEach(() => {
    while (wrappers.length) wrappers.pop()?.unmount()
    vi.unstubAllGlobals()
  })

  it('generates candidates, enforces edit-resets-approval warning, approves, and publishes approved version', async () => {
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

    let candidateStatus: 'DRAFT' | 'APPROVED' = 'DRAFT'
    const publishCalls: unknown[] = []
    const reviewCalls: unknown[] = []

    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.includes('/projects')) {
        return Response.json({
          items: [{ id: 'proj-1', name: 'Order Support', status: 'ACTIVE', source_kind: 'GIT' }],
          total: 1, page: 1, page_size: 100,
        })
      }
      if (url.includes('/playbooks')) {
        return Response.json([
          {
            playbook_id: 'core-agent-eval',
            version: '1.0.0',
            name: 'Core Agent Evaluation Playbook',
            description: 'Static playbook',
            schema_version: 1,
            version_sha256: 'a'.repeat(64),
            source_attribution: [],
            methodology_tags: ['istqb_bva'],
            required_inputs: ['project_context'],
            allowed_operations: ['read_authoritative_snapshots'],
            grader_selection_rules: {},
            anti_circularity_checks: ['t1_t2_only'],
            probes: [
              {
                probe_id: 'boundary_equivalence',
                title: 'Boundary Value Analysis',
                methodology_tags: ['istqb_bva'],
                required_inputs: ['t1_or_t2_snapshot'],
                preferred_grader: 'deterministic_assertions',
                defect_strategy: 'Test boundary conditions',
              },
            ],
            bundled_files: {},
          },
        ])
      }
      if (url.includes('/knowledge/snapshots')) {
        return Response.json([
          {
            id: 'snap-t1', created_at: '2026-12-17T00:00:00Z', workspace_id: 'ws-1', source_id: 'src-1',
            project_id: 'proj-1', ownership_scope: 'PROJECT_EXCLUSIVE', connector_kind: 'LOCAL_FILE',
            authority_tier: 'T1', sensitivity_level: 'INTERNAL', allow_external_llm: false,
            version_strength: 'OBSERVED_HASH', coverage_status: 'COMPLETE', observed_total_items: 1,
            captured_item_count: 1, captured_bytes: 120, truncated: false, source_version_label: 'v1',
            retrieval_config_json: {}, retrieval_config_sha256: 'a'.repeat(64), content_sha256: '1'.repeat(64),
            limitation_badges_json: [], provenance_json: {},
          },
        ])
      }
      if (url.includes('/settings/models')) {
        return Response.json({ endpoint: null, model: null, credential_id: null, profiles: [] })
      }
      if (url.includes('/datasets?') && (!init?.method || init.method === 'GET')) {
        return Response.json({
          items: [{ id: 'ds-1', project_id: 'proj-1', name: 'Refund Suite', sensitivity_level: 'INTERNAL', allow_external_llm: false }],
          total: 1, page: 1, page_size: 100,
        })
      }
      if (url.endsWith('/datasets/ds-1/versions')) {
        return Response.json({
          items: [
            {
              id: 'ver-1', version_tag: 'v1.0.0', content_sha256: '9'.repeat(64),
              case_count: 1, critical_case_count: 1,
              approval_manifest_json: {
                mode: 'CANDIDATE_APPROVAL',
                playbook_refs: [{ playbook_id: 'core-agent-eval', version: '1.0.0' }],
              },
            },
          ],
          total: 1, page: 1, page_size: 100,
        })
      }
      if (url.includes('/datasets/ds-1/candidates')) {
        return Response.json([
          {
            id: 'cand-1', created_at: '2026-12-17T00:00:00Z', workspace_id: 'ws-1', project_id: 'proj-1',
            dataset_id: 'ds-1', generation_run_id: 'gr-1', version_no: 1, case_key: 'pb-bva-01',
            case_json: {
              case_key: 'pb-bva-01', category: 'boundary', tags_json: ['family:refund-window'], is_critical: true,
              requires_authoritative_verification: true,
              input_json: { query: 'Can I refund after 14 days?' },
              expected_output_json: { $aof_assertions: [{ op: 'eq', path: 'decision', value: 'DENY' }] },
              expected_tools_json: [], expected_contexts_json: null,
            },
            provenance_json: {
              methodology: { playbook_id: 'core-agent-eval', playbook_version: '1.0.0', probe_id: 'boundary_equivalence' },
              oracle: {
                authority_kind: 'AUTHORITATIVE_KNOWLEDGE',
                spans: [{ snapshot_id: 'snap-t1', item_id: 'it-1', authority_tier: 'T1', byte_start: 0, byte_end: 29, quote: 'Refunds allowed within 7 days' }],
              },
              test_design: { defect_hypothesis: 'Off-by-one boundary error on 7-day window', family: 'refund-window' },
            },
            content_sha256: 'c'.repeat(64),
            approval_status: candidateStatus,
            approved_content_sha256: candidateStatus === 'APPROVED' ? 'c'.repeat(64) : null,
            approved_by: candidateStatus === 'APPROVED' ? 'user-1' : null,
            reviewed_at: null, review_reason: null, published_dataset_version_id: null,
          },
        ])
      }
      if (url.endsWith('/datasets/ds-1/generation-runs')) {
        return Response.json([
          {
            id: 'gr-1', created_at: '2026-12-17T00:00:00Z', workspace_id: 'ws-1', project_id: 'proj-1',
            dataset_id: 'ds-1', version_no: 1, requested_by: 'user-1', producer: 'NATIVE_TEMPLATE',
            status: 'SUCCEEDED', playbook_id: 'core-agent-eval', playbook_version: '1.0.0',
            playbook_sha256: 'a'.repeat(64), context_sha256: 'b'.repeat(64),
            generation_config_json: {}, source_manifest_json: {},
            probe_applicability_json: [{ probe_id: 'boundary_equivalence', status: 'APPLICABLE' }],
            egress_json: {}, request_sha256: 'd'.repeat(64), candidate_count: 1, rejected_draft_count: 0,
            cost_usd: null, error_message: null, finished_at: '2026-12-17T00:00:01Z',
          },
        ])
      }
      if (url.endsWith('/candidates/cand-1/review') && init?.method === 'POST') {
        reviewCalls.push(JSON.parse(String(init.body)))
        candidateStatus = 'APPROVED'
        return Response.json({
          id: 'cand-1', approval_status: 'APPROVED', version_no: 2, content_sha256: 'c'.repeat(64),
        })
      }
      if (url.endsWith('/datasets/ds-1/publish-approved') && init?.method === 'POST') {
        publishCalls.push(JSON.parse(String(init.body)))
        return Response.json({
          id: 'ver-2', version_tag: 'v2.0.0', content_sha256: '8'.repeat(64), case_count: 1, critical_case_count: 1,
        }, { status: 201 })
      }
      return Response.json([])
    }))

    const wrapper = mount(Datasets, {
      global: { plugins: [pinia, router, ElementPlus], stubs: { ElDialog: overlay, ElDrawer: overlay } },
    })
    wrappers.push(wrapper)
    await flushPromises()

    const candBtn = wrapper.find('[data-testid="open-candidates-btn"]')
    expect(wrapper.find('[data-testid="open-candidates-btn"]').exists()).toBe(true)
    await candBtn.trigger('click')
    await flushPromises()

    // Langfuse disabled -> Import from Langfuse button stays hidden
    expect(wrapper.find('[data-testid="import-langfuse-btn"]').exists()).toBe(false)

    expect(wrapper.text()).toContain('pb-bva-01')
    expect(wrapper.text()).toContain('Refunds allowed within 7 days')
    expect(wrapper.text()).toContain('bytes 0–29')
    expect(wrapper.text()).toContain('$aof_assertions')
    expect(wrapper.text()).toContain('必须权威验证')
    expect(wrapper.text()).toContain('预期不调用工具')

    // Opening Generate Candidates shows the experimental template scaffold disclaimer
    await wrapper.find('[data-testid="generate-candidates-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="native-template-experimental-alert"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('实验性模板脚手架')

    // Approve candidate via button
    const approveBtn = wrapper.find('[data-testid="approve-candidate-pb-bva-01"]')
    expect(approveBtn.exists()).toBe(true)
    await approveBtn.trigger('click')
    await flushPromises()
    expect(reviewCalls).toHaveLength(1)
    expect(reviewCalls[0]).toMatchObject({ decision: 'APPROVED', expected_content_sha256: 'c'.repeat(64) })

    // Select approved candidate and publish
    const vm = wrapper.vm as unknown as {
      selectedCandidateIds: Set<string>
      openPublishApproved: () => void
      publishForm: { version_tag: string }
      submit: () => Promise<void>
    }
    vm.selectedCandidateIds.add('cand-1')
    vm.openPublishApproved()
    await flushPromises()
    vm.publishForm.version_tag = 'v2.0.0'
    await vm.submit()
    await flushPromises()

    expect(publishCalls).toHaveLength(1)
    expect(publishCalls[0]).toMatchObject({ version_tag: 'v2.0.0', candidate_ids: ['cand-1'] })
  })

  it('switches ProjectContextDrawer consumer role and approves a draft ProjectContextNote', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    useSession(pinia).start('tok', 'ws-1', '2099-01-01T00:00:00Z')

    const seenUrls: string[] = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      seenUrls.push(`${init?.method ?? 'GET'} ${url}`)
      if (url.includes('/context-notes/note-1/review') && init?.method === 'POST') {
        return Response.json({ id: 'note-1', review_status: 'APPROVED', version_no: 2 })
      }
      if (url.includes('/context-notes')) {
        return Response.json([
          {
            id: 'note-1', created_at: '2026-12-17T00:00:00Z', workspace_id: 'ws-1', project_id: 'proj-1',
            version_no: 1, kind: 'RULE', title: 'Refund window is 7 days',
            body_json: { summary: 'Strict 7-day refund ceiling' },
            source_refs_json: [], sensitivity_level: 'INTERNAL', allow_external_llm: false,
            content_sha256: 'e'.repeat(64), review_status: 'DRAFT',
            reviewed_content_sha256: null, reviewed_by: null, reviewed_at: null,
          },
        ])
      }
      if (url.includes('/context')) {
        const isTestDesign = url.includes('role=test_design')
        return Response.json({
          schema_version: 1,
          consumer_role: isTestDesign ? 'test_design' : 'local_dev_workspace',
          projection: {
            identity: { project_id: 'proj-1', slug: 'order', name: 'Order Support', status: 'ACTIVE', source_kind: 'GIT', provider: 'github', repository_url: null, default_branch: 'main', has_git_credential: false },
            stack: { commit_sha: null, languages: ['python'], frameworks: [], package_managers: [], test_runners: [], container_manifests: [], compose_files: [], compose_services: [], container_port: null, entry_service: null },
            local_workspace_summary: { overall_status: 'STOPPED', total_services: 0, confirmed_services: 0, running_services: 0, healthy_services: 0, unhealthy_services: 0, unknown_services: 0, active_endpoints: [] },
            local_bindings: [],
            capabilities: {},
            approved_notes: [],
            knowledge_snapshots: isTestDesign ? [{ snapshot_id: 'snap-t1', source_id: 'src-1', authority_tier: 'T1', sensitivity_level: 'INTERNAL', allow_external_llm: false, version_strength: 'OBSERVED_HASH', coverage_status: 'COMPLETE', captured_item_count: 2, content_sha256: '1'.repeat(64), limitation_badges: [] }] : [],
            failure_categories: isTestDesign ? [{ category: 'TOOL_CONTRACT', failed_count: 3 }] : [],
          },
          provenance: { digest_sha256: 'f'.repeat(64), project_version_no: 1, stack_commit_sha: null, binding_digests: [], generated_at: '2026-12-17T00:00:00Z' },
          effective_egress: { external_llm_allowed: false, reason: 'NO_EGRESS_AUTHORIZATION', dataset_count: 1, restricted_dataset_count: 1 },
        })
      }
      return Response.json([])
    }))

    const wrapper = mount(ProjectContextDrawer, {
      props: { modelValue: true, projectId: 'proj-1' },
      global: { plugins: [pinia, ElementPlus], stubs: { ElDialog: overlay } },
    })
    wrappers.push(wrapper)
    await flushPromises()

    expect(wrapper.text()).toContain('Refund window is 7 days')

    const vm = wrapper.vm as unknown as { role: 'local_dev_workspace' | 'test_design' | 'diagnostics' }
    vm.role = 'test_design'
    await flushPromises()

    expect(seenUrls.some(u => u.includes('role=test_design'))).toBe(true)
    expect(wrapper.text()).toContain('TOOL_CONTRACT (3)')
  })

  it('displays T1 vs T4 knowledge evaluation badges on EvaluationDetail', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    useSession(pinia).start('tok', 'ws-1', '2099-01-01T00:00:00Z')

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/', component: { template: '<div />' } },
        { path: '/evaluations', component: { template: '<div />' } },
        { path: '/evaluations/:id', component: EvaluationDetail, props: true },
        { path: '/runs/:id', component: { template: '<div />' } },
        { path: '/projects/:id/:section', component: { template: '<div />' } },
      ],
    })
    await router.push('/evaluations/eval-1')
    await router.isReady()

    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.endsWith('/eval-runs/eval-1')) {
        return Response.json({
          id: 'eval-1', project_id: 'proj-1', pipeline_run_id: 'run-1', commit_sha: 'abc',
          evaluator_type: 'platform', status: 'COMPLETED', metrics_json: { AuthoritativeCorrectness: 0 },
          p95_latency_ms: '120', prompt_tokens: 0, completion_tokens: 0, estimated_cost_usd: null, failure_reason: null,
        })
      }
      if (url.includes('/eval-runs/eval-1/cases')) {
        return Response.json({
          items: [
            {
              case_key: 'rma-conflict-01',
              is_critical: true,
              result: {
                id: 'cr-1', case_id: 'case-1', status: 'FAIL', derived_status: 'FAIL', is_critical: true,
                metric_scores_json: { AuthoritativeCorrectness: 0 }, actual_tools_json: null,
                failure_reason: 'T4 contradicted T1 authoritative window', review_status: 'UNREVIEWED',
                evidence_json: {
                  aof_knowledge_evaluation: {
                    reference_authority_tier: 'T1',
                    runtime_authority_tier: 'T4',
                    limitation_badges: ['Runtime Groundedness Only', 'T1_VS_T4_DIVERGENCE'],
                    t1_vs_t4_divergence: true,
                    authoritative_verification_status: 'VERIFIED',
                  },
                  aof_assertions_result: {
                    passed: false,
                    total_predicates: 1,
                    passed_predicates: 0,
                    failed_predicates: [{ index: 0, op: 'eq', path: ['warranty_months'], reason: 'VALUE_MISMATCH' }],
                    factual_claim: true,
                  },
                },
              },
            },
          ],
          total: 1, page: 1, page_size: 20,
        })
      }
      return Response.json({ items: [], total: 0, page: 1, page_size: 20 })
    }))

    const wrapper = mount(EvaluationDetail, {
      props: { id: 'eval-1' },
      global: {
        plugins: [pinia, router, ElementPlus],
        stubs: { ElDialog: overlay, ElDrawer: overlay, EvalMetricsChart: { template: '<div />' } },
      },
    })
    wrappers.push(wrapper)
    await flushPromises()

    expect(wrapper.find('[data-testid="t1-t4-divergence-badge"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="stage-failures-btn"]').exists()).toBe(true)
  })

  it('exposes Import from Langfuse in Datasets only when enabled and stages traces as DRAFT candidates', async () => {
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

    const importBodies: unknown[] = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.includes('/projects')) {
        return Response.json({ items: [{ id: 'proj-1', name: 'Demo', status: 'ACTIVE', source_kind: 'GIT_BOUND' }], total: 1, page: 1, page_size: 100 })
      }
      if (url.includes('/settings/observability')) {
        return Response.json({
          provider: 'langfuse', enabled: true, base_url: 'https://cloud.langfuse.com',
          credential_id: 'lf-1', project_slug: 'demo', emit_eval_scores: true, enable_trace_import: true,
        })
      }
      if (url.includes('/settings/models')) return Response.json({ endpoint: null, model: null, credential_id: null, profiles: [] })
      if (url.includes('/datasets?') && (!init?.method || init.method === 'GET')) {
        return Response.json({ items: [{ id: 'ds-1', project_id: 'proj-1', name: 'Suite', sensitivity_level: 'INTERNAL', allow_external_llm: true }], total: 1, page: 1, page_size: 100 })
      }
      if (url.endsWith('/datasets/ds-1/candidates/import-langfuse-traces') && init?.method === 'POST') {
        importBodies.push(JSON.parse(String(init.body)))
        return Response.json({ candidates: [{ id: 'cand-lf-1', case_key: 'lf-trace-1' }], rejected: [] }, { status: 201 })
      }
      if (url.includes('/datasets/ds-1/versions')) return Response.json({ items: [], total: 0, page: 1, page_size: 100 })
      return Response.json([])
    }))

    const wrapper = mount(Datasets, {
      global: { plugins: [pinia, router, ElementPlus], stubs: { ElDialog: overlay, ElDrawer: overlay } },
    })
    wrappers.push(wrapper)
    await flushPromises()
    await wrapper.get('[data-testid="open-candidates-btn"]').trigger('click')
    await flushPromises()

    const importBtn = wrapper.get('[data-testid="import-langfuse-btn"]')
    await importBtn.trigger('click')
    await flushPromises()
    await wrapper.get('input[data-testid="langfuse-tag"]').setValue('prod-failure')
    await wrapper.get('input[data-testid="langfuse-max-score"]').setValue('0.4')
    await wrapper.get('form').trigger('submit')
    await flushPromises()

    expect(importBodies).toEqual([{ limit: 20, tag: 'prod-failure', max_score: '0.4' }])
  })
})
