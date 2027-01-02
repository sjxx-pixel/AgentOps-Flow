import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import Datasets from '../pages/Datasets.vue'
import { useSession } from '../session'

const overlay = {
  props: ['modelValue', 'title'],
  template: '<div v-if="modelValue" class="stub-overlay"><h2>{{ title }}</h2><slot /></div>',
}

const wrappers: ReturnType<typeof mount>[] = []
afterEach(() => {
  while (wrappers.length) wrappers.pop()?.unmount()
  vi.unstubAllGlobals()
})

describe('Vendor-neutral failure log flywheel UI', () => {
  it('previews OTLP/JSONL logs without Langfuse, stages checked rows in 1 click, and enforces Oracle anchoring before Approve', async () => {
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

    const parseBodies: unknown[] = []
    const importBodies: unknown[] = []
    const patchBodies: unknown[] = []
    const reviewBodies: unknown[] = []

    let candidatesState: Record<string, unknown>[] = []

    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.includes('/projects/proj-1/context-notes')) {
        return Response.json([
          {
            id: 'note-rule-1',
            created_at: '2027-01-02T00:00:00Z',
            workspace_id: 'ws-1',
            project_id: 'proj-1',
            version_no: 1,
            kind: 'RULE',
            title: 'Refund 30-Day SLA',
            body_json: { rule: 'Max 30 days' },
            source_refs_json: [],
            sensitivity_level: 'INTERNAL',
            allow_external_llm: false,
            content_sha256: 'a'.repeat(64),
            review_status: 'APPROVED',
          },
        ])
      }
      if (url.includes('/projects')) {
        return Response.json({
          items: [{ id: 'proj-1', name: 'Demo Agent', status: 'ACTIVE', source_kind: 'GIT_BOUND' }],
          total: 1, page: 1, page_size: 100,
        })
      }
      if (url.includes('/settings/observability')) {
        // External observability disabled — flywheel button MUST still be available!
        return Response.json({ provider: 'none', enabled: false })
      }
      if (url.includes('/settings/models')) {
        return Response.json({ endpoint: null, model: null, credential_id: null, profiles: [] })
      }
      if (url.includes('/datasets?') && (!init?.method || init.method === 'GET')) {
        return Response.json({
          items: [{ id: 'ds-1', project_id: 'proj-1', name: 'Regression Suite', sensitivity_level: 'INTERNAL', allow_external_llm: false }],
          total: 1, page: 1, page_size: 100,
        })
      }
      if (url.endsWith('/datasets/ds-1/candidates/parse-failure-logs') && init?.method === 'POST') {
        parseBodies.push(JSON.parse(String(init.body)))
        return Response.json({
          detected_format: 'openinference_json',
          total_parsed: 4,
          failed_count: 3,
          matched_count: 4,
          truncated: false,
          warnings: [],
          records: [
            {
              record_id: 'tr-fail-1',
              trace_id: 'tr-fail-1',
              source_format: 'openinference_json',
              name: 'RefundAgent',
              status: 'ERROR',
              is_failure: true,
              failure_summary: 'RefundWindowError: Order > 30d',
              input_payload: { query: 'Refund order after 45 days' },
              observed_output: { decision: 'APPROVED' },
              observed_tools: [{ name: 'issue_refund', arguments: { days: 45 } }],
              retrieved_contexts: ['Refund policy window is 30 days.'],
              score: null,
              latency_ms: '840',
              tags: ['prod'],
              selectable: true,
              skip_reason: null,
            },
            {
              record_id: 'tr-low-2',
              trace_id: 'tr-low-2',
              source_format: 'openinference_json',
              name: 'SummaryChain',
              status: 'LOW_SCORE',
              is_failure: true,
              failure_summary: 'score=0.25',
              input_payload: { query: 'Summarize Q4' },
              observed_output: { summary: 'Incomplete' },
              observed_tools: [],
              retrieved_contexts: [],
              score: '0.25',
              latency_ms: '420',
              tags: [],
              selectable: true,
              skip_reason: null,
            },
            {
              record_id: 'tr-empty-3',
              trace_id: 'tr-empty-3',
              source_format: 'openinference_json',
              name: 'BrokenSpan',
              status: 'ERROR',
              is_failure: true,
              failure_summary: 'Null payload',
              input_payload: null,
              observed_output: null,
              observed_tools: [],
              retrieved_contexts: [],
              selectable: false,
              skip_reason: 'EMPTY_TRACE_INPUT',
            },
            {
              record_id: 'tr-ok-4',
              trace_id: 'tr-ok-4',
              source_format: 'openinference_json',
              name: 'HealthyPing',
              status: 'OK',
              is_failure: false,
              failure_summary: null,
              input_payload: { query: 'ping' },
              observed_output: { answer: 'pong' },
              observed_tools: [],
              retrieved_contexts: [],
              selectable: true,
              skip_reason: null,
            },
          ],
        })
      }
      if (url.endsWith('/datasets/ds-1/candidates/import-failure-logs') && init?.method === 'POST') {
        importBodies.push(JSON.parse(String(init.body)))
        candidatesState = [
          {
            id: 'cand-fl-1',
            created_at: '2027-01-02T01:00:00Z',
            workspace_id: 'ws-1',
            project_id: 'proj-1',
            dataset_id: 'ds-1',
            generation_run_id: null,
            version_no: 1,
            case_key: 'fl-tr-fail-1',
            case_json: {
              case_key: 'fl-tr-fail-1',
              category: 'observability_regression',
              tags_json: ['failure-flywheel', 'openinference-json', 'prod'],
              is_critical: false,
              requires_authoritative_verification: false,
              input_json: { query: 'Refund order after 45 days' },
              expected_output_json: null,
              expected_tools_json: null,
              expected_contexts_json: null,
            },
            provenance_json: {
              source: 'failure_log_import',
              producer: { kind: 'HUMAN' },
              methodology: { probe_id: 'failure_regression' },
              historical_evidence: {
                evidence_tier: 'T4_T5_OBSERVATION',
                failure_record_id: 'tr-fail-1',
                trace_id: 'tr-fail-1',
                source_format: 'openinference_json',
                status: 'ERROR',
                failure_summary: 'RefundWindowError: Order > 30d',
                observed_output: { decision: 'APPROVED' },
                observed_tools: [{ name: 'issue_refund', arguments: { days: 45 } }],
                retrieved_contexts: ['Refund policy window is 30 days.'],
              },
              oracle: {
                authority_kind: 'HUMAN_ADJUDICATION',
                oracle_support_status: 'UNCONFIRMED',
                spans: [],
                note_refs: [],
                human_adjudication_note: null,
              },
              test_design: {
                recommended_evaluation_mode: 'SEMANTIC_OR_HUMAN',
                recommended_semantic_verifier: 'HUMAN_REVIEW',
              },
            },
            content_sha256: 'b'.repeat(64),
            approval_status: 'DRAFT',
            approved_content_sha256: null,
            approved_by: null,
            reviewed_at: null,
            review_reason: null,
            published_dataset_version_id: null,
          },
        ]
        return Response.json({ candidates: candidatesState, rejected: [] }, { status: 201 })
      }
      if (url.includes('/datasets/ds-1/candidates')) {
        return Response.json(candidatesState)
      }
      if (url.endsWith('/candidates/cand-fl-1') && init?.method === 'PATCH') {
        const body = JSON.parse(String(init.body))
        patchBodies.push(body)
        candidatesState = [
          {
            ...candidatesState[0]!,
            version_no: 2,
            content_sha256: 'c'.repeat(64),
            case_json: body.case,
            provenance_json: {
              ...(candidatesState[0]!.provenance_json as Record<string, unknown>),
              oracle: {
                authority_kind: 'APPROVED_PROJECT_NOTE',
                oracle_support_status: 'UNCONFIRMED',
                spans: [],
                note_refs: [{ note_id: 'note-rule-1', kind: 'RULE', title: 'Refund 30-Day SLA' }],
                human_adjudication_note: body.human_adjudication_note,
              },
              test_design: {
                recommended_evaluation_mode: 'DETERMINISTIC_COMPONENT',
                recommended_semantic_verifier: 'NONE',
              },
            },
          },
        ]
        return Response.json(candidatesState[0])
      }
      if (url.endsWith('/candidates/cand-fl-1/review') && init?.method === 'POST') {
        reviewBodies.push(JSON.parse(String(init.body)))
        candidatesState = [{ ...candidatesState[0]!, approval_status: 'APPROVED', version_no: 3 }]
        return Response.json(candidatesState[0])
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

    // Langfuse button is hidden when observability is disabled, while generic Failure Logs button is always visible.
    expect(wrapper.find('[data-testid="import-langfuse-btn"]').exists()).toBe(false)
    const openFlywheelBtn = wrapper.get('[data-testid="open-failure-log-import-btn"]')
    await openFlywheelBtn.trigger('click')
    await flushPromises()

    // Paste OTLP payload and run Parse & Preview.
    await wrapper.get('textarea[data-testid="failure-log-textarea"]').setValue('{"resourceSpans":[]}')
    await wrapper.get('[data-testid="parse-failure-logs-btn"]').trigger('click')
    await flushPromises()

    expect(parseBodies).toHaveLength(1)
    // Default filter shows failed/low-score rows (3 rows) and hides healthy OK row.
    expect(wrapper.find('[data-testid="failure-preview-row-tr-fail-1"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="failure-preview-row-tr-low-2"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="failure-preview-row-tr-empty-3"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="failure-preview-row-tr-ok-4"]').exists()).toBe(false)

    // Uncheck tr-low-2 so only tr-fail-1 remains checked, then 1-click stage.
    const lowCheckbox = wrapper.get('[data-testid="select-failure-record-tr-low-2"] input[type="checkbox"]')
    await lowCheckbox.setValue(false)
    await flushPromises()

    await wrapper.get('[data-testid="stage-selected-failures-btn"]').trigger('click')
    await flushPromises()

    expect(importBodies).toHaveLength(1)
    expect((importBodies[0] as { selected_record_ids: string[] }).selected_record_ids).toEqual(['tr-fail-1'])

    // Staged DRAFT candidate renders T4/T5 Observation Evidence and blocks blind Approve until Oracle-anchored.
    expect(wrapper.find('[data-testid="observation-evidence-fl-tr-fail-1"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="oracle-anchor-required-fl-tr-fail-1"]').exists()).toBe(true)
    const approveBefore = wrapper.get('[data-testid="approve-candidate-fl-tr-fail-1"]')
    expect(approveBefore.attributes('disabled')).toBeDefined()

    // Edit candidate to anchor Authoritative Project Note + deterministic assertion.
    await wrapper.get('[data-testid="edit-candidate-fl-tr-fail-1"]').trigger('click')
    await flushPromises()

    const textareas = wrapper.findAll('textarea')
    const expectedTextarea = textareas[textareas.length - 1]!
    await expectedTextarea.setValue(
      JSON.stringify({
        $aof_assertions: {
          version: 1,
          all: [{ path: ['decision'], op: 'eq', value: 'REFUND_EXPIRED' }],
        },
      }),
    )
    const vm = wrapper.vm as unknown as { editForm: { oracle_note_ids: string[]; human_adjudication_note: string } }
    vm.editForm.oracle_note_ids = ['note-rule-1']
    vm.editForm.human_adjudication_note = 'Anchored to 30-day refund SLA'
    await wrapper.get('form').trigger('submit')
    await flushPromises()

    expect(patchBodies).toHaveLength(1)
    expect((patchBodies[0] as { oracle_note_ids: string[] }).oracle_note_ids).toEqual(['note-rule-1'])

    // Now oracle-anchor-required badge disappears and Approve succeeds!
    expect(wrapper.find('[data-testid="oracle-anchor-required-fl-tr-fail-1"]').exists()).toBe(false)
    const approveAfter = wrapper.get('[data-testid="approve-candidate-fl-tr-fail-1"]')
    expect(approveAfter.attributes('disabled')).toBeUndefined()
    await approveAfter.trigger('click')
    await flushPromises()

    expect(reviewBodies).toHaveLength(1)
    expect((reviewBodies[0] as { decision: string; expected_content_sha256: string }).decision).toBe('APPROVED')
  })
})
