import { createHash, randomBytes } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';

const RUNNER = 'codex-native-v1';
const ID_PATTERN = /^[1-9]\d{0,19}$/;

export class PrivateCapabilityConfigError extends Error {
  constructor(code) { super(code); this.name = 'PrivateCapabilityConfigError'; this.code = code; }
}

function fail(code) { throw new PrivateCapabilityConfigError(code); }

function readConfig(root, name) {
  const file = path.join(root, name);
  try {
    const stat = fs.lstatSync(file);
    if (!stat.isFile() || stat.isSymbolicLink()) fail('unsafe_config_file');
    const bytes = fs.readFileSync(file);
    const value = JSON.parse(bytes.toString('utf8'));
    if (!value || typeof value !== 'object' || Array.isArray(value)) fail('config_invalid');
    return { file, bytes, value };
  } catch (error) {
    if (error instanceof PrivateCapabilityConfigError) throw error;
    fail(error?.code === 'ENOENT' ? 'config_missing' : 'config_invalid');
  }
}

function selectedState({ target, peerId }) {
  if (!target || typeof target !== 'object' || typeof target.root !== 'string'
      || typeof target.sessionId !== 'string' || !target.sessionId
      || typeof target.peerId !== 'string' || target.peerId !== peerId) fail('peer_not_configured');
  const root = path.resolve(target.root);
  let realRoot;
  try {
    const stat = fs.lstatSync(root);
    if (!stat.isDirectory() || stat.isSymbolicLink()) fail('unsafe_config_root');
    realRoot = fs.realpathSync(root);
  } catch (error) {
    if (error instanceof PrivateCapabilityConfigError) throw error;
    fail('config_root_unavailable');
  }
  if (path.resolve(realRoot).toLowerCase() !== root.toLowerCase()) fail('unsafe_config_root');
  const worker = readConfig(root, 'worker-private.json');
  const qq = readConfig(root, 'qq-private.json');
  if (worker.value.thread_id !== target.sessionId || qq.value.thread_id !== target.sessionId
      || qq.value.master_qq !== peerId || !ID_PATTERN.test(String(qq.value.bot_qq ?? ''))
      || !Number.isSafeInteger(Number(qq.value.bot_qq))) fail('scope_mismatch');
  if (typeof worker.value.enabled !== 'boolean' || typeof qq.value.enabled !== 'boolean') fail('config_invalid');
  if (worker.value.drawing_enabled !== undefined && typeof worker.value.drawing_enabled !== 'boolean') fail('drawing_config_invalid');
  if (worker.value.drawing_runner !== undefined && worker.value.drawing_runner !== RUNNER) fail('drawing_config_invalid');
  if (qq.value.drawing_authorization_ref !== undefined
      && (typeof qq.value.drawing_authorization_ref !== 'string' || !qq.value.drawing_authorization_ref.trim())) fail('drawing_config_invalid');
  const enabled = worker.value.drawing_enabled === true;
  const runnerValid = worker.value.drawing_runner === RUNNER;
  const authorizationConfigured = typeof qq.value.drawing_authorization_ref === 'string'
    && !!qq.value.drawing_authorization_ref.trim();
  if (enabled && (!runnerValid || !authorizationConfigured)) fail('drawing_config_invalid');
  return { root, peerId, sessionId: target.sessionId, worker, qq, enabled,
    runner: worker.value.drawing_runner ?? null, authorizationConfigured,
    peerHash: createHash('sha256').update(peerId, 'utf8').digest('hex').slice(0, 12) };
}

function validateAuthorizationRef(value) {
  return typeof value === 'string' && value.trim().length > 0 && value.length <= 256
    && !/[\u0000-\u001f\u007f]/.test(value);
}

function summarize(input, action, apply, status, extra = {}) {
  return { command: 'private-capability', status, peerHash: input.peerHash, sessionBound: true,
    currentEnabled: input.enabled, requestedEnabled: action === 'enable', apply,
    version: createHash('sha256').update(input.worker.bytes).update('\0').update(input.qq.bytes).digest('hex').slice(0,24),
    runner: action === 'enable' ? RUNNER : input.runner === RUNNER ? RUNNER : 'unavailable',
    authorizationConfigured: action === 'enable' ? (extra.authorizationConfigured ?? input.authorizationConfigured) : input.authorizationConfigured,
    ...extra };
}

function writeTemp(file, bytes, mode) {
  const temp = path.join(path.dirname(file), `.${path.basename(file)}.capability-${process.pid}-${randomBytes(6).toString('hex')}.tmp`);
  const fd = fs.openSync(temp, 'wx', mode);
  try { fs.writeFileSync(fd, bytes); fs.fsyncSync(fd); }
  catch (error) { try { fs.unlinkSync(temp); } catch {} throw error; }
  finally { fs.closeSync(fd); }
  return temp;
}

function commitPair(input, workerValue, qqValue) {
  const updates = [
    { source: input.worker, value: workerValue },
    { source: input.qq, value: qqValue },
  ];
  const prepared = [];
  let replaced = [];
  try {
    for (const update of updates) {
      const stat = fs.lstatSync(update.source.file);
      if (!stat.isFile() || stat.isSymbolicLink()) fail('unsafe_config_file');
      const temp = writeTemp(update.source.file, Buffer.from(`${JSON.stringify(update.value, null, 2)}\n`, 'utf8'), stat.mode & 0o777);
      prepared.push({ ...update, temp, nextBytes: fs.readFileSync(temp) });
    }
    for (const update of prepared) {
      if (!fs.readFileSync(update.source.file).equals(update.source.bytes)) fail('config_changed_during_apply');
      fs.renameSync(update.temp, update.source.file);
      replaced.push(update);
    }
    return { status: 'configured' };
  } catch (error) {
    let rollbackFailed = false;
    for (const update of [...replaced].reverse()) {
      try {
        if (!fs.readFileSync(update.source.file).equals(update.nextBytes)) { rollbackFailed = true; continue; }
        const backup = writeTemp(update.source.file, update.source.bytes, fs.statSync(update.source.file).mode & 0o777);
        fs.renameSync(backup, update.source.file);
      } catch { rollbackFailed = true; }
    }
    for (const update of prepared) { try { fs.unlinkSync(update.temp); } catch {} }
    if (rollbackFailed) fail('partial_apply_rollback_incomplete');
    if (error instanceof PrivateCapabilityConfigError) throw error;
    fail('apply_failed');
  } finally {
    for (const update of prepared) { try { fs.unlinkSync(update.temp); } catch {} }
  }
}

export function configurePrivateCapability({ target, peerId, action, apply = false, authorizationRef, expectedVersion } = {}) {
  try {
    if (typeof peerId !== 'string' || !ID_PATTERN.test(peerId) || !Number.isSafeInteger(Number(peerId))) fail('peer_id_invalid');
    if (!['enable', 'disable'].includes(action)) fail('action_invalid');
    if (authorizationRef !== undefined && (action !== 'enable' || !validateAuthorizationRef(authorizationRef))) fail('authorization_reference_invalid');
    const input = selectedState({ target, peerId });
    if (expectedVersion !== undefined && (!apply || expectedVersion !== summarize(input, action, false, 'review').version))
      fail('config_version_conflict');
    if (expectedVersion !== undefined && input.enabled === (action === 'enable'))
      return summarize(input, action, true, 'configured');
    const selectedRef = authorizationRef ?? input.qq.value.drawing_authorization_ref;
    const authorizationConfigured = typeof selectedRef === 'string' && !!selectedRef.trim();
    const willGenerateReference = action === 'enable' && !authorizationConfigured;
    if (apply !== true) return summarize(input, action, false, 'review', { authorizationConfigured,
      authorizationReferenceWillBeGeneratedOnApply: willGenerateReference });

    const workerValue = { ...input.worker.value, drawing_enabled: action === 'enable' };
    if (action === 'enable') workerValue.drawing_runner = RUNNER;
    const qqValue = { ...input.qq.value };
    if (action === 'enable') {
      qqValue.drawing_authorization_ref = authorizationRef ?? input.qq.value.drawing_authorization_ref
        ?? generatedAuthorizationReference(input);
    }
    commitPair(input, workerValue, qqValue);
    return summarize(selectedState({ target, peerId }), action, true, 'configured', {
      ...(expectedVersion === undefined ? { currentEnabled: input.enabled } : {}),
      authorizationConfigured: action === 'enable' || input.authorizationConfigured,
      authorizationReferenceGenerated: willGenerateReference });
  } catch (error) {
    const code = error instanceof PrivateCapabilityConfigError ? error.code : 'configure_failed';
    return { command: 'private-capability', status: 'refused', reason: code, apply: apply === true };
  }
}

function generatedAuthorizationReference(input) {
  const sessionHash = createHash('sha256').update(input.sessionId, 'utf8').digest('hex').slice(0, 12);
  return `user-selected-drawing:v1:peer-${input.peerHash}:session-${sessionHash}:at-${new Date().toISOString()}`;
}
