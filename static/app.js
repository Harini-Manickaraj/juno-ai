'use strict';

(function () {
  const BASE_TITLE = 'Juno AI — Agentic SDLC Workbench';
  const ALLOWED_SAVE_EXTENSIONS = new Set(['.py', '.html', '.css', '.js', '.md', '.json', '.csv', '.txt']);
  const STAGE_KEYS = ['analyst', 'architect', 'developer', 'qa_debugger', 'writer'];
  const EXAMPLES = [
    'Build a Python password strength checker module password_checker.py with check_strength(password) returning score (0-4), label (weak/fair/good/strong), and feedback list, plus unit tests.',
    'Build a JSON-backed Task Manager module task_store.py supporting add_task, complete_task, delete_task, and list_tasks(status=None), plus comprehensive unit tests.',
    'Build a CSV sales analytics utility csv_stats.py that parses transaction rows, filters invalid records, computes revenue summaries, and includes unit tests.',
    'Build an interactive CLI arithmetic calculator arithmetic.py that prompts the user with input() for two numbers and an operation (+, -, *, /), handles division by zero cleanly, and includes unit tests.'
  ];

  let activeFile = null;
  let openTabs = [];
  let workspaceFiles = [];
  let currentSessionId = null;
  let activeEventSource = null;
  let lastEventIndex = -1;
  let isPipelineRunning = false;
  let activityCount = 0;
  let activeBottomTab = 'terminal';
  let activeApprovalBox = null;

  let termWs = null;
  let termRunning = false;
  let termBuffer = '';
  let lastTestOutput = '';
  let historyIdx = 0;
  const stdinHistory = [];

  const savedContents = {};
  const draftBuffers = {};
  const collapsedFolders = {};
  const unlockedTestFiles = new Set();

  let sessionToken = '';

  function readMetaToken() {
    const meta = document.querySelector('meta[name="aivar-session-token"]');
    if (meta && meta.content) return meta.content;
    if (typeof window.__AIVAR_SESSION_TOKEN__ === 'string') return window.__AIVAR_SESSION_TOKEN__;
    return '';
  }

  async function getSessionToken(forceRefresh = false) {
    if (forceRefresh) {
      sessionToken = '';
    } else if (!sessionToken) {
      sessionToken = readMetaToken();
    }
    if (sessionToken) return sessionToken;
    const res = await fetch('/', { cache: 'no-store' });
    if (res.ok) {
      const htmlText = await res.text();
      let fresh = '';
      try {
        const doc = new DOMParser().parseFromString(htmlText, 'text/html');
        const parsedMeta = doc.querySelector('meta[name="aivar-session-token"]');
        if (parsedMeta && parsedMeta.content) {
          fresh = parsedMeta.content;
        }
      } catch (_err) {
        const m = htmlText.match(/<meta\s+name=["']aivar-session-token["']\s+content=["']([^"']+)["']/i);
        if (m) fresh = m[1];
      }
      if (fresh) {
        sessionToken = fresh;
        const meta = document.querySelector('meta[name="aivar-session-token"]');
        if (meta) {
          meta.content = sessionToken;
        }
      }
    }
    return sessionToken;
  }

  async function apiFetch(url, options = {}) {
    const token = await getSessionToken(false);
    const headers = new Headers(options.headers || {});
    if (token) {
      headers.set('X-AIVAR-Token', token);
    }
    const res = await fetch(url, { ...options, headers });
    if (res.status === 403 && !options._retriedToken) {
      try {
        const body = await res.clone().json();
        const detail = String((body && body.detail) || '').toLowerCase();
        if (detail.includes('session token')) {
          const fresh = await getSessionToken(true);
          if (fresh) {
            const retryHeaders = new Headers(options.headers || {});
            retryHeaders.set('X-AIVAR-Token', fresh);
            return fetch(url, { ...options, headers: retryHeaders, _retriedToken: true });
          }
        }
      } catch (_err) {
        // Non-JSON 403; return original response
      }
    }
    return res;
  }

  function $(id) {
    return document.getElementById(id);
  }

  function isSpecFile(path) {
    return Boolean(path && path.toLowerCase().startsWith('.factory/'));
  }

  function isTestFile(path) {
    if (!path || isSpecFile(path)) return false;
    const base = path.split('/').pop().toLowerCase();
    return base.startsWith('test_') && base.endsWith('.py');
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

  function setStatus(text, cls = '') {
    const badge = $('statusBadge');
    const barState = $('statusBarState');
    if (badge) {
      badge.textContent = text;
      badge.className = 'badge' + (cls ? ' ' + cls : '');
    }
    if (barState) {
      barState.textContent = text;
    }
    document.title = isPipelineRunning ? `[Running] ${BASE_TITLE}` : BASE_TITLE;
  }

  function setStageState(stageKey, stateClass, metaText, stageIndex) {
    const pill = $('pill-' + stageKey);
    if (pill) {
      pill.className = 'stage-pill' + (stateClass ? ' ' + stateClass : '');
      const meta = pill.querySelector('.stage-meta');
      if (meta) meta.textContent = metaText;
    }
    if (typeof stageIndex === 'number') {
      const stageBar = $('statusBarStage');
      if (stageBar) stageBar.textContent = `Stage ${stageIndex}/5`;
    }
  }

  function resetStagePills() {
    STAGE_KEYS.forEach((key) => setStageState(key, '', 'Pending'));
    const stageBar = $('statusBarStage');
    if (stageBar) stageBar.textContent = 'Stage 0/5';
  }

  function updatePromptControls() {
    const promptEl = $('promptInput');
    const runBtn = $('runBtn');
    const iterateBtn = $('iterateBtn');
    const stopBtn = $('stopBtn');
    const welcomeRunBtn = $('welcomeRunBtn');
    const hasPrompt = Boolean(promptEl && promptEl.value.trim());
    if (runBtn) runBtn.disabled = isPipelineRunning || !hasPrompt;
    if (iterateBtn) iterateBtn.disabled = isPipelineRunning || !hasPrompt;
    if (welcomeRunBtn) welcomeRunBtn.disabled = isPipelineRunning;
    if (stopBtn) {
      stopBtn.hidden = !isPipelineRunning;
      if (!isPipelineRunning) {
        stopBtn.disabled = true;
        stopBtn.textContent = 'Stop';
      } else {
        stopBtn.disabled = false;
      }
    }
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

  function updateActivityBadge() {
    const badge = $('activityCountBadge');
    if (!badge) return;
    if (activityCount > 0 && activeBottomTab !== 'activity') {
      badge.textContent = String(activityCount);
      badge.hidden = false;
    } else {
      badge.hidden = true;
    }
  }

  function switchBottomTab(tabName) {
    activeBottomTab = tabName;
    const mapping = [
      { key: 'terminal', tab: $('tabTerminal'), panel: $('panelTerminal') },
      { key: 'activity', tab: $('tabActivity'), panel: $('panelActivity') },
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
    if (tabName === 'activity') {
      activityCount = 0;
    }
    updateActivityBadge();
  }

  function setActivitySelection(key) {
    document.querySelectorAll('.activity-btn').forEach((btn) => {
      const isActive = btn.dataset.activity === key;
      btn.classList.toggle('active', isActive);
      btn.setAttribute('aria-pressed', isActive ? 'true' : 'false');
    });
  }

  function appendFeedNode(node, cls = '') {
    const feed = $('feed');
    if (!feed) return;
    const card = document.createElement('div');
    card.className = 'event-card' + (cls ? ' ' + cls : '');
    card.appendChild(node);
    feed.appendChild(card);
    feed.scrollTop = feed.scrollHeight;
    if (activeBottomTab !== 'activity') {
      activityCount += 1;
      updateActivityBadge();
    }
  }

  function addFeedText(title, bodyText = '', cls = '') {
    const wrap = document.createElement('div');
    const strong = document.createElement('strong');
    strong.textContent = title;
    wrap.appendChild(strong);
    if (bodyText) {
      wrap.appendChild(document.createTextNode(' ' + bodyText));
    }
    appendFeedNode(wrap, cls);
  }

  function summarizeToolArgs(args) {
    if (!args || typeof args !== 'object') return '';
    const parts = [];
    Object.entries(args).forEach(([k, v]) => {
      if (k === 'content' || k === 'new_str' || k === 'old_str') {
        const s = String(v);
        parts.push(`${k}=(${s.length} chars)`);
      } else {
        parts.push(`${k}=${String(v)}`);
      }
    });
    return parts.join(', ');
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
      statusEl.textContent = approved ? 'Submitting approval...' : 'Submitting cancellation...';
      try {
        await onDecision(approved);
        statusEl.textContent = approved ? 'Approved' : 'Cancelled';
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
    appendFeedNode(box);
  }

  function getFileIconInfo(path) {
    if (isSpecFile(path)) return { badge: '\uD83D\uDD12', cls: 'spec' };
    const base = path.split('/').pop().toLowerCase();
    if (base.startsWith('test_') && base.endsWith('.py')) return { badge: 'TST', cls: 'test' };
    if (base.endsWith('.py')) return { badge: 'PY', cls: 'py' };
    if (base.endsWith('.md')) return { badge: 'MD', cls: 'md' };
    if (base.endsWith('.html') || base.endsWith('.htm')) return { badge: 'HTM', cls: 'html' };
    if (base.endsWith('.css')) return { badge: 'CSS', cls: 'js' };
    if (base.endsWith('.js')) return { badge: 'JS', cls: 'js' };
    if (base.endsWith('.json')) return { badge: '{}', cls: 'json' };
    return { badge: 'TXT', cls: '' };
  }

  function updateLineGutter() {
    const viewer = $('viewer');
    const gutter = $('lineGutter');
    if (!viewer || !gutter) return;
    const count = Math.max(1, viewer.value.split('\n').length);
    const lines = new Array(count);
    for (let i = 0; i < count; i += 1) {
      lines[i] = String(i + 1);
    }
    gutter.textContent = lines.join('\n');
    gutter.scrollTop = viewer.scrollTop;
  }

  function updateBreadcrumb() {
    const el = $('editorBreadcrumb');
    if (!el) return;
    el.innerHTML = '';
    const rootSpan = document.createElement('span');
    rootSpan.className = 'crumb-muted';
    rootSpan.textContent = 'workspace';
    el.appendChild(rootSpan);

    if (!activeFile) {
      const emptySpan = document.createElement('span');
      emptySpan.className = 'crumb-muted';
      emptySpan.textContent = ' / No file selected';
      el.appendChild(emptySpan);
      return;
    }

    activeFile.split('/').forEach((part, idx, arr) => {
      el.appendChild(document.createTextNode(' / '));
      if (idx === arr.length - 1) {
        const strong = document.createElement('strong');
        strong.textContent = part;
        el.appendChild(strong);
      } else {
        const seg = document.createElement('span');
        seg.className = 'crumb-muted';
        seg.textContent = part;
        el.appendChild(seg);
      }
    });
  }

  function updateWelcomeState() {
    const welcome = $('welcomeState');
    const gutter = $('lineGutter');
    const viewer = $('viewer');
    const toolbar = $('editorToolbar');
    const showWelcome = !activeFile && workspaceFiles.length === 0;
    if (welcome) welcome.hidden = !showWelcome;
    if (gutter) gutter.hidden = showWelcome;
    if (viewer) viewer.hidden = showWelcome;
    if (toolbar) toolbar.hidden = showWelcome;
  }

  function showConfirmModal({ title = 'Confirm Action', message = '', confirmLabel = 'Confirm', danger = false }) {
    return new Promise((resolve) => {
      const backdrop = $('confirmModal');
      const titleEl = $('confirmModalTitle');
      const msgEl = $('confirmModalMessage');
      const okBtn = $('confirmModalOkBtn');
      const cancelBtn = $('confirmModalCancelBtn');
      if (!backdrop || !titleEl || !msgEl || !okBtn || !cancelBtn) {
        resolve(false);
        return;
      }

      titleEl.textContent = title;
      msgEl.textContent = message;
      okBtn.textContent = confirmLabel;
      okBtn.className = danger ? 'btn-danger' : 'btn-primary';
      backdrop.hidden = false;
      cancelBtn.focus();

      function cleanup(result) {
        backdrop.hidden = true;
        okBtn.removeEventListener('click', onOk);
        cancelBtn.removeEventListener('click', onCancel);
        backdrop.removeEventListener('click', onBackdrop);
        document.removeEventListener('keydown', onKey, true);
        resolve(result);
      }

      function onOk() { cleanup(true); }
      function onCancel() { cleanup(false); }
      function onBackdrop(e) {
        if (e.target === backdrop) cleanup(false);
      }
      function onKey(e) {
        if (e.key === 'Escape') {
          e.preventDefault();
          e.stopPropagation();
          cleanup(false);
        }
      }

      okBtn.addEventListener('click', onOk);
      cancelBtn.addEventListener('click', onCancel);
      backdrop.addEventListener('click', onBackdrop);
      document.addEventListener('keydown', onKey, true);
    });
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
    updateWelcomeState();
    updateBreadcrumb();
    updateLineGutter();
  }

  function renderEditorTabs() {
    const bar = $('editorTabs');
    if (!bar) return;
    bar.innerHTML = '';
    openTabs.forEach((path) => {
      const tab = document.createElement('div');
      tab.className = 'editor-tab' + (path === activeFile ? ' active' : '');

      const selectBtn = document.createElement('button');
      selectBtn.type = 'button';
      selectBtn.className = 'tab-select-btn';
      selectBtn.setAttribute('role', 'tab');
      selectBtn.setAttribute('aria-selected', path === activeFile ? 'true' : 'false');
      selectBtn.title = path;

      const iconInfo = getFileIconInfo(path);
      const icon = document.createElement('span');
      icon.className = 'file-icon ' + iconInfo.cls;
      icon.textContent = iconInfo.badge;
      selectBtn.appendChild(icon);

      const label = document.createElement('span');
      label.textContent = path.split('/').pop();
      selectBtn.appendChild(label);

      if (isFileDirty(path)) {
        const dot = document.createElement('span');
        dot.className = 'dirty-dot';
        dot.textContent = '\u25cf';
        dot.title = 'Unsaved changes';
        selectBtn.appendChild(dot);
      }

      selectBtn.addEventListener('click', () => loadFile(path));

      const closeBtn = document.createElement('button');
      closeBtn.type = 'button';
      closeBtn.className = 'tab-close-btn';
      closeBtn.title = `Close ${path}`;
      closeBtn.setAttribute('aria-label', `Close ${path}`);
      closeBtn.textContent = '\u2715';
      closeBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        closeTab(path);
      });

      tab.appendChild(selectBtn);
      tab.appendChild(closeBtn);
      bar.appendChild(tab);
    });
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
        $('saveStatus').textContent = '';
        $('viewer').value = workspaceFiles.length
          ? 'Select a file from Explorer to view or edit.'
          : '';
        renderEditorTabs();
        renderFileTree();
        updateEditorChrome();
      }
    } else {
      renderEditorTabs();
      renderFileTree();
    }
  }

  function createTreeFileItem(fullPath, displayName, depth) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.dataset.path = fullPath;
    btn.className = 'tree-file-btn' + (fullPath === activeFile ? ' active' : '');
    btn.style.paddingLeft = `${depth * 12 + 8}px`;
    btn.title = isSpecFile(fullPath) ? `${fullPath} (Read-Only Spec)` : fullPath;

    const iconInfo = getFileIconInfo(fullPath);
    const icon = document.createElement('span');
    icon.className = 'file-icon ' + iconInfo.cls;
    icon.textContent = iconInfo.badge;
    btn.appendChild(icon);

    const label = document.createElement('span');
    label.className = 'tree-file-name';
    label.textContent = displayName;
    btn.appendChild(label);

    if (isFileDirty(fullPath)) {
      const dot = document.createElement('span');
      dot.className = 'dirty-dot';
      dot.title = 'Unsaved changes';
      dot.textContent = '\u25cf';
      btn.appendChild(dot);
    }

    btn.addEventListener('click', () => loadFile(fullPath));
    return btn;
  }

  function createFolderSection(folderKey, labelText, depth, roLabel = '') {
    const wrapper = document.createElement('div');
    const folderBtn = document.createElement('button');
    folderBtn.type = 'button';
    folderBtn.className = 'tree-folder-btn';
    folderBtn.style.paddingLeft = `${depth * 12 + 4}px`;

    const isCollapsed = Boolean(collapsedFolders[folderKey]);
    const chevron = document.createElement('span');
    chevron.className = 'tree-chevron';
    chevron.textContent = isCollapsed ? '\u25b8' : '\u25be';
    folderBtn.appendChild(chevron);

    const nameSpan = document.createElement('span');
    nameSpan.textContent = labelText;
    folderBtn.appendChild(nameSpan);

    if (roLabel) {
      const pill = document.createElement('span');
      pill.className = 'tree-ro-pill';
      pill.textContent = roLabel;
      folderBtn.appendChild(pill);
    }

    const children = document.createElement('div');
    children.className = 'tree-children';
    children.hidden = isCollapsed;

    folderBtn.addEventListener('click', () => {
      collapsedFolders[folderKey] = !collapsedFolders[folderKey];
      const collapsedNow = Boolean(collapsedFolders[folderKey]);
      children.hidden = collapsedNow;
      chevron.textContent = collapsedNow ? '\u25b8' : '\u25be';
    });

    wrapper.appendChild(folderBtn);
    wrapper.appendChild(children);
    return { wrapper, children };
  }

  function renderWorkspaceBranch(container, paths, prefix, depth) {
    const folders = new Map();
    const files = [];
    paths.forEach((p) => {
      const rel = prefix ? p.slice(prefix.length) : p;
      const slashIdx = rel.indexOf('/');
      if (slashIdx === -1) {
        files.push({ fullPath: p, name: rel });
      } else {
        const dir = rel.slice(0, slashIdx);
        if (!folders.has(dir)) folders.set(dir, []);
        folders.get(dir).push(p);
      }
    });

    Array.from(folders.keys()).sort().forEach((dir) => {
      const nextPrefix = prefix + dir + '/';
      const section = createFolderSection('dir:' + nextPrefix, dir + '/', depth);
      renderWorkspaceBranch(section.children, folders.get(dir), nextPrefix, depth + 1);
      container.appendChild(section.wrapper);
    });

    files.sort((a, b) => a.name.localeCompare(b.name)).forEach((item) => {
      container.appendChild(createTreeFileItem(item.fullPath, item.name, depth));
    });
  }

  function renderFileTree() {
    const tree = $('fileTree');
    if (!tree) return;
    tree.innerHTML = '';

    if (workspaceFiles.length === 0) {
      const empty = document.createElement('div');
      empty.className = 'tree-empty';
      empty.textContent = 'No workspace files yet.';
      tree.appendChild(empty);
      return;
    }

    const specFiles = workspaceFiles.filter((f) => isSpecFile(f)).sort();
    const sourceFiles = workspaceFiles.filter((f) => !isSpecFile(f));

    if (specFiles.length > 0) {
      const specSection = createFolderSection('group:.factory', '.factory/', 0, '\uD83D\uDD12 RO');
      specFiles.forEach((f) => {
        specSection.children.appendChild(createTreeFileItem(f, f.slice('.factory/'.length), 1));
      });
      tree.appendChild(specSection.wrapper);
    }

    if (sourceFiles.length > 0) {
      const wsSection = createFolderSection('group:workspace', 'workspace/', 0);
      renderWorkspaceBranch(wsSection.children, sourceFiles, '', 1);
      tree.appendChild(wsSection.wrapper);
    }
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

    renderFileTree();
    renderEditorTabs();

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
    activeFile = path;
    const viewer = $('viewer');
    $('saveStatus').textContent = '';

    if (isFileDirty(path)) {
      viewer.value = draftBuffers[path];
      renderEditorTabs();
      renderFileTree();
      updateEditorChrome();
      return;
    }

    const res = await apiFetch('/api/file?path=' + encodeURIComponent(path));
    if (!res.ok) return;
    const data = await res.json();
    savedContents[path] = data.content;
    viewer.value = data.content;
    renderEditorTabs();
    renderFileTree();
    updateEditorChrome();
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
      renderEditorTabs();
      renderFileTree();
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
    updateLineGutter();
    if (!canEditFile(activeFile)) return;
    const val = viewer.value;
    if (val === savedContents[activeFile]) {
      delete draftBuffers[activeFile];
    } else {
      draftBuffers[activeFile] = val;
    }
    $('saveStatus').textContent = '';
    renderEditorTabs();
    renderFileTree();
    updateEditorChrome();
  }

  function renderDiff(diffText) {
    const container = $('diffViewer');
    if (!container) return;
    container.innerHTML = '';
    const lines = String(diffText || 'No checkpoint diff available yet.').split('\n');
    lines.forEach((line) => {
      const row = document.createElement('div');
      let cls = 'diff-line';
      if (line.startsWith('+++') || line.startsWith('---') || line.startsWith('diff ') || line.startsWith('index ')) {
        cls += ' meta';
      } else if (line.startsWith('@@')) {
        cls += ' hunk';
      } else if (line.startsWith('+')) {
        cls += ' add';
      } else if (line.startsWith('-')) {
        cls += ' del';
      }
      row.className = cls;
      row.textContent = line || ' ';
      container.appendChild(row);
    });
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

    $('newFileRow').hidden = true;
    input.value = '';
    await refreshWorkspace(false);
    await loadFile(data.path || raw);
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
      switchBottomTab('activity');
      return;
    }
    Object.keys(savedContents).forEach((k) => delete savedContents[k]);
    Object.keys(draftBuffers).forEach((k) => delete draftBuffers[k]);
    $('saveStatus').textContent = '';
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
      switchBottomTab('activity');
      return;
    }
    activeFile = null;
    openTabs = [];
    workspaceFiles = [];
    unlockedTestFiles.clear();
    Object.keys(savedContents).forEach((k) => delete savedContents[k]);
    Object.keys(draftBuffers).forEach((k) => delete draftBuffers[k]);
    renderFileTree();
    renderEditorTabs();
    $('saveStatus').textContent = '';
    $('viewer').value = '';
    $('feed').innerHTML = '';
    activityCount = 0;
    updateActivityBadge();
    resetStagePills();
    setStatus('Ready', '');
    updateEditorChrome();
    renderDiff('No checkpoint diff available yet.');
  }

  async function submitApproval(approved) {
    if (!currentSessionId) return;
    await apiFetch('/api/factory/approve/' + currentSessionId, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ approved })
    });
  }

  function setTerminalRunning(running) {
    termRunning = running;
    const termStopBtn = $('termStopBtn');
    termStopBtn.hidden = !running;
    termStopBtn.disabled = !running;
    $('cmdRunBtn').disabled = running;
    $('runTestsBtn').disabled = running;
    $('runAppBtn').disabled = running;
    const stdinEl = $('termStdinInput');
    stdinEl.disabled = !running;
    if (running) stdinEl.focus();
  }

  function hideTestSummary() {
    const badge = $('testBadge');
    const fixBtn = $('askAiFixBtn');
    badge.hidden = true;
    badge.textContent = '';
    badge.className = 'test-badge';
    fixBtn.hidden = true;
    $('statusBarTests').textContent = 'Tests: \u2014';
  }

  function parseUnittestSummary(output, exitCode) {
    const ranMatch = output.match(/Ran\s+(\d+)\s+tests?\s+in\s+[\d.]+s/i);
    const total = ranMatch ? parseInt(ranMatch[1], 10) : null;
    const failedMatch = output.match(/FAILED\s*\(([^)]+)\)/i);
    const hasOk = /^\s*OK(\s|$)/m.test(output);

    if (exitCode === 0 && hasOk && total !== null && total > 0) {
      return { passed: true, label: `\u2705 ${total} passed` };
    }
    if (exitCode === 0 && total === 0) {
      return { passed: false, label: '\u274c 0 tests ran' };
    }
    if (failedMatch) {
      return { passed: false, label: `\u274c Failed (${failedMatch[1]})` };
    }
    const ok = exitCode === 0 && hasOk;
    return { passed: ok, label: ok ? '\u2705 Passed' : '\u274c Failed' };
  }

  function updateTestSummary(output, exitCode) {
    lastTestOutput = output;
    const parsed = parseUnittestSummary(output, exitCode);
    const badge = $('testBadge');
    const fixBtn = $('askAiFixBtn');
    badge.textContent = parsed.label;
    badge.className = 'test-badge ' + (parsed.passed ? 'pass' : 'fail');
    badge.hidden = false;
    fixBtn.hidden = parsed.passed;
    fixBtn.disabled = false;
    fixBtn.textContent = 'Ask AI to Fix';
    $('statusBarTests').textContent = `Tests: ${parsed.label}`;
  }

  function appendTerminalText(text) {
    const outEl = $('cmdOutput');
    termBuffer += text;
    outEl.textContent += text;
    outEl.scrollTop = outEl.scrollHeight;
  }

  function clearTerminal() {
    termBuffer = '';
    lastTestOutput = '';
    $('cmdOutput').textContent = '';
    hideTestSummary();
    if (!termRunning) {
      const statusEl = $('cmdStatus');
      statusEl.textContent = 'Idle';
      statusEl.className = 'runner-status';
    }
  }

  function stopTerminalProcess() {
    if (termWs && termWs.readyState === WebSocket.OPEN) {
      termWs.send(JSON.stringify({ type: 'stop' }));
    }
  }

  async function startTerminalCommand(command, mode = 'command') {
    const token = await getSessionToken();
    return new Promise((resolve) => {
      if (termWs && termWs.readyState === WebSocket.OPEN) {
        termWs.close();
      }
      const outEl = $('cmdOutput');
      const statusEl = $('cmdStatus');
      hideTestSummary();
      termBuffer = '';
      outEl.textContent = `$ ${command}\n`;
      statusEl.textContent = 'Running...';
      statusEl.className = 'runner-status';
      setTerminalRunning(true);

      const wsProto = location.protocol === 'https:' ? 'wss:' : 'ws:';
      const ws = new WebSocket(`${wsProto}//${location.host}/ws/terminal?token=${encodeURIComponent(token)}`);
      termWs = ws;
      let settled = false;

      ws.addEventListener('open', () => {
        ws.send(JSON.stringify({ type: 'start', command }));
      });

      ws.addEventListener('message', (ev) => {
        const msg = JSON.parse(ev.data);
        if (msg.type === 'output') {
          appendTerminalText(msg.data);
        } else if (msg.type === 'exit') {
          settled = true;
          setTerminalRunning(false);
          const ok = msg.code === 0;
          statusEl.textContent = `Exit Code: ${msg.code}`;
          statusEl.className = 'runner-status ' + (ok ? 'ok' : 'fail');
          if (mode === 'tests') {
            updateTestSummary(termBuffer, msg.code);
          }
          ws.close();
          resolve(msg.code);
        }
      });

      ws.addEventListener('error', () => {
        if (!settled) {
          settled = true;
          setTerminalRunning(false);
          statusEl.textContent = 'Connection Error';
          statusEl.className = 'runner-status fail';
          appendTerminalText('\n[WebSocket terminal error]\n');
          resolve(-1);
        }
      });

      ws.addEventListener('close', () => {
        if (!settled) {
          settled = true;
          setTerminalRunning(false);
          resolve(-1);
        }
        if (termWs === ws) termWs = null;
      });
    });
  }

  async function runWorkspaceCommand(presetCmd = null, mode = 'command') {
    const input = $('cmdInput');
    const outEl = $('cmdOutput');
    const statusEl = $('cmdStatus');
    const command = (presetCmd !== null ? presetCmd : input.value).trim();

    if (!command) {
      statusEl.textContent = 'Empty command';
      statusEl.className = 'runner-status fail';
      outEl.textContent = 'Please enter a command to run inside workspace/.';
      return -1;
    }

    const savedOk = await ensureSavedBeforeRun();
    if (!savedOk) {
      statusEl.textContent = 'Save failed';
      statusEl.className = 'runner-status fail';
      outEl.textContent = `$ ${command}\nAborted: Could not auto-save unsaved file edits.`;
      return -1;
    }

    input.value = command;
    return startTerminalCommand(command, mode);
  }

  async function runTestsInTerminal() {
    switchBottomTab('terminal');
    return runWorkspaceCommand('python -m unittest discover -v', 'tests');
  }

  async function runDetectedApp() {
    switchBottomTab('terminal');
    const savedOk = await ensureSavedBeforeRun();
    if (!savedOk) {
      const statusEl = $('cmdStatus');
      statusEl.textContent = 'Save failed';
      statusEl.className = 'runner-status fail';
      $('cmdOutput').textContent = 'Aborted: Could not auto-save unsaved file edits.';
      return;
    }

    await refreshWorkspace(false);
    if (workspaceFiles.includes('index.html')) {
      window.open('/workspace-preview/index.html', '_blank', 'noopener');
      const statusEl = $('cmdStatus');
      statusEl.textContent = 'Opened Web Preview';
      statusEl.className = 'runner-status ok';
      $('cmdOutput').textContent = 'Detected workspace/index.html \u2014 opened /workspace-preview/index.html in a new tab.';
      return;
    }

    const nonTestPy = workspaceFiles.filter((f) => {
      if (!f.endsWith('.py') || isSpecFile(f)) return false;
      const base = f.split('/').pop();
      return !base.startsWith('test_') && base !== '__init__.py';
    });

    let target = null;
    if (activeFile && nonTestPy.includes(activeFile)) {
      target = activeFile;
    } else if (nonTestPy.includes('main.py')) {
      target = 'main.py';
    } else if (nonTestPy.includes('app.py')) {
      target = 'app.py';
    } else if (nonTestPy.length > 0) {
      target = nonTestPy[0];
    }

    if (!target) {
      const statusEl = $('cmdStatus');
      statusEl.textContent = 'No runnable app found';
      statusEl.className = 'runner-status fail';
      $('cmdOutput').textContent = 'No index.html or runnable Python file found in workspace/.';
      return;
    }
    await runWorkspaceCommand(`python -u ${target}`, 'app');
  }

  async function askAiToFix() {
    const fixBtn = $('askAiFixBtn');
    const statusEl = $('cmdStatus');
    const errorOutput = (lastTestOutput || termBuffer || $('cmdOutput').textContent).trim();
    if (!errorOutput) return;

    fixBtn.disabled = true;
    fixBtn.textContent = 'Fixing...';
    statusEl.textContent = 'AI Fixing...';
    statusEl.className = 'runner-status';

    try {
      const res = await apiFetch('/api/workspace/fix', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ error_output: errorOutput, target_file: activeFile || '' })
      });
      const data = await res.json();
      if (!res.ok) {
        statusEl.textContent = `Fix Failed (${res.status})`;
        statusEl.className = 'runner-status fail';
        addFeedText('AI Fix Error:', data.detail || 'Quick fix failed.', 'err');
        fixBtn.disabled = false;
        fixBtn.textContent = 'Ask AI to Fix';
        return;
      }

      Object.keys(savedContents).forEach((k) => delete savedContents[k]);
      Object.keys(draftBuffers).forEach((k) => delete draftBuffers[k]);
      await refreshWorkspace(false);
      await refreshDiff();
      addFeedText(`Ask AI to Fix (${data.status || 'done'}):`, data.summary || 'Applied repair pass.', data.success ? 'pass' : '');
      await runTestsInTerminal();
    } catch (err) {
      statusEl.textContent = 'Fix Error';
      statusEl.className = 'runner-status fail';
      addFeedText('AI Fix Error:', err && err.message ? err.message : String(err), 'err');
      fixBtn.disabled = false;
      fixBtn.textContent = 'Ask AI to Fix';
    }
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
    setStatus(statusText, '');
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
        setStageState(data.stage_key, 'active', 'Running...', data.stage_index);
        addFeedText(`[${data.stage_index}/5] ${data.stage_title}`, '', 'stage');
      } else if (data.type === 'tool_call') {
        const wrap = document.createElement('div');
        const head = document.createElement('div');
        const roleEl = document.createElement('strong');
        roleEl.textContent = data.role || 'Agent';
        head.appendChild(roleEl);
        head.appendChild(document.createTextNode(' \u2192 '));
        const codeEl = document.createElement('code');
        codeEl.textContent = data.tool || '';
        head.appendChild(codeEl);
        wrap.appendChild(head);

        const argsSummary = summarizeToolArgs(data.args);
        if (argsSummary) {
          const argsEl = document.createElement('div');
          argsEl.className = 'tool-args-line';
          argsEl.textContent = argsSummary;
          wrap.appendChild(argsEl);
        }
        appendFeedNode(wrap);
      } else if (data.type === 'tool_result') {
        const outText = String(data.output || data.result || '').trim();
        if (outText) {
          const preview = outText.length > 220 ? outText.slice(0, 220) + '...' : outText;
          addFeedText(`${data.tool || 'tool'} result:`, preview);
        }
        if (data.tool === 'write_file' || data.tool === 'edit_file') {
          await refreshWorkspace(false);
        }
      } else if (data.type === 'approval_required') {
        setStatus('Approval Needed', 'running');
        switchBottomTab('activity');
        createApprovalCard(
          'QA Command Approval Required',
          String(data.command || ''),
          'Approve & Run',
          'Cancel',
          submitApproval
        );
      } else if (data.type === 'spec_approval_required') {
        setStatus('Spec Review', 'running');
        switchBottomTab('activity');
        createApprovalCard(
          'Spec Review Checkpoint',
          'Review .factory/01_requirements.md, 02_architecture.md, and 03_tasks.md in Explorer.',
          'Approve Specs & Build',
          'Cancel Pipeline',
          submitApproval
        );
        await refreshWorkspace(false);
      } else if (data.type === 'spec_approved') {
        resolvePendingApprovalBox('Approved');
        setStatus('Running Pipeline...', 'running');
        addFeedText('Spec approved.', 'Continuing to Stage 3: Implementation.', 'pass');
      } else if (data.type === 'approval_timeout') {
        resolvePendingApprovalBox(`Timed out after ${data.timeout_sec || 300}s`);
        setStatus('Approval Timed Out', 'error');
        addFeedText(`Approval Timeout (${data.gate || 'gate'}):`, `No decision within ${data.timeout_sec || 300}s; cancelling.`, 'err');
      } else if (data.type === 'pipeline_stopping') {
        setStatus('Stopping...', 'running');
        addFeedText('Stopping pipeline...', 'Waiting for current step to finish cleanly.');
      } else if (data.type === 'pipeline_cancelled') {
        resolvePendingApprovalBox('Cancelled');
        setStatus('Cancelled', 'error');
        addFeedText('Pipeline Cancelled:', 'Execution stopped by user.', 'err');
      } else if (data.type === 'anti_cheat_violation') {
        addFeedText('Anti-Cheat Guardrail:', data.detail || 'Rolled back invalid test edits.', 'err');
      } else if (data.type === 'stage_end') {
        if (data.skipped) {
          setStageState(data.stage_key, 'skipped', data.summary || 'Skipped', data.stage_index);
          addFeedText(`${data.stage_title}:`, `SKIPPED (${data.summary || 'Reused Existing Spec'})`);
        } else {
          setStageState(
            data.stage_key,
            data.success ? 'pass' : 'fail',
            `${data.steps_used} steps \u2022 ${data.elapsed_sec}s`,
            data.stage_index
          );
          addFeedText(
            `${data.stage_title}:`,
            `${data.success ? 'PASSED' : 'FAILED'} (${data.steps_used} steps, ${data.total_tokens} tokens, ${data.elapsed_sec}s)`,
            data.success ? 'pass' : 'err'
          );
        }
        await refreshWorkspace(false);
      } else if (data.type === 'pipeline_done') {
        setStatus('Workbench Succeeded', 'done');
        addFeedText(
          'Pipeline Complete!',
          `Total: ${data.total_steps} steps, ${data.total_tokens} tokens in ${data.total_elapsed_sec}s.`,
          'pass'
        );
        await refreshWorkspace(false);
        await refreshDiff();
      } else if (data.type === 'pipeline_error') {
        resolvePendingApprovalBox('Pipeline Failed');
        setStatus('Pipeline Failed', 'error');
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
      $('feed').innerHTML = '';
      activityCount = 0;
      updateActivityBadge();
      resetStagePills();
      setStatus('Running Pipeline...', 'running');
      updatePromptControls();
      updateEditorChrome();
      switchBottomTab('activity');
      await connectFactoryStream(data.session_id, -1);
    } catch (_err) {
      clearStaleSessionState('Ready');
    }
  }

  async function startFactory(iterate = false) {
    const prompt = $('promptInput').value.trim();
    if (!prompt || isPipelineRunning) return;
    const autoApprove = $('autoApprove').checked;
    const pauseAfterSpec = $('pauseAfterSpec').checked && !iterate;

    isPipelineRunning = true;
    lastEventIndex = -1;
    $('feed').innerHTML = '';
    activityCount = 0;
    updateActivityBadge();
    resetStagePills();
    setStatus(iterate ? 'Iterating Pipeline...' : 'Running Pipeline...', 'running');
    updatePromptControls();
    updateEditorChrome();
    switchBottomTab('activity');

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
      const err = await res.json();
      addFeedText('Error:', err.detail || 'Failed to start pipeline', 'err');
      isPipelineRunning = false;
      setStatus('Error', 'error');
      updatePromptControls();
      updateEditorChrome();
      return;
    }

    const { session_id } = await res.json();
    currentSessionId = session_id;
    await connectFactoryStream(session_id, -1);
  }

  function closeExamplesMenu() {
    const menu = $('examplesMenu');
    const btn = $('examplesBtn');
    if (menu) menu.hidden = true;
    if (btn) btn.setAttribute('aria-expanded', 'false');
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
        const width = Math.min(480, Math.max(170, e.clientX - 46));
        document.documentElement.style.setProperty('--sidebar-width', `${width}px`);
      });
      document.addEventListener('mouseup', () => {
        if (!dragging) return;
        dragging = false;
        sidebarResizer.classList.remove('dragging');
      });
      sidebarResizer.addEventListener('keydown', (e) => {
        const current = parseInt(getComputedStyle($('leftSidebar')).width, 10) || 240;
        if (e.key === 'ArrowLeft') {
          e.preventDefault();
          document.documentElement.style.setProperty('--sidebar-width', `${Math.max(170, current - 16)}px`);
        } else if (e.key === 'ArrowRight') {
          e.preventDefault();
          document.documentElement.style.setProperty('--sidebar-width', `${Math.min(480, current + 16)}px`);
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
        const height = Math.min(maxH, Math.max(120, window.innerHeight - 24 - e.clientY));
        document.documentElement.style.setProperty('--bottom-panel-height', `${height}px`);
      });
      document.addEventListener('mouseup', () => {
        if (!dragging) return;
        dragging = false;
        bottomResizer.classList.remove('dragging');
      });
      bottomResizer.addEventListener('keydown', (e) => {
        const current = parseInt(getComputedStyle($('bottomPanel')).height, 10) || 250;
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
  }

  function wireEventListeners() {
    $('undoBtn').addEventListener('click', undoLast);
    $('resetBtn').addEventListener('click', resetWorkspace);

    $('togglePromptDrawerBtn').addEventListener('click', () => {
      const drawer = $('rightDrawer');
      const collapsed = drawer.classList.toggle('collapsed');
      $('togglePromptDrawerBtn').setAttribute('aria-expanded', collapsed ? 'false' : 'true');
    });
    $('rightDrawerCloseBtn').addEventListener('click', () => {
      $('rightDrawer').classList.add('collapsed');
      $('togglePromptDrawerBtn').setAttribute('aria-expanded', 'false');
    });

    $('actExplorer').addEventListener('click', () => {
      const sb = $('leftSidebar');
      if (sb.classList.contains('collapsed')) {
        sb.classList.remove('collapsed');
      } else if ($('actExplorer').classList.contains('active')) {
        sb.classList.add('collapsed');
      }
      setActivitySelection('explorer');
    });
    $('actPipeline').addEventListener('click', () => {
      switchBottomTab('activity');
      setActivitySelection('pipeline');
    });
    $('actCheckpoints').addEventListener('click', () => {
      switchBottomTab('diff');
      refreshDiff();
      setActivitySelection('checkpoints');
    });
    $('actRunTests').addEventListener('click', () => {
      setActivitySelection('tests');
      runTestsInTerminal();
    });

    $('newFileBtn').addEventListener('click', () => {
      const row = $('newFileRow');
      row.hidden = !row.hidden;
      $('newFileError').textContent = '';
      if (!row.hidden) $('newFileInput').focus();
    });
    $('newFileConfirmBtn').addEventListener('click', createNewFile);
    $('newFileCancelBtn').addEventListener('click', () => {
      $('newFileRow').hidden = true;
      $('newFileInput').value = '';
      $('newFileError').textContent = '';
    });
    $('newFileInput').addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        createNewFile();
      } else if (e.key === 'Escape') {
        $('newFileRow').hidden = true;
      }
    });

    $('unlockTestBtn').addEventListener('click', () => {
      if (!activeFile || !isTestFile(activeFile)) return;
      if (unlockedTestFiles.has(activeFile)) {
        unlockedTestFiles.delete(activeFile);
      } else {
        unlockedTestFiles.add(activeFile);
      }
      updateEditorChrome();
    });
    $('saveFileBtn').addEventListener('click', saveActiveFile);

    const viewer = $('viewer');
    viewer.addEventListener('input', onEditorInput);
    viewer.addEventListener('scroll', () => {
      $('lineGutter').scrollTop = viewer.scrollTop;
    });
    viewer.addEventListener('keydown', (e) => {
      if (e.key === 'Tab' && !viewer.readOnly) {
        e.preventDefault();
        const start = viewer.selectionStart;
        const end = viewer.selectionEnd;
        viewer.value = viewer.value.slice(0, start) + '    ' + viewer.value.slice(end);
        viewer.selectionStart = viewer.selectionEnd = start + 4;
        onEditorInput();
      }
    });

    $('tabTerminal').addEventListener('click', () => switchBottomTab('terminal'));
    $('tabActivity').addEventListener('click', () => switchBottomTab('activity'));
    $('tabDiff').addEventListener('click', () => {
      switchBottomTab('diff');
      refreshDiff();
    });
    $('diffRefreshBtn').addEventListener('click', refreshDiff);

    $('runTestsBtn').addEventListener('click', runTestsInTerminal);
    $('runAppBtn').addEventListener('click', runDetectedApp);
    $('termStopBtn').addEventListener('click', stopTerminalProcess);
    $('termClearBtn').addEventListener('click', clearTerminal);
    $('askAiFixBtn').addEventListener('click', askAiToFix);
    $('cmdRunBtn').addEventListener('click', () => runWorkspaceCommand());
    $('cmdInput').addEventListener('keydown', (e) => {
      if (e.key === 'Enter') runWorkspaceCommand();
    });

    const termStdin = $('termStdinInput');
    termStdin.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        if (!termRunning || !termWs || termWs.readyState !== WebSocket.OPEN) return;
        const val = termStdin.value;
        termWs.send(JSON.stringify({ type: 'stdin', data: val + '\n' }));
        appendTerminalText(val + '\n');
        if (val.length > 0) stdinHistory.push(val);
        historyIdx = stdinHistory.length;
        termStdin.value = '';
      } else if (e.key === 'ArrowUp') {
        if (stdinHistory.length > 0 && historyIdx > 0) {
          e.preventDefault();
          historyIdx -= 1;
          termStdin.value = stdinHistory[historyIdx];
          termStdin.setSelectionRange(termStdin.value.length, termStdin.value.length);
        }
      } else if (e.key === 'ArrowDown') {
        if (stdinHistory.length > 0 && historyIdx < stdinHistory.length) {
          e.preventDefault();
          historyIdx += 1;
          termStdin.value = historyIdx < stdinHistory.length ? stdinHistory[historyIdx] : '';
          termStdin.setSelectionRange(termStdin.value.length, termStdin.value.length);
        }
      }
    });

    const promptInput = $('promptInput');
    promptInput.addEventListener('input', updatePromptControls);
    $('examplesBtn').addEventListener('click', (e) => {
      e.stopPropagation();
      const menu = $('examplesMenu');
      const willOpen = menu.hidden;
      menu.hidden = !willOpen;
      $('examplesBtn').setAttribute('aria-expanded', willOpen ? 'true' : 'false');
    });
    document.querySelectorAll('#examplesMenu button[data-example]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const idx = parseInt(btn.dataset.example, 10);
        if (idx >= 0 && idx < EXAMPLES.length) {
          promptInput.value = EXAMPLES[idx];
        }
        closeExamplesMenu();
        updatePromptControls();
        promptInput.focus();
      });
    });
    $('clearPromptBtn').addEventListener('click', () => {
      promptInput.value = '';
      closeExamplesMenu();
      updatePromptControls();
      promptInput.focus();
    });
    $('runBtn').addEventListener('click', () => startFactory(false));
    $('iterateBtn').addEventListener('click', () => startFactory(true));
    $('stopBtn').addEventListener('click', stopFactory);

    document.querySelectorAll('[data-welcome-example]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const idx = parseInt(btn.dataset.welcomeExample, 10);
        if (idx >= 0 && idx < EXAMPLES.length) {
          promptInput.value = EXAMPLES[idx];
        }
        $('rightDrawer').classList.remove('collapsed');
        $('togglePromptDrawerBtn').setAttribute('aria-expanded', 'true');
        updatePromptControls();
        promptInput.focus();
      });
    });

    const welcomeRunBtn = $('welcomeRunBtn');
    if (welcomeRunBtn) {
      welcomeRunBtn.addEventListener('click', () => {
        if (promptInput.value.trim()) {
          startFactory(false);
        } else {
          $('rightDrawer').classList.remove('collapsed');
          $('togglePromptDrawerBtn').setAttribute('aria-expanded', 'true');
          promptInput.focus();
        }
      });
    }

    document.addEventListener('click', (e) => {
      const dropdown = $('examplesDropdown');
      if (dropdown && !dropdown.contains(e.target)) {
        closeExamplesMenu();
      }
    });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        closeExamplesMenu();
      } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') {
        if (canEditFile(activeFile)) {
          e.preventDefault();
          saveActiveFile();
        }
      }
    });

    setupResizers();
  }

  document.addEventListener('DOMContentLoaded', () => {
    wireEventListeners();
    updatePromptControls();
    updateEditorChrome();
    refreshHealth();
    refreshWorkspace(true);
    refreshDiff();
    reconnectActiveSession();
  });
})();
