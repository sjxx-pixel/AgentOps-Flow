<script setup lang="ts">
import { computed, type Component } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  ArrowRight, BookOpen, CheckCircle2, Container, Cpu, Database, FolderSearch,
  HelpCircle, KeyRound, Laptop, ListChecks, RotateCcw, Server, ShieldCheck,
  Sparkles, Wrench,
} from 'lucide-vue-next'
import { t } from '../i18n'
import {
  quickStartDismissed,
  restoreQuickStart,
  type GuideChapterId,
} from '../userGuide'

const props = defineProps<{
  open: boolean
  chapter: GuideChapterId
  inDesktop: boolean
  ciRunning: boolean
}>()

const emit = defineEmits<{
  'update:open': [value: boolean]
  'update:chapter': [value: GuideChapterId]
  openCiEngine: []
}>()

const router = useRouter()
const route = useRoute()

interface ChapterDef {
  id: GuideChapterId
  title: string
  subtitle: string
  icon: Component
}

const chapters: ChapterDef[] = [
  {
    id: 'quickstart',
    title: 'Quick Start',
    subtitle: '3 steps from first launch to running a project',
    icon: Sparkles,
  },
  {
    id: 'local-dev',
    title: 'Local Discovery & Dev Services',
    subtitle: '0-port host, folder boundaries, browse vs batch scan',
    icon: Laptop,
  },
  {
    id: 'eval-gate',
    title: 'AI Evaluation & Quality Gates',
    subtitle: 'LLM-optional, 5-state GateEngine, baselines & waivers',
    icon: ShieldCheck,
  },
  {
    id: 'ci-mcp',
    title: 'CI Engine & Agent MCP',
    subtitle: 'On-demand Docker+Jenkins and 1-click zero-port MCP',
    icon: Container,
  },
  {
    id: 'troubleshooting',
    title: 'Troubleshooting & AI Diagnosis',
    subtitle: 'Auto root-cause popups, local Ollama vs cloud AI, & FAQ',
    icon: HelpCircle,
  },
]

const currentChapter = computed(() =>
  chapters.find(item => item.id === props.chapter) ?? chapters[0],
)

function selectChapter(id: GuideChapterId) {
  emit('update:chapter', id)
}

function close() {
  emit('update:open', false)
}

function jumpTo(path: string, query?: Record<string, string>) {
  close()
  void router.push(query ? { path, query } : path)
}

function jumpDiscoverLocal() {
  close()
  if (route.path === '/' || route.path === '/projects') {
    window.dispatchEvent(new CustomEvent('aof:open-local-discovery'))
    return
  }
  void router.push({ path: '/projects', query: { discover: '1' } })
}

function jumpCiEngine() {
  close()
  if (props.inDesktop) {
    emit('openCiEngine')
    return
  }
  void router.push({ path: '/settings', query: { section: 'jenkins' } })
}

function reopenQuickStartOnDashboard() {
  restoreQuickStart()
  close()
  if (route.path !== '/') {
    void router.push('/')
  }
}
</script>

<template>
  <el-drawer
    :model-value="open"
    direction="rtl"
    size="min(820px, 95vw)"
    class="user-guide-drawer"
    :title="t('User Guide')"
    @close="close"
  >
    <div class="guide-shell" data-testid="user-guide-drawer">
      <div
        v-if="quickStartDismissed"
        class="restore-banner"
        data-testid="guide-restore-quickstart-banner"
      >
        <div class="restore-copy">
          <strong>{{ t('Quick-Start Checklist is currently hidden on Dashboard') }}</strong>
          <span>{{ t('Re-enable it anytime to track live onboarding progress on your overview page.') }}</span>
        </div>
        <el-button
          size="small"
          type="primary"
          plain
          data-testid="guide-restore-quickstart-btn"
          @click="reopenQuickStartOnDashboard"
        >
          <RotateCcw :size="14" />{{ t('Show Quick-Start on Dashboard') }}
        </el-button>
      </div>

      <div class="guide-layout">
        <nav class="chapter-nav" role="tablist" :aria-label="t('User Guide Chapters')">
          <button
            v-for="(item, idx) in chapters"
            :key="item.id"
            type="button"
            role="tab"
            class="chapter-tab"
            :class="{ active: chapter === item.id }"
            :aria-selected="chapter === item.id"
            :data-testid="'guide-tab-' + item.id"
            @click="selectChapter(item.id)"
          >
            <span class="chapter-num">{{ idx + 1 }}</span>
            <span class="chapter-text">
              <strong>{{ t(item.title) }}</strong>
              <small>{{ t(item.subtitle) }}</small>
            </span>
          </button>
        </nav>

        <article :key="currentChapter.id" class="chapter-body" role="tabpanel" :data-testid="'guide-panel-' + currentChapter.id">
          <header class="chapter-header">
            <div class="chapter-icon"><component :is="currentChapter.icon" :size="20" /></div>
            <div>
              <h2>{{ t(currentChapter.title) }}</h2>
              <p class="meta">{{ t(currentChapter.subtitle) }}</p>
            </div>
          </header>

          <!-- Chapter 1: Quick Start -->
          <template v-if="chapter === 'quickstart'">
            <div class="callout-card accent">
              <div class="callout-title">
                <Sparkles :size="16" />
                <strong>{{ t('Core Mental Model: Local-First · LLM-Optional · Docker-Optional') }}</strong>
              </div>
              <p>
                {{ t('You do NOT need Docker or an LLM API key to start using AgentOpsFlow. Begin by discovering your local folders and running services locally, then enable AI evaluation, Jenkins CI, or Agent MCP only when you need them.') }}
              </p>
            </div>

            <ol class="guide-steps">
              <li>
                <div class="guide-step-num">1</div>
                <div class="guide-step-body">
                  <h3>{{ t('Authorize a Local Folder') }}</h3>
                  <p>
                    {{ t('On Desktop, the built-in 0-port Development Host (aof-hostd) starts automatically. Click Discover Local Projects and pick any trusted subfolder (such as D:\\Work). On Web, pair aof-hostd and register a folder in Settings -> Local Hosts.') }}
                  </p>
                </div>
              </li>
              <li>
                <div class="guide-step-num">2</div>
                <div class="guide-step-body">
                  <h3>{{ t('Discover a Local Project or Register a Git Repository') }}</h3>
                  <p>
                    {{ t('Import a local directory as a LOCAL_ONLY project with zero Git setup (and run full CI/Eval/Gate/Compose pipelines via immutable Source Snapshots — 1-click local capture or .tar.gz / .zip upload), or register a GitHub, Gitee, self-hosted GitLab, Gitea/Forgejo, or Generic Git (HTTPS / SSH) repository directly.') }}
                  </p>
                </div>
              </li>
              <li>
                <div class="guide-step-num">3</div>
                <div class="guide-step-body">
                  <h3>{{ t('Launch Local Services, Troubleshoot with AI, or Run CI/CD') }}</h3>
                  <p>
                    {{ t('Open your Project Overview to manage local Development Services, capture/upload a Source Snapshot for 1-click Snapshot & Run CI, or trigger CI + AI Evaluation + Quality Gate runs. Whenever any error or service crash occurs, the unified Root Cause & Troubleshooting Guide dialog opens automatically with root cause, steps, and optional AI Root-Cause Diagnosis (local Ollama recommended for zero privacy risk).') }}
                  </p>
                </div>
              </li>
            </ol>

            <div class="action-bar">
              <el-button type="primary" data-testid="guide-action-discover" @click="jumpDiscoverLocal">
                <FolderSearch :size="15" />{{ t('Discover Local Projects Now') }}
              </el-button>
              <el-button plain data-testid="guide-action-local-hosts" @click="jumpTo('/settings', { section: 'local-hosts' })">
                <Server :size="15" />{{ t('Go to Local Hosts Settings') }}
              </el-button>
              <el-button plain data-testid="guide-action-projects" @click="jumpTo('/projects')">
                <ArrowRight :size="15" />{{ t('All Projects') }}
              </el-button>
            </div>
          </template>

          <!-- Chapter 2: Local Discovery & Dev Services -->
          <template v-else-if="chapter === 'local-dev'">
            <div class="info-grid">
              <section class="info-card">
                <h3><Laptop :size="16" /> {{ t('Built-in 0-Port Desktop Host vs Companion Host') }}</h3>
                <p>
                  {{ t('Desktop communicates with its bundled control plane and aof-hostd over a local Windows Named Pipe (0 TCP ports exposed). In Web mode, generate a 10-minute one-time pairing token in Local Hosts settings and run aof-hostd on your Windows or WSL2 machine.') }}
                </p>
              </section>

              <section class="info-card">
                <h3><ShieldCheck :size="16" /> {{ t('Authorized Root Safety Boundaries') }}</h3>
                <ul class="guide-list">
                  <li>{{ t('Drive roots (C:\\, D:\\) and network shares are blocked (UNSAFE_ROOT) — pick a concrete project workspace subfolder.') }}</li>
                  <li>{{ t('Symlinks and reparse points (such as OneDrive virtual folders) are blocked (UNSAFE_PATH) — choose a regular local directory.') }}</li>
                  <li>{{ t('Discovery is strictly read-only and bounded; deleting or unbinding a project never modifies or deletes your local source code.') }}</li>
                </ul>
              </section>

              <section class="info-card">
                <h3><FolderSearch :size="16" /> {{ t('Single-Folder Browse vs Batch Directory Scan') }}</h3>
                <ul class="guide-list">
                  <li><strong>{{ t('Pick a Project Folder') }}</strong>: {{ t('Recommended for first-time import. Navigate subfolders inside your authorized root, inspect a single project cleanly, and see bound/overlap conflicts immediately.') }}</li>
                  <li><strong>{{ t('Scan Directory (Batch)') }}</strong>: {{ t('Automatically separates recommended application projects from nested/reference repos and supports excluding directories, pinning roots, or merging services.') }}</li>
                </ul>
              </section>

              <section class="info-card">
                <h3><Wrench :size="16" /> {{ t('Authoritative Discovery, Re-detect & Safe Port Leases') }}</h3>
                <p>
                  {{ t('Static discovery reconciles Python/Node entrypoints and ports against Dockerfile CMD/ENTRYPOINT, docker-compose command, Vite/Next proxy configs, and launch scripts so legacy duplicate entrypoints are not falsely listed. Use More -> Re-detect anytime to Apply or Apply & Start updated configs (stale crash errors clear automatically once updated). Exclusive Port Leases prevent collisions, and the platform never kills external processes.') }}
                </p>
                <p>
                  {{ t('4-layer Compose dependency recognition automatically identifies 50+ middleware engines (databases, caches, vector stores, queues, object storage, local LLMs, OTLP) while excluding app/gateway containers and skipping ports already satisfied by external containers or native host services.') }}
                </p>
              </section>
            </div>

            <div class="action-bar">
              <el-button type="primary" data-testid="guide-action-discover-2" @click="jumpDiscoverLocal">
                <FolderSearch :size="15" />{{ t('Discover Local Projects Now') }}
              </el-button>
              <el-button plain data-testid="guide-action-local-hosts-2" @click="jumpTo('/settings', { section: 'local-hosts' })">
                <Server :size="15" />{{ t('Go to Local Hosts Settings') }}
              </el-button>
            </div>
          </template>

          <!-- Chapter 3: AI Evaluation & Quality Gates -->
          <template v-else-if="chapter === 'eval-gate'">
            <div class="info-grid">
              <section class="info-card">
                <h3><Database :size="16" /> {{ t('Composable Eval Engines, Datasets & Egress Control') }}</h3>
                <ul class="guide-list">
                  <li>{{ t('Compose up to three unified engines per pipeline: Built-in Deterministic (zero-LLM offline default), DeepEval (RAG & agent trajectory metrics), and Promptfoo (black-box HTTP E2E & AI red-team security).') }}</li>
                  <li>{{ t('Each engine runs with a pinned worker version by default or an explicit X.Y.Z override; resolved engine versions are recorded for strict baseline comparability.') }}</li>
                  <li>{{ t('Each Eval Dataset carries a sensitivity level (PUBLIC / INTERNAL / RESTRICTED) and an Allow External LLM switch; external model calls and external Langfuse score export are blocked when disabled.') }}</li>
                  <li>{{ t('Capture immutable read-only Knowledge Snapshots (local files, HTTP API, MySQL views, Milvus REST) tagged with Authority Tiers T1–T5, and review Playbook, vendor-neutral OTLP/OpenInference/JSONL failure log, or optional Langfuse trace candidates before publishing a Dataset Version.') }}</li>
                  <li>{{ t('Iterate locally in sub-seconds via zero-dependency Python/TypeScript Eval SDKs (aof eval) and import online OTLP/OpenInference/JSONL failure logs (Datasets -> Import Failure Logs or aof import-failures). Local SDK runs stay strictly SELF_REPORTED (zero Baseline/Release authority), and imported failure logs isolate T4/T5 observations until a human anchors an Oracle or expectation.') }}</li>
                </ul>
              </section>

              <section class="info-card">
                <h3><ShieldCheck :size="16" /> {{ t('5-State Deterministic Quality Gate') }}</h3>
                <p>
                  {{ t('GateEngine is 100% deterministic and policy-driven — pass/fail release authority is never delegated to free-form LLM judgment.') }}
                </p>
                <div class="verdict-pills">
                  <span class="v-pill v-pass">PASS</span>
                  <span class="v-pill v-fail">FAIL</span>
                  <span class="v-pill v-warn">WARNING</span>
                  <span class="v-pill v-skip">SKIPPED</span>
                  <span class="v-pill v-err">ERROR</span>
                </div>
                <p class="small-note">
                  {{ t('Missing eval reports, crashed evaluators, empty datasets, or uncomputable metrics yield ERROR. Both FAIL and ERROR block protected deployment stages.') }}
                </p>
              </section>

              <section class="info-card">
                <h3><CheckCircle2 :size="16" /> {{ t('Baseline Comparability, Waivers & Human Review') }}</h3>
                <ul class="guide-list">
                  <li>{{ t('Baseline deltas are computed only when comparability is DIRECT (matching Dataset Version content hash and evaluator config); mismatches are flagged LIMITED or INCOMPATIBLE. Use Comparison -> Case-by-Case Diff Workbench to inspect status flips, multiline output diffs, Binary Rubric flips, tool trajectories, and deterministic Gate-Rule Attribution.') }}</li>
                  <li>{{ t('Authorized operators can record an audited Gate Waiver for FAIL or WARNING verdicts, while ERROR always requires corrected evidence in a new Pipeline Run.') }}</li>
                </ul>
              </section>
            </div>

            <div class="action-bar">
              <el-button type="primary" data-testid="guide-action-datasets" @click="jumpTo('/datasets')">
                <Database :size="15" />{{ t('Datasets') }}
              </el-button>
              <el-button plain data-testid="guide-action-knowledge" @click="jumpTo('/knowledge')">
                <BookOpen :size="15" />{{ t('Knowledge') }}
              </el-button>
              <el-button plain data-testid="guide-action-models" @click="jumpTo('/settings', { section: 'models' })">
                <Sparkles :size="15" />{{ t('Configure AI Models') }}
              </el-button>
              <el-button plain data-testid="guide-action-gates" @click="jumpTo('/quality-gates')">
                <ShieldCheck :size="15" />{{ t('Quality Gates') }}
              </el-button>
            </div>
          </template>

          <!-- Chapter 4: CI Engine & Agent MCP -->
          <template v-else-if="chapter === 'ci-mcp'">
            <div class="info-grid">
              <section class="info-card">
                <h3><Container :size="16" /> {{ t('On-Demand Built-in CI Execution Engine (Docker + Jenkins)') }}</h3>
                <ul class="guide-list">
                  <li>{{ t('Local project discovery, datasets, knowledge snapshots, and zero-port MCP all run with 0 Docker containers.') }}</li>
                  <li>{{ t('When you want isolated Jenkins builds, container evaluation, or managed/Compose deployments, open the CI Engine dialog from the top bar to preflight Docker Desktop, start the built-in stack, and auto-bind encrypted workspace credentials.') }}</li>
                  <li>{{ t('Stop the CI Engine anytime to release RAM. Deployments acquire an exclusive environment mutex lock and preserve persistent volumes on rollback.') }}</li>
                  <li>{{ t('Customize first-deploy dependencies & versions via Starter Compose Customizer in Onboarding Readiness, or configure per-environment service subsets, Compose profiles, and image version overrides in Deployments.') }}</li>
                </ul>
              </section>

              <section class="info-card">
                <h3><Cpu :size="16" /> {{ t('Agent MCP Integration (Antigravity / Cursor / Claude)') }}</h3>
                <ul class="guide-list">
                  <li>{{ t('Create a scoped viewer or operator Agent Token in Settings -> Agent MCP (1–365 day expiry, revocable anytime).') }}</li>
                  <li>{{ t('Desktop offers 1-click installation into Antigravity, Cursor, and Claude Desktop over the zero-port stdio pipe (--pipe auto). Web mode provides copyable Streamable HTTP (/mcp) and stdio JSON configs.') }}</li>
                  <li>{{ t('Security boundary: Agent tokens can inspect context, manage confirmed local services, trigger/diagnose runs, and draft candidates — they can NEVER read secrets, waive gates, self-approve, or deploy releases.') }}</li>
                </ul>
              </section>
            </div>

            <div class="action-bar">
              <el-button type="primary" data-testid="guide-action-ci-engine" @click="jumpCiEngine">
                <Container :size="15" />{{ t(inDesktop ? (ciRunning ? 'CI Engine: Running' : 'Open CI Execution Engine') : 'Jenkins Execution Engine') }}
              </el-button>
              <el-button plain data-testid="guide-action-mcp-tokens" @click="jumpTo('/settings', { section: 'agent-tokens' })">
                <KeyRound :size="15" />{{ t('Create Agent MCP Token') }}
              </el-button>
              <el-button plain data-testid="guide-action-runs" @click="jumpTo('/runs')">
                <ListChecks :size="15" />{{ t('Pipeline Runs (CI/CD)') }}
              </el-button>
            </div>
          </template>

          <!-- Chapter 5: Troubleshooting & AI Diagnosis -->
          <template v-else>
            <div class="faq-list">
              <section class="faq-item" data-testid="faq-ai-root-cause-diagnosis">
                <h3>{{ t('How to Configure AI Root-Cause Diagnosis (Local Ollama vs Cloud Models)') }}</h3>
                <p>
                  {{ t('Whenever an operation fails or a local service crashes, AgentOpsFlow opens the Root Cause & Troubleshooting Guide dialog with deterministic causes and steps. For complex tracebacks, click AI Root-Cause Diagnosis inside the dialog:') }}
                </p>
                <ul class="guide-list">
                  <li><strong>{{ t('Recommended — Local Model (Ollama / vLLM / LM Studio)') }}</strong>: {{ t('Install Ollama locally (e.g. ollama pull qwen2.5-coder:7b), then add a profile in Settings -> Models with endpoint http://127.0.0.1:11434/v1 and Local Model enabled. All logs stay 100% on your PC with zero privacy risk and work even on RESTRICTED projects.') }}</li>
                  <li><strong>{{ t('Optional — Cloud Model (OpenAI / DeepSeek / Anthropic / Gemini)') }}</strong>: {{ t('Add a cloud profile with an encrypted API key credential. Before sending anything outside your machine, AgentOpsFlow automatically masks secrets, strips host absolute paths to <HOST_PATH>, excludes .env files, shows the exact redacted preview, and asks for your explicit confirmation.') }}</li>
                  <li><strong>{{ t('No Model Configured Yet') }}</strong>: {{ t('Deterministic root-cause guidance still works out of the box, and the troubleshooting dialog will remind you with a 1-click button to set up a local or cloud model when you need AI diagnosis.') }}</li>
                </ul>
                <div class="faq-actions">
                  <el-button size="small" type="primary" plain data-testid="faq-action-models" @click="jumpTo('/settings', { section: 'models' })">
                    <Sparkles :size="14" />{{ t('Configure Local / Cloud AI Model') }}
                  </el-button>
                </div>
              </section>

              <section class="faq-item">
                <h3>{{ t('Cannot find my project or Authorized Directory list is empty') }}</h3>
                <p>
                  {{ t('AgentOpsFlow never scans your whole disk automatically. On Desktop, click Choose Authorized Folder directly inside Discover Local Projects to pick a project folder and register it in 1 click. On Web, open Settings -> Local Hosts to pair aof-hostd and add a root.') }}
                </p>
                <div class="faq-actions">
                  <el-button size="small" plain data-testid="faq-action-discover" @click="jumpDiscoverLocal">
                    <FolderSearch :size="14" />{{ t('Discover Local Projects Now') }}
                  </el-button>
                  <el-button size="small" plain data-testid="faq-action-hosts" @click="jumpTo('/settings', { section: 'local-hosts' })">
                    <Server :size="14" />{{ t('Go to Local Hosts Settings') }}
                  </el-button>
                </div>
              </section>

              <section class="faq-item">
                <h3>{{ t('Error UNSAFE_ROOT or UNSAFE_PATH when choosing a folder') }}</h3>
                <p>
                  {{ t('UNSAFE_ROOT means a drive root (e.g. C:\\, D:\\) or network share was selected — choose a specific subfolder like D:\\Projects instead. UNSAFE_PATH means the folder or a parent uses a symlink/reparse point (such as OneDrive virtual folders) — move or select a regular local folder.') }}
                </p>
              </section>

              <section class="faq-item">
                <h3>{{ t('Custom admin password vs Auto sign-in on this PC') }}</h3>
                <p>
                  {{ t('Desktop starts with a machine-local installation key and keeps auto sign-in OFF by default. You can set a custom password in Settings -> Account & Login (leave current password blank on first Desktop setup). Setting a custom password automatically disables passwordless auto sign-in.') }}
                </p>
                <div class="faq-actions">
                  <el-button size="small" plain data-testid="faq-action-account" @click="jumpTo('/settings', { section: 'account' })">
                    <KeyRound :size="14" />{{ t('Account & Login') }}
                  </el-button>
                </div>
              </section>

              <section class="faq-item">
                <h3>{{ t('Local service port conflict (PORT_IN_USE_EXTERNAL / PORT_LEASE_CONFLICT)') }}</h3>
                <p>
                  {{ t('By design, AgentOpsFlow never terminates external host processes. Use Resolve Port Conflict in the Local Dev Workbench to launch temporarily on a free port without editing source code, or edit the permanent service port in Configure.') }}
                </p>
              </section>

              <section class="faq-item" data-testid="faq-private-git-snapshots">
                <h3>{{ t('Internal GitLab / Gitea / SSH blocked (HOST_NOT_ALLOWED) or Snapshot upload rejected (SECRET_FILE_DETECTED)') }}</h3>
                <p>
                  {{ t('Private/self-hosted Git servers must be added to Settings -> Git & Network (Allowed Internal Git Hosts, shared ssh_known_hosts, and optional internal CA PEM; loopback/metadata/platform ports remain unconditionally blocked and TLS verification is never skipped). For SSH repositories, store a dedicated git_ssh credential in Credentials Vault. When capturing Local Source Snapshots via aof-hostd, .git/, .venv/, node_modules/, .env*, and private keys are auto-excluded (.env.example/.sample/.template allowed); direct .tar.gz/.zip upload hard-rejects secret files with 422 SECRET_FILE_DETECTED so secrets stay inside encrypted env_bundle credentials.') }}
                </p>
                <div class="faq-actions">
                  <el-button size="small" plain data-testid="faq-action-git-network" @click="jumpTo('/settings', { section: 'git' })">
                    <Server :size="14" />{{ t('Settings -> Git & Network') }}
                  </el-button>
                  <el-button size="small" plain data-testid="faq-action-credentials" @click="jumpTo('/settings', { section: 'credentials' })">
                    <KeyRound :size="14" />{{ t('Credentials Vault') }}
                  </el-button>
                </div>
              </section>

              <section class="faq-item" data-testid="faq-cd-compose-customization">
                <h3>{{ t('How to customize database/middleware dependencies, versions, or use external cloud RDS in Compose CD') }}</h3>
                <p>
                  {{ t('You can tailor infrastructure dependencies and image tags both before creating a docker-compose.yml and per deployment environment without rewriting repository manifests:') }}
                </p>
                <ul class="guide-list">
                  <li><strong>{{ t('New Projects — Starter Compose Customizer') }}</strong>: {{ t('In Project Overview -> CI/CD Onboarding Readiness (Compose CD stage), expand First-Deploy Dependencies & Versions to toggle auto-detected or catalog services (PostgreSQL, MySQL, MariaDB, Redis, MongoDB, MinIO, Qdrant, RabbitMQ), switch each between Run in Compose (persistent volume + healthcheck) and External / Cloud Service (env_bundle URL only), pick an image tag or @sha256 digest, and generate a compose_guard-compliant docker-compose.yml & .env.example.') }}</li>
                  <li><strong>{{ t('Per-Environment Overrides in Deployments') }}</strong>: {{ t('In Deployments -> New / Edit Environment (REPO_COMPOSE), uncheck local infra containers (such as postgres when pointing production at cloud RDS while keeping entry_service locked), enable Compose profiles, and set Custom Image / Version Overrides (PROTECTED environments enforce @sha256 digests).') }}</li>
                </ul>
              </section>

              <section class="faq-item">
                <h3>{{ t('Docker not running or Jenkins shows UNCONFIGURED / DOWN') }}</h3>
                <p>
                  {{ t('If you only manage local projects, datasets, knowledge sources, or Agent MCP, Docker and Jenkins are optional. When you need CI/CD builds or Compose deployments, open the CI Execution Engine to check Docker Desktop and start/auto-configure Jenkins.') }}
                </p>
                <div class="faq-actions">
                  <el-button size="small" plain data-testid="faq-action-ci" @click="jumpCiEngine">
                    <Container :size="14" />{{ t(inDesktop ? 'Open CI Execution Engine' : 'Jenkins Execution Engine') }}
                  </el-button>
                </div>
              </section>
            </div>
          </template>
        </article>
      </div>
    </div>
  </el-drawer>
</template>

<style scoped>
.guide-shell {
  display: grid;
  gap: 16px;
}

.restore-banner {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 14px;
  border-radius: 10px;
  border: 1px solid color-mix(in srgb, var(--accent) 30%, var(--border));
  background: var(--active);
}

.restore-copy {
  display: grid;
  gap: 2px;
  min-width: 0;
}

.restore-copy strong { font-size: 13px; color: var(--ink); }
.restore-copy span { font-size: 12px; color: var(--muted); }

.guide-layout {
  display: grid;
  grid-template-columns: 224px minmax(0, 1fr);
  gap: 18px;
  align-items: start;
}

.chapter-nav {
  display: grid;
  gap: 6px;
  position: sticky;
  top: 0;
}

.chapter-tab {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  width: 100%;
  text-align: left;
  padding: 10px 11px;
  border-radius: 10px;
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text);
  transition: border-color .16s, background-color .16s, color .16s;
}

.chapter-tab:hover {
  border-color: var(--el-color-primary-light-5);
  background: var(--subtle);
}

.chapter-tab.active {
  border-color: color-mix(in srgb, var(--accent) 45%, var(--border));
  background: var(--active);
  color: var(--accent);
}

.chapter-num {
  display: inline-grid;
  place-items: center;
  width: 22px;
  height: 22px;
  flex: none;
  border-radius: 999px;
  background: var(--subtle);
  color: var(--muted);
  font-size: 11.5px;
  font-weight: 700;
  margin-top: 1px;
}

.chapter-tab.active .chapter-num {
  background: var(--action);
  color: #fff;
}

.chapter-text {
  display: grid;
  gap: 2px;
  min-width: 0;
}

.chapter-text strong {
  font-size: 13px;
  font-weight: 650;
  color: var(--ink);
  line-height: 1.35;
}

.chapter-tab.active .chapter-text strong { color: var(--accent); }

.chapter-text small {
  font-size: 11.5px;
  color: var(--muted);
  line-height: 1.4;
}

.chapter-body {
  display: grid;
  gap: 16px;
  min-width: 0;
  animation: appear .18s var(--ease-out);
}

.chapter-header {
  display: flex;
  align-items: center;
  gap: 12px;
  padding-bottom: 12px;
  border-bottom: 1px solid var(--border);
}

.chapter-icon {
  display: grid;
  place-items: center;
  width: 40px;
  height: 40px;
  flex: none;
  border-radius: 11px;
  background: var(--active);
  color: var(--accent);
}

.chapter-header h2 { font-size: 17px; color: var(--ink); }
.chapter-header .meta { margin-top: 2px; font-size: 12.5px; }

.callout-card {
  display: grid;
  gap: 6px;
  padding: 13px 15px;
  border-radius: 10px;
  border: 1px solid var(--border);
  background: var(--subtle);
  font-size: 13px;
  line-height: 1.6;
  color: var(--text);
}

.callout-card.accent {
  border-color: color-mix(in srgb, var(--accent) 28%, var(--border));
  background: color-mix(in srgb, var(--active) 65%, var(--surface));
}

.callout-title {
  display: flex;
  align-items: center;
  gap: 7px;
  color: var(--accent);
  font-size: 13.5px;
}

.guide-steps {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 12px;
}

.guide-steps li {
  display: flex;
  gap: 12px;
  padding: 13px 14px;
  border-radius: 10px;
  border: 1px solid var(--border);
  background: var(--surface);
}

.guide-step-num {
  display: inline-grid;
  place-items: center;
  width: 26px;
  height: 26px;
  flex: none;
  border-radius: 999px;
  background: var(--active);
  color: var(--accent);
  font-weight: 700;
  font-size: 12.5px;
}

.guide-step-body {
  display: grid;
  gap: 4px;
  min-width: 0;
}

.guide-step-body h3 { font-size: 14px; color: var(--ink); }
.guide-step-body p { font-size: 13px; color: var(--muted); line-height: 1.6; }

.info-grid, .faq-list {
  display: grid;
  gap: 12px;
}

.info-card, .faq-item {
  display: grid;
  gap: 8px;
  padding: 14px 15px;
  border-radius: 10px;
  border: 1px solid var(--border);
  background: var(--subtle);
}

.info-card h3, .faq-item h3 {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 14px;
  color: var(--ink);
}

.info-card h3 svg { color: var(--accent); }
.info-card p, .faq-item p { font-size: 13px; color: var(--text); line-height: 1.6; }

.guide-list {
  margin: 0;
  padding-left: 18px;
  display: grid;
  gap: 6px;
  font-size: 13px;
  color: var(--text);
  line-height: 1.55;
}

.verdict-pills {
  display: flex;
  flex-wrap: wrap;
  gap: 7px;
}

.v-pill {
  padding: 2px 9px;
  border-radius: 999px;
  font-family: var(--mono);
  font-size: 11.5px;
  font-weight: 650;
}

.v-pass { background: var(--success-bg); color: var(--success); }
.v-fail, .v-err { background: var(--danger-bg); color: var(--danger); }
.v-warn { background: var(--warning-bg); color: var(--warning); }
.v-skip { background: var(--surface); color: var(--muted); border: 1px solid var(--border); }

.small-note {
  font-size: 12.5px !important;
  color: var(--muted) !important;
}

.action-bar, .faq-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  padding-top: 4px;
}

@media (width <= 680px) {
  .guide-layout { grid-template-columns: minmax(0, 1fr); gap: 14px; }
  .chapter-nav {
    position: static;
    display: flex;
    overflow-x: auto;
    scrollbar-width: thin;
    gap: 8px;
    padding-bottom: 4px;
  }
  .chapter-tab {
    width: auto;
    flex: none;
    align-items: center;
    padding: 8px 11px;
  }
  .chapter-text small { display: none; }
}
</style>
