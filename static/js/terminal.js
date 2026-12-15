import { apiFetch, getSessionToken } from './api.js';
import { addFeedText, isSpecFile } from './render.js';
import { formatFriendlyError } from './stages.js';
import { parseUnittestSummary } from './unittest_parser.js';

export function createTerminalController(deps) {
  let termWs = null;
  let termRunning = false;
  let termBuffer = '';
  let lastTestOutput = '';
  let historyIdx = 0;
  const stdinHistory = [];

  const $ = (id) => document.getElementById(id);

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

  async function startTerminalCommand(command, mode = 'command') {
    const token = await getSessionToken();
    const workspaceFiles = deps.getWorkspaceFiles();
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

    const savedOk = await deps.ensureSavedBeforeRun();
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
    deps.switchBottomTab('terminal');
    return runWorkspaceCommand('python -m unittest discover -v', 'tests');
  }

  async function runDetectedApp() {
    ensureBottomPanelVisible();
    deps.switchBottomTab('terminal');
    const savedOk = await deps.ensureSavedBeforeRun();
    if (!savedOk) {
      const statusEl = $('cmdStatus');
      statusEl.textContent = 'Save failed';
      statusEl.className = 'runner-status fail';
      $('cmdOutput').textContent = 'Aborted: Could not auto-save unsaved file edits.';
      return;
    }

    await deps.refreshWorkspace(false);
    const htmlFile = deps.getPreviewHtmlFile();
    if (htmlFile) {
      deps.openWorkspacePreview();
      const statusEl = $('cmdStatus');
      statusEl.textContent = 'Opened Web Preview';
      statusEl.className = 'runner-status ok';
      $('cmdOutput').textContent = `PS workspace> Detected ${htmlFile} \u2014 opened /workspace-preview/${htmlFile} in a new tab.`;
      return;
    }

    const workspaceFiles = deps.getWorkspaceFiles();
    const activeFile = deps.getActiveFile();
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
        body: JSON.stringify({ error_output: errorOutput, target_file: deps.getActiveFile() || '' })
      });
      const data = await res.json();
      if (!res.ok) {
        statusEl.textContent = `Fix Failed (${res.status})`;
        statusEl.className = 'runner-status fail';
        addFeedText('AI Fix Error:', formatFriendlyError(data.detail || 'Quick fix failed.', res.status), 'err');
        fixBtn.disabled = false;
        fixBtn.textContent = 'Ask AI to Fix';
        return;
      }

      deps.clearEditorBuffers();
      await deps.refreshWorkspace(false);
      await deps.refreshDiff();
      deps.ensureAgentDrawerVisible();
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

  function handleStdinKeydown(e) {
    const termStdin = $('termStdinInput');
    if (!termStdin) return;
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
  }

  return {
    clearTerminal,
    stopTerminalProcess,
    runWorkspaceCommand,
    runTestsInTerminal,
    runDetectedApp,
    askAiToFix,
    handleStdinKeydown
  };
}
