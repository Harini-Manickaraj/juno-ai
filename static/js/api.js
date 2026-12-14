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
