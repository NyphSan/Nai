import { spawn } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const PACKAGE_DIR = path.dirname(fileURLToPath(import.meta.url));
const PYTHON = 'C:/Users/LocalUser/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe';
const AGENT_SCRIPT = path.join(PACKAGE_DIR, 'companion_visible_agent.py');
const STAGES = new Set(['silent', 'send_accepted', 'send_rejected', 'send_unknown', 'interrupted']);
const KEY = /^(?:[pn][0-9a-z]+|task\.[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12})$/;
const ACTION_ID = /^act_[0-9a-f]{64}$/;
const ACTION_KINDS = new Set(['reply','close','start_task']);
const ACTION_STATUSES = new Set(['accepted','unknown','refused','silent','attempting','queued']);

export function recordVisibleDelivery({ root, sessionId, taskRef, stage, runId = null,
  actionId = null, actionKind = null, actionStatus = null, receiptId = null, turnClosed = null,
  python = PYTHON, script = AGENT_SCRIPT, spawnProcess = spawn, timeoutMs = 15000 } = {}) {
  const actionValues=[actionId,actionKind,actionStatus,turnClosed],hasAction=actionValues.some(value=>value!==null)||receiptId!==null;
  const completeAction=actionId!==null&&actionKind!==null&&actionStatus!==null&&turnClosed!==null;
  const actionStageValid=actionKind==='reply'
    ?({accepted:'send_accepted',unknown:'send_unknown',refused:'send_rejected'}[actionStatus]===stage)
    :actionKind==='close'?actionStatus==='silent'&&stage==='silent'&&turnClosed===true
      :actionKind==='start_task'?stage===null&&['queued','accepted','unknown','refused'].includes(actionStatus):!hasAction;
  if (typeof root !== 'string' || !path.isAbsolute(root) || typeof sessionId !== 'string' || !sessionId
    || !KEY.test(taskRef ?? '') || stage!==null&&!STAGES.has(stage)
    || stage===null&&!hasAction
    || runId !== null && (typeof runId !== 'string' || !runId.trim() || runId.length > 200)
    || actionId !== null && (typeof actionId !== 'string' || !ACTION_ID.test(actionId))
    || actionKind !== null && !ACTION_KINDS.has(actionKind)
    || actionStatus !== null && !ACTION_STATUSES.has(actionStatus)
    || receiptId !== null && ((typeof receiptId !== 'string' && !Number.isSafeInteger(receiptId)) || String(receiptId).length > 200)
    || turnClosed !== null && typeof turnClosed !== 'boolean'
    || hasAction&&!completeAction
    || hasAction&&!actionStageValid
    || !hasAction&&stage===null) {
    return Promise.resolve({ status: 'invalid_input' });
  }
  const args = ['-X', 'utf8', '-B', script, '--runtime-root', root, '--session-id', sessionId,
    'delivery', '--task-ref', taskRef];
  if(stage!==null)args.push('--stage',stage);
  if (runId) args.push('--run-id', runId);
  if (actionId) args.push('--action-id', actionId, '--action-kind', actionKind, '--action-status', actionStatus,
    '--turn-closed', String(turnClosed));
  if (receiptId !== null) args.push('--receipt-id', String(receiptId));
  return new Promise(resolve => {
    let child;
    try { child = spawnProcess(python, args, { cwd: PACKAGE_DIR, windowsHide: true, stdio: ['ignore', 'pipe', 'ignore'] }); }
    catch { resolve({ status: 'unavailable' }); return; }
    let output = '', settled = false;
    const finish = value => { if (settled) return; settled = true; clearTimeout(timer); resolve(value); };
    const timer = setTimeout(() => { try { child.kill(); } catch {} finish({ status: 'unknown' }); }, timeoutMs);
    child.stdout?.setEncoding?.('utf8');
    child.stdout?.on?.('data', chunk => {
      output += chunk;
      if (output.length > 65536) { try { child.kill(); } catch {} finish({ status: 'invalid_result' }); }
    });
    child.on('error', () => finish({ status: 'unavailable' }));
    child.on('close', code => {
      if (code !== 0) return finish({ status: 'unavailable' });
      try {
        const value = JSON.parse(output);
        if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error();
        if (value.status === 'observed') finish({ status: 'recorded' });
        else if (value.status === 'refused') finish({ status: 'refused' });
        else if (value.status === 'unavailable') finish({ status: 'unavailable' });
        else finish({ status: 'not_recorded' });
      } catch { finish({ status: 'invalid_result' }); }
    });
  });
}

export function finalizeVisibleEpisode({ root, sessionId, runId, python = PYTHON,
  script = AGENT_SCRIPT, spawnProcess = spawn, timeoutMs = 20000, signal = null } = {}) {
  if (typeof root !== 'string' || !path.isAbsolute(root) || typeof sessionId !== 'string' || !sessionId
      || typeof runId !== 'string' || !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(runId)) {
    return Promise.resolve({ status: 'invalid_input' });
  }
  const args = ['-X', 'utf8', '-B', script, '--runtime-root', root, '--session-id', sessionId,
    'archive', '--run-id', runId];
  return new Promise(resolve => {
    let child;
    try { child = spawnProcess(python, args, { cwd: PACKAGE_DIR, windowsHide: true, stdio: ['ignore', 'pipe', 'ignore'] }); }
    catch { resolve({ status: 'unavailable' }); return; }
    let output = '', settled = false;
    const onAbort=()=>{finish({status:'archive_pending',code:'finalize_aborted'});try{child.kill();}catch{}};
    const finish = value => { if (settled) return; settled = true; clearTimeout(timer); signal?.removeEventListener?.('abort',onAbort); resolve(value); };
    const timer = setTimeout(() => { finish({ status: 'archive_pending' });try { child.kill(); } catch {} }, timeoutMs);
    if(signal?.aborted){onAbort();return;}
    signal?.addEventListener?.('abort',onAbort,{once:true});
    child.stdout?.setEncoding?.('utf8');
    child.stdout?.on?.('data', chunk => {
      output += chunk;
      if (output.length > 8192) { try { child.kill(); } catch {} finish({ status: 'invalid_result' }); }
    });
    child.on('error', () => finish({ status: 'unavailable' }));
    child.on('close', code => {
      try {
        const value = JSON.parse(output);
        if (value?.status === 'archived') finish({ status: 'archived' });
        else if (value?.status === 'archive_pending') finish({ status: 'archive_pending', code: value.code });
        else if (code === 0 && value?.status === 'retained' && value.code === 'session_window_active') {
          finish({ status: 'retained', code: 'session_window_active' });
        }
        else finish(code === 0 ? { status: 'invalid_result' } : { status: 'unavailable' });
      } catch { finish({ status: 'invalid_result' }); }
    });
  });
}
