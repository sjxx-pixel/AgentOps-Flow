<script setup lang="ts">
import { computed, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import {
  BookOpen, CheckCircle2, Circle, CircleDot, Container, Cpu, Database,
  FolderSearch, Laptop, Plus, Server, Sparkles, X,
} from 'lucide-vue-next'
import type { DevelopmentHost } from '../contracts'
import { t } from '../i18n'
import {
  dismissQuickStart,
  openUserGuide,
  quickStartDismissed,
  syncQuickStartDismissed,
} from '../userGuide'

const props = defineProps<{
  hosts: DevelopmentHost[]
  authorizedRootCount: number
  rootsLoaded: boolean
  projectCount: number
  localServiceCount: number
  runningServiceCount: number
  recentRunCount: number
  jenkinsStatus: string | null
  inDesktop: boolean
  desktopHostReady: boolean
  ciStackRunning: boolean
}>()

const emit = defineEmits<{
  discover: []
  newProject: []
  openCiEngine: []
}>()

const router = useRouter()

onMounted(() => {
  syncQuickStartDismissed()
})

const onlineHosts = computed(() => props.hosts.filter(host => host.status === 'ONLINE'))
const hasOnlineHost = computed(() => onlineHosts.value.length > 0 || (props.inDesktop && props.desktopHostReady))
const hasAuthorizedRoot = computed(() => props.authorizedRootCount > 0)

type StepState = 'done' | 'active' | 'todo' | 'optional'

const step1State = computed<StepState>(() => {
  if (hasOnlineHost.value && hasAuthorizedRoot.value) return 'done'
  if (hasOnlineHost.value) return 'active'
  return 'todo'
})

const step2State = computed<StepState>(() => {
  if (props.projectCount > 0) return 'done'
  return step1State.value === 'done' ? 'active' : 'todo'
})

const ciReady = computed(() => props.ciStackRunning || props.jenkinsStatus === 'UP')
const step3State = computed<StepState>(() => {
  if (ciReady.value || props.recentRunCount > 0) return 'done'
  return 'optional'
})

const coreDoneCount = computed(() =>
  (step1State.value === 'done' ? 1 : 0) + (step2State.value === 'done' ? 1 : 0),
)

const step1Detail = computed(() => {
  if (step1State.value === 'done') {
    return `${onlineHosts.value.length || 1} ${t('online host(s)')} · ${props.authorizedRootCount} ${t('authorized folder(s)')}`
  }
  if (props.inDesktop && hasOnlineHost.value) {
    return props.rootsLoaded
      ? t('Built-in 0-port Desktop host is ready. Click Discover Local Projects to authorize your first folder in 1 click.')
      : t('Built-in 0-port Desktop host is ready.')
  }
  if (hasOnlineHost.value) {
    return t('Local host is online, but no authorized folder is configured yet. Add one in Local Hosts settings.')
  }
  return props.inDesktop
    ? t('Waiting for the built-in 0-port Desktop host, or inspect status in Local Hosts settings.')
    : t('Pair a local host companion (aof-hostd) and authorize a folder to discover local projects, or skip straight to Step 2 for Git repositories.')
})

const step2Detail = computed(() => {
  if (props.projectCount > 0) {
    if (props.runningServiceCount > 0) {
      return `${props.projectCount} ${t('active project(s)')} · ${props.runningServiceCount}/${props.localServiceCount} ${t('Services running')}`
    }
    if (props.localServiceCount > 0) {
      return `${props.projectCount} ${t('active project(s)')} · ${props.localServiceCount} ${t('local service(s) configured')}`
    }
    return `${props.projectCount} ${t('active project(s)')}`
  }
  return t('Start as a local-only project without Git, or register a GitHub / Gitee / local Git repository.')
})

const step3Detail = computed(() => {
  if (ciReady.value) {
    return t('CI Execution Engine is running. You can also connect AI models, datasets, knowledge snapshots, or Agent MCP anytime.')
  }
  if (props.recentRunCount > 0) {
    return `${props.recentRunCount} ${t('recent pipeline run(s) recorded')}`
  }
  return props.inDesktop
    ? t('Not required to start: turn on the built-in CI Engine (Docker + Jenkins), configure AI models, or install 0-port Agent MCP only when needed.')
    : t('Not required to start: configure AI models, Eval Datasets, Jenkins, or Agent MCP tokens whenever you need them.')
})

function goTo(path: string, query?: Record<string, string>) {
  void router.push(query ? { path, query } : path)
}

function openCi() {
  if (props.inDesktop) {
    emit('openCiEngine')
  } else {
    goTo('/settings', { section: 'jenkins' })
  }
}
</script>

<template>
  <section
    v-if="!quickStartDismissed"
    class="panel quickstart"
    data-testid="quickstart-checklist"
    :aria-label="t('First-Time Quick-Start Checklist')"
  >
    <div class="quickstart-head">
      <div class="quickstart-title">
        <span class="quickstart-badge">
          <Sparkles :size="14" />
          {{ coreDoneCount === 2 ? t('Core setup complete') : t('Quick Start') }}
          <strong data-testid="quickstart-progress">{{ coreDoneCount }}/2</strong>
        </span>
        <div>
          <h2>{{ t('Get started with AgentOpsFlow in 3 steps') }}</h2>
          <p class="meta">
            {{ t('Progress updates automatically from your live workspace state.') }}
          </p>
        </div>
      </div>
      <div class="toolbar">
        <el-button
          size="small"
          plain
          data-testid="quickstart-open-guide-btn"
          @click="openUserGuide('quickstart')"
        >
          <BookOpen :size="14" />{{ t('Open Full User Guide') }}
        </el-button>
        <button
          type="button"
          class="icon-button"
          data-testid="quickstart-dismiss-btn"
          :title="t('Dismiss Quick-Start Checklist')"
          :aria-label="t('Dismiss Quick-Start Checklist')"
          @click="dismissQuickStart()"
        >
          <X />
        </button>
      </div>
    </div>

    <div class="mental-model" data-testid="quickstart-mental-model">
      <span class="model-pill">
        <Laptop :size="13" />
        <strong>{{ t('Local-First') }}</strong>
        <span>{{ t('Code stays on your machine; Desktop runs with 0 TCP ports.') }}</span>
      </span>
      <span class="model-pill">
        <Cpu :size="13" />
        <strong>{{ t('LLM-Optional') }}</strong>
        <span>{{ t('Discover local projects, run services, and enforce deterministic checks with zero API keys.') }}</span>
      </span>
      <span class="model-pill">
        <Container :size="13" />
        <strong>{{ t('Docker-Optional') }}</strong>
        <span>{{ t('Only needed when running isolated Jenkins builds, container evals, or Compose releases.') }}</span>
      </span>
    </div>

    <ol class="step-grid">
      <li class="step-card" :class="'step--' + step1State" data-testid="quickstart-step-1">
        <div class="step-head">
          <CheckCircle2 v-if="step1State === 'done'" :size="18" class="step-icon ok" />
          <CircleDot v-else-if="step1State === 'active'" :size="18" class="step-icon active" />
          <Circle v-else :size="18" class="step-icon" />
          <span class="step-label">{{ t('Step 1') }}</span>
          <span class="step-pill" :class="'pill--' + step1State">
            {{ t(step1State === 'done' ? 'Completed' : step1State === 'active' ? 'Host Ready' : 'To Do') }}
          </span>
        </div>
        <h3>{{ t('Confirm Local Host & Authorize a Folder') }}</h3>
        <p class="step-desc">{{ step1Detail }}</p>
        <div class="step-actions">
          <el-button
            size="small"
            :type="step1State === 'done' || (!inDesktop && !hasOnlineHost) ? 'default' : 'primary'"
            :plain="step1State === 'done' || (!inDesktop && !hasOnlineHost)"
            data-testid="quickstart-step1-discover-btn"
            @click="emit('discover')"
          >
            <FolderSearch :size="14" />{{ t(inDesktop && !hasAuthorizedRoot ? 'Authorize & Discover Folder' : 'Discover Local Projects') }}
          </el-button>
          <el-button
            size="small"
            :type="!inDesktop && !hasOnlineHost ? 'primary' : 'default'"
            :plain="inDesktop || hasOnlineHost"
            data-testid="quickstart-step1-hosts-btn"
            @click="goTo('/settings', { section: 'local-hosts' })"
          >
            <Server :size="14" />{{ t('Local Hosts') }}
          </el-button>
        </div>
      </li>

      <li class="step-card" :class="'step--' + step2State" data-testid="quickstart-step-2">
        <div class="step-head">
          <CheckCircle2 v-if="step2State === 'done'" :size="18" class="step-icon ok" />
          <CircleDot v-else-if="step2State === 'active'" :size="18" class="step-icon active" />
          <Circle v-else :size="18" class="step-icon" />
          <span class="step-label">{{ t('Step 2') }}</span>
          <span class="step-pill" :class="'pill--' + step2State">
            {{ t(step2State === 'done' ? 'Completed' : step2State === 'active' ? 'Up Next' : 'To Do') }}
          </span>
        </div>
        <h3>{{ t('Import or Create Your First Project') }}</h3>
        <p class="step-desc">{{ step2Detail }}</p>
        <div class="step-actions">
          <el-button
            size="small"
            :type="step2State === 'done' ? 'default' : 'primary'"
            :plain="step2State === 'done'"
            data-testid="quickstart-step2-discover-btn"
            @click="emit('discover')"
          >
            <FolderSearch :size="14" />{{ t('Discover Local Projects') }}
          </el-button>
          <el-button
            size="small"
            plain
            data-testid="quickstart-step2-new-btn"
            @click="emit('newProject')"
          >
            <Plus :size="14" />{{ t('New Project') }}
          </el-button>
        </div>
      </li>

      <li class="step-card" :class="'step--' + step3State" data-testid="quickstart-step-3">
        <div class="step-head">
          <CheckCircle2 v-if="step3State === 'done'" :size="18" class="step-icon ok" />
          <Circle v-else :size="18" class="step-icon optional" />
          <span class="step-label">{{ t('Step 3') }}</span>
          <span class="step-pill" :class="'pill--' + step3State">
            {{ t(step3State === 'done' ? 'Active' : 'Optional') }}
          </span>
        </div>
        <h3>{{ t('Enable AI Eval, CI Engine, or Agent MCP on Demand') }}</h3>
        <p class="step-desc">{{ step3Detail }}</p>
        <div class="step-actions">
          <el-button
            size="small"
            plain
            data-testid="quickstart-step3-ci-btn"
            @click="openCi"
          >
            <Container :size="14" />{{ t(inDesktop ? (ciStackRunning ? 'CI Engine: Running' : 'Start CI Engine') : 'Jenkins Execution Engine') }}
          </el-button>
          <el-button
            size="small"
            plain
            data-testid="quickstart-step3-mcp-btn"
            @click="goTo('/settings', { section: 'agent-tokens' })"
          >
            <Cpu :size="14" />{{ t('Agent MCP') }}
          </el-button>
          <el-button
            size="small"
            plain
            data-testid="quickstart-step3-models-btn"
            @click="goTo('/settings', { section: 'models' })"
          >
            <Sparkles :size="14" />{{ t('Configure AI Models') }}
          </el-button>
          <el-button
            size="small"
            plain
            data-testid="quickstart-step3-datasets-btn"
            @click="goTo('/datasets')"
          >
            <Database :size="14" />{{ t('Datasets') }}
          </el-button>
        </div>
      </li>
    </ol>
  </section>
</template>

<style scoped>
.quickstart {
  container-type: inline-size;
  display: grid;
  gap: 16px;
  border-color: color-mix(in srgb, var(--accent) 26%, var(--border));
  background: linear-gradient(180deg, color-mix(in srgb, var(--active) 48%, var(--surface)) 0%, var(--surface) 44%);
}

.quickstart-head {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}

.quickstart-title {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px;
  min-width: 0;
}

.quickstart-title h2 { font-size: 16px; color: var(--ink); }
.quickstart-title .meta { margin-top: 2px; font-size: 12.5px; }

.quickstart-badge {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 5px 10px;
  border-radius: 999px;
  background: var(--active);
  color: var(--accent);
  font-size: 12px;
  font-weight: 600;
  white-space: nowrap;
}

.quickstart-badge strong {
  font-variant-numeric: tabular-nums;
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--surface);
}

.mental-model {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
}

.model-pill {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 6px;
  padding: 9px 12px;
  border-radius: 9px;
  background: var(--subtle);
  border: 1px solid var(--border);
  font-size: 12.5px;
  color: var(--text);
}

.model-pill svg { color: var(--accent); align-self: center; }
.model-pill strong { color: var(--ink); font-weight: 650; }
.model-pill span { color: var(--muted); flex-basis: 100%; font-size: 12px; line-height: 1.45; }

.step-grid {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 14px;
}

.step-card {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 15px 16px;
  border-radius: 11px;
  border: 1px solid var(--border);
  background: var(--surface);
  min-width: 0;
  transition: border-color .18s var(--ease), background-color .18s var(--ease), box-shadow .18s var(--ease);
}

.step-card.step--done {
  border-color: color-mix(in srgb, var(--success) 32%, var(--border));
  background: color-mix(in srgb, var(--success-bg) 28%, var(--surface));
}

.step-card.step--active {
  border-color: color-mix(in srgb, var(--accent) 42%, var(--border));
  box-shadow: 0 3px 12px rgb(49 90 223 / 7%);
}

.step-head {
  display: flex;
  align-items: center;
  gap: 7px;
  font-size: 12px;
}

.step-icon { color: var(--muted); }
.step-icon.ok { color: var(--success); }
.step-icon.active { color: var(--accent); }
.step-icon.optional { color: var(--muted); }

.step-label {
  font-weight: 650;
  color: var(--muted);
  text-transform: uppercase;
  letter-spacing: .04em;
  white-space: nowrap;
  flex-shrink: 0;
}

.step-pill {
  margin-left: auto;
  padding: 1px 8px;
  border-radius: 999px;
  font-size: 11.5px;
  font-weight: 600;
  white-space: nowrap;
  flex-shrink: 0;
  background: var(--subtle);
  color: var(--muted);
}

.step-pill.pill--done { background: var(--success-bg); color: var(--success); }
.step-pill.pill--active { background: var(--active); color: var(--accent); }

.step-card h3 {
  font-size: 14px;
  color: var(--ink);
  line-height: 1.4;
}

.step-desc {
  font-size: 12.5px;
  color: var(--muted);
  line-height: 1.55;
  flex: 1;
}

.step-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 7px;
  padding-top: 4px;
}

@container (width < 840px) {
  .mental-model, .step-grid { grid-template-columns: minmax(0, 1fr); }
}

@media (width <= 1160px) {
  .mental-model, .step-grid { grid-template-columns: minmax(0, 1fr); }
}
</style>
