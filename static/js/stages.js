export const BASE_TITLE = 'Juno AI — Agentic SDLC Workbench';
export const STAGE_KEYS = ['analyst', 'architect', 'developer', 'qa_debugger', 'writer', 'reviewer'];
export const STAGE_SHORT_NAMES = {
  analyst: 'Analyst',
  architect: 'Architect',
  developer: 'Developer',
  qa_debugger: 'QA',
  writer: 'Writer',
  reviewer: 'Review'
};
export const STAGE_ACTIVE_LABELS = {
  analyst: 'Writing requirements\u2026',
  architect: 'Designing file layout\u2026',
  developer: 'Writing code and tests\u2026',
  qa_debugger: 'Running unit tests\u2026',
  writer: 'Writing README\u2026',
  reviewer: 'Reviewing code\u2026'
};

export function formatFriendlyError(rawError, httpStatus = null) {
  const text = String(rawError || '').trim();
  const upper = text.toUpperCase();
  if (text && (upper.includes('JUNO_APP_PASSWORD') || upper.includes('MISCONFIGURED'))) {
    return text;
  }
  if (
    httpStatus === 429 ||
    upper.includes('429') ||
    upper.includes('RESOURCE_EXHAUSTED') ||
    upper.includes('QUOTA EXCEEDED') ||
    upper.includes('RATE LIMIT')
  ) {
    return 'Gemini quota reached. Try again after quota reset or check API billing.';
  }
  if (
    httpStatus === 503 ||
    upper.includes('503') ||
    upper.includes('UNAVAILABLE') ||
    upper.includes('HIGH DEMAND') ||
    upper.includes('OVERLOADED')
  ) {
    return 'Gemini service is temporarily busy (503). Please wait a moment and try again.';
  }
  return text || (httpStatus ? `Request failed (HTTP ${httpStatus}).` : 'An unexpected error occurred.');
}

export function formatTokens(tokens) {
  const n = Number(tokens || 0);
  if (!Number.isFinite(n) || n <= 0) return '0 tok';
  return `${Math.round(n).toLocaleString('en-US')} tok`;
}

export function formatStageMeta(data = {}) {
  if (data.skipped) {
    return data.summary || 'Skipped';
  }
  const steps = Number(data.steps_used || 0);
  const tokText = formatTokens(data.total_tokens);
  const elapsed = data.elapsed_sec ?? 0;
  return `${steps} steps \u00b7 ${tokText} \u00b7 ${elapsed}s`;
}

export function setProgressBar(percent, cls = '') {
  const fill = document.getElementById('stageProgressFill');
  const pill = document.getElementById('stageProgressPill');
  if (fill) {
    fill.style.width = `${Math.max(0, Math.min(100, percent))}%`;
    fill.className = 'stage-progress-fill' + (cls ? ' ' + cls : '');
  }
  if (pill) {
    pill.className = 'stage-progress-pill' + (cls ? ' ' + cls : '');
  }
}

export function setStatus(text, cls = '', state = {}) {
  const badge = document.getElementById('statusBadge');
  const barState = document.getElementById('statusBarState');
  const dot = document.getElementById('sessionStatusDot');
  const isPipelineRunning = Boolean(state.isPipelineRunning);
  const currentStageIndex = Number(state.currentStageIndex || 0);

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
    const pct = currentStageIndex > 0 ? Math.max(12, Math.round((currentStageIndex / STAGE_KEYS.length) * 100)) : 100;
    setProgressBar(pct, 'error');
  } else if (!cls && !isPipelineRunning) {
    setProgressBar(0, '');
  }
  document.title = isPipelineRunning ? `[Running] ${BASE_TITLE}` : BASE_TITLE;
}

export function setStageState(stageKey, stateClass, metaText, stageIndex, completedStagesCount = 0) {
  const pill = document.getElementById('pill-' + stageKey);
  if (pill) {
    pill.className = 'stage-pill' + (stateClass ? ' ' + stateClass : '');
    const meta = pill.querySelector('.stage-meta');
    if (meta) meta.textContent = metaText;
  }
  if (typeof stageIndex === 'number') {
    const stageBar = document.getElementById('statusBarStage');
    if (stageBar) stageBar.textContent = `Stage ${stageIndex}/${STAGE_KEYS.length}`;
  }
  const checklistProg = document.getElementById('checklistProgress');
  if (checklistProg) {
    checklistProg.textContent = `${completedStagesCount}/${STAGE_KEYS.length}`;
  }
}

export function resetStagePills(state) {
  if (state) {
    state.currentStageKey = null;
    state.currentStageIndex = 0;
    state.completedStagesCount = 0;
    state.stageStepCounts = {};
    state.stageStatusOverrides = {};
  }
  STAGE_KEYS.forEach((key) => setStageState(key, '', 'Waiting', undefined, 0));
  const stageBar = document.getElementById('statusBarStage');
  if (stageBar) stageBar.textContent = `Stage 0/${STAGE_KEYS.length}`;
  const checklistProg = document.getElementById('checklistProgress');
  if (checklistProg) checklistProg.textContent = `0/${STAGE_KEYS.length}`;
  setProgressBar(0, '');
}

export function updateStageHeaderProgress(state) {
  const currentStageKey = state && state.currentStageKey;
  const currentStageIndex = state && state.currentStageIndex;
  if (!currentStageKey || !currentStageIndex) return;

  const steps = (state.stageStepCounts && state.stageStepCounts[currentStageKey]) || 0;
  const activeText =
    (state.stageStatusOverrides && state.stageStatusOverrides[currentStageKey]) ||
    STAGE_ACTIVE_LABELS[currentStageKey] ||
    'Working\u2026';
  const stepLabel = `${steps} ${steps === 1 ? 'step' : 'steps'}`;
  const badge = document.getElementById('statusBadge');
  if (badge) {
    badge.textContent = `Stage ${currentStageIndex}/${STAGE_KEYS.length} \u00b7 ${activeText} (${stepLabel})`;
    badge.className = 'badge running';
  }
  const activePill = document.getElementById('pill-' + currentStageKey);
  if (activePill && activePill.classList.contains('active')) {
    const meta = activePill.querySelector('.stage-meta');
    if (meta) meta.textContent = activeText;
  }
  const slice = 100 / STAGE_KEYS.length;
  const basePct = (currentStageIndex - 1) * slice;
  const withinSlice = Math.min(slice - 2, 4 + steps * 2);
  setProgressBar(Math.round(basePct + withinSlice), 'running');
}
