import fs from 'node:fs';
import path from 'node:path';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { createHash, randomUUID } from 'node:crypto';
import {DatabaseSync} from 'node:sqlite';
import {deferredInputHash} from './companion_deferred_tasks.mjs';

const MODULE_DIR = path.dirname(fileURLToPath(import.meta.url));
const EXPECTED_PROJECT_ROOT = path.resolve(MODULE_DIR, '..', '..');
const PRIMARY_PROFILE=path.join(EXPECTED_PROJECT_ROOT,'outputs/2026-10-27-gpt-companion-roadmap/runtime-data');
const NATIVE_FIXTURES=path.join(EXPECTED_PROJECT_ROOT,'outputs/2026-10-31-tulpa-removal/nai-qq-codex-20261123/exec/fixture-data');
const TASK_ID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
const SAFE_ID_RE = /^[A-Za-z0-9_.:-]{1,200}$/;
const MAX_PROMPT_CHARS = 20_000;
const DEFAULT_TIMEOUT_MS = 120_000;

function fail(code, message = code) {
  const error = new Error(message);
  error.code = code;
  return error;
}

function safeId(value) { return typeof value === 'string' && SAFE_ID_RE.test(value); }
function sha256(value) { return createHash('sha256').update(value).digest('hex'); }

function ensureDirectoryChain(directory) {
  const resolved = path.resolve(directory);
  const parsed = path.parse(resolved);
  let current = parsed.root;
  for (const part of resolved.slice(parsed.root.length).split(path.sep).filter(Boolean)) {
    current = path.join(current, part);
    try {
      const stat = fs.lstatSync(current);
      if (stat.isSymbolicLink() || !stat.isDirectory()) throw fail('storage_path_invalid');
    } catch (error) {
      if (error?.code !== 'ENOENT') throw error;
      fs.mkdirSync(current, { mode: 0o700 });
    }
  }
  return resolved;
}

function readJson(file) {
  try {
    const stat = fs.lstatSync(file);
    if (!stat.isFile() || stat.isSymbolicLink() || stat.size > 2 * 1024 * 1024) return null;
    return JSON.parse(fs.readFileSync(file, 'utf8'));
  } catch { return null; }
}

function atomicJson(file, value) {
  const temp = `${file}.${process.pid}.${randomUUID()}.tmp`;
  const fd = fs.openSync(temp, 'wx', 0o600);
  try {
    fs.writeFileSync(fd, `${JSON.stringify(value, null, 2)}\n`, 'utf8');
    fs.fsyncSync(fd);
  } finally { fs.closeSync(fd); }
  fs.renameSync(temp, file);
}

function atomicText(file, value) {
  const temp = `${file}.${process.pid}.${randomUUID()}.tmp`;
  const fd = fs.openSync(temp, 'wx', 0o600);
  try { fs.writeFileSync(fd, value, 'utf8'); fs.fsyncSync(fd); }
  finally { fs.closeSync(fd); }
  fs.renameSync(temp, file);
}

function appendEvent(directory, event) {
  const file = path.join(directory, 'events.jsonl');
  let fd;
  try { fd = fs.openSync(file, fs.constants.O_CREAT | fs.constants.O_APPEND | fs.constants.O_WRONLY, 0o600); }
  catch { throw fail('progress_store_unavailable'); }
  try { fs.writeSync(fd, `${JSON.stringify(event)}\n`, null, 'utf8'); fs.fsyncSync(fd); }
  finally { fs.closeSync(fd); }
  return event;
}

function taskBinding({ task, prompt, sessionId, peerId, botId }) {
  if (!task || typeof task !== 'object' || !TASK_ID_RE.test(task.taskId ?? '')) throw fail('task_invalid');
  const input = task.input;
  if (!input || typeof input !== 'object' || input.capability !== 'codex_engineering') throw fail('capability_invalid');
  if (task.sessionId !== sessionId || task.botId !== botId || task.conversationKind !== 'private'
      || String(task.conversationId) !== String(peerId)) throw fail('task_scope_mismatch');
  if (input.sourceSenderId !== peerId || !['string', 'number'].includes(typeof input.sourceMessageId)
      || !safeId(String(input.sourceMessageId))) throw fail('source_binding_invalid');
  const requested = typeof input.request === 'string' ? input.request : null;
  if (!requested || requested.length < 1 || requested.length > MAX_PROMPT_CHARS || requested.includes('\0')
      || prompt !== requested) throw fail('prompt_source_mismatch');
  return { sourceSenderId: input.sourceSenderId, sourceMessageId: String(input.sourceMessageId), request: requested };
}

function outcome(code, summary, certainty = 'not_started') {
  return { kind: 'outcome', outcome: certainty === 'uncertain' ? 'uncertain' : 'failed', code,
    summary: summary.slice(0, 220), effect_certainty: certainty };
}

function resultText(result) {
  if (result?.kind === 'text' && typeof result.text === 'string') return result.text;
  if (result?.kind === 'outcome') return result.summary;
  return '';
}

function persistResult(directory, run, result) {
  const file = path.join(directory, 'result.json');
  const value = { schema: 'codex-execution-result-v1', taskId: run.taskId, runId: run.runId,
    status: run.status, nativeThreadId: run.nativeThreadId, nativeTurnId: run.nativeTurnId,
    source: run.source, requestedModel: run.requestedModel, actualBackend: 'unknown',
    result, resultSha256: sha256(JSON.stringify(result)),
    ...(run.nativeResultSha256 ? { nativeResultSha256: run.nativeResultSha256 } : {}), completedAt: new Date().toISOString() };
  atomicJson(file, value);
  run.resultPath = file;
  atomicJson(path.join(directory, 'run.json'), run);
  return value;
}

function validateNativeResult(value, taskId) {
  if (!value || typeof value !== 'object' || Array.isArray(value)
      || value.taskId !== taskId || !['completed', 'blocked', 'waiting_owner', 'failed', 'refused'].includes(value.status)
      || typeof value.summary !== 'string' || !value.summary.trim() || value.summary.length > 5000
      || !Array.isArray(value.evidence) || value.evidence.length > 30
      || value.evidence.some(item => typeof item !== 'string' || !item.trim() || item.length > 2000)
      || !Array.isArray(value.validation) || value.validation.length > 30
      || value.validation.some(item => typeof item !== 'string' || !item.trim() || item.length > 2000)
      || typeof value.next_action !== 'string' || value.next_action.length > 2000
      || Object.keys(value).some(key => !['taskId', 'status', 'summary', 'evidence', 'validation', 'next_action'].includes(key)))
    throw fail('codex_result_invalid');
    return { taskId: value.taskId, status: value.status==='blocked'?'waiting_owner':value.status, summary: value.summary.trim(),
    evidence: value.evidence.map(item => item.trim()), validation: value.validation.map(item => item.trim()),
    next_action: value.next_action.trim() };
}

function recoveryResult(directory, run) {
  if (['completed', 'blocked', 'waiting_owner', 'failed', 'refused', 'interrupted_unknown', 'timed_out'].includes(run.status)) {
    const saved = readJson(path.join(directory, 'result.json'));
    if (saved?.taskId === run.taskId && saved?.runId === run.runId) return saved.result;
    return outcome('result_record_unavailable', '本机执行记录存在，但结果文件无法校验；请按原任务检查，不自动重跑。', 'uncertain');
  }
  run.status = 'interrupted_unknown';
  run.wait = '检测到未完成的原生 Codex 执行；不自动重跑，需按原 taskId 检查 nativeThreadId/nativeTurnId。';
  run.lastEvent = 'recovery_interrupted_unknown';
  run.updatedAt = new Date().toISOString();
  appendEvent(directory, { at: run.updatedAt, type: run.lastEvent, taskId: run.taskId,
    nativeThreadId: run.nativeThreadId, nativeTurnId: run.nativeTurnId });
  const result = outcome('codex_interrupted_unknown', run.wait, 'uncertain');
  persistResult(directory, run, result);
  return result;
}

export function codexRepairRequested(request) {
  if(typeof request!=='string'||/(?:只读|只(?:分析|诊断|排查)|不改代码|不动代码|(?:不要|不用|不必|无需|别|暂不|先不|不)\s*(?:修改|改动|修复|修好|动代码))/.test(request))return false;
  return /(?:^|Codex\s*|请\s*|麻烦\s*|帮我\s*|直接\s*|立即\s*|现在\s*|并\s*|然后\s*|再\s*|去\s*)(?:修复|修好|改好|修改并修复)/i.test(request);
}

function writableRootForRequest(request) {
  const relative = /(?:plugins[\\/]gptniang-core|gptniang-core)/i.test(request)
    ? path.join('plugins', 'gptniang-core') : path.join('tools', 'companion-runtime');
  return path.join(EXPECTED_PROJECT_ROOT, relative);
}

function createNativeRunner({ timeoutMs, pythonPath, helperPath }) {
  return ({ prompt, projectRoot, writableRoot = null, hostContext, taskId, runId, signal, onEvent }) => new Promise((resolve, reject) => {
    const child = spawn(pythonPath, [helperPath], { cwd: writableRoot ?? projectRoot, shell: false,
      stdio: ['pipe', 'pipe', 'ignore'], windowsHide: true,
      env: { ...process.env, PYTHONDONTWRITEBYTECODE: '1' } });
    let buffer = '';
    let settled = false;
    const timer = setTimeout(() => {
      if (settled) return;
      settled = true; cleanup(); child.kill();
      const error = fail('task_execution_timeout'); error.certainty = 'uncertain'; reject(error);
    }, timeoutMs);
    const cleanup = () => { clearTimeout(timer); signal?.removeEventListener('abort', onAbort); };
    const onAbort = () => { if (!settled) { settled = true; cleanup(); child.kill(); const error = fail('task_interrupted'); error.certainty = 'uncertain'; reject(error); } };
    signal?.addEventListener('abort', onAbort, { once: true });
    child.stdout.setEncoding('utf8');
    child.stdout.on('data', chunk => {
      buffer += chunk;
      if (buffer.length > 2 * 1024 * 1024) { settled = true; cleanup(); child.kill(); reject(fail('codex_output_too_large')); return; }
      let end;
      while ((end = buffer.indexOf('\n')) >= 0) {
        const line = buffer.slice(0, end); buffer = buffer.slice(end + 1);
        if (!line) continue;
        let event;
        try { event = JSON.parse(line); } catch { settled = true; cleanup(); child.kill(); reject(fail('codex_protocol_invalid')); return; }
        if (event.type === 'native_result') { settled = true; cleanup(); resolve(event); }
        else if (event.type === 'native_error') {
          onEvent({ type: 'native_error', code: event.code, phase: event.phase, method: event.method });
          settled = true; cleanup(); const error = fail(event.code || 'codex_execution_failed'); error.phase = event.phase; reject(error);
        }
        else onEvent(event);
      }
    });
    child.on('error', error => { if (!settled) { settled = true; cleanup(); reject(fail('codex_process_start_failed', error.message)); } });
    child.on('close', code => {
      if (settled) return;
      settled = true; cleanup();
      reject(fail(code === 0 ? 'codex_result_missing' : 'codex_process_failed'));
    });
    child.stdin.end(JSON.stringify({ prompt, projectRoot, writableRoot, hostContext, taskId, runId }) + '\n');
  });
}

export function readCodexExecution({ root, taskId }) {
  if (typeof root !== 'string' || !path.isAbsolute(root) || !TASK_ID_RE.test(taskId ?? ''))
    return { status: 'not_found', taskId };
  const directory = path.join(root, 'qq-worker-state', 'codex-executions', taskId);
  const run = readJson(path.join(directory, 'run.json'));
  if (!run || run.taskId !== taskId) return { status: 'not_found', taskId };
  const eventsPath = path.join(directory, 'events.jsonl');
  let events = [];
  try {
    const stat = fs.lstatSync(eventsPath);
    if (stat.isFile() && !stat.isSymbolicLink() && stat.size <= 2 * 1024 * 1024)
      events = fs.readFileSync(eventsPath, 'utf8').split(/\r?\n/).filter(Boolean).slice(-100).map(line => JSON.parse(line));
  } catch {}
  const result = readJson(path.join(directory, 'result.json'));
  if (run.resultPath !== path.join(directory, 'result.json') || result?.taskId !== taskId
      || result?.resultSha256 !== sha256(JSON.stringify(result.result)))
    return { ...run, events, result: null };
  if (result.nativeResultSha256) {
    const rawPath = path.join(directory, 'raw-native.txt');
    try {
      const stat = fs.lstatSync(rawPath);
      const raw = stat.isFile() && !stat.isSymbolicLink() && stat.size <= 100_000 ? fs.readFileSync(rawPath, 'utf8') : null;
      if (!raw || sha256(raw) !== result.nativeResultSha256) return { ...run, events, result: null };
    } catch { return { ...run, events, result: null }; }
  }
  return { ...run, events, result: result.result };
}

export function createCodexRunner({ root, sessionId, peerId, botId, projectRoot,
  timeoutMs = DEFAULT_TIMEOUT_MS, pythonPath = process.env.PYTHON ?? 'python',
  nativeRunner = null } = {}) {
  if (typeof root !== 'string' || !path.isAbsolute(root) || !safeId(sessionId) || !safeId(peerId)
      || !safeId(botId) || !Number.isInteger(timeoutMs) || timeoutMs < 1000 || timeoutMs > 120_000)
    throw fail('runner_config_invalid');
  const resolvedProject = path.resolve(projectRoot ?? EXPECTED_PROJECT_ROOT);
  if (resolvedProject !== EXPECTED_PROJECT_ROOT) throw fail('project_root_refused');
  const helperPath = path.join(MODULE_DIR, 'companion_codex_execute.py');
  if (!fs.existsSync(helperPath)) throw fail('codex_helper_unavailable');
  const execute = nativeRunner ?? createNativeRunner({ timeoutMs, pythonPath, helperPath });
  return async ({ task, prompt, signal, runId }) => {
    let source;
    try { source = taskBinding({ task, prompt, sessionId, peerId, botId }); }
    catch (error) { return outcome(error.code || 'task_invalid', '来源、私聊路由或任务内容未通过绑定校验。'); }
    if (!safeId(runId)) return outcome('run_id_invalid', '执行标识无效。');
    if (signal?.aborted) return outcome('task_cancelled_before_start', '执行开始前收到取消信号。');

    // Real native work must already be claimed in the original ledger. This is
    // checked before even creating the execution-artifact directory, so a local
    // probe cannot accidentally manufacture a production execution record.
    const production=path.resolve(root).toLowerCase()===PRIMARY_PROFILE.toLowerCase();
    const marker=production?null:readJson(path.join(root,'codex-fixture-root.json'));
    const markedNativeFixture=path.dirname(path.resolve(root)).toLowerCase()===NATIVE_FIXTURES.toLowerCase()
      &&marker?.schema==='codex-fixture-root-v1'&&marker.production_data===false&&marker.task_data==='disposable';
    if(nativeRunner===null&&!production&&!markedNativeFixture)
      return outcome('fixture_scope_refused','真实探针必须使用本包标记的隔离工单目录；本次未写执行记录。');
    if(nativeRunner===null||production||markedNativeFixture){
      let database;
      try{
        database=new DatabaseSync(path.join(root,'qq-worker-state','deferred-tasks.sqlite'),{readOnly:true});
        const row=database.prepare('SELECT * FROM deferred_tasks WHERE task_id=?').get(task.taskId);
        const input=row?JSON.parse(row.input_json):null;
        if(!row||row.status!=='claimed'||row.run_id!==runId||row.session_id!==sessionId
          ||row.bot_id!==botId||row.conversation_kind!=='private'||row.conversation_id!==peerId
          ||row.config_version!==task.configVersion||row.input_hash!==deferredInputHash(task.input)
          ||input.capability!=='codex_engineering'||input.sourceSenderId!==peerId
          ||input.sourceMessageId!==source.sourceMessageId||input.sourceTaskRef!==task.input.sourceTaskRef)
          throw fail('source_task_unregistered');
        if(production){
          const config=JSON.parse(fs.readFileSync(path.join(root,'qq-private.json'),'utf8').replace(/^\uFEFF/,''));
          if(config.enabled!==true||config.thread_id!==sessionId||String(config.master_qq)!==peerId
              ||String(config.bot_qq)!==botId)throw fail('source_task_unregistered');
        }
      }catch{return outcome('source_task_unregistered','原任务账本没有匹配的已领取工单，本次未创建执行记录或启动 Codex。');}
      finally{database?.close();}
    }

    const writableRoot = codexRepairRequested(source.request) ? writableRootForRequest(source.request) : null;

    const base = ensureDirectoryChain(path.join(root, 'qq-worker-state', 'codex-executions'));
    const directory = ensureDirectoryChain(path.join(base, task.taskId));
    const runFile = path.join(directory, 'run.json');
    const previous = readJson(runFile);
    if (previous) {
      if (previous.taskId !== task.taskId || previous.source?.sourceSenderId !== source.sourceSenderId
          || previous.source?.sourceMessageId !== source.sourceMessageId || previous.sessionId !== sessionId
          || previous.botId !== botId) return outcome('task_identity_conflict', '已有执行记录与当前原始来源不一致，拒绝覆盖。');
      return recoveryResult(directory, previous);
    }

    const run = { schema: 'codex-execution-run-v1', taskId: task.taskId, runId,
      sessionId, botId, source: { sourceSenderId: source.sourceSenderId, sourceMessageId: source.sourceMessageId },
      nativeThreadId: null, nativeTurnId: null, status: 'running', lastEvent: 'execution_started',
      wait: null, resultPath: null, requestedModel: 'gpt-6.1-sol / low', actualBackend: 'unknown',
      projectRoot: resolvedProject, startedAt: new Date().toISOString(), updatedAt: new Date().toISOString() };
    try {
      appendEvent(directory, { at: run.startedAt, type: 'execution_started', taskId: run.taskId,
        runId, source: run.source, projectRoot: resolvedProject });
      atomicJson(runFile, run);
    } catch { return outcome('progress_store_unavailable', '无法安全创建本机执行记录；本次未启动 Codex。'); }

    const onEvent = event => {
      const at = new Date().toISOString();
      if (event.type === 'thread.started' && typeof event.thread_id === 'string') run.nativeThreadId = event.thread_id;
      if (event.type === 'turn.started' && typeof event.turn_id === 'string') run.nativeTurnId = event.turn_id;
      run.lastEvent = typeof event.type === 'string' ? event.type : 'native_event';
      run.updatedAt = at;
      const safe = { at, type: run.lastEvent, taskId: run.taskId,
        ...(run.nativeThreadId ? { nativeThreadId: run.nativeThreadId } : {}),
        ...(run.nativeTurnId ? { nativeTurnId: run.nativeTurnId } : {}) };
      for (const key of ['item_type', 'command', 'cwd', 'exit_code', 'code', 'phase', 'method','error_type']) {
        const value = event[key];
        if (typeof value === 'string' && value.length <= 2000
            && (key !== 'method' || /^[A-Za-z0-9_./-]{1,100}$/.test(value))) safe[key] = value;
        else if (Number.isInteger(value)) safe[key] = value;
      }
      if (Array.isArray(event.paths) && event.paths.length <= 100
          && event.paths.every(value => typeof value === 'string' && value.length <= 500)) safe.paths = event.paths;
      try { appendEvent(directory, safe); atomicJson(runFile, run); }
      catch { /* execution continues once; final result reports persistence failure */ }
    };

    try {
      const nativePrompt = `${source.request}\n\n请只返回一个JSON对象，严格包含且仅包含以下字段：`+
        `taskId="${task.taskId}"，status为completed/blocked/waiting_owner之一，summary为实际结论，`+
        `summary须面向主人直白说明实质发现和影响，不包含绝对路径、命令、反引号或长段聊天原文；`+
        `evidence为简短语义依据数组（精确本地路径/行号留在本机日志，不放回QQ），`+
        `validation为实际执行的检查及结果数组（未执行必须明确写明），`+
        `next_action为一句明确下一步。不得复述题目里的预填结论为证据，不得声称未做的验证；`+
        `不要输出Markdown围栏或额外字段。`;
      const hostContext = { root: path.resolve(root), sessionId, peerId, botId,
        sourceSenderId: source.sourceSenderId, sourceMessageId: source.sourceMessageId,
        sourceTaskRef: typeof task.input.sourceTaskRef === 'string' ? task.input.sourceTaskRef : task.requestId };
      const native = await execute({ prompt: nativePrompt, projectRoot: resolvedProject, writableRoot,
        hostContext, taskId: task.taskId, runId, signal, onEvent });
      if (typeof native?.thread_id === 'string') run.nativeThreadId = native.thread_id;
      if (typeof native?.turn_id === 'string') run.nativeTurnId = native.turn_id;
      run.nativeTerminalStatus='completed';
      if (typeof native?.text !== 'string' || !native.text.trim()) throw fail('codex_empty_result');
      if (native.text.length > 100_000) throw fail('codex_result_too_large');
      atomicText(path.join(directory, 'raw-native.txt'), native.text);
      run.nativeResultSha256 = sha256(native.text);
      let structured;
      try { structured = validateNativeResult(JSON.parse(native.text), task.taskId); }
      catch (error) { if (error?.code) throw error; throw fail('codex_result_invalid'); }
      run.status = structured.status; run.nativeTerminalStatus = 'completed';
      run.lastEvent = 'native_turn_completed';
      run.wait = structured.status === 'waiting_owner' || structured.status === 'blocked' ? structured.next_action : null;
      run.updatedAt = new Date().toISOString();
      const result = { kind: 'text', text: JSON.stringify(structured) };
      appendEvent(directory, { at: run.updatedAt, type: run.lastEvent, taskId: run.taskId,
        nativeThreadId: run.nativeThreadId, nativeTurnId: run.nativeTurnId,
        taskStatus: structured.status, textSha256: sha256(result.text) });
      persistResult(directory, run, result);
      return result;
    } catch (error) {
      const code = safeId(error?.code) ? error.code : 'codex_execution_failed';
      const uncertain = error?.certainty === 'uncertain' || signal?.aborted || code === 'task_execution_timeout'
        || code === 'task_interrupted'||!!run.nativeTurnId&&run.nativeTerminalStatus!=='completed';
      run.status = code === 'task_execution_timeout' ? 'timed_out' : uncertain ? 'interrupted_unknown' : 'failed';
      run.wait = uncertain ? '原生执行结果无法确认；保留native ID并禁止自动重跑。' : null;
      run.lastEvent = uncertain ? 'native_execution_uncertain' : 'native_execution_failed';
      run.updatedAt = new Date().toISOString();
      const result = outcome(code, uncertain ? '本机 Codex 执行中断或超时，结果未确认；请按原任务号查看，不自动重跑。'
        : '本机 Codex 执行失败；失败已记录，可由原任务消费。', uncertain ? 'uncertain'
          :run.nativeTerminalStatus==='completed'?'completed':'not_started');
      try {
        appendEvent(directory, { at: run.updatedAt, type: run.lastEvent, taskId: run.taskId,
          nativeThreadId: run.nativeThreadId, nativeTurnId: run.nativeTurnId, code });
        persistResult(directory, run, result);
      } catch { return outcome('progress_store_unavailable', 'Codex 执行结果已转为安全失败，但持久化结果失败；不自动重跑。', 'uncertain'); }
      return result;
    }
  };
}
