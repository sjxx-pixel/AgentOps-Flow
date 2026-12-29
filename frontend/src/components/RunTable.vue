<script setup lang="ts">
import { Archive, ChevronRight, GitBranch } from 'lucide-vue-next'
import { duration, isSnapshotRun, projectPath, runPath, type Blueprint, type Project, type Run } from '../contracts'
import { t, number, time } from '../i18n'
import Status from './Status.vue'

defineProps<{ rows: Run[]; blueprints?: Blueprint[]; projects?: Map<string, Project>; filtered?: boolean }>()
</script>

<template>
  <div class="run-list">
    <p v-if="!rows.length" class="meta empty">{{ t(filtered ? 'No matching runs' : 'No Pipeline Runs yet') }}</p>
    <div v-else class="list-head" aria-hidden="true">
      <span>{{ t('Status') }}</span>
      <span>{{ t('Run') }}</span>
      <span>{{ t(projects ? 'Project' : 'Branch') }}</span>
      <span>{{ t('Commit') }}</span>
      <span>{{ t('Trigger type') }}</span>
      <span>{{ t('Duration (s)') }}</span>
      <span>{{ t('Created at') }}</span>
    </div>
    <article v-for="run in rows" :key="run.id" class="run-record">
      <RouterLink class="run-link" :to="runPath(run.id)" :aria-label="t('Run Detail') + ' · ' + run.id">
        <Status :value="run.status" />
      </RouterLink>
      <code class="run-id" :title="run.id">{{ run.id.slice(0, 8) }}</code>
      <div class="source">
        <div v-if="projects" class="source-proj">
          <RouterLink :to="projectPath(run.project_id) + '/runs'">{{ projects.get(run.project_id)?.name ?? run.project_id }}</RouterLink>
          <el-tag v-if="projects.get(run.project_id)?.status === 'ARCHIVED'" size="small" type="info">{{ t('ARCHIVED') }}</el-tag>
        </div>
        <div v-if="isSnapshotRun(run)" class="branch snapshot-ref" data-testid="run-snapshot-badge">
          <Archive :size="13" /><span>{{ t('Snapshot') }} · {{ (run.commit_sha ?? run.source_snapshot_id ?? '').slice(0, 12) || '—' }}</span>
        </div>
        <div v-else class="branch"><GitBranch :size="13" /><span>{{ run.branch }}</span></div>
      </div>
      <div class="commit">
        <code class="sha" :title="run.commit_sha ?? ''">{{ run.commit_sha?.slice(0, 10) ?? '—' }}</code>
        <RouterLink
          v-if="blueprints"
          class="revision"
          :to="projectPath(run.project_id) + '/pipeline'"
          :title="t('Pipeline Blueprint') + ' · ' + run.blueprint_id"
        >
          {{ t('Blueprint') }} v{{ blueprints.find(item => item.id === run.blueprint_id)?.revision ?? '—' }}
        </RouterLink>
      </div>
      <span class="trigger">{{ t(run.trigger_type) }}</span>
      <span class="duration">{{ number(duration(run.started_at, run.finished_at)) }}<small v-if="run.started_at && run.finished_at"> s</small></span>
      <time :datetime="run.created_at">{{ time(run.created_at) }}</time>
      <ChevronRight :size="16" />
    </article>
  </div>
</template>

<style scoped>
.run-list { container-type: inline-size; font-size: 13px; color: var(--text); }
.empty { padding: 38px 0; text-align: center; }
.run-record, .list-head {
  display: grid;
  position: relative;
  align-items: center;
  justify-items: center;
  text-align: center;
  gap: 12px;
  grid-template-columns: minmax(112px, 0.95fr) 92px minmax(110px, 1.3fr) minmax(176px, 1.4fr) minmax(74px, 0.7fr) minmax(78px, 0.75fr) minmax(150px, 1.25fr) 18px;
  padding: 14px 12px;
  overflow-wrap: break-word;
  font-variant-numeric: tabular-nums;
}

.list-head { background: var(--subtle); color: var(--muted); font-weight: 600; font-size: 12px; border-radius: 8px; padding-block: 10px; }
.list-head span { white-space: nowrap; }
.run-record { transition: background-color .14s; }
.run-record + .run-record { border-top: 1px solid var(--border); }
.run-record:hover, .run-record:focus-within { background: var(--canvas); }
.run-record time, .run-record > svg, .source a + .branch { color: var(--muted); font-size: 12px; }
.run-record time, .trigger, .duration { white-space: nowrap; }
.run-record > svg { justify-self: end; transition: transform .16s var(--ease), color .16s; }
.run-record:hover > svg { transform: translateX(2px); color: var(--accent); }
.run-id { font-size: 12.5px; font-weight: 500; color: var(--ink); white-space: nowrap; }
.source { display: grid; justify-items: center; gap: 2px; min-width: 0; }
.source-proj { display: inline-flex; align-items: center; gap: 6px; flex-wrap: wrap; justify-content: center; }
.source a { font-weight: 600; }
.branch { display: inline-flex; align-items: center; gap: 5px; min-width: 0; }
.snapshot-ref { color: var(--accent); font-weight: 550; }
.commit { display: flex; flex-wrap: nowrap; justify-content: center; gap: 8px; align-items: center; min-width: 0; }
.commit .sha, .commit .revision {
  display: inline-flex;
  align-items: center;
  height: 24px;
  line-height: 1;
  padding: 0 8px;
  border-radius: 6px;
  font-size: 12px;
  white-space: nowrap;
}
.revision { background: var(--active); font-weight: 550; }
.run-link::after { content: ""; position: absolute; inset: 0; }
.source a, .revision { position: relative; }
.run-link:hover { text-decoration: none; }

@container (width < 940px) {
  .list-head { display: none; }
  .run-record {
    grid-template-columns: auto minmax(0, 1fr) auto 16px;
    justify-items: start;
    text-align: left;
    gap: 8px 14px;
    padding-inline: 4px;
  }
  .source { justify-items: start; }
  .commit { justify-content: flex-start; }
  .run-link { grid-column: 1; grid-row: 1; }
  .source { grid-column: 2; grid-row: 1; }
  .run-id { grid-column: 3; grid-row: 1; justify-self: end; }
  .commit { grid-column: 1 / 3; grid-row: 2; }
  .duration { grid-column: 3; grid-row: 2; justify-self: end; }
  .trigger { grid-column: 1; grid-row: 3; }
  .run-record time { grid-column: 2 / 4; grid-row: 3; }
  .run-record > svg { grid-area: 1 / 4 / 4 / 5; }
}

@container (width < 530px) {
  .run-record { grid-template-columns: minmax(0, 1fr) auto; }
  .run-record > svg { display: none; }
  .source { grid-area: 1 / 1; }
  .run-link { grid-area: 1 / 2; justify-self: end; }
  .run-id { grid-area: 2 / 1; justify-self: start; }
  .trigger { grid-area: 2 / 2; justify-self: end; }
  .commit { grid-area: 3 / 1 / 4 / 3; }
  .run-record time { grid-area: 4 / 1; }
  .duration { grid-area: 4 / 2; justify-self: end; }
}
</style>
