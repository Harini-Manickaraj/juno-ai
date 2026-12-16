let sessionToken = '';

export function readMetaToken() {
  if (typeof document === 'undefined') return '';
  const meta = document.querySelector('meta[name="juno-session-token"]');
  if (meta && meta.content) return meta.content;
  if (typeof window !== 'undefined' && typeof window.__JUNO_SESSION_TOKEN__ === 'string') {
    return window.__JUNO_SESSION_TOKEN__;
  }
  return '';
}

export async function getSessionToken(forceRefresh = false) {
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
      const parsedMeta = doc.querySelector('meta[name="juno-session-token"]');
      if (parsedMeta && parsedMeta.content) {
        fresh = parsedMeta.content;
      }
    } catch (_err) {
      const m = htmlText.match(/<meta\s+name=["']juno-session-token["']\s+content=["']([^"']+)["']/i);
      if (m) fresh = m[1];
    }
    if (fresh) {
      sessionToken = fresh;
      const meta = document.querySelector('meta[name="juno-session-token"]');
      if (meta) {
        meta.content = sessionToken;
      }
    }
  }
  return sessionToken;
}

export async function apiFetch(url, options = {}) {
  const token = await getSessionToken(false);
  const headers = new Headers(options.headers || {});
  if (token) {
    headers.set('X-Juno-Token', token);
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
          retryHeaders.set('X-Juno-Token', fresh);
          return fetch(url, { ...options, headers: retryHeaders, _retriedToken: true });
        }
      }
    } catch (_err) {
      // Non-JSON 403; return original response
    }
  }
  return res;
}

export function clearCachedSessionToken() {
  sessionToken = '';
}

export async function exportWorkspaceBranch(payload) {
  const res = await apiFetch('/api/workspace/export-branch', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload || {})
  });
  let data = {};
  try {
    data = await res.json();
  } catch (_err) {
    data = {};
  }
  if (!res.ok) {
    const detail = (data && data.detail) || `Export failed (HTTP ${res.status})`;
    throw new Error(detail);
  }
  return data;
}

export async function browseWorkspaceFolders(path = '') {
  const qs = path ? `?path=${encodeURIComponent(path)}` : '';
  const res = await apiFetch(`/api/workspace/browse${qs}`);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error((data && data.detail) || `Failed to browse folder (HTTP ${res.status})`);
  }
  return data;
}

export async function pickNativeWorkspaceFolder(initialDir = '') {
  const res = await apiFetch('/api/workspace/pick-native', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ initial_dir: initialDir || '' })
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error((data && data.detail) || `Native folder picker failed (HTTP ${res.status})`);
  }
  return data;
}

export async function createWorkspaceSubfolder(parent, name) {
  const res = await apiFetch('/api/workspace/mkdir', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ parent: parent || '', name })
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error((data && data.detail) || `Create folder failed (HTTP ${res.status})`);
  }
  return data;
}

export async function selectWorkspaceFolder(path, createIfMissing = false) {
  const res = await apiFetch('/api/workspace/select', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ path, create_if_missing: Boolean(createIfMissing) })
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error((data && data.detail) || `Switch workspace failed (HTTP ${res.status})`);
  }
  return data;
}

export async function fetchAgenticState() {
  const res = await apiFetch('/api/agentic/state');
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error((data && data.detail) || `Failed to load agentic state (HTTP ${res.status})`);
  }
  return data;
}

export async function fetchKnowledgeGraph() {
  const res = await apiFetch('/api/knowledge-graph');
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error((data && data.detail) || `Failed to load knowledge graph (HTTP ${res.status})`);
  }
  return data;
}

export async function fetchKnowledgeGraphBlastRadius(filePath) {
  const qs = `?file=${encodeURIComponent(filePath || '')}`;
  const res = await apiFetch(`/api/workspace/knowledge-graph/blast-radius${qs}`);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error((data && data.detail) || `Failed to load blast radius (HTTP ${res.status})`);
  }
  return data;
}

export async function runAgenticLoop(payload) {
  const res = await apiFetch('/api/agentic/run', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload || {})
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error((data && data.detail) || `Agentic run failed (HTTP ${res.status})`);
  }
  return data;
}

export async function approveAgenticPlan(payload = {}) {
  const res = await apiFetch('/api/agentic/approve-plan', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload || {})
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error((data && data.detail) || `Approve plan failed (HTTP ${res.status})`);
  }
  return data;
}

export async function rewindWorkspace(payload = {}) {
  const res = await apiFetch('/api/workspace/rewind', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload || {})
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error((data && data.detail) || `Rewind failed (HTTP ${res.status})`);
  }
  return data;
}

export async function runSlashCommand(command, maxSteps = 24) {
  const res = await apiFetch('/api/slash', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ command, max_steps: maxSteps })
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error((data && data.detail) || `Slash command failed (HTTP ${res.status})`);
  }
  return data;
}

export async function fetchFactoryTrace(sessionId) {
  const res = await apiFetch(`/api/factory/trace/${encodeURIComponent(sessionId)}`);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error((data && data.detail) || `Failed to load session trace (HTTP ${res.status})`);
  }
  return data;
}
