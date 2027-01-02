<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { FileUp, Filter, Sparkles } from 'lucide-vue-next'
import { useApi } from '../api'
import { useAction } from '../async'
import { datasetPath } from '../evaluation'
import type {
  FailureLogFormatHint,
  NormalizedFailureRecordView,
  ParseFailureLogsResponse,
  StageCandidatesResult,
} from '../flywheelContracts'
import { t } from '../i18n'
import Failure from './Failure.vue'

const props = defineProps<{
  modelValue: boolean
  datasetId: string
  datasetName?: string
}>()

const emit = defineEmits<{
  'update:modelValue': [value: boolean]
  staged: [result: StageCandidatesResult]
}>()

const api = useApi()
const parseAction = useAction()
const stageAction = useAction()

const rawText = ref('')
const chosenFileName = ref('')
const fileInput = ref<HTMLInputElement>()
const showFailedOnly = ref(true)
const preview = ref<ParseFailureLogsResponse | null>(null)
const selectedRecordIds = ref(new Set<string>())

const filters = reactive({
  format_hint: 'auto' as FailureLogFormatHint,
  max_score: '',
  tag: '',
})

const busy = computed(() => parseAction.busy.value || stageAction.busy.value)

function resetState() {
  parseAction.error.value = undefined
  stageAction.error.value = undefined
  rawText.value = ''
  chosenFileName.value = ''
  if (fileInput.value) fileInput.value.value = ''
  filters.format_hint = 'auto'
  filters.max_score = ''
  filters.tag = ''
  showFailedOnly.value = true
  preview.value = null
  selectedRecordIds.value = new Set()
}

watch(() => props.modelValue, (open) => {
  if (open) resetState()
})

const visibleRecords = computed<NormalizedFailureRecordView[]>(() => {
  const rows = preview.value?.records ?? []
  return showFailedOnly.value ? rows.filter(r => r.is_failure) : rows
})

const eligibleVisibleRecords = computed(() =>
  visibleRecords.value.filter(r => r.selectable),
)

const allEligibleSelected = computed(() =>
  eligibleVisibleRecords.value.length > 0
  && eligibleVisibleRecords.value.every(r => selectedRecordIds.value.has(r.record_id)),
)

const someEligibleSelected = computed(() =>
  !allEligibleSelected.value
  && eligibleVisibleRecords.value.some(r => selectedRecordIds.value.has(r.record_id)),
)

function syncDefaultSelection(rows: NormalizedFailureRecordView[]) {
  const next = new Set<string>()
  for (const r of rows) {
    if (r.is_failure && r.selectable) next.add(r.record_id)
  }
  selectedRecordIds.value = next
}

async function onFileChange(event: Event) {
  const f = (event.target as HTMLInputElement).files?.[0]
  if (!f) return
  chosenFileName.value = f.name
  rawText.value = await f.text()
  await runParsePreview()
}

function clearFile() {
  chosenFileName.value = ''
  rawText.value = ''
  preview.value = null
  selectedRecordIds.value = new Set()
  if (fileInput.value) fileInput.value.value = ''
}

function toggleRecord(rec: NormalizedFailureRecordView, checked: boolean) {
  if (!rec.selectable) return
  const next = new Set(selectedRecordIds.value)
  if (checked) next.add(rec.record_id)
  else next.delete(rec.record_id)
  selectedRecordIds.value = next
}

function toggleSelectAllVisible(checked: boolean) {
  const next = new Set(selectedRecordIds.value)
  for (const rec of eligibleVisibleRecords.value) {
    if (checked) next.add(rec.record_id)
    else next.delete(rec.record_id)
  }
  selectedRecordIds.value = next
}

async function runParsePreview() {
  if (!props.datasetId || !rawText.value.trim()) return
  await parseAction.run(async () => {
    const res = await api.json<ParseFailureLogsResponse>(
      `${datasetPath(props.datasetId)}/candidates/parse-failure-logs`,
      {
        method: 'POST',
        body: {
          payload: rawText.value,
          format_hint: filters.format_hint,
          failed_only: false,
          limit: 100,
          ...(filters.tag.trim() ? { tag: filters.tag.trim() } : {}),
          ...(filters.max_score.trim() ? { max_score: filters.max_score.trim() } : {}),
        },
      },
    )
    preview.value = res
    // If all parsed records are OK (e.g. silent bad answers), automatically show all so user can pick.
    if (res.failed_count === 0 && res.records.length > 0) {
      showFailedOnly.value = false
    }
    syncDefaultSelection(res.records)
  })
}

async function stageSelected() {
  if (!props.datasetId || !rawText.value.trim() || !selectedRecordIds.value.size) return
  await stageAction.run(async () => {
    const res = await api.json<StageCandidatesResult>(
      `${datasetPath(props.datasetId)}/candidates/import-failure-logs`,
      {
        method: 'POST',
        body: {
          payload: rawText.value,
          format_hint: filters.format_hint,
          failed_only: false,
          limit: 100,
          ...(filters.tag.trim() ? { tag: filters.tag.trim() } : {}),
          ...(filters.max_score.trim() ? { max_score: filters.max_score.trim() } : {}),
          selected_record_ids: [...selectedRecordIds.value],
        },
      },
    )
    emit('staged', res)
    emit('update:modelValue', false)
  })
}

function closeDialog(done?: () => void) {
  if (busy.value) return
  emit('update:modelValue', false)
  done?.()
}

function compactPreview(val: unknown, maxChars = 140): string {
  if (val === null || val === undefined) return '—'
  const text = typeof val === 'string' ? val : JSON.stringify(val)
  return text.length > maxChars ? `${text.slice(0, maxChars)}…` : text
}

function statusTagType(status: string): 'danger' | 'warning' | 'success' | 'info' {
  if (status === 'ERROR' || status === 'FAILED') return 'danger'
  if (status === 'LOW_SCORE') return 'warning'
  if (status === 'OK') return 'success'
  return 'info'
}
</script>

<template>
  <el-dialog
    :model-value="modelValue"
    :close-on-click-modal="false"
    :title="t('Import Failure Logs / OTLP Traces')"
    width="min(920px, 96vw)"
    :before-close="closeDialog"
  >
    <div class="flywheel-stack" data-testid="failure-log-import-dialog">
      <el-alert
        type="info"
        show-icon
        :closable="false"
        :title="t('Online outputs and retrievals are stored strictly as T4/T5 Observation Evidence (never auto-filled as expected ground truth). Selected records are staged as DRAFT candidates for Human Review and Oracle Anchoring.')"
      />

      <Failure :error="parseAction.error.value || stageAction.error.value" />

      <div class="input-section">
        <div class="file-row">
          <label class="file-label">
            <span class="file-drop">
              <input
                ref="fileInput"
                type="file"
                accept=".json,.jsonl,.ndjson,.log"
                :disabled="busy"
                data-testid="failure-log-file-input"
                @change="onFileChange"
              />
              <FileUp :size="15" />
              <span>{{ t('Choose OTLP JSON / OpenInference / JSONL file') }}</span>
              <span class="meta">{{ chosenFileName || t('No file chosen') }}</span>
            </span>
          </label>
          <el-button v-if="chosenFileName" size="small" :disabled="busy" @click="clearFile">
            {{ t('Clear') }}
          </el-button>
        </div>

        <label class="paste-label">
          <span>{{ t('Or Paste OTLP ExportTraceServiceRequest / OpenInference Spans / JSONL Records') }}</span>
          <el-input
            v-model="rawText"
            type="textarea"
            :rows="preview ? 3 : 5"
            :disabled="busy"
            data-testid="failure-log-textarea"
            :placeholder="t('Paste OTLP resourceSpans JSON, OpenInference span array, or one JSON failure record per line...')"
          />
        </label>

        <div class="filter-bar">
          <label>{{ t('Log Format') }}
            <el-select v-model="filters.format_hint" size="small" data-testid="failure-log-format" style="width: 175px">
              <el-option value="auto" :label="t('Auto Detect')" />
              <el-option value="otlp_json" :label="t('otlp_json')" />
              <el-option value="openinference_json" :label="t('openinference_json')" />
              <el-option value="jsonl" :label="t('jsonl')" />
            </el-select>
          </label>
          <label>{{ t('Max Score (Optional)') }}
            <el-input
              v-model="filters.max_score"
              size="small"
              inputmode="decimal"
              placeholder="0.5"
              data-testid="failure-log-max-score"
              style="width: 120px"
            />
          </label>
          <label>{{ t('Tag (Optional)') }}
            <el-input
              v-model="filters.tag"
              size="small"
              maxlength="80"
              placeholder="prod"
              data-testid="failure-log-tag"
              style="width: 130px"
            />
          </label>
          <el-button
            type="primary"
            plain
            size="small"
            class="parse-btn"
            :loading="parseAction.busy.value"
            :disabled="busy || !rawText.trim()"
            data-testid="parse-failure-logs-btn"
            @click="runParsePreview"
          >
            <Filter :size="13" />{{ t('Parse & Preview') }}
          </el-button>
        </div>
      </div>

      <section v-if="preview" class="preview-panel" data-testid="failure-preview-panel">
        <div class="preview-head">
          <div class="badge-row">
            <el-tag size="small" type="primary" effect="plain">{{ t(preview.detected_format) }}</el-tag>
            <span class="meta">{{ t('Total Parsed') }}: <strong>{{ preview.total_parsed }}</strong></span>
            <span class="meta">{{ t('Failures / Low-Score') }}: <strong>{{ preview.failed_count }}</strong></span>
            <span class="meta">{{ t('Selected') }}: <strong>{{ selectedRecordIds.size }}</strong></span>
          </div>
          <div class="toolbar">
            <el-checkbox
              v-model="showFailedOnly"
              data-testid="filter-failed-only"
            >{{ t('Failed / Low-Score Only') }}</el-checkbox>
            <el-checkbox
              :model-value="allEligibleSelected"
              :indeterminate="someEligibleSelected"
              :disabled="!eligibleVisibleRecords.length"
              data-testid="select-all-failure-records"
              @change="toggleSelectAllVisible($event === true)"
            >{{ t('Select All Eligible') }}</el-checkbox>
          </div>
        </div>

        <el-alert
          v-for="(w, idx) in preview.warnings"
          :key="idx"
          type="warning"
          :closable="false"
          :title="w"
        />

        <div v-if="!visibleRecords.length" class="empty-preview meta">
          {{ t('No matching failure records under current filter.') }}
        </div>
        <div v-else class="record-list">
          <div
            v-for="rec in visibleRecords"
            :key="rec.record_id"
            class="record-row"
            :class="{ disabled: !rec.selectable, selected: selectedRecordIds.has(rec.record_id) }"
            :data-testid="'failure-preview-row-' + rec.record_id"
          >
            <div class="record-check" :data-testid="'select-failure-record-' + rec.record_id">
              <el-checkbox
                :model-value="selectedRecordIds.has(rec.record_id)"
                :disabled="!rec.selectable"
                :aria-label="rec.record_id"
                @change="toggleRecord(rec, $event === true)"
              />
            </div>
            <div class="record-body">
              <div class="badge-row">
                <el-tag size="small" :type="statusTagType(rec.status)">{{ t(rec.status) }}</el-tag>
                <strong class="mono-id">{{ rec.trace_id || rec.record_id }}</strong>
                <span v-if="rec.name" class="meta">· {{ rec.name }}</span>
                <el-tag v-if="rec.skip_reason" size="small" type="warning" effect="plain">
                  {{ t(rec.skip_reason) }}
                </el-tag>
                <el-tag v-if="rec.observed_tools.length" size="small" type="info" effect="plain">
                  {{ t('Tools') }}: {{ rec.observed_tools.length }}
                </el-tag>
                <el-tag v-if="rec.retrieved_contexts.length" size="small" type="info" effect="plain">
                  {{ t('Contexts (T4)') }}: {{ rec.retrieved_contexts.length }}
                </el-tag>
                <span v-if="rec.score != null" class="meta">{{ t('Score') }}: {{ rec.score }}</span>
                <span v-if="rec.latency_ms != null" class="meta">{{ rec.latency_ms }} ms</span>
              </div>
              <p v-if="rec.failure_summary" class="fail-msg">{{ rec.failure_summary }}</p>
              <div class="io-grid">
                <div class="io-cell">
                  <span class="meta"><strong>{{ t('Input') }}:</strong></span>
                  <code>{{ compactPreview(rec.input_payload) }}</code>
                </div>
                <div class="io-cell">
                  <span class="meta"><strong>{{ t('Observed Output (T5)') }}:</strong></span>
                  <code>{{ compactPreview(rec.observed_output) }}</code>
                </div>
              </div>
            </div>
          </div>
        </div>
      </section>

      <div class="toolbar dialog-footer">
        <el-button :disabled="busy" @click="closeDialog()">{{ t('Cancel') }}</el-button>
        <el-button
          type="primary"
          :loading="stageAction.busy.value"
          :disabled="busy || !selectedRecordIds.size"
          data-testid="stage-selected-failures-btn"
          @click="stageSelected"
        >
          <Sparkles :size="14" />{{ t('Stage Selected as Regression Candidates') }} ({{ selectedRecordIds.size }})
        </el-button>
      </div>
    </div>
  </el-dialog>
</template>

<style scoped>
.flywheel-stack { display: grid; gap: 12px; }
.input-section { display: grid; gap: 10px; }
.file-row { display: flex; align-items: center; gap: 10px; }
.file-label { flex: 1; min-width: 0; }
.file-drop {
  position: relative;
  display: flex;
  align-items: center;
  gap: 10px;
  min-height: 36px;
  padding: 6px 12px;
  border: 1px dashed var(--el-border-color);
  border-radius: var(--el-border-radius-base);
  color: var(--accent);
  cursor: pointer;
}
.file-drop:hover, .file-drop:focus-within { border-color: var(--accent); background: var(--subtle); }
.file-drop input { position: absolute; inset: 0; opacity: 0; cursor: pointer; }
.file-drop .meta { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.paste-label { display: grid; gap: 4px; font-size: 13px; }
.filter-bar { display: flex; flex-wrap: wrap; align-items: flex-end; gap: 10px; }
.filter-bar label { display: grid; gap: 4px; font-size: 12.5px; }
.parse-btn { margin-left: auto; }
.preview-panel {
  display: grid;
  gap: 8px;
  padding: 10px;
  border: 1px solid var(--border);
  border-radius: 10px;
  background: var(--subtle);
}
.preview-head { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; }
.record-list { display: grid; gap: 8px; max-height: 310px; overflow: auto; padding-right: 2px; }
.record-row {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 8px 10px;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--surface);
}
.record-row.selected { border-color: var(--el-color-primary-light-3); }
.record-row.disabled { opacity: 0.68; }
.record-check { padding-top: 2px; }
.record-body { flex: 1; min-width: 0; display: grid; gap: 4px; }
.mono-id { font-family: var(--mono, monospace); font-size: 12.5px; }
.fail-msg { margin: 0; font-size: 12px; color: var(--el-color-danger); word-break: break-word; }
.io-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
@media (width <= 640px) {
  .io-grid { grid-template-columns: minmax(0, 1fr); }
}
.io-cell {
  display: grid;
  gap: 2px;
  padding: 5px 7px;
  border-radius: 6px;
  background: var(--subtle);
  font-size: 11.5px;
  overflow: hidden;
}
.io-cell code { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.empty-preview { padding: 14px 0; text-align: center; }
</style>
