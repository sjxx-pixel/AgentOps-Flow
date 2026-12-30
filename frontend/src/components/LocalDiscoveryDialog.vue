<script setup lang="ts">
import {
  ArchiveRestore, ArrowLeft, Ban, ChevronDown, ChevronUp, ExternalLink, Folder,
  FolderOpen, FolderPlus, FolderSearch, GitMerge, Laptop, Layers, Pin, PlusCircle, RotateCcw, Split,
} from 'lucide-vue-next'
import type { Project } from '../contracts'
import { t } from '../i18n'
import Failure from './Failure.vue'
import Status from './Status.vue'
import { useLocalDiscoveryDialog } from './localWorkspace/useLocalDiscoveryDialog'

const props = defineProps<{ modelValue: boolean; existingProjects: Project[] }>()
const emit = defineEmits<{ (event: 'update:modelValue', value: boolean): void; (event: 'registered', projectId: string): void }>()

const {
  MODE_STORAGE_KEY,
  readSavedMode,
  saveMode,
  api,
  router,
  projectContext,
  initLoad,
  scanning,
  registering,
  curating,
  restoring,
  addingRoot,
  inDesktop,
  desktopStatus,
  rootsLoading,
  hosts,
  roots,
  selectedHostId,
  selectedRootId,
  dialogTab,
  scanDepth,
  batchScopePath,
  showScanAdvanced,
  filterTab,
  isLegacyResult,
  scanTruncated,
  hostEnvs,
  pathStatuses,
  browseState,
  browsePath,
  browseCard,
  browseScanScope,
  browseScanCards,
  browseScanTruncated,
  batchCards,
  batchCommandId,
  mergeTargetByCard,
  expandedAdvanced,
  onlineHosts,
  activeRoots,
  currentRoot,
  selectedHost,
  isBuiltInDesktopSelected,
  activeExistingProjects,
  excludedPaths,
  pinnedRoots,
  mergedGroups,
  recommendedCount,
  otherCount,
  visibleBatchCards,
  statusFor,
  primaryConflict,
  isConflictedPath,
  isContainerEntry,
  isCardBlocked,
  activeSelectedCards,
  selectedServiceCount,
  canRegister,
  breadcrumbs,
  toSlug,
  uniqueSlug,
  classificationTagType,
  serviceSummary,
  makeCard,
  commonPrefix,
  relativeChild,
  refreshConflicts,
  loadHosts,
  reloadRoots,
  addDesktopFolder,
  sleep,
  dispatchDiscover,
  hydrateFromLegacyCandidates,
  scanDirectory,
  scanScopedFromBrowse,
  clearBrowseScan,
  selectBrowseScanCard,
  browseFolder,
  inspectAndSelectFolder,
  openExistingProject,
  restoreArchivedProject,
  saveCuration,
  excludePath,
  restoreExcludedPath,
  pinProjectRoot,
  mergeCardInto,
  splitMergedCard,
  hasFixedScriptPort,
  buildServicePayload,
  registerProjects,
  goSettings,
  switchTab,
  toggleAdvanced,
  entryCanInspect,
} = useLocalDiscoveryDialog(props, emit)
</script>

<template>
  <el-dialog
    :model-value="modelValue"
    :title="t('Discover Local Projects')"
    width="860px"
    :close-on-click-modal="false"
    @close="emit('update:modelValue', false)"
  >
    <Failure :error="initLoad.error.value || addingRoot.error.value || scanning.error.value || registering.error.value || curating.error.value || restoring.error.value" />

    <div v-if="!onlineHosts.length && !initLoad.busy.value" class="empty-host">
      <Laptop :size="24" />
      <p>{{ t('No local hosts paired yet') }}</p>
      <el-button type="primary" plain @click="goSettings">{{ t('Go to Local Hosts Settings') }}</el-button>
    </div>

    <div v-else class="form-stack">
      <div class="host-root-bar">
        <label>{{ t('Select Host') }}
          <el-select v-model="selectedHostId" :disabled="scanning.busy.value || addingRoot.busy.value">
            <el-option v-for="h in hosts" :key="h.id" :value="h.id" :label="`${h.name} (${t(h.status)})`" :disabled="h.status !== 'ONLINE'" />
          </el-select>
        </label>
        <label>{{ t('Select Authorized Directory') }}
          <div class="root-select-row">
            <el-select v-model="selectedRootId" :disabled="!activeRoots.length || scanning.busy.value || addingRoot.busy.value">
              <el-option v-for="r in activeRoots" :key="r.id" :value="r.id" :label="r.display_label" />
            </el-select>
            <el-button
              v-if="isBuiltInDesktopSelected"
              type="primary"
              plain
              data-testid="discovery-add-folder-btn"
              :loading="addingRoot.busy.value"
              :disabled="scanning.busy.value"
              @click="addDesktopFolder"
            >
              <FolderPlus v-if="!addingRoot.busy.value" :size="15" />{{ t('Add Folder') }}
            </el-button>
          </div>
        </label>
      </div>

      <div v-if="!activeRoots.length && !initLoad.busy.value && !rootsLoading" class="empty-roots" data-testid="empty-roots-guidance">
        <FolderPlus :size="26" class="empty-roots-ico" />
        <template v-if="isBuiltInDesktopSelected">
          <strong>{{ t('No authorized directories yet') }}</strong>
          <p class="meta">{{ t('Choose a trusted local folder to let the built-in Desktop host browse or scan your projects.') }}</p>
          <div class="toolbar">
            <el-button
              type="primary"
              data-testid="empty-add-folder-btn"
              :loading="addingRoot.busy.value"
              @click="addDesktopFolder"
            >
              <FolderOpen v-if="!addingRoot.busy.value" :size="15" />{{ t('Choose Authorized Folder...') }}
            </el-button>
            <el-button plain @click="goSettings">{{ t('Go to Local Hosts Settings') }}</el-button>
          </div>
        </template>
        <template v-else>
          <strong>{{ t('No authorized directories yet') }}</strong>
          <p class="meta">{{ t('Add an authorized directory for this host in Settings -> Local Hosts before browsing or scanning projects.') }}</p>
          <el-button type="primary" plain data-testid="empty-go-settings-btn" @click="goSettings">
            {{ t('Go to Local Hosts Settings') }}
          </el-button>
        </template>
      </div>

      <template v-else-if="activeRoots.length">
      <!-- Segmented mode tabs -->
      <div class="segmented-tabs" role="tablist" :aria-label="t('Discover Local Projects')">
        <button
          type="button"
          role="tab"
          data-testid="tab-browse"
          class="seg-tab"
          :class="{ active: dialogTab === 'browse' }"
          :aria-selected="dialogTab === 'browse'"
          :disabled="!selectedRootId"
          @click="switchTab('browse')"
        >
          <FolderOpen :size="15" />
          <span>{{ t('Pick a Project Folder') }}</span>
        </button>
        <button
          type="button"
          role="tab"
          data-testid="tab-batch"
          class="seg-tab"
          :class="{ active: dialogTab === 'batch' }"
          :aria-selected="dialogTab === 'batch'"
          @click="switchTab('batch')"
        >
          <Layers :size="15" />
          <span>{{ t('Scan Directory (Batch)') }}</span>
        </button>
      </div>

      <div v-if="excludedPaths.length" class="excluded-bar">
        <span class="meta">{{ t('Excluded Directories') }}:</span>
        <span v-for="ex in excludedPaths" :key="ex" class="ex-chip">
          <code>{{ ex }}</code>
          <button type="button" class="chip-btn" :title="t('Restore')" @click="restoreExcludedPath(ex)">
            <RotateCcw :size="12" />
          </button>
        </span>
      </div>

      <!-- TAB 1: Targeted Browse & Single-Project Pick -->
      <template v-if="dialogTab === 'browse'">
        <template v-if="browseCard">
          <div class="mode-guide">
            <el-button size="small" @click="browseCard = null">
              <ArrowLeft :size="13" />{{ t(browseScanScope !== null ? 'Back to Scan Results' : 'Back to Folders') }}
            </el-button>
            <span class="meta">{{ t('Selected Project Preview') }}</span>
          </div>

          <article class="proj-card" :class="{ checked: browseCard.selected && !isCardBlocked(browseCard) }" data-testid="browse-selected-card">
            <div class="proj-head">
              <div class="proj-title">
                <el-checkbox v-model="browseCard.selected" :disabled="isCardBlocked(browseCard)" />
                <el-input v-model="browseCard.name" size="small" class="name-inline" :disabled="isCardBlocked(browseCard)" :placeholder="t('Name')" />
                <code class="path-chip">{{ browseCard.project.relative_path }}</code>
                <el-tag size="small" :type="classificationTagType(browseCard.project.classification)">
                  {{ t(browseCard.project.classification) }}
                </el-tag>
                <el-tag v-if="browseCard.project.has_git" size="small" type="info">Git</el-tag>
                <el-tag v-for="fw in browseCard.project.frameworks.slice(0, 4)" :key="fw" size="small">{{ fw }}</el-tag>
              </div>
              <el-button size="small" text @click="toggleAdvanced(browseCard.key)">
                <component :is="expandedAdvanced[browseCard.key] ? ChevronUp : ChevronDown" :size="14" />
                {{ t(expandedAdvanced[browseCard.key] ? 'Hide Advanced' : 'Advanced Options') }}
              </el-button>
            </div>

            <!-- Ownership / Conflict Alert -->
            <div v-if="statusFor(browseCard.project.relative_path)?.status === 'BOUND_ACTIVE'" class="conflict-inline">
              <el-alert type="info" :closable="false" show-icon :title="`${t('Bound (Active)')}: ${primaryConflict(browseCard.project.relative_path)?.project_name}`" />
              <el-button size="small" type="primary" plain @click="openExistingProject(primaryConflict(browseCard.project.relative_path)!.project_id)">
                <ExternalLink :size="13" />{{ t('Open Project') }}
              </el-button>
            </div>
            <div v-else-if="statusFor(browseCard.project.relative_path)?.status === 'BOUND_ARCHIVED'" class="conflict-inline">
              <el-alert type="warning" :closable="false" show-icon :title="`${t('Bound (Archived)')}: ${primaryConflict(browseCard.project.relative_path)?.project_name}`" />
              <el-button size="small" type="primary" :loading="restoring.busy.value" @click="restoreArchivedProject(primaryConflict(browseCard.project.relative_path)!.project_id)">
                <ArchiveRestore v-if="!restoring.busy.value" :size="13" />{{ t('Restore Project') }}
              </el-button>
            </div>
            <div v-else-if="isConflictedPath(browseCard.project.relative_path)" class="conflict-inline">
              <el-alert
                type="warning"
                :closable="false"
                show-icon
                :title="`${t(statusFor(browseCard.project.relative_path)!.status === 'CONTAINS_BOUND_CHILD' ? 'Contains Bound Projects' : 'Inside Bound Project')}: ${statusFor(browseCard.project.relative_path)!.conflicts.map(c => c.project_name).join(', ')}`"
              />
            </div>

            <!-- Container guidance -->
            <div v-if="isContainerEntry(browseCard.project)" class="guidance-box" data-testid="container-guidance">
              <el-alert type="warning" :closable="false" show-icon :title="t('This folder contains multiple independent projects. Open it to pick a specific project or run a batch scan inside it.')" />
              <div class="toolbar">
                <el-button size="small" type="primary" @click="browseFolder(browseCard.project.relative_path)">
                  <FolderOpen :size="13" />{{ t('Open') }}
                </el-button>
                <el-button size="small" @click="scanScopedFromBrowse(browseCard.project.relative_path)">
                  <FolderSearch :size="13" />{{ t('Scan This Folder') }}
                </el-button>
                <el-button
                  v-if="!isConflictedPath(browseCard.project.relative_path)"
                  size="small"
                  type="warning"
                  plain
                  data-testid="container-inspect-anyway-btn"
                  :loading="curating.busy.value || scanning.busy.value"
                  @click="pinProjectRoot(browseCard)"
                >
                  <Pin v-if="!curating.busy.value && !scanning.busy.value" :size="13" />{{ t('Use This Folder / Inspect Anyway') }}
                </el-button>
              </div>
            </div>

            <el-alert
              v-else-if="browseCard.project.directory_role === 'INTERNAL_SERVICE'"
              type="info"
              :closable="false"
              show-icon
              :title="t('This folder looks like an internal service directory inside a parent project.')"
            />

            <div v-if="browseCard.project.external_dependencies.length" class="deps-line meta">
              {{ t('External Dependencies (Manual)') }}:
              <el-tag v-for="dep in browseCard.project.external_dependencies" :key="dep.name" size="small" type="warning">
                {{ dep.name }}
              </el-tag>
            </div>

            <div v-if="browseCard.services.length" class="svc-list">
              <div v-for="s in browseCard.services" :key="s.key" class="svc-row">
                <el-checkbox v-model="s.selected" :disabled="isCardBlocked(browseCard)" />
                <el-tag size="small" :type="s.service.service_kind === 'FRONTEND' ? 'success' : 'primary'">
                  {{ t(s.service.service_kind) }}
                </el-tag>
                <strong class="svc-name">{{ s.service.name }}</strong>
                <code class="cmd-code">{{ serviceSummary(s.service) }}</code>
                <span class="port-chip">:{{ s.service.launch_profile_json?.port }}</span>
                <el-tag v-if="s.service.launch_profile_json?.python_env" size="small" type="info">
                  {{ s.service.launch_profile_json.python_env.kind }}
                </el-tag>
                <el-tag v-else-if="s.service.env_confidence === 'NEEDS_SELECTION'" size="small" type="warning">
                  {{ t('Python env selection recommended') }}
                </el-tag>
              </div>
            </div>
            <div v-else-if="!isContainerEntry(browseCard.project)" class="zero-svc-box" data-testid="zero-services-guidance">
              <el-alert
                type="info"
                :closable="false"
                show-icon
                :title="t('No runnable services were detected here. You can go back to drill into child folders, rescan, or confirm below to register this folder as a project without services.')"
              />
              <div class="toolbar">
                <el-button v-if="browseCard.project.has_children" size="small" type="primary" plain @click="browseFolder(browseCard.project.relative_path)">
                  <FolderOpen :size="13" />{{ t('Open') }}
                </el-button>
                <el-button size="small" @click="scanScopedFromBrowse(browseCard.project.relative_path)">
                  <FolderSearch :size="13" />{{ t('Scan This Folder') }}
                </el-button>
              </div>
              <el-checkbox
                v-if="!isCardBlocked(browseCard)"
                v-model="browseCard.confirmZeroServices"
                data-testid="confirm-zero-services"
                @change="(v: unknown) => { if (browseCard && v) browseCard.selected = true }"
              >
                {{ t('I confirm registering this folder as a project without detected runnable services.') }}
              </el-checkbox>
            </div>

            <div v-if="expandedAdvanced[browseCard.key]" class="adv-box">
              <div class="toolbar">
                <el-button size="small" :type="browseCard.mode === 'new' ? 'primary' : 'default'" @click="browseCard.mode = 'new'">
                  {{ t('Create New Local Project') }}
                </el-button>
                <el-button size="small" :type="browseCard.mode === 'existing' ? 'primary' : 'default'" :disabled="!activeExistingProjects.length" @click="browseCard.mode = 'existing'">
                  {{ t('Attach to Existing Project') }}
                </el-button>
                <el-button
                  v-if="browseCard.project.classification !== 'APP_PROJECT' && !isConflictedPath(browseCard.project.relative_path)"
                  size="small"
                  plain
                  @click="pinProjectRoot(browseCard)"
                >
                  <Pin :size="13" />{{ t('Pin as Project') }}
                </el-button>
              </div>
              <div v-if="browseCard.mode === 'new'" class="two-col">
                <label>{{ t('Slug') }}
                  <el-input v-model="browseCard.slug" size="small" :placeholder="t('Slug')" />
                </label>
              </div>
              <el-select v-else v-model="browseCard.project_id" size="small" :placeholder="t('Select a Project')">
                <el-option v-for="p in activeExistingProjects" :key="p.id" :value="p.id" :label="`${p.name} (${p.slug})`" />
              </el-select>
            </div>
          </article>
        </template>

        <template v-else-if="browseScanScope !== null">
          <div class="browse-head" data-testid="browse-scoped-scan-bar">
            <div class="crumb-row">
              <el-button size="small" @click="clearBrowseScan">
                <ArrowLeft :size="13" />{{ t('Back to Folders') }}
              </el-button>
              <span class="meta scope-label">
                {{ t('Scanning scoped directory') }}:
                <code>{{ browseScanScope === '.' ? t('Root Directory') : browseScanScope }}</code>
              </span>
            </div>
            <div class="toolbar">
              <el-button
                v-if="browseScanScope !== '.'"
                size="small"
                @click="browseFolder(browseScanScope)"
              >
                <FolderOpen :size="13" />{{ t('Browse Inside') }}
              </el-button>
              <el-button
                size="small"
                type="primary"
                plain
                :loading="scanning.busy.value"
                @click="scanScopedFromBrowse(browseScanScope)"
              >
                <FolderSearch v-if="!scanning.busy.value" :size="13" />{{ t('Scan This Folder') }}
              </el-button>
            </div>
          </div>

          <el-alert
            v-if="browseScanTruncated"
            type="warning"
            :closable="false"
            show-icon
            :title="t('Scan reached depth or entry limit; some nested directories may not be shown.')"
          />

          <div v-loading="scanning.busy.value" class="browse-list" data-testid="browse-scoped-results">
            <div v-if="!scanning.busy.value && !browseScanCards.length" class="empty-inline">
              <p class="meta">{{ t('No importable projects were found in this directory.') }}</p>
            </div>
            <div v-for="card in browseScanCards" :key="card.key" class="browse-row">
              <div class="browse-main">
                <div class="browse-title-line">
                  <Folder :size="15" class="folder-ico" />
                  <strong class="browse-name" :title="card.name">{{ card.name }}</strong>
                  <code class="path-chip">{{ card.project.relative_path }}</code>
                  <el-tag v-if="card.project.has_git" size="small" type="info">Git</el-tag>
                  <el-tag v-for="fw in card.project.frameworks.slice(0, 3)" :key="fw" size="small">{{ fw }}</el-tag>
                </div>
                <div class="browse-meta-line">
                  <el-tag size="small" :type="classificationTagType(card.project.classification)">
                    {{ t(card.project.classification) }}
                  </el-tag>
                  <el-tag
                    v-if="statusFor(card.project.relative_path)?.status === 'BOUND_ACTIVE'"
                    size="small"
                    type="success"
                  >
                    {{ t('Bound (Active)') }} · {{ primaryConflict(card.project.relative_path)?.project_name }}
                  </el-tag>
                  <el-tag
                    v-else-if="statusFor(card.project.relative_path)?.status === 'BOUND_ARCHIVED'"
                    size="small"
                    type="warning"
                  >
                    {{ t('Bound (Archived)') }} · {{ primaryConflict(card.project.relative_path)?.project_name }}
                  </el-tag>
                  <el-tag
                    v-else-if="statusFor(card.project.relative_path)?.status === 'INSIDE_BOUND_PARENT'"
                    size="small"
                    type="info"
                  >
                    {{ t('Inside Bound Project') }} · {{ primaryConflict(card.project.relative_path)?.project_name }}
                  </el-tag>
                  <el-tag
                    v-else-if="statusFor(card.project.relative_path)?.status === 'CONTAINS_BOUND_CHILD'"
                    size="small"
                    type="warning"
                  >
                    {{ t('Contains Bound Projects') }} ({{ statusFor(card.project.relative_path)!.conflicts.length }})
                  </el-tag>
                </div>
              </div>
              <div class="browse-actions">
                <el-button
                  v-if="card.project.has_children"
                  size="small"
                  class="act-open"
                  @click="browseFolder(card.project.relative_path)"
                >
                  {{ t('Open') }}
                </el-button>
                <span v-else class="act-spacer" aria-hidden="true" />
                <el-button
                  v-if="statusFor(card.project.relative_path)?.status === 'BOUND_ACTIVE'"
                  size="small"
                  type="primary"
                  plain
                  class="act-primary"
                  @click="openExistingProject(primaryConflict(card.project.relative_path)!.project_id)"
                >
                  <ExternalLink :size="13" />{{ t('Open Project') }}
                </el-button>
                <el-button
                  v-else-if="statusFor(card.project.relative_path)?.status === 'BOUND_ARCHIVED'"
                  size="small"
                  type="warning"
                  plain
                  class="act-primary"
                  :loading="restoring.busy.value"
                  @click="restoreArchivedProject(primaryConflict(card.project.relative_path)!.project_id)"
                >
                  <ArchiveRestore v-if="!restoring.busy.value" :size="13" />{{ t('Restore Project') }}
                </el-button>
                <el-button
                  v-else-if="statusFor(card.project.relative_path)?.status === 'INSIDE_BOUND_PARENT'"
                  size="small"
                  plain
                  class="act-primary"
                  @click="openExistingProject(primaryConflict(card.project.relative_path)!.project_id)"
                >
                  <ExternalLink :size="13" />{{ t('Open Project') }}
                </el-button>
                <div v-else-if="isContainerEntry(card.project)" class="act-primary-group">
                  <el-button
                    size="small"
                    class="act-primary"
                    @click="scanScopedFromBrowse(card.project.relative_path)"
                  >
                    <FolderSearch :size="13" />{{ t('Scan This Folder') }}
                  </el-button>
                  <el-button
                    v-if="!isConflictedPath(card.project.relative_path)"
                    size="small"
                    type="primary"
                    plain
                    data-testid="scoped-inspect-anyway-btn"
                    @click="inspectAndSelectFolder(card.project.relative_path, { pinAsProject: true })"
                  >
                    {{ t('Inspect Anyway') }}
                  </el-button>
                </div>
                <el-button
                  v-else
                  size="small"
                  type="primary"
                  plain
                  class="act-primary"
                  @click="selectBrowseScanCard(card)"
                >
                  {{ t('Select & Preview') }}
                </el-button>
                <el-button
                  size="small"
                  text
                  type="danger"
                  class="act-icon"
                  :title="t('Exclude directory (skips scanning only; never deletes local files and can be restored anytime)')"
                  :aria-label="t('Exclude')"
                  @click="excludePath(card.project.relative_path)"
                >
                  <Ban :size="14" />
                </el-button>
              </div>
            </div>
          </div>
        </template>

        <template v-else>
          <p class="meta mode-desc">{{ t('Browse inside your authorized directory and pick one project folder to import cleanly.') }}</p>
          <div class="browse-head">
            <div class="crumb-row">
              <el-button size="small" text @click="browseFolder('.')">{{ t('Root Directory') }}</el-button>
              <template v-for="c in breadcrumbs" :key="c.path">
                <span>/</span>
                <el-button size="small" text @click="browseFolder(c.path)">{{ c.label }}</el-button>
              </template>
            </div>
            <div class="toolbar">
              <el-button
                v-if="browsePath !== '.'"
                size="small"
                @click="browseFolder(breadcrumbs.length > 1 ? breadcrumbs[breadcrumbs.length - 2].path : '.')"
              >
                <ArrowLeft :size="13" />{{ t('Up') }}
              </el-button>
              <template v-if="browseState && isContainerEntry(browseState)">
                <el-button
                  size="small"
                  type="primary"
                  plain
                  :loading="scanning.busy.value"
                  @click="scanScopedFromBrowse(browsePath)"
                >
                  <FolderSearch v-if="!scanning.busy.value" :size="13" />{{ t('Scan This Folder') }}
                </el-button>
                <el-button
                  v-if="!isConflictedPath(browsePath)"
                  size="small"
                  type="primary"
                  data-testid="browse-current-inspect-anyway-btn"
                  :loading="scanning.busy.value || curating.busy.value"
                  @click="inspectAndSelectFolder(browsePath, { pinAsProject: true })"
                >
                  {{ t('Use This Folder / Inspect Anyway') }}
                </el-button>
              </template>
              <el-button
                v-else-if="browseState && !isConflictedPath(browsePath)"
                size="small"
                type="primary"
                :loading="scanning.busy.value"
                @click="inspectAndSelectFolder(browsePath)"
              >
                {{ t('Use This Folder') }}
              </el-button>
            </div>
          </div>

          <div v-loading="scanning.busy.value" class="browse-list" data-testid="browse-folder-list">
            <div v-for="entry in browseState?.entries ?? []" :key="entry.relative_path" class="browse-row">
              <div class="browse-main">
                <div class="browse-title-line">
                  <Folder :size="15" class="folder-ico" />
                  <strong class="browse-name" :title="entry.name">{{ entry.name }}</strong>
                  <el-tag v-if="entry.has_git" size="small" type="info">Git</el-tag>
                  <el-tag v-if="entry.has_pyproject" size="small">Python</el-tag>
                  <el-tag v-if="entry.has_package_json" size="small" type="success">Node</el-tag>
                  <el-tag v-if="entry.has_compose" size="small" type="warning">Compose</el-tag>
                  <el-tag v-if="entry.has_venv" size="small" type="info">.venv</el-tag>
                </div>
                <div class="browse-meta-line">
                  <el-tag v-if="entry.classification" size="small" :type="classificationTagType(entry.classification)">
                    {{ t(entry.classification) }}
                  </el-tag>
                  <el-tag v-if="entry.is_excluded" size="small" type="danger">{{ t('Exclude') }}</el-tag>
                  <el-tag
                    v-if="statusFor(entry.relative_path)?.status === 'BOUND_ACTIVE'"
                    size="small"
                    type="success"
                  >
                    {{ t('Bound (Active)') }} · {{ primaryConflict(entry.relative_path)?.project_name }}
                  </el-tag>
                  <el-tag
                    v-else-if="statusFor(entry.relative_path)?.status === 'BOUND_ARCHIVED'"
                    size="small"
                    type="warning"
                  >
                    {{ t('Bound (Archived)') }} · {{ primaryConflict(entry.relative_path)?.project_name }}
                  </el-tag>
                  <el-tag
                    v-else-if="statusFor(entry.relative_path)?.status === 'CONTAINS_BOUND_CHILD'"
                    size="small"
                    type="warning"
                  >
                    {{ t('Contains Bound Projects') }} ({{ statusFor(entry.relative_path)!.conflicts.length }})
                  </el-tag>
                  <el-tag
                    v-else-if="statusFor(entry.relative_path)?.status === 'INSIDE_BOUND_PARENT'"
                    size="small"
                    type="info"
                  >
                    {{ t('Inside Bound Project') }} · {{ primaryConflict(entry.relative_path)?.project_name }}
                  </el-tag>
                </div>
              </div>
              <div class="browse-actions">
                <el-button
                  v-if="entry.has_children"
                  size="small"
                  class="act-open"
                  @click="browseFolder(entry.relative_path)"
                >
                  {{ t('Open') }}
                </el-button>
                <span v-else class="act-spacer" aria-hidden="true" />
                <div v-if="isContainerEntry(entry)" class="act-primary-group">
                  <el-button
                    size="small"
                    type="primary"
                    plain
                    class="act-primary"
                    @click="scanScopedFromBrowse(entry.relative_path)"
                  >
                    <FolderSearch :size="13" />{{ t('Scan This Folder') }}
                  </el-button>
                  <el-button
                    v-if="!isConflictedPath(entry.relative_path)"
                    size="small"
                    plain
                    data-testid="entry-inspect-anyway-btn"
                    @click="inspectAndSelectFolder(entry.relative_path, { pinAsProject: true })"
                  >
                    {{ t('Inspect Anyway') }}
                  </el-button>
                </div>
                <el-button
                  v-else-if="statusFor(entry.relative_path)?.status === 'BOUND_ACTIVE'"
                  size="small"
                  type="primary"
                  plain
                  class="act-primary"
                  @click="openExistingProject(primaryConflict(entry.relative_path)!.project_id)"
                >
                  <ExternalLink :size="13" />{{ t('Open Project') }}
                </el-button>
                <el-button
                  v-else-if="statusFor(entry.relative_path)?.status === 'BOUND_ARCHIVED'"
                  size="small"
                  type="warning"
                  plain
                  class="act-primary"
                  :loading="restoring.busy.value"
                  @click="restoreArchivedProject(primaryConflict(entry.relative_path)!.project_id)"
                >
                  <ArchiveRestore v-if="!restoring.busy.value" :size="13" />{{ t('Restore Project') }}
                </el-button>
                <el-button
                  v-else-if="statusFor(entry.relative_path)?.status === 'INSIDE_BOUND_PARENT'"
                  size="small"
                  plain
                  class="act-primary"
                  @click="openExistingProject(primaryConflict(entry.relative_path)!.project_id)"
                >
                  <ExternalLink :size="13" />{{ t('Open Project') }}
                </el-button>
                <el-button
                  v-else-if="entryCanInspect(entry)"
                  size="small"
                  type="primary"
                  plain
                  class="act-primary"
                  @click="inspectAndSelectFolder(entry.relative_path)"
                >
                  {{ t('Use This Folder') }}
                </el-button>
                <span v-else class="act-spacer" aria-hidden="true" />
                <el-button
                  v-if="!entry.is_excluded"
                  size="small"
                  text
                  type="danger"
                  class="act-icon"
                  :title="t('Exclude directory (skips scanning only; never deletes local files and can be restored anytime)')"
                  :aria-label="t('Exclude')"
                  @click="excludePath(entry.relative_path)"
                >
                  <Ban :size="14" />
                </el-button>
                <el-button
                  v-else
                  size="small"
                  text
                  type="primary"
                  class="act-icon"
                  :title="t('Restore this excluded directory so it appears in future scans')"
                  :aria-label="t('Restore')"
                  @click="restoreExcludedPath(entry.relative_path)"
                >
                  <RotateCcw :size="14" />
                </el-button>
              </div>
            </div>
          </div>
        </template>
      </template>

      <!-- TAB 2: Batch Directory Scan -->
      <template v-else>
        <div class="batch-action-bar">
          <div>
            <p class="meta mode-desc">{{ t('Scan the authorized directory to discover multiple projects at once and choose which ones to import.') }}</p>
            <div v-if="batchScopePath !== '.'" class="scope-chip-row">
              <span class="meta">{{ t('Scanning scoped directory') }}: <code>{{ batchScopePath }}</code></span>
              <el-button size="small" link type="primary" @click="scanDirectory('.')">{{ t('Reset scope to root') }}</el-button>
            </div>
          </div>
          <div class="toolbar">
            <el-button size="small" text @click="showScanAdvanced = !showScanAdvanced">
              <component :is="showScanAdvanced ? ChevronUp : ChevronDown" :size="14" />
              {{ t('Advanced Options') }}
            </el-button>
            <el-button
              type="primary"
              size="small"
              data-testid="start-batch-scan"
              :loading="scanning.busy.value"
              :disabled="!selectedRootId"
              @click="scanDirectory()"
            >
              <FolderSearch v-if="!scanning.busy.value" :size="15" />{{ t('Start Scan') }}
            </el-button>
          </div>
        </div>

        <div v-if="showScanAdvanced" class="scan-adv-row">
          <label class="depth-inline">{{ t('Scan Depth') }}
            <el-select v-model="scanDepth" size="small" :disabled="scanning.busy.value" style="width: 96px">
              <el-option v-for="d in [3, 4, 5, 6]" :key="d" :value="d" :label="String(d)" />
            </el-select>
          </label>
        </div>

        <template v-if="batchCards.length || scanTruncated">
          <div class="section-head">
            <div class="filter-pills">
              <button
                type="button"
                class="pill-btn"
                :class="{ active: filterTab === 'recommended' }"
                @click="filterTab = 'recommended'"
              >
                {{ t('Recommended Projects') }} ({{ recommendedCount }})
              </button>
              <button
                type="button"
                class="pill-btn"
                :class="{ active: filterTab === 'other' }"
                @click="filterTab = 'other'"
              >
                {{ t('Reference & Nested') }} ({{ otherCount }})
              </button>
              <button
                type="button"
                class="pill-btn"
                :class="{ active: filterTab === 'all' }"
                @click="filterTab = 'all'"
              >
                {{ t('All Discovered') }} ({{ batchCards.length }})
              </button>
            </div>
            <Status v-if="scanTruncated" value="WARNING" />
          </div>

          <div class="project-cards" data-testid="discovered-project-list">
            <article v-for="card in visibleBatchCards" :key="card.key" class="proj-card" :class="{ checked: card.selected && !isCardBlocked(card) }">
              <div class="proj-head">
                <div class="proj-title">
                  <el-checkbox v-model="card.selected" :disabled="isCardBlocked(card)" />
                  <el-input
                    v-if="card.selected && card.mode === 'new' && !isCardBlocked(card)"
                    v-model="card.name"
                    size="small"
                    class="name-inline"
                    :placeholder="t('Name')"
                  />
                  <strong v-else>{{ card.name }}</strong>
                  <code class="path-chip">{{ card.project.relative_path }}</code>
                  <el-tag size="small" :type="classificationTagType(card.project.classification)">
                    {{ t(card.project.classification) }}
                  </el-tag>
                  <el-tag v-if="card.project.has_git" size="small" type="info">Git</el-tag>
                  <el-tag v-for="fw in card.project.frameworks.slice(0, 3)" :key="fw" size="small">{{ fw }}</el-tag>
                  <el-tag v-if="statusFor(card.project.relative_path)?.status === 'BOUND_ACTIVE'" size="small" type="success">
                    {{ t('Bound (Active)') }}
                  </el-tag>
                  <el-tag v-else-if="statusFor(card.project.relative_path)?.status === 'BOUND_ARCHIVED'" size="small" type="warning">
                    {{ t('Bound (Archived)') }}
                  </el-tag>
                  <el-tag v-else-if="statusFor(card.project.relative_path)?.status === 'CONTAINS_BOUND_CHILD'" size="small" type="warning">
                    {{ t('Contains Bound Projects') }}
                  </el-tag>
                  <el-tag v-else-if="statusFor(card.project.relative_path)?.status === 'INSIDE_BOUND_PARENT'" size="small" type="info">
                    {{ t('Inside Bound Project') }}
                  </el-tag>
                </div>
                <div class="toolbar">
                  <el-button
                    v-if="statusFor(card.project.relative_path)?.status === 'BOUND_ACTIVE'"
                    size="small"
                    type="primary"
                    plain
                    @click="openExistingProject(primaryConflict(card.project.relative_path)!.project_id)"
                  >
                    <ExternalLink :size="13" />{{ t('Open Project') }}
                  </el-button>
                  <el-button
                    v-else-if="statusFor(card.project.relative_path)?.status === 'BOUND_ARCHIVED'"
                    size="small"
                    type="warning"
                    plain
                    :loading="restoring.busy.value"
                    @click="restoreArchivedProject(primaryConflict(card.project.relative_path)!.project_id)"
                  >
                    <ArchiveRestore v-if="!restoring.busy.value" :size="13" />{{ t('Restore Project') }}
                  </el-button>
                  <el-button size="small" text @click="toggleAdvanced(card.key)">
                    <component :is="expandedAdvanced[card.key] ? ChevronUp : ChevronDown" :size="14" />
                    {{ t(expandedAdvanced[card.key] ? 'Hide Advanced' : 'Advanced Options') }}
                  </el-button>
                </div>
              </div>

              <div v-if="card.project.external_dependencies.length" class="deps-line meta">
                {{ t('External Dependencies (Manual)') }}:
                <el-tag v-for="dep in card.project.external_dependencies" :key="dep.name" size="small" type="warning">
                  {{ dep.name }}
                </el-tag>
              </div>

              <div v-if="card.services.length" class="svc-list">
                <div v-for="s in card.services" :key="s.key" class="svc-row">
                  <el-checkbox v-model="s.selected" :disabled="isCardBlocked(card)" />
                  <el-tag size="small" :type="s.service.service_kind === 'FRONTEND' ? 'success' : 'primary'">
                    {{ t(s.service.service_kind) }}
                  </el-tag>
                  <strong class="svc-name">{{ s.service.name }}</strong>
                  <code class="cmd-code">{{ serviceSummary(s.service) }}</code>
                  <span class="port-chip">:{{ s.service.launch_profile_json?.port }}</span>
                  <el-tag v-if="s.service.launch_profile_json?.python_env" size="small" type="info">
                    {{ s.service.launch_profile_json.python_env.kind }}
                  </el-tag>
                  <el-tag v-else-if="s.service.env_confidence === 'NEEDS_SELECTION'" size="small" type="warning">
                    {{ t('Python env selection recommended') }}
                  </el-tag>
                </div>
              </div>
              <div v-else class="zero-svc-inline">
                <p class="meta">{{ t('No runnable services discovered in this directory.') }}</p>
                <el-checkbox
                  v-if="card.selected && !isCardBlocked(card)"
                  v-model="card.confirmZeroServices"
                >
                  {{ t('I confirm registering this folder as a project without detected runnable services.') }}
                </el-checkbox>
              </div>

              <!-- Collapsible Advanced Options -->
              <div v-if="expandedAdvanced[card.key]" class="adv-box" data-testid="card-advanced-options">
                <div class="toolbar">
                  <el-button size="small" :type="card.mode === 'new' ? 'primary' : 'default'" @click="card.mode = 'new'">
                    {{ t('Create New Local Project') }}
                  </el-button>
                  <el-button size="small" :type="card.mode === 'existing' ? 'primary' : 'default'" :disabled="!activeExistingProjects.length" @click="card.mode = 'existing'">
                    {{ t('Attach to Existing Project') }}
                  </el-button>
                  <el-button
                    v-if="card.project.classification !== 'APP_PROJECT'"
                    size="small"
                    plain
                    @click="pinProjectRoot(card)"
                  >
                    <Pin :size="13" />{{ t('Pin as Project') }}
                  </el-button>
                  <el-button
                    v-if="card.project.relative_path !== '.'"
                    size="small"
                    type="danger"
                    plain
                    @click="excludePath(card.project.relative_path)"
                  >
                    <Ban :size="13" />{{ t('Exclude') }}
                  </el-button>
                </div>

                <div v-if="card.mode === 'new'" class="two-col">
                  <label>{{ t('Slug') }}
                    <el-input v-model="card.slug" size="small" :placeholder="t('Slug')" />
                  </label>
                </div>
                <el-select v-else v-model="card.project_id" size="small" :placeholder="t('Select a Project')">
                  <el-option v-for="p in activeExistingProjects" :key="p.id" :value="p.id" :label="`${p.name} (${p.slug})`" />
                </el-select>

                <div v-if="batchCards.length > 1 || card.mergedSources?.length" class="merge-row">
                  <template v-if="batchCards.length > 1">
                    <el-select v-model="mergeTargetByCard[card.key]" size="small" clearable :placeholder="t('Merge Into')" style="width: 240px">
                      <el-option
                        v-for="other in batchCards.filter(o => o.key !== card.key)"
                        :key="other.key"
                        :value="other.key"
                        :label="other.project.relative_path"
                      />
                    </el-select>
                    <el-button v-if="mergeTargetByCard[card.key]" size="small" @click="mergeCardInto(card.key)">
                      <GitMerge :size="13" />{{ t('Merge Into') }}
                    </el-button>
                  </template>
                  <el-button v-if="card.mergedSources?.length" size="small" @click="splitMergedCard(card.key)">
                    <Split :size="13" />{{ t('Split Merged') }}
                  </el-button>
                </div>
              </div>
            </article>
          </div>
        </template>
      </template>
      </template>
    </div>

    <template #footer>
      <div class="dialog-footer">
        <div class="selection-summary meta" data-testid="discovery-selection-summary">
          <template v-if="activeSelectedCards.length">
            {{ t('Selected summary') }}:
            <strong>{{ activeSelectedCards.length }}</strong> {{ t('projects') }} ·
            <strong>{{ selectedServiceCount }}</strong> {{ t('services') }}
          </template>
        </div>
        <div class="toolbar">
          <el-button :disabled="registering.busy.value" @click="emit('update:modelValue', false)">{{ t('Cancel') }}</el-button>
          <el-button
            v-if="activeSelectedCards.length"
            type="primary"
            :loading="registering.busy.value"
            :disabled="!canRegister"
            @click="registerProjects"
          >
            <PlusCircle v-if="!registering.busy.value" :size="15" />
            {{ activeSelectedCards.length > 1 ? `${t('Register Selected Projects')} (${activeSelectedCards.length})` : t('Register Project & Services') }}
          </el-button>
        </div>
      </div>
    </template>
  </el-dialog>
</template>

<style scoped>
.empty-host { display: grid; place-items: center; gap: 10px; padding: 24px 12px; color: var(--muted); text-align: center; }
.host-root-bar { display: grid; grid-template-columns: 1fr 1.2fr; gap: 12px; align-items: end; }
.root-select-row { display: flex; align-items: center; gap: 8px; }
.root-select-row :deep(.el-select) { flex: 1; min-width: 0; }
.empty-roots {
  display: grid;
  place-items: center;
  gap: 10px;
  padding: 28px 18px;
  border-radius: 10px;
  border: 1px dashed var(--border);
  background: var(--subtle);
  text-align: center;
}
.empty-roots-ico { color: var(--accent); }
.empty-roots p { margin: 0; max-width: 480px; }
.segmented-tabs {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 4px;
  padding: 4px;
  border-radius: 10px;
  background: var(--subtle);
  border: 1px solid var(--border);
}
.seg-tab {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 7px;
  padding: 7px 12px;
  border: 1px solid transparent;
  border-radius: 7px;
  background: transparent;
  color: var(--muted);
  font-size: 13px;
  font-weight: 600;
  transition: background-color .15s, color .15s, border-color .15s, box-shadow .15s;
}
.seg-tab:hover:not(:disabled) { color: var(--ink); }
.seg-tab.active {
  background: var(--surface);
  color: var(--accent);
  border-color: var(--border);
  box-shadow: 0 1px 3px rgb(15 23 42 / 6%);
}
.mode-desc { font-size: 13px; line-height: 1.5; }
.mode-guide { display: flex; align-items: center; gap: 10px; }
.batch-action-bar { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; }
.scope-chip-row { display: flex; align-items: center; gap: 8px; margin-top: 4px; }
.scan-adv-row { display: flex; align-items: center; gap: 12px; padding: 8px 10px; border-radius: 8px; background: var(--subtle); }
.depth-inline { display: inline-flex !important; align-items: center; gap: 8px; }
.filter-pills { display: flex; gap: 6px; flex-wrap: wrap; }
.pill-btn {
  padding: 5px 10px;
  border-radius: 7px;
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text);
  font-size: 12.5px;
  font-weight: 500;
  transition: background-color .15s, border-color .15s, color .15s;
}
.pill-btn:hover { border-color: var(--el-color-primary-light-5); color: var(--accent); }
.pill-btn.active {
  background: var(--active);
  border-color: var(--accent);
  color: var(--accent);
  font-weight: 600;
}
.excluded-bar { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; padding: 8px 10px; border-radius: 8px; background: var(--subtle); }
.ex-chip { display: inline-flex; align-items: center; gap: 4px; padding: 2px 6px; border-radius: 6px; border: 1px solid var(--border); background: var(--surface); font-size: 12px; }
.chip-btn { border: none; background: transparent; cursor: pointer; color: var(--muted); padding: 0; display: inline-flex; }
.project-cards { display: grid; gap: 10px; max-height: 360px; overflow-y: auto; scrollbar-width: thin; padding-right: 4px; }
.proj-card { display: grid; gap: 8px; padding: 12px; border: 1px solid var(--border); border-radius: 10px; background: var(--surface); transition: border-color .16s var(--ease); }
.proj-card.checked { border-color: var(--accent); }
.proj-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; }
.proj-title { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; min-width: 0; flex: 1; }
.name-inline { width: 170px; }
.path-chip { font-size: 12px; padding: 1px 6px; border-radius: 5px; background: var(--subtle); color: var(--muted); }
.deps-line { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; font-size: 12.5px; }
.conflict-inline, .guidance-box, .zero-svc-box, .zero-svc-inline { display: grid; gap: 8px; }
.svc-list { display: grid; gap: 5px; }
.svc-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  padding: 5px 8px;
  border-radius: 7px;
  background: var(--subtle);
  font-size: 13px;
}
.svc-name { font-weight: 600; color: var(--ink); }
.cmd-code { font-size: 12px; color: var(--text); max-width: 310px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.port-chip { font-family: var(--mono); font-size: 12px; color: var(--muted); }
.adv-box { display: grid; gap: 10px; padding: 10px; border-top: 1px dashed var(--border); background: var(--subtle); border-radius: 8px; }
.merge-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.two-col { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
.browse-head { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; padding: 8px 10px; background: var(--subtle); border-radius: 8px; }
.crumb-row { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.scope-label { font-size: 12.5px; }
.browse-list { display: grid; gap: 8px; max-height: 340px; overflow-y: auto; scrollbar-width: thin; min-height: 80px; padding-right: 4px; }
.empty-inline { display: grid; place-items: center; padding: 24px 12px; text-align: center; }
.browse-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: center;
  gap: 12px;
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: 9px;
  background: var(--surface);
  transition: border-color .15s, background-color .15s;
}
.browse-row:hover { border-color: var(--el-color-primary-light-5); background: var(--canvas); }
.browse-main { display: grid; gap: 5px; min-width: 0; }
.browse-title-line { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; min-width: 0; }
.folder-ico { flex: 0 0 auto; color: var(--muted); }
.browse-name { font-size: 13.5px; font-weight: 600; color: var(--ink); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 240px; }
.browse-meta-line { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; padding-left: 22px; }
.browse-actions {
  display: grid;
  grid-template-columns: minmax(64px, auto) minmax(128px, auto) 30px;
  gap: 6px;
  align-items: center;
  flex-shrink: 0;
}
.browse-actions :deep(.el-button + .el-button) { margin-left: 0; }
.act-open, .act-primary { width: 100%; justify-content: center; }
.act-primary-group { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.act-primary-group .act-primary { width: auto; }
.act-icon { width: 30px; padding: 0; justify-content: center; }
.act-spacer { display: block; width: 100%; height: 1px; }
.dialog-footer { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; width: 100%; }
.selection-summary { font-size: 13px; }
@media (width <= 680px) {
  .browse-row { grid-template-columns: minmax(0, 1fr); }
  .browse-actions { justify-self: start; }
}
@media (width <= 640px) {
  .host-root-bar, .two-col, .segmented-tabs { grid-template-columns: minmax(0, 1fr); }
}
</style>
