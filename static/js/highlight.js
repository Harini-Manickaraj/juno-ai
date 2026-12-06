export function escapeHtml(text) {
  return String(text ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

export function detectLanguage(path) {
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

export function highlightCode(text, filePath) {
  const lang = detectLanguage(filePath);
  if (lang === 'python') return highlightPython(text);
  if (lang === 'js') return highlightJs(text);
  if (lang === 'html') return highlightHtml(text);
  if (lang === 'css') return highlightCss(text);
  if (lang === 'json') return highlightJson(text);
  if (lang === 'markdown') return highlightMarkdown(text);
  return escapeHtml(text);
}
