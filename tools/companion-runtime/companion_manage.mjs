#!/usr/bin/env node
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { spawn, spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { readServiceStatus } from './companion_listener_service.mjs';
import { readGroupServiceStatus, recoverGroupService } from './companion_group_service.mjs';
import { characterExecutionLifecycle } from './companion_character_config.mjs';
import { countCapabilityInFlight, manageCapabilityPlugin } from './companion_capability_host.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO = path.resolve(HERE, '../..');
export const DEFAULTS = Object.freeze({
  root: path.join(REPO, 'outputs/2026-10-27-gpt-companion-roadmap/runtime-data'),
  sessionId: 'd3d12778-982b-54a0-87e8-42c0ee60fdd8',
  nodePath: path.win32.normalize(process.env.SNOWLUMA_NODE_PATH || String.raw`C:\apps\Luma\node.exe`),
});
const SERVICE_ENTRY = path.join(HERE, 'start_companion_listener.ps1');
const PERSONA_CORE = path.join(HERE, 'companion_persona_core.py');
const MODEL_EVIDENCE = path.join(HERE, 'MODEL-PROBE-REAL-HOME.json');
const LEARNING_PYTHON = 'C:/Users/LocalUser/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe';
const ROUTES_NAME = 'companion-routes.json';
const GROUP_FILES = ['worker-group.json', 'qq-group.json', 'model-group.json'];
const GROUP_COMMANDS = ['group-status', 'group-check', 'group-run', 'group-start', 'group-stop', 'group-pause', 'group-resume', 'group-recover'];
const GROUP_PERSONA = String.raw`C:\dev\Nai\outputs\2026-10-27-gpt-companion-roadmap\runtime-data\persona\wakaba_mutsumi.md`;

function readJsonSafe(root, name) {
  const filename = path.join(root, name);
  try {
    const st = fs.lstatSync(filename);
    if (!st.isFile() || st.isSymbolicLink()) return { state: 'unsafe_file' };
    const value = JSON.parse(fs.readFileSync(filename, 'utf8'));
    return value && typeof value === 'object' && !Array.isArray(value)
      ? { state: 'readable', value } : { state: 'invalid_shape' };
  } catch (error) {
    return { state: error?.code === 'ENOENT' ? 'missing' : 'invalid_json' };
  }
}

const isNumericId = value => typeof value === 'string' && /^[1-9]\d*$/.test(value)
  && Number.isSafeInteger(Number(value));

export function inspectConfig({ root, sessionId, nodePath = DEFAULTS.nodePath } = {},
  {personaSourcePath=PERSONA_CORE,publicProfileRoot=DEFAULTS.root,evidencePath=MODEL_EVIDENCE}={}) {
  let realRoot;
  try {
    realRoot = fs.realpathSync(root);
    if (!fs.statSync(realRoot).isDirectory()) throw new Error('not_directory');
  } catch {
    return { valid: false, checks: [{ name: 'runtime_root', state: 'unavailable' }], runtimeRoot: null,
      nodeExecutable: { state: 'not_checked' } };
  }
  const checks = [{ name: 'runtime_root', state: 'available' }];
  let executionLifecycle=null,executionState='absent';
  try{executionLifecycle=characterExecutionLifecycle(realRoot);executionState=executionLifecycle??'absent';}
  catch{executionState='invalid';}
  checks.push({name:'character_execution_lifecycle',state:executionState});
  const workerFile = readJsonSafe(realRoot, 'worker-private.json');
  const qqFile = readJsonSafe(realRoot, 'qq-private.json');
  const addFileState = (name, file) => checks.push({ name, state: file.state });
  addFileState('worker_config_file', workerFile);
  addFileState('qq_route_config_file', qqFile);
  if (workerFile.state === 'readable') {
    checks.push({ name: 'worker_session_match', state: workerFile.value.thread_id === sessionId ? 'valid' : 'mismatch' });
    checks.push({ name: 'worker_enabled', state: workerFile.value.enabled === true ? 'enabled' : 'disabled_or_invalid' });
  }
  if (qqFile.state === 'readable') {
    checks.push({ name: 'qq_session_match', state: qqFile.value.thread_id === sessionId ? 'valid' : 'mismatch' });
    checks.push({ name: 'qq_enabled', state: qqFile.value.enabled === true ? 'enabled' : 'disabled_or_invalid' });
    checks.push({ name: 'qq_route_ids', state: isNumericId(qqFile.value.bot_qq) && isNumericId(qqFile.value.master_qq) ? 'valid' : 'invalid' });
    checks.push({ name: 'authorization_reference', state: typeof qqFile.value.authorization === 'string' && !!qqFile.value.authorization ? 'present' : 'missing' });
  }
  const runtimeConfig = readJsonSafe(realRoot, 'config.json');
  checks.push({ name: 'runtime_config_file', state: runtimeConfig.state });
  if (runtimeConfig.state === 'readable') {
    checks.push({ name: 'runtime_session_match', state: runtimeConfig.value.thread_id === sessionId ? 'valid' : 'mismatch' });
  }
  const personaCore = readPersonaReference(realRoot,{personaSourcePath,publicProfileRoot});
  checks.push({ name: 'persona_core_reference', state: personaCore.referenceState });
  checks.push({ name: 'persona_original_file', state: personaCore.fileState });
  const model = inspectModelConfig(realRoot, sessionId,{evidencePath});
  checks.push(...model.checks);
  const required = ['worker_config_file', 'qq_route_config_file', 'worker_session_match', 'worker_enabled',
    'qq_session_match', 'qq_enabled', 'qq_route_ids', 'authorization_reference'];
  const valid = required.every(name => {
    const item = checks.find(check => check.name === name);
    return item && ['readable', 'valid', 'enabled', 'present'].includes(item.state);
  });
  let nodeState = 'missing';
  try {
    const st = fs.lstatSync(nodePath);
    nodeState = st.isFile() && !st.isSymbolicLink() ? 'available' : 'invalid';
  } catch {}
  const diagnosticsValid = checks.every(item => !['mismatch', 'missing', 'invalid', 'invalid_json', 'invalid_shape',
    'unsafe_file', 'unavailable', 'hash_mismatch', 'identity_mismatch', 'disabled_or_invalid'].includes(item.state))
    && nodeState === 'available';
  return { valid, diagnosticsValid, checks, runtimeRoot: realRoot, executionLifecycle, nodeExecutable: { state: nodeState } };
}

function readPersonaReference(root,{personaSourcePath=PERSONA_CORE,publicProfileRoot=DEFAULTS.root}={}) {
  let source;
  try {
    const st = fs.lstatSync(personaSourcePath);
    if (!st.isFile() || st.isSymbolicLink()) return { referenceState: 'unavailable', fileState: 'not_checked' };
    source = fs.readFileSync(personaSourcePath, 'utf8');
  } catch { return { referenceState: 'unavailable', fileState: 'not_checked' }; }
  const match = source.match(/^ROLE_CARD_PATH\s*=\s*Path\(r"([^"]+)"\)/m);
  if (!match) return { referenceState: 'invalid', fileState: 'not_checked' };
  const declared = path.win32.normalize(match[1]);
  const publicRoot=path.resolve(publicProfileRoot);
  const configuredPrivate=path.dirname(root)===path.join(publicRoot,'private-routes')
    && /^private-[a-f0-9]{12}$/.test(path.basename(root));
  const expected = path.win32.normalize(path.join(configuredPrivate?publicRoot:root, 'persona', 'wakaba_mutsumi.md'));
  if (declared.toLowerCase() !== expected.toLowerCase()) return { referenceState: 'identity_mismatch', fileState: 'not_checked' };
  try {
    const st = fs.lstatSync(expected);
    if (!st.isFile() || st.isSymbolicLink()) return { referenceState: 'valid', fileState: 'invalid' };
    return { referenceState: 'valid', fileState: 'present' };
  } catch { return { referenceState: 'valid', fileState: 'missing' }; }
}

export function inspectModelConfig(root, sessionId, { evidencePath = MODEL_EVIDENCE } = {}) {
  const checks = [];
  const modelFile = readJsonSafe(root, 'model-private.json');
  checks.push({ name: 'model_config_file', state: modelFile.state });
  if (modelFile.state !== 'readable') return { checks };
  const config = modelFile.value;
  checks.push({ name: 'model_session_match', state: config.thread_id === sessionId ? 'valid' : 'mismatch' });
  checks.push({ name: 'model_enabled', state: config.enabled === true ? 'enabled' : 'disabled_or_invalid' });
  checks.push({ name: 'model_parameters', state: config.model === 'gpt-6.1-sol' && ['low','medium','high'].includes(config.reasoning_effort)
    && Number.isSafeInteger(config.timeout_seconds) && config.timeout_seconds >= 1 && config.timeout_seconds <= 120 ? 'valid' : 'invalid' });
  let evidence;
  try {
    const configuredEvidence = path.win32.normalize(config.capability_evidence);
    if (configuredEvidence.toLowerCase() !== path.win32.normalize(evidencePath).toLowerCase()) throw new Error('evidence_identity');
    const st = fs.lstatSync(evidencePath);
    if (!st.isFile() || st.isSymbolicLink()) throw new Error('evidence_file');
    evidence = JSON.parse(fs.readFileSync(evidencePath, 'utf8'));
    const valid = evidence?.schema === 'codex-local-model-probe-v1' && evidence?.backend === 'mock/no model'
      && evidence?.actual_model_invoked === false && evidence?.probe_result === 'observed'
      && evidence?.profile === 'real-home' && evidence?.cli && typeof evidence.cli.path === 'string'
      && typeof evidence.cli.sha256 === 'string' && /^[A-Fa-f0-9]{64}$/.test(evidence.cli.sha256)
      && evidence.cli.version_query_exit_code === 0 && evidence.model_name === config.model;
    checks.push({ name: 'model_capability_evidence', state: valid ? 'valid' : 'invalid' });
  } catch (error) {
    checks.push({ name: 'model_capability_evidence', state: error?.message === 'evidence_identity' ? 'identity_mismatch' : 'unavailable' });
  }
  if (!evidence) {
    checks.push({ name: 'model_cli_identity', state: 'not_checked' });
    checks.push({ name: 'model_cli_hash', state: 'not_checked' });
    return { checks };
  }
  try {
    const cliPath = fs.realpathSync(config.cli_path);
    const evidencePath = fs.realpathSync(evidence.cli.path);
    if (cliPath !== evidencePath) throw new Error('identity');
    const st = fs.lstatSync(cliPath);
    if (!st.isFile() || st.isSymbolicLink()) throw new Error('identity');
    checks.push({ name: 'model_cli_identity', state: 'valid' });
    const actualHash = createHash('sha256').update(fs.readFileSync(cliPath)).digest('hex').toUpperCase();
    const configuredHash = String(config.cli_sha256 || '').toUpperCase();
    const evidenceHash = String(evidence.cli.sha256 || '').toUpperCase();
    checks.push({ name: 'model_cli_hash', state: actualHash === configuredHash && actualHash === evidenceHash ? 'valid' : 'hash_mismatch' });
  } catch {
    checks.push({ name: 'model_cli_identity', state: 'identity_mismatch' });
    checks.push({ name: 'model_cli_hash', state: 'not_checked' });
  }
  return { checks };
}

function stateFiles(root) {
  const check = name => {
    try { return fs.existsSync(path.join(root, name)); } catch { return false; }
  };
  return { temporaryStop: check('worker-private.stop'), userStop: check('worker-private.user-stop') };
}

export function parseArgs(argv) {
  const args = [...argv];
  const command = args.shift();
  if (command === 'private-attachments' || command === 'private-attachment-stop') {
    const flags = command === 'private-attachments' ? new Set(['--root', '--name'])
      : new Set(['--root', '--source-message-id', '--artifact-id', '--request-id']);
    const values = new Map();
    while (args.length) {
      const key = args.shift(), value = args.shift();
      if (!flags.has(key) || !value || values.has(key)) throw Error('arguments_invalid');
      values.set(key, value);
    }
    const options = { root: values.get('--root') ?? DEFAULTS.root, name: values.get('--name'),
      sourceMessageId: Number(values.get('--source-message-id')), artifactId: values.get('--artifact-id'),
      requestId: values.get('--request-id') };
    if (command === 'private-attachment-stop' && (!Number.isSafeInteger(options.sourceMessageId)
        || !/^-?\d+$/.test(values.get('--source-message-id') ?? '') || options.sourceMessageId === 0
        || !/^[a-f0-9]{40}$/.test(options.artifactId ?? '')
        || !/^[A-Za-z0-9_-]{16,80}$/.test(options.requestId ?? ''))) throw Error('arguments_invalid');
    return {command,options};
  }
  if(command==='learning-status'){
    const options={root:null,sessionId:null,route:null,routesRoot:DEFAULTS.root};
    while(args.length){const key=args.shift();if(key==='--root')options.root=args.shift();
      else if(key==='--session-id')options.sessionId=args.shift();else if(key==='--route')options.route=args.shift();
      else throw Error('arguments_invalid');}
    if(options.route&&(options.root||options.sessionId)||!options.route&&(!options.root||!options.sessionId))throw Error('arguments_invalid');
    return {command,options};
  }
  if(command==='capability-plugin'){
    const action=args.shift(), id=args.shift();
    let root=DEFAULTS.root;
    if(args.length===2&&args[0]==='--root')root=args[1];
    else if(args.length)throw Error('arguments_invalid');
    if(!['status','enable','disable','detach'].includes(action)||!['nai-drawing','nai-vision','nai-qzone'].includes(id)||!root)throw Error('arguments_invalid');
    return {command,options:{root:path.resolve(root),action,id}};
  }
  if(['private-configure','private-capability','privates'].includes(command)){
    const options={root:DEFAULTS.root,peerId:null,apply:false,action:null,authorizationRef:undefined,expectedVersion:undefined};
    while(args.length){const key=args.shift();if(key==='--root')options.root=args.shift();
      else if(key==='--peer'&&command!=='privates')options.peerId=args.shift();
      else if(key==='--apply'&&command!=='privates')options.apply=true;
      else if(key==='--enable'&&command==='private-capability'&&options.action===null)options.action='enable';
      else if(key==='--disable'&&command==='private-capability'&&options.action===null)options.action='disable';
      else if(key==='--expected-version'&&command==='private-capability'&&options.expectedVersion===undefined){
        options.expectedVersion=args.shift();if(!/^[a-f0-9]{24}$/.test(options.expectedVersion??''))throw Error('arguments_invalid');}
      else if(key==='--authorization-ref'&&command==='private-capability'&&options.authorizationRef===undefined){
        options.authorizationRef=args.shift();if(typeof options.authorizationRef!=='string'||!options.authorizationRef)throw Error('arguments_invalid');}
      else throw Error('arguments_invalid');}
    if(!options.root||(command!=='privates'&&!isNumericId(options.peerId))
        ||(command==='private-capability'&&!options.action)
        ||(command==='private-capability'&&options.action==='disable'&&options.authorizationRef!==undefined))throw Error('arguments_invalid');
    return {command,options};
  }
  if (command === 'groups' || GROUP_COMMANDS.includes(command)) {
    const supplied = { root: null, sessionId: null, route: null, routesRoot: DEFAULTS.root,
      maxSeconds: 3600, maxMessages: 20 };
    while (args.length) {
      const key = args.shift();
      if (key === '--root') supplied.root = args.shift();
      else if (key === '--session-id') supplied.sessionId = args.shift();
      else if (key === '--route') supplied.route = args.shift();
      else if (key === '--routes-root' && command === 'groups') supplied.routesRoot = args.shift();
      else if (key === '--max-seconds' && ['group-run', 'group-start'].includes(command)) supplied.maxSeconds = Number(args.shift());
      else if (key === '--max-messages' && ['group-run', 'group-start'].includes(command)) supplied.maxMessages = Number(args.shift());
      else throw new Error('arguments_invalid');
    }
    if (command === 'groups') return { command, options: supplied };
    const hasDirectScope = supplied.root !== null || supplied.sessionId !== null;
    const direct = !!supplied.root && !!supplied.sessionId;
    if (supplied.route && hasDirectScope) throw new Error('arguments_invalid');
    if (!supplied.route && !direct) throw new Error('arguments_invalid');
    if (['group-run', 'group-start'].includes(command) && (!Number.isSafeInteger(supplied.maxSeconds) || supplied.maxSeconds < 1 || supplied.maxSeconds > 86400
        || !Number.isSafeInteger(supplied.maxMessages) || supplied.maxMessages < 1 || supplied.maxMessages > 100)) {
      throw new Error('arguments_invalid');
    }
    return { command, options: supplied };
  }
  const options = { root: DEFAULTS.root, sessionId: DEFAULTS.sessionId, nodePath: DEFAULTS.nodePath };
  while (args.length) {
    const key = args.shift();
    if (key === '--root') options.root = args.shift();
    else if (key === '--session-id') options.sessionId = args.shift();
    else if (key === '--node-path') options.nodePath = args.shift();
    else throw new Error('arguments_invalid');
  }
  if (!['status', 'doctor', 'config', 'start', 'stop'].includes(command)
      || !options.root || !options.sessionId || (command === 'start' && !options.nodePath)) throw new Error('arguments_invalid');
  return { command, options };
}

function loadRoutes(routesRoot) {
  const read = readJsonSafe(routesRoot, ROUTES_NAME);
  if (read.state !== 'readable') return { state: read.state, routes: [] };
  const manifest = read.value;
  if (manifest.schema !== 'companion-routes-v1' || !Array.isArray(manifest.groups)) return { state: 'invalid_shape', routes: [] };
  const seen = new Set();
  const routes = [];
  for (const entry of manifest.groups) {
    if (!entry || typeof entry !== 'object' || typeof entry.key !== 'string' || !/^[A-Za-z0-9._-]{1,64}$/.test(entry.key)
        || seen.has(entry.key) || typeof entry.runtime_root !== 'string' || !path.isAbsolute(entry.runtime_root)
        || typeof entry.session_id !== 'string' || !entry.session_id
        || typeof entry.enabled !== 'boolean' || typeof entry.paused !== 'boolean') return { state: 'invalid_shape', routes: [] };
    seen.add(entry.key);
    routes.push({ key: entry.key, root: path.resolve(entry.runtime_root), sessionId: entry.session_id,
      enabled: entry.enabled === true, paused: entry.paused === true });
  }
  return { state: 'configured', routes };
}

export function configuredPrivateChannels(profileRoot){
  const root=fs.realpathSync(profileRoot),base=path.join(root,'private-routes');
  if(root!==path.resolve(profileRoot))throw Error('private_profile_unverified');
  const primary=readJsonSafe(root,'qq-private.json');
  const primaryWorker=readJsonSafe(root,'worker-private.json');
  const peers=new Set(),privates=[];
  if(primary.state==='readable'&&primaryWorker.state==='readable'){
    const q=primary.value,w=primaryWorker.value;
    if(!isNumericId(q.master_qq)||!isNumericId(q.bot_qq)||typeof q.thread_id!=='string'||!q.thread_id||w.thread_id!==q.thread_id
      ||typeof q.enabled!=='boolean'||typeof w.enabled!=='boolean')throw Error('private_profile_unverified');
    const state=stateFiles(root);peers.add(q.master_qq);
    privates.push({key:`private-${createHash('sha256').update(q.master_qq).digest('hex').slice(0,12)}`,root,
      sessionId:q.thread_id,peerId:q.master_qq,enabled:q.enabled&&w.enabled,paused:state.temporaryStop||state.userStop});
  }
  if(!fs.existsSync(base))return {status:'configured',privates};
  if(fs.lstatSync(base).isSymbolicLink()||fs.realpathSync(base)!==base)throw Error('private_profile_unverified');
  for(const entry of fs.readdirSync(base,{withFileTypes:true})){
    if(!/^private-[a-f0-9]{12}$/.test(entry.name))continue;
    const selected=path.join(base,entry.name);
    if(!entry.isDirectory()||entry.isSymbolicLink()||fs.realpathSync(selected)!==selected)throw Error('private_profile_unverified');
    const q=readJsonSafe(selected,'qq-private.json'),w=readJsonSafe(selected,'worker-private.json');
    if(q.state!=='readable'||w.state!=='readable'||!isNumericId(q.value.master_qq)||!isNumericId(q.value.bot_qq)
      ||q.value.thread_id!==`qq-direct:${q.value.bot_qq}:private:${q.value.master_qq}`||w.value.thread_id!==q.value.thread_id
      ||typeof q.value.enabled!=='boolean'||typeof w.value.enabled!=='boolean'
      ||entry.name!==`private-${createHash('sha256').update(q.value.master_qq).digest('hex').slice(0,12)}`||peers.has(q.value.master_qq))throw Error('private_profile_unverified');
    peers.add(q.value.master_qq);
    const state=stateFiles(selected);
    privates.push({key:entry.name,root:selected,sessionId:q.value.thread_id,peerId:q.value.master_qq,
      enabled:q.value.enabled&&w.value.enabled,paused:state.temporaryStop||state.userStop});
  }
  return {status:'configured',privates};
}

export async function learningStatus(options){
  let root,sessionId,kind,conversationId,botId;
  if(options.route){
    const resolved=resolveGroupTarget(options,options.routesRoot||DEFAULTS.root,true);
    if(resolved.error)return {command:'learning-status',status:'refused',reason:resolved.error};
    ({root,sessionId}=resolved.target);
    const config=inspectGroupConfig(root,sessionId);
    if(!config.valid)return {command:'learning-status',status:'scope_unverified'};
    kind='group';
  }else{
    root=path.resolve(options.root);sessionId=options.sessionId;
    const group=inspectGroupConfig(root,sessionId);
    if(group.valid){kind='group';}
    else{
      const qq=readJsonSafe(root,'qq-private.json'),worker=readJsonSafe(root,'worker-private.json');
      if(qq.state!=='readable'||worker.state!=='readable'||qq.value.thread_id!==sessionId||worker.value.thread_id!==sessionId
          ||!isNumericId(qq.value.master_qq)||!isNumericId(qq.value.bot_qq))return {command:'learning-status',status:'scope_unverified'};
      kind='private';conversationId=qq.value.master_qq;botId=qq.value.bot_qq;
    }
  }
  if(kind==='group'){
    // The public inspection is a redacted diagnostic, not a binding object.
    const qq=readJsonSafe(root,'qq-group.json'),worker=readJsonSafe(root,'worker-group.json');
    if(qq.state!=='readable'||worker.state!=='readable'||qq.value.session_id!==sessionId
        ||worker.value.session_id!==sessionId||qq.value.group_id!==worker.value.group_id
        ||!isNumericId(qq.value.group_id)||!isNumericId(qq.value.bot_qq)
        ||qq.value.account_id!==qq.value.bot_qq)return {command:'learning-status',status:'scope_unverified'};
    conversationId=qq.value.group_id;botId=qq.value.bot_qq;
  }
  const {createLearningAdapter}=await import('./companion_learning.mjs');
  const status=await createLearningAdapter({root,sessionId,kind,conversationId,botId,pythonExecutable:LEARNING_PYTHON}).status();
  if(!['ok','empty','refused'].includes(status?.status))return {command:'learning-status',status:'refused',reason:'status_unavailable'};
  return {command:'learning-status',scope:{kind,session_id:sessionId},...status};
}

function isPrivateRoot(root) {
  let selected = path.resolve(root);
  let privateProfile = path.resolve(DEFAULTS.root);
  try { selected = fs.realpathSync(selected); } catch {}
  try { privateProfile = fs.realpathSync(privateProfile); } catch {}
  return path.win32.normalize(selected).toLowerCase() === path.win32.normalize(privateProfile).toLowerCase();
}

export function inspectGroupConfig(root, sessionId) {
  const checks = [];
  let executionLifecycle=null,executionState='absent';
  try{executionLifecycle=characterExecutionLifecycle(root);executionState=executionLifecycle??'absent';}
  catch{executionState='invalid';}
  checks.push({name:'character_execution_lifecycle',state:executionState});
  const files = Object.fromEntries(GROUP_FILES.map(name => [name, readJsonSafe(root, name)]));
  for (const name of GROUP_FILES) checks.push({ name: name.replace('.json', '_file'), state: files[name].state });
  const worker = files['worker-group.json'].value;
  const qq = files['qq-group.json'].value;
  const model = files['model-group.json'].value;
  const idValid = value => typeof value === 'string' && /^[1-9]\d*$/.test(value) && Number.isSafeInteger(Number(value));
  let groupId = null;
  if (worker) {
    groupId = worker.group_id;
    checks.push({ name: 'worker_session_match', state: worker.session_id === sessionId ? 'valid' : 'mismatch' });
    checks.push({ name: 'worker_group_id', state: idValid(worker.group_id) ? 'valid' : 'invalid' });
    checks.push({ name: 'worker_enabled', state: worker.enabled === true && worker.paused === false ? 'enabled' : 'disabled_or_paused' });
    checks.push({ name: 'worker_schema', state: ((worker.mode === undefined || ['quiet', 'natural', 'active'].includes(worker.mode))
      && (worker.names === undefined || (Array.isArray(worker.names) && worker.names.every(item => typeof item === 'string')))
      && (worker.current_topic_id === undefined || (typeof worker.current_topic_id === 'string' && !!worker.current_topic_id))
      && (worker.cooldown_ms === undefined || (Number.isSafeInteger(worker.cooldown_ms) && worker.cooldown_ms >= 0 && worker.cooldown_ms <= 86400000))) ? 'valid' : 'invalid' });
  }
  if (qq) {
    checks.push({ name: 'qq_session_match', state: qq.session_id === sessionId ? 'valid' : 'mismatch' });
    checks.push({ name: 'qq_group_id_match', state: qq.group_id === groupId && idValid(qq.group_id) ? 'valid' : 'mismatch' });
    checks.push({ name: 'qq_account_binding', state: idValid(qq.bot_qq) && qq.account_id === qq.bot_qq ? 'valid' : 'invalid' });
    checks.push({ name: 'qq_enabled', state: qq.enabled === true && qq.paused === false ? 'enabled' : 'disabled_or_paused' });
    checks.push({ name: 'qq_schema', state: (qq.send_enabled === undefined || typeof qq.send_enabled === 'boolean')
      && (qq.authorization_ref === undefined || typeof qq.authorization_ref === 'string') ? 'valid' : 'invalid' });
    checks.push({ name: 'qq_send_authorization', state: qq.send_enabled !== true || (typeof qq.authorization_ref === 'string' && !!qq.authorization_ref) ? 'valid' : 'missing' });
  }
  if (model) {
    checks.push({ name: 'model_session_match', state: model.session_id === sessionId ? 'valid' : 'mismatch' });
    checks.push({ name: 'model_group_id_match', state: model.group_id === groupId && idValid(model.group_id) ? 'valid' : 'mismatch' });
    checks.push({ name: 'model_bot_binding', state: !!qq && model.bot_id === qq.bot_qq ? 'valid' : 'mismatch' });
    checks.push({ name: 'model_enabled', state: model.enabled === true && model.paused === false ? 'enabled' : 'disabled_or_paused' });
    checks.push({ name: 'model_schema', state: typeof model.persona_path === 'string' ? 'valid' : 'invalid' });
    checks.push({ name: 'model_persona_reference', state: typeof model.persona_path === 'string'
      && path.win32.normalize(model.persona_path).toLowerCase() === path.win32.normalize(GROUP_PERSONA).toLowerCase() ? 'valid' : 'invalid' });
  }
  const expected = ['worker_session_match', 'worker_group_id', 'worker_enabled', 'worker_schema', 'qq_session_match',
    'qq_group_id_match', 'qq_account_binding', 'qq_enabled', 'qq_schema', 'qq_send_authorization', 'model_session_match',
    'model_group_id_match', 'model_bot_binding', 'model_enabled', 'model_schema', 'model_persona_reference'];
  const valid = !isPrivateRoot(root) && expected.every(name => {
    const item = checks.find(check => check.name === name);
    return item && ['valid', 'enabled'].includes(item.state);
  });
  const scopeValid = !isPrivateRoot(root) && ['worker_session_match', 'worker_group_id', 'qq_session_match',
    'qq_group_id_match', 'qq_account_binding', 'model_session_match', 'model_group_id_match', 'model_bot_binding']
    .every(name => ['valid'].includes(checks.find(check => check.name === name)?.state));
  const drawingEnabled = worker?.drawing_enabled === true;
  const imageTimeout = model?.image_timeout_seconds ?? 300;
  const drawingConfigured = valid && drawingEnabled && worker?.drawing_runner === 'codex-native-v1'
    && qq?.send_enabled === true && typeof qq.authorization_ref === 'string' && !!qq.authorization_ref.trim()
    && typeof qq.drawing_authorization_ref === 'string' && !!qq.drawing_authorization_ref.trim()
    && Number.isInteger(imageTimeout) && imageTimeout >= 1 && imageTimeout <= 600;
  const drawing = { enabled: drawingEnabled,
    state: !drawingEnabled ? 'disabled' : drawingConfigured ? 'configured' : 'attention_required',
    runner: worker?.drawing_runner === 'codex-native-v1' ? 'codex-native-v1' : 'unavailable' };
  return { valid, scopeValid, checks, drawing, executionLifecycle, groupIdHash: idValid(groupId)
    ? createHash('sha256').update(groupId).digest('hex').slice(0, 12) : null };
}

function resolveGroupTarget(options, routesRoot = DEFAULTS.root, allowInactive = false) {
  if (options.route) {
    const manifest = loadRoutes(routesRoot);
    if (manifest.state !== 'configured') return { error: 'routes_not_configured', manifestState: manifest.state };
    const route = manifest.routes.find(item => item.key === options.route);
    if (!route) return { error: 'route_not_found' };
    if ((!route.enabled || route.paused) && !allowInactive) return { error: 'route_disabled_or_paused' };
    return { target: route, routeKey: route.key };
  }
  if (!options.root || !options.sessionId) return { error: 'explicit_group_scope_required' };
  return { target: { root: path.resolve(options.root), sessionId: options.sessionId, enabled: true, paused: false }, routeKey: null };
}

export function listGroups(routesRoot = DEFAULTS.root) {
  const manifest = loadRoutes(routesRoot);
  if (manifest.state !== 'configured') return { command: 'groups', status: manifest.state === 'missing' ? 'not_configured' : 'invalid_manifest', groups: [] };
  const groups = manifest.routes.map(route => {
    const config = inspectGroupConfig(route.root, route.sessionId);
    let state = !route.enabled ? 'disabled' : route.paused ? 'paused' : config.valid ? 'configured' : 'attention_required';
    return { key: route.key, state, enabled: route.enabled, paused: route.paused,
      groupIdHash: config.groupIdHash, checks: config.checks, drawing: config.drawing };
  });
  return { command: 'groups', status: 'configured', groups };
}

function sanitizeGroupService(action, raw) {
  let data;
  try { data = JSON.parse(String(raw).trim()); } catch { return { action, status: 'worker_output_invalid' }; }
  const result = { action, status: typeof data.status === 'string' ? data.status : 'worker_output_invalid' };
  for (const field of ['configured', 'receive_enabled', 'send_enabled', 'model_config_required',
    'process_alive', 'process_verified', 'lease_valid', 'ready_observed', 'paused', 'stopped', 'authenticated', 'lock_present']) {
    if (typeof data[field] === 'boolean') result[field] = data[field];
  }
  for (const field of ['revision', 'control_revision', 'received', 'accepted', 'send_accepted', 'unknown', 'duplicates', 'conflicts',
    'pending', 'attempting', 'refused', 'silent', 'intake_failures', 'processing_failures']) {
    if (Number.isSafeInteger(data[field]) && data[field] >= 0) result[field] = data[field];
  }
  if (['authenticated', 'not_observed', 'not_checked', 'unavailable'].includes(data.connection)) result.connection = data.connection;
  if (['alive', 'dead', 'unknown'].includes(data.pid_state)) result.pid_state = data.pid_state;
  if (['verified', 'mismatch', 'unknown', 'not_checked'].includes(data.identity_state)) result.identity_state = data.identity_state;
  if (typeof data.last_safe_reason === 'string' && /^[a-z_]{1,80}$/.test(data.last_safe_reason)) result.last_safe_reason = data.last_safe_reason;
  if (data.process_verified === true && data.lease_valid === true && data.reading && typeof data.reading === 'object') {
    const sourceKey = value => typeof value === 'string' && /^[pn][0-9a-z]{1,20}$/.test(value);
    const scene = data.reading.latest_observed_scene;
    result.reading = {
      latest_received_source: sourceKey(data.reading.latest_received_source) ? data.reading.latest_received_source : null,
      latest_observed_scene: scene && sourceKey(scene.anchor) && Number.isSafeInteger(scene.source_count)
        && scene.source_count > 0 && scene.source_count <= 7 && typeof scene.observed_at === 'string'
        && Number.isFinite(Date.parse(scene.observed_at))
        ? { anchor: scene.anchor, source_count: scene.source_count, observed_at: scene.observed_at } : null,
    };
  }
  return result;
}

function invokeGroupShort(action, target) {
  const args = [path.join(HERE, 'companion_group_worker.mjs'), action, '--root', target.root, '--session-id', target.sessionId];
  const child = spawnSync(process.execPath, args, { cwd: HERE, encoding: 'utf8', windowsHide: true, timeout: 15000, maxBuffer: 256 * 1024 });
  if (child.error) return { action, status: 'worker_invoke_failed' };
  const result = sanitizeGroupService(action, child.stdout);
  if (child.status === 2) return { ...result, status: result.status === 'worker_output_invalid' ? 'arguments_or_runtime_error' : result.status,
    exitCode: child.status };
  return { ...result, exitCode: Number.isInteger(child.status) ? child.status : null };
}

export function invokeGroupRun(target, { maxSeconds = 3600, maxMessages = 20 } = {}, { spawnProcess = spawn } = {}) {
  return new Promise(resolve => {
    const args = [path.join(HERE, 'companion_group_worker.mjs'), 'run', '--root', target.root,
      '--session-id', target.sessionId, '--max-seconds', String(maxSeconds), '--max-messages', String(maxMessages)];
    const child = spawnProcess(process.execPath, args, { cwd: HERE, windowsHide: true, shell: false,
      stdio: ['ignore', 'pipe', 'ignore'] });
    let output = '';
    let overflow = false;
    child.stdout.setEncoding('utf8');
    child.stdout.on('data', chunk => {
      if (output.length < 128 * 1024) output += chunk.slice(0, 128 * 1024 - output.length);
      else overflow = true;
    });
    child.on('error', () => resolve({ action: 'run', status: 'worker_invoke_failed' }));
    child.on('close', (code, signal) => {
      if (overflow) return resolve({ action: 'run', status: 'worker_output_overflow', exitCode: code ?? null });
      const result = sanitizeGroupService('run', output);
      resolve({ ...result, exitCode: Number.isInteger(code) ? code : null, signal: signal || null });
    });
  });
}

export async function manageGroup(command, options, { routesRoot = DEFAULTS.root, workerShort = invokeGroupShort,
  workerRun = invokeGroupRun, workerStart = startGroupBackground,
  supervisorStatus = readGroupServiceStatus, supervisorRecover = recoverGroupService } = {}) {
  if (command === 'groups') return listGroups(options.routesRoot || routesRoot);
  const safeWhileInactive = ['group-status', 'group-stop', 'group-pause'].includes(command);
  const resolved = resolveGroupTarget(options, routesRoot, safeWhileInactive);
  if (resolved.error) return { command, status: 'refused', reason: resolved.error };
  const { target, routeKey } = resolved;
  const config = inspectGroupConfig(target.root, target.sessionId);
  if (routeKey && !target.enabled && !safeWhileInactive) return { command, status: 'refused', reason: 'route_disabled_or_paused' };
  if (command === 'group-status') {
    const worker = config.scopeValid ? workerShort('status', target) : { status: 'scope_unverified' };
    const supervisor = config.scopeValid ? supervisorStatus(target.root, target.sessionId) : { status: 'scope_unverified' };
    return { command, route: routeKey, config, worker, supervisor };
  }
  if (command === 'group-recover') {
    if (!config.scopeValid) return { command, status: 'refused', reason: 'group_scope_unverified', config };
    const supervisor = supervisorStatus(target.root, target.sessionId);
    if (!['absent', 'stale_owner'].includes(supervisor.controller?.state)) {
      return { command, status: 'refused', reason: 'controller_not_proven_absent_or_dead', supervisor };
    }
    const worker = workerShort('recover', target);
    if (!['clear', 'recovered'].includes(worker.status)) return { command, status: 'refused', worker };
    return { command, worker, supervisor: supervisorRecover(target.root, target.sessionId) };
  }
  if (['group-stop', 'group-pause', 'group-resume', 'group-recover'].includes(command)) {
    if (!config.scopeValid) return { command, status: 'refused', reason: 'group_scope_unverified', config };
    return { command, route: routeKey, config, worker: workerShort(command.slice(6), target) };
  }
  if (!config.valid) return { command, status: 'refused', reason: 'group_not_configured_or_scope_invalid', config };
  if (command === 'group-start') {
    const supervisor = supervisorStatus(target.root, target.sessionId);
    if (supervisor.controller?.state === 'running') return { command, route: routeKey, status: 'already_supervised', supervisor };
    if (supervisor.controller?.state !== 'absent') return { command, route: routeKey, status: 'refused',
      reason: 'existing_or_unverified_controller_state', supervisor };
    const current = workerShort('status', target);
    if (current.status === 'running' && current.process_alive === true) return { command, route: routeKey, status: 'already_running', worker: current };
    if (current.status !== 'configured' || current.lock_present !== false || current.paused || current.stopped) {
      return { command, route: routeKey, status: 'refused', reason: 'existing_or_unverified_worker_state', worker: current };
    }
    return { command, route: routeKey, ...await workerStart(target, options) };
  }
  if (command === 'group-check') return { command, route: routeKey, config, worker: workerShort('check', target) };
  if (command === 'group-run') {
    const supervisor = supervisorStatus(target.root, target.sessionId);
    const current = workerShort('status', target);
    if (supervisor.controller?.state !== 'absent' || current.status !== 'configured'
        || current.lock_present !== false || current.paused || current.stopped) {
      return { command, status: 'refused', reason: 'existing_or_unverified_runtime', supervisor, worker: current };
    }
    return { command, route: routeKey, config, worker: await workerRun(target, options) };
  }
  return { command, status: 'arguments_invalid' };
}

export function startGroupBackground(target, { maxSeconds = 3600, maxMessages = 20 } = {}, { spawnProcess = spawn } = {}) {
  return new Promise(resolve => {
    const powershell = path.join(process.env.SystemRoot || 'C:\\Windows', 'System32/WindowsPowerShell/v1.0/powershell.exe');
    const args = ['-NoProfile', '-NonInteractive', '-File', path.join(HERE, 'start_companion_group.ps1'),
      '-RuntimeRoot', target.root, '-SessionId', target.sessionId, '-NodePath', process.execPath,
      '-MaxSeconds', String(maxSeconds), '-MaxMessages', String(maxMessages)];
    let child;
    let output = '', diagnostic = '', settled = false, timer;
    const finish = value => {
      if (settled) return;
      settled = true; clearTimeout(timer);
      child?.unref?.(); child?.stdout?.destroy?.(); child?.stderr?.destroy?.();
      resolve(value);
    };
    try {
      child = spawnProcess(powershell, args, { cwd: HERE, windowsHide: true, shell: false,
        stdio: ['ignore', 'pipe', 'pipe'] });
      timer = setTimeout(() => finish({ status: 'unknown', reason: 'background_launch_receipt_unknown' }), 15000);
      child.stdout.setEncoding('utf8');
      child.stdout.on('data', chunk => {
        output += chunk;
        if (output.length > 65536) finish({ status: 'unknown', reason: 'background_launch_receipt_invalid' });
      });
      child.stderr?.setEncoding?.('utf8');
      child.stderr?.on?.('data', chunk => { if (diagnostic.length < 8192) diagnostic += chunk.slice(0, 8192 - diagnostic.length); });
      child.once('error', () => finish({ status: 'worker_start_failed' }));
      child.once('close', code => {
        let receipt;
        try { receipt = JSON.parse(output.trim()); } catch {}
        if (code !== 0 || receipt?.status !== 'started' || !Number.isSafeInteger(receipt.pid) || receipt.pid < 1) {
          const category = /PSSecurityException|UnauthorizedAccess/.test(diagnostic) ? 'policy_or_access'
            : /ParserError|ParseException/.test(diagnostic) ? 'parse_error'
              : /ParameterBinding|ValidateRange|InvalidArgument/.test(diagnostic) ? 'arguments_invalid'
                : diagnostic ? 'helper_error' : 'no_error_output';
          finish({ status: 'unknown', reason: 'background_launch_receipt_invalid',
            helper_exit_code: Number.isInteger(code) ? code : null, stdout_bytes: Buffer.byteLength(output),
            diagnostic_category: category }); return;
        }
        finish({ status: 'started', pid: receipt.pid, readiness: 'not_yet_verified',
          bounded_seconds: maxSeconds, bounded_messages: maxMessages });
      });
    } catch { finish({ status: 'worker_start_failed' }); }
  });
}

function serviceStatus(options) {
  try { return readServiceStatus({ root: options.root, sessionId: options.sessionId }); }
  catch { return { status: 'status_unavailable' }; }
}

export function manage(command, options, { statusReader = serviceStatus, serviceInvoke = invokeService } = {}) {
  const config = inspectConfig(options);
  if (command === 'config') return { command, config };
  const state = stateFiles(options.root);
  const receiver = statusReader(options);
  if (command === 'status') return { command, config, state, receiver };
  if (command === 'doctor') {
    const lockPresent = !!receiver.controller_lock;
    const problems = [];
    if (!config.valid) problems.push('configuration_invalid');
    if (!config.diagnosticsValid) problems.push('runtime_model_or_persona_diagnostic_failed');
    if (receiver.status !== 'status') problems.push(`receiver_status_${receiver.status}`);
    if (receiver.receiver_ready !== true) problems.push('receiver_not_proven_ready');
    if (lockPresent && receiver.controller_alive !== 'alive') problems.push('controller_lock_requires_review');
    if (state.temporaryStop || state.userStop) problems.push('stop_marker_preserved');
    return { command, config, state, receiver, assessment: problems.length ? 'attention_required' : 'ready_evidence_present', problems };
  }
  if (command === 'start') {
    if (!config.valid) return { command, status: 'refused', reason: 'configuration_invalid', config };
    if (state.temporaryStop || state.userStop) return { command, status: 'refused', reason: 'stop_marker_preserved', state };
    if (receiver.receiver_ready === true) return { command, status: 'already_ready', receiver };
    const deadOriginalController = receiver.controller_alive === 'dead' && receiver.worker_alive === 'dead'
      && receiver.config_current === true && receiver.controller_lock?.role === 'companion_listener_controller'
      && receiver.controller_lock?.thread_id === options.sessionId;
    if ((receiver.controller_lock && !deadOriginalController) || receiver.controller_alive === 'alive') {
      return { command, status: 'refused', reason: 'existing_or_unverified_controller_evidence', receiver };
    }
    if (config.nodeExecutable.state !== 'available') return { command, status: 'refused', reason: 'node_executable_unavailable' };
    // The original service rechecks exact script/token/PID ownership and
    // archives a dead lease itself. Never remove or weaken a lock here.
    return serviceInvoke('start', options);
  }
  if (command === 'stop') {
    if (!config.valid) return { command, status: 'refused', reason: 'configuration_invalid', config };
    return serviceInvoke('stop', options);
  }
  return { command, status: 'refused', reason: 'arguments_invalid' };
}

export function serviceAction(action) {
  if (action === 'start') return 'run';
  if (action === 'stop') return 'stop';
  throw new Error('unsupported_management_action');
}

export function buildServiceArgs(action, options) {
  const serviceActionValue = serviceAction(action);
  const args = ['-NoProfile', '-NonInteractive', '-File', SERVICE_ENTRY,
    '-RuntimeRoot', options.root, '-SessionId', options.sessionId, '-NodePath', options.nodePath,
    '-Action', serviceActionValue];
  if (action === 'start') args.push('-Background');
  return args;
}

function invokeService(action, options) {
  if (process.platform !== 'win32') return { command: action, status: 'unsupported_platform' };
  const powershell = process.env.SystemRoot ? path.join(process.env.SystemRoot, 'System32/WindowsPowerShell/v1.0/powershell.exe') : 'powershell.exe';
  const args = buildServiceArgs(action, options);
  const result = spawnSync(powershell, args, { encoding: 'utf8', windowsHide: true, timeout: 15000 });
  if (result.error || result.status !== 0) return { command: action, status: 'service_entry_failed' };
  try {
    const output = JSON.parse((result.stdout || '').trim());
    return { command: action, ...output };
  } catch { return { command: action, status: 'service_entry_output_invalid' }; }
}

async function managePrimaryAttachment(command, options) {
  const root = path.resolve(options.root);
  const primary = configuredPrivateChannels(root).privates.find(entry => entry.root === root);
  const q = readJsonSafe(root, 'qq-private.json');
  if (!primary || q.state !== 'readable' || q.value.thread_id !== primary.sessionId || q.value.master_qq !== primary.peerId)
    return { command, status: 'refused', code: 'OWNER_SCOPE_UNAVAILABLE' };
  const scope = { sessionId: primary.sessionId, kind: 'private', conversationId: primary.peerId, botId: q.value.bot_qq };
  const registry = await import('./companion_attachment_registry.mjs');
  if (command === 'private-attachment-stop') {
    const { sourceMessageId, artifactId, requestId } = options;
    const result = await registry.stopUsingReceivedAttachment({root, scope, sourceMessageId, artifactId, requestId});
    return { command, ...result, ...(result.status === 'stopped' ? { entryScope: 'owner_primary_private' } : {}) };
  }
  const result = await registry.findReceivedAttachments({root, scope, query: {nameContains: options.name}});
  return { command, status: result.status, ...(result.code ? {code: result.code} : {}),
    artifacts: result.artifacts.map(({artifactId,sourceMessageId,fileName,savedAt})=>({artifactId,sourceMessageId,fileName,savedAt})) };
}

function manageInstalledCapability(options) {
  const {root,id,action}=options;
  if(!['status','detach'].includes(action))return manageCapabilityPlugin(root,id,action);
  const configuration=manageCapabilityPlugin(root,id,'status');
  const dirEntries=dir=>{
    try{return fs.readdirSync(dir,{withFileTypes:true});}catch(error){if(error.code==='ENOENT')return [];throw error;}
  };
  let inFlight=null;
  try {
    const groups=loadRoutes(root), privates=configuredPrivateChannels(root);
    if(groups.state!=='configured'||privates.status!=='configured')throw Error('route_inventory_unavailable');
    const files=privates.privates.map(route=>path.join(route.root,'qq-worker-state','deferred-tasks.sqlite'));
    if(id==='nai-vision')files.push(path.join(root,'qq-worker-state','companion-events.sqlite'));
    for(const route of groups.routes){
      if(fs.realpathSync(route.root)!==route.root||path.dirname(route.root)!==path.join(root,'group-routes'))throw Error('capability_task_scope_unverified');
      const dir=path.join(route.root,'qq-group-worker-state');
      for(const file of dirEntries(dir))if(/^deferred-[a-f0-9]+\.sqlite$/.test(file.name))files.push(path.join(dir,file.name));
    }
    inFlight=countCapabilityInFlight(new Set(files),id);
  }catch{}
  if(action==='status')return {...configuration,in_flight:inFlight};
  return manageCapabilityPlugin(root,id,action,{inFlight});
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  try {
    const { command, options } = parseArgs(process.argv.slice(2));
    let result;
    if(command==='capability-plugin'){
      result=await manageInstalledCapability(options);
    } else if (command === 'private-attachments' || command === 'private-attachment-stop') {
      result = await managePrimaryAttachment(command, options);
    } else if (command === 'private-capability') {
      try {
        const configured = configuredPrivateChannels(options.root);
        const target = configured.privates.find(item => item.peerId === options.peerId);
        if (!target) result = { command, status: 'refused', reason: 'peer_not_configured', apply: options.apply };
        else result = (await import('./companion_private_capability_config.mjs')).configurePrivateCapability({
          target, peerId: options.peerId, action: options.action, apply: options.apply, authorizationRef: options.authorizationRef,
          expectedVersion: options.expectedVersion,
        });
      } catch (error) {
        result = { command, status: 'refused', reason: error?.message === 'private_profile_unverified'
          ? 'private_profile_unverified' : 'private_config_unavailable', apply: options.apply };
      }
    } else result = command==='learning-status'?await learningStatus(options):command==='private-configure'
      ? await (await import('./companion_private_channel_config.mjs')).configurePrivateChannel({profileRoot:options.root,peerId:options.peerId,apply:options.apply})
      : command==='privates'?configuredPrivateChannels(options.root)
      : command === 'groups' || GROUP_COMMANDS.includes(command)
      ? await manageGroup(command, options) : manage(command, options);
    if(command==='private-configure'&&!['review','configured','already_configured','existing_primary'].includes(result.status)){
      result={...result,reason:result.status,status:'refused'};
    }
    process.stdout.write(`${JSON.stringify(result)}\n`);
    const status = result.worker?.status ?? result.status;
    if (['refused', 'authorization_reference_required', 'unsupported_platform', 'service_entry_failed', 'invalid_manifest', 'not_configured',
      'scope_unverified', 'worker_invoke_failed', 'worker_output_invalid', 'worker_output_overflow'].includes(status)) process.exitCode = 2;
    else if (Number.isInteger(result.worker?.exitCode) && result.worker.exitCode !== 0) process.exitCode = result.worker.exitCode;
  } catch {
    process.stdout.write(`${JSON.stringify({ status: 'arguments_invalid' })}\n`);
    process.exitCode = 2;
  }
}
