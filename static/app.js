import { apiFetch, exportWorkspaceBranch, getSessionToken } from './js/api.js';
import {
  BASE_TITLE,
  STAGE_KEYS,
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

const stageState = {
  currentStageKey: null,
  currentStageIndex: 0,
  completedStagesCount: 0,
  stageStepCounts: {}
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
  if (!path || isSpecFile(path) || isPipelineRunning) return false;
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
  const canExport = hasFiles && !isPipelineRunning;
  const highlighted = canExport && stage6Completed;
  btn.disabled = !canExport;
  btn.classList.toggle('ready', highlighted);
  if (!hasFiles) {
    btn.title = 'Export Branch / PR activates once workspace files exist';
  } else if (isPipelineRunning) {
    btn.title = 'Wait for the active pipeline run to finish before exporting';
  } else if (highlighted) {
    btn.title = 'Stage 6 complete — export verified build to a Git branch or GitHub PR';
  } else {
    btn.title = 'Export workspace files to a Git branch or GitHub PR';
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

function updatePromptControls() {
  const promptEl = $('promptInput');
  const runBtn = $('runBtn');
  const stopBtn = $('stopBtn');
  const modeEl = $('buildModeSelect');
  const hasPrompt = Boolean(promptEl && promptEl.value.trim());
  if (runBtn) {
    runBtn.hidden = isPipelineRunning;
    runBtn.disabled = isPipelineRunning || !hasPrompt;
  }
  if (modeEl) {
    modeEl.disabled = isPipelineRunning;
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
  autoResizePrompt();
}

async function refreshHealth() {
  try {
    const res = await apiFetch('/api/health');
    if (!res.ok) return;
    const data = await res.json();
    const apiEl = $('healthApiKey');
    const gitEl = $('healthGit');
    if (apiEl) {
      apiEl.textContent = data.api_key_configured ? 'API Key \u2713' : 'API Key Missing';
      apiEl.className = 'health-pill ' + (data.api_key_configured ? 'ok' : 'warn');
    }
    if (gitEl) {
      gitEl.textContent = data.git_available ? 'Git \u2713' : 'Git Missing';
      gitEl.className = 'health-pill ' + (data.git_available ? 'ok' : 'warn');
    }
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
  updateBreadcrumb(activeFile);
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
  setUiStatus('Ready', '');
  updateEditorChrome();
  renderDiff('No checkpoint diff available yet.');
}

function startNewSessionView() {
  if (isPipelineRunning) return;
  const feedEl = $('feed');
  const promptEl = $('promptInput');
  if (feedEl) feedEl.innerHTML = '';
  pendingToolPills = [];
  setSessionHeader('');
  resetStagePills(stageState);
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
  updateEditorChrome();
  document.title = BASE_TITLE;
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
    if (typeof data.event_index === 'number') {
      lastEventIndex = data.event_index;
    }

    if (data.type === 'stage_start') {
      stageState.currentStageKey = data.stage_key;
      stageState.currentStageIndex = data.stage_index || 1;
      stageState.stageStepCounts[stageState.currentStageKey] = 0;
      setStageState(data.stage_key, 'active', 'Running\u2026', data.stage_index, stageState.completedStagesCount);
      updateStageHeaderProgress(stageState);
      addFeedText(`[${data.stage_index}/${STAGE_KEYS.length}] ${data.stage_title}`, '', 'stage');
    } else if (data.type === 'tool_call') {
      const key = data.stage_key || stageState.currentStageKey;
      if (key) {
        stageState.stageStepCounts[key] = (stageState.stageStepCounts[key] || 0) + 1;
        updateStageHeaderProgress(stageState);
      }
      createToolPill(data, pendingToolPills);
    } else if (data.type === 'tool_result') {
      applyToolResultToPill(data, pendingToolPills);
      if (data.tool === 'write_file' || data.tool === 'edit_file') {
        await refreshWorkspace(false);
      }
    } else if (data.type === 'qa_feedback_loop_start') {
      addFeedText('QA Repair Loop:', data.detail || 'Invoking bounded Developer repair pass.', 'stage');
    } else if (data.type === 'qa_feedback_loop_end') {
      addFeedText(
        'Repair Pass Complete:',
        data.developer_success ? 'Re-running test verification.' : 'Repair pass finished.',
        data.developer_success ? 'pass' : ''
      );
    } else if (data.type === 'code_review_fix_start') {
      addFeedText('Code Review Fix:', data.detail || 'Invoking bounded Developer fix pass.', 'stage');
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
      await refreshWorkspace(false);
    } else if (data.type === 'spec_approved') {
      resolvePendingApprovalBox('Approved');
      setUiStatus('Running Pipeline...', 'running');
      addFeedText('Spec approved.', 'Continuing to Stage 3: Implementation.', 'pass');
    } else if (data.type === 'approval_timeout') {
      resolvePendingApprovalBox(`Timed out after ${data.timeout_sec || 300}s`);
      setUiStatus('Approval Timed Out', 'error');
      addFeedText(`Approval Timeout (${data.gate || 'gate'}):`, `No decision within ${data.timeout_sec || 300}s; cancelling.`, 'err');
    } else if (data.type === 'pipeline_stopping') {
      setUiStatus('Stopping...', 'running');
      addFeedText('Stopping pipeline...', 'Waiting for current step to finish cleanly.');
    } else if (data.type === 'pipeline_cancelled') {
      resolvePendingApprovalBox('Cancelled');
      setUiStatus('Cancelled', 'error');
      addFeedText('Pipeline Cancelled:', 'Execution stopped by user.', 'err');
    } else if (data.type === 'anti_cheat_violation') {
      addFeedText('Anti-Cheat Guardrail:', data.detail || 'Rolled back invalid test edits.', 'err');
    } else if (data.type === 'stage_end') {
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
      await refreshWorkspace(false);
    } else if (data.type === 'pipeline_done') {
      stage6Completed = true;
      setUiStatus(`Stage ${STAGE_KEYS.length}/${STAGE_KEYS.length} \u00b7 Done`, 'done');
      addFeedText(
        'Pipeline Complete!',
        `Total: ${data.total_steps} steps, ${data.total_tokens} tokens in ${data.total_elapsed_sec}s.`,
        'pass'
      );
      await refreshWorkspace(false);
      await refreshDiff();
    } else if (data.type === 'pipeline_error') {
      resolvePendingApprovalBox('Pipeline Failed');
      setUiStatus('Pipeline Failed', 'error');
      addFeedText(`Failed at ${data.failed_stage}:`, String(data.error || ''), 'err');
    } else if (data.type === 'stream_close') {
      es.close();
      if (activeEventSource === es) activeEventSource = null;
      isPipelineRunning = false;
      currentSessionId = null;
      updatePromptControls();
      updateEditorChrome();
      document.title = BASE_TITLE;
    }
  });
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
    setUiStatus('Running Pipeline...', 'running');
    updatePromptControls();
    updateEditorChrome();
    ensureAgentDrawerVisible();
    await connectFactoryStream(data.session_id, -1);
  } catch (_err) {
    clearStaleSessionState('Ready');
  }
}

async function startFactory(iterateOverride = null) {
  const promptEl = $('promptInput');
  if (!promptEl) return;
  const rawPrompt = promptEl.value;
  const prompt = rawPrompt.trim();
  if (!prompt || isPipelineRunning) return;

  const modeEl = $('buildModeSelect');
  const modeVal = modeEl ? modeEl.value : 'new';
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
  setUiStatus(iterate ? 'Iterating Pipeline...' : 'Running Pipeline...', 'running');
  setProgressBar(5, 'running');
  updatePromptControls();
  updateEditorChrome();
  ensureAgentDrawerVisible();

  try {
    const res = await apiFetch('/api/factory/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        prompt,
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
      addFeedText('Error:', detail, 'err');
      promptEl.value = rawPrompt;
      isPipelineRunning = false;
      setUiStatus('Error', 'error');
      updatePromptControls();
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
      updateEditorChrome();
      return;
    }
    currentSessionId = session_id;
    renderUserPromptCard(prompt);
    promptEl.value = '';
    updatePromptControls();
    await connectFactoryStream(session_id, -1);
  } catch (err) {
    addFeedText('Error:', err && err.message ? err.message : 'Network error starting pipeline.', 'err');
    promptEl.value = rawPrompt;
    isPipelineRunning = false;
    setUiStatus('Error', 'error');
    updatePromptControls();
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
  if (autoStart && promptInput.value.trim() && !isPipelineRunning) {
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
    on(promptInput, 'input', updatePromptControls);
    on(promptInput, 'keydown', (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
        e.preventDefault();
        if (promptInput.value.trim() && !isPipelineRunning) {
          if (e.shiftKey) {
            if (modeSelect) modeSelect.value = 'iterate';
            startFactory(true);
          } else {
            const iterate = Boolean(modeSelect && modeSelect.value === 'iterate');
            startFactory(iterate);
          }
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
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      closeExamplesMenu();
      closeExportBranchModal();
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

function initApp() {
  wireEventListeners();
  updatePromptControls();
  updateEditorChrome();
  refreshHealth();
  refreshWorkspace(true);
  refreshDiff();
  reconnectActiveSession();
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', initApp);
} else {
  initApp();
}
