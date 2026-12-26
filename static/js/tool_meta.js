export function summarizeToolArgs(args) {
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

export function getToolDisplayMeta(toolName, args) {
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
    if (cmd.includes('pytest')) {
      return { action: 'Run Tests', target: 'pytest', icon: 'test' };
    }
    return { action: 'Run Command', target: cmd, icon: 'cmd' };
  }
  return { action: toolName || 'Tool', target: '', icon: 'tool' };
}

export function makeToolSvg(kind) {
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
