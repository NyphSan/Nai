import { createHash } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';

const PRIVATE_FILES = ['worker-private.json', 'qq-private.json', 'model-private.json', 'config.json'];
const STOP_FILES = ['worker-private.stop', 'worker-private.user-stop', 'paused', 'private.paused'];
const ID_PATTERN = /^[1-9]\d{0,19}$/;

export class PrivateChannelConfigError extends Error {
  constructor(code) { super(code); this.name = 'PrivateChannelConfigError'; this.code = code; }
}

function fail(code) { throw new PrivateChannelConfigError(code); }

function readJson(file, code) {
  try {
    const stat = fs.lstatSync(file);
    if (!stat.isFile() || stat.isSymbolicLink()) fail('unsafe_source_file');
    const value = JSON.parse(fs.readFileSync(file, 'utf8'));
    if (!value || typeof value !== 'object' || Array.isArray(value)) fail(code);
    return value;
  } catch (error) {
    if (error instanceof PrivateChannelConfigError) throw error;
    fail(code);
  }
}

function canonicalDirectory(input, code) {
  if (typeof input !== 'string' || !input.trim()) fail(code);
  const resolved = path.resolve(input);
  let stat;
  try { stat = fs.lstatSync(resolved); } catch { fail(code); }
  if (!stat.isDirectory() || stat.isSymbolicLink()) fail(code);
  let real;
  try { real = fs.realpathSync(resolved); } catch { fail(code); }
  if (path.resolve(real).toLowerCase() !== resolved.toLowerCase()) fail(code);
  return real;
}

function inspectPath(root) {
  const routes = path.join(root, 'private-routes');
  try {
    const stat = fs.lstatSync(routes);
    if (!stat.isDirectory() || stat.isSymbolicLink()) fail('unsafe_routes_directory');
    if (path.resolve(fs.realpathSync(routes)).toLowerCase() !== path.resolve(routes).toLowerCase()) fail('unsafe_routes_directory');
  } catch (error) {
    if (error instanceof PrivateChannelConfigError) throw error;
    if (error?.code !== 'ENOENT') fail('unsafe_routes_directory');
  }
  return routes;
}

function parseInputs(profileRoot, peerId) {
  const root = canonicalDirectory(profileRoot, 'profile_root_unavailable');
  const peer = typeof peerId === 'number' && Number.isSafeInteger(peerId) ? String(peerId) : peerId;
  if (typeof peer !== 'string' || !ID_PATTERN.test(peer) || !Number.isSafeInteger(Number(peer))) fail('peer_id_invalid');
  const primary = readJson(path.join(root, 'qq-private.json'), 'primary_route_unavailable');
  const sourceWorker = readJson(path.join(root, 'worker-private.json'), 'worker_config_unavailable');
  const sourceModel = readJson(path.join(root, 'model-private.json'), 'model_config_unavailable');
  const sourceRuntime = readJson(path.join(root, 'config.json'), 'runtime_config_unavailable');
  const botId = String(primary.bot_qq ?? '');
  if (!ID_PATTERN.test(botId) || !Number.isSafeInteger(Number(botId))) fail('primary_bot_id_invalid');
  if (peer === botId) fail('self_peer');
  if (!sourceModel.model || !sourceModel.reasoning_effort || !Number.isInteger(sourceModel.timeout_seconds)
      || !sourceModel.cli_path || !sourceModel.cli_sha256 || !sourceModel.capability_evidence
      || !sourceRuntime.timezone || !Number.isInteger(sourceRuntime.quiet_start_hour)
      || !Number.isInteger(sourceRuntime.quiet_end_hour) || !Number.isInteger(sourceRuntime.daily_limit)
      || !Number.isInteger(sourceRuntime.max_context_chars)) fail('source_schema_incomplete');
  const sessionId = `qq-direct:${botId}:private:${peer}`;
  const digest = createHash('sha256').update(peer, 'utf8').digest('hex').slice(0, 12);
  const routesRoot = inspectPath(root);
  const runtimeRoot = path.join(routesRoot, `private-${digest}`);
  return { root, runtimeRoot, sessionId, peerId: peer, botId, digest, primary, sourceWorker, sourceModel, sourceRuntime };
}

function samePath(a, b) { return path.resolve(a).toLowerCase() === path.resolve(b).toLowerCase(); }

function ensureNoSymlink(file) {
  try {
    const stat = fs.lstatSync(file);
    if (stat.isSymbolicLink()) fail('unsafe_existing_route');
    return stat;
  } catch (error) {
    if (error instanceof PrivateChannelConfigError) throw error;
    if (error?.code === 'ENOENT') return null;
    fail('route_inspection_failed');
  }
}

function buildFiles(input) {
  const { sessionId, peerId, botId, sourceWorker, sourceModel, sourceRuntime } = input;
  return {
    'worker-private.json': {
      enabled: true,
      thread_id: sessionId,
      ...(typeof sourceWorker.capture_style_feedback === 'boolean' ? { capture_style_feedback: sourceWorker.capture_style_feedback } : {}),
    },
    'qq-private.json': {
      enabled: true,
      thread_id: sessionId,
      bot_qq: botId,
      master_qq: peerId,
      authorization: `configured_by_user: selected private peer ${peerId}; no inherited authorization`,
    },
    'model-private.json': {
      enabled: true,
      thread_id: sessionId,
      model: sourceModel.model,
      reasoning_effort: sourceModel.reasoning_effort,
      timeout_seconds: sourceModel.timeout_seconds,
      cli_path: sourceModel.cli_path,
      cli_sha256: sourceModel.cli_sha256,
      capability_evidence: sourceModel.capability_evidence,
    },
    'config.json': {
      thread_id: sessionId,
      timezone: sourceRuntime.timezone,
      quiet_start_hour: sourceRuntime.quiet_start_hour,
      quiet_end_hour: sourceRuntime.quiet_end_hour,
      daily_limit: sourceRuntime.daily_limit,
      enabled: true,
      max_context_chars: sourceRuntime.max_context_chars,
    },
  };
}

function assessExisting(runtimeRoot, files) {
  const stat = ensureNoSymlink(runtimeRoot);
  if (!stat) return { status: 'ready', files };
  if (!stat.isDirectory()) fail('route_path_conflict');
  try {
    if (path.resolve(fs.realpathSync(runtimeRoot)).toLowerCase() !== path.resolve(runtimeRoot).toLowerCase()) fail('unsafe_existing_route');
  } catch (error) {
    if (error instanceof PrivateChannelConfigError) throw error;
    fail('unsafe_existing_route');
  }
  const stop = STOP_FILES.filter(name => ensureNoSymlink(path.join(runtimeRoot, name)) !== null);
  const allPresent = PRIVATE_FILES.every(name => ensureNoSymlink(path.join(runtimeRoot, name))?.isFile());
  if (!allPresent) fail(stop.length ? 'route_stopped' : 'route_exists_incomplete');
  const actualFiles = Object.fromEntries(PRIVATE_FILES.map(name =>
    [name, readJson(path.join(runtimeRoot, name), 'existing_route_invalid')]));
  const actualWorker = actualFiles['worker-private.json'];
  const actualQq = actualFiles['qq-private.json'];
  const drawingEnabled = actualWorker.drawing_enabled === true;
  const drawingFieldsValid = (actualWorker.drawing_enabled === undefined || typeof actualWorker.drawing_enabled === 'boolean')
    && (actualWorker.drawing_runner === undefined || actualWorker.drawing_runner === 'codex-native-v1')
    && (actualQq.drawing_authorization_ref === undefined
      || (typeof actualQq.drawing_authorization_ref === 'string' && !!actualQq.drawing_authorization_ref.trim()))
    && (!drawingEnabled || (actualWorker.drawing_runner === 'codex-native-v1'
      && typeof actualQq.drawing_authorization_ref === 'string' && !!actualQq.drawing_authorization_ref.trim()));
  const matches = drawingFieldsValid && PRIVATE_FILES.every(name => {
    const actual = { ...actualFiles[name] };
    if (name === 'worker-private.json') {
      delete actual.drawing_enabled;
      delete actual.drawing_runner;
    } else if (name === 'qq-private.json') delete actual.drawing_authorization_ref;
    return JSON.stringify(actual) === JSON.stringify(files[name]);
  });
  if (!matches) fail(stop.length ? 'route_stopped' : 'route_config_conflict');
  return { status: 'already_configured', files, stopMarkers: stop };
}

function result(input, status, details = {}) {
  return { status, root: input.root, runtimeRoot: input.runtimeRoot, sessionId: input.sessionId,
    peerId: input.peerId, ...details };
}

export function reviewPrivateChannel({ profileRoot, peerId } = {}) {
  try {
    const input = parseInputs(profileRoot, peerId);
    if (input.peerId === String(input.primary.master_qq)) {
      return result(input, 'existing_primary', { runtimeRoot: input.root, sessionId: String(input.primary.thread_id ?? '') });
    }
    const plan = buildFiles(input);
    const existing = assessExisting(input.runtimeRoot, plan);
    return result(input, existing.status === 'already_configured' ? existing.status : 'review', {
      files: existing.status === 'ready' ? PRIVATE_FILES : undefined,
      stopMarkers: existing.stopMarkers,
    });
  } catch (error) {
    return { status: error instanceof PrivateChannelConfigError ? error.code : 'review_failed',
      root: typeof profileRoot === 'string' ? path.resolve(profileRoot) : null,
      runtimeRoot: null, sessionId: null, peerId: typeof peerId === 'string' || typeof peerId === 'number' ? String(peerId) : null };
  }
}

export function configurePrivateChannel({ profileRoot, peerId, apply = false } = {}) {
  if (apply !== true) return reviewPrivateChannel({ profileRoot, peerId });
  let input;
  try {
    input = parseInputs(profileRoot, peerId);
    if (input.peerId === String(input.primary.master_qq)) {
      return result(input, 'existing_primary', { runtimeRoot: input.root, sessionId: String(input.primary.thread_id ?? '') });
    }
    const files = buildFiles(input);
    const existing = assessExisting(input.runtimeRoot, files);
    if (existing.status === 'already_configured') return result(input, existing.status, { stopMarkers: existing.stopMarkers });
    const routesRoot = path.dirname(input.runtimeRoot);
    if (!fs.existsSync(routesRoot)) fs.mkdirSync(routesRoot);
    const routeStat = ensureNoSymlink(routesRoot);
    if (!routeStat?.isDirectory() || path.resolve(fs.realpathSync(routesRoot)).toLowerCase() !== path.resolve(routesRoot).toLowerCase()) fail('unsafe_routes_directory');
    fs.mkdirSync(input.runtimeRoot);
    for (const [name, value] of Object.entries(files)) {
      const file = path.join(input.runtimeRoot, name);
      const fd = fs.openSync(file, 'wx', 0o600);
      try { fs.writeFileSync(fd, `${JSON.stringify(value, null, 2)}\n`, 'utf8'); fs.fsyncSync(fd); }
      finally { fs.closeSync(fd); }
    }
    return result(input, 'configured', { files: PRIVATE_FILES });
  } catch (error) {
    return { status: error instanceof PrivateChannelConfigError ? error.code : 'configure_failed',
      root: input?.root ?? (typeof profileRoot === 'string' ? path.resolve(profileRoot) : null),
      runtimeRoot: input?.runtimeRoot ?? null, sessionId: input?.sessionId ?? null,
      peerId: input?.peerId ?? (typeof peerId === 'string' || typeof peerId === 'number' ? String(peerId) : null) };
  }
}
