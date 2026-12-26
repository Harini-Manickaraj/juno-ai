export function parseUnittestSummary(output, exitCode) {
  const clean = String(output || '').replace(/\x1b\[[0-9;]*[A-Za-z]/g, '');

  // unittest summary format
  const ranMatch = clean.match(/Ran\s+(\d+)\s+tests?\s+in\s+[\d.]+s/i);
  if (ranMatch) {
    const total = parseInt(ranMatch[1], 10);
    const failedMatch = clean.match(/FAILED\s*\(([^)]+)\)/i);
    const hasOk = /^\s*OK(\s|$)/m.test(clean);
    const counts = { passed: 0, failed: 0, errors: 0, skipped: 0 };
    const detail = failedMatch
      ? failedMatch[1]
      : ((clean.match(/^\s*OK\s*\(([^)]+)\)/m) || [])[1] || '');
    if (detail) {
      const fM = detail.match(/failures=(\d+)/i);
      const eM = detail.match(/errors=(\d+)/i);
      const sM = detail.match(/skipped=(\d+)/i);
      if (fM) counts.failed = parseInt(fM[1], 10);
      if (eM) counts.errors = parseInt(eM[1], 10);
      if (sM) counts.skipped = parseInt(sM[1], 10);
    }
    if (hasOk || failedMatch) {
      counts.passed = Math.max(0, total - counts.failed - counts.errors - counts.skipped);
    }
    if (exitCode === 0 && total === 0) {
      return { passed: false, label: '\u2715 0 tests ran', counts, exit_code: exitCode };
    }
    if (exitCode === 0 && /^\s*OK\s*$/m.test(clean) && total > 0) {
      return { passed: true, label: `\u2713 ${total} passed`, counts, exit_code: exitCode };
    }
    if (failedMatch) {
      return { passed: false, label: `\u2715 Failed (${failedMatch[1]})`, counts, exit_code: exitCode };
    }
    const ok = exitCode === 0 && hasOk && counts.failed === 0 && counts.errors === 0 && counts.skipped === 0 && total > 0;
    return {
      passed: ok,
      label: ok ? `\u2713 ${total} passed` : (counts.skipped ? `\u2715 Skipped (${counts.skipped})` : '\u2715 Failed'),
      counts,
      exit_code: exitCode,
    };
  }

  // pytest summary format (pick bottom-most summary line)
  const pytestRe = /^\s*(?:=+\s*)?(no tests ran|\d+\s+(?:passed|failed|errors?|skipped|xfailed|xpassed|warnings?|deselected)(?:,\s*\d+\s+[A-Za-z_ ]+)*)(?:\s+in\s+[\d.]+s?(?:\s*\(\d+:\d{2}:\d{2}\))?)?(?:\s*=+)?\s*$/gim;
  let lastPytest = null;
  let match;
  while ((match = pytestRe.exec(clean)) !== null) {
    const headline = match[1].trim();
    if (/^no tests ran$/i.test(headline) || /\bin\s+[\d.]+s?/i.test(match[0])) {
      lastPytest = headline;
    }
  }
  if (lastPytest) {
    const counts = { passed: 0, failed: 0, errors: 0, skipped: 0 };
    if (/^no tests ran$/i.test(lastPytest)) {
      return { passed: false, label: '\u2715 0 tests ran', counts, exit_code: exitCode };
    }
    const countRe = /\b(\d+)\s+(passed|failed|errors?|skipped)\b/gi;
    let cm;
    while ((cm = countRe.exec(lastPytest)) !== null) {
      const n = parseInt(cm[1], 10);
      const kind = cm[2].toLowerCase();
      if (kind === 'passed') counts.passed = n;
      else if (kind === 'failed') counts.failed = n;
      else if (kind === 'error' || kind === 'errors') counts.errors = n;
      else if (kind === 'skipped') counts.skipped = n;
    }
    const ok = exitCode === 0 && counts.passed > 0 && counts.failed === 0 && counts.errors === 0;
    const parts = [];
    if (counts.passed) parts.push(`${counts.passed} passed`);
    if (counts.failed) parts.push(`${counts.failed} failed`);
    if (counts.errors) parts.push(`${counts.errors} ${counts.errors === 1 ? 'error' : 'errors'}`);
    if (counts.skipped) parts.push(`${counts.skipped} skipped`);
    const summaryLabel = parts.join(', ') || lastPytest;
    return {
      passed: ok,
      label: ok ? `\u2713 ${summaryLabel}` : `\u2715 ${summaryLabel}`,
      counts,
      exit_code: exitCode,
    };
  }

  const hasOk = /^\s*OK(\s|$)/m.test(clean);
  const ok = exitCode === 0 && hasOk;
  return {
    passed: ok,
    label: ok ? '\u2713 Passed' : '\u2715 Failed',
    counts: { passed: 0, failed: 0, errors: 0, skipped: 0 },
    exit_code: exitCode,
  };
}
