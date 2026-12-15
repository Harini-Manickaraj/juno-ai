import { escapeHtml, highlightCode } from './highlight.js';
import { getToolDisplayMeta, makeToolSvg, summarizeToolArgs } from './tool_meta.js';

export { escapeHtml };

export function isSpecFile(path) {
  return Boolean(path && path.toLowerCase().startsWith('.factory/'));
}

export function isTestFile(path) {
  if (!path || isSpecFile(path)) return false;
  const base = path.split('/').pop().toLowerCase();
  return base.startsWith('test_') && base.endsWith('.py');
}

export function isTraceabilityFile(path) {
  return Boolean(path && path.toLowerCase() === '.factory/05_traceability.md');
}

export function isReviewFile(path) {
  return Boolean(path && path.toLowerCase() === '.factory/06_review.md');
}

export function isRenderableFactoryArtifact(path) {
  return isTraceabilityFile(path) || isReviewFile(path);
}

function splitMarkdownTableRow(line) {
  let trimmed = line.trim();
  if (trimmed.startsWith('|')) trimmed = trimmed.slice(1);
  if (trimmed.endsWith('|')) trimmed = trimmed.slice(0, -1);
  return trimmed.split('|').map((cell) => cell.trim());
}

function isMarkdownTableSeparator(line) {
  const trimmed = line.trim();
  if (!trimmed.includes('-')) return false;
  return /^\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?$/.test(trimmed);
}

function formatTraceCell(cellText) {
  const escaped = escapeHtml(cellText);
  if (cellText === 'COVERED') {
    return `<span class="trace-badge trace-covered">${escaped}</span>`;
  }
  if (cellText === 'GAP') {
    return `<span class="trace-badge trace-gap">${escaped}</span>`;
  }
  return escaped;
}

export function renderTraceabilityHtml(markdownText) {
  const lines = String(markdownText ?? '').replace(/\r\n/g, '\n').split('\n');
  const out = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    const next = i + 1 < lines.length ? lines[i + 1] : '';

    if (line.includes('|') && isMarkdownTableSeparator(next)) {
      const headers = splitMarkdownTableRow(line);
      out.push('<table class="traceability-table"><thead><tr>');
      headers.forEach((h) => {
        out.push(`<th>${escapeHtml(h)}</th>`);
      });
      out.push('</tr></thead><tbody>');
      i += 2;
      while (i < lines.length && lines[i].includes('|') && lines[i].trim() !== '') {
        const cells = splitMarkdownTableRow(lines[i]);
        out.push('<tr>');
        for (let c = 0; c < headers.length; c += 1) {
          out.push(`<td>${formatTraceCell(cells[c] ?? '')}</td>`);
        }
        out.push('</tr>');
        i += 1;
      }
      out.push('</tbody></table>');
      continue;
    }

    const trimmed = line.trim();
    if (!trimmed) {
      i += 1;
      continue;
    }
    if (trimmed.startsWith('### ')) {
      out.push(`<h3>${escapeHtml(trimmed.slice(4))}</h3>`);
    } else if (trimmed.startsWith('## ')) {
      out.push(`<h2>${escapeHtml(trimmed.slice(3))}</h2>`);
    } else if (trimmed.startsWith('# ')) {
      out.push(`<h1>${escapeHtml(trimmed.slice(2))}</h1>`);
    } else {
      out.push(`<p>${escapeHtml(trimmed)}</p>`);
    }
    i += 1;
  }

  return out.join('') || '<p>No traceability data found.</p>';
}

export function renderReviewFindingsHtml(markdownText) {
  const lines = String(markdownText ?? '').replace(/\r\n/g, '\n').split('\n');
  const rows = lines.map((rawLine) => {
    const trimmed = rawLine.trimStart();
    if (!trimmed) {
      return '<div class="review-line review-spacer">&nbsp;</div>';
    }
    if (
      trimmed.startsWith('BLOCKING:') ||
      /^[-*]\s*(?:BLOCKING:|\[BLOCKING\])/.test(trimmed) ||
      trimmed.startsWith('[BLOCKING]')
    ) {
      return (
        `<div class="review-line review-blocking">` +
        `<span class="review-blocking-badge">BLOCKING</span>${escapeHtml(trimmed)}` +
        `</div>`
      );
    }
    if (/^#{1,3}\s+/.test(trimmed)) {
      return `<div class="review-line review-heading">${escapeHtml(trimmed.replace(/^#{1,3}\s+/, ''))}</div>`;
    }
    return `<div class="review-line">${escapeHtml(rawLine)}</div>`;
  });
  return `<div class="review-findings">${rows.join('')}</div>`;
}

export function getFileIconInfo(path, unlockedTestFiles) {
  const base = path.split('/').pop().toLowerCase();
  if (isSpecFile(path)) {
    return { badge: base.endsWith('.md') ? 'MD' : 'SPC', cls: 'spec', locked: true };
  }
  if (base.startsWith('test_') && base.endsWith('.py')) {
    return { badge: 'TST', cls: 'test', locked: !(unlockedTestFiles && unlockedTestFiles.has(path)) };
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

export function makeLockSvg() {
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

export function renderSyntaxHighlight(activeFile) {
  const viewer = document.getElementById('viewer');
  const codeEl = document.getElementById('highlightCode');
  const layer = document.getElementById('highlightLayer');
  if (!viewer || !codeEl || !layer) return;

  const text = viewer.value || '';
  if (text.length > 200000) {
    codeEl.textContent = text + (text.endsWith('\n') ? ' ' : '');
  } else {
    let html = highlightCode(text, activeFile);
    if (text.endsWith('\n')) {
      html += ' ';
    }
    codeEl.innerHTML = html;
  }
  layer.scrollTop = viewer.scrollTop;
  layer.scrollLeft = viewer.scrollLeft;
}

export function updateLineGutter() {
  const viewer = document.getElementById('viewer');
  const gutter = document.getElementById('lineGutter');
  if (!viewer || !gutter) return;
  const count = Math.max(1, viewer.value.split('\n').length);
  const lines = new Array(count);
  for (let i = 0; i < count; i += 1) {
    lines[i] = String(i + 1);
  }
  gutter.textContent = lines.join('\n');
  gutter.scrollTop = viewer.scrollTop;
}

export function updateCursorStatus(activeFile) {
  const cursorEl = document.getElementById('statusBarCursor');
  const viewer = document.getElementById('viewer');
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

export function updateBreadcrumb(activeFile, workspaceName = 'workspace') {
  const el = document.getElementById('editorBreadcrumb');
  if (!el) return;
  el.innerHTML = '';
  const rootSpan = document.createElement('span');
  rootSpan.className = 'crumb-muted';
  rootSpan.textContent = workspaceName || 'workspace';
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

export function renderDiff(diffText) {
  const container = document.getElementById('diffViewer');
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

export function scrollAgentStreamToBottom() {
  const stream = document.getElementById('agentStream');
  if (stream) {
    stream.scrollTop = stream.scrollHeight;
  }
}

export function appendFeedNode(node, cls = '') {
  const feed = document.getElementById('feed');
  if (!feed) return;
  const emptyEl = document.getElementById('agentStreamEmpty');
  if (emptyEl) emptyEl.hidden = true;
  const card = document.createElement('div');
  card.className = 'event-card' + (cls ? ' ' + cls : '');
  card.appendChild(node);
  feed.appendChild(card);
  scrollAgentStreamToBottom();
}

export function addFeedText(title, bodyText = '', cls = '') {
  const wrap = document.createElement('div');
  const strong = document.createElement('strong');
  strong.textContent = title;
  wrap.appendChild(strong);
  if (bodyText) {
    wrap.appendChild(document.createTextNode(' ' + bodyText));
  }
  appendFeedNode(wrap, cls);
}

export function renderUserPromptCard(promptText) {
  const feed = document.getElementById('feed');
  if (!feed) return;
  const emptyEl = document.getElementById('agentStreamEmpty');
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

export function createToolPill(data, pendingToolPills) {
  const feed = document.getElementById('feed');
  if (!feed) return null;
  const emptyEl = document.getElementById('agentStreamEmpty');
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

export function applyToolResultToPill(data, pendingToolPills) {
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
    pill = createToolPill({ tool: toolName, role: data.role || 'Agent', args: {} }, pendingToolPills);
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

export function showConfirmModal({ title = 'Confirm Action', message = '', confirmLabel = 'Confirm', danger = false }) {
  return new Promise((resolve) => {
    const backdrop = document.getElementById('confirmModal');
    const titleEl = document.getElementById('confirmModalTitle');
    const msgEl = document.getElementById('confirmModalMessage');
    const okBtn = document.getElementById('confirmModalOkBtn');
    const cancelBtn = document.getElementById('confirmModalCancelBtn');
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

export function renderEditorTabs({ openTabs, activeFile, unlockedTestFiles, isFileDirty, onSelect, onClose }) {
  const bar = document.getElementById('editorTabs');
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

    const iconInfo = getFileIconInfo(path, unlockedTestFiles);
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

    selectBtn.addEventListener('click', () => onSelect(path));

    const closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'tab-close-btn';
    closeBtn.title = `Close ${path}`;
    closeBtn.setAttribute('aria-label', `Close ${path}`);
    closeBtn.textContent = '\u2715';
    closeBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      onClose(path);
    });

    tab.appendChild(selectBtn);
    tab.appendChild(closeBtn);
    bar.appendChild(tab);
  });
}

function createTreeFileItem(fullPath, displayName, depth, { activeFile, unlockedTestFiles, isFileDirty, onSelect }) {
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.dataset.path = fullPath;
  btn.className = 'tree-file-btn' + (fullPath === activeFile ? ' active' : '');
  btn.style.paddingLeft = `${depth * 12 + 8}px`;
  btn.title = isSpecFile(fullPath) ? `${fullPath} (Read-Only Spec)` : fullPath;

  const iconInfo = getFileIconInfo(fullPath, unlockedTestFiles);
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

  btn.addEventListener('click', () => onSelect(fullPath));
  return btn;
}

function createFolderSection(folderKey, labelText, depth, collapsedFolders, roLabel = '') {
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

function renderWorkspaceBranch(container, paths, prefix, depth, ctx) {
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
    const section = createFolderSection('dir:' + nextPrefix, dir + '/', depth, ctx.collapsedFolders);
    renderWorkspaceBranch(section.children, folders.get(dir), nextPrefix, depth + 1, ctx);
    container.appendChild(section.wrapper);
  });

  files.sort((a, b) => a.name.localeCompare(b.name)).forEach((item) => {
    container.appendChild(createTreeFileItem(item.fullPath, item.name, depth, ctx));
  });
}

export function renderFileTree(ctx) {
  const tree = document.getElementById('fileTree');
  if (!tree) return;
  tree.innerHTML = '';

  if (ctx.workspaceFiles.length === 0) {
    const empty = document.createElement('div');
    empty.className = 'tree-empty';
    empty.textContent = 'No workspace files yet.';
    tree.appendChild(empty);
    return;
  }

  const specFiles = ctx.workspaceFiles.filter((f) => isSpecFile(f)).sort();
  const sourceFiles = ctx.workspaceFiles.filter((f) => !isSpecFile(f));

  if (specFiles.length > 0) {
    const specSection = createFolderSection('group:.factory', '.factory/', 0, ctx.collapsedFolders, 'RO');
    specFiles.forEach((f) => {
      specSection.children.appendChild(createTreeFileItem(f, f.slice('.factory/'.length), 1, ctx));
    });
    tree.appendChild(specSection.wrapper);
  }

  if (sourceFiles.length > 0) {
    const rootLabel = `${ctx.workspaceName || 'workspace'}/`;
    const wsSection = createFolderSection('group:workspace', rootLabel, 0, ctx.collapsedFolders);
    renderWorkspaceBranch(wsSection.children, sourceFiles, '', 1, ctx);
    tree.appendChild(wsSection.wrapper);
  }
}
