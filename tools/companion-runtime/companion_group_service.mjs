#!/usr/bin/env node
import { createHash, randomUUID } from 'node:crypto';
import { spawn } from 'node:child_process';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { controllerLeaseGraceSeconds } from './companion_group_policy.mjs';
import { runEpisodeArchiveMaintenance } from './companion_episode_maintenance.mjs';

const PACKAGE_DIR = path.dirname(fileURLToPath(import.meta.url));
export const SERVICE_SCRIPT = fileURLToPath(import.meta.url);
export const GROUP_WORKER = path.join(PACKAGE_DIR, 'companion_group_worker.mjs');
export const DEFAULT_MAX_SECONDS = 86400;
export const DEFAULT_MAX_MESSAGES = 100;
const STATE_DIR = 'qq-group-worker-state';
const CONTROLLER_LOCK = 'controller.lock';
const WORKER_SCRIPT_NAME = 'companion_group_worker.mjs';
const GROUP_PERSONA = String.raw`C:\dev\Nai\outputs\2026-10-27-gpt-companion-roadmap\runtime-data\persona\wakaba_mutsumi.md`;
const MAX_OUTPUT_BYTES = 128 * 1024;

export class GroupServiceError extends Error {
  constructor(code) { super(code); this.code = code; }
}

const digest = value => createHash('sha256').update(value).digest('hex');
const safeId = value => typeof value === 'string' && /^[1-9]\d*$/.test(value) && Number.isSafeInteger(Number(value));
const isRecord = value => !!value && typeof value === 'object' && !Array.isArray(value);

function safeReadJson(filename) {
  try {
    const stat = fs.lstatSync(filename);
    if (!stat.isFile() || stat.isSymbolicLink()) return { state: 'unsafe_file' };
    const value = JSON.parse(fs.readFileSync(filename, 'utf8'));
    return isRecord(value) ? { state: 'readable', value } : { state: 'invalid_shape' };
  } catch (error) { return { state: error?.code === 'ENOENT' ? 'missing' : 'invalid_json' }; }
}

function checkRuntimePath(root, filename, allowMissing = false) {
  const relative = path.relative(root, filename);
  if (!relative || relative === '..' || relative.startsWith(`..${path.sep}`) || path.isAbsolute(relative)) return false;
  let current = root;
  const parts = relative.split(path.sep);
  for (let index = 0; index < parts.length; index++) {
    current = path.join(current, parts[index]);
    try {
      const stat = fs.lstatSync(current);
      if (stat.isSymbolicLink() || (index < parts.length - 1 && !stat.isDirectory())) return false;
    } catch (error) {
      if (allowMissing && error?.code === 'ENOENT' && index === parts.length - 1) return true;
      return false;
    }
  }
  return true;
}

export function readGroupConfig(rootPath, sessionId) {
  let root;
  try { root = fs.realpathSync(rootPath); if (!fs.statSync(root).isDirectory()) throw new Error(); }
  catch { return { status: 'root_unavailable' }; }
  if (typeof sessionId !== 'string' || !sessionId) return { status: 'arguments_invalid' };
  const workerRead = safeReadJson(path.join(root, 'worker-group.json'));
  const routeRead = safeReadJson(path.join(root, 'qq-group.json'));
  const modelRead = safeReadJson(path.join(root, 'model-group.json'));
  if ([workerRead, routeRead, modelRead].some(item => item.state !== 'readable')) return { status: 'config_unavailable' };
  const worker = workerRead.value;
  const route = routeRead.value;
  const model = modelRead.value;
  if (worker.session_id !== sessionId || route.session_id !== sessionId || model.session_id !== sessionId) return { status: 'foreign_session' };
  const groupId = worker.group_id;
  const botId = route.bot_qq;
  if (!safeId(groupId) || !safeId(botId) || route.group_id !== groupId || route.account_id !== botId
      || model.group_id !== groupId || model.bot_id !== botId) return { status: 'config_identity_mismatch' };
  const identity = digest(JSON.stringify({ sessionId, groupId, botId, accountId: route.account_id }));
  const snapshot = digest(JSON.stringify({ worker, route, model }));
  const base = { root, sessionId, identity, snapshot, worker, route, model,
    groupIdHash: digest(groupId).slice(0, 12) };
  const workerSchema = (worker.mode === undefined || ['quiet', 'natural', 'active'].includes(worker.mode))
    && (worker.names === undefined || (Array.isArray(worker.names) && worker.names.every(value => typeof value === 'string')))
    && (worker.current_topic_id === undefined || (typeof worker.current_topic_id === 'string' && !!worker.current_topic_id.trim()))
    && (worker.cooldown_ms === undefined || (Number.isSafeInteger(worker.cooldown_ms) && worker.cooldown_ms >= 0 && worker.cooldown_ms <= 86400000));
  if (!workerSchema) return { ...base, status: 'config_invalid' };
  if (worker.enabled !== true || worker.paused !== false || route.enabled !== true || route.paused !== false
      || model.enabled !== true || model.paused !== false) return { ...base, status: 'disabled' };
  if (route.send_enabled !== undefined && typeof route.send_enabled !== 'boolean') return { ...base, status: 'config_invalid' };
  if (route.send_enabled === true && (typeof route.authorization_ref !== 'string' || !route.authorization_ref.trim())) return { ...base, status: 'send_authorization_missing' };
  if (path.win32.normalize(String(model.persona_path ?? '')).toLowerCase() !== path.win32.normalize(GROUP_PERSONA).toLowerCase()) return { ...base, status: 'model_config_mismatch' };
  return { ...base, status: 'valid' };
}

function stateBase(root, create = false) {
  const directory = path.join(root, STATE_DIR);
  try {
    const stat = fs.lstatSync(directory);
    if (!stat.isDirectory() || stat.isSymbolicLink() || fs.realpathSync(directory) !== directory) return null;
  } catch (error) {
    if (!create || error?.code !== 'ENOENT') return null;
    try { fs.mkdirSync(directory, { mode: 0o700 }); } catch { return null; }
    try { const stat = fs.lstatSync(directory); if (!stat.isDirectory() || stat.isSymbolicLink() || fs.realpathSync(directory) !== directory) return null; }
    catch { return null; }
  }
  return directory;
}

function controllerPath(base) { return path.join(base, CONTROLLER_LOCK); }
function workerPath(base, identity) { return path.join(base, `worker-${identity}.lock`); }

function readControl(root, config) {
  const base = path.join(root, STATE_DIR);
  const file = path.join(base, `control-${config.identity}.json`);
  if (!fs.existsSync(base)) return { status: 'active', revision: 0, paused: false, stopped: false };
  if (!checkRuntimePath(root, file, true)) return { status: 'state_unknown' };
  const read = safeReadJson(file);
  if (read.state === 'missing') return { status: 'active', revision: 0, paused: false, stopped: false };
  if (read.state !== 'readable') return { status: 'state_unknown' };
  const control = read.value;
  if (control.role !== 'qq_group_worker_control' || control.identity !== config.identity
      || !Number.isSafeInteger(control.revision) || control.revision < 0
      || typeof control.paused !== 'boolean' || typeof control.stopped !== 'boolean') return { status: 'state_unknown' };
  return { status: control.stopped ? 'stopped' : control.paused ? 'paused' : 'active',
    revision: control.revision, paused: control.paused, stopped: control.stopped };
}

function readStateIdentity(root, config) {
  const basePath = path.join(root, STATE_DIR);
  let base;
  try { base = fs.lstatSync(basePath); } catch (error) { return error?.code === 'ENOENT' ? 'absent' : 'unverified'; }
  let realBase;
  try { realBase = fs.realpathSync(basePath); } catch { return 'unverified'; }
  if (!base.isDirectory() || base.isSymbolicLink() || realBase !== basePath) return 'unverified';
  const filename = path.join(basePath, 'identity.json');
  if (!checkRuntimePath(root, filename, true)) return 'unverified';
  const read = safeReadJson(filename);
  if (read.state === 'missing') return 'absent';
  if (read.state !== 'readable') return 'unverified';
  const value = read.value;
  return value.role === 'qq_group_worker' && value.identity === config.identity
    && value.session_id === config.sessionId && value.group_id === config.worker.group_id
    && value.bot_qq === config.route.bot_qq ? 'valid' : 'mismatch';
}

function listWorkerLocks(base) {
  try { return fs.readdirSync(base).filter(name => /^worker-[a-f0-9]{64}\.lock$/.test(name)); }
  catch { return []; }
}

function processState(pid) {
  if (!Number.isSafeInteger(pid) || pid < 1) return 'unknown';
  try { process.kill(pid, 0); return 'alive'; }
  catch (error) { return error?.code === 'ESRCH' ? 'dead' : 'unknown'; }
}

export function processDefinitelyDead(pid) { return processState(pid) === 'dead'; }

function commandLineMatches(pid, script, root, sessionId) {
  if (!Number.isSafeInteger(pid) || pid < 1) return false;
  try {
    let command;
    if (process.platform === 'win32') {
      const source = `$p=Get-CimInstance Win32_Process -Filter 'ProcessId = ${pid}'; if($p){[Console]::Out.WriteLine([Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($p.CommandLine)))}`;
      const encoded = execFileSync('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command', source],
        { encoding: 'utf8', windowsHide: true, timeout: 2500 }).trim();
      if (!encoded) return false;
      command = Buffer.from(encoded, 'base64').toString('utf8');
    } else command = fs.readFileSync(`/proc/${pid}/cmdline`, 'utf8').replaceAll('\0', ' ');
    return command.toLowerCase().includes(script.toLowerCase())
      && command.toLowerCase().includes(root.toLowerCase()) && command.includes(sessionId);
  } catch { return false; }
}

function readControllerLock(root, config, { verifyProcess = commandLineMatches } = {}) {
  const basePath = path.join(root, STATE_DIR);
  try { fs.lstatSync(basePath); } catch (error) { return error?.code === 'ENOENT' ? { status: 'absent', owner: null } : { status: 'unverified', owner: null }; }
  const base = stateBase(root, false);
  if (!base) return { status: 'unverified', owner: null };
  const filename = controllerPath(base);
  if (!checkRuntimePath(root, filename, true)) return { status: 'unverified', owner: null };
  const before = (() => { try { return fs.lstatSync(filename); } catch { return null; } })();
  if (!before) return { status: 'absent', owner: null };
  if (!before.isFile() || before.isSymbolicLink()) return { status: 'unverified', owner: null };
  const read = safeReadJson(filename);
  if (read.state !== 'readable') return { status: 'unverified', owner: null };
  const record = read.value;
  if (record.role !== 'companion_group_controller' || record.script !== 'companion_group_service.mjs'
      || record.script_path !== SERVICE_SCRIPT
      || record.root !== root || record.session_id !== config.sessionId || record.identity !== config.identity
      || !Number.isSafeInteger(record.pid) || typeof record.owner_token !== 'string') return { status: 'foreign_or_unknown_owner', owner: null };
  const after = (() => { try { return fs.lstatSync(filename); } catch { return null; } })();
  if (!after || before.dev !== after.dev || before.ino !== after.ino) return { status: 'unverified', owner: null };
  const pidState = processState(record.pid);
  const leaseValid = Number.isFinite(Date.parse(record.lease_until)) && Date.parse(record.lease_until) > Date.now();
  let processVerified = false;
  if (pidState === 'alive') { try { processVerified = verifyProcess(record.pid, SERVICE_SCRIPT, root, config.sessionId); } catch {} }
  const status = pidState === 'dead' ? 'stale_owner' : processVerified && leaseValid ? 'running' : 'unknown_owner';
  return { status, owner: { pid: record.pid, pid_state: pidState, process_verified: processVerified,
    lease_valid: leaseValid, started_at: record.started_at, batch: record.batch ?? 0,
    child_pid: Number.isSafeInteger(record.child_pid) ? record.child_pid : null,
    child_status: typeof record.child_status === 'string' ? record.child_status : null } };
}

function readWorkerLock(root, config) {
  const basePath = path.join(root, STATE_DIR);
  try { fs.lstatSync(basePath); } catch (error) { return error?.code === 'ENOENT'
    ? { status: 'absent', record: null, lease: null } : { status: 'unverified', record: null, lease: null }; }
  const base = stateBase(root, false);
  if (!base) return { status: 'unverified', record: null, lease: null };
  const filename = workerPath(base, config.identity);
  if (!checkRuntimePath(root, filename, true)) return { status: 'unverified', record: null, lease: null };
  let before;
  try { before = fs.lstatSync(filename); } catch (error) { return error?.code === 'ENOENT'
    ? { status: listWorkerLocks(base).length ? 'foreign_lock_present' : 'absent', record: null, lease: null }
    : { status: 'unverified', record: null, lease: null }; }
  if (!before.isFile() || before.isSymbolicLink()) return { status: 'unverified', record: null, lease: null };
  const read = safeReadJson(filename);
  if (read.state !== 'readable') return { status: 'unverified', record: null, lease: null };
  const record = read.value;
  const exact = record.role === 'qq_group_worker' && record.script === WORKER_SCRIPT_NAME
    && record.script_path === GROUP_WORKER && record.root === root && record.session_id === config.sessionId
    && record.identity === config.identity && Number.isSafeInteger(record.pid) && record.pid > 0
    && typeof record.owner_token === 'string';
  const after = (() => { try { return fs.lstatSync(filename); } catch { return null; } })();
  if (!exact || !after || before.dev !== after.dev || before.ino !== after.ino) return { status: 'unverified', record: null, lease: null };
  const pidState = processState(record.pid);
  const leaseValid = Number.isFinite(Date.parse(record.lease_until)) && Date.parse(record.lease_until) > Date.now();
  const processVerified = pidState === 'alive' && commandLineMatches(record.pid, GROUP_WORKER, root, config.sessionId);
  const status = pidState === 'dead' ? 'dead_exact_lease' : processVerified && leaseValid ? 'running' : 'unknown';
  const lease = { dev: String(before.dev), ino: String(before.ino), role: record.role, script: record.script,
    script_path: record.script_path, root: record.root, session_id: record.session_id, identity: record.identity,
    pid: record.pid, owner_token: record.owner_token, started_at: record.started_at,
    control_revision: record.control_revision, lease_until: record.lease_until };
  return { status, record, lease, pidState, leaseValid, processVerified };
}

function captureChildLease(root, config, childPid) {
  const base = stateBase(root, false);
  if (!base) return null;
  const filename = workerPath(base, config.identity);
  try {
    const before = fs.lstatSync(filename);
    if (!before.isFile() || before.isSymbolicLink()) return null;
    const record = JSON.parse(fs.readFileSync(filename, 'utf8'));
    const after = fs.lstatSync(filename);
    if (before.dev !== after.dev || before.ino !== after.ino || record.role !== 'qq_group_worker'
        || record.script !== WORKER_SCRIPT_NAME || record.script_path !== GROUP_WORKER
        || record.root !== root || record.session_id !== config.sessionId || record.identity !== config.identity
        || record.pid !== childPid || typeof record.owner_token !== 'string'
        || !Number.isSafeInteger(record.control_revision)) return null;
    return { dev: String(before.dev), ino: String(before.ino), role: record.role, script: record.script,
      script_path: record.script_path, root: record.root, session_id: record.session_id, identity: record.identity,
      pid: record.pid, owner_token: record.owner_token, started_at: record.started_at,
      control_revision: record.control_revision, lease_until: record.lease_until };
  } catch { return null; }
}

function archiveVerifiedDeadWorkerLock(root, config, lease, { isPidDead = processDefinitelyDead } = {}) {
  if (!lease || !isPidDead(lease.pid)) return 'worker_lock_unverified';
  const base = stateBase(root, false);
  if (!base) return 'worker_lock_unverified';
  const filename = workerPath(base, config.identity);
  if (!checkRuntimePath(root, filename)) return 'worker_lock_unverified';
  try {
    const before = fs.lstatSync(filename);
    const record = JSON.parse(fs.readFileSync(filename, 'utf8'));
    if (!before.isFile() || before.isSymbolicLink() || String(before.dev) !== lease.dev || String(before.ino) !== lease.ino
        || record.role !== lease.role || record.script !== lease.script || record.script_path !== lease.script_path
        || record.root !== lease.root || record.session_id !== lease.session_id || record.identity !== lease.identity
        || record.pid !== lease.pid || record.owner_token !== lease.owner_token || record.started_at !== lease.started_at
        || record.control_revision !== lease.control_revision) return 'worker_lock_unverified';
    const verify = fs.lstatSync(filename);
    const reread = JSON.parse(fs.readFileSync(filename, 'utf8'));
    if (!verify.isFile() || verify.isSymbolicLink() || verify.dev !== before.dev || verify.ino !== before.ino
        || reread.owner_token !== lease.owner_token || reread.pid !== lease.pid || reread.identity !== config.identity
        || !isPidDead(lease.pid)) return 'worker_lock_unverified';
    const archive = path.join(base, `worker-stale-${lease.pid}-${randomUUID()}.json`);
    if (!checkRuntimePath(root, archive, true)) return 'worker_lock_unverified';
    fs.renameSync(filename, archive);
    return 'worker_lock_released';
  } catch (error) { return error?.code === 'ENOENT' ? 'worker_lock_released' : 'worker_lock_unverified'; }
}

function createControllerLock(root, config, maxSeconds) {
  const base = stateBase(root, true);
  if (!base) return { status: 'state_unavailable' };
  const filename = controllerPath(base);
  if (!checkRuntimePath(root, filename, true)) return { status: 'state_unavailable' };
  const existing = readControllerLock(root, config);
  if (existing.status !== 'absent') return { status: existing.status === 'stale_owner' ? 'stale_controller_lock' : 'controller_owner_present' };
  if (listWorkerLocks(base).length) return { status: 'worker_lock_present' };
  const ownerToken = randomUUID();
  const now = new Date();
  const record = { role: 'companion_group_controller', script: 'companion_group_service.mjs',
    script_path: SERVICE_SCRIPT, root, session_id: config.sessionId, identity: config.identity,
    snapshot: config.snapshot, pid: process.pid, owner_token: ownerToken, started_at: now.toISOString(),
    lease_until: new Date(now.getTime() + (maxSeconds + controllerLeaseGraceSeconds(config)) * 1000).toISOString(), batch: 0,
    child_pid: null, child_status: null };
  let fd;
  try {
    fd = fs.openSync(filename, 'wx', 0o600);
    fs.writeFileSync(fd, `${JSON.stringify(record)}\n`);
    fs.fsyncSync(fd);
    const stat = fs.fstatSync(fd);
    return { status: 'owned', base, filename, fd, stat, ownerToken, record };
  } catch (error) {
    if (fd !== undefined) try { fs.closeSync(fd); } catch {}
    return { status: error?.code === 'EEXIST' ? 'controller_owner_present' : 'state_write_failed' };
  }
}

function writeControllerLock(lock, record) {
  try {
    if (!checkRuntimePath(lock.record.root, lock.filename)) return false;
    const before = fs.lstatSync(lock.filename);
    const existing = JSON.parse(fs.readFileSync(lock.filename, 'utf8'));
    if (!before.isFile() || before.isSymbolicLink() || before.dev !== lock.stat.dev || before.ino !== lock.stat.ino
        || existing.owner_token !== lock.ownerToken || existing.pid !== process.pid || existing.identity !== record.identity) return false;
    fs.ftruncateSync(lock.fd, 0);
    fs.writeSync(lock.fd, `${JSON.stringify(record)}\n`, 0, 'utf8');
    fs.fsyncSync(lock.fd);
    return true;
  } catch { return false; }
}

function releaseControllerLock(lock) {
  if (!lock || lock.status !== 'owned') return false;
  let released = false;
  try {
    if (!checkRuntimePath(lock.record.root, lock.filename)) throw new Error('unsafe_path');
    const stat = fs.lstatSync(lock.filename);
    const record = JSON.parse(fs.readFileSync(lock.filename, 'utf8'));
    if (stat.isFile() && !stat.isSymbolicLink() && stat.dev === lock.stat.dev && stat.ino === lock.stat.ino
        && record.role === 'companion_group_controller' && record.pid === process.pid
        && record.identity === lock.record.identity && record.owner_token === lock.ownerToken) {
      fs.unlinkSync(lock.filename);
      released = true;
    }
  } catch {}
  try { fs.closeSync(lock.fd); } catch {}
  return released;
}

function readChildJson(output) {
  try {
    const result = JSON.parse(output.trim());
    if (!isRecord(result) || typeof result.status !== 'string') return null;
    const safe = { status: result.status };
    for (const field of ['received', 'accepted', 'unknown', 'duplicates', 'conflicts', 'intake_failures', 'processing_failures']) {
      if (Number.isSafeInteger(result[field]) && result[field] >= 0) safe[field] = result[field];
    }
    return safe;
  } catch { return null; }
}

function spawnGroupWorker({ root, sessionId, maxSeconds, maxMessages }) {
  return spawn(process.execPath, [GROUP_WORKER, 'run', '--root', root, '--session-id', sessionId,
    '--max-seconds', String(maxSeconds), '--max-messages', String(maxMessages)],
  { cwd: PACKAGE_DIR, windowsHide: true, shell: false, detached: true, stdio: ['ignore', 'pipe', 'pipe'] });
}

function awaitGroupWorker(child, root, config, { onReady = () => {} } = {}) {
  return new Promise(resolve => {
    let output = '';
    let outputOverflow = false;
    let stderrCarry = '';
    let workerLease = null;
    let settled = false;
    const finish = result => { if (!settled) { settled = true; resolve(result); } };
    if (child.stdout) {
      child.stdout.setEncoding('utf8');
      child.stdout.on('data', chunk => {
        const size = Buffer.byteLength(output, 'utf8');
        if (size < MAX_OUTPUT_BYTES) output += String(chunk).slice(0, MAX_OUTPUT_BYTES - size);
        else outputOverflow = true;
      });
    }
    if (child.stderr) {
      child.stderr.setEncoding('utf8');
      child.stderr.on('data', chunk => {
        stderrCarry += String(chunk);
        const lines = stderrCarry.split(/\r?\n/);
        stderrCarry = lines.pop() ?? '';
        if (lines.includes('QQ_GROUP_WORKER_READY')) {
          workerLease = captureChildLease(root, config, child.pid);
          try { onReady(workerLease); } catch {}
        }
        if (stderrCarry.length > 256) stderrCarry = stderrCarry.slice(-256);
      });
    }
    child.once('error', error => finish({ status: 'worker_spawn_failed', errorCode: error?.code ?? null, childPid: child.pid ?? null }));
    child.once('close', (code, signal) => finish({ status: 'closed', code, signal, childPid: child.pid ?? null,
      output, outputOverflow, workerLease }));
  });
}

function updateTotals(totals, result) {
  for (const name of ['received', 'accepted', 'unknown', 'duplicates', 'conflicts', 'intake_failures', 'processing_failures']) {
    totals[name] += Number.isSafeInteger(result?.[name]) ? result[name] : 0;
  }
}

function publicStatusResult(status, config, details = {}) {
  return { status, groupIdHash: config.groupIdHash ?? null, config_valid: config.status === 'valid', ...details };
}

export function readGroupServiceStatus(rootPath, sessionId, { verifyProcess = commandLineMatches } = {}) {
  const config = readGroupConfig(rootPath, sessionId);
  if (!config.root) return { status: 'status', config_status: config.status, config_valid: false, groupIdHash: null };
  const base = stateBase(config.root, false);
  const control = config.identity ? readControl(config.root, config) : { status: 'state_unknown' };
  const identityState = config.identity ? readStateIdentity(config.root, config) : 'unverified';
  const controller = config.identity ? readControllerLock(config.root, config, { verifyProcess }) : { status: 'unknown_owner', owner: null };
  const worker = config.identity ? readWorkerLock(config.root, config) : { status: 'unverified' };
  const controllerProcessVerified = !!controller.owner?.process_verified;
  return { status: 'status', config_status: config.status, groupIdHash: config.groupIdHash ?? null,
    config_valid: config.status === 'valid', base_present: !!base,
    control: control.status, state_identity: identityState,
    controller: { state: controller.status, pid_state: controller.owner?.pid_state ?? 'unknown',
      process_verified: controllerProcessVerified, lease_valid: controller.owner?.lease_valid ?? false,
      pid: controller.owner?.pid ?? null, batch: controller.owner?.batch ?? null },
    worker: { state: worker.status, pid_state: worker.pidState ?? processState(worker.record?.pid),
      process_verified: worker.processVerified ?? false, lease_valid: worker.leaseValid ?? false,
      pid: worker.record?.pid ?? null } };
}

function sameWorkerLease(actual, captured) {
  return !!actual && !!captured && actual.status === 'dead_exact_lease'
    && actual.lease.dev === captured.dev && actual.lease.ino === captured.ino
    && actual.lease.pid === captured.pid && actual.lease.owner_token === captured.owner_token
    && actual.lease.identity === captured.identity;
}

export async function runGroupService({ root: rootPath, sessionId, maxSeconds = DEFAULT_MAX_SECONDS,
  maxMessages = DEFAULT_MAX_MESSAGES, spawnChild = spawnGroupWorker, isPidDead = processDefinitelyDead,
  verifyProcess = commandLineMatches, sleep = ms => new Promise(resolve => setTimeout(resolve,ms)) } = {}) {
  if (typeof sessionId !== 'string' || !sessionId || !Number.isInteger(maxSeconds) || maxSeconds < 1 || maxSeconds > DEFAULT_MAX_SECONDS
      || !Number.isInteger(maxMessages) || maxMessages < 1 || maxMessages > DEFAULT_MAX_MESSAGES) return { status: 'arguments_invalid' };
  let config = readGroupConfig(rootPath, sessionId);
  if (config.status !== 'valid') return publicStatusResult(config.status, config);
  const initialIdentity = readStateIdentity(config.root, config);
  if (initialIdentity !== 'absent' && initialIdentity !== 'valid') return publicStatusResult('state_identity_unverified', config);
  const initialControl = readControl(config.root, config);
  if (initialControl.status !== 'active') return publicStatusResult(initialControl.status, config);
  const lock = createControllerLock(config.root, config, maxSeconds);
  if (lock.status !== 'owned') return publicStatusResult(lock.status, config);
  let releaseAtEnd = false;
  let lockReleased = false;
  let childActive = false;
  const totals = { received: 0, accepted: 0, unknown: 0, duplicates: 0, conflicts: 0, intake_failures: 0, processing_failures: 0 };
  let batches = 0;
  let reconnectDelayMs = 1000;
  let lastEpisodeMaintenanceAt = 0;
  let finalStatus = 'controller_error';
  try {
    while (true) {
      config = readGroupConfig(config.root, sessionId);
      if (config.status !== 'valid' || config.identity !== lock.record.identity || config.snapshot !== lock.record.snapshot) {
        finalStatus = config.status === 'valid' ? 'config_changed' : config.status;
        releaseAtEnd = true;
        break;
      }
      const control = readControl(config.root, config);
      if (control.status !== 'active') { finalStatus = control.status; releaseAtEnd = control.status === 'paused' || control.status === 'stopped'; break; }
      const existingWorker = readWorkerLock(config.root, config);
      if (existingWorker.status !== 'absent') { finalStatus = 'worker_lock_present_or_unknown'; break; }
      const now = new Date();
      const nextRecord = { ...lock.record, lease_until: new Date(now.getTime() + (maxSeconds + controllerLeaseGraceSeconds(config)) * 1000).toISOString(),
        batch: batches + 1, child_pid: null, child_status: null };
      if (!writeControllerLock(lock, nextRecord)) { finalStatus = 'controller_lock_unverified'; break; }
      lock.record = nextRecord;
      let child;
      try { child = spawnChild({ root: config.root, sessionId, maxSeconds, maxMessages }); }
      catch { finalStatus = 'worker_spawn_failed'; break; }
      if (!child || !child.stdout || !child.stderr || !Number.isSafeInteger(child.pid) || child.pid < 1) {
        finalStatus = 'worker_spawn_failed'; break;
      }
      childActive = true;
      const childState = await awaitGroupWorker(child, config.root, config, { onReady: lease => {
        const updated = { ...lock.record, child_pid: child.pid, child_status: lease ? 'ready_lease_captured' : 'ready_lease_unknown' };
        if (!writeControllerLock(lock, updated)) finalStatus = 'controller_lock_unverified';
        else lock.record = updated;
      } });
      childActive = false;
      if (childState.status !== 'closed') { finalStatus = childState.status; break; }
      batches++;
      if (childState.outputOverflow) { finalStatus = 'worker_output_overflow'; break; }
      const childResult = readChildJson(childState.output);
      if (childState.code !== 0 || childState.signal || !childResult) { finalStatus = 'worker_exit_unknown'; break; }
      const stateIdentity = readStateIdentity(config.root, config);
      if (stateIdentity !== 'valid') { finalStatus = 'state_identity_unverified'; break; }
      const workerLock = readWorkerLock(config.root, config);
      if (workerLock.status === 'absent') {
        // The worker's owned lock disappeared before child close was observed.
      } else if (sameWorkerLease(workerLock, childState.workerLease)) {
        const released = archiveVerifiedDeadWorkerLock(config.root, config, childState.workerLease, { isPidDead });
        if (released !== 'worker_lock_released') { finalStatus = 'worker_lock_unverified'; break; }
      } else { finalStatus = 'worker_lock_unverified'; break; }
      const terminalRecord = { ...lock.record, child_pid: child.pid, child_status: childResult.status,
        last_exit_code: childState.code, last_batch_finished_at: new Date().toISOString() };
      if (!writeControllerLock(lock, terminalRecord)) { finalStatus = 'controller_lock_unverified'; break; }
      lock.record = terminalRecord;
      updateTotals(totals, childResult);
      const transitionConfig = readGroupConfig(config.root, sessionId);
      if (transitionConfig.status !== 'valid' || transitionConfig.identity !== config.identity
          || transitionConfig.snapshot !== config.snapshot) { finalStatus = 'config_changed'; releaseAtEnd = true; break; }
      const transitionControl = readControl(config.root, transitionConfig);
      if (transitionControl.status !== 'active') {
        finalStatus = transitionControl.status;
        releaseAtEnd = transitionControl.status === 'paused' || transitionControl.status === 'stopped';
        break;
      }
      if (['time_limit','message_limit'].includes(childResult.status)
          && (childResult.pending ?? 0) === 0 && (childResult.attempting ?? 0) === 0
          && Date.now() - lastEpisodeMaintenanceAt >= 30000) {
        lastEpisodeMaintenanceAt = Date.now();
        await runEpisodeArchiveMaintenance({ root: config.root, sessionId, surface: 'group', groupId: config.groupId });
      }
      if (['time_limit', 'message_limit'].includes(childResult.status)) { reconnectDelayMs = 1000; continue; }
      if (['transport_closed','transport_unavailable'].includes(childResult.status)) {
        await sleep(reconnectDelayMs);
        reconnectDelayMs = Math.min(reconnectDelayMs * 2, 30000);
        continue;
      }
      finalStatus = childResult.status;
      releaseAtEnd = ['paused', 'stopped', 'config_changed'].includes(finalStatus);
      break;
    }
  } catch {
    finalStatus = childActive ? 'controller_error_child_unobserved' : 'controller_error';
  } finally {
    if (!childActive && releaseAtEnd) lockReleased = releaseControllerLock(lock);
    else {
      try { fs.closeSync(lock.fd); } catch {}
    }
  }
  return { status: finalStatus, batches, controller_lock: lockReleased ? 'released' : 'preserved', ...totals };
}

export function recoverGroupService(rootPath, sessionId, { isPidDead = processDefinitelyDead } = {}) {
  const config = readGroupConfig(rootPath, sessionId);
  if (!config.identity || !config.root) return publicStatusResult(config.status, config);
  const base = stateBase(config.root, false);
  if (!base) return publicStatusResult('no_controller_lock', config);
  const filename = controllerPath(base);
  let before;
  let record;
  try {
    if (!checkRuntimePath(config.root, filename)) return publicStatusResult('controller_lock_unverified', config);
    before = fs.lstatSync(filename);
    if (!before.isFile() || before.isSymbolicLink()) return publicStatusResult('controller_lock_unverified', config);
    record = JSON.parse(fs.readFileSync(filename, 'utf8'));
  } catch (error) { return publicStatusResult(error?.code === 'ENOENT' ? 'no_controller_lock' : 'controller_lock_unverified', config); }
  if (record.role !== 'companion_group_controller' || record.script !== 'companion_group_service.mjs'
      || record.script_path !== SERVICE_SCRIPT || record.root !== config.root || record.session_id !== sessionId
      || record.identity !== config.identity || !Number.isSafeInteger(record.pid) || !/^[0-9a-f-]{36}$/i.test(record.owner_token ?? '')) {
    return publicStatusResult('foreign_or_unknown_owner', config);
  }
  const control = readControl(config.root, config);
  if (control.status === 'state_unknown') return publicStatusResult('control_state_unknown', config);
  if (listWorkerLocks(base).length) return publicStatusResult('worker_lock_requires_separate_recovery', config);
  if (!isPidDead(record.pid)) return publicStatusResult('controller_pid_not_proven_dead', config);
  try {
    const verify = fs.lstatSync(filename);
    const reread = JSON.parse(fs.readFileSync(filename, 'utf8'));
    if (!verify.isFile() || verify.isSymbolicLink() || verify.dev !== before.dev || verify.ino !== before.ino
        || reread.role !== record.role || reread.script_path !== record.script_path || reread.root !== record.root
        || reread.session_id !== record.session_id || reread.identity !== record.identity
        || reread.pid !== record.pid || reread.owner_token !== record.owner_token || !isPidDead(record.pid)) {
      return publicStatusResult('controller_lock_changed', config);
    }
    const archive = path.join(base, `controller-stale-${record.pid}-${randomUUID()}.json`);
    if (!checkRuntimePath(config.root, archive, true)) return publicStatusResult('state_unavailable', config);
    fs.renameSync(filename, archive);
    return publicStatusResult('recovered', config, { archived: true, control: control.status });
  } catch { return publicStatusResult('controller_lock_changed', config); }
}

function parseCli(argv) {
  const values = new Map();
  let command = '';
  const args = [...argv];
  command = args.shift() ?? '';
  if (!['status', 'recover', 'run'].includes(command)) throw new GroupServiceError('arguments_invalid');
  const allowed = new Set(['--root', '--session-id', '--max-seconds', '--max-messages']);
  while (args.length) {
    const name = args.shift();
    if (!allowed.has(name) || !args.length || values.has(name)) throw new GroupServiceError('arguments_invalid');
    values.set(name, args.shift());
  }
  if (!values.get('--root') || !values.get('--session-id')) throw new GroupServiceError('arguments_invalid');
  const maxSeconds = Number(values.get('--max-seconds') ?? DEFAULT_MAX_SECONDS);
  const maxMessages = Number(values.get('--max-messages') ?? DEFAULT_MAX_MESSAGES);
  if (!Number.isInteger(maxSeconds) || maxSeconds < 1 || maxSeconds > DEFAULT_MAX_SECONDS
      || !Number.isInteger(maxMessages) || maxMessages < 1 || maxMessages > DEFAULT_MAX_MESSAGES) throw new GroupServiceError('arguments_invalid');
  return { command, root: values.get('--root'), sessionId: values.get('--session-id'), maxSeconds, maxMessages };
}

if (process.argv[1] && path.resolve(process.argv[1]) === SERVICE_SCRIPT) {
  try {
    const parsed = parseCli(process.argv.slice(2));
    const result = parsed.command === 'status' ? readGroupServiceStatus(parsed.root, parsed.sessionId)
      : parsed.command === 'recover' ? recoverGroupService(parsed.root, parsed.sessionId)
        : await runGroupService(parsed);
    process.stdout.write(`${JSON.stringify(result)}\n`);
    if (parsed.command === 'status') process.exitCode = result.config_valid ? 0 : 2;
    else if (!['running', 'recovered', 'paused', 'stopped', 'config_changed', 'time_limit', 'message_limit'].includes(result.status)) process.exitCode = 2;
  } catch (error) {
    process.stdout.write(`${JSON.stringify({ status: error instanceof GroupServiceError ? error.code : 'service_error' })}\n`);
    process.exitCode = 2;
  }
}
