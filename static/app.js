import {
  apiFetch,
  approveAgenticPlan,
  browseWorkspaceFolders,
  createWorkspaceSubfolder,
  exportWorkspaceBranch,
  fetchAgenticState,
  fetchKnowledgeGraph,
  fetchKnowledgeGraphBlastRadius,
  getSessionToken,
  pickNativeWorkspaceFolder,
  rewindWorkspace,
  runAgenticLoop,
  runSlashCommand,
  selectWorkspaceFolder
} from './js/api.js';
import {
  BASE_TITLE,
  STAGE_ACTIVE_LABELS,
  STAGE_KEYS,
  formatFriendlyError,
  formatStageMeta,
  formatTokens,
  resetStagePills,
  setProgressBar,
  setStageState,
  setStatus,
  updateStageHeaderProgress
} from './js/stages.js';
import {
  addFeedText,
  applyToolResultToPill,
  createToolPill,
  isRenderableFactoryArtifact,
  isReviewFile,
  isSpecFile,
  isTestFile,
  isTraceabilityFile,
  renderDiff,
  renderEditorTabs,
  renderFileTree,
  renderReviewFindingsHtml,
  renderSyntaxHighlight,
  renderTraceabilityHtml,
  renderUserPromptCard,
  scrollAgentStreamToBottom,
  showConfirmModal,
  updateBreadcrumb,
  updateCursorStatus,
  updateLineGutter
} from './js/render.js';
import { createTerminalController } from './js/terminal.js';

export { highlightCode } from './js/highlight.js';
export { getToolDisplayMeta, makeToolSvg, summarizeToolArgs } from './js/tool_meta.js';
export { parseUnittestSummary } from './js/unittest_parser.js';

const SLASH_COMMANDS = [
  { cmd: '/plan', usage: '/plan <goal>', desc: 'Run Agentic SDLC in Plan Mode only (plan_only=True)', mutating: true },
  { cmd: '/test', usage: '/test [file]', desc: 'Run targeted impacted_tests or full unittest suite', mutating: true },
  { cmd: '/blast-radius', usage: '/blast-radius <file>', desc: 'Open KG & Blast-Radius modal for <file>', mutating: false },
  { cmd: '/rewind', usage: '/rewind [task_id]', desc: 'Rewind workspace to task checkpoint (or latest)', mutating: true },
  { cmd: '/help', usage: '/help', desc: 'List available slash commands in the activity feed', mutating: false }
];

const ALLOWED_SAVE_EXTENSIONS = new Set(['.py', '.html', '.css', '.js', '.md', '.json', '.csv', '.txt']);
const EXAMPLES = [
  'Build a modern dark minimalist Stopwatch Web App in index.html (with embedded CSS and JavaScript) featuring Start, Pause, Lap split recording, Reset, keyboard shortcuts (Space toggle, L lap, R reset), and a Python unittest suite test_stopwatch.py verifying index.html contains the stopwatch controls and logic.',
  'Build a Python password strength checker module password_checker.py with check_strength(password) returning score (0-4), label (weak/fair/good/strong), and feedback list, plus unit tests.',
  'Build an interactive CLI arithmetic calculator arithmetic.py that prompts the user with input() for two numbers and an operation (+, -, *, /), handles division by zero cleanly, and includes unit tests.',
  'Build a JSON-backed Task Manager module task_store.py supporting add_task, complete_task, delete_task, and list_tasks(status=None), plus comprehensive unit tests.'
];

let activeFile = null;
let openTabs = [];
let workspaceFiles = [];
let currentSessionId = null;
let activeEventSource = null;
let lastEventIndex = -1;
let isPipelineRunning = false;
let activeApprovalBox = null;
let pendingToolPills = [];
let showRawArtifact = false;
let stage6Completed = false;
let isExportingBranch = false;
let isDemoMode = false;
let demoReplayFiles = null;
let demoReplayRunning = false;
let demoReplayTimers = [];
let activeWorkspacePath = '';
let activeWorkspaceName = 'workspace';
let currentBrowsePath = '';
let currentBrowseParent = null;
let isFolderPickerBusy = false;
let isAgenticRunning = false;
let lastPlanExists = false;
let lastPlanApproved = false;

const stageState = {
  currentStageKey: null,
  currentStageIndex: 0,
  completedStagesCount: 0,
  stageStepCounts: {},
  stageStatusOverrides: {}
};

const savedContents = {};
const draftBuffers = {};
const collapsedFolders = {};
const unlockedTestFiles = new Set();

function $(id) {
  return document.getElementById(id);
}

function on(el, event, handler, options) {
  if (el) {
    el.addEventListener(event, handler, options);
  }
}

function setUiStatus(text, cls = '') {
  setStatus(text, cls, {
    isPipelineRunning,
    currentStageIndex: stageState.currentStageIndex
  });
}

function isFileDirty(path) {
  return Boolean(
    path &&
    Object.prototype.hasOwnProperty.call(draftBuffers, path) &&
    draftBuffers[path] !== savedContents[path]
  );
}

function canEditFile(path) {
  if (isDemoMode || !path || isSpecFile(path) || isPipelineRunning) return false;
  if (isTestFile(path) && !unlockedTestFiles.has(path)) return false;
  return true;
}

function getPreviewHtmlFile() {
  if (workspaceFiles.includes('index.html')) return 'index.html';
  return workspaceFiles.find((f) => !isSpecFile(f) && /\.(html?)$/i.test(f)) || null;
}

function updatePreviewButtons() {
  const htmlFile = getPreviewHtmlFile();
  const topBtn = $('livePreviewBtn');
  const tabBtn = $('openPreviewBtn');
  if (topBtn) {
    topBtn.disabled = !htmlFile;
    topBtn.classList.toggle('ready', Boolean(htmlFile));
    topBtn.title = htmlFile
      ? `Open /workspace-preview/${htmlFile} in a new tab`
      : 'Live Preview lights up when an HTML file exists in workspace/';
  }
  if (tabBtn) {
    tabBtn.hidden = !htmlFile;
    if (htmlFile) {
      tabBtn.title = `Open /workspace-preview/${htmlFile} in a new tab`;
    }
  }
}

function openWorkspacePreview() {
  const htmlFile = getPreviewHtmlFile();
  if (!htmlFile) return false;
  const url = `/workspace-preview/${htmlFile.split('/').map(encodeURIComponent).join('/')}`;
  window.open(url, '_blank', 'noopener');
  return true;
}

function suggestExportBranchName() {
  const now = new Date();
  const pad = (n) => String(n).padStart(2, '0');
  const stamp =
    `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}-` +
    `${pad(now.getHours())}${pad(now.getMinutes())}`;
  return `juno/build-${stamp}`;
}

function updateExportButton() {
  const btn = $('exportBranchBtn');
  if (!btn) return;
  const hasFiles = workspaceFiles.length > 0;
  const canExport = hasFiles && !isPipelineRunning && !isDemoMode;
  const highlighted = canExport && stage6Completed;
  btn.disabled = !canExport;
  btn.classList.toggle('ready', highlighted);
  if (isDemoMode) {
    btn.title = 'Disabled in Public Demo Mode (read-only)';
  } else if (!hasFiles) {
    btn.title = 'Export Branch / PR activates once workspace files exist';
  } else if (isPipelineRunning) {
    btn.title = 'Wait for the active pipeline run to finish before exporting';
  } else if (highlighted) {
    btn.title = 'Stage 6 complete — export verified build to a Git branch or GitHub PR';
  } else {
    btn.title = 'Export workspace files to a Git branch or GitHub PR';
  }
}

function updateWorkspaceBadge(wsPath, wsName) {
  if (typeof wsPath === 'string' && wsPath) {
    activeWorkspacePath = wsPath;
  }
  if (typeof wsName === 'string' && wsName) {
    activeWorkspaceName = wsName;
  }
  const badge = $('activeWorkspaceBadge');
  const openBtn = $('openFolderBtn');
  const label = activeWorkspaceName || 'workspace';
  const fullTitle = activeWorkspacePath || label;
  if (badge) {
    badge.textContent = label;
    badge.title = fullTitle;
  }
  if (openBtn && !isDemoMode) {
    openBtn.title = `Open Project Folder (${fullTitle})`;
  }
  const psPrompt = document.querySelector('.ps-prompt');
  if (psPrompt) {
    psPrompt.textContent = `PS ${label}>`;
  }
}

function showToast(title, detail = '', variant = 'success') {
  const container = $('toastContainer');
  if (!container) return;
  const toast = document.createElement('div');
  toast.className = `juno-toast ${variant}`;

  const titleEl = document.createElement('div');
  titleEl.className = 'juno-toast-title';
  titleEl.textContent = String(title || '');
  toast.appendChild(titleEl);

  if (detail) {
    const detailEl = document.createElement('div');
    detailEl.className = 'juno-toast-detail';
    detailEl.textContent = String(detail);
    detailEl.title = String(detail);
    toast.appendChild(detailEl);
  }

  container.appendChild(toast);
  window.setTimeout(() => {
    toast.remove();
  }, 3800);
}

function clearFolderPickerBanner() {
  const banner = $('folderPickerBanner');
  if (!banner) return;
  banner.hidden = true;
  banner.className = 'folder-picker-banner';
  banner.textContent = '';
}

function showFolderPickerBanner(message, variant = 'info') {
  const banner = $('folderPickerBanner');
  if (!banner) return;
  banner.className = `folder-picker-banner ${variant}`;
  banner.textContent = String(message || '');
  banner.hidden = false;
}

function renderFolderBreadcrumbs(data) {
  const container = $('folderBreadcrumbs');
  if (!container) return;
  container.innerHTML = '';

  const drives = Array.isArray(data.drives) ? data.drives : [];
  if (drives.length > 0) {
    const drivesBtn = document.createElement('button');
    drivesBtn.type = 'button';
    drivesBtn.className = 'folder-crumb-btn' + (data.at_top_level && !data.path ? ' active' : '');
    drivesBtn.textContent = 'Drives';
    drivesBtn.addEventListener('click', () => loadBrowseDirectory('__drives__'));
    container.appendChild(drivesBtn);
  }

  const crumbs = Array.isArray(data.breadcrumbs) ? data.breadcrumbs : [];
  crumbs.forEach((crumb, idx) => {
    if (container.childNodes.length > 0) {
      const sep = document.createElement('span');
      sep.className = 'folder-crumb-sep';
      sep.textContent = '/';
      container.appendChild(sep);
    }
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'folder-crumb-btn' + (idx === crumbs.length - 1 ? ' active' : '');
    btn.textContent = crumb.name;
    btn.title = crumb.path;
    btn.addEventListener('click', () => loadBrowseDirectory(crumb.path));
    container.appendChild(btn);
  });
}

function renderRecentWorkspacesList(recentItems) {
  const container = $('recentWorkspacesList');
  if (!container) return;
  container.innerHTML = '';

  const items = Array.isArray(recentItems) ? recentItems : [];
  if (items.length === 0) {
    const empty = document.createElement('div');
    empty.className = 'folder-empty-note';
    empty.textContent = 'No recent workspaces yet.';
    container.appendChild(empty);
    return;
  }

  items.forEach((item) => {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'recent-ws-btn' + (item.is_active ? ' active' : '');
    btn.title = item.path;

    const top = document.createElement('div');
    top.className = 'recent-ws-top';
    const nameEl = document.createElement('span');
    nameEl.className = 'recent-ws-name';
    nameEl.textContent = item.name || item.path;
    top.appendChild(nameEl);

    if (item.is_active) {
      const tag = document.createElement('span');
      tag.className = 'recent-ws-tag';
      tag.textContent = 'Active';
      top.appendChild(tag);
    } else if (!item.exists) {
      const tag = document.createElement('span');
      tag.className = 'recent-ws-tag missing';
      tag.textContent = 'Missing';
      top.appendChild(tag);
    } else if (item.is_default) {
      const tag = document.createElement('span');
      tag.className = 'recent-ws-tag';
      tag.textContent = 'Default';
      top.appendChild(tag);
    }

    const pathEl = document.createElement('span');
    pathEl.className = 'recent-ws-path';
    pathEl.textContent = item.path;

    btn.appendChild(top);
    btn.appendChild(pathEl);

    btn.addEventListener('click', () => {
      const input = $('folderPathInput');
      if (input) input.value = item.path;
      if (item.exists) {
        loadBrowseDirectory(item.path);
      } else {
        showFolderPickerBanner(
          `Folder "${item.path}" does not exist. Enable "Create folder if missing" to recreate it.`,
          'info'
        );
      }
    });
    btn.addEventListener('dblclick', () => {
      if (item.exists) {
        handleSelectWorkspaceFolder(item.path);
      }
    });
    container.appendChild(btn);
  });
}

function renderFolderDirectoryList(data) {
  const listEl = $('folderList');
  if (!listEl) return;
  listEl.innerHTML = '';

  const dirs = Array.isArray(data.directories) ? data.directories : [];
  if (dirs.length === 0) {
    const empty = document.createElement('div');
    empty.className = 'folder-empty-note';
    empty.textContent = 'No subdirectories in this folder.';
    listEl.appendChild(empty);
    return;
  }

  dirs.forEach((dir) => {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'folder-item-btn' + (dir.path === activeWorkspacePath ? ' active' : '');
    btn.setAttribute('role', 'option');
    btn.title = dir.path;

    const icon = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    icon.setAttribute('viewBox', '0 0 16 16');
    icon.setAttribute('width', '13');
    icon.setAttribute('height', '13');
    icon.setAttribute('fill', 'none');
    icon.setAttribute('stroke', 'currentColor');
    icon.setAttribute('stroke-width', '1.4');
    icon.setAttribute('aria-hidden', 'true');
    icon.classList.add('folder-icon-svg');
    const pathEl = document.createElementNS('http://www.w3.org/2000/svg', 'path');
    pathEl.setAttribute('d', 'M1.75 3.5A1.25 1.25 0 0 1 3 2.25h3.1l1.35 1.5H13a1.25 1.25 0 0 1 1.25 1.25v7.25A1.25 1.25 0 0 1 13 13.5H3a1.25 1.25 0 0 1-1.25-1.25V3.5z');
    icon.appendChild(pathEl);
    btn.appendChild(icon);

    const nameSpan = document.createElement('span');
    nameSpan.className = 'folder-item-name';
    nameSpan.textContent = dir.name;
    btn.appendChild(nameSpan);

    btn.addEventListener('click', () => {
      loadBrowseDirectory(dir.path);
    });
    listEl.appendChild(btn);
  });
}

async function loadBrowseDirectory(targetPath = '') {
  const pathInput = $('folderPathInput');
  const upBtn = $('folderUpBtn');
  const selectBtn = $('folderSelectPrimaryBtn');
  clearFolderPickerBanner();
  try {
    const data = await browseWorkspaceFolders(targetPath);
    currentBrowsePath = data.path || '';
    currentBrowseParent = data.parent || null;
    if (pathInput) {
      pathInput.value = currentBrowsePath;
    }
    if (upBtn) {
      upBtn.disabled = currentBrowseParent === null;
    }
    if (selectBtn) {
      selectBtn.disabled = isFolderPickerBusy || !currentBrowsePath;
    }
    renderFolderBreadcrumbs(data);
    renderFolderDirectoryList(data);
    renderRecentWorkspacesList(data.recent);
  } catch (err) {
    showFolderPickerBanner(err && err.message ? err.message : 'Unable to browse folder.', 'error');
  }
}

function setFolderPickerBusy(busy) {
  isFolderPickerBusy = busy;
  const selectBtn = $('folderSelectPrimaryBtn');
  const nativeBtn = $('browseNativeFolderBtn');
  const cancelBtn = $('folderPickerCancelBtn');
  const pathInput = $('folderPathInput');
  if (selectBtn) {
    selectBtn.disabled = busy || !(pathInput && pathInput.value.trim());
  }
  if (nativeBtn) nativeBtn.disabled = busy;
  if (cancelBtn) cancelBtn.disabled = busy;
}

async function openFolderPickerModal() {
  if (isDemoMode || isPipelineRunning) return;
  const modal = $('folderPickerModal');
  const newRow = $('folderNewRow');
  const newInp = $('folderNewInput');
  const createCheck = $('folderCreateIfMissing');
  if (!modal) return;
  if (newRow) newRow.hidden = true;
  if (newInp) newInp.value = '';
  if (createCheck) createCheck.checked = false;
  clearFolderPickerBanner();
  modal.hidden = false;
  await loadBrowseDirectory('');
  const pathInput = $('folderPathInput');
  if (pathInput) pathInput.focus();
}

function closeFolderPickerModal() {
  if (isFolderPickerBusy) return;
  const modal = $('folderPickerModal');
  if (modal) modal.hidden = true;
}

async function handleNativeFolderPick() {
  if (isFolderPickerBusy) return;
  const nativeBtn = $('browseNativeFolderBtn');
  const origLabel = nativeBtn ? nativeBtn.textContent : 'Browse OS Folder\u2026';
  setFolderPickerBusy(true);
  clearFolderPickerBanner();
  if (nativeBtn) nativeBtn.textContent = 'Opening dialog\u2026';
  try {
    const res = await pickNativeWorkspaceFolder(currentBrowsePath);
    if (res.ok && res.path) {
      const pathInput = $('folderPathInput');
      if (pathInput) pathInput.value = res.path;
      await loadBrowseDirectory(res.path);
      showFolderPickerBanner(`Selected folder: ${res.path}`, 'info');
    } else if (!res.available) {
      showFolderPickerBanner(
        res.detail || 'Native OS folder picker is unavailable here. Browse folders below.',
        'info'
      );
    }
  } catch (err) {
    showFolderPickerBanner(err && err.message ? err.message : 'Native folder picker failed.', 'error');
  } finally {
    if (nativeBtn) nativeBtn.textContent = origLabel;
    setFolderPickerBusy(false);
  }
}

async function handleCreateSubfolder() {
  if (isFolderPickerBusy) return;
  const inp = $('folderNewInput');
  const newRow = $('folderNewRow');
  const folderName = (inp && inp.value.trim()) || '';
  if (!folderName) {
    showFolderPickerBanner('Enter a new folder name.', 'error');
    return;
  }
  setFolderPickerBusy(true);
  clearFolderPickerBanner();
  try {
    const res = await createWorkspaceSubfolder(currentBrowsePath, folderName);
    if (newRow) newRow.hidden = true;
    if (inp) inp.value = '';
    await loadBrowseDirectory(res.path);
    showFolderPickerBanner(`Created folder: ${res.path}`, 'info');
  } catch (err) {
    showFolderPickerBanner(err && err.message ? err.message : 'Could not create folder.', 'error');
  } finally {
    setFolderPickerBusy(false);
  }
}

async function handleSelectWorkspaceFolder(pathOverride = null) {
  if (isFolderPickerBusy || isPipelineRunning || isDemoMode) return;
  const pathInput = $('folderPathInput');
  const createCheck = $('folderCreateIfMissing');
  const targetPath = (pathOverride !== null ? String(pathOverride) : (pathInput ? pathInput.value : '')).trim();
  if (!targetPath) {
    showFolderPickerBanner('Select or enter a project folder path first.', 'error');
    return;
  }
  const createIfMissing = Boolean(createCheck && createCheck.checked);

  const selectBtn = $('folderSelectPrimaryBtn');
  const origText = selectBtn ? selectBtn.textContent : 'Open Selected Folder';
  setFolderPickerBusy(true);
  clearFolderPickerBanner();
  if (selectBtn) selectBtn.textContent = 'Opening\u2026';

  try {
    const res = await selectWorkspaceFolder(targetPath, createIfMissing);
    activeFile = null;
    openTabs = [];
    workspaceFiles = res.files || [];
    showRawArtifact = false;
    stage6Completed = false;
    unlockedTestFiles.clear();
    clearEditorBuffers();
    Object.keys(collapsedFolders).forEach((k) => delete collapsedFolders[k]);

    updateWorkspaceBadge(res.workspace_path, res.workspace_name);
    const viewerEl = $('viewer');
    const saveEl = $('saveStatus');
    if (viewerEl) viewerEl.value = '';
    if (saveEl) saveEl.textContent = '';

    setFolderPickerBusy(false);
    closeFolderPickerModal();
    await refreshWorkspace(true);
    await refreshDiff();
    await refreshAgenticStatus();
    showToast(`Opened folder: ${res.workspace_name}`, res.workspace_path, 'success');
  } catch (err) {
    const msg = err && err.message ? err.message : 'Failed to switch workspace.';
    const hint = msg.toLowerCase().includes('does not exist')
      ? `${msg} Check "Create folder if missing" to create it.`
      : msg;
    showFolderPickerBanner(hint, 'error');
  } finally {
    if (selectBtn) selectBtn.textContent = origText;
    setFolderPickerBusy(false);
  }
}

function renderKgSummaryCounts(stats) {
  const container = $('kgSummaryCounts');
  if (!container) return;
  container.innerHTML = '';
  const byKind = (stats && stats.nodes_by_kind) || {};
  const items = [
    { label: 'Files', count: byKind.file || 0 },
    { label: 'Classes', count: byKind.class || 0 },
    { label: 'Functions', count: byKind.function || 0 },
    { label: 'Tests', count: byKind.test_case || 0 },
    { label: 'Requirements', count: byKind.requirement || 0 }
  ];
  items.forEach(({ label, count }) => {
    const chip = document.createElement('span');
    chip.className = 'kg-stat-chip';
    chip.textContent = `${label}: ${count}`;
    container.appendChild(chip);
  });
}

function appendKgListBlock(parent, title, items, emptyLabel = 'None') {
  const block = document.createElement('div');
  block.className = 'kg-blast-block';
  const heading = document.createElement('div');
  heading.className = 'kg-blast-label';
  heading.textContent = `${title} (${items.length})`;
  block.appendChild(heading);

  if (items.length === 0) {
    const empty = document.createElement('div');
    empty.className = 'kg-empty-note';
    empty.textContent = emptyLabel;
    block.appendChild(empty);
  } else {
    const list = document.createElement('div');
    list.className = 'kg-chip-list';
    items.forEach((item) => {
      const span = document.createElement('span');
      span.className = 'kg-item-chip';
      span.textContent = item;
      list.appendChild(span);
    });
    block.appendChild(list);
  }
  parent.appendChild(block);
}

function renderKgTraceability(records) {
  const container = $('kgTraceabilityView');
  if (!container) return;
  container.innerHTML = '';
  const rows = Array.isArray(records) ? records : [];
  if (rows.length === 0) {
    const empty = document.createElement('div');
    empty.className = 'kg-empty-note';
    empty.textContent = 'No REQ-* markers indexed in workspace requirement artifacts.';
    container.appendChild(empty);
    return;
  }
  rows.forEach((rec) => {
    const card = document.createElement('div');
    card.className = 'kg-trace-row' + (rec.covered ? ' covered' : ' uncovered');

    const head = document.createElement('div');
    head.className = 'kg-trace-head';
    const reqBadge = document.createElement('span');
    reqBadge.className = 'kg-req-id';
    reqBadge.textContent = rec.id || '';
    const statusBadge = document.createElement('span');
    statusBadge.className = 'kg-trace-status ' + (rec.covered ? 'ok' : 'warn');
    statusBadge.textContent = rec.covered ? 'Covered' : 'Uncovered';
    head.appendChild(reqBadge);
    head.appendChild(statusBadge);
    card.appendChild(head);

    if (rec.text) {
      const desc = document.createElement('div');
      desc.className = 'kg-trace-desc';
      desc.textContent = rec.text;
      card.appendChild(desc);
    }

    const codeItems = (rec.implementing_symbols && rec.implementing_symbols.length)
      ? rec.implementing_symbols
      : (rec.implementing_files || []);
    const testItems = (rec.covering_tests && rec.covering_tests.length)
      ? rec.covering_tests
      : (rec.covering_test_files || []);

    const chain = document.createElement('div');
    chain.className = 'kg-trace-chain';
    chain.textContent =
      `Code: ${codeItems.length ? codeItems.join(', ') : '(unlinked)'} \u2192 ` +
      `Tests: ${testItems.length ? testItems.join(', ') : '(none)'}`;
    card.appendChild(chain);
    container.appendChild(card);
  });
}

async function loadKgBlastRadius(filePath) {
  const view = $('kgBlastRadiusView');
  if (!view) return;
  if (!filePath) {
    view.textContent = 'No Python files found in workspace.';
    return;
  }
  view.textContent = `Analyzing ${filePath}\u2026`;
  try {
    const data = await fetchKnowledgeGraphBlastRadius(filePath);
    view.innerHTML = '';
    const symNames = (data.defined_symbols || []).map(
      (s) => s.signature || s.qualname || s.name || s.id
    );
    appendKgListBlock(view, 'Defined Symbols', symNames);
    appendKgListBlock(view, 'Direct Dependents', data.direct_dependents || []);
    appendKgListBlock(view, 'Transitive Dependents', data.transitive_dependents || []);
    appendKgListBlock(view, 'Impacted Tests', data.impacted_tests || []);
    const reqLabels = (data.linked_requirements || []).map((r) => {
      const tests = (r.covering_tests && r.covering_tests.length)
        ? r.covering_tests.join(', ')
        : 'uncovered';
      return `${r.id} \u2192 ${tests}`;
    });
    appendKgListBlock(view, 'Linked Requirements', reqLabels);
  } catch (err) {
    view.textContent = err && err.message ? err.message : 'Failed to load blast radius.';
  }
}

async function openKgModal(preferredFile = null) {
  const modal = $('kgModal');
  const selectEl = $('kgFileSelect');
  const view = $('kgBlastRadiusView');
  if (!modal) return;
  modal.hidden = false;
  if (view) view.textContent = 'Loading knowledge graph\u2026';
  try {
    const kgData = await fetchKnowledgeGraph();
    renderKgSummaryCounts(kgData.stats || {});
    renderKgTraceability(kgData.traceability || []);
    const pyFiles = Array.isArray(kgData.python_files)
      ? kgData.python_files
      : (kgData.nodes || [])
          .filter((n) => n.kind === 'file' && n.path)
          .map((n) => n.path)
          .sort();
    if (selectEl) {
      selectEl.innerHTML = '';
      pyFiles.forEach((f) => {
        const opt = document.createElement('option');
        opt.value = f;
        opt.textContent = f;
        selectEl.appendChild(opt);
      });
      if (preferredFile && pyFiles.includes(preferredFile)) {
        selectEl.value = preferredFile;
      } else if (activeFile && pyFiles.includes(activeFile)) {
        selectEl.value = activeFile;
      }
      await loadKgBlastRadius(preferredFile || selectEl.value || '');
    }
  } catch (err) {
    if (view) {
      view.textContent = err && err.message ? err.message : 'Failed to load knowledge graph.';
    }
  }
}

function closeKgModal() {
  const modal = $('kgModal');
  if (modal) modal.hidden = true;
}

function renderAgentTrace(trace) {
  const card = $('agentTraceCard');
  const body = $('agentTraceBody');
  const totalsEl = $('agentTraceTotals');
  if (!card || !body) return;
  const agents = trace && Array.isArray(trace.agents) ? trace.agents : [];
  if (agents.length === 0) {
    card.hidden = true;
    body.innerHTML = '';
    if (totalsEl) totalsEl.textContent = '0 steps \u00b7 0 tok \u00b7 $0.0000';
    return;
  }

  body.innerHTML = '';
  agents.forEach((entry) => {
    const tr = document.createElement('tr');
    const roleTd = document.createElement('td');
    roleTd.textContent = entry.agent_role || 'Agent';
    const modelTd = document.createElement('td');
    modelTd.textContent = entry.model || 'none';
    const stepsTd = document.createElement('td');
    stepsTd.textContent = String(entry.steps || 0);
    const tokTd = document.createElement('td');
    tokTd.textContent = formatTokens(entry.total_tokens || 0);
    const costTd = document.createElement('td');
    const costVal = Number(entry.estimated_cost_usd || 0);
    costTd.textContent = `$${costVal.toFixed(4)}`;
    tr.appendChild(roleTd);
    tr.appendChild(modelTd);
    tr.appendChild(stepsTd);
    tr.appendChild(tokTd);
    tr.appendChild(costTd);
    body.appendChild(tr);
  });

  if (totalsEl) {
    const t = (trace && trace.totals) || {};
    const totCost = Number(t.estimated_cost_usd || 0);
    totalsEl.textContent =
      `${t.steps || 0} steps \u00b7 ${formatTokens(t.total_tokens || 0)} \u00b7 $${totCost.toFixed(4)}`;
  }
  card.hidden = false;
}

function updateSlashAutocomplete() {
  const menu = $('slashMenu');
  const promptEl = $('promptInput');
  if (!menu || !promptEl) return;
  const val = promptEl.value || '';
  const trimmed = val.trimStart();
  if (!trimmed.startsWith('/') || trimmed.includes('\n')) {
    menu.hidden = true;
    menu.innerHTML = '';
    return;
  }
  const firstToken = trimmed.split(/\s+/)[0].toLowerCase();
  const hasArgs = trimmed.includes(' ');
  const matches = hasArgs
    ? SLASH_COMMANDS.filter((c) => c.cmd === firstToken)
    : SLASH_COMMANDS.filter((c) => c.cmd.startsWith(firstToken));
  if (matches.length === 0) {
    menu.hidden = true;
    menu.innerHTML = '';
    return;
  }
  menu.innerHTML = '';
  matches.forEach((item) => {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'slash-menu-item';
    btn.setAttribute('role', 'option');
    const cmdSpan = document.createElement('span');
    cmdSpan.className = 'slash-item-cmd';
    cmdSpan.textContent = item.usage;
    const descSpan = document.createElement('span');
    descSpan.className = 'slash-item-desc';
    descSpan.textContent = item.desc;
    btn.appendChild(cmdSpan);
    btn.appendChild(descSpan);
    btn.addEventListener('click', () => {
      promptEl.value = `${item.cmd} `;
      menu.hidden = true;
      updatePromptControls();
      promptEl.focus();
    });
    menu.appendChild(btn);
  });
  menu.hidden = false;
}

function closeSlashMenu() {
  const menu = $('slashMenu');
  if (menu) menu.hidden = true;
}

async function handleSlashCommand(rawPrompt) {
  const cleaned = (rawPrompt || '').trim();
  if (!cleaned.startsWith('/')) return false;
  const parts = cleaned.split(/\s+/);
  const cmd = parts[0].toLowerCase();
  const arg = cleaned.slice(parts[0].length).trim();
  const promptEl = $('promptInput');

  closeSlashMenu();
  ensureAgentDrawerVisible();

  if (cmd === '/help') {
    const lines = SLASH_COMMANDS.map((c) => `${c.usage} \u2014 ${c.desc}`).join('\n');
    addFeedText('Slash Commands:', lines, 'stage');
    if (promptEl) {
      promptEl.value = '';
      updatePromptControls();
    }
    return true;
  }

  if (cmd === '/blast-radius') {
    if (!arg) {
      addFeedText('Usage:', '/blast-radius <file>', 'err');
      return true;
    }
    if (promptEl) {
      promptEl.value = '';
      updatePromptControls();
    }
    await openKgModal(arg);
    return true;
  }

  if (isDemoMode) {
    addFeedText('Public Demo Mode:', 'Mutating slash commands are disabled in read-only demo mode.', 'err');
    return true;
  }

  if (cmd === '/plan') {
    if (!arg) {
      addFeedText('Usage:', '/plan <goal>', 'err');
      return true;
    }
    if (promptEl) promptEl.value = arg;
    await startAgenticRun('plan_only');
    return true;
  }

  if (cmd === '/test' || cmd === '/rewind') {
    try {
      setUiStatus(`Running ${cmd}\u2026`, 'running');
      const res = await runSlashCommand(cleaned);
      if (cmd === '/test') {
        const cmdOut = $('cmdOutput');
        if (cmdOut) cmdOut.textContent = res.output || '';
        const targets = Array.isArray(res.targets) ? res.targets.join(', ') : 'discover';
        const runnerTag = res.runner ? `${res.runner} \u00b7 ` : '';
        const detail = res.passed
          ? (res.summary || 'All tests passed.')
          : (res.failure_output || res.output || 'Tests failed.');
        addFeedText(
          `Slash /test (${runnerTag}${targets}):`,
          detail,
          res.passed ? 'pass' : 'err'
        );
      } else {
        clearEditorBuffers();
        addFeedText('Slash /rewind:', res.message || `Rewound to ${res.task_id || ''}`, 'pass');
        await refreshWorkspace(false);
        await refreshDiff();
        await refreshAgenticStatus();
      }
      setUiStatus('Ready', 'done');
      if (promptEl) {
        promptEl.value = '';
        updatePromptControls();
      }
    } catch (err) {
      setUiStatus('Error', 'error');
      addFeedText(`Slash ${cmd} Error:`, err && err.message ? err.message : 'Command failed.', 'err');
    }
    return true;
  }

  addFeedText('Unknown Slash Command:', `${cmd}. Type /help for supported commands.`, 'err');
  return true;
}

function updateAgenticControls() {
  const planBtn = $('agenticPlanBtn');
  const approveBtn = $('agenticApprovePlanBtn');
  const autoBtn = $('agenticAutoBtn');
  const busy = isDemoMode || isPipelineRunning || isAgenticRunning;
  if (planBtn) {
    planBtn.disabled = busy;
    if (isDemoMode) planBtn.title = 'Disabled in Public Demo Mode (read-only)';
  }
  if (autoBtn) {
    autoBtn.disabled = busy;
    if (isDemoMode) autoBtn.title = 'Disabled in Public Demo Mode (read-only)';
  }
  if (approveBtn) {
    approveBtn.disabled = busy || !lastPlanExists || lastPlanApproved;
    if (isDemoMode) {
      approveBtn.title = 'Disabled in Public Demo Mode (read-only)';
    } else if (lastPlanApproved) {
      approveBtn.title = 'plan.md is already approved';
    } else if (!lastPlanExists) {
      approveBtn.title = 'Draft plan.md first via Plan Mode';
    } else {
      approveBtn.title = 'Approve plan.md and resume execution';
    }
  }
}

async function refreshAgenticStatus() {
  try {
    const [stateData, kgData] = await Promise.all([
      fetchAgenticState(),
      fetchKnowledgeGraph().catch(() => null)
    ]);
    const arts = (stateData && stateData.artifacts) || {};
    const mapping = [
      { key: 'intent.md', id: 'art-intent' },
      { key: 'spec.md', id: 'art-spec' },
      { key: 'plan.md', id: 'art-plan' },
      { key: 'REVIEW.md', id: 'art-review' }
    ];
    mapping.forEach(({ key, id }) => {
      const el = $(id);
      if (!el) return;
      const info = arts[key] || {};
      let cls = 'artifact-pill missing';
      let label = key;
      if (info.exists) {
        if (info.stale) {
          cls = 'artifact-pill stale';
          label = `${key} (stale)`;
        } else if (key === 'plan.md' && stateData.plan_approved) {
          cls = 'artifact-pill approved';
          label = `${key} \u2713`;
        } else {
          cls = 'artifact-pill present';
        }
      }
      el.className = cls;
      el.textContent = label;
      el.title = info.exists ? `${key} -> ${info.path}` : `${key} (not created)`;
    });

    lastPlanExists = Boolean(arts['plan.md'] && arts['plan.md'].exists);
    lastPlanApproved = Boolean(stateData && stateData.plan_approved);

    const rewindRow = $('taskRewindRow');
    const cpSelect = $('taskCheckpointSelect');
    const rewindBtn = $('rewindTaskBtn');
    const checkpoints =
      (stateData && stateData.task_graph && Array.isArray(stateData.task_graph.checkpoints)
        ? stateData.task_graph.checkpoints
        : []) || [];
    if (rewindRow && cpSelect) {
      cpSelect.innerHTML = '';
      if (checkpoints.length > 0) {
        checkpoints.forEach((cp) => {
          const opt = document.createElement('option');
          opt.value = cp.id || '';
          opt.dataset.commit = cp.checkpoint_commit || '';
          opt.textContent = `${cp.id}: ${cp.title || ''} (${String(cp.checkpoint_commit || '').slice(0, 7)})`;
          cpSelect.appendChild(opt);
        });
        cpSelect.selectedIndex = checkpoints.length - 1;
        rewindRow.hidden = false;
      } else {
        rewindRow.hidden = true;
      }
    }
    if (rewindBtn) {
      rewindBtn.disabled = isDemoMode || isPipelineRunning || isAgenticRunning || checkpoints.length === 0;
    }

    const kgStats = (kgData && kgData.stats) || (stateData && stateData.knowledge_graph) || {};
    const kgBadge = $('kgBadge');
    if (kgBadge) {
      const nodes = kgStats.node_count || 0;
      const edges = kgStats.edge_count || 0;
      kgBadge.textContent = `KG: ${nodes}n \u00b7 ${edges}e`;
      const byKind = kgStats.nodes_by_kind || {};
      kgBadge.title =
        `Files: ${byKind.file || 0}, Classes: ${byKind.class || 0}, ` +
        `Functions: ${byKind.function || 0}, Tests: ${byKind.test_case || 0}, ` +
        `Reqs: ${byKind.requirement || 0}`;
    }
    updateAgenticControls();
  } catch (_err) {
    // Ignore transient fetch failures
  }
}

async function startAgenticRun(mode = 'auto') {
  if (isDemoMode || isPipelineRunning || isAgenticRunning) return;
  const promptEl = $('promptInput');
  const rawPrompt = (promptEl && promptEl.value.trim()) || '';
  if (!rawPrompt) {
    addFeedText('Agentic SDLC:', 'Enter a prompt in the composer before starting.', 'err');
    ensureAgentDrawerVisible();
    if (promptEl) promptEl.focus();
    return;
  }

  isAgenticRunning = true;
  updateAgenticControls();
  updatePromptControls();
  ensureAgentDrawerVisible();
  setSessionHeader(rawPrompt);
  renderUserPromptCard(rawPrompt);
  setUiStatus(mode === 'plan_only' ? 'Agentic Plan Mode\u2026' : 'Agentic Loop\u2026', 'running');

  try {
    const res = await runAgenticLoop({ prompt: rawPrompt, mode, max_steps: 50 });
    if (res && res.trace) {
      renderAgentTrace(res.trace);
    }
    const events = Array.isArray(res.events) ? res.events : [];
    events.forEach((ev) => {
      if (ev.type === 'mode_transition') {
        addFeedText('Mode Transition:', `${ev.from} \u2192 ${ev.to} (${ev.reason || ''})`, 'stage');
      }
    });
    const statusCls = res.ok ? 'pass' : 'err';
    addFeedText(
      `Agentic SDLC (${res.status || 'done'}):`,
      res.summary || `Completed in ${res.steps_used || 0} steps.`,
      statusCls
    );
    setUiStatus(
      res.status === 'awaiting_plan_approval' ? 'Plan Ready for Approval' : 'Done',
      res.ok ? 'done' : 'error'
    );
    if (promptEl && res.ok) promptEl.value = '';
    await refreshWorkspace(false);
    await refreshDiff();
    await refreshAgenticStatus();
  } catch (err) {
    setUiStatus('Error', 'error');
    addFeedText('Agentic SDLC Error:', err && err.message ? err.message : 'Run failed.', 'err');
  } finally {
    isAgenticRunning = false;
    updateAgenticControls();
    updatePromptControls();
  }
}

async function handleApproveAgenticPlan() {
  if (isDemoMode || isPipelineRunning || isAgenticRunning) return;
  isAgenticRunning = true;
  updateAgenticControls();
  updatePromptControls();
  ensureAgentDrawerVisible();
  setUiStatus('Executing approved plan\u2026', 'running');
  try {
    const res = await approveAgenticPlan({});
    if (res && res.trace) {
      renderAgentTrace(res.trace);
    }
    addFeedText(
      'Plan Approved:',
      res.resumed
        ? (res.summary || 'Plan executed.')
        : 'plan.md marked approved.',
      res.ok ? 'pass' : 'err'
    );
    setUiStatus('Ready', res.ok ? 'done' : 'error');
    await refreshWorkspace(false);
    await refreshDiff();
    await refreshAgenticStatus();
    showToast('Plan Approved', res.resumed ? 'Agentic execution completed.' : 'plan.md approved.', 'success');
  } catch (err) {
    setUiStatus('Error', 'error');
    addFeedText('Approve Plan Error:', err && err.message ? err.message : 'Approval failed.', 'err');
  } finally {
    isAgenticRunning = false;
    updateAgenticControls();
    updatePromptControls();
  }
}

async function handleRewindTaskCheckpoint() {
  if (isDemoMode || isPipelineRunning || isAgenticRunning) return;
  const cpSelect = $('taskCheckpointSelect');
  const taskId = (cpSelect && cpSelect.value) || '';
  if (!taskId) return;
  const selectedOpt = cpSelect.options[cpSelect.selectedIndex];
  const commitHash = (selectedOpt && selectedOpt.dataset && selectedOpt.dataset.commit) || '';
  try {
    const res = await rewindWorkspace({ task_id: taskId, commit_hash: commitHash });
    addFeedText('Task Rewind:', res.message || `Rewound to ${taskId}`, 'pass');
    clearEditorBuffers();
    await refreshWorkspace(false);
    await refreshDiff();
    await refreshAgenticStatus();
    showToast('Workspace Rewound', res.message || `Rewound to ${taskId}`, 'success');
  } catch (err) {
    addFeedText('Rewind Error:', err && err.message ? err.message : 'Rewind failed.', 'err');
  }
}

function clearExportModalBanner() {
  const banner = $('exportModalBanner');
  if (!banner) return;
  banner.hidden = true;
  banner.className = 'export-banner';
  banner.textContent = '';
}

function showExportModalSuccess(res) {
  const banner = $('exportModalBanner');
  if (!banner) return;
  banner.textContent = '';
  banner.className = 'export-banner success';
  banner.setAttribute('role', 'status');

  const title = document.createElement('div');
  title.className = 'export-banner-title';
  title.textContent = 'Export complete';
  banner.appendChild(title);

  const meta = document.createElement('div');
  meta.className = 'export-banner-meta';
  const branchSpan = document.createElement('span');
  branchSpan.textContent = `Branch: ${res.branch || ''}`;
  meta.appendChild(branchSpan);

  if (res.commit_sha) {
    const shaSpan = document.createElement('span');
    shaSpan.textContent = `Commit: ${String(res.commit_sha).slice(0, 12)}`;
    shaSpan.title = String(res.commit_sha);
    meta.appendChild(shaSpan);
  }
  banner.appendChild(meta);

  if (res.pr_url && /^https?:\/\//i.test(String(res.pr_url))) {
    const linkRow = document.createElement('div');
    linkRow.className = 'export-banner-link-row';
    const link = document.createElement('a');
    link.className = 'export-banner-link';
    link.href = String(res.pr_url);
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    link.textContent = `Open Pull Request: ${res.pr_url}`;
    linkRow.appendChild(link);
    banner.appendChild(linkRow);
  }

  if (res.pr_warning) {
    const warn = document.createElement('div');
    warn.className = 'export-banner-warning';
    warn.textContent = String(res.pr_warning);
    banner.appendChild(warn);
  }

  banner.hidden = false;
}

function showExportModalError(message) {
  const banner = $('exportModalBanner');
  if (!banner) return;
  banner.textContent = '';
  banner.className = 'export-banner error';
  banner.setAttribute('role', 'alert');

  const title = document.createElement('div');
  title.className = 'export-banner-title';
  title.textContent = 'Export failed';
  banner.appendChild(title);

  const body = document.createElement('div');
  body.className = 'export-banner-msg';
  body.textContent = String(message || 'Workspace export failed.');
  banner.appendChild(body);

  banner.hidden = false;
}

function openExportBranchModal() {
  if (isPipelineRunning || workspaceFiles.length === 0) return;
  const modal = $('exportBranchModal');
  const branchInput = $('exportBranchName');
  const commitInput = $('exportCommitMessage');
  const pushBox = $('exportPushCheckbox');
  const prBox = $('exportCreatePrCheckbox');
  const baseInput = $('exportBaseBranch');
  const cancelBtn = $('exportModalCancelBtn');
  const submitBtn = $('exportModalSubmitBtn');
  if (!modal) return;

  if (branchInput) branchInput.value = suggestExportBranchName();
  if (commitInput && !commitInput.value.trim()) commitInput.value = '';
  if (pushBox) pushBox.checked = false;
  if (prBox) prBox.checked = false;
  if (baseInput && !baseInput.value.trim()) baseInput.value = 'main';
  if (cancelBtn) cancelBtn.textContent = 'Cancel';
  if (submitBtn) {
    submitBtn.disabled = false;
    submitBtn.textContent = 'Export';
  }
  clearExportModalBanner();
  modal.hidden = false;
  if (branchInput) {
    branchInput.focus();
    branchInput.select();
  }
}

function closeExportBranchModal() {
  if (isExportingBranch) return;
  const modal = $('exportBranchModal');
  if (modal) modal.hidden = true;
}

async function submitExportBranch(event) {
  event.preventDefault();
  if (isExportingBranch) return;

  const branchName = ($('exportBranchName') && $('exportBranchName').value.trim()) || '';
  const commitMessage = ($('exportCommitMessage') && $('exportCommitMessage').value.trim()) || '';
  const createPr = Boolean($('exportCreatePrCheckbox') && $('exportCreatePrCheckbox').checked);
  const push = createPr || Boolean($('exportPushCheckbox') && $('exportPushCheckbox').checked);
  const baseBranch = ($('exportBaseBranch') && $('exportBaseBranch').value.trim()) || 'main';
  const submitBtn = $('exportModalSubmitBtn');
  const cancelBtn = $('exportModalCancelBtn');

  if (!branchName) {
    showExportModalError('Branch name is required.');
    return;
  }

  isExportingBranch = true;
  clearExportModalBanner();
  if (submitBtn) {
    submitBtn.disabled = true;
    submitBtn.textContent = 'Exporting\u2026';
  }
  if (cancelBtn) cancelBtn.disabled = true;

  try {
    const res = await exportWorkspaceBranch({
      branch_name: branchName,
      commit_message: commitMessage,
      push,
      create_pr: createPr,
      base_branch: baseBranch
    });
    showExportModalSuccess(res);
    if (cancelBtn) cancelBtn.textContent = 'Close';
    const prNote = res.pr_url ? ` | PR: ${res.pr_url}` : '';
    addFeedText(
      'Git Export Complete:',
      `Branch ${res.branch} (${String(res.commit_sha || '').slice(0, 12)})${prNote}`,
      'pass'
    );
  } catch (err) {
    showExportModalError(err && err.message ? err.message : 'Workspace export failed.');
  } finally {
    isExportingBranch = false;
    if (submitBtn) {
      submitBtn.disabled = false;
      submitBtn.textContent = 'Export';
    }
    if (cancelBtn) cancelBtn.disabled = false;
  }
}

function setSessionHeader(promptText) {
  const titleEl = $('sessionTitle');
  const promptCard = $('sessionPromptCard');
  const promptBody = $('sessionPromptText');
  const emptyEl = $('agentStreamEmpty');
  const clean = String(promptText || '').trim();
  if (clean) {
    if (titleEl) {
      titleEl.textContent = clean.length > 40 ? clean.slice(0, 40) + '\u2026' : clean;
      titleEl.title = clean;
    }
    if (promptCard) promptCard.hidden = false;
    if (promptBody) promptBody.textContent = clean;
    if (emptyEl) emptyEl.hidden = true;
  } else {
    if (titleEl) {
      titleEl.textContent = 'New Session';
      titleEl.title = 'New Session';
    }
    if (promptCard) promptCard.hidden = true;
    if (promptBody) promptBody.textContent = '';
    if (emptyEl) emptyEl.hidden = false;
  }
}

function autoResizePrompt() {
  const promptEl = $('promptInput');
  if (!promptEl) return;
  promptEl.style.height = 'auto';
  const next = Math.min(160, Math.max(44, promptEl.scrollHeight));
  promptEl.style.height = `${next}px`;
}

function getSelectedExecutionMode() {
  const engineEl = $('executionEngineSelect');
  return engineEl && engineEl.value === 'pipeline' ? 'pipeline' : 'agentic';
}

function syncExecutionModeUi(forceMode = null) {
  const mode = forceMode || getSelectedExecutionMode();
  const stageCard = $('stageChecklistCard');
  if (stageCard) {
    stageCard.hidden = mode !== 'pipeline';
  }
  const runBtn = $('runBtn');
  if (runBtn && !isDemoMode) {
    runBtn.title =
      mode === 'pipeline'
        ? 'Run fixed 6-Stage Pipeline (Ctrl+Enter)'
        : 'Run Agentic SDLC (Ctrl+Enter)';
  }
}

function updatePromptControls() {
  const promptEl = $('promptInput');
  const runBtn = $('runBtn');
  const stopBtn = $('stopBtn');
  const modeEl = $('buildModeSelect');
  const engineEl = $('executionEngineSelect');
  const hasPrompt = Boolean(promptEl && promptEl.value.trim());
  const busy = isPipelineRunning || isAgenticRunning;
  if (runBtn) {
    runBtn.hidden = isPipelineRunning;
    runBtn.disabled = isDemoMode || busy || !hasPrompt;
  }
  if (modeEl) {
    modeEl.disabled = isDemoMode || busy;
  }
  if (engineEl) {
    engineEl.disabled = isDemoMode || busy;
  }
  if (stopBtn) {
    stopBtn.hidden = !isPipelineRunning;
    if (!isPipelineRunning) {
      stopBtn.disabled = true;
      stopBtn.textContent = 'Stop';
    } else {
      stopBtn.disabled = false;
    }
  }
  const openFolderBtn = $('openFolderBtn');
  if (openFolderBtn) {
    openFolderBtn.disabled = isDemoMode || busy;
  }
  autoResizePrompt();
}

function applyDemoModeUi() {
  const banner = $('demoModeBanner');
  if (banner) {
    banner.hidden = !isDemoMode;
  }
  if (!isDemoMode) return;
  const disabledIds = [
    'openFolderBtn',
    'agenticPlanBtn',
    'agenticApprovePlanBtn',
    'agenticAutoBtn',
    'runBtn',
    'undoBtn',
    'resetBtn',
    'exportBranchBtn',
    'newFileBtn',
    'runTestsBtn',
    'runAppBtn',
    'cmdRunBtn',
    'cmdInput',
    'promptInput',
    'executionEngineSelect',
    'buildModeSelect',
    'autoApprove',
    'pauseAfterSpec'
  ];
  disabledIds.forEach((id) => {
    const el = $(id);
    if (el) {
      el.disabled = true;
      el.title = 'Disabled in Public Demo Mode (read-only)';
    }
  });
  const cmdOut = $('cmdOutput');
  if (cmdOut) {
    cmdOut.textContent = 'PS workspace> Terminal disabled in Public Demo Mode (read-only). Click "Play Verified Demo Run" above to inspect a verified 6-stage run.';
  }
  const cmdStatus = $('cmdStatus');
  if (cmdStatus) {
    cmdStatus.textContent = 'Demo (Read-Only)';
  }
  updateEditorChrome();
}

async function refreshHealth() {
  try {
    const res = await apiFetch('/api/health');
    if (!res.ok) return;
    const data = await res.json();
    isDemoMode = Boolean(data.demo_mode);
    if (data.workspace_path || data.workspace_name) {
      updateWorkspaceBadge(data.workspace_path, data.workspace_name);
    }
    const apiEl = $('healthApiKey');
    const gitEl = $('healthGit');
    if (apiEl) {
      if (isDemoMode) {
        apiEl.textContent = 'Demo Mode';
        apiEl.className = 'health-pill ok';
      } else if (data.auth_required && typeof data.api_key_configured !== 'boolean') {
        apiEl.textContent = 'Auth Required';
        apiEl.className = 'health-pill';
      } else {
        apiEl.textContent = data.api_key_configured ? 'API Key \u2713' : 'API Key Missing';
        apiEl.className = 'health-pill ' + (data.api_key_configured ? 'ok' : 'warn');
      }
    }
    if (gitEl) {
      gitEl.textContent = data.git_available ? 'Git \u2713' : 'Git Missing';
      gitEl.className = 'health-pill ' + (data.git_available ? 'ok' : 'warn');
    }
    applyDemoModeUi();
  } catch (_err) {
    // Ignore transient startup health check failure
  }
}

function switchBottomTab(tabName) {
  const mapping = [
    { key: 'terminal', tab: $('tabTerminal'), panel: $('panelTerminal') },
    { key: 'diff', tab: $('tabDiff'), panel: $('panelDiff') }
  ];
  mapping.forEach((item) => {
    const active = item.key === tabName;
    if (item.tab) {
      item.tab.classList.toggle('active', active);
      item.tab.setAttribute('aria-selected', active ? 'true' : 'false');
    }
    if (item.panel) {
      item.panel.hidden = !active;
    }
  });
}

function ensureAgentDrawerVisible() {
  const drawer = $('rightDrawer');
  const resizer = $('rightResizer');
  const btn = $('togglePromptDrawerBtn');
  if (drawer && drawer.classList.contains('collapsed')) {
    drawer.classList.remove('collapsed');
    if (resizer) resizer.hidden = false;
    if (btn) {
      btn.classList.add('active');
      btn.setAttribute('aria-pressed', 'true');
      btn.setAttribute('aria-expanded', 'true');
    }
  }
}

function resolvePendingApprovalBox(statusText) {
  if (!activeApprovalBox) return;
  activeApprovalBox.buttons.forEach((btn) => {
    btn.disabled = true;
  });
  activeApprovalBox.statusEl.textContent = statusText;
  activeApprovalBox = null;
}

function createApprovalCard(titleText, detailText, approveLabel, cancelLabel, onDecision) {
  if (activeApprovalBox) {
    resolvePendingApprovalBox('Superseded');
  }
  const feed = $('feed');
  if (!feed) return;
  const emptyEl = $('agentStreamEmpty');
  if (emptyEl) emptyEl.hidden = true;

  const box = document.createElement('div');
  box.className = 'approval-box';

  const titleEl = document.createElement('strong');
  titleEl.textContent = titleText;
  box.appendChild(titleEl);

  if (detailText) {
    const detailEl = document.createElement('div');
    detailEl.className = 'tool-args-line';
    detailEl.textContent = detailText;
    box.appendChild(detailEl);
  }

  const actions = document.createElement('div');
  actions.className = 'approval-actions';

  const approveBtn = document.createElement('button');
  approveBtn.type = 'button';
  approveBtn.className = 'btn-primary btn-xs';
  approveBtn.textContent = approveLabel;

  const cancelBtn = document.createElement('button');
  cancelBtn.type = 'button';
  cancelBtn.className = 'btn-xs';
  cancelBtn.textContent = cancelLabel;

  const statusEl = document.createElement('div');
  statusEl.className = 'approval-status';
  statusEl.textContent = 'Awaiting decision...';

  const buttons = [approveBtn, cancelBtn];
  activeApprovalBox = { buttons, statusEl };

  async function handleClick(approved) {
    buttons.forEach((b) => { b.disabled = true; });
    statusEl.textContent = approved ? 'Submitting approval...' : 'Submitting denial...';
    try {
      await onDecision(approved);
      statusEl.textContent = approved ? 'Approved' : 'Denied';
    } catch (_err) {
      statusEl.textContent = 'Decision submission failed';
    }
    if (activeApprovalBox && activeApprovalBox.statusEl === statusEl) {
      activeApprovalBox = null;
    }
  }

  approveBtn.addEventListener('click', () => handleClick(true));
  cancelBtn.addEventListener('click', () => handleClick(false));

  actions.appendChild(approveBtn);
  actions.appendChild(cancelBtn);
  box.appendChild(actions);
  box.appendChild(statusEl);
  feed.appendChild(box);
  scrollAgentStreamToBottom();
}

function updateArtifactSurface() {
  const welcome = $('welcomeState');
  const gutter = $('lineGutter');
  const wrap = $('codeEditorWrap');
  const viewer = $('viewer');
  const toolbar = $('editorToolbar');
  const preview = $('artifactPreview');
  const toggleBtn = $('toggleRenderedViewBtn');

  const showWelcome = !activeFile && workspaceFiles.length === 0;
  const renderable = isRenderableFactoryArtifact(activeFile);
  const showRendered = !showWelcome && renderable && !showRawArtifact;

  if (welcome) welcome.hidden = !showWelcome;
  if (toolbar) toolbar.hidden = showWelcome;
  if (toggleBtn) {
    toggleBtn.hidden = showWelcome || !renderable;
    toggleBtn.textContent = showRawArtifact ? 'Rendered View' : 'Raw Markdown';
  }
  if (gutter) gutter.hidden = showWelcome || showRendered;
  if (wrap) wrap.hidden = showWelcome || showRendered;
  if (viewer) viewer.hidden = showWelcome || showRendered;

  if (preview) {
    if (showRendered && viewer) {
      if (isTraceabilityFile(activeFile)) {
        preview.innerHTML = renderTraceabilityHtml(viewer.value);
      } else if (isReviewFile(activeFile)) {
        preview.innerHTML = renderReviewFindingsHtml(viewer.value);
      }
      preview.hidden = false;
    } else {
      preview.hidden = true;
      preview.innerHTML = '';
    }
  }
}

function updateEditorChrome() {
  const viewer = $('viewer');
  const specBadge = $('specReadOnlyBadge');
  const unlockBtn = $('unlockTestBtn');
  const saveBtn = $('saveFileBtn');
  const editable = canEditFile(activeFile);

  if (viewer) viewer.readOnly = !editable;
  if (specBadge) specBadge.hidden = !isSpecFile(activeFile);
  if (unlockBtn) {
    const showUnlock = Boolean(activeFile && isTestFile(activeFile) && !isPipelineRunning);
    unlockBtn.hidden = !showUnlock;
    if (showUnlock) {
      unlockBtn.textContent = unlockedTestFiles.has(activeFile) ? 'Lock Test File' : 'Unlock Test File';
    }
  }
  if (saveBtn) {
    saveBtn.disabled = !editable || !isFileDirty(activeFile);
  }
  updateArtifactSurface();
  updateBreadcrumb(activeFile, activeWorkspaceName);
  updateLineGutter();
  renderSyntaxHighlight(activeFile);
  updateCursorStatus(activeFile);
  updatePreviewButtons();
  updateExportButton();
}

function syncTabsAndTree() {
  renderEditorTabs({
    openTabs,
    activeFile,
    unlockedTestFiles,
    isFileDirty,
    onSelect: loadFile,
    onClose: closeTab
  });
  renderFileTree({
    workspaceFiles,
    workspaceName: activeWorkspaceName,
    activeFile,
    unlockedTestFiles,
    collapsedFolders,
    isFileDirty,
    onSelect: loadFile
  });
}

async function refreshWorkspace(selectIfEmpty = false) {
  const res = await apiFetch('/api/workspace');
  if (!res.ok) return;
  const data = await res.json();
  if (data.workspace_path || data.workspace_name) {
    updateWorkspaceBadge(data.workspace_path, data.workspace_name);
  }
  workspaceFiles = data.files || [];
  const fileSet = new Set(workspaceFiles);

  Object.keys(savedContents).forEach((k) => {
    if (!fileSet.has(k)) delete savedContents[k];
  });
  Object.keys(draftBuffers).forEach((k) => {
    if (!fileSet.has(k)) delete draftBuffers[k];
  });
  openTabs = openTabs.filter((p) => fileSet.has(p));
  Array.from(unlockedTestFiles).forEach((p) => {
    if (!fileSet.has(p)) unlockedTestFiles.delete(p);
  });

  if (activeFile && !fileSet.has(activeFile)) {
    activeFile = openTabs.length ? openTabs[openTabs.length - 1] : null;
  }

  syncTabsAndTree();
  updatePreviewButtons();
  updateExportButton();

  // Never yank active tab when agents write files in the background
  if (!activeFile && workspaceFiles.length > 0 && (selectIfEmpty || openTabs.length === 0)) {
    const preferred = workspaceFiles.find((f) => !isSpecFile(f)) || workspaceFiles[0];
    await loadFile(preferred);
  } else if (activeFile && !isFileDirty(activeFile)) {
    await loadFile(activeFile);
  } else {
    updateEditorChrome();
  }
}

async function loadFile(path) {
  if (!openTabs.includes(path)) {
    openTabs.push(path);
  }
  if (activeFile !== path) {
    showRawArtifact = false;
  }
  activeFile = path;
  const viewer = $('viewer');
  const saveEl = $('saveStatus');
  if (saveEl) saveEl.textContent = '';
  if (!viewer) return;

  if (isFileDirty(path)) {
    viewer.value = draftBuffers[path];
    syncTabsAndTree();
    updateEditorChrome();
    return;
  }

  if (isDemoMode && demoReplayFiles && Object.prototype.hasOwnProperty.call(demoReplayFiles, path)) {
    savedContents[path] = demoReplayFiles[path];
    viewer.value = demoReplayFiles[path];
    syncTabsAndTree();
    updateEditorChrome();
    return;
  }

  const res = await apiFetch('/api/file?path=' + encodeURIComponent(path));
  if (!res.ok) return;
  const data = await res.json();
  savedContents[path] = data.content;
  viewer.value = data.content;
  syncTabsAndTree();
  updateEditorChrome();
}

async function closeTab(path) {
  if (isFileDirty(path)) {
    const confirmed = await showConfirmModal({
      title: 'Discard Unsaved Changes',
      message: `Discard unsaved changes in ${path}?`,
      confirmLabel: 'Discard',
      danger: true
    });
    if (!confirmed) {
      return;
    }
    delete draftBuffers[path];
  }
  const idx = openTabs.indexOf(path);
  if (idx !== -1) {
    openTabs.splice(idx, 1);
  }
  if (activeFile === path) {
    const next = openTabs[idx] || openTabs[idx - 1] || null;
    if (next) {
      await loadFile(next);
    } else {
      activeFile = null;
      showRawArtifact = false;
      const saveEl = $('saveStatus');
      const viewerEl = $('viewer');
      if (saveEl) saveEl.textContent = '';
      if (viewerEl) {
        viewerEl.value = workspaceFiles.length
          ? 'Select a file from Explorer to view or edit.'
          : '';
      }
      syncTabsAndTree();
      updateEditorChrome();
    }
  } else {
    syncTabsAndTree();
  }
}

function showSaveStatus(message, isError = false) {
  const el = $('saveStatus');
  if (!el) return;
  el.textContent = '';
  const span = document.createElement('span');
  span.className = isError ? 'err' : 'ok';
  span.textContent = message;
  el.appendChild(span);
}

async function saveFile(path) {
  if (!canEditFile(path)) return false;
  const viewer = $('viewer');
  const content = Object.prototype.hasOwnProperty.call(draftBuffers, path)
    ? draftBuffers[path]
    : (path === activeFile ? viewer.value : savedContents[path]);
  if (typeof content !== 'string') return false;

  try {
    const res = await apiFetch('/api/workspace/save', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path, content })
    });
    const data = await res.json();
    if (!res.ok) {
      showSaveStatus(data.detail || `Save failed (${res.status})`, true);
      return false;
    }
    savedContents[path] = content;
    delete draftBuffers[path];
    showSaveStatus(`Saved ${data.path || path}`, false);
    syncTabsAndTree();
    updateEditorChrome();
    return true;
  } catch (err) {
    showSaveStatus(`Save error: ${err && err.message ? err.message : String(err)}`, true);
    return false;
  }
}

async function saveActiveFile() {
  if (!activeFile) return false;
  return saveFile(activeFile);
}

async function ensureSavedBeforeRun() {
  const dirtyPaths = Object.keys(draftBuffers).filter((p) => isFileDirty(p));
  for (const p of dirtyPaths) {
    const ok = await saveFile(p);
    if (!ok) return false;
  }
  return true;
}

function onEditorInput() {
  const viewer = $('viewer');
  if (!viewer) return;
  updateLineGutter();
  renderSyntaxHighlight(activeFile);
  updateCursorStatus(activeFile);
  if (!canEditFile(activeFile)) return;
  const val = viewer.value;
  if (val === savedContents[activeFile]) {
    delete draftBuffers[activeFile];
  } else {
    draftBuffers[activeFile] = val;
  }
  const saveEl = $('saveStatus');
  if (saveEl) saveEl.textContent = '';
  syncTabsAndTree();
  updateEditorChrome();
}

async function refreshDiff() {
  const res = await apiFetch('/api/diff');
  if (!res.ok) return;
  const data = await res.json();
  renderDiff(data.diff);
}

async function createNewFile() {
  const input = $('newFileInput');
  const errEl = $('newFileError');
  if (!input || !errEl) return;
  const raw = input.value.trim().replace(/\\/g, '/');
  errEl.textContent = '';

  if (!raw || raw.startsWith('/') || raw.endsWith('/') || raw.includes('..')) {
    errEl.textContent = 'Enter a valid relative file path (no .. or leading/trailing /).';
    return;
  }
  if (raw.toLowerCase().startsWith('.factory/')) {
    errEl.textContent = 'Cannot create files inside read-only .factory/.';
    return;
  }
  const dotIdx = raw.lastIndexOf('.');
  const ext = dotIdx === -1 ? '' : raw.slice(dotIdx).toLowerCase();
  if (!ALLOWED_SAVE_EXTENSIONS.has(ext)) {
    errEl.textContent = `Extension '${ext || '(none)'}' is not allowed.`;
    return;
  }

  const res = await apiFetch('/api/workspace/save', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ path: raw, content: '' })
  });
  const data = await res.json();
  if (!res.ok) {
    errEl.textContent = data.detail || `Failed (${res.status})`;
    return;
  }

  const newRow = $('newFileRow');
  if (newRow) newRow.hidden = true;
  input.value = '';
  await refreshWorkspace(false);
  await loadFile(data.path || raw);
}

function clearEditorBuffers() {
  Object.keys(savedContents).forEach((k) => delete savedContents[k]);
  Object.keys(draftBuffers).forEach((k) => delete draftBuffers[k]);
}

async function undoLast() {
  const confirmed = await showConfirmModal({
    title: 'Undo Checkpoint',
    message: 'Roll back the workspace to the previous checkpoint?',
    confirmLabel: 'Roll Back'
  });
  if (!confirmed) {
    return;
  }
  const res = await apiFetch('/api/undo', { method: 'POST' });
  const data = await res.json();
  if (!res.ok) {
    addFeedText('Checkpoint Undo Failed:', data.detail || `HTTP ${res.status}`, 'err');
    ensureAgentDrawerVisible();
    return;
  }
  clearEditorBuffers();
  const saveEl = $('saveStatus');
  if (saveEl) saveEl.textContent = '';
  addFeedText('Checkpoint Undo:', data.message || 'Rolled back.');
  await refreshWorkspace(true);
  await refreshDiff();
}

async function resetWorkspace() {
  const confirmed = await showConfirmModal({
    title: 'Reset Workspace',
    message: 'Reset the workspace and delete all generated files?',
    confirmLabel: 'Reset Workspace',
    danger: true
  });
  if (!confirmed) {
    return;
  }
  const res = await apiFetch('/api/reset', { method: 'POST' });
  const data = await res.json();
  if (!res.ok) {
    addFeedText('Reset Failed:', data.detail || `HTTP ${res.status}`, 'err');
    ensureAgentDrawerVisible();
    return;
  }
  activeFile = null;
  openTabs = [];
  workspaceFiles = [];
  showRawArtifact = false;
  stage6Completed = false;
  unlockedTestFiles.clear();
  clearEditorBuffers();
  syncTabsAndTree();
  const saveEl = $('saveStatus');
  const viewerEl = $('viewer');
  const feedEl = $('feed');
  if (saveEl) saveEl.textContent = '';
  if (viewerEl) viewerEl.value = '';
  if (feedEl) feedEl.innerHTML = '';
  pendingToolPills = [];
  setSessionHeader('');
  resetStagePills(stageState);
  renderAgentTrace(null);
  setUiStatus('Ready', '');
  updateEditorChrome();
  renderDiff('No checkpoint diff available yet.');
  refreshAgenticStatus();
}

function startNewSessionView() {
  if (isPipelineRunning) return;
  const feedEl = $('feed');
  const promptEl = $('promptInput');
  if (feedEl) feedEl.innerHTML = '';
  pendingToolPills = [];
  setSessionHeader('');
  resetStagePills(stageState);
  renderAgentTrace(null);
  setUiStatus('Ready', '');
  if (promptEl) promptEl.focus();
}

async function submitApproval(approved) {
  if (!currentSessionId) return;
  await apiFetch('/api/factory/approve/' + currentSessionId, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ approved })
  });
}

async function stopFactory() {
  if (!currentSessionId) return;
  const stopBtn = $('stopBtn');
  if (stopBtn) {
    stopBtn.disabled = true;
    stopBtn.textContent = 'Stopping\u2026';
  }
  await apiFetch('/api/factory/stop/' + currentSessionId, { method: 'POST' });
}

function clearStaleSessionState(statusText = 'Ready') {
  if (activeEventSource) {
    activeEventSource.close();
    activeEventSource = null;
  }
  isPipelineRunning = false;
  currentSessionId = null;
  resolvePendingApprovalBox('Session expired');
  setUiStatus(statusText, '');
  updatePromptControls();
  updateAgenticControls();
  updateEditorChrome();
  document.title = BASE_TITLE;
}

async function handleFactoryEvent(data, { isDemoReplay = false } = {}) {
  if (typeof data.event_index === 'number') {
    lastEventIndex = data.event_index;
  }

  if (data.type === 'stage_start') {
    syncExecutionModeUi('pipeline');
    stageState.currentStageKey = data.stage_key;
    stageState.currentStageIndex = data.stage_index || 1;
    stageState.stageStepCounts[stageState.currentStageKey] = 0;
    const progressText = data.progress_text || STAGE_ACTIVE_LABELS[data.stage_key] || 'Working\u2026';
    if (stageState.stageStatusOverrides) {
      delete stageState.stageStatusOverrides[data.stage_key];
    }
    setStageState(data.stage_key, 'active', progressText, data.stage_index, stageState.completedStagesCount);
    setUiStatus(progressText, 'running');
    updateStageHeaderProgress(stageState);
    addFeedText(`[${data.stage_index}/${STAGE_KEYS.length}] ${data.stage_title}`, progressText, 'stage');
  } else if (data.type === 'tool_call') {
    const key = data.stage_key || stageState.currentStageKey;
    if (key) {
      stageState.stageStepCounts[key] = (stageState.stageStepCounts[key] || 0) + 1;
      updateStageHeaderProgress(stageState);
    }
    createToolPill(data, pendingToolPills);
  } else if (data.type === 'tool_result') {
    applyToolResultToPill(data, pendingToolPills);
    if (
      data.tool === 'write_file' ||
      data.tool === 'edit_file' ||
      data.tool === 'write_code' ||
      data.tool === 'write_artifact'
    ) {
      if (isDemoReplay && demoReplayFiles) {
        const targetPath = data.file_path;
        if (targetPath && Object.prototype.hasOwnProperty.call(demoReplayFiles, targetPath)) {
          if (!workspaceFiles.includes(targetPath)) {
            workspaceFiles.push(targetPath);
          }
          savedContents[targetPath] = demoReplayFiles[targetPath];
          syncTabsAndTree();
          if (!activeFile && !isSpecFile(targetPath)) {
            await loadFile(targetPath);
          } else {
            updateEditorChrome();
          }
        }
      } else {
        await refreshWorkspace(false);
        if (data.tool === 'write_artifact' || data.tool === 'edit_file' || data.tool === 'write_code') {
          await refreshAgenticStatus();
        }
      }
    }
  } else if (data.type === 'mode_transition') {
    setUiStatus(`Agentic (${data.to || 'execute'})\u2026`, 'running');
    addFeedText('Mode Transition:', `${data.from || ''} \u2192 ${data.to || ''} (${data.reason || ''})`, 'stage');
  } else if (data.type === 'task_started') {
    addFeedText('Task Started:', `${data.task_id || ''}: ${data.title || ''}`, 'stage');
  } else if (data.type === 'task_completed') {
    addFeedText('Task Completed:', `${data.task_id || ''}: ${data.title || ''}`, data.ok === false ? 'err' : 'pass');
    if (!isDemoReplay) {
      await refreshAgenticStatus();
    }
  } else if (data.type === 'task_replanned') {
    addFeedText('Task Replanned:', `${data.task_id || ''} (${data.source || 'llm'})`, 'stage');
  } else if (data.type === 'subagent_start') {
    addFeedText('Subagent Started:', `${data.role || 'subagent'}`, 'stage');
  } else if (data.type === 'subagent_done') {
    const written = Array.isArray(data.files_written) && data.files_written.length ? data.files_written.join(', ') : 'none';
    addFeedText('Subagent Complete:', `${data.role || 'subagent'} (files: ${written})`, 'pass');
  } else if (data.type === 'qa_feedback_loop_start') {
    const healMsg = data.detail || 'Tests failed \u2014 fixing code without touching tests\u2026';
    stageState.stageStatusOverrides = stageState.stageStatusOverrides || {};
    stageState.stageStatusOverrides.qa_debugger = healMsg;
    setStageState('qa_debugger', 'active', healMsg, 4, stageState.completedStagesCount);
    setUiStatus(healMsg, 'running');
    addFeedText('QA Repair Loop:', healMsg, 'stage');
  } else if (data.type === 'qa_feedback_loop_end') {
    addFeedText(
      'Repair Pass Complete:',
      data.developer_success ? 'Re-running test verification.' : 'Repair pass finished.',
      data.developer_success ? 'pass' : ''
    );
  } else if (data.type === 'code_review_fix_start') {
    const fixMsg = data.detail || 'Reviewer found an issue, fixing it\u2026';
    stageState.stageStatusOverrides = stageState.stageStatusOverrides || {};
    stageState.stageStatusOverrides.reviewer = fixMsg;
    setStageState('reviewer', 'active', fixMsg, 6, stageState.completedStagesCount);
    setUiStatus(fixMsg, 'running');
    addFeedText('Code Review Fix:', fixMsg, 'stage');
  } else if (data.type === 'code_review_fix_end') {
    addFeedText(
      'Review Fix Complete:',
      data.developer_success ? 'Re-running anti-cheat and test verification.' : 'Review fix pass finished.',
      data.developer_success ? 'pass' : ''
    );
  } else if (data.type === 'approval_required') {
    setUiStatus('Approval Needed', 'running');
    ensureAgentDrawerVisible();
    createApprovalCard(
      'QA Command Approval Required',
      String(data.command || ''),
      'Approve',
      'Deny',
      submitApproval
    );
  } else if (data.type === 'spec_approval_required') {
    setUiStatus('Spec Review', 'running');
    ensureAgentDrawerVisible();
    createApprovalCard(
      'Spec Review Checkpoint',
      'Review .factory/01_requirements.md, 02_architecture.md, and 03_tasks.md in Explorer.',
      'Approve',
      'Deny',
      submitApproval
    );
    if (!isDemoReplay) {
      await refreshWorkspace(false);
    }
  } else if (data.type === 'spec_approved') {
    resolvePendingApprovalBox('Approved');
    setUiStatus('Writing code and tests\u2026', 'running');
    addFeedText('Spec approved.', 'Continuing to Stage 3: Implementation.', 'pass');
  } else if (data.type === 'approval_timeout') {
    resolvePendingApprovalBox(`Timed out after ${data.timeout_sec || 300}s`);
    setUiStatus('Approval Timed Out', 'error');
    addFeedText(`Approval Timeout (${data.gate || 'gate'}):`, `No decision within ${data.timeout_sec || 300}s; cancelling.`, 'err');
  } else if (data.type === 'pipeline_stopping') {
    setUiStatus('Stopping\u2026', 'running');
    addFeedText('Stopping pipeline\u2026', 'Waiting for current step to finish cleanly.');
  } else if (data.type === 'pipeline_cancelled') {
    resolvePendingApprovalBox('Cancelled');
    setUiStatus('Cancelled', 'error');
    addFeedText('Pipeline Cancelled:', 'Execution stopped by user.', 'err');
  } else if (data.type === 'anti_cheat_violation') {
    addFeedText('Anti-Cheat Guardrail:', data.detail || 'Rolled back invalid test edits.', 'err');
  } else if (data.type === 'stage_end') {
    if (data.trace) {
      renderAgentTrace(data.trace);
    }
    stageState.completedStagesCount = Math.min(STAGE_KEYS.length, stageState.completedStagesCount + 1);
    const stageMetaText = formatStageMeta(data);
    if (data.skipped) {
      setStageState(data.stage_key, 'skipped', stageMetaText, data.stage_index, stageState.completedStagesCount);
      addFeedText(`${data.stage_title}:`, `SKIPPED (${data.summary || 'Reused Existing Spec'})`);
    } else {
      setStageState(
        data.stage_key,
        data.success ? 'pass' : 'fail',
        stageMetaText,
        data.stage_index,
        stageState.completedStagesCount
      );
      const tokText = formatTokens(data.total_tokens);
      if (data.success) {
        addFeedText(
          `${data.stage_title}:`,
          `Done (${data.steps_used} steps, ${tokText}, ${data.elapsed_sec}s)`,
          'pass'
        );
      } else {
        addFeedText(
          `${data.stage_title}:`,
          `FAILED (${data.steps_used} steps, ${tokText}, ${data.elapsed_sec}s)`,
          'err'
        );
      }
    }
    if (typeof data.stage_index === 'number') {
      setProgressBar(
        Math.round((data.stage_index / STAGE_KEYS.length) * 100),
        data.success || data.skipped ? 'running' : 'error'
      );
    }
    if (data.stage_key === 'reviewer' && (data.success || data.skipped)) {
      stage6Completed = true;
    }
    if (!isDemoReplay) {
      await refreshWorkspace(false);
    }
  } else if (data.type === 'pipeline_done') {
    if (data.trace) {
      renderAgentTrace(data.trace);
    }
    stage6Completed = true;
    setUiStatus(`Stage ${STAGE_KEYS.length}/${STAGE_KEYS.length} \u00b7 Done`, 'done');
    addFeedText(
      'Pipeline Complete!',
      `Total: ${data.total_steps} steps, ${data.total_tokens} tokens in ${data.total_elapsed_sec}s.`,
      'pass'
    );
    if (isDemoReplay && demoReplayFiles) {
      workspaceFiles = Object.keys(demoReplayFiles).sort();
      syncTabsAndTree();
      if (!activeFile && workspaceFiles.includes('password_checker.py')) {
        await loadFile('password_checker.py');
      }
      await refreshDiff();
    } else {
      await refreshWorkspace(false);
      await refreshDiff();
    }
  } else if (data.type === 'agentic_done') {
    if (data.trace) {
      renderAgentTrace(data.trace);
    }
    stage6Completed = true;
    setProgressBar(100, 'done');
    const doneLabel = data.status === 'awaiting_plan_approval' ? 'Plan Ready for Approval' : 'Agentic SDLC \u00b7 Done';
    setUiStatus(doneLabel, 'done');
    addFeedText(
      `Agentic SDLC (${data.status || 'completed'}):`,
      data.summary || `Total: ${data.steps_used || 0} steps, ${data.total_tokens || 0} tokens in ${data.elapsed_sec || 0}s.`,
      'pass'
    );
    if (!isDemoReplay) {
      await refreshWorkspace(false);
      await refreshDiff();
      await refreshAgenticStatus();
    }
  } else if (data.type === 'pipeline_error') {
    if (data.trace) {
      renderAgentTrace(data.trace);
    }
    resolvePendingApprovalBox('Pipeline Failed');
    setUiStatus('Pipeline Failed', 'error');
    addFeedText(`Failed at ${data.failed_stage}:`, formatFriendlyError(data.error), 'err');
  }
}

async function connectFactoryStream(sessionId, fromIndex = -1, retryAttempted = false) {
  if (activeEventSource) {
    activeEventSource.close();
    activeEventSource = null;
  }
  const streamToken = await getSessionToken(false);
  const url = `/api/factory/stream/${sessionId}?token=${encodeURIComponent(streamToken)}&last_index=${encodeURIComponent(fromIndex)}`;
  const es = new EventSource(url);
  activeEventSource = es;

  es.addEventListener('error', async () => {
    es.close();
    if (activeEventSource === es) activeEventSource = null;

    try {
      if (!retryAttempted) {
        await getSessionToken(true);
      }
      const activeRes = await apiFetch('/api/factory/active');
      if (activeRes.ok) {
        const activeData = await activeRes.json();
        if (activeData.active && activeData.session_id === sessionId && !retryAttempted) {
          await connectFactoryStream(sessionId, lastEventIndex, true);
          return;
        }
      }
    } catch (_err) {
      // Server unreachable or session gone; fall through to clean reset
    }
    clearStaleSessionState('Ready');
  });

  es.addEventListener('message', async (ev) => {
    const data = JSON.parse(ev.data);
    if (data.type === 'stream_close') {
      es.close();
      if (activeEventSource === es) activeEventSource = null;
      isPipelineRunning = false;
      currentSessionId = null;
      updatePromptControls();
      updateAgenticControls();
      updateEditorChrome();
      document.title = BASE_TITLE;
      return;
    }
    await handleFactoryEvent(data, { isDemoReplay: false });
  });
}

function clearDemoReplayTimers() {
  demoReplayTimers.forEach((id) => window.clearTimeout(id));
  demoReplayTimers = [];
}

async function playVerifiedDemoRun() {
  if (demoReplayRunning) return;
  const playBtn = $('playDemoReplayBtn');
  clearDemoReplayTimers();
  demoReplayRunning = true;
  if (playBtn) {
    playBtn.disabled = true;
    playBtn.textContent = 'Replaying\u2026';
  }

  try {
    const res = await apiFetch('/api/demo/replay');
    if (!res.ok) {
      addFeedText('Demo Replay Error:', formatFriendlyError(`HTTP ${res.status}`, res.status), 'err');
      demoReplayRunning = false;
      if (playBtn) {
        playBtn.disabled = false;
        playBtn.textContent = 'Play Verified Demo Run';
      }
      return;
    }
    const payload = await res.json();
    demoReplayFiles = payload.files || {};
    workspaceFiles = [];
    openTabs = [];
    activeFile = null;
    stage6Completed = false;
    clearEditorBuffers();
    syncTabsAndTree();

    const feedEl = $('feed');
    if (feedEl) feedEl.innerHTML = '';
    pendingToolPills = [];
    ensureAgentDrawerVisible();
    setSessionHeader(payload.prompt || 'Verified Demo Run');
    if (payload.prompt) {
      renderUserPromptCard(payload.prompt);
    }
    resetStagePills(stageState);
    setUiStatus('Replaying verified run\u2026', 'running');
    setProgressBar(5, 'running');
    updateEditorChrome();

    const events = Array.isArray(payload.events) ? payload.events : [];
    for (let i = 0; i < events.length; i += 1) {
      const ev = events[i];
      if (ev.type === 'stream_close') {
        break;
      }
      await handleFactoryEvent(ev, { isDemoReplay: true });
      await new Promise((resolve) => {
        const timerId = window.setTimeout(resolve, ev.type === 'stage_start' || ev.type === 'stage_end' ? 240 : 120);
        demoReplayTimers.push(timerId);
      });
    }
  } catch (err) {
    addFeedText('Demo Replay Error:', formatFriendlyError(err && err.message ? err.message : String(err)), 'err');
  } finally {
    demoReplayRunning = false;
    if (playBtn) {
      playBtn.disabled = false;
      playBtn.textContent = 'Replay Verified Demo Run';
    }
  }
}

async function reconnectActiveSession() {
  try {
    const res = await apiFetch('/api/factory/active');
    if (!res.ok) {
      clearStaleSessionState('Ready');
      return;
    }
    const data = await res.json();
    if (!data.active || !data.session_id) {
      clearStaleSessionState('Ready');
      return;
    }

    currentSessionId = data.session_id;
    lastEventIndex = -1;
    isPipelineRunning = true;
    const promptEl = $('promptInput');
    if (promptEl && !promptEl.value.trim() && data.prompt) {
      promptEl.value = data.prompt;
    }
    if (data.prompt) {
      setSessionHeader(data.prompt);
    }
    const feedEl = $('feed');
    if (feedEl) feedEl.innerHTML = '';
    pendingToolPills = [];
    resetStagePills(stageState);
    setUiStatus('Reconnecting\u2026', 'running');
    updatePromptControls();
    updateAgenticControls();
    updateEditorChrome();
    ensureAgentDrawerVisible();
    await connectFactoryStream(data.session_id, -1);
  } catch (_err) {
    clearStaleSessionState('Ready');
  }
}

async function startFactory(iterateOverride = null) {
  if (isDemoMode) {
    addFeedText('Public Demo Mode:', 'Demo mode is read-only. Click "Play Verified Demo Run" to replay a verified build.', 'err');
    return;
  }
  const promptEl = $('promptInput');
  if (!promptEl) return;
  const rawPrompt = promptEl.value;
  const prompt = rawPrompt.trim();
  if (!prompt || isPipelineRunning || isAgenticRunning) return;
  if (prompt.startsWith('/')) {
    await handleSlashCommand(prompt);
    return;
  }

  const modeEl = $('buildModeSelect');
  const modeVal = modeEl ? modeEl.value : 'new';
  const executionMode = getSelectedExecutionMode();
  const iterate = iterateOverride !== null ? Boolean(iterateOverride) : modeVal === 'iterate';
  const autoApproveEl = $('autoApprove');
  const pauseSpecEl = $('pauseAfterSpec');
  const autoApprove = Boolean(autoApproveEl && autoApproveEl.checked);
  const pauseAfterSpec = Boolean(pauseSpecEl && pauseSpecEl.checked) && !iterate;

  isPipelineRunning = true;
  stage6Completed = false;
  lastEventIndex = -1;
  const feedEl = $('feed');
  if (feedEl) feedEl.innerHTML = '';
  pendingToolPills = [];
  setSessionHeader(prompt);
  resetStagePills(stageState);
  syncExecutionModeUi(executionMode);
  setUiStatus(
    executionMode === 'agentic'
      ? (iterate ? 'Updating via Agentic SDLC\u2026' : 'Running Agentic SDLC\u2026')
      : (iterate ? 'Updating project\u2026' : 'Starting 6-stage pipeline\u2026'),
    'running'
  );
  setProgressBar(5, 'running');
  updatePromptControls();
  updateAgenticControls();
  updateEditorChrome();
  ensureAgentDrawerVisible();

  try {
    const res = await apiFetch('/api/factory/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        prompt,
        execution_mode: executionMode,
        auto_approve_tests: autoApprove,
        iterate,
        pause_after_spec: pauseAfterSpec
      })
    });

    if (!res.ok) {
      let detail = `Failed to start pipeline (HTTP ${res.status})`;
      try {
        const err = await res.json();
        if (err && err.detail) detail = err.detail;
      } catch (_parseErr) {
        // Keep HTTP fallback message
      }
      addFeedText('Error:', formatFriendlyError(detail, res.status), 'err');
      promptEl.value = rawPrompt;
      isPipelineRunning = false;
      setUiStatus('Error', 'error');
      updatePromptControls();
      updateAgenticControls();
      updateEditorChrome();
      return;
    }

    const payload = await res.json();
    const session_id = payload && payload.session_id;
    if (!session_id) {
      addFeedText('Error:', 'Server did not return a session ID.', 'err');
      promptEl.value = rawPrompt;
      isPipelineRunning = false;
      setUiStatus('Error', 'error');
      updatePromptControls();
      updateAgenticControls();
      updateEditorChrome();
      return;
    }
    currentSessionId = session_id;
    renderUserPromptCard(prompt);
    promptEl.value = '';
    updatePromptControls();
    await connectFactoryStream(session_id, -1);
  } catch (err) {
    addFeedText('Error:', formatFriendlyError(err && err.message ? err.message : 'Network error starting pipeline.'), 'err');
    promptEl.value = rawPrompt;
    isPipelineRunning = false;
    setUiStatus('Error', 'error');
    updatePromptControls();
    updateAgenticControls();
    updateEditorChrome();
  }
}

function closeExamplesMenu() {
  const menu = $('examplesMenu');
  const btn = $('examplesBtn');
  if (menu) menu.hidden = true;
  if (btn) btn.setAttribute('aria-expanded', 'false');
}

function toggleExplorer() {
  const sb = $('leftSidebar');
  const resizer = $('sidebarResizer');
  const btn = $('actExplorer');
  if (!sb) return;
  const collapsed = sb.classList.toggle('collapsed');
  if (resizer) resizer.hidden = collapsed;
  if (btn) {
    btn.classList.toggle('active', !collapsed);
    btn.setAttribute('aria-pressed', collapsed ? 'false' : 'true');
    btn.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
  }
}

function toggleBottomPanel() {
  const panel = $('bottomPanel');
  const resizer = $('bottomResizer');
  const btn = $('toggleBottomBtn');
  if (!panel) return;
  const collapsed = panel.classList.toggle('collapsed');
  if (resizer) resizer.hidden = collapsed;
  if (btn) {
    btn.classList.toggle('active', !collapsed);
    btn.setAttribute('aria-pressed', collapsed ? 'false' : 'true');
    btn.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
  }
}

function toggleRightDrawer(forceState = null) {
  const drawer = $('rightDrawer');
  const resizer = $('rightResizer');
  const btn = $('togglePromptDrawerBtn');
  if (!drawer) return;
  const collapsed = forceState === null
    ? drawer.classList.toggle('collapsed')
    : (drawer.classList.toggle('collapsed', forceState), forceState);
  if (resizer) resizer.hidden = collapsed;
  if (btn) {
    btn.classList.toggle('active', !collapsed);
    btn.setAttribute('aria-pressed', collapsed ? 'false' : 'true');
    btn.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
  }
}

function setupResizers() {
  const sidebarResizer = $('sidebarResizer');
  if (sidebarResizer) {
    let dragging = false;
    sidebarResizer.addEventListener('mousedown', (e) => {
      e.preventDefault();
      dragging = true;
      sidebarResizer.classList.add('dragging');
    });
    document.addEventListener('mousemove', (e) => {
      if (!dragging) return;
      const width = Math.min(420, Math.max(170, e.clientX));
      document.documentElement.style.setProperty('--sidebar-width', `${width}px`);
    });
    document.addEventListener('mouseup', () => {
      if (!dragging) return;
      dragging = false;
      sidebarResizer.classList.remove('dragging');
    });
    sidebarResizer.addEventListener('keydown', (e) => {
      const current = parseInt(getComputedStyle($('leftSidebar')).width, 10) || 220;
      if (e.key === 'ArrowLeft') {
        e.preventDefault();
        document.documentElement.style.setProperty('--sidebar-width', `${Math.max(170, current - 16)}px`);
      } else if (e.key === 'ArrowRight') {
        e.preventDefault();
        document.documentElement.style.setProperty('--sidebar-width', `${Math.min(420, current + 16)}px`);
      }
    });
  }

  const bottomResizer = $('bottomResizer');
  if (bottomResizer) {
    let dragging = false;
    bottomResizer.addEventListener('mousedown', (e) => {
      e.preventDefault();
      dragging = true;
      bottomResizer.classList.add('dragging');
    });
    document.addEventListener('mousemove', (e) => {
      if (!dragging) return;
      const maxH = Math.floor(window.innerHeight * 0.7);
      const height = Math.min(maxH, Math.max(120, window.innerHeight - 22 - e.clientY));
      document.documentElement.style.setProperty('--bottom-panel-height', `${height}px`);
    });
    document.addEventListener('mouseup', () => {
      if (!dragging) return;
      dragging = false;
      bottomResizer.classList.remove('dragging');
    });
    bottomResizer.addEventListener('keydown', (e) => {
      const current = parseInt(getComputedStyle($('bottomPanel')).height, 10) || 240;
      const maxH = Math.floor(window.innerHeight * 0.7);
      if (e.key === 'ArrowUp') {
        e.preventDefault();
        document.documentElement.style.setProperty('--bottom-panel-height', `${Math.min(maxH, current + 16)}px`);
      } else if (e.key === 'ArrowDown') {
        e.preventDefault();
        document.documentElement.style.setProperty('--bottom-panel-height', `${Math.max(120, current - 16)}px`);
      }
    });
  }

  const rightResizer = $('rightResizer');
  if (rightResizer) {
    let dragging = false;
    rightResizer.addEventListener('mousedown', (e) => {
      e.preventDefault();
      dragging = true;
      rightResizer.classList.add('dragging');
    });
    document.addEventListener('mousemove', (e) => {
      if (!dragging) return;
      const width = Math.min(620, Math.max(280, window.innerWidth - e.clientX));
      document.documentElement.style.setProperty('--right-drawer-width', `${width}px`);
    });
    document.addEventListener('mouseup', () => {
      if (!dragging) return;
      dragging = false;
      rightResizer.classList.remove('dragging');
    });
    rightResizer.addEventListener('keydown', (e) => {
      const current = parseInt(getComputedStyle($('rightDrawer')).width, 10) || 380;
      if (e.key === 'ArrowLeft') {
        e.preventDefault();
        document.documentElement.style.setProperty('--right-drawer-width', `${Math.min(620, current + 16)}px`);
      } else if (e.key === 'ArrowRight') {
        e.preventDefault();
        document.documentElement.style.setProperty('--right-drawer-width', `${Math.max(280, current - 16)}px`);
      }
    });
  }
}

function highlightRunButton() {
  const runBtn = $('runBtn');
  if (!runBtn) return;
  runBtn.classList.remove('pulse-highlight');
  void runBtn.offsetWidth;
  runBtn.classList.add('pulse-highlight');
  window.setTimeout(() => runBtn.classList.remove('pulse-highlight'), 2300);
}

function applyStarterPrompt(idx, autoStart = false) {
  const promptInput = $('promptInput');
  const modeSelect = $('buildModeSelect');
  if (!promptInput) return;
  if (idx >= 0 && idx < EXAMPLES.length) {
    promptInput.value = EXAMPLES[idx];
  }
  if (modeSelect) {
    modeSelect.value = 'new';
  }
  ensureAgentDrawerVisible();
  updatePromptControls();
  promptInput.focus();
  if (autoStart && promptInput.value.trim() && !isPipelineRunning && !isAgenticRunning) {
    startFactory(false);
  } else {
    highlightRunButton();
  }
}

const terminal = createTerminalController({
  getWorkspaceFiles: () => workspaceFiles,
  getActiveFile: () => activeFile,
  getPreviewHtmlFile,
  openWorkspacePreview,
  ensureSavedBeforeRun,
  switchBottomTab,
  refreshWorkspace,
  refreshDiff,
  ensureAgentDrawerVisible,
  clearEditorBuffers
});

function wireEventListeners() {
  on($('playDemoReplayBtn'), 'click', playVerifiedDemoRun);
  on($('undoBtn'), 'click', undoLast);
  on($('resetBtn'), 'click', resetWorkspace);
  on($('livePreviewBtn'), 'click', openWorkspacePreview);
  on($('openPreviewBtn'), 'click', openWorkspacePreview);
  on($('exportBranchBtn'), 'click', openExportBranchModal);
  on($('exportModalCancelBtn'), 'click', closeExportBranchModal);
  on($('exportBranchForm'), 'submit', submitExportBranch);
  on($('exportCreatePrCheckbox'), 'change', () => {
    const prBox = $('exportCreatePrCheckbox');
    const pushBox = $('exportPushCheckbox');
    if (prBox && prBox.checked && pushBox) {
      pushBox.checked = true;
    }
  });
  on($('exportBranchModal'), 'click', (e) => {
    if (e.target === $('exportBranchModal')) {
      closeExportBranchModal();
    }
  });

  on($('openFolderBtn'), 'click', openFolderPickerModal);
  on($('folderPickerCloseBtn'), 'click', closeFolderPickerModal);
  on($('folderPickerCancelBtn'), 'click', closeFolderPickerModal);
  on($('folderPickerModal'), 'click', (e) => {
    if (e.target === $('folderPickerModal')) {
      closeFolderPickerModal();
    }
  });
  on($('browseNativeFolderBtn'), 'click', handleNativeFolderPick);
  on($('folderUpBtn'), 'click', () => {
    if (currentBrowseParent !== null) {
      loadBrowseDirectory(currentBrowseParent);
    }
  });
  on($('folderGoBtn'), 'click', () => {
    const inp = $('folderPathInput');
    const val = (inp && inp.value.trim()) || '';
    loadBrowseDirectory(val);
  });
  on($('folderPathInput'), 'input', () => {
    const selectBtn = $('folderSelectPrimaryBtn');
    const inp = $('folderPathInput');
    if (selectBtn) {
      selectBtn.disabled = isFolderPickerBusy || !(inp && inp.value.trim());
    }
  });
  on($('folderPathInput'), 'keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      const inp = $('folderPathInput');
      const val = (inp && inp.value.trim()) || '';
      if (val) {
        loadBrowseDirectory(val);
      }
    }
  });
  on($('folderNewBtn'), 'click', () => {
    const row = $('folderNewRow');
    const inp = $('folderNewInput');
    if (!row) return;
    row.hidden = !row.hidden;
    if (!row.hidden && inp) {
      inp.focus();
    }
  });
  on($('folderNewCreateBtn'), 'click', handleCreateSubfolder);
  on($('folderNewCancelBtn'), 'click', () => {
    const row = $('folderNewRow');
    const inp = $('folderNewInput');
    if (row) row.hidden = true;
    if (inp) inp.value = '';
  });
  on($('folderNewInput'), 'keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      handleCreateSubfolder();
    } else if (e.key === 'Escape') {
      const row = $('folderNewRow');
      if (row) row.hidden = true;
    }
  });
  on($('folderSelectPrimaryBtn'), 'click', () => handleSelectWorkspaceFolder(null));
  on($('executionEngineSelect'), 'change', () => syncExecutionModeUi());
  on($('agenticPlanBtn'), 'click', () => startAgenticRun('plan_only'));
  on($('agenticApprovePlanBtn'), 'click', handleApproveAgenticPlan);
  on($('agenticAutoBtn'), 'click', () => startAgenticRun('auto'));
  on($('rewindTaskBtn'), 'click', handleRewindTaskCheckpoint);
  on($('kgBadge'), 'click', openKgModal);
  on($('kgModalCloseBtn'), 'click', closeKgModal);
  on($('kgRefreshBtn'), 'click', openKgModal);
  on($('kgFileSelect'), 'change', (e) => loadKgBlastRadius(e.target.value));
  on($('kgModal'), 'click', (e) => {
    if (e.target === $('kgModal')) {
      closeKgModal();
    }
  });

  on($('actExplorer'), 'click', toggleExplorer);
  on($('toggleBottomBtn'), 'click', toggleBottomPanel);
  on($('togglePromptDrawerBtn'), 'click', () => toggleRightDrawer(null));
  on($('rightDrawerCloseBtn'), 'click', () => toggleRightDrawer(true));
  on($('newSessionBtn'), 'click', startNewSessionView);

  on($('newFileBtn'), 'click', () => {
    const row = $('newFileRow');
    const errEl = $('newFileError');
    const inp = $('newFileInput');
    if (!row) return;
    row.hidden = !row.hidden;
    if (errEl) errEl.textContent = '';
    if (!row.hidden && inp) inp.focus();
  });
  on($('newFileConfirmBtn'), 'click', createNewFile);
  on($('newFileCancelBtn'), 'click', () => {
    const row = $('newFileRow');
    const inp = $('newFileInput');
    const errEl = $('newFileError');
    if (row) row.hidden = true;
    if (inp) inp.value = '';
    if (errEl) errEl.textContent = '';
  });
  on($('newFileInput'), 'keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      createNewFile();
    } else if (e.key === 'Escape') {
      const row = $('newFileRow');
      if (row) row.hidden = true;
    }
  });

  on($('toggleRenderedViewBtn'), 'click', () => {
    showRawArtifact = !showRawArtifact;
    updateEditorChrome();
  });

  on($('unlockTestBtn'), 'click', () => {
    if (!activeFile || !isTestFile(activeFile)) return;
    if (unlockedTestFiles.has(activeFile)) {
      unlockedTestFiles.delete(activeFile);
    } else {
      unlockedTestFiles.add(activeFile);
    }
    updateEditorChrome();
  });
  on($('saveFileBtn'), 'click', saveActiveFile);

  const viewer = $('viewer');
  if (viewer) {
    on(viewer, 'input', onEditorInput);
    on(viewer, 'click', () => updateCursorStatus(activeFile));
    on(viewer, 'keyup', () => updateCursorStatus(activeFile));
    on(viewer, 'scroll', () => {
      const gutter = $('lineGutter');
      const hl = $('highlightLayer');
      if (gutter) gutter.scrollTop = viewer.scrollTop;
      if (hl) {
        hl.scrollTop = viewer.scrollTop;
        hl.scrollLeft = viewer.scrollLeft;
      }
    });
    on(viewer, 'keydown', (e) => {
      if (e.key === 'Tab' && !viewer.readOnly) {
        e.preventDefault();
        const start = viewer.selectionStart;
        const end = viewer.selectionEnd;
        viewer.value = viewer.value.slice(0, start) + '    ' + viewer.value.slice(end);
        viewer.selectionStart = viewer.selectionEnd = start + 4;
        onEditorInput();
      }
    });
  }

  on($('tabTerminal'), 'click', () => switchBottomTab('terminal'));
  on($('tabDiff'), 'click', () => {
    switchBottomTab('diff');
    refreshDiff();
  });
  on($('diffRefreshBtn'), 'click', refreshDiff);

  on($('runTestsBtn'), 'click', terminal.runTestsInTerminal);
  on($('runAppBtn'), 'click', terminal.runDetectedApp);
  on($('termStopBtn'), 'click', terminal.stopTerminalProcess);
  on($('termClearBtn'), 'click', terminal.clearTerminal);
  on($('askAiFixBtn'), 'click', terminal.askAiToFix);
  on($('cmdRunBtn'), 'click', () => terminal.runWorkspaceCommand());
  on($('cmdInput'), 'keydown', (e) => {
    if (e.key === 'Enter') terminal.runWorkspaceCommand();
  });
  on($('termStdinInput'), 'keydown', terminal.handleStdinKeydown);

  const promptInput = $('promptInput');
  const modeSelect = $('buildModeSelect');
  if (promptInput) {
    on(promptInput, 'input', () => {
      updatePromptControls();
      updateSlashAutocomplete();
    });
    on(promptInput, 'keydown', (e) => {
      const val = (promptInput.value || '').trim();
      if (e.key === 'Tab' && val.startsWith('/')) {
        const firstBtn = document.querySelector('#slashMenu .slash-menu-item');
        if (firstBtn && !$('slashMenu').hidden) {
          e.preventDefault();
          firstBtn.click();
          return;
        }
      }
      if (e.key === 'Escape') {
        closeSlashMenu();
      }
      if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
        e.preventDefault();
        if (val && !isPipelineRunning && !isAgenticRunning) {
          if (val.startsWith('/')) {
            handleSlashCommand(val);
            return;
          }
          if (e.shiftKey) {
            if (modeSelect) modeSelect.value = 'iterate';
            startFactory(true);
          } else {
            const iterate = Boolean(modeSelect && modeSelect.value === 'iterate');
            startFactory(iterate);
          }
        }
      } else if (e.key === 'Enter' && !e.shiftKey && val.startsWith('/')) {
        e.preventDefault();
        if (!isPipelineRunning && !isAgenticRunning) {
          handleSlashCommand(val);
        }
      }
    });
  }

  on($('examplesBtn'), 'click', (e) => {
    e.stopPropagation();
    const menu = $('examplesMenu');
    const btn = $('examplesBtn');
    if (!menu || !btn) return;
    const willOpen = menu.hidden;
    menu.hidden = !willOpen;
    btn.setAttribute('aria-expanded', willOpen ? 'true' : 'false');
  });
  document.querySelectorAll('#examplesMenu button[data-example]').forEach((btn) => {
    on(btn, 'click', () => {
      const idx = parseInt(btn.dataset.example, 10);
      applyStarterPrompt(idx, false);
      closeExamplesMenu();
    });
  });
  on($('clearPromptBtn'), 'click', () => {
    if (promptInput) promptInput.value = '';
    closeExamplesMenu();
    updatePromptControls();
    if (promptInput) promptInput.focus();
  });
  on($('runBtn'), 'click', () => {
    const iterate = Boolean(modeSelect && modeSelect.value === 'iterate');
    startFactory(iterate);
  });
  on($('stopBtn'), 'click', stopFactory);

  document.querySelectorAll('[data-welcome-example]').forEach((btn) => {
    on(btn, 'click', () => {
      const idx = parseInt(btn.dataset.welcomeExample, 10);
      applyStarterPrompt(idx, false);
    });
    on(btn, 'dblclick', () => {
      const idx = parseInt(btn.dataset.welcomeExample, 10);
      applyStarterPrompt(idx, true);
    });
  });

  document.addEventListener('click', (e) => {
    const dropdown = $('examplesDropdown');
    if (dropdown && !dropdown.contains(e.target)) {
      closeExamplesMenu();
    }
    const composerBox = document.querySelector('.composer-box');
    if (composerBox && !composerBox.contains(e.target)) {
      closeSlashMenu();
    }
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      closeExamplesMenu();
      closeExportBranchModal();
      closeFolderPickerModal();
      closeKgModal();
    } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') {
      if (canEditFile(activeFile)) {
        e.preventDefault();
        saveActiveFile();
      }
    } else if ((e.ctrlKey || e.metaKey) && e.key === '`') {
      e.preventDefault();
      toggleBottomPanel();
    }
  });

  setupResizers();
}

async function initApp() {
  wireEventListeners();
  syncExecutionModeUi();
  updatePromptControls();
  updateEditorChrome();
  await refreshHealth();
  await refreshAgenticStatus();
  if (!isDemoMode) {
    refreshWorkspace(true);
    refreshDiff();
    await reconnectActiveSession();
  }
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', initApp);
} else {
  initApp();
}
