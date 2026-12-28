<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { formatBytes, isSnapshotRun, runPath, type ReleaseLineage } from '../contracts'
import { evaluationPath } from '../evaluation'
import { t } from '../i18n'
import Status from './Status.vue'

const props = defineProps<{ lineage: ReleaseLineage }>()
const emit = defineEmits<{ release: [id: string] }>()
const steps = ['Release', 'Source Revision', 'Pipeline Run', 'Quality Gate Decision', 'Eval Run', 'Dataset Version']
const step = ref(0)
watch(() => props.lineage.release.id, () => { step.value = 0 })
const snapshot = computed(() => props.lineage.source_snapshot ?? null)
const isSnapshot = computed(() => Boolean(snapshot.value) || isSnapshotRun(props.lineage.pipeline_run))
const commit = computed(() => {
  const { commit, release } = props.lineage
  return {
    sha: snapshot.value?.content_sha256 ?? (typeof commit === 'string' ? commit : commit?.sha ?? release.commit_sha),
    subject: typeof commit === 'object' ? commit?.subject : undefined,
  }
})
</script>

<template>
  <nav class="toolbar lineage-steps" :aria-label="t('Release Lineage')">
    <el-button v-for="(name, index) in steps" :key="name" size="small" :type="index === step ? 'primary' : 'default'"
      :aria-current="index === step ? 'step' : undefined" @click="step = index">{{ t(name) }}</el-button>
  </nav>
  <section class="panel section-gap form-stack">
    <h2>{{ t(steps[step]) }}</h2>
    <template v-if="step === 0">
      <dl class="lineage-meta">
        <dt>ID</dt><dd><code>{{ lineage.release.id }}</code></dd>
        <dt>{{ t('Status') }}</dt><dd><Status :value="lineage.release.status" /></dd>
        <dt>{{ t('Image Tag') }}</dt><dd>{{ lineage.release.image_tag }}</dd>
        <dt>{{ t('Image Digest') }}</dt><dd><code>{{ lineage.release.image_digest }}</code></dd>
      </dl>
      <div v-if="lineage.release.rollback_of_release_id || lineage.release.rollback_target_release_id" class="toolbar">
        <el-button v-if="lineage.release.rollback_of_release_id" @click="emit('release', lineage.release.rollback_of_release_id)">{{ t('Original Release') }}</el-button>
        <el-button v-if="lineage.release.rollback_target_release_id" @click="emit('release', lineage.release.rollback_target_release_id)">{{ t('Rollback Target') }}</el-button>
      </div>
      <h3>{{ t('Health Check Details') }}</h3>
      <pre class="code-block">{{ lineage.release.health_check_json == null ? '—' : JSON.stringify(lineage.release.health_check_json, null, 2) }}</pre>
    </template>
    <dl v-else-if="step === 1" class="lineage-meta" data-testid="lineage-source-revision">
      <template v-if="isSnapshot">
        <dt>{{ t('Source') }}</dt><dd><el-tag size="small" type="info">{{ t('Source Snapshot') }}</el-tag></dd>
        <dt>{{ t('Snapshot SHA-256') }}</dt><dd><code>{{ commit.sha }}</code></dd>
        <template v-if="snapshot">
          <dt>{{ t('Origin') }}</dt><dd>{{ t(snapshot.origin) }}</dd>
          <dt>{{ t('Files') }}</dt><dd>{{ snapshot.file_count }} ({{ formatBytes(snapshot.size_bytes) }})</dd>
          <template v-if="snapshot.label">
            <dt>{{ t('Label') }}</dt><dd>{{ snapshot.label }}</dd>
          </template>
        </template>
        <template v-else-if="lineage.pipeline_run?.source_snapshot_id">
          <dt>{{ t('Snapshot ID') }}</dt><dd><code>{{ lineage.pipeline_run.source_snapshot_id }}</code></dd>
        </template>
      </template>
      <template v-else>
        <dt>SHA</dt><dd><code>{{ commit.sha }}</code></dd>
        <template v-if="commit.subject">
          <dt>{{ t('Commit message') }}</dt><dd>{{ commit.subject }}</dd>
        </template>
      </template>
    </dl>
    <dl v-else-if="step === 2 && lineage.pipeline_run" class="lineage-meta">
      <dt>ID</dt><dd><RouterLink :to="runPath(lineage.pipeline_run.id)">{{ lineage.pipeline_run.id }}</RouterLink></dd>
      <template v-if="isSnapshotRun(lineage.pipeline_run)">
        <dt>{{ t('Source') }}</dt><dd>{{ t('Snapshot') }} · <code>{{ (lineage.pipeline_run.commit_sha ?? lineage.pipeline_run.source_snapshot_id ?? '').slice(0, 12) }}</code></dd>
      </template>
      <template v-else>
        <dt>{{ t('Branch') }}</dt><dd>{{ lineage.pipeline_run.branch }}</dd>
      </template>
      <dt>{{ t('Status') }}</dt><dd><Status :value="lineage.pipeline_run.status" /></dd>
    </dl>
    <template v-else-if="step === 3 && lineage.gate_decision">
      <dl class="lineage-meta">
        <dt>{{ t('Outcome') }}</dt><dd><Status :value="lineage.gate_decision.verdict" /></dd>
        <dt>{{ t('Comparability') }}</dt><dd>{{ t(lineage.gate_decision.comparability) }}</dd>
        <template v-if="lineage.gate_decision.error_classification">
          <dt>{{ t('Error Classification') }}</dt><dd>{{ lineage.gate_decision.error_classification }}</dd>
        </template>
      </dl>
      <pre class="code-block">{{ JSON.stringify(lineage.gate_decision.rule_results_json, null, 2) }}</pre>
    </template>
    <dl v-else-if="step === 4 && lineage.eval_run" class="lineage-meta">
      <dt>ID</dt><dd><RouterLink :to="evaluationPath(lineage.eval_run.id)">{{ lineage.eval_run.id }}</RouterLink></dd>
      <dt>{{ t('Evaluator') }}</dt><dd>{{ lineage.eval_run.evaluator_type }}</dd>
      <dt>{{ t('Status') }}</dt><dd><Status :value="lineage.eval_run.status" /></dd>
    </dl>
    <dl v-else-if="step === 5 && lineage.dataset_version" class="lineage-meta">
      <dt>ID</dt><dd><code>{{ lineage.dataset_version.id }}</code></dd>
      <dt>{{ t('Version Tag') }}</dt><dd>{{ lineage.dataset_version.version_tag }}</dd>
      <dt>{{ t('Content SHA-256') }}</dt><dd><code>{{ lineage.dataset_version.content_sha256 }}</code></dd>
      <dt>{{ t('Cases') }}</dt><dd>{{ lineage.dataset_version.case_count }}</dd>
    </dl>
    <p v-else class="meta">{{ t('Unavailable') }}</p>
  </section>
  <div class="toolbar section-gap lineage-footer">
    <el-button :disabled="step === 0" @click="step--">{{ t('Previous') }}</el-button>
    <span class="meta">{{ step + 1 }} / {{ steps.length }}</span>
    <el-button :disabled="step === steps.length - 1" @click="step++">{{ t('Next') }}</el-button>
  </div>
</template>

<style scoped>
.lineage-steps { gap: 8px; padding-block: 4px; }
.lineage-meta { display: grid; grid-template-columns: minmax(110px, 30%) minmax(0, 1fr); gap: 10px 14px; margin: 0; overflow-wrap: break-word; }
.lineage-meta dt { color: var(--muted); }
.lineage-meta dd { margin: 0; }
.lineage-footer { justify-content: space-between; }
.lineage-footer .el-button { flex-basis: 100px; }
</style>
