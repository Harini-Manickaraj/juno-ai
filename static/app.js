'use strict';

(function () {
  const BASE_TITLE = 'Juno AI — Agentic SDLC Workbench';
  const ALLOWED_SAVE_EXTENSIONS = new Set(['.py', '.html', '.css', '.js', '.md', '.json', '.csv', '.txt']);
  const STAGE_KEYS = ['analyst', 'architect', 'developer', 'qa_debugger', 'writer'];
  const STAGE_SHORT_NAMES = {
    analyst: 'Analyst',
    architect: 'Architect',
    developer: 'Developer',
    qa_debugger: 'QA',
    writer: 'Writer'
  };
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

  let currentStageKey = null;
  let currentStageIndex = 0;
  let completedStagesCount = 0;
  let stageStepCounts = {};
  let pendingToolPills = [];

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

  function $(id) {
    return document.getElementById(id);
  }

  function on(el, event, handler, options) {
    if (el) {
      el.addEventListener(event, handler, options);
    }
  }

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

  function setProgressBar(percent, cls = '') {
    const fill = $('stageProgressFill');
    const pill = $('stageProgressPill');
    if (fill) {
      fill.style.width = `${Math.max(0, Math.min(100, percent))}%`;
      fill.className = 'stage-progress-fill' + (cls ? ' ' + cls : '');
    }
    if (pill) {
      pill.className = 'stage-progress-pill' + (cls ? ' ' + cls : '');
    }
  }

  function setStatus(text, cls = '') {
    const badge = $('statusBadge');
    const barState = $('statusBarState');
    const dot = $('sessionStatusDot');
    if (badge) {
      badge.textContent = text;
      badge.className = 'badge' + (cls ? ' ' + cls : '');
    }
    if (barState) {
      barState.textContent = text;
    }
    if (dot) {
      dot.className = 'session-status-dot' + (cls ? ' ' + cls : '');
    }
    if (cls === 'done') {
      setProgressBar(100, 'done');
    } else if (cls === 'error') {
      const pct = currentStageIndex > 0 ? Math.max(12, currentStageIndex * 20) : 100;
      setProgressBar(pct, 'error');
    } else if (!cls && !isPipelineRunning) {
      setProgressBar(0, '');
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
    const checklistProg = $('checklistProgress');
    if (checklistProg) {
      checklistProg.textContent = `${completedStagesCount}/5`;
    }
  }

  function resetStagePills() {
    currentStageKey = null;
    currentStageIndex = 0;
    completedStagesCount = 0;
    stageStepCounts = {};
    STAGE_KEYS.forEach((key) => setStageState(key, '', 'Pending'));
    const stageBar = $('statusBarStage');
    if (stageBar) stageBar.textContent = 'Stage 0/5';
    const checklistProg = $('checklistProgress');
    if (checklistProg) checklistProg.textContent = '0/5';
    setProgressBar(0, '');
  }

  function updateStageHeaderProgress() {
    if (!currentStageKey || !currentStageIndex) return;
    const steps = stageStepCounts[currentStageKey] || 0;
    const shortName = STAGE_SHORT_NAMES[currentStageKey] || currentStageKey;
    const stepLabel = `${steps} ${steps === 1 ? 'step' : 'steps'}`;
    const badge = $('statusBadge');
    if (badge) {
      badge.textContent = `Stage ${currentStageIndex}/5 \u00b7 ${shortName} \u00b7 ${stepLabel}`;
      badge.className = 'badge running';
    }
    const activePill = $('pill-' + currentStageKey);
    if (activePill && activePill.classList.contains('active')) {
      const meta = activePill.querySelector('.stage-meta');
      if (meta) meta.textContent = `${stepLabel}\u2026`;
    }
    const basePct = (currentStageIndex - 1) * 20;
    const withinSlice = Math.min(17, 5 + steps * 2);
    setProgressBar(basePct + withinSlice, 'running');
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

  function scrollAgentStreamToBottom() {
    const stream = $('agentStream');
    if (stream) {
      stream.scrollTop = stream.scrollHeight;
    }
  }

  function appendFeedNode(node, cls = '') {
    const feed = $('feed');
    if (!feed) return;
    const emptyEl = $('agentStreamEmpty');
    if (emptyEl) emptyEl.hidden = true;
    const card = document.createElement('div');
    card.className = 'event-card' + (cls ? ' ' + cls : '');
    card.appendChild(node);
    feed.appendChild(card);
    scrollAgentStreamToBottom();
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
        parts.push(`${k}: ${s.length} chars`);
      } else if (Array.isArray(v)) {
        parts.push(`${k}: [${v.length} items]`);
      } else {
        parts.push(`${k}: ${String(v)}`);
      }
    });
    return parts.join('\n');
  }

  function getToolDisplayMeta(toolName, args) {
    const safeArgs = args && typeof args === 'object' ? args : {};
    if (toolName === 'write_file') {
      return { action: 'Write File', target: safeArgs.file_path || '', icon: 'file' };
    }
    if (toolName === 'edit_file') {
      return { action: 'Edit File', target: safeArgs.file_path || '', icon: 'edit' };
    }
    if (toolName === 'read_file') {
      return { action: 'Read File', target: safeArgs.file_path || '', icon: 'read' };
    }
    if (toolName === 'list_files') {
      return { action: 'List Files', target: 'workspace/', icon: 'folder' };
    }
    if (toolName === 'grep_search') {
      return { action: 'Search', target: safeArgs.pattern || safeArgs.query || '', icon: 'search' };
    }
    if (toolName === 'todo_write') {
      const items = safeArgs.todos || safeArgs.tasks || [];
      return { action: 'Plan Tasks', target: Array.isArray(items) ? `${items.length} items` : '', icon: 'list' };
    }
    if (toolName === 'run_command') {
      const cmd = String(safeArgs.command || '');
      if (cmd.includes('unittest')) {
        return { action: 'Run Tests', target: 'unittest', icon: 'test' };
      }
      return { action: 'Run Command', target: cmd, icon: 'cmd' };
    }
    return { action: toolName || 'Tool', target: '', icon: 'tool' };
  }

  function makeToolSvg(kind) {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', '0 0 16 16');
    svg.setAttribute('width', '13');
    svg.setAttribute('height', '13');
    svg.setAttribute('fill', 'none');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', '1.4');
    svg.setAttribute('aria-hidden', 'true');
    const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
    if (kind === 'edit') {
      path.setAttribute('d', 'M11.5 2.5l2 2L5 13H3v-2l8.5-8.5z');
    } else if (kind === 'test') {
      path.setAttribute('d', 'M6 2.5h4M7 2.5v3.2L3.8 11.5A1.3 1.3 0 0 0 5 13.5h6a1.3 1.3 0 0 0 1.2-2L9 5.7V2.5');
    } else if (kind === 'cmd') {
      path.setAttribute('d', 'M3.5 4.5L7 8l-3.5 3.5M8 11.5h4.5');
    } else if (kind === 'search') {
      path.setAttribute('d', 'M7 11.5a4.5 4.5 0 1 0 0-9 4.5 4.5 0 0 0 0 9zm3.5-1l3 3');
    } else {
      path.setAttribute('d', 'M4 2.5h5.5L12.5 5.5v8H4v-11zM9.5 2.5v3h3');
    }
    svg.appendChild(path);
    return svg;
  }

  function createToolPill(data) {
    const feed = $('feed');
    if (!feed) return null;
    const emptyEl = $('agentStreamEmpty');
    if (emptyEl) emptyEl.hidden = true;

    const meta = getToolDisplayMeta(data.tool, data.args);
    const details = document.createElement('details');
    details.className = 'tool-pill';

    const summary = document.createElement('summary');
    summary.className = 'tool-pill-summary';

    const iconSpan = document.createElement('span');
    iconSpan.className = 'tool-pill-icon';
    iconSpan.appendChild(makeToolSvg(meta.icon));
    summary.appendChild(iconSpan);

    const actionSpan = document.createElement('span');
    actionSpan.className = 'tool-pill-action';
    actionSpan.textContent = meta.action;
    summary.appendChild(actionSpan);

    if (meta.target) {
      const targetSpan = document.createElement('span');
      targetSpan.className = 'tool-pill-target';
      targetSpan.textContent = meta.target;
      targetSpan.title = meta.target;
      summary.appendChild(targetSpan);
    }

    const statusSpan = document.createElement('span');
    statusSpan.className = 'tool-pill-status pending';
    statusSpan.textContent = '\u2026';
    summary.appendChild(statusSpan);

    const body = document.createElement('div');
    body.className = 'tool-pill-body';

    const roleMeta = document.createElement('div');
    roleMeta.className = 'tool-pill-meta';
    roleMeta.textContent = `${data.role || 'Agent'} \u2022 ${data.tool || 'tool'}`;
    body.appendChild(roleMeta);

    const argsText = summarizeToolArgs(data.args);
    if (argsText) {
      const argsEl = document.createElement('div');
      argsEl.textContent = argsText;
      body.appendChild(argsEl);
    }

    const resultEl = document.createElement('div');
    resultEl.className = 'tool-args-line';
    body.appendChild(resultEl);

    details.appendChild(summary);
    details.appendChild(body);
    feed.appendChild(details);
    scrollAgentStreamToBottom();

    const record = {
      tool: data.tool || '',
      action: meta.action,
      statusSpan,
      resultEl,
      resolved: false
    };
    pendingToolPills.push(record);
    return record;
  }

  function applyToolResultToPill(data) {
    const outText = String(data.output || data.result || '').trim();
    const toolName = data.tool || '';
    let pill = null;
    for (let i = pendingToolPills.length - 1; i >= 0; i -= 1) {
      if (!pendingToolPills[i].resolved && pendingToolPills[i].tool === toolName) {
        pill = pendingToolPills[i];
        break;
      }
    }

    let badgeText = 'DONE';
    let badgeCls = 'pass';
    if (toolName === 'run_command') {
      const firstLine = (outText.split('\n')[0] || '').trim();
      const exitZero = firstLine === 'Exit Code: 0';
      const hasOk = /^\s*OK\s*$/m.test(outText);
      const hasSkipOrFail = /FAILED|skipped=|expected failures=/i.test(outText);
      if (exitZero && hasOk && !hasSkipOrFail) {
        badgeText = 'PASSED';
        badgeCls = 'pass';
      } else if (outText) {
        badgeText = 'FAILED';
        badgeCls = 'fail';
      }
    } else if (
      outText.startsWith('[PERMISSION DENIED]') ||
      outText.startsWith('Access denied') ||
      outText.startsWith('Security Error')
    ) {
      badgeText = 'DENIED';
      badgeCls = 'fail';
    } else if (outText.startsWith('Error')) {
      badgeText = 'ERROR';
      badgeCls = 'warn';
    }

    if (!pill) {
      pill = createToolPill({ tool: toolName, role: data.role || 'Agent', args: {} });
    }
    if (!pill) return;

    pill.resolved = true;
    pill.statusSpan.textContent = badgeText;
    pill.statusSpan.className = `tool-pill-status ${badgeCls}`;
    if (badgeCls === 'warn') {
      pill.statusSpan.style.background = 'var(--warn-bg)';
      pill.statusSpan.style.color = 'var(--warn)';
    } else {
      pill.statusSpan.style.background = '';
      pill.statusSpan.style.color = '';
    }
    if (outText) {
      const preview = outText.length > 600 ? outText.slice(0, 600) + '\n\u2026' : outText;
      pill.resultEl.textContent = preview;
    }
    scrollAgentStreamToBottom();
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

  function getFileIconInfo(path) {
    const base = path.split('/').pop().toLowerCase();
    if (isSpecFile(path)) {
      return { badge: base.endsWith('.md') ? 'MD' : 'SPC', cls: 'spec', locked: true };
    }
    if (base.startsWith('test_') && base.endsWith('.py')) {
      return { badge: 'TST', cls: 'test', locked: !unlockedTestFiles.has(path) };
    }
    if (base.endsWith('.py')) return { badge: 'PY', cls: 'py', locked: false };
    if (base.endsWith('.ts') || base.endsWith('.tsx')) return { badge: 'TS', cls: 'ts', locked: false };
    if (base.endsWith('.js') || base.endsWith('.jsx') || base.endsWith('.mjs')) return { badge: 'JS', cls: 'js', locked: false };
    if (base.endsWith('.html') || base.endsWith('.htm')) return { badge: 'HTML', cls: 'html', locked: false };
    if (base.endsWith('.css')) return { badge: 'CSS', cls: 'css', locked: false };
    if (base.endsWith('.md')) return { badge: 'MD', cls: 'md', locked: false };
    if (base.endsWith('.json')) return { badge: '{}', cls: 'json', locked: false };
    return { badge: 'TXT', cls: '', locked: false };
  }

  function makeLockSvg() {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', '0 0 16 16');
    svg.setAttribute('width', '11');
    svg.setAttribute('height', '11');
    svg.setAttribute('fill', 'none');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', '1.4');
    svg.setAttribute('aria-hidden', 'true');
    const rect = document.createElementNS('http://www.w3.org/2000/svg', 'rect');
    rect.setAttribute('x', '3.5');
    rect.setAttribute('y', '7');
    rect.setAttribute('width', '9');
    rect.setAttribute('height', '6.5');
    rect.setAttribute('rx', '1.5');
    const arc = document.createElementNS('http://www.w3.org/2000/svg', 'path');
    arc.setAttribute('d', 'M5.5 7V5a2.5 2.5 0 0 1 5 0v2');
    svg.appendChild(rect);
    svg.appendChild(arc);
    return svg;
  }

  /* -----------------------------------------------------------------------
   * Lightweight Client-Side Syntax Highlighter (No External CDN)
   * ----------------------------------------------------------------------- */
  function escapeHtml(text) {
    return text
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;');
  }

  function detectLanguage(path) {
    if (!path) return 'plain';
    const lower = path.toLowerCase();
    if (lower.endsWith('.py')) return 'python';
    if (/\.(js|jsx|mjs|cjs|ts|tsx)$/.test(lower)) return 'js';
    if (/\.(html?|svg)$/.test(lower)) return 'html';
    if (lower.endsWith('.css')) return 'css';
    if (lower.endsWith('.json')) return 'json';
    if (lower.endsWith('.md')) return 'markdown';
    return 'plain';
  }

  const PY_KEYWORDS = new Set([
    'False', 'None', 'True', 'and', 'as', 'assert', 'async', 'await', 'break',
    'class', 'continue', 'def', 'del', 'elif', 'else', 'except', 'finally',
    'for', 'from', 'global', 'if', 'import', 'in', 'is', 'lambda', 'nonlocal',
    'not', 'or', 'pass', 'raise', 'return', 'try', 'while', 'with', 'yield'
  ]);
  const PY_BUILTINS = new Set([
    'abs', 'all', 'any', 'bool', 'dict', 'enumerate', 'float', 'int', 'len',
    'list', 'map', 'max', 'min', 'open', 'print', 'range', 'repr', 'round',
    'set', 'sorted', 'str', 'sum', 'super', 'tuple', 'type', 'zip', 'self', 'cls'
  ]);

  const JS_KEYWORDS = new Set([
    'async', 'await', 'break', 'case', 'catch', 'class', 'const', 'continue',
    'debugger', 'default', 'delete', 'do', 'else', 'enum', 'export', 'extends',
    'finally', 'for', 'from', 'function', 'if', 'implements', 'import', 'in',
    'instanceof', 'interface', 'let', 'new', 'of', 'private', 'protected',
    'public', 'readonly', 'return', 'static', 'switch', 'this', 'throw', 'try',
    'type', 'typeof', 'var', 'void', 'while', 'with', 'yield'
  ]);
  const JS_CONSTS = new Set(['true', 'false', 'null', 'undefined', 'NaN', 'Infinity']);

  function tokenizeWithRegex(code, regex, classifyFn) {
    let out = '';
    let lastIndex = 0;
    let match;
    regex.lastIndex = 0;
    while ((match = regex.exec(code)) !== null) {
      if (match.index > lastIndex) {
        out += escapeHtml(code.slice(lastIndex, match.index));
      }
      const cls = classifyFn(match, code);
      const escaped = escapeHtml(match[0]);
      out += cls ? `<span class="${cls}">${escaped}</span>` : escaped;
      lastIndex = regex.lastIndex;
      if (match[0].length === 0) {
        regex.lastIndex += 1;
      }
    }
    if (lastIndex < code.length) {
      out += escapeHtml(code.slice(lastIndex));
    }
    return out;
  }

  function highlightPython(code) {
    const rx = /(?:[frbuFRBU]{0,2})(?:'''[\s\S]*?'''|"""[\s\S]*?"""|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*')|#[^\n]*|@[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*|\b(?:0[xXbBoO][\da-fA-F_]+|\d+(?:\.\d+)?(?:[eE][+-]?\d+)?j?)\b|\b[A-Za-z_]\w*\b/g;
    return tokenizeWithRegex(code, rx, (m, src) => {
      const tok = m[0];
      const ch = tok[0];
      if (ch === '#') return 'tok-com';
      if (ch === '@') return 'tok-meta';
      if (ch === '"' || ch === "'" || (/^[frbuFRBU]{1,2}["']/.test(tok))) return 'tok-str';
      if (/^\d/.test(tok)) return 'tok-num';
      if (tok === 'True' || tok === 'False' || tok === 'None') return 'tok-const';
      if (PY_KEYWORDS.has(tok)) return 'tok-kw';
      if (PY_BUILTINS.has(tok)) return 'tok-fn';
      const prefix = src.slice(Math.max(0, m.index - 8), m.index);
      if (/\bdef\s+$/.test(prefix)) return 'tok-fn';
      if (/\bclass\s+$/.test(prefix)) return 'tok-type';
      return '';
    });
  }

  function highlightJs(code) {
    const rx = /\/\*[\s\S]*?\*\/|\/\/[^\n]*|`(?:\\.|[^`\\])*`|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|\b(?:0[xXbBoO][\da-fA-F_]+|\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\b|\b[A-Za-z_$][\w$]*\b/g;
    return tokenizeWithRegex(code, rx, (m, src) => {
      const tok = m[0];
      if (tok.startsWith('//') || tok.startsWith('/*')) return 'tok-com';
      if (tok[0] === '"' || tok[0] === "'" || tok[0] === '`') return 'tok-str';
      if (/^\d/.test(tok)) return 'tok-num';
      if (JS_CONSTS.has(tok)) return 'tok-const';
      if (JS_KEYWORDS.has(tok)) return 'tok-kw';
      const prefix = src.slice(Math.max(0, m.index - 11), m.index);
      if (/\bfunction\s+$/.test(prefix)) return 'tok-fn';
      if (/\b(?:class|interface|type)\s+$/.test(prefix)) return 'tok-type';
      return '';
    });
  }

  function highlightHtml(code) {
    const rx = /<!--[\s\S]*?-->|<!DOCTYPE[^>]*>|<\/?[A-Za-z][A-Za-z0-9:-]*|\b[A-Za-z_:][\w:.-]*(?=\s*=)|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'/gi;
    return tokenizeWithRegex(code, rx, (m) => {
      const tok = m[0];
      if (tok.startsWith('<!--')) return 'tok-com';
      if (tok.toUpperCase().startsWith('<!DOCTYPE')) return 'tok-meta';
      if (tok[0] === '<') return 'tok-tag';
      if (tok[0] === '"' || tok[0] === "'") return 'tok-str';
      return 'tok-attr';
    });
  }

  function highlightCss(code) {
    const rx = /\/\*[\s\S]*?\*\/|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|@[a-zA-Z-]+|--[A-Za-z0-9_-]+|#[0-9a-fA-F]{3,8}\b|\b\d+(?:\.\d+)?(?:px|rem|em|vh|vw|%|s|ms|deg|fr)?\b|[a-z-]+(?=\s*:)/g;
    return tokenizeWithRegex(code, rx, (m) => {
      const tok = m[0];
      if (tok.startsWith('/*')) return 'tok-com';
      if (tok[0] === '"' || tok[0] === "'") return 'tok-str';
      if (tok[0] === '@') return 'tok-meta';
      if (tok.startsWith('--')) return 'tok-type';
      if (tok[0] === '#' || /^\d/.test(tok)) return 'tok-num';
      return 'tok-attr';
    });
  }

  function highlightJson(code) {
    const rx = /"(?:\\.|[^"\\\n])*"(?=\s*:)|"(?:\\.|[^"\\\n])*"|\b(?:true|false|null)\b|-?\b\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\b/g;
    return tokenizeWithRegex(code, rx, (m, src) => {
      const tok = m[0];
      if (tok[0] === '"') {
        const after = src.slice(m.index + tok.length);
        return /^\s*:/.test(after) ? 'tok-attr' : 'tok-str';
      }
      if (tok === 'true' || tok === 'false' || tok === 'null') return 'tok-const';
      return 'tok-num';
    });
  }

  function highlightMarkdown(code) {
    const rx = /^```[^\n]*|^#{1,6}\s+[^\n]*|^>\s+[^\n]*|`[^`\n]+`|\[[^\]]+\]\([^)]+\)|\*\*[^*\n]+\*\*/gm;
    return tokenizeWithRegex(code, rx, (m) => {
      const tok = m[0];
      if (tok.startsWith('#')) return 'tok-meta';
      if (tok.startsWith('```') || tok.startsWith('`')) return 'tok-str';
      if (tok.startsWith('>')) return 'tok-com';
      if (tok.startsWith('[')) return 'tok-fn';
      if (tok.startsWith('**')) return 'tok-kw';
      return '';
    });
  }

  function renderSyntaxHighlight() {
    const viewer = $('viewer');
    const codeEl = $('highlightCode');
    const layer = $('highlightLayer');
    if (!viewer || !codeEl || !layer) return;

    const text = viewer.value || '';
    if (text.length > 200000) {
      codeEl.textContent = text + (text.endsWith('\n') ? ' ' : '');
    } else {
      const lang = detectLanguage(activeFile);
      let html = '';
      if (lang === 'python') html = highlightPython(text);
      else if (lang === 'js') html = highlightJs(text);
      else if (lang === 'html') html = highlightHtml(text);
      else if (lang === 'css') html = highlightCss(text);
      else if (lang === 'json') html = highlightJson(text);
      else if (lang === 'markdown') html = highlightMarkdown(text);
      else html = escapeHtml(text);

      if (text.endsWith('\n')) {
        html += ' ';
      }
      codeEl.innerHTML = html;
    }
    layer.scrollTop = viewer.scrollTop;
    layer.scrollLeft = viewer.scrollLeft;
  }

  function updateCursorStatus() {
    const cursorEl = $('statusBarCursor');
    const viewer = $('viewer');
    if (!cursorEl || !viewer || viewer.hidden || !activeFile) {
      if (cursorEl) cursorEl.textContent = '';
      return;
    }
    const pos = viewer.selectionStart || 0;
    const before = viewer.value.slice(0, pos);
    const lines = before.split('\n');
    const ln = lines.length;
    const col = lines[lines.length - 1].length + 1;
    cursorEl.textContent = `Ln ${ln}, Col ${col}`;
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
    const wrap = $('codeEditorWrap');
    const viewer = $('viewer');
    const toolbar = $('editorToolbar');
    const showWelcome = !activeFile && workspaceFiles.length === 0;
    if (welcome) welcome.hidden = !showWelcome;
    if (gutter) gutter.hidden = showWelcome;
    if (wrap) wrap.hidden = showWelcome;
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
    renderSyntaxHighlight();
    updateCursorStatus();
    updatePreviewButtons();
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
        const saveEl = $('saveStatus');
        const viewerEl = $('viewer');
        if (saveEl) saveEl.textContent = '';
        if (viewerEl) {
          viewerEl.value = workspaceFiles.length
            ? 'Select a file from Explorer to view or edit.'
            : '';
        }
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

    if (iconInfo.locked) {
      const lockBadge = document.createElement('span');
      lockBadge.className = 'tree-lock-badge';
      lockBadge.title = isSpecFile(fullPath) ? 'Read-Only Spec' : 'Protected Test File';
      lockBadge.appendChild(makeLockSvg());
      btn.appendChild(lockBadge);
    }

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
      const specSection = createFolderSection('group:.factory', '.factory/', 0, 'RO');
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
    updatePreviewButtons();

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
    const saveEl = $('saveStatus');
    if (saveEl) saveEl.textContent = '';
    if (!viewer) return;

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
    if (!viewer) return;
    updateLineGutter();
    renderSyntaxHighlight();
    updateCursorStatus();
    if (!canEditFile(activeFile)) return;
    const val = viewer.value;
    if (val === savedContents[activeFile]) {
      delete draftBuffers[activeFile];
    } else {
      draftBuffers[activeFile] = val;
    }
    const saveEl = $('saveStatus');
    if (saveEl) saveEl.textContent = '';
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

    const newRow = $('newFileRow');
    if (newRow) newRow.hidden = true;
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
      ensureAgentDrawerVisible();
      return;
    }
    Object.keys(savedContents).forEach((k) => delete savedContents[k]);
    Object.keys(draftBuffers).forEach((k) => delete draftBuffers[k]);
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
    unlockedTestFiles.clear();
    Object.keys(savedContents).forEach((k) => delete savedContents[k]);
    Object.keys(draftBuffers).forEach((k) => delete draftBuffers[k]);
    renderFileTree();
    renderEditorTabs();
    const saveEl = $('saveStatus');
    const viewerEl = $('viewer');
    const feedEl = $('feed');
    if (saveEl) saveEl.textContent = '';
    if (viewerEl) viewerEl.value = '';
    if (feedEl) feedEl.innerHTML = '';
    pendingToolPills = [];
    setSessionHeader('');
    resetStagePills();
    setStatus('Ready', '');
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
    resetStagePills();
    setStatus('Ready', '');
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

  function setTerminalRunning(running) {
    termRunning = running;
    const termStopBtn = $('termStopBtn');
    const cmdRunBtn = $('cmdRunBtn');
    const runTestsBtn = $('runTestsBtn');
    const runAppBtn = $('runAppBtn');
    const stdinBar = $('termStdinBar');
    const stdinEl = $('termStdinInput');
    if (termStopBtn) {
      termStopBtn.hidden = !running;
      termStopBtn.disabled = !running;
    }
    if (cmdRunBtn) cmdRunBtn.disabled = running;
    if (runTestsBtn) runTestsBtn.disabled = running;
    if (runAppBtn) runAppBtn.disabled = running;
    if (stdinBar) stdinBar.hidden = !running;
    if (stdinEl) {
      stdinEl.disabled = !running;
      if (running) stdinEl.focus();
    }
  }

  function hideTestSummary() {
    const badge = $('testBadge');
    const fixBtn = $('askAiFixBtn');
    const barTests = $('statusBarTests');
    if (badge) {
      badge.hidden = true;
      badge.textContent = '';
      badge.className = 'test-badge';
    }
    if (fixBtn) fixBtn.hidden = true;
    if (barTests) barTests.textContent = 'Tests: \u2014';
  }

  function parseUnittestSummary(output, exitCode) {
    const ranMatch = output.match(/Ran\s+(\d+)\s+tests?\s+in\s+[\d.]+s/i);
    const total = ranMatch ? parseInt(ranMatch[1], 10) : null;
    const failedMatch = output.match(/FAILED\s*\(([^)]+)\)/i);
    const hasOk = /^\s*OK(\s|$)/m.test(output);

    if (exitCode === 0 && hasOk && total !== null && total > 0) {
      return { passed: true, label: `\u2713 ${total} passed` };
    }
    if (exitCode === 0 && total === 0) {
      return { passed: false, label: '\u2715 0 tests ran' };
    }
    if (failedMatch) {
      return { passed: false, label: `\u2715 Failed (${failedMatch[1]})` };
    }
    const ok = exitCode === 0 && hasOk;
    return { passed: ok, label: ok ? '\u2713 Passed' : '\u2715 Failed' };
  }

  function updateTestSummary(output, exitCode) {
    lastTestOutput = output;
    const parsed = parseUnittestSummary(output, exitCode);
    const badge = $('testBadge');
    const fixBtn = $('askAiFixBtn');
    const barTests = $('statusBarTests');
    if (badge) {
      badge.textContent = parsed.label;
      badge.className = 'test-badge ' + (parsed.passed ? 'pass' : 'fail');
      badge.hidden = false;
    }
    if (fixBtn) {
      fixBtn.hidden = parsed.passed;
      fixBtn.disabled = false;
      fixBtn.textContent = 'Ask AI to Fix';
    }
    if (barTests) barTests.textContent = `Tests: ${parsed.label}`;
  }

  function appendTerminalText(text) {
    const outEl = $('cmdOutput');
    termBuffer += text;
    if (outEl) {
      outEl.textContent += text;
      outEl.scrollTop = outEl.scrollHeight;
    }
  }

  function clearTerminal() {
    termBuffer = '';
    lastTestOutput = '';
    const outEl = $('cmdOutput');
    if (outEl) outEl.textContent = 'PS workspace> ';
    hideTestSummary();
    if (!termRunning) {
      const statusEl = $('cmdStatus');
      if (statusEl) {
        statusEl.textContent = 'Idle';
        statusEl.className = 'runner-status';
      }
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
      const trimmedCommand = command.trim();
      hideTestSummary();
      termBuffer = '';
      outEl.textContent = `PS workspace> ${command}\n`;
      if (
        !workspaceFiles.includes('package.json') &&
        /^(?:npm|npx|yarn|pnpm|node)(?:\.cmd)?(?:\s|$)/i.test(trimmedCommand)
      ) {
        outEl.textContent += 'Static HTML/Python workspace: use Live Preview (HTML) or Run App (Python).\n';
      }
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
          if (!termBuffer.trim()) {
            let exitHint = `[process exited with code ${msg.code} — no output]`;
            if (
              msg.code === 0 &&
              /^python(?:\d+(?:\.\d+)?)?(?:\s+-u)?\s+(?!-)["']?[^\s"']+["']?(?:\s|$)/i.test(trimmedCommand)
            ) {
              exitHint += "\nTip: this file may only define functions; add an if __name__ == '__main__': block to make it runnable.";
            }
            appendTerminalText(`${exitHint}\n`);
          }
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

  function ensureBottomPanelVisible() {
    const panel = $('bottomPanel');
    const resizer = $('bottomResizer');
    const btn = $('toggleBottomBtn');
    if (panel && panel.classList.contains('collapsed')) {
      panel.classList.remove('collapsed');
      if (resizer) resizer.hidden = false;
      if (btn) {
        btn.classList.add('active');
        btn.setAttribute('aria-pressed', 'true');
        btn.setAttribute('aria-expanded', 'true');
      }
    }
  }

  async function runWorkspaceCommand(presetCmd = null, mode = 'command') {
    ensureBottomPanelVisible();
    const input = $('cmdInput');
    const outEl = $('cmdOutput');
    const statusEl = $('cmdStatus');
    const command = (presetCmd !== null ? presetCmd : input.value).trim();

    if (!command) {
      statusEl.textContent = 'Empty command';
      statusEl.className = 'runner-status fail';
      outEl.textContent = 'PS workspace> Please enter a command to run inside workspace/.';
      return -1;
    }

    const savedOk = await ensureSavedBeforeRun();
    if (!savedOk) {
      statusEl.textContent = 'Save failed';
      statusEl.className = 'runner-status fail';
      outEl.textContent = `PS workspace> ${command}\nAborted: Could not auto-save unsaved file edits.`;
      return -1;
    }

    input.value = command;
    return startTerminalCommand(command, mode);
  }

  async function runTestsInTerminal() {
    ensureBottomPanelVisible();
    switchBottomTab('terminal');
    return runWorkspaceCommand('python -m unittest discover -v', 'tests');
  }

  async function runDetectedApp() {
    ensureBottomPanelVisible();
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
    const htmlFile = getPreviewHtmlFile();
    if (htmlFile) {
      openWorkspacePreview();
      const statusEl = $('cmdStatus');
      statusEl.textContent = 'Opened Web Preview';
      statusEl.className = 'runner-status ok';
      $('cmdOutput').textContent = `PS workspace> Detected ${htmlFile} \u2014 opened /workspace-preview/${htmlFile} in a new tab.`;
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
      $('cmdOutput').textContent = 'PS workspace> No index.html or runnable Python file found in workspace/.';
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
      ensureAgentDrawerVisible();
      addFeedText(`Quick Fix (${data.status || 'done'}):`, data.summary || 'Applied repair pass.', data.success ? 'pass' : '');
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
        currentStageKey = data.stage_key;
        currentStageIndex = data.stage_index || 1;
        stageStepCounts[currentStageKey] = 0;
        setStageState(data.stage_key, 'active', 'Running\u2026', data.stage_index);
        updateStageHeaderProgress();
        addFeedText(`[${data.stage_index}/5] ${data.stage_title}`, '', 'stage');
      } else if (data.type === 'tool_call') {
        const key = data.stage_key || currentStageKey;
        if (key) {
          stageStepCounts[key] = (stageStepCounts[key] || 0) + 1;
          updateStageHeaderProgress();
        }
        createToolPill(data);
      } else if (data.type === 'tool_result') {
        applyToolResultToPill(data);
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
      } else if (data.type === 'approval_required') {
        setStatus('Approval Needed', 'running');
        ensureAgentDrawerVisible();
        createApprovalCard(
          'QA Command Approval Required',
          String(data.command || ''),
          'Approve',
          'Deny',
          submitApproval
        );
      } else if (data.type === 'spec_approval_required') {
        setStatus('Spec Review', 'running');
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
        completedStagesCount = Math.min(5, completedStagesCount + 1);
        if (data.skipped) {
          setStageState(data.stage_key, 'skipped', data.summary || 'Skipped', data.stage_index);
          addFeedText(`${data.stage_title}:`, `SKIPPED (${data.summary || 'Reused Existing Spec'})`);
        } else {
          setStageState(
            data.stage_key,
            data.success ? 'pass' : 'fail',
            `${data.steps_used} steps \u00b7 ${data.elapsed_sec}s`,
            data.stage_index
          );
          if (!data.success) {
            addFeedText(
              `${data.stage_title}:`,
              `FAILED (${data.steps_used} steps, ${data.elapsed_sec}s)`,
              'err'
            );
          }
        }
        if (typeof data.stage_index === 'number') {
          setProgressBar(data.stage_index * 20, data.success || data.skipped ? 'running' : 'error');
        }
        await refreshWorkspace(false);
      } else if (data.type === 'pipeline_done') {
        setStatus('Stage 5/5 \u00b7 Done', 'done');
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
      if (data.prompt) {
        setSessionHeader(data.prompt);
      }
      const feedEl = $('feed');
      if (feedEl) feedEl.innerHTML = '';
      pendingToolPills = [];
      resetStagePills();
      setStatus('Running Pipeline...', 'running');
      updatePromptControls();
      updateEditorChrome();
      ensureAgentDrawerVisible();
      await connectFactoryStream(data.session_id, -1);
    } catch (_err) {
      clearStaleSessionState('Ready');
    }
  }

  function renderUserPromptCard(promptText) {
    const feed = $('feed');
    if (!feed) return;
    const emptyEl = $('agentStreamEmpty');
    if (emptyEl) emptyEl.hidden = true;
    const card = document.createElement('div');
    card.className = 'session-prompt-card user-prompt-card';
    const label = document.createElement('div');
    label.className = 'prompt-card-label';
    label.textContent = 'User';
    const body = document.createElement('div');
    body.className = 'prompt-card-text';
    body.textContent = promptText;
    card.appendChild(label);
    card.appendChild(body);
    feed.appendChild(card);
    scrollAgentStreamToBottom();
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
    lastEventIndex = -1;
    const feedEl = $('feed');
    if (feedEl) feedEl.innerHTML = '';
    pendingToolPills = [];
    setSessionHeader(prompt);
    resetStagePills();
    setStatus(iterate ? 'Iterating Pipeline...' : 'Running Pipeline...', 'running');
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
        setStatus('Error', 'error');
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
        setStatus('Error', 'error');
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
      setStatus('Error', 'error');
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

  function wireEventListeners() {
    on($('undoBtn'), 'click', undoLast);
    on($('resetBtn'), 'click', resetWorkspace);
    on($('livePreviewBtn'), 'click', openWorkspacePreview);
    on($('openPreviewBtn'), 'click', openWorkspacePreview);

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
      on(viewer, 'click', updateCursorStatus);
      on(viewer, 'keyup', updateCursorStatus);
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

    on($('runTestsBtn'), 'click', runTestsInTerminal);
    on($('runAppBtn'), 'click', runDetectedApp);
    on($('termStopBtn'), 'click', stopTerminalProcess);
    on($('termClearBtn'), 'click', clearTerminal);
    on($('askAiFixBtn'), 'click', askAiToFix);
    on($('cmdRunBtn'), 'click', () => runWorkspaceCommand());
    on($('cmdInput'), 'keydown', (e) => {
      if (e.key === 'Enter') runWorkspaceCommand();
    });

    const termStdin = $('termStdinInput');
    if (termStdin) {
      on(termStdin, 'keydown', (e) => {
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
    }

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
