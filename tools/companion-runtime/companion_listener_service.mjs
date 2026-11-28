#!/usr/bin/env node
import { createHash, randomUUID } from 'node:crypto';
import { spawn } from 'node:child_process';
import { runEpisodeArchiveMaintenance } from './companion_episode_maintenance.mjs';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const PACKAGE_DIR = path.dirname(fileURLToPath(import.meta.url));
const SERVICE_SCRIPT = path.join(PACKAGE_DIR, 'companion_listener_service.mjs');
const WORKER_SCRIPT = path.join(PACKAGE_DIR, 'companion_private_worker.mjs');
const PRIMARY_PROFILE = path.resolve(PACKAGE_DIR, '../../outputs/2026-10-27-gpt-companion-roadmap/runtime-data');
const SDK_URL = 'file:///C:/Users/LocalUser/Documents/Codex/2026-08-30/qq-ai-friend-discussion/work/qq-bridge/node_modules/@snowluma/sdk/dist/index.js';
const WS_URL = 'ws://127.0.0.1:3001/';
const LOCK_NAME = 'controller.lock';
const TEMP_STOP_NAME = 'worker-private.stop';
const USER_STOP_NAME = 'worker-private.user-stop';
const POLL_MS = 500;
const BATCH_SECONDS = 86400;
const BATCH_MESSAGES = 100;
const MAX_BACKOFF_MS = 30000;

export class ListenerServiceError extends Error {}

function safeReadJson(filePath) {
  try {
    const st = fs.lstatSync(filePath);
    if (!st.isFile() || st.isSymbolicLink()) throw new Error('bad');
    const raw = fs.readFileSync(filePath, 'utf8');
    const data = JSON.parse(raw);
    if (!data || typeof data !== 'object' || Array.isArray(data)) throw new Error('bad');
    return { data, raw };
  } catch { return null; }
}

function validateRuntime(rootPath, sessionId, { allowTemporaryStop = false } = {}) {
  let root;
  try {
    root = fs.realpathSync(rootPath);
    if (!fs.statSync(root).isDirectory()) return { status: 'root_unavailable' };
  } catch { return { status: 'root_unavailable' }; }
  const workerRead = safeReadJson(path.join(root, 'worker-private.json'));
  if (!workerRead) return { status: 'config_unavailable' };
  const worker = workerRead.data;
  if (worker.thread_id !== sessionId) return { status: 'foreign_session' };
  if (worker.enabled !== true) return { status: 'disabled' };
  const qqRead = safeReadJson(path.join(root, 'qq-private.json'));
  if (!qqRead) return { status: 'config_unavailable' };
  const qq = qqRead.data;
  if (qq.thread_id !== sessionId) return { status: 'config_changed' };
  if (qq.enabled !== true) return { status: 'disabled' };
  if (!/^[1-9]\d*$/.test(qq.bot_qq ?? '') || !/^[1-9]\d*$/.test(qq.master_qq ?? '')
      || !Number.isSafeInteger(Number(qq.bot_qq)) || !Number.isSafeInteger(Number(qq.master_qq))) {
    return { status: 'config_invalid' };
  }
  const configDigest = createHash('sha256').update(JSON.stringify({ worker, qq })).digest('hex');
  try {
    if (fs.existsSync(path.join(root, USER_STOP_NAME))) return { status: 'user_stopped', root, threadId: sessionId, configDigest };
    if (!allowTemporaryStop && fs.existsSync(path.join(root, TEMP_STOP_NAME))) return { status: 'stopped', root, threadId: sessionId, configDigest };
  } catch { return { status: 'state_unavailable' }; }
  return { status: 'ready', root, threadId: sessionId, configDigest };
}

function validateFixedFiles() {
  try {
    const normalize = value => path.resolve(value).replace(/^\\\\\?\\/, '').replaceAll('/', '\\').toLowerCase();
    for (const file of [process.execPath, WORKER_SCRIPT]) {
      const st = fs.lstatSync(file);
      if (!st.isFile() || st.isSymbolicLink() || normalize(fs.realpathSync(file)) !== normalize(file)) return false;
    }
    return true;
  } catch { return false; }
}

function ensureState(root) {
  const base = path.join(root, 'qq-worker-state');
  try {
    if (!fs.existsSync(base)) fs.mkdirSync(base, { mode: 0o700 });
    const st = fs.lstatSync(base);
    if (!st.isDirectory() || st.isSymbolicLink() || !fs.realpathSync(base).startsWith(`${root}${path.sep}`)) return null;
    return base;
  } catch { return null; }
}

function atomicJson(filePath, obj) {
  const temp = `${filePath}.${process.pid}.${randomUUID()}.tmp`;
  let fd;
  try {
    fd = fs.openSync(temp, 'wx', 0o600);
    fs.writeFileSync(fd, `${JSON.stringify(obj)}\n`, 'utf8');
    fs.fsyncSync(fd);
    fs.closeSync(fd); fd = undefined;
    fs.renameSync(temp, filePath);
  } catch {
    if (fd !== undefined) try { fs.closeSync(fd); } catch {}
    try { fs.unlinkSync(temp); } catch {}
    throw new ListenerServiceError('state_write_failed');
  }
}

function appendLifecycle(base, entry) {
  const file = path.join(base, 'controller.log');
  try {
    const st = fs.existsSync(file) ? fs.lstatSync(file) : null;
    if (st && (!st.isFile() || st.isSymbolicLink())) throw new Error('bad');
    fs.appendFileSync(file, `${JSON.stringify({ at: new Date().toISOString(), ...entry })}\n`, { encoding: 'utf8', mode: 0o600 });
  } catch { throw new ListenerServiceError('log_write_failed'); }
}

function acquireControllerLock(base, threadId) {
  const lockPath = path.join(base, LOCK_NAME);
  const token = randomUUID();
  let fd;
  try {
    fd = fs.openSync(lockPath, 'wx', 0o600);
    const record = { role: 'companion_listener_controller', thread_id: threadId, pid: process.pid,
      token, controller_script: SERVICE_SCRIPT, started_at: new Date().toISOString() };
    fs.writeFileSync(fd, `${JSON.stringify(record)}\n`, 'utf8');
    fs.fsyncSync(fd);
    const held = fs.fstatSync(fd);
    let released = false;
    return {
      record,
      release() {
        if (released) return;
        released = true;
        try { fs.closeSync(fd); } catch { return; }
        try {
          const before = fs.lstatSync(lockPath);
          const current = JSON.parse(fs.readFileSync(lockPath, 'utf8'));
          const after = fs.lstatSync(lockPath);
          if (!before.isFile() || before.isSymbolicLink() || before.dev !== held.dev || before.ino !== held.ino
              || after.dev !== held.dev || after.ino !== held.ino || current.token !== token
              || current.pid !== process.pid || current.thread_id !== threadId) return;
          fs.unlinkSync(lockPath);
        } catch { /* Preserve unverifiable lock metadata. */ }
      },
    };
  } catch {
    if (fd !== undefined) try { fs.closeSync(fd); } catch {}
    return null;
  }
}

function writeTemporaryStop(root, threadId) {
  const file = path.join(root, TEMP_STOP_NAME);
  let fd;
  try {
    fd = fs.openSync(file, 'wx', 0o600);
    fs.writeFileSync(fd, `${JSON.stringify({ role: 'qq_private_worker', thread_id: threadId,
      requested_at: new Date().toISOString() })}\n`, 'utf8');
    fs.fsyncSync(fd); fs.closeSync(fd);
    return 'created';
  } catch (error) {
    if (fd !== undefined) try { fs.closeSync(fd); } catch {}
    return error?.code === 'EEXIST' ? 'exists' : 'failed';
  }
}

export async function productionIdentityProbe({ sdkLoader = () => import(SDK_URL), clientFactory = null,
  timeoutMs = 10000 } = {}) {
  const deadlineMs = Math.min(10000, Math.max(1, Number.isFinite(timeoutMs) ? Math.floor(timeoutMs) : 10000));
  let client;
  let sdk;
  let timedOut = false;
  let closeStarted = false;
  const closeOwnClient = () => {
    if (!client || closeStarted) return;
    closeStarted = true;
    try { Promise.resolve(client.close?.()).catch(() => {}); } catch {}
  };
  let timer;
  const operation = (async () => {
    try {
      sdk = await sdkLoader();
      client = clientFactory ? clientFactory(sdk) : new sdk.SnowLumaWebSocketClient({
        url: WS_URL, reconnect: false, requestTimeoutMs: 5000,
      });
      if (timedOut) { closeOwnClient(); return { status: 'unavailable', reason: 'probe_timeout' }; }
      await client.connect();
      if (timedOut) { closeOwnClient(); return { status: 'unavailable', reason: 'probe_timeout' }; }
      const info = await client.getLoginInfo();
      if (timedOut) { closeOwnClient(); return { status: 'unavailable', reason: 'probe_timeout' }; }
      return { status: 'ready', userId: String(info?.user_id ?? '') };
    } catch (error) {
      if (timedOut) return { status: 'unavailable', reason: 'probe_timeout' };
      if (sdk?.SnowLumaTransportError && error instanceof sdk.SnowLumaTransportError) return { status: 'unavailable' };
      const code = String(error?.code ?? '');
      return ['ECONNREFUSED', 'ECONNRESET', 'ETIMEDOUT', 'EHOSTUNREACH', 'ENETUNREACH', 'EPIPE', '1006']
        .includes(code) ? { status: 'unavailable' } : { status: 'probe_failed' };
    }
  })();
  const deadline = new Promise(resolve => {
    timer = setTimeout(() => {
      timedOut = true;
      closeOwnClient();
      resolve({ status: 'unavailable', reason: 'probe_timeout' });
    }, deadlineMs);
  });
  try { return await Promise.race([operation, deadline]); }
  finally { clearTimeout(timer); closeOwnClient(); }
}

export function privateWorkerEnvironment(root, inherited = process.env) {
  // The primary runtime has already been bound to its session by validateRuntime.
  // Keep its accepted actor protocol when the operator starts the manager directly.
  return root === PRIMARY_PROFILE ? { ...inherited, COMPANION_ACTOR_PROTOCOL: '2' } : inherited;
}

function spawnWorker({ root, threadId, maxSeconds, maxMessages }) {
  const args = [WORKER_SCRIPT, '--root', root, '--session-id', threadId, 'run',
    '--max-seconds', String(maxSeconds), '--max-messages', String(maxMessages)];
  const child = spawn(process.execPath, args, { cwd: PACKAGE_DIR, windowsHide: true,
    shell: false, env: privateWorkerEnvironment(root), stdio: ['ignore', 'pipe', 'pipe'] });
  let stdout = '';
  let overflow = false;
  let ready = false;
  child.stdout.setEncoding('utf8');
  child.stderr.setEncoding('utf8');
  child.stdout.on('data', chunk => { stdout += chunk; if (stdout.length > 65536) overflow = true; });
  child.stderr.on('data', chunk => { if (String(chunk).includes('QQ_PRIVATE_WORKER_READY')) ready = true; });
  const completion = new Promise(resolve => {
    let done = false;
    const finish = value => { if (!done) { done = true; resolve(value); } };
    child.on('error', () => finish({ status: 'worker_spawn_failed' }));
    child.on('close', (code, signal) => {
      if (overflow || code !== 0 || signal) return finish({ status: 'worker_exit_unknown' });
      try {
        const value = JSON.parse(stdout.trim());
        if (!value || typeof value.status !== 'string') throw new Error('invalid');
        finish({ ...value, _ready: ready });
      } catch { finish({ status: 'worker_output_invalid' }); }
    });
  });
  return { child, completion, get ready() { return ready; } };
}

function processDefinitelyDead(pid) {
  if (!Number.isSafeInteger(pid) || pid <= 0) return false;
  try { process.kill(pid, 0); return false; }
  catch (error) { return error?.code === 'ESRCH'; }
}

function processLiveness(pid) {
  if (!Number.isSafeInteger(pid) || pid <= 0) return 'unknown';
  try { process.kill(pid, 0); return 'alive'; }
  catch (error) { return error?.code === 'ESRCH' ? 'dead' : 'unknown'; }
}

function captureWorkerLockLease(base, threadId, pid) {
  const lockPath = path.join(base, 'worker.lock');
  try {
    const stat = fs.lstatSync(lockPath);
    if (!stat.isFile() || stat.isSymbolicLink()) return null;
    const record = JSON.parse(fs.readFileSync(lockPath, 'utf8'));
    if (!record || record.role !== 'qq_private_worker' || record.thread_id !== threadId || record.pid !== pid
        || typeof record.owner_token !== 'string' || record.owner_token.length < 16
        || typeof record.started_at !== 'string' || !record.started_at) return null;
    return { role: record.role, thread_id: record.thread_id, pid: record.pid,
      dev: String(stat.dev), ino: String(stat.ino),
      owner_token_sha256: createHash('sha256').update(record.owner_token).digest('hex'),
      started_at: record.started_at };
  } catch { return null; }
}

function workerLockMatchesLease(stat, record, lease) {
  return !!lease && String(stat.dev) === lease.dev && String(stat.ino) === lease.ino
    && record?.role === lease.role && record?.thread_id === lease.thread_id && record?.pid === lease.pid
    && record.role === 'qq_private_worker'
    && typeof record.owner_token === 'string'
    && createHash('sha256').update(record.owner_token).digest('hex') === lease.owner_token_sha256
    && record.started_at === lease.started_at;
}

function archiveAndRemoveVerifiedLock(base, lockName, role, threadId, expectedPid, terminalProof, expectedFields = {}, expectedLease = null) {
  const lockPath = path.join(base, lockName);
  let before;
  let raw;
  let record;
  try {
    before = fs.lstatSync(lockPath);
    if (!before.isFile() || before.isSymbolicLink()) return false;
    raw = fs.readFileSync(lockPath, 'utf8');
    record = JSON.parse(raw);
  } catch { return false; }
  if (!record || record.role !== role || record.thread_id !== threadId || !Number.isSafeInteger(record.pid)
      || Object.entries(expectedFields).some(([key, value]) => record[key] !== value)
      || (role === 'qq_private_worker' && (typeof record.owner_token !== 'string' || record.owner_token.length < 16))
      || (role === 'companion_listener_controller' && (typeof record.token !== 'string' || record.token.length < 16
        || record.controller_script !== SERVICE_SCRIPT))
      || (expectedPid !== undefined && record.pid !== expectedPid)
      || (role === 'qq_private_worker' && !workerLockMatchesLease(before, record, expectedLease))
      || (!terminalProof && !processDefinitelyDead(record.pid))) return false;
  const archive = path.join(base, `recovered-${lockName.replace(/[^a-z0-9.-]/gi, '_')}-${record.pid}-${Date.now()}.json`);
  let fd;
  try {
    fd = fs.openSync(archive, 'wx', 0o600);
    fs.writeFileSync(fd, raw, 'utf8'); fs.fsyncSync(fd); fs.closeSync(fd); fd = undefined;
    const current = fs.lstatSync(lockPath);
    if (!current.isFile() || current.isSymbolicLink() || current.dev !== before.dev || current.ino !== before.ino
        || fs.readFileSync(lockPath, 'utf8') !== raw) return false;
    const finalRecord = JSON.parse(fs.readFileSync(lockPath, 'utf8'));
    if (role === 'qq_private_worker' && !workerLockMatchesLease(current, finalRecord, expectedLease)) return false;
    fs.unlinkSync(lockPath);
    return true;
  } catch {
    if (fd !== undefined) try { fs.closeSync(fd); } catch {}
    return false;
  }
}

function recoverPriorWorkerLock(base, threadId) {
  const child = safeReadJson(path.join(base, 'controller-child.json'))?.data;
  if (!child || child.role !== 'companion_private_worker' || child.thread_id !== threadId
      || child.worker_script !== WORKER_SCRIPT || !Number.isSafeInteger(child.pid)) return false;
  const terminalProof = typeof child.terminal_at === 'string'
    || (child.terminal_at === undefined && processDefinitelyDead(child.pid));
  if (!terminalProof || !child.worker_lock_lease) return false;
  return archiveAndRemoveVerifiedLock(base, 'worker.lock', 'qq_private_worker', threadId, child.pid, true, {}, child.worker_lock_lease);
}

const TERMINAL_STOP = new Set(['stopped', 'user_stopped', 'user_stopped_pause_failed', 'identity_mismatch', 'login_info_failed',
  'config_changed', 'disabled', 'config_unavailable', 'config_invalid', 'storage_limit', 'worker_locked',
  'state_unavailable', 'state_write_failed', 'archive_reconcile_failed', 'transport_monitor_unavailable',
  'worker_failed', 'worker_exit_unknown', 'worker_output_invalid', 'worker_spawn_failed', 'unknown_failure',
  'endpoint_probe_failed', 'child_state_unverified', 'prior_child_unverified', 'worker_lock_unverified', 'controller.stop']);
const NORMAL_ROTATION = new Set(['time_limit', 'message_limit']);
const TRANSPORT_WAIT = new Set(['transport_unavailable', 'transport_closed']);

export async function runListenerService({
  root: rootPath, sessionId, probeIdentity = productionIdentityProbe, spawnChild = spawnWorker,
  sleep = ms => new Promise(resolve => setTimeout(resolve, ms)),
  pollMs = POLL_MS, batchSeconds = BATCH_SECONDS, batchMessages = BATCH_MESSAGES,
  maxBackoffMs = MAX_BACKOFF_MS, shouldStop = () => false,
} = {}) {
  const validated = validateRuntime(rootPath, sessionId);
  if (validated.status !== 'ready') return { status: validated.status };
  if (!validateFixedFiles()) return { status: 'fixed_runtime_invalid' };
  const { root, threadId, configDigest } = validated;
  const base = ensureState(root);
  if (!base) return { status: 'state_unavailable' };
  const existingControllerLock = path.join(base, LOCK_NAME);
  if (fs.existsSync(existingControllerLock)) {
    const stale = safeReadJson(existingControllerLock)?.data;
    if (!stale || typeof stale.token !== 'string' || stale.controller_script !== SERVICE_SCRIPT
        || !processDefinitelyDead(stale.pid)
        || !archiveAndRemoveVerifiedLock(base, LOCK_NAME, 'companion_listener_controller', threadId,
          stale.pid, false, { token: stale.token, controller_script: SERVICE_SCRIPT })) {
      return { status: 'controller_locked' };
    }
  }
  const lock = acquireControllerLock(base, threadId);
  if (!lock) return { status: 'controller_locked' };
  let currentChild = null;
  let currentChildPid = null;
  let currentChildRecord = null;
  let shutdown = false;
  let childBatches = 0;
  let lastEpisodeMaintenanceAt = 0;
  let transportWaits = 0;
  let readyEvents = 0;
  let lastStatus = 'starting';
  const ownPid = process.pid;
  try {
    appendLifecycle(base, { event: 'controller_started', pid: ownPid, thread_id: threadId });
    while (true) {
      if (shouldStop()) { shutdown = true; lastStatus = 'controller.stop'; }
      if (fs.existsSync(path.join(root, TEMP_STOP_NAME))) { shutdown = true; lastStatus = 'stopped'; }
      if (fs.existsSync(path.join(root, USER_STOP_NAME))) { shutdown = true; lastStatus = 'user_stopped'; }
      const nowConfig = validateRuntime(root, sessionId);
      if (nowConfig.status !== 'ready' || nowConfig.configDigest !== configDigest) {
        shutdown = true;
        lastStatus = nowConfig.status === 'ready' ? 'config_changed' : nowConfig.status;
        if (currentChild && !['stopped', 'user_stopped'].includes(nowConfig.status)) writeTemporaryStop(root, threadId);
      }
      if (shutdown && !currentChild) break;
      if (!currentChild) {
        const priorChildPath = path.join(base, 'controller-child.json');
        let priorChildRecord = null;
        if (fs.existsSync(priorChildPath)) {
          const prior = safeReadJson(priorChildPath)?.data;
          if (!prior || prior.role !== 'companion_private_worker' || prior.thread_id !== threadId
              || prior.worker_script !== WORKER_SCRIPT || !Number.isSafeInteger(prior.pid)) {
            lastStatus = 'child_state_unverified';
            appendLifecycle(base, { event: 'child_state_unverified' });
            break;
          }
          priorChildRecord = prior;
          if (!prior.terminal_at && !processDefinitelyDead(prior.pid)) {
            lastStatus = 'prior_child_unverified';
            appendLifecycle(base, { event: 'prior_child_unverified', pid: prior.pid });
            break;
          }
        }
        if (fs.existsSync(path.join(base, 'worker.lock'))) {
          if (recoverPriorWorkerLock(base, threadId)) {
            appendLifecycle(base, { event: 'worker_lock_recovered', pid: null });
          } else {
            lastStatus = priorChildRecord ? 'worker_lock_unverified' : 'worker_locked';
            appendLifecycle(base, { event: 'worker_lock_unverified' });
            break;
          }
        }
        const probe = await probeIdentity();
        if (probe?.status !== 'ready' && probe?.status !== 'unavailable') {
          lastStatus = 'endpoint_probe_failed';
          appendLifecycle(base, { event: 'endpoint_probe_failed' });
          break;
        }
        if (probe?.status !== 'ready') {
          transportWaits++;
          lastStatus = 'transport_unavailable';
          const delay = Math.min(maxBackoffMs, Math.max(250, 500 * (2 ** Math.min(transportWaits - 1, 10))));
          appendLifecycle(base, { event: 'endpoint_wait', attempt: transportWaits, delay_ms: delay });
          await sleep(delay);
          continue;
        }
        const current = validateRuntime(root, sessionId);
        if (current.status !== 'ready' || current.configDigest !== configDigest) {
          shutdown = true; lastStatus = current.status === 'ready' ? 'config_changed' : current.status; continue;
        }
        // validateRuntime keeps only a digest; reread the route only after exact owner validation.
        const qq = safeReadJson(path.join(root, 'qq-private.json'))?.data;
        if (!qq || String(probe.userId) !== qq.bot_qq) {
          lastStatus = 'identity_mismatch';
          appendLifecycle(base, { event: 'identity_mismatch', pid: ownPid });
          break;
        }
        currentChild = spawnChild({ root, threadId, maxSeconds: batchSeconds, maxMessages: batchMessages });
        if (!currentChild?.completion || !currentChild?.child?.pid) {
          lastStatus = 'worker_spawn_failed';
          appendLifecycle(base, { event: 'worker_spawn_failed' });
          currentChild = null;
          break;
        }
        currentChildPid = currentChild.child.pid;
        childBatches++;
        currentChildRecord = { role: 'companion_private_worker', thread_id: threadId,
          pid: currentChild.child.pid, controller_pid: ownPid, worker_script: WORKER_SCRIPT,
          started_at: new Date().toISOString(), controller_token: lock.record.token, worker_lock_lease: null,
          config_digest: configDigest, ready_observed: false, batch: childBatches };
        atomicJson(path.join(base, 'controller-child.json'), currentChildRecord);
        appendLifecycle(base, { event: 'worker_started', pid: currentChild.child.pid, batch: childBatches });
        transportWaits = 0;
      }
      const finished = await Promise.race([
        currentChild.completion.then(result => ({ kind: 'terminal', result })),
        sleep(pollMs).then(() => ({ kind: 'poll' })),
      ]);
      if (finished.kind === 'poll') {
        if (currentChild.ready && !currentChild._readySeen) {
          currentChild._readySeen = true; readyEvents++;
          currentChildRecord.ready_observed = true;
          const lease = captureWorkerLockLease(base, threadId, currentChild.child.pid);
          if (lease) {
            currentChildRecord.worker_lock_lease = lease;
            appendLifecycle(base, { event: 'worker_ready', pid: currentChild.child.pid, lock_lease_verified: true });
          } else {
            appendLifecycle(base, { event: 'worker_ready', pid: currentChild.child.pid, lock_lease_verified: false });
          }
          atomicJson(path.join(base, 'controller-child.json'), currentChildRecord);
        }
        if (shouldStop()) { shutdown = true; lastStatus = 'controller.stop'; }
        if (fs.existsSync(path.join(root, TEMP_STOP_NAME))) { shutdown = true; lastStatus = 'stopped'; }
        if (fs.existsSync(path.join(root, USER_STOP_NAME))) { shutdown = true; lastStatus = 'user_stopped'; }
        const latest = validateRuntime(root, sessionId);
        if (latest.status !== 'ready' || latest.configDigest !== configDigest) {
          shutdown = true; lastStatus = latest.status === 'ready' ? 'config_changed' : latest.status;
          if (!['stopped', 'user_stopped'].includes(latest.status)) writeTemporaryStop(root, threadId);
        }
        continue;
      }
      const result = finished.result;
      const shutdownStatus = shutdown ? lastStatus : null;
      const terminalPid = currentChildPid;
      const terminalLease = currentChildRecord?.worker_lock_lease ?? null;
      const terminalReadyObserved = currentChildRecord?.ready_observed === true;
      const terminalConfigDigest = currentChildRecord?.config_digest ?? null;
      currentChild = null;
      currentChildPid = null;
      currentChildRecord = null;
      lastStatus = result.status;
      const counts = Object.fromEntries(['received', 'accepted', 'processed', 'api_accepted', 'pending', 'unknown',
        'attempting', 'duplicates', 'conflicts', 'rejected', 'storage_rejected', 'ignored_after_limit']
        .filter(k => Number.isSafeInteger(result[k])).map(k => [k, result[k]]));
      const frames = Array.isArray(result.failure_frames) ? result.failure_frames
        .filter(frame => typeof frame === 'string' && /^companion_[a-z_]+\.mjs:\d{1,6}:\d{1,6}$/.test(frame)).slice(0,4) : [];
      const failure = result.status === 'worker_failed' ? {
        ...(['open','enqueue','trace','pending','settle','claimNext','reconcileStarted','restoreQueued','holdQueued','abandonDeadHead','releaseQueued','mood_tick'].includes(result.failure_operation)
          ? { failure_operation: result.failure_operation } : {}),
        ...(['transport_init','event_recovery','job_recovery','queue_reconcile','worker_tick','message_dispatch','internal_event_dispatch','task_result_dispatch','worker_shutdown'].includes(result.failure_phase)
          ? { failure_phase: result.failure_phase } : {}),
        ...(['ERR_SQLITE_ERROR','ERR_SQLITE_BUSY','EBUSY','EPERM','EACCES','ENOSPC','ENOENT','EIO','type_error','range_error','unexpected_error'].includes(result.failure_code)
          ? { failure_code: result.failure_code } : {}),
        ...(Number.isSafeInteger(result.sqlite_code)?{sqlite_code:result.sqlite_code}:{}),
        ...(frames.length?{failure_frames:frames}:{})
      } : {};
      appendLifecycle(base, { event: 'worker_terminal', status: result.status, pid: result.pid ?? null,
        batch: childBatches, ...counts, ...failure });
      atomicJson(path.join(base, 'controller-child.json'), { role: 'companion_private_worker', thread_id: threadId,
        pid: terminalPid, controller_pid: ownPid, worker_script: WORKER_SCRIPT,
        worker_lock_lease: terminalLease, config_digest: terminalConfigDigest, ready_observed: terminalReadyObserved,
        terminal_at: new Date().toISOString(), terminal_status: result.status, batch: childBatches, ...failure });
      let lockRecoveryFailed = false;
      if (terminalPid && fs.existsSync(path.join(base, 'worker.lock'))) {
        const reclaimed = terminalLease
          && archiveAndRemoveVerifiedLock(base, 'worker.lock', 'qq_private_worker', threadId, terminalPid, true, {}, terminalLease);
        if (reclaimed) appendLifecycle(base, { event: 'worker_lock_recovered_after_terminal', pid: terminalPid, batch: childBatches });
        else {
          lockRecoveryFailed = true;
          lastStatus = 'worker_lock_unverified';
          appendLifecycle(base, { event: 'worker_lock_unverified_after_terminal', pid: terminalPid, batch: childBatches });
        }
      }
      if (lockRecoveryFailed) break;
      if (shutdown || fs.existsSync(path.join(root, TEMP_STOP_NAME)) || fs.existsSync(path.join(root, USER_STOP_NAME))) {
        lastStatus = fs.existsSync(path.join(root, USER_STOP_NAME)) ? 'user_stopped'
          : shutdownStatus && shutdownStatus !== 'controller.stop' ? shutdownStatus
            : fs.existsSync(path.join(root, TEMP_STOP_NAME)) ? 'stopped' : 'controller.stop';
        break;
      }
      if (NORMAL_ROTATION.has(result.status) && (result.pending ?? 0) === 0 && (result.attempting ?? 0) === 0
          && Date.now() - lastEpisodeMaintenanceAt >= 30000) {
        lastEpisodeMaintenanceAt = Date.now();
        await runEpisodeArchiveMaintenance({ root, sessionId, surface: 'owner' });
      }
      if (NORMAL_ROTATION.has(result.status)) continue;
      if (TRANSPORT_WAIT.has(result.status)) { transportWaits = 0; continue; }
      if (TERMINAL_STOP.has(result.status)) break;
      lastStatus = 'unknown_failure';
      appendLifecycle(base, { event: 'unknown_worker_status', status: result.status });
      break;
    }
    const summary = { status: lastStatus, child_batches: childBatches, ready_events: readyEvents,
      transport_waits: transportWaits, thread_id: threadId };
    appendLifecycle(base, { event: 'controller_stopped', status: lastStatus, child_batches: childBatches });
    return summary;
  } catch (error) {
    lastStatus = error instanceof ListenerServiceError ? error.message : 'controller_failed';
    try { appendLifecycle(base, { event: 'controller_error', status: lastStatus, child_batches: childBatches }); } catch {}
    return { status: lastStatus, child_batches: childBatches, ready_events: readyEvents, transport_waits: transportWaits, thread_id: threadId };
  } finally {
    lock.release();
  }
}

export function requestServiceStop({ root: rootPath, sessionId } = {}) {
  const validated = validateRuntime(rootPath, sessionId, { allowTemporaryStop: true });
  if (validated.status !== 'ready') return { status: validated.status };
  const root = validated.root;
  const base = ensureState(root);
  if (!base) return { status: 'state_unavailable' };
  const writeResult = writeTemporaryStop(root, sessionId);
  if (writeResult === 'created') return { status: 'stop_requested' };
  if (writeResult === 'exists') return { status: 'stop_already_requested' };
  return { status: 'state_write_failed' };
}

export function resumeService({ root: rootPath, sessionId } = {}) {
  const validated = validateRuntime(rootPath, sessionId, { allowTemporaryStop: true });
  if (validated.status !== 'ready') return { status: validated.status };
  const stopFile = path.join(validated.root, TEMP_STOP_NAME);
  const current = safeReadJson(stopFile);
  if (!current) return { status: 'not_stopped' };
  if (current.data.role !== 'qq_private_worker' || current.data.thread_id !== sessionId) return { status: 'stop_marker_unverified' };
  try { fs.unlinkSync(stopFile); return { status: 'resumed' }; }
  catch { return { status: 'state_write_failed' }; }
}

export function readServiceStatus({ root: rootPath, sessionId } = {}) {
  let root;
  try { root = fs.realpathSync(rootPath); } catch { return { status: 'root_unavailable' }; }
  const worker = safeReadJson(path.join(root, 'worker-private.json'))?.data;
  if (!worker) return { status: 'config_unavailable' };
  if (worker.thread_id !== sessionId) return { status: 'foreign_session' };
  const base = path.join(root, 'qq-worker-state');
  try {
    const stat = fs.lstatSync(base);
    if (!stat.isDirectory() || stat.isSymbolicLink() || !fs.realpathSync(base).startsWith(`${root}${path.sep}`)) {
      return { status: 'state_unavailable' };
    }
  } catch (error) { if (error?.code !== 'ENOENT') return { status: 'state_unavailable' }; }
  const lock = safeReadJson(path.join(base, LOCK_NAME))?.data ?? null;
  const child = safeReadJson(path.join(base, 'controller-child.json'))?.data ?? null;
  const controllerAlive = lock?.role === 'companion_listener_controller' && lock.thread_id === sessionId
    && lock.controller_script === SERVICE_SCRIPT ? processLiveness(lock.pid) : 'unknown';
  const workerAlive = child?.role === 'companion_private_worker' && child.thread_id === sessionId
    && child.worker_script === WORKER_SCRIPT && !child.terminal_at ? processLiveness(child.pid) : 'unknown';
  let workerLeaseMatches = false;
  if (child?.worker_lock_lease && child.role === 'companion_private_worker' && child.thread_id === sessionId
      && child.worker_script === WORKER_SCRIPT) {
    const lockPath = path.join(base, 'worker.lock');
    try {
      const stat = fs.lstatSync(lockPath);
      const record = JSON.parse(fs.readFileSync(lockPath, 'utf8'));
      workerLeaseMatches = stat.isFile() && !stat.isSymbolicLink()
        && workerLockMatchesLease(stat, record, child.worker_lock_lease);
    } catch { workerLeaseMatches = false; }
  }
  let temporaryStopRequested = false;
  let userStopped = false;
  try {
    temporaryStopRequested = fs.existsSync(path.join(root, TEMP_STOP_NAME));
    userStopped = fs.existsSync(path.join(root, USER_STOP_NAME));
  } catch {}
  const qq = safeReadJson(path.join(root, 'qq-private.json'))?.data;
  const enabled = worker.enabled === true && qq?.enabled === true && qq.thread_id === sessionId;
  const currentConfig = validateRuntime(root, sessionId, { allowTemporaryStop: true });
  const configCurrent = currentConfig.status === 'ready' && typeof child?.config_digest === 'string'
    && child.config_digest === currentConfig.configDigest;
  const readyObserved = child?.ready_observed === true;
  const controllerIdentityMatches = !!lock && child?.controller_pid === lock.pid
    && child?.controller_token === lock.token && lock.controller_script === SERVICE_SCRIPT;
  const receiverReady = enabled && configCurrent && !temporaryStopRequested && !userStopped && controllerIdentityMatches
    && controllerAlive === 'alive' && workerAlive === 'alive' && readyObserved && workerLeaseMatches;
  return { status: 'status', controller_alive: controllerAlive, worker_alive: workerAlive,
    config_current: configCurrent, ready_observed: readyObserved, worker_lease_matches: workerLeaseMatches,
    receiver_ready: receiverReady,
    controller_lock: lock ? { role: lock.role, pid: lock.pid,
      thread_id: lock.thread_id, started_at: lock.started_at } : null,
    child: child ? { role: child.role, pid: child.pid, thread_id: child.thread_id,
      started_at: child.started_at, terminal_at: child.terminal_at, terminal_status: child.terminal_status } : null,
    temporary_stop_requested: temporaryStopRequested, user_stopped: userStopped };
}

function parseArgs(argv) {
  const args = [...argv];
  const options = new Map();
  let command = '';
  for (let i = 0; i < args.length; i++) {
    const token = args[i];
    if (['run', 'stop', 'resume', 'status'].includes(token)) command = token;
    else if (['--root', '--session-id'].includes(token)) options.set(token, args[++i]);
    else throw new ListenerServiceError('arguments_invalid');
  }
  if (!command || !options.get('--root') || !options.get('--session-id')) throw new ListenerServiceError('arguments_invalid');
  return { command, root: options.get('--root'), sessionId: options.get('--session-id') };
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  try {
    const parsed = parseArgs(process.argv.slice(2));
    let signalStop = false;
    const onSignal = () => {
      signalStop = true;
      if (parsed.command === 'run') requestServiceStop(parsed);
    };
    process.on('SIGINT', onSignal);
    process.on('SIGTERM', onSignal);
    const result = parsed.command === 'run' ? await runListenerService({ ...parsed, shouldStop: () => signalStop })
      : parsed.command === 'stop' ? requestServiceStop(parsed)
        : parsed.command === 'resume' ? resumeService(parsed) : readServiceStatus(parsed);
    process.off('SIGINT', onSignal);
    process.off('SIGTERM', onSignal);
    process.stdout.write(`${JSON.stringify(result)}\n`);
  } catch (error) {
    process.stdout.write(`${JSON.stringify({ status: error instanceof ListenerServiceError ? error.message : 'service_failed' })}\n`);
    process.exitCode = 2;
  }
}
