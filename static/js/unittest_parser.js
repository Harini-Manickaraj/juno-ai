export function parseUnittestSummary(output, exitCode) {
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
