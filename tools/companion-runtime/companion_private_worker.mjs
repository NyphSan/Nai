#!/usr/bin/env node
import {readBrainPublicCharacter,readBrainOwnerInterest,readBrainOwnerWakeSelf} from './companion_brain_character.mjs';
import {recordBrainOutcome} from './companion_brain_state.mjs';
import {createDailyLearningRunner} from './companion_daily_learning.mjs';
import {createWakeLearningRunner} from './companion_wake_learning.mjs';
import {isPersonalTask,personalTaskOwner,questionFollowRequest,parseQuestionFollowRequest,personalResultSummary,personalTaskSnapshot} from './companion_personal_activity.mjs';
import {recoverPersonalDeferredRunsFromStaleLocks} from './companion_personal_task_recovery.mjs';
import {growthEnabled} from './companion_growth_episodes.mjs';
import { createHash, randomUUID } from 'node:crypto';
import { spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { DatabaseSync } from 'node:sqlite';
import { createCompanionPersonalRuntimeOutbox } from './companion_personal_runtime_outbox.mjs';
import { execute as executeQq } from './companion_qq.mjs';
import { isolatedQqProfile } from './companion_qq_isolation.mjs';
import { EventDispatchError, openEventTurns } from './companion_event_turn.mjs';
import { personaAppearanceRoot, relatedPersonaAppearance } from './companion_appearance_context.mjs';
import { conversationMoodWriter,createOwnerInternalTurns, currentDailyMood, dailyMoodEnabled } from './companion_internal_turns.mjs';
import { runInternalModelJson } from './companion_internal_model.mjs';
import { combineInternalTurns, createGrowthRuntime } from './companion_growth_runtime.mjs';
import { AcceptedJobLedger, readPrivateEventJob, reconcileAcceptedFiles } from './companion_private_job_store.mjs';
import { readRecentPrivateHistory } from './companion_qq_history.mjs';
import { decideParticipation, buildBoundedContext, evaluateBatchClose } from './companion_participation.mjs';
import { recordVisibleDelivery, finalizeVisibleEpisode } from './companion_visible_delivery.mjs';
import { createBoundCharacterActions, drawingRequestIntent, processCharacterTaskResult, recentCharacterTaskSnapshot, recentDrawingCandidates, PERSONAL_WAKE_ACTIVITY_ENABLED } from './companion_character_turn.mjs';
import { collectSticker, resolveSticker, searchStickerChoices, stickerChoices } from './companion_sticker.mjs';
import { bindStickerCollection } from './companion_sticker_collection.mjs';
import { bindDrawingReferences } from './companion_drawing_references.mjs';
import { prepareDrawingTurn } from './companion_drawing_turn_context.mjs';
import { createRepairRunner,isPrimaryRepairRoute,isExplicitRepairRequest } from './companion_repair_runner.mjs';
import {createCodexRunner,readCodexExecution} from './companion_codex_executor.mjs';
import {classifyCodexIntent,createCodexIntakeFacade} from './companion_codex_intake.mjs';
import {createCodexResultDelivery} from './companion_codex_return.mjs';
import {recoverCodexTasks} from './companion_codex_recovery.mjs';
import { createLearningAdapter } from './companion_learning.mjs';
import { createExperienceRecorder, observedChatExperience, observedTaskExperience, recallTaskMethod } from './companion_experience.mjs';
import { createLocalSemanticExperienceSelector } from './companion_experience_semantic.mjs';
import { createLocalExperienceRevisionSelector } from './companion_experience_revision.mjs';
import { createWorkerActionBridge } from './companion_actor_action_bridge.mjs';
import { safeAgentRunId, safeModelFailureFields } from './companion_error_boundary.mjs';
import { characterConnectionFile, characterExecutionFinalizerEnabled } from './companion_character_config.mjs';
import { createEpisodeFinalizer } from './companion_episode_finalizer.mjs';
import { runEpisodeArchiveMaintenance } from './companion_episode_maintenance.mjs';
import { DeferredTaskStore,deferredInputHash } from './companion_deferred_tasks.mjs';
import { createCharacterTaskRuntime } from './companion_deferred_adapter.mjs';
import { createAutonomousDeliveryStore } from './companion_autonomous_delivery.mjs';
import { createCapabilityRegistry } from './companion_capability_registry.mjs';
import { capabilityPluginStatus, loadCapabilityPlugin } from './companion_capability_host.mjs';
import { normalizeInbound, renderInboundText } from './companion_inbound_message.mjs';
import { prepareInboundContent } from './companion_media_content.mjs';
import { findAttachmentsForRole } from './companion_attachment_registry.mjs';
import { createScopedInboundResolver, persistInboundMediaManifest } from './companion_qq_history.mjs';
import { recordEpisodeMessage,readEpisodeContext,projectEpisodeMessages } from './companion_episode_context.mjs';
import { privateMessageKey as signedMessageKey, readForgottenPrivateSources } from './companion_forgotten_sources.mjs';

const SDK_URL = 'file:///C:/Users/LocalUser/Documents/Codex/2026-08-30/qq-ai-friend-discussion/work/qq-bridge/node_modules/@snowluma/sdk/dist/index.js';
const WS_URL = 'ws://127.0.0.1:3001/';
const LUMA_ROOT = 'C:/apps/Luma';
const INBOUND_CACHE_ROOTS = [path.join(LUMA_ROOT, 'data'), path.join(LUMA_ROOT, 'Temp', 'audio-upload'), path.join(LUMA_ROOT, 'Temp', 'audio-transcode')];
const PYTHON = 'C:/Users/LocalUser/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe';
const PACKAGE_DIR = path.dirname(fileURLToPath(import.meta.url));
const MODEL_SCRIPT = path.join(PACKAGE_DIR, 'companion_model.py');
const RUNTIME_SCRIPT = path.join(PACKAGE_DIR, 'companion_runtime.py');
const EXPLORATION_SCRIPT = path.join(PACKAGE_DIR, 'companion_exploration.py');
const HEARTBEAT_ID = /^nai-heartbeat-\d{4}-\d{2}-\d{2}-[0-5]$/;
const JOURNAL_SCRIPT = path.join(PACKAGE_DIR, 'companion_journal.py');
const MEMORY_CHECK_SCRIPT = path.join(PACKAGE_DIR, 'companion_private_memory.py');
const STYLE_FEEDBACK_SCRIPT = path.join(PACKAGE_DIR, 'companion_style_feedback.py');
const MAX_TEXT = 1200;
const MAX_QUEUE = 16;
const MAX_STORED_JOBS = 1000;
const MAX_HISTORY = 6;
const MAX_GENERATION_ATTEMPTS = 2;
const STOP_FILE = 'worker-private.stop';
const USER_STOP_FILE = 'worker-private.user-stop';
const HISTORY_CONFIG_FILE = 'history-private.json';
const PAUSE_COMMANDS = new Set(['先忙', '我先忙了', '别主动', '暂停主动', '安静一下']);
const RESUME_COMMANDS = new Set(['恢复主动', '可以主动了', '继续主动']);
const STOP_COMMANDS = new Set(['停止私聊', '停止私聊接话', '关闭私聊接话']);
const CQ_RE = /\[CQ:[^\]]*\]/g;
function actorReplyOutcome(actions){
  const replies=(Array.isArray(actions)?actions:[]).filter(row=>row?.kind==='reply');
  if(replies.some(row=>row.status==='unknown'))return 'unknown';
  if(replies.some(row=>row.status==='accepted'))return 'accepted';
  if(replies.some(row=>row.status==='refused'||row.status==='rejected'))return 'refused';
  return 'silent';
}

export class PrivateWorkerError extends Error {}

function readJsonFile(filePath, category) {
  try {
    const stat = fs.lstatSync(filePath);
    if (stat.isSymbolicLink() || !stat.isFile()) throw new Error('invalid');
    return JSON.parse(fs.readFileSync(filePath, 'utf8'));
  } catch {
    throw new PrivateWorkerError(category);
  }
}

function readConfigs(root, sessionId, {allowDisabled=false}={}) {
  const worker = readJsonFile(path.join(root, 'worker-private.json'), 'config_unavailable');
  if (!worker || worker.thread_id !== sessionId) return null;
  if (worker.enabled !== true && !allowDisabled) return { disabled: true };
  const qq = readJsonFile(path.join(root, 'qq-private.json'), 'config_unavailable');
  if (qq.thread_id !== sessionId || !allowDisabled&&qq.enabled !== true
    || !/^[1-9]\d*$/.test(qq.bot_qq ?? '') || !/^[1-9]\d*$/.test(qq.master_qq ?? '')
    || !Number.isSafeInteger(Number(qq.bot_qq)) || !Number.isSafeInteger(Number(qq.master_qq))) {
    return { disabled: true };
  }
  let personaCoreContext=false;
  try{const profile=readJsonFile(path.join(root,'config.json'),'config_unavailable');
    personaCoreContext=profile.thread_id===sessionId&&profile.persona_core_context===true;}catch{}
  return { worker, qq, personaCoreContext };
}

function sameOwnerBinding(a,b){
  return !!a&&!!b&&a.worker?.thread_id===b.worker?.thread_id&&a.qq?.thread_id===b.qq?.thread_id
    &&a.qq?.master_qq===b.qq?.master_qq&&a.qq?.bot_qq===b.qq?.bot_qq;
}

function readInternalEventsOwnership(root, sessionId) {
  const base=path.join(root,'persona-runtime');
  const file=path.join(base,'ownership.json');
  try{
    const dir=fs.lstatSync(base),stat=fs.lstatSync(file);
    if(!dir.isDirectory()||dir.isSymbolicLink()||fs.realpathSync(base)!==base
      ||!stat.isFile()||stat.isSymbolicLink()||stat.size>4096||fs.realpathSync(file)!==file)return 'invalid';
    const value=JSON.parse(fs.readFileSync(file,'utf8'));
    if(value?.schema!=='nai-personal-runtime-ownership-v1'||value.version!==1
      ||!['qq_worker','personal_runtime'].includes(value.owner))return 'invalid';
    if(value.session_id!==sessionId)return 'foreign';
    return value.owner;
  }catch(error){return error?.code==='ENOENT'?'legacy':'invalid';}
}

function sameConfig(a, b) {
  return !!a && !!b && a.personaCoreContext===b.personaCoreContext && a.worker.enabled === b.worker.enabled
    && a.worker.capture_style_feedback === b.worker.capture_style_feedback
    && a.worker.drawing_enabled === b.worker.drawing_enabled
    && a.worker.drawing_runner === b.worker.drawing_runner
    && a.worker.thread_id === b.worker.thread_id
    && a.qq.enabled === b.qq.enabled && a.qq.thread_id === b.qq.thread_id
    && a.qq.bot_qq === b.qq.bot_qq && a.qq.master_qq === b.qq.master_qq
    && a.qq.drawing_authorization_ref === b.qq.drawing_authorization_ref;
}

export function privateDrawingAuthorized(config) {
  return config?.worker?.drawing_enabled === true
    && config.worker.drawing_runner === 'codex-native-v1'
    && typeof config.qq?.drawing_authorization_ref === 'string'
    && !!config.qq.drawing_authorization_ref.trim();
}

function routeIdentityHash(sessionId, config) {
  return createHash('sha256').update(`${sessionId}\0${JSON.stringify({ bot_qq: config.qq.bot_qq, master_qq: config.qq.master_qq })}`).digest('hex');
}

function resolveRoot(value) {
  try {
    const root = fs.realpathSync(value);
    if (!fs.statSync(root).isDirectory()) throw new Error('not dir');
    return root;
  } catch {
    throw new PrivateWorkerError('root_unavailable');
  }
}

function safeDirectory(root, name, create = false) {
  const dir = path.join(root, name);
  try {
    if (create) fs.mkdirSync(dir, { recursive: true });
    const stat = fs.lstatSync(dir);
    if (!stat.isDirectory() || stat.isSymbolicLink() || !path.resolve(fs.realpathSync(dir)).startsWith(`${root}${path.sep}`)) {
      throw new Error('invalid');
    }
    return dir;
  } catch {
    throw new PrivateWorkerError('state_unavailable');
  }
}

function generationAttemptsFor(job) {
  if (Object.hasOwn(job ?? {}, 'generation_attempts')) {
    return Number.isSafeInteger(job.generation_attempts) && job.generation_attempts >= 0
      ? job.generation_attempts : MAX_GENERATION_ATTEMPTS;
  }
  if (job?.reason === 'generation_interrupted') return 1;
  const started = !!(job?.agent_run_id || job?.agent_task_ref || job?.model_started_at);
  return started && job?.status === 'generating' ? 1 : 0;
}

function v2ActionWasAttempted(job) {
  return job?.actor_protocol === 2 && Array.isArray(job.actor_actions)
    && job.actor_actions.some(row => ['attempting', 'accepted', 'unknown'].includes(row?.status));
}

function exhaustV2ActionAttempt(job) {
  if (!v2ActionWasAttempted(job)) return job;
  return { ...job, status: 'pending', reason: 'generation_interrupted',
    generation_attempts: Math.max(MAX_GENERATION_ATTEMPTS, generationAttemptsFor(job)),
    attempt_exhausted: true, diagnostic: 'action_already_attempted' };
}

function messageIdFromKey(key) {
  if (typeof key !== 'string' || !/^[pn][0-9a-z]+$/.test(key)) return null;
  const magnitude = Number.parseInt(key.slice(1), 36);
  if (!Number.isSafeInteger(magnitude)) return null;
  return key[0] === 'n' ? -magnitude : magnitude;
}

function cleanText(raw) {
  if (typeof raw !== 'string') return '';
  const value = raw.replace(CQ_RE, '').trim();
  return value;
}

function hasInboundAttachments(envelope) { return Array.isArray(envelope?.segments) && envelope.segments.some(segment => segment?.type !== 'text'); }
function persistPrivateManifest(root,envelope,manifest){
  try{return persistInboundMediaManifest(root,envelope,manifest);}
  catch{throw new PrivateWorkerError('media_manifest_write_failed');}
}

function allowedEvent(event, config) {
  return !!event && event.post_type === 'message' && event.message_type === 'private'
    && String(event.self_id) === config.qq.bot_qq && String(event.user_id) === config.qq.master_qq
    && String(event.user_id) !== config.qq.bot_qq && event.group_id === undefined
    && (event.sender?.user_id === undefined || String(event.sender.user_id) === config.qq.master_qq)
    && Number.isSafeInteger(event.message_id) && (typeof event.raw_message === 'string' || Array.isArray(event.message));
}

function durableJson(filePath, data) {
  const temp = `${filePath}.${process.pid}.${Date.now()}.tmp`;
  let fd;
  try {
    fd = fs.openSync(temp, 'wx', 0o600);
    fs.writeFileSync(fd, `${JSON.stringify(data)}\n`, 'utf8');
    fs.fsyncSync(fd);
    fs.closeSync(fd);
    fd = undefined;
    fs.renameSync(temp, filePath);
  } catch {
    if (fd !== undefined) try { fs.closeSync(fd); } catch {}
    try { fs.unlinkSync(temp); } catch {}
    throw new PrivateWorkerError('state_write_failed');
  }
}

function createStateStore(root, threadId, config) {
  const base = safeDirectory(root, 'qq-worker-state', true);
  const events = path.join(base, 'events');
  try { fs.mkdirSync(events, { recursive: true }); } catch { throw new PrivateWorkerError('state_unavailable'); }
  safeDirectory(base, 'events');
  const ledgerPath = path.join(base, 'accepted-ledger.sqlite');
  try {
    const stat = fs.lstatSync(ledgerPath);
    if (!stat.isFile() || stat.isSymbolicLink()) throw new Error('invalid ledger');
  } catch (error) {
    if (error?.code !== 'ENOENT') throw new PrivateWorkerError('state_unavailable');
  }
  let ledger;
  const routeHash = routeIdentityHash(threadId, config);
  try { ledger = new AcceptedJobLedger(base, threadId, routeHash); }
  catch (error) { throw new PrivateWorkerError(error?.message === 'ledger_identity_mismatch' ? 'state_identity_mismatch' : 'state_unavailable'); }
  return {
    base,
    events,
    ledger,
    jobPath(key) { return path.join(events, `${key}.json`); },
    create(key, job) {
      const current = fs.readdirSync(events).filter(name => /^[pn][0-9a-z]+\.json$/.test(name)).length;
      if (current >= MAX_STORED_JOBS) return 'capacity';
      let fd;
      try {
        fd = fs.openSync(this.jobPath(key), 'wx', 0o600);
        fs.writeFileSync(fd, `${JSON.stringify({ ...job, key })}\n`, 'utf8');
        fs.fsyncSync(fd);
        return 'created';
      } catch (error) {
        if (error?.code === 'EEXIST') return 'exists';
        throw new PrivateWorkerError('state_write_failed');
      } finally {
        if (fd !== undefined) try { fs.closeSync(fd); } catch {}
      }
    },
    read(key) {
      try {
        const stat = fs.lstatSync(this.jobPath(key));
        if (!stat.isFile() || stat.isSymbolicLink()) throw new Error('bad');
        const job = JSON.parse(fs.readFileSync(this.jobPath(key), 'utf8'));
        if (!job || job.key !== key || !['pending','generating','reply_ready','attempting','accepted','unknown','cancelled','refused','stopped','silent'].includes(job.status)
          || typeof job.input_sha256 !== 'string' || !/^[a-f0-9]{64}$/.test(job.input_sha256)
          || job.created_at !== undefined && (typeof job.created_at !== 'string' || !Number.isFinite(Date.parse(job.created_at)))) throw new Error('bad');
        return job;
      } catch (error) {
        if (error?.code === 'ENOENT') return null;
        throw new PrivateWorkerError('state_unavailable');
      }
    },
    write(key, job) {
      const value = { ...job, key };
      durableJson(this.jobPath(key), value);
      this.onPersisted?.(key,value);
      if (value.status === 'accepted') {
        const archived = this.ledger.record(value, key);
        if (archived.status !== 'recorded') throw new PrivateWorkerError('archive_failed');
        try { fs.unlinkSync(this.jobPath(key)); } catch (error) {
          if (error?.code !== 'ENOENT') throw new PrivateWorkerError('archive_cleanup_failed');
        }
      }
    },
  };
}

function acquireLock(base, threadId, {lockName='worker.lock',role='qq_private_worker',internalOwner='legacy'}={}) {
  const lockPath = path.join(base, lockName);
  const token = randomUUID();
  const deferredRunId = `private-worker-${process.pid}-${token}`;
  let fd;
  try {
    fd = fs.openSync(lockPath, 'wx', 0o600);
    fs.writeFileSync(fd, `${JSON.stringify({ role, thread_id: threadId, owner_token: token, pid: process.pid, deferred_run_id:deferredRunId, event_fifo_revision:1,growth_revision:1,autonomous_drawing_revision:1,internal_events_owner:internalOwner,internal_events_owner_version:internalOwner==='personal_runtime'?1:0, started_at: new Date().toISOString() })}\n`, 'utf8');
    fs.fsyncSync(fd);
    const held = fs.fstatSync(fd);
    let closed = false;
    const release = () => {
      if (closed) return;
      closed = true;
      try { fs.closeSync(fd); } catch { return; }
      try {
        const before = fs.lstatSync(lockPath);
        if (!before.isFile() || before.isSymbolicLink() || before.dev !== held.dev || before.ino !== held.ino) return;
        const current = JSON.parse(fs.readFileSync(lockPath, 'utf8'));
        if (!current || current.owner_token !== token || current.pid !== process.pid) return;
        const after = fs.lstatSync(lockPath);
        if (!after.isFile() || after.isSymbolicLink() || after.dev !== held.dev || after.ino !== held.ino) return;
        fs.unlinkSync(lockPath);
      } catch { /* Unverifiable or replaced lock: preserve it. */ }
    };
    return {release,deferredRunId};
  } catch {
    if (fd !== undefined) try { fs.closeSync(fd); } catch {}
    throw new PrivateWorkerError('worker_locked');
  }
}

function reconcilePrivateDeferredOwners(base, scope, store, ownsTask=()=>true) {
  const archives=fs.readdirSync(base).filter(name=>/^recovered-worker\.lock-[1-9]\d*-\d+\.json$/.test(name))
    .sort((a,b)=>Number(b.split('-').at(-1).slice(0,-5))-Number(a.split('-').at(-1).slice(0,-5))).slice(0,32);
  for(const name of archives){
    const file=path.join(base,name);
    try{
      const meta=fs.lstatSync(file);
      if(!meta.isFile()||meta.isSymbolicLink()||meta.size>8192)continue;
      const owner=JSON.parse(fs.readFileSync(file,'utf8'));
      if(owner.role!=='qq_private_worker'||owner.thread_id!==scope.sessionId||!Number.isSafeInteger(owner.pid)
          ||!name.startsWith(`recovered-worker.lock-${owner.pid}-`)
          ||!/^[a-f0-9-]{36}$/.test(owner.owner_token??'')
          ||owner.deferred_run_id!==`private-worker-${owner.pid}-${owner.owner_token}`)continue;
      store.interruptRun(owner.deferred_run_id,{scope,confirmedStopped:true,ownsTask});
    }catch(error){
      process.stderr.write(`QQ_PRIVATE_DEFERRED_RECOVERY ${error?.name==='DeferredTaskError'?'ledger_refused':'archive_unavailable'}\n`);
    }
  }
}

async function createProductionTransport({observeRaw}={}) {
  const sdk = await import(SDK_URL);
  const client = new sdk.SnowLumaWebSocketClient({ url: WS_URL, reconnect: false, requestTimeoutMs: 5000 });
  if(observeRaw)client.on('raw',observeRaw);
  return {
    connect: () => client.connect(),
    getLoginInfo: () => client.getLoginInfo(),
    request: (action,params) => client.request(action,params),
    onPrivateMessage: (handler) => client.onPrivateMessage(handler),
    createMediaResolver:scope=>createScopedInboundResolver({client,scope,cacheRoots:INBOUND_CACHE_ROOTS}),
    onClose: handler => client.on('close', handler),
    isConnected: () => client.isConnected,
    isTransportFailure: error => error instanceof sdk.SnowLumaTransportError,
    close: () => client.close(),
  };
}

async function loadProductionHistorySdk() {
  return import(SDK_URL);
}

function readHistoryConfig(root, sessionId) {
  const file = path.join(root, HISTORY_CONFIG_FILE);
  try {
    const stat = fs.lstatSync(file);
    if (stat.isSymbolicLink() || !stat.isFile()) return null;
    const value = JSON.parse(fs.readFileSync(file, 'utf8'));
    if (!value || value.enabled !== true || value.thread_id !== sessionId
      || !Number.isSafeInteger(value.started_at_epoch_seconds) || !Number.isSafeInteger(value.start_message_id)) return null;
    return value;
  } catch { return null; }
}

function historyId(value) {
  if (typeof value === 'number' && Number.isSafeInteger(value)) return value;
  if (typeof value === 'string' && /^-?\d+$/.test(value)) {
    const parsed = Number(value);
    if (Number.isSafeInteger(parsed)) return parsed;
  }
  return null;
}

export async function readWorkerHistory({ root, sessionId, ownerConfig, currentMessage, sdkLoader = loadProductionHistorySdk, allowMessage = null,
  nowEpochSeconds = Math.floor(Date.now() / 1000) } = {}) {
  if (sdkLoader === loadProductionHistorySdk && isolatedQqProfile(root)) {
    return { status: 'unavailable', reason: 'isolated_profile', messages: [] };
  }
  const historyConfig = readHistoryConfig(root, sessionId);
  if (!historyConfig || !ownerConfig || ownerConfig.enabled !== true) {
    return { status: 'unavailable', reason: 'disabled_or_missing_config', messages: [] };
  }
  const ownerId = historyId(ownerConfig.owner_user_id);
  const botId = historyId(ownerConfig.bot_user_id);
  const anchorId = historyId(historyConfig.start_message_id);
  const currentId = historyId(currentMessage?.message_id);
  if (typeof sessionId !== 'string' || historyConfig.thread_id !== sessionId
    || ownerId === null || ownerId <= 0 || botId === null || botId <= 0 || ownerId === botId
    || !Number.isSafeInteger(historyConfig.started_at_epoch_seconds) || historyConfig.started_at_epoch_seconds <= 0
    || anchorId === null || anchorId === 0 || !Number.isSafeInteger(nowEpochSeconds) || nowEpochSeconds < historyConfig.started_at_epoch_seconds
    || currentMessage?.message_type !== 'private' || historyId(currentMessage?.user_id) !== ownerId
    || currentId === null || currentId === 0) {
    return { status: 'unavailable', reason: 'invalid_owner_or_scope', messages: [] };
  }
  let sdk;
  try { sdk = await sdkLoader(); }
  catch { return { status: 'unavailable', reason: 'client_unavailable', messages: [] }; }
  if (typeof sdk?.SnowLumaWebSocketClient !== 'function') {
    return { status: 'unavailable', reason: 'client_unavailable', messages: [] };
  }
  // The history adapter requires this factory to return a client synchronously.
  const createClient = ({ url, reconnect }) => new sdk.SnowLumaWebSocketClient({ url, reconnect, requestTimeoutMs: 5000 });
  return readRecentPrivateHistory({
    ownerConfig,
    historyConfig,
    currentThreadId: sessionId,
    currentMessage,
    createClient,
    allowMessage,
  });
}

function runJsonCommand(executable, args, timeoutMs = 10000, env = process.env, acceptedExitCodes = [0]) {
  return new Promise((resolve, reject) => {
    const child = spawn(executable, args, { cwd: PACKAGE_DIR, windowsHide: true, env, stdio: ['ignore', 'pipe', 'ignore'] });
    let stdout = '';
    let settled = false;
    const timer = setTimeout(() => { child.kill(); finish(new PrivateWorkerError('command_timeout')); }, timeoutMs);
    function finish(error, result) {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      if (error) reject(error); else resolve(result);
    }
    child.stdout.setEncoding('utf8');
    child.stdout.on('data', chunk => { stdout += chunk; if (stdout.length > 65536) child.kill(); });
    child.on('error', () => finish(new PrivateWorkerError('command_failed')));
    child.on('close', code => {
      if (!acceptedExitCodes.includes(code) || stdout.length > 65536) {
        const error=new PrivateWorkerError('command_failed');
        Object.assign(error,safeModelFailureFields(stdout));
        return finish(error);
      }
      try { finish(null, JSON.parse(stdout)); } catch { finish(new PrivateWorkerError('command_failed')); }
    });
  });
}

export async function generateReply(root, sessionId, text, history, styleFeedbackStatus = 'not_attempted', agentTaskRef = null, actions = null, options = {}) {
  const actorProtocol=process.env.COMPANION_ACTOR_PROTOCOL==='2'?2:1;
  const bridge=actions?await createWorkerActionBridge(actions,{protocol:actorProtocol,sourceTaskRef:agentTaskRef}):null;
  const stageDir = safeDirectory(root, 'staging', true);
  const token = `${process.pid}-${Date.now()}-${Math.random().toString(16).slice(2)}`;
  const textName = `worker-${token}.txt`;
  const historyName = `worker-${token}-history.json`;
  const taskImageName = options?.taskResultImage ? `worker-${token}-task-result-image.json` : null;
  const ownImageRelative=options?.ownImageBinding?`staging/own-image-input/${token}.json`:null;
  const textPath = path.join(stageDir, textName);
  const historyPath = path.join(stageDir, historyName);
  try {
    fs.writeFileSync(textPath, text, { encoding: 'utf8', flag: 'wx', mode: 0o600 });
    fs.writeFileSync(historyPath, JSON.stringify(history.slice(-MAX_HISTORY)), { encoding: 'utf8', flag: 'wx', mode: 0o600 });
    if(taskImageName)fs.writeFileSync(path.join(stageDir,taskImageName),JSON.stringify(options.taskResultImage),{encoding:'utf8',flag:'wx',mode:0o600});
    if(ownImageRelative){const directory=path.join(stageDir,'own-image-input');fs.mkdirSync(directory,{recursive:true,mode:0o700});if(fs.realpathSync(directory)!==directory)throw Error('own_image_path_invalid');fs.writeFileSync(path.join(root,ownImageRelative),JSON.stringify(options.ownImageBinding),{encoding:'utf8',flag:'wx',mode:0o600});}
    const commandArgs = [
      '-X', 'utf8', '-B', MODEL_SCRIPT, '--root', root, 'generate', '--session-id', sessionId,
      '--text-file', `staging/${textName}`, '--history-file', `staging/${historyName}`,
      '--style-feedback-status', styleFeedbackStatus,
      ...(typeof options?.mediaFile==='string'&&options.mediaFile?['--media-file',options.mediaFile]:[]),
      ...(taskImageName?['--task-result-image-file',`staging/${taskImageName}`]:[]),
      ...(ownImageRelative?['--own-image-binding',ownImageRelative]:[]),
      ...(options?.publicCreation===true?['--public-creation']:[]),
      ...(Array.isArray(options?.contextMediaFiles)?options.contextMediaFiles.slice(0,2).flatMap(value=>typeof value==='string'?['--context-media-file',value]:[]):[]),
      ...(agentTaskRef ? ['--agent-task-ref', agentTaskRef] : []),
      ...(bridge ? ['--character-actions'] : []),
      ...(bridge&&characterConnectionFile(root)?['--shared-connection-file',characterConnectionFile(root)]:[]),
    ];
    const commandRunner=typeof options?.commandRunner==='function'?options.commandRunner:runJsonCommand;
    const result = await commandRunner(PYTHON, commandArgs, 125000, bridge?{...process.env,...bridge.env}:process.env);
    if(bridge){
      if(result.status!=='acted')throw new PrivateWorkerError('model_refused');
      const runId=safeAgentRunId(result.agent_run_id);
      return {status:'acted',...(runId?{agent_run_id:runId}:{}),action:bridge.result()};
    }
    if (result.status !== 'generated' || typeof result.reply !== 'string'
      || !result.reply.trim() || Array.from(result.reply).length > MAX_TEXT) throw new PrivateWorkerError('model_refused');
    const runId=safeAgentRunId(result.agent_run_id);
    return { reply: result.reply, ...(runId ? { agent_run_id: runId } : {}) };
  } finally {
    try { fs.unlinkSync(textPath); } catch {}
    try { fs.unlinkSync(historyPath); } catch {}
    if(taskImageName)try{fs.unlinkSync(path.join(stageDir,taskImageName));}catch{}
    if(ownImageRelative)try{fs.unlinkSync(path.join(root,ownImageRelative));}catch{}
    if(bridge)await bridge.close();
  }
}

function captureStyleFeedback(root, sessionId, inputName) {
  return runJsonCommand(PYTHON, ['-X', 'utf8', '-B', STYLE_FEEDBACK_SCRIPT,
    '--root', root, '--session-id', sessionId, 'capture', '--input', `staging/${inputName}`], 15000);
}

async function runtimeControl(root, sessionId, action) {
  const result = await runJsonCommand(PYTHON, ['-X', 'utf8', '-B', RUNTIME_SCRIPT, '--root', root, action, '--session-id', sessionId]);
  if (result?.paused !== (action === 'pause')) throw new PrivateWorkerError('control_failed');
  return result;
}

export function normalizePrivateSendReceipt(result) {
  const accepted = result?.status === 'accepted'
    || result?.status === 'duplicate' && result.prior_status === 'accepted';
  if (accepted && Number.isSafeInteger(result.message_id))
    return { ...result, status:'accepted', receiptId:String(result.message_id), ...(result.status==='duplicate'?{replayed:true}:{}) };
  if (result?.status === 'duplicate' || accepted) return { ...result, status:'unknown' };
  if (result?.status === 'cancelled') return { ...result, status:'rejected' };
  return result;
}

function helperSend(root, sessionId, eventId, text, epochCurrent, artifact = null, qqSend = executeQq) {
  return new Promise((resolve, reject) => {
    const stageDir = path.join(root, 'staging');
    const name = `worker-send-${process.pid}-${Date.now()}-${Math.random().toString(16).slice(2)}.txt`;
    const full = path.join(stageDir, name);
    const hasText=typeof text==='string'&&!!text.trim();
    try {
      if(!hasText&&!artifact)return resolve({status:'rejected',send_state:'not_started',reason:'payload_invalid'});
      let textFile;
      if(hasText){fs.mkdirSync(stageDir,{recursive:true});fs.writeFileSync(full,text,{encoding:'utf8',flag:'wx',mode:0o600});textFile=`staging/${name}`;}
      if (!epochCurrent()) { if(hasText)fs.unlinkSync(full); return resolve({status:'rejected',send_state:'not_started',reason:'source_not_current'}); }
      let artifactFile,artifactSha256;
      if(artifact&&!artifact.stickerMessage){
        const file=path.resolve(artifact.filePath??artifact.path??'');
        const relative=path.relative(root,file);
        if(!relative||relative==='..'||relative.startsWith(`..${path.sep}`)||path.isAbsolute(relative)){if(hasText)fs.unlinkSync(full);return resolve({status:'rejected',send_state:'not_started',reason:'artifact_unavailable'});}
        artifactFile=relative.split(path.sep).join('/');artifactSha256=artifact.sha256;
      }
      qqSend({ root, sessionId, command: 'send', eventId, beforeSend:epochCurrent, ...(textFile?{textFile}:{}), ...(artifactFile?{artifactFile,artifactSha256}:{}), ...(artifact?.stickerMessage?{stickerMessage:artifact.stickerMessage}:{}) }).then(result => {
        if(hasText)try { fs.unlinkSync(full); } catch {}
        resolve(normalizePrivateSendReceipt(result));
      }, error => {
        if(hasText)try { fs.unlinkSync(full); } catch {}
        reject(error);
      });
    } catch {
      if(hasText)try { fs.unlinkSync(full); } catch {}
      resolve({status:'rejected',send_state:'not_started',reason:'send_prepare_failed'});
    }
  });
}

function targetUnchanged(first,second){
  return first&&second&&first.kind===second.kind&&first.botId===second.botId&&first.peerId===second.peerId
    &&first.visibility===second.visibility&&JSON.stringify(first.targetUins)===JSON.stringify(second.targetUins);
}

function validStart(rootPath, sessionId, maxSeconds, maxMessages, {internalOnly=false}={}) {
  if (!Number.isInteger(maxSeconds) || maxSeconds < 1 || maxSeconds > 86400
    || !Number.isInteger(maxMessages) || maxMessages < 1 || maxMessages > 100) throw new PrivateWorkerError('bounds_invalid');
  const root = resolveRoot(rootPath);
  const config = readConfigs(root, sessionId,{allowDisabled:internalOnly});
  if (!config || config.disabled) return { root, config: null, status: config?.disabled ? 'disabled' : 'foreign' };
  return { root, config, status: 'ready' };
}

function configStillMatches(root, sessionId, original) {
  try { return sameConfig(original, readConfigs(root, sessionId)); } catch { return false; }
}

function stopPresent(root) {
  try {
    const stat = fs.lstatSync(path.join(root, STOP_FILE));
    return stat.isFile() && !stat.isSymbolicLink();
  } catch { return false; }
}

function personalRuntimeStopPresent(root){
  try{
    const base=path.join(root,'persona-runtime'),file=path.join(base,'stop-request.json');
    const dir=fs.lstatSync(base),stat=fs.lstatSync(file);
    if(!dir.isDirectory()||dir.isSymbolicLink()||fs.realpathSync(base)!==base
      ||!stat.isFile()||stat.isSymbolicLink()||stat.size>4096||fs.realpathSync(file)!==file)return false;
    const value=JSON.parse(fs.readFileSync(file,'utf8'));
    return value?.schema==='nai-personal-runtime-stop-v1'&&typeof value.requested_at==='string'&&Number.isFinite(Date.parse(value.requested_at));
  }catch{return false;}
}

function inputHash(text) { return createHash('sha256').update(text, 'utf8').digest('hex'); }

function parseMemoryRequest(text) {
  const value = text.trim();
  if (/^(?:记住(?:这个)?|帮我记一下|这件事记一下)[：:,，。！!？?]*$/.test(value)) return { type: 'clarify' };
  if (/^(?:不要记住|别记住|不用记住|请别记住)/.test(value) || /^(?:你还记住|你记得|他说记住)/.test(value)) return null;
  const correction = value.match(/^更正记忆[：:,，]\s*(.+?)\s*(?:->|→|改为)\s*(.+)$/);
  if (correction) return { type: 'correction', oldSummary: correction[1].trim(), content: correction[2].trim() };
  const match = value.match(/^(?:记住[：:,，]|帮我记一下[：:,，]?|这件事记一下[：:,，]?)\s*(.+)$/);
  if (!match) return null;
  return { type: 'save', content: match[1].trim() };
}

function classifyMemory(content) {
  if (styleFeedbackCategory(content)) return 'preference';
  if (/我(?:很)?(?:喜欢|不喜欢|更喜欢|偏好)/.test(content)) return 'preference';
  if (/我对.{1,80}(?:感兴趣|有兴趣)|我(?:一直)?关注/.test(content)) return 'interest';
  return 'shared_experience';
}

function styleFeedbackCategory(content) {
  if (typeof content !== 'string' || /[\"'“”‘’「」『』《》〈〉]/.test(content)
    || /(?:他说|她说|别人说|有人说|朋友说|引用|翻译|润色|写作素材|假设|代码|工程|权限|声线|语音|TTS|群聊|部署|配置|记忆)/i.test(content)
    || !/(?:以后|之后|往后|今后|接下来|希望你以后|我希望你以后)/.test(content)
    || !/(?:语气|口吻|自然|称呼|叫我|master|反问|追问|问号|问句|表情|emoji|回复方式|说话方式)/i.test(content)) return null;
  if (/(?:称呼|叫我|master)/i.test(content)) return 'address';
  if (/(?:语气|口吻|自然|人机味)/.test(content)) return 'tone';
  if (/(?:反问|追问|问号|问句)/.test(content)) return 'questions';
  if (/(?:表情|emoji)/i.test(content)) return 'emoji';
  return 'general';
}

function memorySummary(kind, content) {
  if (kind === 'preference') return `master明确表达偏好：${content}`;
  if (kind === 'interest') return `master明确表达兴趣：${content}`;
  return `master明确告诉我：${content}`;
}

function looksSensitive(content) {
  return /(?:密码|口令|验证码|私钥|secret|token|api[_ -]?key|access[_ -]?key|password)\s*(?:[:：=]|是|为|叫)\s*\S+/i.test(content)
    || /\b(?:sk|rk|ghp|gho|github_pat|AKIA)[-_][A-Za-z0-9_-]{12,}\b/i.test(content)
    || /\bbearer\s+[A-Za-z0-9._~+/-]{12,}/i.test(content)
    || /-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----/.test(content);
}

function privateMemoryPublisher(root, sessionId, inputName, noteName) {
  return runJsonCommand(PYTHON, ['-X', 'utf8', '-B', JOURNAL_SCRIPT, '--root', root,
    'publish', '--session-id', sessionId, '--input', `staging/${inputName}`, '--note-name', noteName], 15000);
}

function privateMemoryCheck(root, sessionId, command, args) {
  return runJsonCommand(PYTHON, ['-X', 'utf8', '-B', MEMORY_CHECK_SCRIPT, '--root', root,
    '--session-id', sessionId, command, ...args], 10000);
}

function noteNameFor(job, key) {
  const date = new Date(job.occurred_at ?? job.created_at);
  if (!Number.isFinite(date.getTime())) throw new PrivateWorkerError('memory_time_invalid');
  const stamp = `${date.getUTCFullYear()}${String(date.getUTCMonth() + 1).padStart(2, '0')}${String(date.getUTCDate()).padStart(2, '0')}-${String(date.getUTCHours()).padStart(2, '0')}${String(date.getUTCMinutes()).padStart(2, '0')}`;
  return `${stamp}-ruoye-qq-memory-${key}.md`;
}

async function handleMemoryRequest(root, sessionId, key, job, request, publisher, checker, guard, persistPlan, persistReceipt) {
  const content = request.content;
  if (request.type === 'clarify') return { reply: '想记哪一句？把具体内容发给我，我再按原意保存。', outcome: 'needs_content' };
  if (request.type === 'save' && !content) {
    return { reply: '这段内容为空或太长了。请发一条不超过 500 字的具体内容，我不会截短后当作完整记忆。', outcome: 'too_long' };
  }
  if (request.type === 'correction' && (!request.oldSummary || !content)) {
    return { reply: '更正内容不完整或太长。请按“更正记忆：原句 → 新内容”发一条不超过 500 字的更正。', outcome: 'invalid_correction' };
  }
  if (looksSensitive(content ?? '')) return { reply: '这像是凭据或秘密信息，我不会把它写入长期记忆。', outcome: 'sensitive_refused' };

  let priorId = null;
  let kind;
  let summary;
  let supersedes = [];
  let preservedStyleTags = [];
  const occurredAt = job.occurred_at ?? job.created_at;
  const sourceRef = job.source_ref ?? `qq-message-id:${messageIdFromKey(key)};occurred_at:${occurredAt}`;
  const recordId = `qq-message-${key}`;
  const inputName = `worker-memory-${key}.json`;
  const noteName = noteNameFor(job, key);
  let record;
  let priorPlan = job.memory_plan ?? null;
  if (priorPlan) {
    if (priorPlan.record?.id !== recordId || priorPlan.record?.source_refs?.[0] !== sourceRef
      || priorPlan.note_name !== noteName || priorPlan.input_name !== inputName) {
      return { reply: '这条记忆的持久计划与当前消息不一致，我没有继续写入。请交由维护者核对。', outcome: 'plan_conflict' };
    }
    record = priorPlan.record;
    kind = record.kind;
    summary = record.summary;
    supersedes = record.supersedes;
    priorId = supersedes.length === 1 ? supersedes[0] : null;
  } else if (request.type === 'correction') {
    let resolved;
    try {
      const lookup = await checker(root, sessionId, 'lookup-record', ['--record-id', recordId, '--source-ref', sourceRef]);
      if (!guard()) return { cancelled: true, outcome: 'cancelled_before_resolution' };
      if (lookup?.status === 'found' || lookup?.status === 'superseded') {
        const expected = memorySummary(lookup.kind, content);
        if (lookup.summary !== expected || !Array.isArray(lookup.supersedes) || lookup.supersedes.length !== 1) {
          return { reply: '我找到这条消息对应的记忆记录，但内容或更正关系不一致；我没有覆盖它。', outcome: 'existing_record_conflict' };
        }
        if (lookup.status === 'superseded') {
          return { reply: '这条更正记录已经保存过，但后来又有更新记录。我保留了较新的版本，没有重复覆盖。', outcome: 'already_superseded', record_id: recordId, note_name: noteName };
        }
        const priorId = lookup.supersedes[0];
        const verified = await checker(root, sessionId, 'verify-record', ['--record-id', recordId,
          '--summary', expected, '--source-ref', sourceRef, '--supersedes-id', priorId]);
        if (!guard()) return { cancelled: true, outcome: 'cancelled_during_recovery_readback' };
        if (verified?.status !== 'read_back') {
          return { reply: '我找到了这条更正对应的写入记录，但读回核验未通过；我不会重复写入。', outcome: 'written_readback_failed', record_id: recordId, note_name: noteName };
        }
        return { reply: '好，这条更正记录已经保存并读回核对过了。', outcome: 'saved_read_back', record_id: recordId, note_name: noteName };
      }
      if (lookup?.status !== 'not_found') return { reply: '我暂时无法核对这条消息是否已经写入，所以没有继续更正。', outcome: 'existing_record_check_failed' };
      resolved = await checker(root, sessionId, 'resolve-correction', ['--summary', request.oldSummary]);
      if (!guard()) return { cancelled: true, outcome: 'cancelled_before_resolution' };
    }
    catch { return { reply: '我暂时无法核对这条旧记忆的来源和唯一性，所以没有更改。请把原句发给我，或稍后再试。', outcome: 'correction_check_failed' }; }
    if (resolved?.status !== 'unique') {
      const reply = resolved?.status === 'ineligible'
        ? '这条内容的原始来源不适合由私聊更正覆盖，我先保留原记录。若你是在纠正自己的偏好，请明确重述偏好。'
        : '我没找到唯一匹配的有效原句，所以没有改动。请把要替换的原句完整贴出。';
      return { reply, outcome: `correction_${resolved?.status ?? 'unavailable'}` };
    }
    priorId = resolved.id;
    preservedStyleTags = Array.isArray(resolved.tags)
      ? resolved.tags.filter(tag => typeof tag === 'string' && tag.startsWith('assistant-style:')) : [];
    const explicitKind = classifyMemory(content);
    if ((resolved.kind === 'preference' || resolved.kind === 'interest') && explicitKind !== resolved.kind) {
      return { reply: '这条更正会改变记忆类别。请明确写出你的偏好或兴趣表述，我再更正。', outcome: 'correction_kind_mismatch' };
    }
    kind = resolved.kind === 'preference' || resolved.kind === 'interest' ? resolved.kind : explicitKind;
    summary = memorySummary(kind, content);
    supersedes = [priorId];
  } else {
    kind = classifyMemory(content);
    summary = memorySummary(kind, content);
  }
  if (!record) record = {
    id: recordId, scope: `thread:${sessionId}`, kind, status: 'active', summary,
    occurred_at: occurredAt, source_refs: [sourceRef],
    tags: [...new Set([...preservedStyleTags, ...(styleFeedbackCategory(content) ? [`assistant-style:${styleFeedbackCategory(content)}`] : [])])],
    importance: kind === 'preference' ? 0.8 : 0.6,
    supersedes,
  };
  if (Array.from(record.summary).length > 500) {
    return { reply: '添加来源说明后，这条记忆会超过存储上限。请缩短内容后再发，我不会截断保存。', outcome: 'summary_too_long' };
  }
  const plan = { record, note_name: noteName, input_name: inputName };
  if (!priorPlan) {
    if (!guard()) return { cancelled: true, outcome: 'cancelled_before_plan' };
    persistPlan(plan);
  }
  if (!guard()) return { cancelled: true, outcome: 'cancelled_before_publish' };
  const stageDir = safeDirectory(root, 'staging', true);
  const inputPath = path.join(stageDir, inputName);
  const body = JSON.stringify({ schema: 'companion-memory-update-v1', records: [record] });
  try {
    if (!guard()) return { cancelled: true, outcome: 'cancelled_before_stage' };
    if (!fs.existsSync(inputPath)) fs.writeFileSync(inputPath, body, { encoding: 'utf8', flag: 'wx', mode: 0o600 });
    else if (fs.readFileSync(inputPath, 'utf8') !== body) return { reply: '这条记忆的暂存状态与原消息不一致，我没有写入。请交由维护者核对。', outcome: 'staging_conflict' };
    let published;
    try { published = await publisher(root, sessionId, inputName, noteName); }
    catch {
      persistReceipt({ outcome: 'write_unknown', record_id: recordId, note_name: noteName });
      return guard()
        ? { reply: '我没能确认记忆写入结果，因此不会说已经记住。可以稍后用同一条消息继续核对。', outcome: 'write_unknown', record_id: recordId, note_name: noteName }
        : { cancelled: true, outcome: 'write_unknown', record_id: recordId, note_name: noteName };
    }
    if (!['published', 'adopted'].includes(published?.status) || published.bound !== true) {
      persistReceipt({ outcome: 'write_failed', record_id: recordId, note_name: noteName });
      return guard()
        ? { reply: '记忆没有获得发布和绑定确认，我不会说已经记住。', outcome: 'write_failed', record_id: recordId, note_name: noteName }
        : { cancelled: true, outcome: 'write_failed', record_id: recordId, note_name: noteName };
    }
    persistReceipt({ outcome: 'written_bound', record_id: recordId, note_name: noteName });
    if (!guard()) return { cancelled: true, outcome: 'written_bound', record_id: recordId, note_name: noteName };
    let verified;
    try {
      verified = await checker(root, sessionId, 'verify-record', ['--record-id', recordId,
        '--summary', summary, '--source-ref', sourceRef, ...(priorId ? ['--supersedes-id', priorId] : [])]);
    } catch { verified = { status: 'not_read_back' }; }
    persistReceipt({ outcome: verified?.status === 'read_back' ? 'saved_read_back' : 'written_readback_failed', record_id: recordId, note_name: noteName });
    if (!guard()) return { cancelled: true, outcome: verified?.status === 'read_back' ? 'saved_read_back' : 'written_readback_failed', record_id: recordId, note_name: noteName };
    if (verified?.status !== 'read_back') {
      return { reply: '我已把这条内容写入并绑定到记忆文件，但读回核验没有通过；现在不能确认它已可召回。', outcome: 'written_readback_failed', record_id: recordId, note_name: noteName, plan };
    }
    return { reply: '好，我已经把这条内容保存并读回核对过了。', outcome: 'saved_read_back', record_id: recordId, note_name: noteName, plan };
  } finally {
    try { fs.unlinkSync(inputPath); } catch {}
  }
}

export async function runPrivateWorker({
  root: rootPath, sessionId, maxSeconds = 3600, maxMessages = 20,
  transportFactory = createProductionTransport,
  modelGenerator = generateReply,
  brainCharacter = undefined,
  prepareInput = prepareInboundContent,
  sendReply = helperSend,
  controlRuntimeFn = runtimeControl,
  heartbeatRuntimeFn = (root,sessionId,command,args)=>runJsonCommand(PYTHON,
    ['-X','utf8','-B',RUNTIME_SCRIPT,'--root',root,command,'--session-id',sessionId,...args]),
  heartbeatExploreFn = (root,args,timeoutMs)=>runJsonCommand(PYTHON,
    ['-X','utf8','-B',EXPLORATION_SCRIPT,'--heartbeat-root',root,...args],timeoutMs,process.env,[0,2]),
  memoryPublisher = privateMemoryPublisher,
  memoryChecker = privateMemoryCheck,
  styleFeedbackCapturer = captureStyleFeedback,
  historyReader = readWorkerHistory,
  historySdkLoader = loadProductionHistorySdk,
  visibleDelivery = recordVisibleDelivery,
  taskRunners = null, taskResultSender = null,
  dailyMoodRandom = null, dailyRuleGenerator = null, dailyLearningRunnerFactory = null, wakeLearningRunnerFactory = null,
  diaryRunnerFactory = null,
  wakeCuriosityWriter = null,
  wakeCuriosityRecovery = null,
  wakeSelfReader = null,
  enablePersonalActivity = PERSONAL_WAKE_ACTIVITY_ENABLED,
  growthRuntimeFactory = createGrowthRuntime,
  finalizeEpisode = finalizeVisibleEpisode,
  maintainEpisodeArchive = runEpisodeArchiveMaintenance,
  qqSend = executeQq,
  stderr = process.stderr,
  clock = () => Date.now(),
  sleep = ms => new Promise(resolve => setTimeout(resolve, ms)),
  eventFixtureRoot = null,
  internalOnly = false,
  internalStopRequested = () => false,
  onRuntimeStatus = () => {},
  skipInternalOwnerLock = false,
  internalDeferredRunId = null,
} = {}) {
  const started = validStart(rootPath, sessionId, maxSeconds, maxMessages,{internalOnly});
  if (started.status !== 'ready') return { status: started.status };
  const { root, config: initialConfig } = started;
  const configurationMatches=()=>internalOnly?sameOwnerBinding(initialConfig,readConfigs(root,sessionId,{allowDisabled:true})):configStillMatches(root,sessionId,initialConfig);
  const runStopRequested=()=>internalOnly?internalStopRequested():stopPresent(root);
  const moodProfile=eventFixtureRoot?path.resolve(eventFixtureRoot):root;
  const internalRuntimeStartedAt=internalOnly?clock():null;
  const internalOwner=readInternalEventsOwnership(root,sessionId);
  const ownsDeferredTask=personalTaskOwner(internalOnly,internalOwner);
  const ownsInternalEvents=process.env.COMPANION_ACTOR_PROTOCOL==='2'
    &&(eventFixtureRoot?root.startsWith(moodProfile+path.sep)||root===moodProfile:path.basename(path.dirname(root))!=='private-routes')
    &&(internalOnly?internalOwner==='personal_runtime':internalOwner!=='personal_runtime'&&internalOwner!=='invalid');
  const ruleScript=path.join(path.dirname(fileURLToPath(import.meta.url)),'companion_daily_rule_model.py');
  const visionScript=path.join(path.dirname(ruleScript),'companion_appearance_vision.py');
  if(!internalOnly&&transportFactory===createProductionTransport&&isolatedQqProfile(root))return {status:'isolated_transport_required'};
  function heartbeatEnabled(){
    if(process.env.COMPANION_ACTOR_PROTOCOL!=='2')return false;
    try{
      const file=path.join(root,'config.json'),st=fs.lstatSync(file);
      if(!st.isFile()||st.isSymbolicLink()||st.size>65536)return false;
      const config=JSON.parse(fs.readFileSync(file,'utf8').replace(/^\uFEFF/,''));
      return config.heartbeat_enabled===true&&config.enabled===true&&config.thread_id===sessionId;
    }catch{return false;}
  }
  const heartbeatOptIn=heartbeatEnabled();
  let internalHeartbeatControl={enabled:!internalOnly||heartbeatOptIn,paused:false};
  let nextInternalHeartbeatControlCheck=0;
  async function refreshInternalHeartbeatControl(){
    if(!internalOnly)return internalHeartbeatControl;
    try{const state=await heartbeatRuntimeFn(root,sessionId,'status',[]);
      internalHeartbeatControl={enabled:state?.enabled===true,paused:state?.paused===true};}
    catch{internalHeartbeatControl={enabled:false,paused:true};}
    nextInternalHeartbeatControlCheck=clock()+30_000;
    return internalHeartbeatControl;
  }
  const personalInternalActive=()=>ownsInternalEvents
    &&(!internalOnly||heartbeatEnabled()&&internalHeartbeatControl.enabled&&!internalHeartbeatControl.paused);
  const moodActive=()=>personalInternalActive()&&dailyMoodEnabled(moodProfile);
  const diaryRuntimeEnabled=ownsInternalEvents&&(typeof diaryRunnerFactory==='function'||transportFactory===createProductionTransport);
  const diaryActive=()=>diaryRuntimeEnabled&&personalInternalActive()&&!stopping&&!runStopRequested()
    &&(!internalOnly||!internalStopRequested())&&configurationMatches();
  const heartbeatStartedAt=clock();
  let nextHeartbeatAt=heartbeatStartedAt+60_000;
  let heartbeatEvent=null;
  let effectiveHeartbeatSettings=null;
  let moodHeartbeatObservedAt=-Infinity;
  let moodHeartbeatNextSlot;
  function observeHeartbeat(reason, fields={}){
    try{
      durableJson(path.join(root,'qq-worker-state','heartbeat-observation.json'),{
        schema:'nai-heartbeat-observation-v1',pid:process.pid,observed_at:new Date(clock()).toISOString(),
        next_check_at:new Date(nextHeartbeatAt).toISOString(),reason,event:heartbeatEvent,
        effective_settings:effectiveHeartbeatSettings,...fields});
    }catch{ /* Scheduling must continue when diagnostics are unavailable. */ }
  }
  async function heartbeatAllowed(eventId){
    if(!heartbeatEnabled()||!HEARTBEAT_ID.test(eventId??''))return false;
    try{return (await heartbeatRuntimeFn(root,sessionId,'delivery-check',['--event-id',eventId])).allowed===true;}
    catch{return false;}
  }
  async function moodSendAllowed(){
    if(!heartbeatEnabled()||stopping||runStopRequested()||internalOnly&&internalStopRequested()||!configurationMatches())return false;
    try{
      const settings=JSON.parse(fs.readFileSync(path.join(root,'config.json'),'utf8').replace(/^\uFEFF/,''));
      const hour=Number(new Intl.DateTimeFormat('en',{timeZone:settings.timezone,hour:'numeric',hourCycle:'h23'}).format(new Date(clock())));
      if(!Number.isInteger(hour)||hour<settings.quiet_end_hour||hour>=settings.quiet_start_hour)return false;
      const state=await heartbeatRuntimeFn(root,sessionId,'status',[]);
      return state?.enabled===true&&state.paused===false&&Number.isInteger(state.used)&&state.used<state.daily_limit;
    }catch{return false;}
  }
  async function authorizeMoodSend(eventId){
    if(!await moodSendAllowed())return false;
    try{return (await heartbeatRuntimeFn(root,sessionId,'claim',['--event-id',eventId])).claimed===true;}
    catch{return false;}
  }
  function autonomousTargets(){
    if(!moodActive())return null;
    try{
      const file=path.join(moodProfile,'autonomous-drawing.json'),stat=fs.lstatSync(file);
      if(!stat.isFile()||stat.isSymbolicLink()||stat.size>16384)return null;
      const config=JSON.parse(fs.readFileSync(file,'utf8').replace(/^\uFEFF/,''));
      const {bot_qq:botId,master_qq:peerId}=initialConfig.qq;
      if(config.schema!==1||config.enabled!==true||config.bot_qq!==botId||config.master_qq!==peerId)return null;
      const qzone={kind:'qzone',botId};
      const settings=config.qzone;
      if(settings?.enabled===true&&typeof settings.authorization_ref==='string'&&settings.authorization_ref.trim()
          &&[1,4,16,64,128].includes(settings.visibility)){
        const selected=settings.target_uins;
        const listVisibility=[16,128].includes(settings.visibility);
        if(!listVisibility||Array.isArray(selected)&&selected.length>0&&selected.length<=50
            &&selected.every(value=>typeof value==='string'&&/^[1-9]\d{4,14}$/.test(value))){
          qzone.visibility=settings.visibility;
          if(listVisibility)qzone.targetUins=[...new Set(selected)].sort();
        }
      }
      return [{kind:'private',botId,peerId},qzone];
    }catch{return null;}
  }
  const episodeFinalizer=createEpisodeFinalizer({root,sessionId,enabled:characterExecutionFinalizerEnabled(root),finalize:finalizeEpisode,
    maintain:args=>maintainEpisodeArchive({...args,surface:'owner'})});
  const learning=createLearningAdapter({root,sessionId,kind:'private',conversationId:initialConfig.qq.master_qq,
    botId:initialConfig.qq.bot_qq,pythonExecutable:PYTHON});
  const learningPromises=new Map();
  const drawingPlugin=taskRunners===null&&privateDrawingAuthorized(initialConfig)
    ?await loadCapabilityPlugin(root,'nai-drawing'):null;
  const resolvedTaskRunners={...(taskRunners??drawingPlugin?.capabilities??{})};
  const ownerRepairEnabled=isPrimaryRepairRoute(root);
  const codexFixture=eventFixtureRoot!==null&&isolatedQqProfile(root)&&typeof taskRunners?.codex_engineering==='function';
  let codexEnabledSince=codexFixture?0:null;
  if(ownerRepairEnabled||codexFixture)try{
    const activationFile=path.join(root,'qq-worker-state','codex-intake-enabled.json');
    const st=fs.lstatSync(activationFile);
    if(st.isFile()&&!st.isSymbolicLink()&&st.size<4096){
      const activation=JSON.parse(fs.readFileSync(activationFile,'utf8'));
      const instant=Date.parse(activation.enabledSince);
      if(activation.schema==='nai-codex-intake-activation-v1'&&Number.isFinite(instant))codexEnabledSince=instant;
    }
  }catch{}
  const ownerCodexEnabled=codexEnabledSince!==null&&(ownerRepairEnabled||codexFixture);
  if(ownerCodexEnabled&&!resolvedTaskRunners.codex_engineering)
    resolvedTaskRunners.codex_engineering=createCodexRunner({root,sessionId,peerId:initialConfig.qq.master_qq,
      botId:initialConfig.qq.bot_qq,projectRoot:path.resolve(PACKAGE_DIR,'../..')});
  let codexIntake=null;
  const codexResultDelivery=ownerCodexEnabled?createCodexResultDelivery({sessionId,peerId:initialConfig.qq.master_qq,
    botId:initialConfig.qq.bot_qq,current:()=>!stopping&&!runStopRequested()&&configurationMatches(),
    send:({text,deliveryId})=>sendReply(root,sessionId,`qq-codex-result-${deliveryId}`,text,
      ()=>!stopping&&!runStopRequested()&&configurationMatches(),null,qqSend)}):null;
  if(ownerRepairEnabled&&!resolvedTaskRunners.engineering_repair)
    resolvedTaskRunners.engineering_repair=createRepairRunner({root,sessionId,peerId:initialConfig.qq.master_qq,botId:initialConfig.qq.bot_qq});
  const heartbeatExploration={web_explore:'web',bili_explore:'bili',web_explore_fresh:'web',bili_explore_fresh:'bili'};
  async function runHeartbeatExploration(kind,args,fresh){
    const source=args.task.input?.sourceTaskRef??'';
    const permitted=source.startsWith('mood-dice:')?moodActive():await heartbeatAllowed(source.slice(10));
    if(!permitted)return {kind:'text',text:'探索时段已结束。'};
    const intent=enablePersonalActivity&&isPersonalTask(args.task)&&typeof args.task.input.request==='string'
      ?Array.from(args.task.input.request).slice(0,400).join(''):null;
    return heartbeatExploreFn(root,['--heartbeat-action',kind,...(fresh?['--heartbeat-fresh']:[]),
      ...(intent?['--intent',intent]:[])],300_000).then(value=>{
      const safeStatus=typeof value?.status==='string'&&/^[a-z_]{1,40}$/.test(value.status)?value.status:'unavailable';
      const safeReason=typeof value?.reason==='string'&&/^[a-z_]{1,60}$/.test(value.reason)?value.reason:null;
      const experienceId=value?.experience_id??value?.id;
      const experience=typeof experienceId==='string'&&/^nai-explore-[a-f0-9]{32}$/.test(experienceId)?experienceId:null;
      const considered=Number.isSafeInteger(value?.interest_revision_considered)&&value.interest_revision_considered>0
        ?value.interest_revision_considered:null;
      const used=considered!==null&&value?.interest_revision_used===considered?considered:null;
      return {kind:'text',text:JSON.stringify({exploration:kind,status:safeStatus,...(safeReason?{reason:safeReason}:{}),
        ...(experience?{experience_id:experience}:{}),
        ...(considered!==null?{interest_revision_considered:considered}:{}),
        ...(used!==null?{interest_revision_used:used}:{}),
        ...(typeof value?.result_verified==='boolean'?{result_verified:value.result_verified}:{}),
        ...Object.fromEntries(['summary','source','source_sha256','source_fact_excerpt','feeling','follow_up_interest','understanding','remaining_unknown'].flatMap(key=>
          typeof value?.[key]==='string'?[[key,Array.from(value[key]).slice(0,key==='source'?1000:400).join('')]]:[]))})};
    });
  }
  const userStopPath = path.join(root, USER_STOP_FILE);
  try {
    const stat = fs.lstatSync(userStopPath);
    if (!stat.isFile() || stat.isSymbolicLink()) return { status: 'user_stop_invalid' };
    const marker = JSON.parse(fs.readFileSync(userStopPath, 'utf8'));
    if (marker.role !== 'qq_private_worker_user_stop' || marker.thread_id !== sessionId
      || marker.route_hash !== routeIdentityHash(sessionId, initialConfig)) return { status: 'user_stop_identity_mismatch' };
    return { status: 'user_stopped' };
  } catch (error) {
    if (error?.code !== 'ENOENT') return { status: 'user_stop_invalid' };
  }
  const store = createStateStore(root, sessionId, initialConfig);
  const semanticSelect=process.env.COMPANION_EXPERIENCE_SEMANTIC==='1'
    ?createLocalSemanticExperienceSelector({pythonExecutable:PYTHON}):null;
  const revisionSelect=semanticSelect?createLocalExperienceRevisionSelector({pythonExecutable:PYTHON}):null;
  const experience=createExperienceRecorder({root,scope:learning.scope,db:store.ledger.db,pythonExecutable:PYTHON,
    onFailure:code=>stderr.write(`QQ_EXPERIENCE_PENDING ${code}\n`),
    semanticSelect,revisionSelect,backfillIndex:true});
  // The designated Desktop Stop hook owns ingress for this scope. The owner
  // worker only gives its existing bounded organizer time to process that queue.
  const desktopExperience=semanticSelect&&initialConfig.personaCoreContext===true&&sessionId==='d3d12778-982b-54a0-87e8-42c0ee60fdd8'
    ?createExperienceRecorder({root,scope:{...learning.scope,kind:'desktop',
      conversationId:'1fea43c5-3f78-5dc6-9a44-0de8fbca288e',botId:'nai'},pythonExecutable:PYTHON,semanticSelect,revisionSelect,backfillIndex:true,
      onFailure:code=>stderr.write(`DESKTOP_EXPERIENCE_PENDING ${code}\n`)})
    :null;
  let experienceCycle=0;
  let applyGrowthMood;
  const growth=growthRuntimeFactory({db:store.ledger.db,root,scope:learning.scope,clock,python:PYTHON,
    applyMood:input=>applyGrowthMood?.(input)});
  function stageExperience(event,plugin){experience.stage(event);growth.stage(event,plugin);}
  store.onPersisted=(key,job)=>{
    try {
      const event=observedChatExperience(job,key,job.status,{db:store.ledger.db,scope:episodeScope},learning.scope);
      experience.stage(event);growth.observeChat(event,job,key,episodeScope);
    }catch{}
  };
  const episodeScope=`private:${sessionId}:${initialConfig.qq.master_qq}:${initialConfig.qq.bot_qq}`;
  const internalEpisodeScope=`private-internal:${sessionId}:${initialConfig.qq.master_qq}:${initialConfig.qq.bot_qq}`;
  const forgottenSources=()=>{
    try{return readForgottenPrivateSources(root,learning.scope,episodeScope);}
    catch{return null;}
  };
  const recentEpisode=({marks=forgottenSources(),...options})=>marks
    ?readEpisodeContext({db:store.ledger.db,scope:episodeScope,limit:6,maxChars:5000,
      allowRecord:marks.active?marks.allowsEpisode:null,...options})
    :{status:'unavailable',messages:[],contextMediaFiles:[]};
  let episodeRecordErrors=0,brainRecordErrors=0;
  const publicBrainCharacter=()=>brainCharacter===undefined?(modelGenerator===generateReply?readBrainPublicCharacter({python:PYTHON}):null):typeof brainCharacter==='function'?brainCharacter():brainCharacter;
  const ownBrainInterests=()=>ownsInternalEvents&&ownerRepairEnabled&&modelGenerator===generateReply?readBrainOwnerInterest(moodProfile,{python:PYTHON}):[];
  const brainOutcome=payload=>{try{return recordBrainOutcome(store.ledger.db,{...payload,scope:{channel:'private',session_id:sessionId,conversation_id:initialConfig.qq.master_qq}});}catch{brainRecordErrors++;return null;}};
  let workerLease;
  try { workerLease = internalOnly
    ? skipInternalOwnerLock?{release:()=>{},deferredRunId:typeof internalDeferredRunId==='string'
        &&/^personal-runtime-[1-9][0-9]*-[a-f0-9-]{32,64}$/.test(internalDeferredRunId)
        ?internalDeferredRunId:`personal-runtime-${process.pid}`}
      :acquireLock(path.join(root,'persona-runtime'),sessionId,{lockName:'owner.lock',role:'nai_personal_runtime_internal_owner'})
    : acquireLock(store.base, sessionId,{internalOwner}); }
  catch (error) { store.ledger.close(); throw error; }
  let transport;
  let unsubscribe = () => {};
  let unsubscribeClose = () => {};
  let transportClosed = false;
  let epoch = 0;
  let stopping = false;
  let characterTasks=null,characterTaskStore=null,codexRecovery=null;
  let stopReason = null;
  let dispatchFailure = null;
  function stopOnDispatchFailure(error) {
    if (!(error instanceof EventDispatchError)) return false;
    dispatchFailure ??= error;
    stopping = true;
    return true;
  }
  function currentCharacterTaskScope(){return {kind:'private',channel:'private',sessionId,privateId:initialConfig.qq.master_qq,
    conversationId:initialConfig.qq.master_qq,peerId:initialConfig.qq.master_qq,botId:initialConfig.qq.bot_qq,
    configVersion:inputHash(JSON.stringify(initialConfig)),enabled:true,paused:!(!stopping&&!runStopRequested()&&configurationMatches()),authorized:true};}
  function getCharacterTasks(){
    if(characterTasks)return characterTasks;
    const file=path.join(store.base,'deferred-tasks.sqlite');
    if(!heartbeatOptIn&&Object.keys(resolvedTaskRunners).length===0&&!fs.existsSync(file))return null;
    const taskEpoch=epoch;
    const current=()=>epoch===taskEpoch&&!stopping&&!runStopRequested()&&configurationMatches();
    const scope=()=>({...currentCharacterTaskScope(),paused:!current()});
    characterTaskStore=new DeferredTaskStore(file);
    if(!internalOnly)reconcilePrivateDeferredOwners(store.base,scope(),characterTaskStore,ownsDeferredTask);
    else if(enablePersonalActivity)recoverPersonalDeferredRunsFromStaleLocks({profileRoot:moodProfile,sessionId,
      scope:scope(),store:characterTaskStore});
    if(ownerCodexEnabled)codexRecovery=recoverCodexTasks({store:characterTaskStore,scope:scope(),
      ownerId:initialConfig.qq.master_qq,readExecution:({taskId})=>readCodexExecution({root,taskId})}).then(report=>{
        for(const taskId of [...report.recoveredTaskIds,...report.waitingOwnerTaskIds])
          eventTurns?.admitResult(characterTaskStore.status(taskId,{scope:scope()}));
        return report;
      }).catch(()=>({status:'recovery_unavailable'}));
    const {drawing,...otherRunners}=resolvedTaskRunners;
    const registry=createCapabilityRegistry({legacyCapabilities:{...otherRunners,...(heartbeatOptIn?Object.fromEntries(Object.entries(heartbeatExploration)
      .map(([name,kind])=>[name,args=>runHeartbeatExploration(kind,args,name.endsWith('_fresh'))])):{}),
      ...(enablePersonalActivity&&ownsInternalEvents?{question_follow:async args=>{
        const plan=parseQuestionFollowRequest(args.task);
        if(!current()||!moodActive()||!growthEnabled(root))return {kind:'outcome',outcome:'refused',
          code:'personal_read_paused',summary:'阅读已暂停，本次未开始。',effect_certainty:'not_started'};
        const value=await runJsonCommand(PYTHON,['-X','utf8','-B',path.join(PACKAGE_DIR,'companion_wake_learning.py'),
          '--root',root,'--profile-root',moodProfile,'--scope',JSON.stringify(learning.scope),
          '--trigger-id',plan.wake_event_id,'--question-id',plan.question_id,
          '--question-revision',String(plan.question_revision),'--summary-only'],300000);
        return {kind:'text',text:JSON.stringify(value)};
      }}:{})}});
    if(drawingPlugin)registry.register(drawingPlugin);
    else if(drawing)registry.register({id:'nai-drawing',version:'1',capabilities:{drawing}});
    let autonomousStore;
    const deliveryStore=()=>autonomousStore??=createAutonomousDeliveryStore(characterTaskStore.db);
    async function deliverAutonomous(task,result,text){
      const {taskId}=task;
      const artifactSha256=task.resultHash;
      const ledger=deliveryStore();
      const binding={taskId,artifactSha256};
      if(!current())throw Error('source_not_current');
      if(ledger.list(taskId).some(row=>row.state==='pending')){
        const targets=autonomousTargets();
        let allowed=false;
        if(targets&&privateDrawingAuthorized(initialConfig)){
          const eventId=task.input.sourceTaskRef;
          try{allowed=(await heartbeatRuntimeFn(root,sessionId,'delivery-check',['--event-id',eventId])).allowed===true;}catch{}
          if(!allowed)allowed=await authorizeMoodSend(eventId);
        }
        if(!allowed||!current())ledger.skipPending({...binding,reason:'mood_outbound_not_allowed'});
        else await Promise.all(targets.map(activeTarget=>ledger.deliver({...binding,targetKind:activeTarget.kind,
          send:async(target,deliveryId)=>{
            const targetCurrent=()=>current()&&targetUnchanged(target,autonomousTargets()?.find(row=>row.kind===target.kind));
            if(!targetCurrent())return {status:'unavailable',reason:'target_binding_changed'};
            let original;
            try{original=characterTaskStore.readResult(taskId,{scope:scope()});}catch{return {status:'unavailable',reason:'artifact_integrity_failed'};}
            if(original.kind!=='file'||original.sha256!==artifactSha256||original.filePath!==result.filePath)
              return {status:'unavailable',reason:'artifact_integrity_failed'};
            if(target.kind==='qzone'){
              if(!target.visibility)return {status:'unavailable',reason:'qzone_audience_not_configured'};
              const provider=await loadCapabilityPlugin(root,'nai-qzone');
              if(!provider)return {status:'unavailable',reason:'qzone_plugin_unavailable'};
              if(task.input.autonomousCreation.qzonePluginVersion!==provider.version)
                return {status:'unavailable',reason:'qzone_plugin_version_changed'};
              if(typeof transport?.request!=='function'||!transport.isConnected())return {status:'unavailable',reason:'qzone_transport_unavailable'};
              let login;
              try{login=await transport.getLoginInfo();}catch{return {status:'unavailable',reason:'qzone_login_unavailable'};}
              if(!targetCurrent())return {status:'unavailable',reason:'target_binding_changed'};
              if(capabilityPluginStatus(root,'nai-qzone')!=='enabled')return {status:'unavailable',reason:'qzone_plugin_unavailable'};
              if(String(login?.user_id)!==target.botId)return {status:'unavailable',reason:'qzone_account_mismatch'};
              const request=Object.assign((action,params)=>transport.request(action,params),{botId:String(login.user_id)});
              return provider.capabilities['qzone-publish']({request,target,text,imagePath:original.filePath});
            }
            const receipt=await sendReply(root,sessionId,`qq-autonomous-${deliveryId}`,text,targetCurrent,
              {filePath:original.filePath,sha256:original.sha256},qqSend);
            if(receipt?.status==='accepted'&&receipt.receiptId)
              return {status:'accepted',receipt:{messageId:String(receipt.receiptId)}};
            if(receipt?.send_state==='not_started')return {status:'unavailable',reason:receipt.safe_reason??'private_send_not_started'};
            return receipt?.status==='rejected'||receipt?.status==='refused'
              ?{status:'rejected',reason:'private_send_rejected'}:{status:'unknown',reason:'private_receipt_unconfirmed'};
          }})));
      }
      const deliveries=ledger.list(taskId);
      const primary=deliveries.find(row=>row.targetKind==='private');
      const statuses=Object.fromEntries(deliveries.map(row=>[row.targetKind,{status:row.state,reason:row.reason}]));
      if(primary?.state==='accepted')return {status:'accepted',send_state:'accepted',receiptId:primary.receipt.messageId,deliveries:statuses};
      if(primary?.state==='unknown')return {status:'unknown',send_state:'unconfirmed',deliveries:statuses};
      return {status:'rejected',send_state:'rejected',reason:primary?.reason??'private_send_not_started',deliveries:statuses};
    }
    characterTasks=createCharacterTaskRuntime({store:characterTaskStore,scope,ownsTask:ownsDeferredTask,current:()=>current()&&(ownerRepairEnabled||heartbeatOptIn||taskRunners!==null||privateDrawingAuthorized(initialConfig)),
      registry,allowCapability:id=>capabilityPluginStatus(root,id)==='enabled',onResultReady:task=>{
        if(ownsDeferredTask(task))try{eventTurns?.admitResult(task);}catch(error){if(!stopOnDispatchFailure(error))throw error;}
      },
      runId:workerLease.deferredRunId,
      resumeDelivery:async({task,result,deliveryId})=>{
        if(task.input?.autonomousCreation?.kind!=='mood_drawing')return null;
        const ledger=deliveryStore();
        const approval=ledger.approved(task.taskId);
        if(!approval){
          if(!task.deliverySendStarted)return null;
          ledger.skipPending({taskId:task.taskId,artifactSha256:task.resultHash,reason:'interrupted_before_approval'});
          return {status:'rejected',role_consumed:false};
        }
        if(result.kind!=='file'||approval.artifactSha256!==task.resultHash){
          deliveryStore().skipPending({taskId:task.taskId,artifactSha256:task.resultHash,reason:'artifact_integrity_failed'});
          return {status:'rejected',role_consumed:true};
        }
        const receipt=await deliverAutonomous(task,result,approval.text);
        const actionId=task.deliveryActionId;
        if(actionId)characterTaskStore.recordDeliverySend(task.taskId,{scope:scope(),deliveryId,actionId,
          sendState:receipt.send_state,receiptId:receipt.receiptId??null,reason:receipt.reason??null});
        return {...receipt,role_consumed:true};
      },
      decide:async args=>{
       if(args.task.input?.capability==='codex_engineering')return codexResultDelivery
         ?codexResultDelivery(args):{status:'refused',role_consumed:false};
       const input=args.task.input??{};
       const personal=enablePersonalActivity&&isPersonalTask(args.task);
       const personalSelf=personal&&ownsInternalEvents&&(wakeSelfReader||modelGenerator===generateReply)
         ?(wakeSelfReader??readBrainOwnerWakeSelf)(moodProfile,{...learning.scope},{python:PYTHON,situation:'personal activity result'}):null;
       const autonomous=input.autonomousCreation?.kind==='mood_drawing';
       const artifactBinding={taskId:args.task.taskId,artifactSha256:args.resultHash};
       if(autonomous){
         deliveryStore().bind({...artifactBinding,targets:input.autonomousCreation.targets});
         if(args.result.kind!=='file')deliveryStore().skipPending({...artifactBinding,reason:'artwork_unavailable'});
       }
       const heartbeatId=typeof input.sourceTaskRef==='string'&&input.sourceTaskRef.startsWith('heartbeat:')?input.sourceTaskRef.slice(10):null;
       if(heartbeatId&&(!current()||!await heartbeatAllowed(heartbeatId)))return {status:'silent'};
       const choices=input.capability==='heartbeat'&&Array.isArray(input.exploration)
         ?input.exploration.filter(name=>Object.hasOwn(heartbeatExploration,name)):[];
       const pastMethods=autonomous?[]:await recallTaskMethod(learning,args.task);
       const receipt=await processCharacterTaskResult({publicCharacter:publicBrainCharacter(),recordBrainOutcome:brainOutcome,delivery:args,
        personalActivityResult:personal,personalNextCapabilities:personal?characterTasks.availableTasks:[],
        deferredDelivery:personal&&internalOnly,
        scene:{channel:'private',session_id:sessionId,peer_id:initialConfig.qq.master_qq,own_interests:ownBrainInterests(),
        ...(personalSelf?{wake_self:{...personalSelf,personal_tasks:personalTaskSnapshot(characterTaskStore,store.ledger.db,scope())}}:{}),
        ...(personal?{personal_activity_result:{event_id:input.sourceTaskRef,task_id:args.task.taskId,
          result_id:args.task.resultId,result_hash:args.resultHash,summary:personalResultSummary(args.result)},
          personal_sharing:'结果由奈本人先阅读。是否向QQ分享另作选择；当前通道仅可暂存文字，本地图片不自动外发。'}:{}),
        ...(pastMethods.length?{own_prior_tool_experiences:pastMethods}:{}),
        messages:recentEpisode({currentSourceId:`task-result:${args.task.taskId}`}).messages,
        tasks:recentCharacterTaskSnapshot({store:characterTaskStore,scope:scope(),limit:5})},current,
        recordEpisodeMessage:message=>recordEpisodeMessage({db:store.ledger.db,scope:episodeScope,...message}),
        onEpisodeRecordError:()=>{episodeRecordErrors++;},
        ...(heartbeatId&&choices.length?{heartbeatActions:{availableTasks:choices,start:async args=>{
          if(!current()||!await heartbeatAllowed(heartbeatId))return {status:'refused'};
          return characterTasks.start({capability:args.capability,request:args.request,sourceTaskRef:input.sourceTaskRef,actionId:args.actionId});
        }}}:{}),
        verifyRun:(taskRef,runId)=>{try{return !!store.ledger.db.prepare("SELECT 1 FROM visible_agent_runs WHERE source='qq_private' AND route='owner' AND task_ref=? AND run_id=? AND status='running'").get(taskRef,runId);}catch{return false;}},
        generate:({messages,agentTaskRef,actions,taskResultImage})=>modelGenerator(root,sessionId,messages.at(-1).content,messages.slice(0,-1),'not_attempted',agentTaskRef,actions,
          {...(taskResultImage?{taskResultImage}:{}),...(autonomous?{publicCreation:true}:{})}),
        sendResult:async(text,result,actionId)=>{
          if(personal&&internalOnly){
            if(result.kind==='file')return {status:'refused',send_state:'not_started',reason:'personal_artifact_local_only'};
            const event=readPersonalWakeEvent(input.sourceTaskRef);
            if(!event)return {status:'refused',send_state:'not_started',reason:'personal_event_unverified'};
            return queuePersonalReply({sessionId,peerId:initialConfig.qq.master_qq,event,
              eventId:input.sourceTaskRef,actionId,text,clock,canSend:await moodSendAllowed(),outbox:getPersonalOutbox()});
          }
          if(autonomous){
            if(result.kind!=='file')return {status:'rejected',send_state:'not_started',reason:'artwork_unavailable'};
            deliveryStore().approve({...artifactBinding,text});
            return deliverAutonomous(args.task,result,text);
          }
          if(heartbeatId&&(!current()||queue.length||pendingTasks.size||!await heartbeatAllowed(heartbeatId)
              ||queue.length||pendingTasks.size))return {status:'rejected',send_state:'not_started',reason:'heartbeat_no_longer_allowed'};
          const eventId=actionId?`qq-task-result-action-${actionId}`:`qq-task-result-${args.task.taskId}`;
          if(typeof input.sourceTaskRef==='string'&&input.sourceTaskRef.startsWith('mood-dice:')
              &&!await authorizeMoodSend(input.sourceTaskRef))
            return {status:'rejected',send_state:'not_started',reason:'mood_outbound_not_allowed'};
          if(result?.kind==='file'){
            if(!current()||!privateDrawingAuthorized(initialConfig))return {status:'rejected'};
            const artifact={filePath:result.filePath,sha256:result.sha256};
            return taskResultSender
              ?taskResultSender({sessionId,peerId:initialConfig.qq.master_qq,text,result,actionId})
              :sendReply(root,sessionId,eventId,text,current,artifact,qqSend);
          }
          // Text/outcome results are summarized by the role and travel as role text only.
          return sendReply(root,sessionId,eventId,text,current,null,qqSend);
        }});
       if(autonomous&&receipt.role_consumed&&!deliveryStore().approved(args.task.taskId))
         deliveryStore().skipPending({...artifactBinding,reason:'role_did_not_publish'});
       return receipt;
      },
      onSettled:async(task,final,receipt)=>{
        try {stageExperience(observedTaskExperience(task,receipt),task.input?.capabilityPlugin);}catch{}
        const taskSource=task.input?.sourceTaskRef;
        if(heartbeatEvent&&taskSource===`heartbeat:${heartbeatEvent.event_id}`){
          heartbeatEvent={...heartbeatEvent,receipt:{
            event_id:heartbeatEvent.event_id,turn_closed:receipt?.turn_closed===true,
            ...(receipt?.generation_error?{generation_error:true}:{}),
            ...(final?.receiptState==='UNKNOWN'?{status:'unknown'}:{}),
            actions:(Array.isArray(receipt?.actions)?receipt.actions:[]).map(row=>({kind:row.kind,status:row.status,action_id:row.action_id}))
          }};
          observeHeartbeat('result_observed');
        }
        if(!['SUCCEEDED','SILENT','UNKNOWN','REJECTED'].includes(final?.receiptState))return;
        if(receipt?.agent_run_id&&Array.isArray(receipt.actions))for(const row of receipt.actions){
          const stage=row.kind==='close'?'silent':row.kind==='reply'&&row.status==='accepted'?'send_accepted':
            row.kind==='reply'&&row.status==='unknown'?'send_unknown':row.kind==='reply'&&row.status==='refused'?'send_rejected':null;
          if(stage!==null||row.kind==='start_task')await visibleDelivery({root,sessionId,taskRef:`task.${task.taskId}`,runId:receipt.agent_run_id,stage,
            ...(row.action_id?{actionId:row.action_id,actionKind:row.kind,actionStatus:row.status,receiptId:row.receipt_id??null,turnClosed:receipt.turn_closed===true}:{})});
        }
        if(receipt?.turn_closed===true&&safeAgentRunId(receipt.agent_run_id))void episodeFinalizer.request(receipt.agent_run_id);
      }});
    return characterTasks;
  }
  async function scheduleHeartbeat(){
    if(!heartbeatEnabled()){
      effectiveHeartbeatSettings=null;
      return observeHeartbeat('disabled');
    }
    if(stopping||intakeClosed)return observeHeartbeat('intake_closed');
    if(queue.length||pendingTasks.size)return observeHeartbeat('inbound_pending');
    const runtime=getCharacterTasks();
    if(!runtime||runtime.busy)return observeHeartbeat(runtime?'role_busy':'role_runtime_unavailable');
    let lastActivity=new Date(heartbeatStartedAt).toISOString();
    try{
      const active=store.ledger.db.prepare("SELECT 1 FROM visible_agent_runs WHERE source='qq_private' AND route='owner' AND status IN ('running','queued') LIMIT 1").get();
      if(active)return observeHeartbeat('active_role_run');
    }catch{}
    try{
      const latest=store.ledger.db.prepare("SELECT recorded_at FROM conversation_records WHERE scope_key=? AND role='user' AND sender_id=? ORDER BY recorded_at DESC LIMIT 1")
        .get(episodeScope,initialConfig.qq.master_qq)?.recorded_at;
      if(typeof latest==='string'&&Number.isFinite(Date.parse(latest)))lastActivity=latest;
    }catch{}
    const claim=await heartbeatRuntimeFn(root,sessionId,'heartbeat-claim',['--last-activity',lastActivity]);
    effectiveHeartbeatSettings=claim?.effective_settings
      ?{...claim.effective_settings,observed_at:new Date(clock()).toISOString()}:null;
    if(claim?.claimed!==true||!HEARTBEAT_ID.test(claim.event_id??'')){
      const reason=typeof claim?.reason==='string'&&/^[a-z_]{1,50}$/.test(claim.reason)?claim.reason:'claim_unavailable';
      const eligibleAfter=typeof claim?.eligible_after==='string'&&Number.isFinite(Date.parse(claim.eligible_after))
        ?claim.eligible_after:null;
      return observeHeartbeat(reason,eligibleAfter?{eligible_after:eligibleAfter}:{});
    }
    heartbeatEvent={event_id:claim.event_id,claimed:true};
    if(queue.length||pendingTasks.size||runtime.busy||stopping)return observeHeartbeat('became_busy');
    let availability={};
    try{availability=await heartbeatExploreFn(root,['--heartbeat-status'],5000);}catch{}
    if(queue.length||pendingTasks.size||runtime.busy||stopping)return observeHeartbeat('became_busy');
    if(!await heartbeatAllowed(claim.event_id))return observeHeartbeat('claim_no_longer_allowed');
    const scope=currentCharacterTaskScope();
    if(scope.paused)return observeHeartbeat('paused');
    const input={capability:'heartbeat',sourceTaskRef:`heartbeat:${claim.event_id}`,
      exploration:Object.keys(heartbeatExploration).filter(name=>availability?.[heartbeatExploration[name]]===true)};
    const queued=characterTaskStore.enqueue({scope,requestId:claim.event_id,input,inputHash:deferredInputHash(input)});
    if(queued.status!=='enqueued')return observeHeartbeat('queue_not_enqueued');
    heartbeatEvent={...heartbeatEvent,queued:true};
    observeHeartbeat('queued');
    const task=characterTaskStore.claim(queued.task.taskId,{scope,runId:`heartbeat-${process.pid}`}).task;
    const completed=characterTaskStore.complete(task.taskId,{scope,claimId:task.claimId,resultId:task.taskId,
      result:{kind:'text',text:'定时空闲判断机会'}});
    eventTurns?.admitResult(completed.task);
  }
  async function runMoodWake(event,state){
    const active=()=>!stopping&&!runStopRequested()&&(!internalOnly||!internalStopRequested())&&configurationMatches()&&moodActive();
    if(!active())return {executionState:'wake_disabled',sendState:'not_started'};
    // Internal work owns a separate bounded child; it does not spend a QQ send
    // slot or monopolize this worker's incoming-message dispatcher.
    let internalLearning={status:'disabled'};
    try{
      const settings=JSON.parse(fs.readFileSync(path.join(root,'config.json'),'utf8').replace(/^\uFEFF/,''));
      if(!enablePersonalActivity&&wakeLearningRunner&&growthEnabled(root)&&settings.daily_learning_enabled!==false){
        const prior=wakeLearningRunner.snapshot();
        internalLearning=dailyLearningRunner?.busy()
          ?{...prior,status:'waiting',reason:'daily_read_in_progress'}
          :{...wakeLearningRunner.start({wakeId:event.eventId}),previous:prior};
      }
    }catch{internalLearning={status:'unavailable'};}
    const recent=recentEpisode({});
    const recentMessages=recent.status==='ok'?recent.messages:[];
    const focus=internalLearning.previous?.result?.question??recentMessages.at(-1)?.content??'未完成的事';
    let wakeGrowth={items:[]};
    try{wakeGrowth=await growth.context(String(focus).slice(0,500),initialConfig.qq.master_qq,`wake:${event.eventId}`);}catch{}
    const scope=currentCharacterTaskScope();
    const taskRef=event.diceId;
    const wakeSelf=ownsInternalEvents&&(wakeSelfReader||ownerRepairEnabled&&modelGenerator===generateReply)
      ?(wakeSelfReader??readBrainOwnerWakeSelf)(moodProfile,{...scope,personaId:'wakaba_mutsumi'},{python:PYTHON,situation:'personal mood wake'})
      :null;
    const sendAllowed=await moodSendAllowed();
    let availability={};
    try{availability=await heartbeatExploreFn(root,['--heartbeat-status'],5000);}catch{}
    const choices=Object.keys(heartbeatExploration).filter(name=>availability[heartbeatExploration[name]]===true);
    if(enablePersonalActivity&&wakeSelf?.questions?.items?.some(row=>['open','partial'].includes(row.state))
        &&growthEnabled(root))choices.push('question_follow');
    const targets=autonomousTargets();
    const canDraw=targets&&privateDrawingAuthorized(initialConfig)&&getCharacterTasks()?.availableTasks.includes('drawing');
    const qzoneProvider=canDraw&&targets.some(target=>target.kind==='qzone'&&target.visibility)
      ?await loadCapabilityPlugin(root,'nai-qzone'):null;
    if(canDraw)choices.push('drawing');
    const receipt=await processCharacterTaskResult({
      publicCharacter:publicBrainCharacter(),recordBrainOutcome:brainOutcome,
      delivery:{task:{taskId:taskRef,input:{capability:'heartbeat',sourceTaskRef:event.eventId}},
        eventId:event.eventId,requestId:event.eventId,sessionId,conversationKind:'private',conversationId:scope.conversationId,
        result:{kind:'text',text:'今日规则选中的主动机会'}},
      scene:{channel:'private',session_id:sessionId,peer_id:scope.conversationId,own_interests:ownBrainInterests(),messages:recentMessages,
        ...(wakeSelf?{wake_self:{...wakeSelf,personal_tasks:personalTaskSnapshot(characterTaskStore,store.ledger.db,scope)}}:{}),
        internal_learning:internalLearning,...(wakeGrowth.items.length?{own_growth:wakeGrowth.items}:{}),
        ...(sendAllowed?{}:{outbound_guidance:internalOnly?'主动表达可暂存到QQ待发送项；本进程不连接QQ，只做内部选择。':'当前没有外发机会。可以思考或安静收尾。'})},
      enableWakeSelfActivity:enablePersonalActivity,
      retainWakeHistory:true,wakeContext:{point:event.point,reason:event.outcome,local_date:event.localDate,before:event.beforeMood,after:event.afterMood,
        current:state?.currentMood??event.afterMood,can_send:sendAllowed},current:active,
      ...(choices.length?{heartbeatActions:{availableTasks:choices,start:args=>{
        if(!active())return {status:'refused'};
        let request=args.request;
        if(args.capability==='question_follow'){
          try{request=questionFollowRequest({wakePlan:args.wakePlan,wakeSelf,eventId:event.eventId});}
          catch{return {status:'refused',reason:'question_selection_unverified'};}
        }else if(enablePersonalActivity&&Object.hasOwn(heartbeatExploration,args.capability)){
          request=typeof args.wakePlan?.focus==='string'?args.wakePlan.focus:args.request;
        }
        return getCharacterTasks()?.start({capability:args.capability,request,sourceTaskRef:event.eventId,actionId:args.actionId,
          ...(args.capability==='drawing'?{drawingIntent:'new',autonomousCreation:{kind:'mood_drawing',source:'original_only',targets,
            qzonePluginVersion:qzoneProvider?.version??null}}:{})});
      }}}:{}),
      verifyRun:(ref,runId)=>{try{return !!store.ledger.db.prepare("SELECT 1 FROM visible_agent_runs WHERE source='qq_private' AND route='owner' AND task_ref=? AND run_id=? AND status='running'").get(ref,runId);}catch{return false;}},
      generate:({messages,agentTaskRef,actions})=>modelGenerator(root,sessionId,messages.at(-1).content,[],'not_attempted',agentTaskRef,actions,
        canDraw?{publicCreation:true}:{}),
      deferredDelivery:internalOnly,
      sendResult:async(text,_result,actionId)=>{
        if(internalOnly)return queuePersonalReply({root,sessionId,peerId:initialConfig.qq.master_qq,event,eventId:event.eventId,actionId,text,clock,
          canSend:sendAllowed,outbox:getPersonalOutbox()});
        if(!sendAllowed||!await authorizeMoodSend(event.eventId))return {status:'rejected',send_state:'not_started',reason:'mood_outbound_not_allowed'};
        return sendReply(root,sessionId,`qq-mood-${actionId??event.eventId}`,text,active,null,qqSend);
      }});
    const runId=safeAgentRunId(receipt.agent_run_id);
    const sendState=internalOnly?'not_started':receipt.status==='accepted'?'accepted':receipt.status==='unknown'?'unknown':receipt.status==='refused'?'rejected':'not_started';
    return {executionState:receipt.role_consumed?'completed':'wake_interrupted',sendState,receiptId:receipt.receiptId??null,runId};
  }
  async function recognizeAppearance(input){
    const plugin=await loadCapabilityPlugin(moodProfile,'nai-vision');
    let receipt;
    if(plugin)try{receipt=await plugin.capabilities['appearance-recognition'](input);}catch{}
    if(!receipt?.accepted&&receipt?.status!=='stale'){
      interruptAppearance(path.dirname(path.dirname(input.root)),{
        current_asset_id:input.asset_id,version:input.version,recognition:{request_id:input.request_id}},input.task_id);
    }
    return receipt??{status:plugin?'recognition_unavailable':'recognition_disabled'};
  }
  function interruptAppearance(profile,state,taskId){
    const input={operation:'interrupt',root:personaAppearanceRoot(profile),asset_id:state.current_asset_id,
      version:state.version,request_id:state.recognition.request_id,task_id:taskId};
    spawnSync(PYTHON,['-X','utf8','-B',visionScript],{input:JSON.stringify(input),windowsHide:true,stdio:['pipe','ignore','ignore'],timeout:5000});
  }
  let receivedMessages = 0;
  let durableMessages = 0;
  let processedMessages = 0;
  let apiAcceptedMessages = 0;
  let duplicateMessages = 0;
  let conflictingMessages = 0;
  let rejectedMessages = 0;
  let storageRejectedMessages = 0;
  let ignoredAfterLimit = 0;
  let storageBlocked = false;
  let intakeClosed = false;
  let queue = [];
  const scheduledKeys = new Set();
  const controlPromises = new Map();
  let chain = Promise.resolve();
  let eventTurns,internalTurns;
  let personalOutboxDb=null,personalOutbox=null;
  function getPersonalOutbox(){
    if(personalOutbox)return personalOutbox;
    const state=store.base,file=path.join(state,'companion-events.sqlite');
    const dirStat=fs.lstatSync(state);
    if(!dirStat.isDirectory()||dirStat.isSymbolicLink()||fs.realpathSync(state)!==state)throw new PrivateWorkerError('state_unavailable');
    try{const st=fs.lstatSync(file);if(st.isSymbolicLink()||!st.isFile()||fs.realpathSync(file)!==file)throw new Error('unsafe');}catch(error){if(error?.code!=='ENOENT')throw new PrivateWorkerError('state_unavailable');}
    personalOutboxDb=new DatabaseSync(file);personalOutboxDb.exec('PRAGMA busy_timeout=5000');
    personalOutbox=createCompanionPersonalRuntimeOutbox(personalOutboxDb);return personalOutbox;
  }
  function readPersonalWakeEvent(eventId){
    let db;
    try{
      db=new DatabaseSync(path.join(moodProfile,'qq-worker-state','companion-events.sqlite'),{readOnly:true});
      const row=db.prepare(`SELECT d.local_date,d.slot_id FROM companion_mood_dice d
        JOIN companion_event_fifo e ON e.event_id=d.event_id WHERE d.event_id=? AND d.persona_id='nai'
        AND e.kind='mood_wake' AND e.scope=?`).get(eventId,internalEpisodeScope);
      return row?{localDate:row.local_date,slotId:row.slot_id}:null;
    }catch{return null;}finally{db?.close();}
  }
  function queuePersonalReply({sessionId:scopeSession,peerId,event,eventId,actionId,text,clock:now,canSend,outbox}){
    if(!canSend)return {status:'refused',send_state:'not_started',reason:'mood_outbound_not_allowed'};
    const localDate=event?.localDate;
    if(!/^[0-9]{4}-[0-9]{2}-[0-9]{2}$/.test(localDate??'')||typeof text!=='string'||!text.trim())
      return {status:'refused',send_state:'not_started',reason:'outbox_binding_unavailable'};
    const midnight=Date.parse(`${localDate}T00:00:00+08:00`);
    if(!Number.isFinite(midnight))return {status:'refused',send_state:'not_started',reason:'outbox_binding_unavailable'};
    const expiresAt=midnight+86_400_000;
    if(expiresAt<=now())return {status:'refused',send_state:'not_started',reason:'outbox_slot_expired'};
    const row=outbox.enqueue({eventId,actionId:typeof actionId==='string'?actionId:'wake-reply',
      sessionId:scopeSession,peerId,slotId:event.slotId??eventId,expiresAt,text,createdAt:now()});
    return {status:'queued',send_state:'not_started',outbox_id:row.id};
  }
  async function drainPersonalRuntimeOutbox(){
    if(internalOnly||internalOwner!=='personal_runtime'||!transport?.isConnected?.())return;
    let outbox;try{outbox=getPersonalOutbox();}catch{return;}
    const instant=clock();
    for(const expired of outbox.listExpired({now:instant,limit:20}))outbox.expire(expired.id,instant);
    for(const item of outbox.listPending({now:instant,limit:10})){
      if(item.sessionId!==sessionId||item.peerId!==initialConfig.qq.master_qq)continue;
      if(!await moodSendAllowed())return;
      const begun=outbox.beginAttempt(item.id,clock());
      if(!begun.started)continue;
      if(!await authorizeMoodSend(item.eventId)){
        outbox.settle(item.id,{state:'rejected',reason:'mood_authorization_changed',at:clock()});continue;
      }
      let allowed=false;
      try{allowed=(await heartbeatRuntimeFn(root,sessionId,'delivery-check',['--event-id',item.eventId])).allowed===true;}catch{}
      if(!allowed||!configurationMatches()||runStopRequested()||!transport?.isConnected?.()){
        outbox.settle(item.id,{state:'rejected',reason:'mood_delivery_no_longer_allowed',at:clock()});continue;
      }
      let result;
      try{result=await sendReply(root,sessionId,`qq-mood-${item.actionId}`,item.text,
        ()=>!stopping&&!runStopRequested()&&configurationMatches()&&transport?.isConnected?.()===true,null,qqSend);}
      catch{result={status:'unknown'};}
      const state=result?.status==='accepted'?'accepted':result?.status==='unknown'?'unknown':'rejected';
      const receiptId=typeof result?.receiptId==='string'?result.receiptId:null;
      outbox.settle(item.id,{state,...(receiptId?{receiptId}:{}),reason:state==='rejected'?'qq_send_rejected':null,at:clock()});
    }
  }
  const wakeLearningRunner=ownsInternalEvents&&(wakeLearningRunnerFactory||transportFactory===createProductionTransport)
    ?(wakeLearningRunnerFactory??createWakeLearningRunner)({root,scope:learning.scope,profileRoot:moodProfile,python:PYTHON,clock:()=>new Date(clock())}):null;
  const dailyLearningRunner=ownsInternalEvents&&(dailyLearningRunnerFactory||transportFactory===createProductionTransport)
    ?(dailyLearningRunnerFactory??createDailyLearningRunner)({root,scope:learning.scope,profileRoot:moodProfile,python:PYTHON,clock:()=>new Date(clock())}):null;
  let nextDailyLearningAt=clock()+60_000,dailyLearningChecking=false;
  let internalEventOperation=null;
  let diaryRunner=null;
  async function runDiaryDay(event){
    if(!diaryActive())return {status:'disabled',code:'personal_runtime_not_active'};
    internalEventOperation='diary_daily';reportInternalOperation();
    try{
      const factory=diaryRunnerFactory??(await import('./companion_diary.mjs')).createCompanionDiaryRunner;
      diaryRunner??=factory({python:PYTHON,script:path.join(PACKAGE_DIR,'companion_diary.py'),root,sessionId,timeoutMs:240_000});
      if(!diaryActive())return {status:'disabled',code:'personal_runtime_not_active'};
      return await diaryRunner.run(event);
    }catch{return {status:'failed',code:'diary_execution_failed'};}
    finally{internalEventOperation=null;reportInternalOperation();}
  }
  function reportInternalOperation(){
    if(!internalOnly)return;
    const operation=internalEventOperation??(dailyLearningChecking||dailyLearningRunner?.busy()?'daily_learning'
      :wakeLearningRunner?.busy()?'wake_learning':enablePersonalActivity&&characterTasks?.busy?'personal_activity':null);
    onRuntimeStatus({current_operation:operation});
  }
  function pulseDailyLearning(){
    if(!dailyLearningRunner||dailyLearningChecking||dailyLearningRunner.busy()||clock()<nextDailyLearningAt)return;
    nextDailyLearningAt=clock()+60_000;
    if(stopping||!internalOnly&&intakeClosed||runStopRequested()||internalOnly&&internalStopRequested()||wakeLearningRunner?.busy()||!configurationMatches()||!heartbeatEnabled()||!growthEnabled(root)
      ||queue.length||pendingTasks.size||characterTasks?.busy||growth.busy())return;
    try{const settings=JSON.parse(fs.readFileSync(path.join(root,'config.json'),'utf8').replace(/^\uFEFF/,''));if(settings.daily_learning_enabled===false)return;}catch{return;}
    dailyLearningChecking=true;
    void (async()=>{
      const control=await heartbeatRuntimeFn(root,sessionId,'status',[]);
      if(control?.enabled!==true||control.paused===true||stopping||runStopRequested())return;
      if(queue.length||pendingTasks.size||characterTasks?.busy)return;
      if(internalOnly)reportInternalOperation();
      try{await dailyLearningRunner.tick({paused:false});}
      finally{if(internalOnly){dailyLearningChecking=false;reportInternalOperation();}}
    })().catch(()=>{}).finally(()=>{dailyLearningChecking=false;reportInternalOperation();});
  }
  let moodTimer;
  function tickDailyMood(){
    if(!eventTurns||!internalTurns||!(moodActive()||diaryActive())||stopping||runStopRequested()||internalOnly&&internalStopRequested()
        ||!configurationMatches())return;
      try{
        const schedule=internalTurns.tick();
        const now=clock();
        if(internalOnly)onRuntimeStatus({last_tick_at:new Date(now).toISOString(),next_tick_at:new Date(now+1000).toISOString(),
          next_slot_at:Number.isFinite(schedule?.nextSlot)?new Date(schedule.nextSlot).toISOString():null,
          ...(schedule?.nextSlot===null?{reason:heartbeatEnabled()?'waiting_rules':'heartbeat_disabled'}:{reason:null})});
        if(schedule&&(schedule.nextSlot!==moodHeartbeatNextSlot||now-moodHeartbeatObservedAt>=30_000)){
          observeHeartbeat(schedule.nextSlot===null?'mood_waiting_rules':'mood_waiting_slot',{
            mode:'daily_mood',next_check_at:schedule.nextSlot===null?null:new Date(schedule.nextSlot).toISOString()});
          moodHeartbeatObservedAt=now;
          moodHeartbeatNextSlot=schedule.nextSlot;
        }
        return true;
      }catch(error){
        observeHeartbeat('scheduler_fault',{mode:'daily_mood',next_check_at:null});
        throw new EventDispatchError('mood_tick',error);
      }
  }
  function publishInternal(){
    if(!eventTurns)return;
    tickDailyMood();
    try{if(ownsInternalEvents){growth.tick();void growth.drain();}eventTurns.registerInternal();}
    catch(error){if(error instanceof EventDispatchError)throw error;}
  }
  function ensureEventTurns(){
    if(eventTurns)return eventTurns;
    eventTurns=openEventTurns({root,fixtureRoot:eventFixtureRoot,scope:internalOnly?internalEpisodeScope:episodeScope,
      ownsTask:ownsDeferredTask,readJob:key=>internalOnly?null:readPrivateEventJob(store,key),
      onInternalSettled:event=>{
        if(internalOnly){
          const kind=['mood_daily','mood_wake','diary_daily','appearance_recognition','appearance_result','growth'].includes(event?.kind)?event.kind:'internal';
          const executionState=typeof event?.execution_state==='string'&&/^[a-z_]{1,48}$/.test(event.execution_state)?event.execution_state:'unknown';
          const sendState=['accepted','unknown','rejected','not_started'].includes(event?.send_state)?event.send_state:'not_started';
          onRuntimeStatus({last_result:{status:'settled',kind,execution_state:executionState,send_state:sendState}});
        }
        const runId=safeAgentRunId(event?.run_id);
        if(runId&&event.kind==='mood_wake'&&event.state==='settled'&&event.execution_state==='completed'){
          void episodeFinalizer.request(runId);
          // A decision becomes a durable question only after the original FIFO
          // has committed its run binding. The helper independently verifies it.
          if(ownsInternalEvents&&(wakeCuriosityWriter||enablePersonalActivity&&modelGenerator===generateReply)){
            const payload={profile_root:moodProfile,scope:{...learning.scope},event_id:event.event_id};
            const write=wakeCuriosityWriter??(input=>runJsonCommand(PYTHON,
              ['-X','utf8','-B',path.join(PACKAGE_DIR,'companion_wake_question.py'),'--payload',JSON.stringify(input)],15000));
            finishTask(Promise.resolve().then(()=>write(payload)).then(result=>{
              if(!['recorded','no_curiosity','already_recorded'].includes(result?.status))
                onRuntimeStatus({reason:'wake_curiosity_save_failed'});
            }).catch(()=>onRuntimeStatus({reason:'wake_curiosity_save_failed'})));
          }
        }
      },
      readTask:id=>{try{getCharacterTasks();return characterTaskStore?.status(id,{scope:currentCharacterTaskScope()});}catch{return null;}},
      current:()=>!stopping&&clock()<deadline&&!runStopRequested()&&configurationMatches(),
      drainResults:()=>getCharacterTasks()?.drain(eventTurns.resultHooks()),internal:(db,profile)=>{
        applyGrowthMood=conversationMoodWriter(db,profile,clock);
        if(ownsInternalEvents)internalTurns=createOwnerInternalTurns({db,profile,clock,randomInt:dailyMoodRandom,
          generateRules:dailyRuleGenerator??(input=>runInternalModelJson(PYTHON,ruleScript,input,45000)),wake:runMoodWake,
          diaryEnabled:diaryActive,diaryDay:runDiaryDay,
          minEventCreatedAt:internalRuntimeStartedAt,
          recognize:recognizeAppearance,interruptRecognition:interruptAppearance,publishResult:()=>{
            try{eventTurns?.registerInternal();}catch(error){if(!stopOnDispatchFailure(error))throw error;}
          }});
        return combineInternalTurns(internalTurns,ownsInternalEvents?growth:null);
      }});
    if(!internalOnly||enablePersonalActivity)eventTurns?.recover();
    return eventTurns;
  }
  function requestStoredEpisodeFinalization(key){
    const job=readPrivateEventJob(store,key);if(!job||!['accepted','unknown','refused','silent'].includes(job.status)
      ||job.actor_protocol===2&&job.turn_closed!==true||job.agent_task_ref!==key)return;
    const runId=safeAgentRunId(job.agent_run_id);if(runId)void episodeFinalizer.request(runId);
  }
  const history = [];
  const deadline = clock() + maxSeconds * 1000;
  const pendingTasks = new Set();
  let nextEpisodeMaintenanceAt=clock()+30000;
  let nextCuriosityRecoveryAt=clock(),curiosityRecoveryBusy=false;
  const finishTask = task => { pendingTasks.add(task); task.finally(() => pendingTasks.delete(task)); };
  function recoverStoredCuriosity(){
    if(!ownsInternalEvents||!enablePersonalActivity||curiosityRecoveryBusy||clock()<nextCuriosityRecoveryAt
      ||stopping||runStopRequested()||!moodActive())return;
    if(!wakeCuriosityRecovery&&modelGenerator!==generateReply)return;
    nextCuriosityRecoveryAt=clock()+60000;curiosityRecoveryBusy=true;
    const recover=wakeCuriosityRecovery??(input=>runJsonCommand(PYTHON,
      ['-X','utf8','-B',path.join(PACKAGE_DIR,'companion_wake_question.py'),'--recover','--payload',JSON.stringify(input)],15000));
    finishTask(Promise.resolve().then(()=>recover({profile_root:moodProfile,scope:{...learning.scope}}))
      .then(result=>{if(['failed','unavailable','refused'].includes(result?.status)||!result?.status
          ||Number(result?.failed_count)>0||Number(result?.refused_count)>0)
        onRuntimeStatus({reason:'wake_curiosity_recovery_failed'});})
      .catch(()=>onRuntimeStatus({reason:'wake_curiosity_recovery_failed'}))
      .finally(()=>{curiosityRecoveryBusy=false;}));
  }

  async function processMessage({ id, text = null, fixedReply = null, controlPromise = null, controlAction = null, epochAtEnqueue = epoch }, queuedEvent) {
    if (stopping || runStopRequested() || !configurationMatches()) return;
    const key = signedMessageKey(id);
    let job = store.read(key);
    const hash = job?.input_sha256 ?? (typeof text === 'string' ? inputHash(text) : null);
    if (typeof hash !== 'string') return;
    if (job) {
      if (job.input_sha256 !== hash || typeof text === 'string' && typeof job.text === 'string' && job.text !== text) return;
      if (['accepted', 'unknown', 'attempting', 'cancelled', 'refused', 'silent'].includes(job.status)) return;
      if (job.attempt_exhausted === true) return;
    } else return;
    let learningContext={status:'empty',observations:[],entries:[]};
    if(job.learning_v1===true){
      const observed=await ensureLearningObservation(job);
      const observationFailed=observed?.status==='refused';
      if(observationFailed)learningContext={status:'refused',code:/^[a-z_]{1,48}$/.test(observed.code??'')?observed.code:'storage_unavailable'};
      try{const context=await learning.context(job.inbound_envelope?.ownText??'',{speakerId:job.sender_id});
        if(!observationFailed&&['ok','empty'].includes(context?.status))learningContext={status:context.status,observations:Array.isArray(context.observations)?context.observations.slice(0,8):[],entries:Array.isArray(context.entries)?context.entries.slice(0,8):[],...(Array.isArray(context.experiences)?{experiences:context.experiences.slice(0,4)}:{}),...(context.experience_index?{experience_index:context.experience_index}:{}),...(context.relationship_context?{relationship_context:context.relationship_context}:{})};
        else if(!observationFailed&&context?.status==='refused')learningContext={status:'refused',code:/^[a-z_]{1,48}$/.test(context.code??'')?context.code:'storage_unavailable'};
      }catch{learningContext={status:'refused',code:'storage_unavailable'};}
    }
    let styleFeedbackReceipt = job.style_feedback_receipt ?? null;
    controlAction ??= job.control_action ?? null;
    controlPromise ??= controlPromises.get(key) ?? null;
    if (controlAction && !controlPromise) {
      controlPromise = Promise.resolve().then(() => controlRuntimeFn(root, sessionId, controlAction));
    }
    if (controlPromise) {
      try { await controlPromise; }
      catch {
        store.write(key, { input_sha256: hash, status: 'refused', reason: 'control_failed' });
        processedMessages++;
        rejectedMessages++;
        controlPromises.delete(key);
        return;
      }
      controlPromises.delete(key);
    }
    const metadata = {
      ...(Number.isSafeInteger(job.worker_epoch) ? { worker_epoch: job.worker_epoch } : {}),
      ...(controlAction ? { control_action: controlAction, control_reply: job.control_reply ?? fixedReply } : {}),
      ...(job.occurred_at ? { occurred_at: job.occurred_at } : {}),
      ...(job.source_ref ? { source_ref: job.source_ref } : {}),
      ...(job.memory_plan ? { memory_plan: job.memory_plan } : {}),
    };
    if (stopping || runStopRequested() || !configurationMatches()) return;
    const myEpoch = epochAtEnqueue;
    if (epoch !== myEpoch) {
      store.write(key, { input_sha256: hash, status: 'cancelled', reason: 'control_changed',
        ...(styleFeedbackReceipt ? { style_feedback_receipt: styleFeedbackReceipt } : {}) });
      processedMessages++;
      return;
    }
    let reply = fixedReply ?? job.control_reply ?? (job.status === 'reply_ready' && typeof job.reply === 'string' ? job.reply : null);
    let agentRunId = typeof job.agent_run_id === 'string' ? job.agent_run_id : null;
    let modelTaskRef = typeof job.agent_task_ref === 'string' ? job.agent_task_ref : null;
    let memoryReceipt = job.memory_receipt ?? null;
    const feedbackFields = () => styleFeedbackReceipt ? { style_feedback_receipt: styleFeedbackReceipt } : {};
    const actorProtocol=process.env.COMPANION_ACTOR_PROTOCOL==='2'?2:1;
    const cancelCurrent = reason => store.write(key, { input_sha256: hash, status: 'cancelled', reason,
      ...(memoryReceipt ? { memory_receipt: memoryReceipt } : {}), ...feedbackFields(), ...metadata });
    const terminalReceipt=()=>{
      const saved=store.read(key);
      if(actorProtocol===2&&saved?.actor_protocol===2){
        if(saved.turn_closed!==true)return null;
        return {status:actorReplyOutcome(saved.actor_actions),turn_closed:true};
      }
      const archived=store.ledger.lookup(key);
      if(archived.status==='found')return {status:'accepted',sent_now:false,
        ...(archived.actor_protocol===2?{actor_protocol:2,turn_closed:archived.turn_closed,actor_actions:archived.actor_actions}:{} )};
      if(archived.status==='unavailable')return {status:'unknown',reason:'accepted_ledger_unavailable'};
      if(['unknown','attempting'].includes(saved?.status))return {status:'unknown'};
      if(['silent','refused','cancelled'].includes(saved?.status))return {status:saved.status==='cancelled'?'refused':saved.status};
      return null;
    };
    async function observeTerminalActorActions(key,fallback={}){
      let source=null;const archived=store.ledger.lookup(key);
      if(archived.status==='found'&&archived.input_sha256===fallback.input_sha256&&archived.thread_id===sessionId
          &&archived.actor_protocol===2&&archived.turn_closed===true){
        source={...fallback,actor_protocol:2,turn_closed:true,actor_actions:archived.actor_actions,status:'accepted'};
      }else{
        const saved=store.read(key);
        if(saved&&saved.actor_protocol===2&&saved.turn_closed===true&&['unknown','refused','silent'].includes(saved.status))source=saved;
      }
      if(!source||source.actor_protocol!==2||source.turn_closed!==true||source.agent_task_ref!==key
          ||!/^[a-f0-9]{64}$/.test(source.input_sha256??'')||!Array.isArray(source.actor_actions))return false;
      const runId=safeAgentRunId(source.agent_run_id);if(!runId)return false;
      for(const row of source.actor_actions){
        const stage=row.kind==='close'?'silent':row.kind==='reply'&&row.status==='accepted'?'send_accepted':
          row.kind==='reply'&&row.status==='unknown'?'send_unknown':row.kind==='reply'&&row.status==='refused'?'send_rejected':null;
        if(stage===null&&row.kind!=='start_task'||!row.action_id)continue;
        try{await visibleDelivery({root,sessionId,taskRef:key,stage,runId,actionId:row.action_id,actionKind:row.kind,
          actionStatus:row.status,receiptId:row.receipt_id??null,turnClosed:true});}catch{}
      }
      return true;
    }
    const verifyRun=runId=>{
      try{return !!store.ledger.db.prepare("SELECT 1 FROM visible_agent_runs WHERE run_id=? AND source='qq_private' AND route='owner' AND task_ref=? AND status='running'").get(runId,key);}
      catch{return false;}
    };
    async function deliverBoundReply(message,runId=null,actionId=null) {
      const previous=terminalReceipt();if(previous)return previous;
      const candidateIds=store.read(key)?.growth_candidate_ids;
      const evidenceJob=store.read(key)??{};const growthEvidence={...(candidateIds?.length?{growth_candidate_ids:candidateIds}:{}),...(evidenceJob.growth_candidate_refs?{growth_candidate_refs:evidenceJob.growth_candidate_refs}:{}),...(evidenceJob.growth_context_assembled?{growth_context_assembled:evidenceJob.growth_context_assembled}:{})};
      const sticker=resolveSticker(root,sessionId,message);
      if(sticker!==undefined&&(!sticker||!actionId))return {status:'refused'};
      reply=message;if(runId)agentRunId=runId;
    const priorActions=store.read(key)?.actor_actions??[];
    const attemptingAction=actionId?{action_id:actionId,kind:'reply',status:'attempting'}:null;
    store.write(key, { input_sha256: hash, status: 'reply_ready', reply_sha256: inputHash(reply), reply, created_at: job.created_at,
      ...(modelTaskRef ? { agent_task_ref: modelTaskRef } : {}), ...(agentRunId ? { agent_run_id: agentRunId } : {}),
      ...(actorProtocol===2?{actor_protocol:2,turn_closed:false,...(attemptingAction?{actor_actions:[...priorActions.filter(row=>row.action_id!==actionId),attemptingAction]}:{})}:{}),
      ...(memoryReceipt ? { memory_receipt: memoryReceipt } : {}), ...feedbackFields(), ...metadata });
    if (!configurationMatches() || epoch !== myEpoch || stopping || runStopRequested()) {
      cancelCurrent('identity_or_control_changed');
      processedMessages++;
      return;
    }
    store.write(key, { input_sha256: hash, status: 'attempting', reply_sha256: inputHash(reply), reply, created_at: job.created_at,
      ...(modelTaskRef ? { agent_task_ref: modelTaskRef } : {}), ...(agentRunId ? { agent_run_id: agentRunId } : {}),
      ...(actorProtocol===2?{actor_protocol:2,turn_closed:false,...(attemptingAction?{actor_actions:[...priorActions.filter(row=>row.action_id!==actionId),attemptingAction]}:{})}:{}),
      ...(memoryReceipt ? { memory_receipt: memoryReceipt } : {}), ...feedbackFields(), ...metadata });
    let sent;
    try {
      sent = await sendReply(root, sessionId, actionId?`qq-action-${actionId}`:`qq-reply-${key}`
        , sticker?'':reply, () => epoch === myEpoch && !stopping && !runStopRequested()
          && configurationMatches(), sticker?{stickerMessage:message}:null,qqSend);
    }
    catch { sent = { status: 'unknown' }; }
    if (sent?.status === 'accepted' || sent?.status === 'duplicate' && sent.prior_status === 'accepted') {
      const close = evaluateBatchClose({ batch: { batchId: key, sessionId, messageIds: [id] },
        processedMessageIds: [id], deliveries: [{ sessionId, messageId: id, status: 'accepted' }] });
      if (!close.acknowledge) throw new PrivateWorkerError('batch_close_refused');
      const rows=store.read(key)?.actor_actions??[];const actionRow=actionId?{action_id:actionId,kind:'reply',status:'accepted',...(sent.receiptId?{receipt_id:String(sent.receiptId)}:{})}:null;
      store.write(key, { input_sha256: hash, status: actorProtocol===2?'generating':'accepted', created_at: job.created_at,
        ...(modelTaskRef ? { agent_task_ref: modelTaskRef } : {}), ...(agentRunId ? { agent_run_id: agentRunId } : {}),
        ...(actorProtocol===2?{actor_protocol:2,turn_closed:false,actor_actions:actionRow?[...rows.filter(row=>row.action_id!==actionId),actionRow]:rows}:{}),
        turn_close: close.reason,
        ...(memoryReceipt ? { memory_receipt: memoryReceipt } : {}), ...feedbackFields(), ...growthEvidence });
      try{const sourceSuffix=actionId??sent?.receiptId??'accepted';recordEpisodeMessage({db:store.ledger.db,scope:episodeScope,
        sourceId:`reply:${key}:${sourceSuffix}`,digest:`${hash}:reply:${String(sent?.receiptId??'')}:${String(sourceSuffix)}`,senderId:initialConfig.qq.bot_qq,role:'assistant',content:reply,
        receipt:{status:'accepted',receiptId:typeof sent?.receiptId==='string'?sent.receiptId:null}});}catch{episodeRecordErrors++;}
      processedMessages++;
      if (sent.status === 'accepted') apiAcceptedMessages++;
      if (actorProtocol!==2&&modelTaskRef&&agentRunId)try{await visibleDelivery({root,sessionId,taskRef:modelTaskRef,stage:'send_accepted',runId:agentRunId});}catch{}
    } else if (sent?.status === 'unknown' || sent?.status === 'duplicate' && ['unknown', 'attempting'].includes(sent.prior_status)) {
      const rows=store.read(key)?.actor_actions??[];const actionRow=actionId?{action_id:actionId,kind:'reply',status:'unknown'}:null;
      store.write(key, { input_sha256: hash, status: actorProtocol===2?'generating':'unknown', reply_sha256: inputHash(reply), reply, created_at: job.created_at,
        ...(modelTaskRef ? { agent_task_ref: modelTaskRef } : {}), ...(agentRunId ? { agent_run_id: agentRunId } : {}),
        ...(actorProtocol===2?{actor_protocol:2,turn_closed:false,actor_actions:actionRow?[...rows.filter(row=>row.action_id!==actionId),actionRow]:rows}:{}),
        ...(memoryReceipt ? { memory_receipt: memoryReceipt } : {}), ...feedbackFields(), ...metadata });
      processedMessages++;
      if (actorProtocol!==2&&modelTaskRef&&agentRunId)try{await visibleDelivery({root,sessionId,taskRef:modelTaskRef,stage:'send_unknown',runId:agentRunId});}catch{}
    } else if (sent?.status === 'cancelled') {
      cancelCurrent('control_changed');
      processedMessages++;
    } else {
      store.write(key, { input_sha256: hash, status: actorProtocol===2?'generating':'unknown', reply_sha256: inputHash(reply), reply, created_at: job.created_at,
        ...(modelTaskRef ? { agent_task_ref: modelTaskRef } : {}), ...(agentRunId ? { agent_run_id: agentRunId } : {}),
        ...(memoryReceipt ? { memory_receipt: memoryReceipt } : {}), ...feedbackFields(), ...metadata });
      processedMessages++;
      if (actorProtocol!==2&&modelTaskRef&&agentRunId)try{await visibleDelivery({root,sessionId,taskRef:modelTaskRef,
        stage:sent?.status==='rejected'?'send_rejected':'send_unknown',runId:agentRunId});
      } catch {}
    }
    if (job.text && ['accepted', 'unknown'].includes(store.read(key)?.status)) {
      const saved = store.read(key);
      store.write(key, { ...saved, text: undefined });
    }
      return {...(terminalReceipt()??{status:sent?.status==='accepted'||sent?.status==='duplicate'&&sent.prior_status==='accepted'?'accepted':
        sent?.status==='rejected'?'refused':'unknown'}),
        ...((sent?.status==='accepted'||sent?.status==='duplicate'&&sent.prior_status==='accepted')
          &&(typeof sent.receiptId==='string'||Number.isSafeInteger(sent.receiptId))?{receipt_id:String(sent.receiptId)}:{}),
        sent_now:sent?.status==='accepted'};
    }
  const memorySource=typeof job.inbound_envelope?.ownText==='string'?job.inbound_envelope.ownText:(typeof job.text==='string'?job.text:text??'');
  const codexSourceEligible=ownerCodexEnabled&&Date.parse(job.created_at)>=codexEnabledSince
    &&Date.parse(job.occurred_at??job.created_at)>=codexEnabledSince;
  if(!reply&&codexSourceEligible&&['submit','query'].includes(classifyCodexIntent(memorySource).kind)){
    const runtime=getCharacterTasks();
    if(runtime){
      codexIntake??=createCodexIntakeFacade({runtime,store:characterTaskStore,getBoundRoute:currentCharacterTaskScope,
        getBoundOwnerSenderId:()=>initialConfig.qq.master_qq,readExecution:taskId=>readCodexExecution({root,taskId})});
      let handled;
      try{handled=await codexIntake.handle({text:memorySource,senderId:String(job.sender_id??''),
        sourceMessageId:String(job.message_id??id),sourceTaskRef:key,botId:initialConfig.qq.bot_qq,sessionId});}
      catch{handled={action:'refused',replyText:'本机任务入口这次没有返回可核对的回执，我没有重复派单。'};}
      if(handled?.action!=='ignore'&&typeof handled?.replyText==='string'){
        if(handled.taskId)metadata.codex_task_id=handled.taskId;
        metadata.codex_command=true;
        const commandReply=handled.replyText;
        if(typeof commandReply!=='string'||!commandReply.trim())throw new PrivateWorkerError('codex_reply_invalid');
        await deliverBoundReply(commandReply,null,`act_${createHash('sha256').update(`codex-control:${sessionId}:${key}`).digest('hex')}`);
        if(actorProtocol===2){
          const saved=store.read(key)??job;
          const terminal={...saved,status:actorReplyOutcome(saved.actor_actions??[]),actor_protocol:2,
            turn_closed:true,actor_turn_closed:true,...metadata};
          store.write(key,terminal);await observeTerminalActorActions(key,terminal);
        }
        return;
      }
    }
  }
  const roleLearningRequest=job.learning_v1===true&&initialConfig.personaCoreContext!==true&&characterConnectionFile(root)!==null;
  const memoryRequest = roleLearningRequest?null:(job.memory_request ?? parseMemoryRequest(memorySource));
    if (!reply && memoryRequest) {
      const guard = () => epoch === myEpoch && !stopping && !runStopRequested()
        && configurationMatches();
      const persistPlan = plan => {
        job = { ...job, memory_plan: plan };
        metadata.memory_plan = plan;
        store.write(key, { ...job, status: 'generating', ...metadata });
      };
      const persistReceipt = receipt => {
        memoryReceipt = receipt;
        job = { ...job, memory_receipt: receipt };
        store.write(key, { ...job, status: 'generating', ...metadata });
      };
      const memoryResult = await handleMemoryRequest(root, sessionId, key, job, memoryRequest,
        memoryPublisher, memoryChecker, guard, persistPlan, persistReceipt);
      if (memoryResult.cancelled) {
        if (memoryResult.outcome && !memoryReceipt) {
          memoryReceipt = { outcome: memoryResult.outcome,
            ...(memoryResult.record_id ? { record_id: memoryResult.record_id } : {}),
            ...(memoryResult.note_name ? { note_name: memoryResult.note_name } : {}) };
        }
        store.write(key, { ...job, input_sha256: hash, status: 'cancelled', reason: 'stop_or_control_changed',
          ...(memoryReceipt ? { memory_receipt: memoryReceipt } : {}), ...feedbackFields(), ...metadata });
        processedMessages++;
        return;
      }
      reply = memoryResult.reply;
      if (!memoryReceipt || memoryReceipt.outcome !== memoryResult.outcome) {
        memoryReceipt = { outcome: memoryResult.outcome, ...(memoryResult.record_id ? { record_id: memoryResult.record_id } : {}), ...(memoryResult.note_name ? { note_name: memoryResult.note_name } : {}) };
      }
      if (memoryResult.plan) {
        job = { ...job, memory_plan: memoryResult.plan };
        metadata.memory_plan = memoryResult.plan;
      }
      job = { ...job, memory_receipt: memoryReceipt };
      if (epoch !== myEpoch || stopping || runStopRequested() || !configurationMatches()) {
        cancelCurrent('control_changed');
        processedMessages++;
        return;
      }
    }
    if (!reply) {
      const currentText = typeof job.text === 'string' ? job.text : text;
      if (typeof currentText !== 'string') return;
      store.write(key, { ...job, input_sha256: hash, status: 'generating', text: currentText, created_at: job.created_at, ...metadata });
      let styleFeedbackStatus = 'not_attempted';
      if (!memoryRequest && !controlAction && !reply) {
        if (initialConfig.worker.capture_style_feedback !== true) {
          styleFeedbackReceipt = styleFeedbackReceipt ?? { status: 'disabled' };
          job = { ...job, style_feedback_receipt: styleFeedbackReceipt };
          store.write(key, { ...job, input_sha256: hash, status: 'generating', text: currentText, ...metadata });
        } else {
        const inputDigest = inputHash(String(id)).slice(0, 32);
        const inputName = `worker-style-feedback-${inputDigest}.json`;
        const inputPath = path.join(safeDirectory(root, 'staging', true), inputName);
        const inputBody = JSON.stringify({ text: job.inbound_envelope?.ownText ?? currentText, message_id: id,
          occurred_at: job.occurred_at ?? job.created_at,
          owner_user_id: initialConfig.qq.master_qq, bot_user_id: initialConfig.qq.bot_qq });
        const guard = () => epoch === myEpoch && !stopping && !runStopRequested()
          && configurationMatches();
        let prior = job.style_feedback_receipt ?? null;
        if (!prior || prior.status === 'attempting') {
          const plan = job.style_feedback_plan ?? { input_name: inputName, message_id: id };
          if (plan.input_name !== inputName || plan.message_id !== id) {
            prior = { status: 'error' };
          } else if (!guard()) {
            store.write(key, { input_sha256: hash, status: 'cancelled', reason: 'control_changed' });
            processedMessages++;
            return;
          } else {
            job = { ...job, style_feedback_plan: plan };
            metadata.style_feedback_plan = plan;
            if (fs.existsSync(inputPath)) {
              if (fs.readFileSync(inputPath, 'utf8') !== inputBody) {
                prior = { status: 'error' };
              }
            } else {
              fs.writeFileSync(inputPath, inputBody, { encoding: 'utf8', flag: 'wx', mode: 0o600 });
            }
            if (prior === null) {
              prior = { status: 'attempting' };
              job = { ...job, style_feedback_receipt: prior };
              store.write(key, { ...job, input_sha256: hash, status: 'generating', text: currentText, ...metadata });
              try { prior = await styleFeedbackCapturer(root, sessionId, inputName); }
              catch { prior = { status: 'error' }; }
              try { fs.unlinkSync(inputPath); } catch {}
              if (!prior || !['captured', 'ignored', 'disabled', 'foreign', 'cancelled', 'error'].includes(prior.status)
                || prior.status === 'captured' && (prior.source_message_id !== String(id)
                  || !['address', 'tone', 'questions', 'emoji', 'verbosity', 'general'].includes(prior.category))) {
                prior = { status: 'error' };
              }
              styleFeedbackReceipt = { status: prior.status,
                ...(prior.status === 'captured' ? { category: prior.category, source_message_id: prior.source_message_id } : {}) };
              job = { ...job, style_feedback_receipt: styleFeedbackReceipt };
              store.write(key, { ...job, input_sha256: hash, status: 'generating', text: currentText, ...metadata });
              if (!guard()) {
                cancelCurrent('control_changed');
                processedMessages++;
                return;
              }
            }
          }
        }
        if (prior && prior.status !== 'attempting') {
          styleFeedbackStatus = prior.status;
          if (!styleFeedbackReceipt || styleFeedbackReceipt.status !== prior.status) {
            styleFeedbackReceipt = { status: prior.status };
            job = { ...job, style_feedback_receipt: styleFeedbackReceipt };
            store.write(key, { ...job, input_sha256: hash, status: 'generating', text: currentText, ...metadata });
          }
        }
        }
      }
      if (epoch !== myEpoch || stopping || runStopRequested()
        || !configurationMatches()) {
        cancelCurrent('control_changed');
        processedMessages++;
        return;
      }
      const marks=forgottenSources();
      const allowRecent=message=>message.role!=='user'||!marks.blocksQQ(message.message_id,message.time);
      let modelHistory = marks?history.filter(message=>!marks.blocksEpisodeSource(message.sourceKey,message.sourceDigest)).slice(-MAX_HISTORY):[];
      if (marks && !memoryRequest && !controlAction) {
        const occurred = Date.parse(job.occurred_at ?? job.created_at ?? '');
        const currentMessage = {
          message_type: 'private', user_id: initialConfig.qq.master_qq, message_id: id,
          ...(Number.isFinite(occurred) ? { time: Math.floor(occurred / 1000) } : {}),
        };
        let recent;
        try {
          recent = await historyReader({
            root, sessionId,
            ownerConfig: { enabled: true, owner_user_id: initialConfig.qq.master_qq, bot_user_id: initialConfig.qq.bot_qq },
            currentMessage,
            sdkLoader: historySdkLoader,
            allowMessage: allowRecent,
          });
        } catch { recent = null; }
        if (stopping || runStopRequested() || epoch !== myEpoch || !configurationMatches()) {
          cancelCurrent('control_changed');
          processedMessages++;
          return;
        }
        if (recent?.status === 'ok' && Array.isArray(recent.messages)) {
          modelHistory = recent.messages.filter(message => message
            && ['user', 'assistant'].includes(message.role) && typeof message.content === 'string'
            && message.content.length > 0 && Array.from(message.content).length <= MAX_TEXT && allowRecent(message)).slice(-5);
        }
      }
      let durableContext={status:'unavailable',messages:[],contextMediaFiles:[]};
      try{durableContext=recentEpisode({marks,currentSourceId:key,currentText});}catch{}
      if(durableContext.status==='ok'&&durableContext.messages.length)modelHistory=durableContext.messages;
      if (stopping || runStopRequested() || epoch !== myEpoch || !configurationMatches()) {
        cancelCurrent('control_changed');
        processedMessages++;
        return;
      }
      if (Array.from(currentText).length > MAX_TEXT) {
        store.write(key, { input_sha256: hash, status: 'refused', reason: 'current_message_over_budget', ...metadata });
        processedMessages++; rejectedMessages++; return;
      }
      const bounded = buildBoundedContext({ history: modelHistory,
        currentMessage: { role: 'user', content: currentText,id:String(id),sourceId:key,
          senderId:String(job.sender_id??initialConfig.qq.master_qq),createdAt:String(job.occurred_at??job.created_at??''),
          ...(typeof job.media_file==='string'?{mediaFile:job.media_file}:{}) }, maxMessages: 7, maxChars: 6000,preserveProvenance:true });
      if (bounded.status !== 'ok') {
        store.write(key, { input_sha256: hash, status: 'refused', reason: bounded.reason, ...metadata });
        processedMessages++; rejectedMessages++; return;
      }
      modelHistory = projectEpisodeMessages(bounded.messages.slice(0, -1));
      modelTaskRef = key;
      const previousAttempts = generationAttemptsFor(job);
      if (previousAttempts >= MAX_GENERATION_ATTEMPTS) {
        store.write(key, { ...job, input_sha256: hash, status: 'pending', reason: 'generation_interrupted',
          generation_attempts: previousAttempts, attempt_exhausted: true, diagnostic: 'generation_attempts_exhausted',
          ...metadata });
        return;
      }
      const generationAttempts = previousAttempts;
      let mediaFile=typeof job.media_file==='string'?job.media_file:null;
      let mediaStatuses=Array.isArray(job.media_statuses)?job.media_statuses:[];
      if(hasInboundAttachments(job.inbound_envelope)&&!mediaFile&&typeof prepareInput==='function'){
        let manifest;
        try{
          const scope=job.inbound_envelope.scope;
          const originalResolver=typeof transport?.createMediaResolver==='function'?transport.createMediaResolver(scope):{};
          const resolver=typeof originalResolver.getMessage==='function'&&(!marks||marks.active)
            ?{...originalResolver,getMessage:(messageId,options)=>marks?originalResolver.getMessage(messageId,{...options,
              allowQuotedMessage:(quotedId,time,sender)=>sender!==initialConfig.qq.master_qq||!marks.blocksQQ(quotedId,time)}):null}
            :originalResolver;
          manifest=await prepareInput({root,envelope:job.inbound_envelope,resolver,limits:{cacheRoots:resolver.cacheRoots??INBOUND_CACHE_ROOTS}});
        }catch{manifest={schema:'companion-input-media-v1',scope:job.inbound_envelope.scope,messageId:id,contextText:'',items:[{kind:'message',status:'unavailable',code:'MEDIA_PREPARE_FAILED'}],inputs:[]};}
        try{
          mediaFile=persistPrivateManifest(root,job.inbound_envelope,manifest);
          const stored=JSON.parse(fs.readFileSync(path.join(root,...mediaFile.split('/')),'utf8'));
          mediaStatuses=Array.isArray(stored?.items)?stored.items.slice(0,64):[];
          job={...job,media_file:mediaFile,media_statuses:mediaStatuses};
          recordEpisodeMessage({db:store.ledger.db,scope:episodeScope,sourceId:key,digest:hash,senderId:String(job.sender_id??initialConfig.qq.master_qq),
            role:'user',content:String(job.text??currentText),mediaFile,envelope:{occurredAt:job.occurred_at??job.created_at}});
          store.write(key,{...job,input_sha256:hash,status:'generating',text:currentText,...metadata});
        }catch{
          mediaFile=null;mediaStatuses=[{kind:'message',status:'unavailable',code:'MEDIA_MANIFEST_WRITE_FAILED'}];
        }
      }
      job = { ...job, agent_task_ref: key, generation_attempts: generationAttempts + 1,
        model_started_at: new Date().toISOString() };
      store.write(key, { ...job, input_sha256: hash, status: 'generating', text: currentText, ...metadata });
      const sceneMessages=bounded.messages.map((row,index)=>index===bounded.messages.length-1&&mediaFile?{...row,mediaFile}:row);
      const contextMediaFiles=(durableContext.status==='ok'?durableContext.contextMediaFiles:[]).slice(0,2);
      try {
        const characterTasksForTurn=getCharacterTasks();
        const drawingReferenceAddressed=job.inbound_envelope?.segments?.some(segment=>['image','reply'].includes(segment.type))===true;
        const drawingSourceText=job.inbound_envelope?.ownText??currentText;
        let drawingTurn=null;
        if(characterTaskStore){try{drawingTurn=prepareDrawingTurn({root,store:characterTaskStore,scope:currentCharacterTaskScope(),requesterId:String(job.sender_id??initialConfig.qq.master_qq),text:drawingSourceText,envelope:job.inbound_envelope,mediaFile});}catch{drawingTurn={context:{history_status:'unavailable'},selection:{status:'refused',reason:'drawing_history_unavailable'}};}}
        const drawIntent=drawingTurn?.intent??drawingRequestIntent(drawingSourceText,{hasImageReference:drawingReferenceAddressed});
        const repairRequested=ownerRepairEnabled&&String(job.sender_id??'')===initialConfig.qq.master_qq&&isExplicitRepairRequest(drawingSourceText);
        const appearance=relatedPersonaAppearance(root,drawingSourceText,sceneMessages.slice(0,-1));
        const dailyMood=currentDailyMood(root,clock());
        const {items:growthHints,withdrawn:growthWithdrawn}=await growth.context(drawingSourceText,job.sender_id,key);
        if(growthHints.length)store.write(key,{...(store.read(key)??job),growth_candidate_ids:growthHints.map(row=>row.candidate_id),growth_candidate_refs:growthHints.map(row=>({candidate_id:row.candidate_id,revision:row.revision,request_id:key}))});
        const turnCharacter=publicBrainCharacter();
        const actions=createBoundCharacterActions({
          publicCharacter:turnCharacter,recordBrainOutcome:brainOutcome,
          brainContract:turnCharacter?{constraints:{explicit_request:Boolean(drawIntent||repairRequested)}}:null,
          protocol:actorProtocol,
          scene:{channel:'private',session_id:sessionId,peer_id:initialConfig.qq.master_qq,own_interests:ownBrainInterests(),messages:sceneMessages,learning:learningContext,
            ...(appearance?{own_appearance:appearance}:{}),
            ...(dailyMood?{own_daily_mood:dailyMood}:{}),
            ...(growthHints.length?{own_growth:growthHints}:{}),
            ...(growthWithdrawn?{own_growth_withdrawn:true}:{}),
            ...(queuedEvent?{event_context:{event_id:queuedEvent.eventId,kind:queuedEvent.kind,source_message_id:String(id),
              response_scope:'private',pending_decision:'reply_or_silent'}}:{}),
            drawing_reference_addressed:drawingReferenceAddressed,
            ...(drawingTurn?.context?{own_drawing_context:drawingTurn.context}:{}),
            ...(repairRequested?{engineering_repair_usage:'主人明确要求修复奈的功能故障。可用engineering_repair提交原故障；修复由有界工程执行器异步诊断/修改/复测，结果仍回当前会话。提交不等于已修复；不把绘画修改或纯讨论派成工程任务。'}:{}),
            stickers:stickerChoices(root,sessionId),
            tasks:characterTaskStore?recentCharacterTaskSnapshot({store:characterTaskStore,scope:currentCharacterTaskScope(),limit:5}):[],media:mediaStatuses},
          memory:args=>learning.memory(args,{speakerId:job.sender_id,requestId:key}),
          findStickers:query=>searchStickerChoices(root,sessionId,query),
          findAttachments:query=>findAttachmentsForRole(root,
            {sessionId,kind:'private',conversationId:initialConfig.qq.master_qq,botId:initialConfig.qq.bot_qq},query),
          stickerCollection:bindStickerCollection(root,job.inbound_envelope,mediaFile,collectSticker),
          current:()=>epoch===myEpoch&&!stopping&&!runStopRequested()&&configurationMatches(),
          terminal:terminalReceipt,verifyRun,
          onObserve:observedScene=>{const prior=store.read(key)??job;store.write(key,{...prior,growth_context_assembled:(observedScene?.own_growth??[]).filter(row=>typeof row.candidate_id==='string'&&Number.isSafeInteger(row.revision)).slice(0,3).map(row=>({candidate_id:row.candidate_id,revision:row.revision,request_id:key}))});},
          availableTasks:(characterTasksForTurn?.availableTasks??[]).filter(name=>name!=='codex_engineering'&&!Object.hasOwn(heartbeatExploration,name)&&(name!=='engineering_repair'||repairRequested)),
          drawingSourceText,
          drawingEditSelection:drawingTurn?.selection??null,
          drawingReferences:characterTasksForTurn?.availableTasks.includes('drawing')?(drawingTurn?.binding??bindDrawingReferences(root,
            {sessionId,kind:'private',conversationId:initialConfig.qq.master_qq,botId:initialConfig.qq.bot_qq},mediaFile,[],job.inbound_envelope?.messageId,
            {generatedCandidates:['edit','redraw','resend'].includes(drawIntent)
              ?recentDrawingCandidates(characterTaskStore,currentCharacterTaskScope(),String(job.sender_id??initialConfig.qq.master_qq),drawIntent==='resend'):[]})):null,
          startTask:characterTasksForTurn?args=>args.capability==='codex_engineering'?{status:'refused',reason:'explicit_owner_dispatch_required'}:characterTasksForTurn.start({...args,...(args.capability==='engineering_repair'?{request:drawingSourceText}:{}),sourceTaskRef:key,
            sourceSenderId:String(job.sender_id??initialConfig.qq.master_qq),sourceMessageId:String(job.message_id??id),
            sourceTimestamp:job.occurred_at??job.created_at??null}):null,
          reply:({message,runId,actionId})=>deliverBoundReply(message,runId,actionId),
          close:async({reason,runId,actionId})=>{
            const priorRows=store.read(key)?.actor_actions??[];
            const rows=actionId?[...priorRows.filter(row=>row.action_id!==actionId),{action_id:actionId,kind:'close',status:'silent'}]:priorRows;
            store.write(key,{...store.read(key),status:actorProtocol===2?'generating':'silent',reason:`character_${reason}`,text:undefined,agent_task_ref:key,agent_run_id:runId,
              ...(actorProtocol===2?{actor_protocol:2,turn_closed:true,actor_actions:rows}:{}),...metadata});
            if(actorProtocol!==2)await visibleDelivery({root,sessionId,taskRef:key,stage:'silent',runId});
            processedMessages++;return {status:'silent',turn_closed:true};
          },
        });
        const generated = await modelGenerator(root, sessionId, currentText, modelHistory, styleFeedbackStatus, key, actions,
          {...(mediaFile?{mediaFile}:{}),...(contextMediaFiles.length?{contextMediaFiles}:{}),...(drawingTurn?.ownImageBinding?{ownImageBinding:drawingTurn.ownImageBinding}:{})});
        if(actorProtocol===2&&(generated?.status!=='acted'||generated?.action?.turn_closed!==true)){
          const saved=store.read(key)??job,prior=terminalReceipt();
          if(prior){
            if(saved.actor_protocol===2&&saved.turn_closed===true){
              const rows=saved.actor_actions??[];
              if(rows.length){
                const finalStatus=actorReplyOutcome(rows);
                const terminal={...saved,status:finalStatus,actor_turn_closed:true,agent_task_ref:key,
                  ...(safeAgentRunId(generated?.agent_run_id)?{agent_run_id:generated.agent_run_id}:{})};
                store.write(key,terminal);
                await observeTerminalActorActions(key,terminal);
              }else store.write(key,{...saved,status:'pending',turn_closed:false,actor_turn_closed:true,actor_actions:[],
                reason:'actor_no_action',generation_attempts:MAX_GENERATION_ATTEMPTS,attempt_exhausted:true,diagnostic:'actor_no_action'});
            }
            processedMessages++;return;
          }
          const actionAttempted=v2ActionWasAttempted(saved);
          store.write(key,{...job,...saved,input_sha256:hash,status:'pending',reason:'actor_turn_incomplete',actor_protocol:2,turn_closed:false,
            generation_attempts:MAX_GENERATION_ATTEMPTS,attempt_exhausted:true,
            diagnostic:actionAttempted?'action_already_attempted':'actor_turn_incomplete',...metadata});
          processedMessages++;rejectedMessages++;return;
        }
        if(generated?.status==='acted'){
          if(actorProtocol===2){
            const action=generated.action??{};const rows=Array.isArray(action.actions)?action.actions:[];
            const saved=store.read(key)??job;const merged=[...(saved.actor_actions??[])];
            for(const row of rows){const i=merged.findIndex(item=>item.action_id===row.action_id);if(i>=0)merged[i]=row;else merged.push(row);}
            if(action.turn_closed===true&&merged.length===0){
              store.write(key,{...saved,actor_protocol:2,turn_closed:false,actor_turn_closed:true,actor_actions:[],
                status:'pending',reason:'actor_no_action',generation_attempts:MAX_GENERATION_ATTEMPTS,attempt_exhausted:true,
                diagnostic:'actor_no_action',...metadata});
              processedMessages++;rejectedMessages++;return;
            }
            const terminal={...saved,agent_task_ref:key,actor_protocol:2,turn_closed:action.turn_closed===true,actor_actions:merged,
              ...(safeAgentRunId(generated.agent_run_id)?{agent_run_id:generated.agent_run_id}:{}),
              ...(action.turn_closed===true?{status:actorReplyOutcome(merged),actor_turn_closed:true}:{}) ,...metadata};
            store.write(key,terminal);
            if(action.turn_closed===true)await observeTerminalActorActions(key,terminal);
            processedMessages++;return;
          }
          if(!terminalReceipt()){
            await actions.observe();
            const closed=await actions.close({reason:'nothing_to_add',runId:generated.agent_run_id});
            if(closed?.status!=='silent'&&!terminalReceipt())throw new PrivateWorkerError('character_terminal_missing');
          }
          return;
        }
        if (generated && typeof generated === 'object' && !Array.isArray(generated)) {
          reply = generated.reply;
          agentRunId = typeof generated.agent_run_id === 'string' ? generated.agent_run_id : null;
        } else reply = generated;
      }
      catch (error) {
        const beforeFailure=store.read(key)??{};
        if(actorProtocol===2&&beforeFailure.turn_closed===true){
          const rows=beforeFailure.actor_actions??[];
          const finalStatus=actorReplyOutcome(rows);
          const terminal={...beforeFailure,status:finalStatus,text:undefined,reply:undefined,agent_task_ref:key,actor_protocol:2,turn_closed:true,
            reason:finalStatus==='silent'?(beforeFailure.reason??'character_silent'):beforeFailure.reason,...metadata};
          store.write(key,terminal);await observeTerminalActorActions(key,terminal);processedMessages++;return;
        }
        if(terminalReceipt())return;
        const failure = safeModelFailureFields(JSON.stringify({ status: 'refused', category: error?.category,
          phase: error?.phase, agent_run_id: error?.agent_run_id }));
        const interruptedRunId = failure.agent_run_id ?? null;
        const persisted=store.read(key)??beforeFailure;
        const actionAttempted=actorProtocol===2&&(persisted.actor_actions??[]).some(row=>['accepted','unknown','attempting'].includes(row.status));
        const exhausted = actionAttempted||job.generation_attempts >= MAX_GENERATION_ATTEMPTS;
        store.write(key, { ...job,...persisted,input_sha256: hash, status: 'pending', reason: 'generation_interrupted',
          ...(interruptedRunId?{agent_task_ref:key,agent_run_id:interruptedRunId}:{}),
          ...(failure.category?{generation_error_category:failure.category}:{}),
          ...(failure.phase?{generation_error_phase:failure.phase}:{}),
          ...(exhausted?{attempt_exhausted:true,diagnostic:actionAttempted?'action_already_attempted':'generation_attempts_exhausted'}:{}),
          ...feedbackFields(), ...metadata });
        if(failure.category==='native_thread_archived'&&failure.phase==='thread/resume'&&!actionAttempted){
          store.write(key,{...store.read(key),status:'refused',reason:'native_thread_archived',attempt_exhausted:true});
          if(interruptedRunId)try{await visibleDelivery({root,sessionId,taskRef:key,stage:'interrupted',runId:interruptedRunId});}catch{}
          processedMessages++;rejectedMessages++;return;
        }
        if (interruptedRunId) try { await visibleDelivery({ root, sessionId, taskRef: key, stage: 'interrupted', runId: interruptedRunId }); } catch {}
        processedMessages++;
        rejectedMessages++;
        if (!exhausted && epoch === myEpoch && !stopping && !runStopRequested()
          && configurationMatches()) {
          queue.push({ key, id, text: currentText, epochAtEnqueue: myEpoch });
        }
        return;
      }
      if (epoch !== myEpoch || stopping || runStopRequested()) {
        cancelCurrent('control_changed');
        processedMessages++;
        return;
      }
      if (typeof reply !== 'string' || !reply.trim() || Array.from(reply).length > MAX_TEXT) {
        store.write(key, { input_sha256: hash, status: 'refused', reason: 'reply_invalid', ...feedbackFields(), ...metadata });
        processedMessages++;
        rejectedMessages++;
        return;
      }
      history.push({ role: 'user', content: currentText, sourceKey:key, sourceDigest:hash },
        { role: 'assistant', content: reply, sourceKey:key, sourceDigest:hash });
      if (history.length > MAX_HISTORY) history.splice(0, history.length - MAX_HISTORY);
    }
    await deliverBoundReply(reply,agentRunId);
  }

  function makeRecoveredItem(key, job) {
    const id = messageIdFromKey(key);
    if (id === null) return null;
    const command = typeof job.text === 'string' ? job.text.trim() : '';
    const controlAction = job.control_action
      ?? (PAUSE_COMMANDS.has(command) ? 'pause' : RESUME_COMMANDS.has(command) ? 'resume' : null);
    const controlReply = job.control_reply
      ?? (controlAction === 'pause' ? '好，我先安静下来。你来找我时我还在。'
        : controlAction === 'resume' ? '好，我恢复主动联系啦。' : null);
    return {
      key, id, text: typeof job.text === 'string' ? job.text : null,
      fixedReply: typeof controlReply === 'string' ? controlReply : null,
      controlPromise: controlPromises.get(key) ?? null,
      epochAtEnqueue: Number.isSafeInteger(job.worker_epoch) ? job.worker_epoch : epoch,
      controlAction,
    };
  }

  function fillQueueFromDisk() {
    if (queue.length >= MAX_QUEUE || stopping) return;
    const candidates = [];
    for (const file of fs.readdirSync(path.join(store.base, 'events'))) {
      if (!/^[pn][0-9a-z]+\.json$/.test(file)) continue;
      const key = file.slice(0, -5);
      if (scheduledKeys.has(key)) continue;
      const job = store.read(key);
      if (!job || !['pending', 'generating', 'reply_ready'].includes(job.status)) continue;
      if (v2ActionWasAttempted(job)) {
        store.write(key, exhaustV2ActionAttempt(job));
        continue;
      }
      const attempts = generationAttemptsFor(job);
      if (job.attempt_exhausted === true || attempts >= MAX_GENERATION_ATTEMPTS) {
        if (job.attempt_exhausted !== true) store.write(key, { ...job, status: 'pending', reason: 'generation_interrupted',
          generation_attempts: attempts, attempt_exhausted: true, diagnostic: 'generation_attempts_exhausted' });
        continue;
      }
      candidates.push({ key, job });
    }
    candidates.sort((a, b) => String(a.job.created_at ?? '').localeCompare(String(b.job.created_at ?? '')) || a.key.localeCompare(b.key));
    for (const { key, job } of candidates) {
      if (queue.length >= MAX_QUEUE) break;
      const item = makeRecoveredItem(key, job);
      if (!item) continue;
      if (item.controlAction && !controlPromises.has(key)) {
        item.controlPromise = Promise.resolve().then(() => controlRuntimeFn(root, sessionId, item.controlAction));
        controlPromises.set(key, item.controlPromise);
      }
      queue.push(item);
      ensureEventTurns()?.admitMessage(key);
      scheduledKeys.add(key);
    }
  }

  function schedule(item) {
    if (stopping) return false;
    const key = item.key ?? signedMessageKey(item.id);
    if (!key || scheduledKeys.has(key)) return true;
    if (queue.length >= MAX_QUEUE) return false;
    const queued = { ...item, key };
    ensureEventTurns();publishInternal();eventTurns?.admitMessage(key);
    queue.push(queued);
    scheduledKeys.add(key);
    chain = chain.then(async () => {
      while (queue.length && !stopping) {
        const next = queue.shift();
        const execute=queuedEvent=>processMessage(next,queuedEvent);
        try {
          if(eventTurns)await eventTurns.message(next.key,execute);else await execute();
          requestStoredEpisodeFinalization(next.key);
        } finally {
          scheduledKeys.delete(next.key);
        }
        fillQueueFromDisk();
      }
    }).catch(error => {
      stopOnDispatchFailure(error);
    });
    finishTask(chain);
    return true;
  }

function persistIncoming(id, text, { controlAction = null, controlReply = null, workerEpoch = epoch, eventTime = null,
  inputDigest = null, inboundEnvelope = null, learningV1 = false, senderId = null } = {}) {
    const key = signedMessageKey(id);
    if (!key) return { status: 'invalid' };
    const hash = typeof inputDigest === 'string' && /^[a-f0-9]{64}$/.test(inputDigest) ? inputDigest : inputHash(text);
    const archived = store.ledger.lookup(key);
    if (archived.status === 'found') return archived.input_sha256 === hash ? { status: 'duplicate', key } : { status: 'conflict', key };
    if (archived.status === 'invalid') return { status: 'error', key };
    const existing = store.read(key);
    if (existing) return existing.input_sha256 === hash ? { status: 'duplicate', key, job: existing } : { status: 'conflict', key };
    const createdAt = new Date().toISOString();
    const occurredAt = Number.isFinite(eventTime) && eventTime > 0
      ? new Date(eventTime * 1000).toISOString() : createdAt;
  const job = {
      key, message_id:id, input_sha256: hash, status: 'pending', text, created_at: createdAt,
      occurred_at: occurredAt, source_ref: `qq-message-id:${id};occurred_at:${occurredAt}`,
      ...(Number.isSafeInteger(eventTime)?{event_time:eventTime}:{}),...(senderId?{sender_id:String(senderId)}:{}),
      worker_epoch: workerEpoch, ...(inboundEnvelope ? { inbound_envelope: inboundEnvelope } : {}),
      ...(controlAction ? { control_action: controlAction, control_reply: controlReply } : {}),
      ...(learningV1===true?{learning_v1:true}:{}),
    };
    const result = store.create(key, job);
    if(result==='created')try{recordEpisodeMessage({db:store.ledger.db,scope:episodeScope,sourceId:key,digest:hash,
      senderId:String(senderId??initialConfig.qq.master_qq),role:'user',content:String(text??''),envelope:{occurredAt:occurredAt}});}catch{episodeRecordErrors++;}
    if (result === 'capacity') return { status: 'capacity', key };
    if (result === 'created') return { status: 'created', key, job };
    const raced = store.read(key);
    if (raced) return raced.input_sha256 === hash ? { status: 'duplicate', key, job: raced } : { status: 'conflict', key };
    return { status: 'error', key };
  }

  function ensureLearningObservation(job) {
    if(job?.learning_v1!==true)return Promise.resolve(null);
    const key=String(job.key??'');
    if(learningPromises.has(key))return learningPromises.get(key);
    const envelope=job.inbound_envelope;
    if(!envelope||typeof envelope.ownText!=='string'||!job.sender_id)return Promise.resolve({status:'refused',code:'invalid_source'});
    const promise=learning.observe({source_id:String(job.message_id??key),digest:String(job.input_sha256??''),
      sender_id:String(job.sender_id),text:envelope.ownText.slice(0,1200),
      ...(Number.isSafeInteger(job.event_time)?{time:new Date(job.event_time*1000).toISOString()}:{})});
    learningPromises.set(key,promise);
    promise.finally(()=>{if(learningPromises.get(key)===promise)learningPromises.delete(key);}).catch(()=>{});
    return promise;
  }
  function markLearning(job) { void ensureLearningObservation(job);return job; }

  function markStorageFull() {
    storageBlocked = true;
    intakeClosed = true;
    storageRejectedMessages++;
    writeStorageLimitMarker();
  }

  function writeStorageLimitMarker() {
    try {
      durableJson(path.join(store.base, 'storage-limit.json'), {
        capacity: MAX_STORED_JOBS, rejected: storageRejectedMessages, at: new Date().toISOString(),
      });
    } catch {}
  }

  const intakeCounts={observed:0,accepted:0,binding_rejected:0,control_rejected:0,participation_rejected:0};
  const wireCounts={frames:0,api_responses:0,private_events:0,group_events:0,meta_events:0};
  let lastPrivateShape=null;
  function observeRaw(raw){
    wireCounts.frames++;
    try{
      const value=JSON.parse(typeof raw==='string'?raw:Buffer.from(raw).toString('utf8'));
      if(value.echo!==undefined)wireCounts.api_responses++;
      if(value.message_type==='private')wireCounts.private_events++;
      if(value.message_type==='group')wireCounts.group_events++;
      if(value.post_type==='meta_event')wireCounts.meta_events++;
      if(value.message_type==='private')lastPrivateShape={at:new Date().toISOString(),event_time:Number.isSafeInteger(value.time)?value.time:null,
        post_type:value.post_type==='message'?'message':value.post_type==='message_sent'?'message_sent':'other',
        self_matches:String(value.self_id)===initialConfig.qq.bot_qq,peer_matches:String(value.user_id)===initialConfig.qq.master_qq,
        sender_matches:value.sender?.user_id===undefined||String(value.sender.user_id)===initialConfig.qq.master_qq,
        group_field_present:value.group_id!==undefined,id_is_integer:Number.isSafeInteger(value.message_id),raw_is_string:typeof value.raw_message==='string'};
      durableJson(path.join(store.base,'wire-diagnostic.json'),{at:new Date().toISOString(),session_id:sessionId,counts:wireCounts,
        last_private_shape:lastPrivateShape,
        last_kind:value.echo!==undefined?'api_response':value.post_type==='meta_event'?'meta':value.message_type==='private'?'private':value.message_type==='group'?'group':'other',
        ...(value.message_type==='private'?{private_shape:{post_type:value.post_type==='message'?'message':value.post_type==='message_sent'?'message_sent':'other',
          self_matches:String(value.self_id)===initialConfig.qq.bot_qq,peer_matches:String(value.user_id)===initialConfig.qq.master_qq,
          sender_matches:value.sender?.user_id===undefined||String(value.sender.user_id)===initialConfig.qq.master_qq,
          group_field_present:value.group_id!==undefined,id_is_integer:Number.isSafeInteger(value.message_id),raw_is_string:typeof value.raw_message==='string'}}:{})});
    }catch{}
  }
  function recordIntake(outcome,event){
    intakeCounts.observed++;intakeCounts[outcome]++;
    try{durableJson(path.join(store.base,'intake-diagnostic.json'),{at:new Date().toISOString(),session_id:sessionId,
      counts:intakeCounts,last_outcome:outcome,event_time:Number.isSafeInteger(event?.time)?event.time:null,
      source_kind:event?.post_type==='message_sent'?'self_sent':event?.post_type==='message'?'message':'other'});}catch{}
  }
  async function handleEvent(event) {
    if (stopping || runStopRequested() || !configurationMatches()
      ) {recordIntake('control_rejected',event);return;}
    if(!allowedEvent(event,initialConfig)){recordIntake('binding_rejected',event);return;}
    const inboundScope={sessionId,kind:'private',conversationId:initialConfig.qq.master_qq,botId:initialConfig.qq.bot_qq};
    const inbound=normalizeInbound(event,inboundScope);
    if(inbound.status!=='ok'){recordIntake('binding_rejected',event);return;}
    event={...event,raw_message:inbound.ownText,inbound_envelope:inbound};
    const participation = decideParticipation({ event,
      session: { sessionId, targetType: 'private', targetId: initialConfig.qq.master_qq, enabled: true },
      config: { botId: initialConfig.qq.bot_qq, privateUserId: initialConfig.qq.master_qq } });
    if (participation.action !== 'reply') {recordIntake('participation_rejected',event);return;}
    recordIntake('accepted',event);
    receivedMessages++;
    if (storageBlocked) { storageRejectedMessages++; writeStorageLimitMarker(); return; }
    if (intakeClosed) { ignoredAfterLimit++; return; }
    const rendered=renderInboundText(inbound,{maxChars:12000});
    const text=(Array.from(inbound.ownText??'').length>MAX_TEXT||Array.from(rendered).length>MAX_TEXT)
      ?'x'.repeat(MAX_TEXT+1):(rendered||(characterConnectionFile(root)?'[非文本消息；当前未解析媒体内容]':''));
    if (!text) return;
    const id = Number(event.message_id);
    const command = cleanText(inbound.ownText).trim();
    const persistOptions={workerEpoch:epoch,eventTime:event.time,senderId:event.user_id,
      inputDigest:hasInboundAttachments(inbound)?inbound.contentHash:inputHash(text),inboundEnvelope:inbound};
    if (STOP_COMMANDS.has(command)) {
      const persisted = persistIncoming(id, text, persistOptions);
      if (persisted.status === 'capacity') { markStorageFull(); return; }
      if (persisted.status === 'conflict') { conflictingMessages++; return; }
      if (persisted.status === 'duplicate') { duplicateMessages++; return; }
      if (persisted.status !== 'created') { rejectedMessages++; return; }
      durableMessages++;
      const marker = { role: 'qq_private_worker_user_stop', thread_id: sessionId, route_hash: routeIdentityHash(sessionId, initialConfig),
        source_message_id: id, occurred_at: persisted.job.occurred_at, stopped_at: new Date().toISOString() };
      const markerPath = path.join(root, USER_STOP_FILE);
      try {
        const fd = fs.openSync(markerPath, 'wx', 0o600);
        try { fs.writeFileSync(fd, `${JSON.stringify(marker)}\n`, 'utf8'); fs.fsyncSync(fd); } finally { fs.closeSync(fd); }
      } catch (error) {
        if (error?.code !== 'EEXIST') { rejectedMessages++; return; }
      }
      stopping = true; stopReason = 'user_stopped'; epoch++;
      store.write(persisted.key, { ...persisted.job, status: 'stopped', text: undefined });
      try { await controlRuntimeFn(root, sessionId, 'pause'); } catch { stopReason = 'user_stopped_pause_failed'; }
      processedMessages++;
      if (durableMessages >= maxMessages) intakeClosed = true;
      return;
    }
    if (PAUSE_COMMANDS.has(command) || RESUME_COMMANDS.has(command)) {
      const action = PAUSE_COMMANDS.has(command) ? 'pause' : 'resume';
      const feedback = action === 'pause' ? '好，我先安静下来。你来找我时我还在。' : '好，我恢复主动联系啦。';
      const workerEpoch = epoch + 1;
      const persisted = persistIncoming(id, text, {...persistOptions,controlAction: action, controlReply: feedback, workerEpoch });
      if (persisted.status === 'capacity') { markStorageFull(); return; }
      if (persisted.status === 'conflict') { conflictingMessages++; return; }
      if (persisted.status === 'duplicate') { duplicateMessages++; return; }
      if (persisted.status !== 'created') { rejectedMessages++; return; }
      durableMessages++;
      epoch = workerEpoch;
      const task = Promise.resolve().then(() => controlRuntimeFn(root, sessionId, action));
      controlPromises.set(persisted.key, task);
      const item = { key: persisted.key, id, text, fixedReply: feedback, controlPromise: task, epochAtEnqueue: epoch };
      schedule(item);
      if (durableMessages >= maxMessages) intakeClosed = true;
      return;
    }
    const persisted = persistIncoming(id, text, {...persistOptions,learningV1:true});
    if (persisted.status === 'capacity') {
      markStorageFull();
      return;
    }
    if (persisted.status === 'conflict') { conflictingMessages++; return; }
    if (persisted.status === 'duplicate') { duplicateMessages++; return; }
    if (persisted.status !== 'created') { rejectedMessages++; return; }
    durableMessages++;
    markLearning(persisted.job);schedule({ key: persisted.key, id, text, epochAtEnqueue: epoch });
    if (durableMessages >= maxMessages) intakeClosed = true;
  }

  let failurePhase = 'transport_init';
  try {
    if(internalOnly){
      if(!ownsInternalEvents)return {status:'internal_owner_mismatch'};
      await refreshInternalHeartbeatControl();
      failurePhase='internal_event_open';
      ensureEventTurns();
    }else{
    transport = await transportFactory({observeRaw});
    try { await transport.connect(); } catch { stopReason = 'transport_unavailable'; stopping = true; }
    if (stopping) return { status: stopReason };
    let login;
    try { login = await transport.getLoginInfo(); }
    catch (error) {
      stopReason = transport.isTransportFailure?.(error) ? 'transport_unavailable' : 'login_info_failed';
      stopping = true;
      return { status: stopReason };
    }
    if (String(login?.user_id) !== initialConfig.qq.bot_qq) return { status: 'identity_mismatch' };
    if (!configurationMatches()) return { status: 'config_changed' };
    try { unsubscribeClose = transport.onClose?.(() => {
      if (stopping) return;
      transportClosed = true; stopping = true; stopReason = 'transport_closed'; epoch++;
      try { unsubscribe?.(); } catch {}
    }) ?? (() => {}); } catch { return { status: 'transport_monitor_unavailable' }; }
    if (transport.isConnected?.() === false) return { status: 'transport_closed' };
    try { reconcileAcceptedFiles(store.events, store.ledger, key => {
      const job=store.read(key);
      if(job?.status==='accepted')store.onPersisted(key,job);
      return job;
    }); }
    catch { return { status: 'archive_reconcile_failed' }; }
    failurePhase = 'event_recovery';
    ensureEventTurns();
    // A model turn may await for longer than a dice slot. The same owner
    // publishes only the slot's durable event here; the regular chain claims it.
    if(internalTurns||dailyLearningRunner){
      moodTimer=setInterval(()=>{
        try{if(internalTurns&&tickDailyMood())eventTurns.registerInternal();pulseDailyLearning();}
        catch(error){stopOnDispatchFailure(error instanceof EventDispatchError?error:new EventDispatchError('mood_tick',error));}
      },1000);
      moodTimer.unref();
    }
    unsubscribe = transport.onPrivateMessage(event => {
      finishTask(handleEvent(event).catch(error=>{
        if (!stopOnDispatchFailure(error)) throw error;
      }));
    });
    if (transport.isConnected?.() === false || transportClosed) return { status: 'transport_closed' };
    stderr.write('QQ_PRIVATE_WORKER_READY\n');
    failurePhase = 'job_recovery';
    const recoverable = [];
    for (const file of fs.readdirSync(path.join(store.base, 'events'))) {
      if (!/^[pn][0-9a-z]+\.json$/.test(file)) continue;
      const key = file.slice(0, -5);
      const job = store.read(key);
      if (!job || !['pending', 'generating', 'reply_ready'].includes(job.status)) continue;
      if (v2ActionWasAttempted(job)) {
        store.write(key, exhaustV2ActionAttempt(job));
        continue;
      }
      const attempts = generationAttemptsFor(job);
      if (job.attempt_exhausted === true || attempts >= MAX_GENERATION_ATTEMPTS) {
        if (job.attempt_exhausted !== true) store.write(key, { ...job, status: 'pending', reason: 'generation_interrupted',
          generation_attempts: attempts, attempt_exhausted: true, diagnostic: 'generation_attempts_exhausted' });
        continue;
      }
      recoverable.push({ key, job });
    }
    recoverable.sort((a, b) => String(a.job.created_at ?? '').localeCompare(String(b.job.created_at ?? '')) || a.key.localeCompare(b.key));
    for (const { key, job } of recoverable) {
      const command = typeof job.text === 'string' ? job.text.trim() : '';
      const controlAction = job.control_action
        ?? (PAUSE_COMMANDS.has(command) ? 'pause' : RESUME_COMMANDS.has(command) ? 'resume' : null);
      if (controlAction) epoch++;
      const controlReply = job.control_reply
        ?? (controlAction === 'pause' ? '好，我先安静下来。你来找我时我还在。'
          : controlAction === 'resume' ? '好，我恢复主动联系啦。' : undefined);
      const updated = { ...job, worker_epoch: epoch,
        ...(controlAction ? { control_action: controlAction, control_reply: controlReply } : {}) };
      store.write(key, updated);
      const item = makeRecoveredItem(key, updated);
      if (item) schedule(item);
    }
    const inboxDir = path.join(root, 'qq-inbox');
    const inboxPath = path.join(inboxDir, 'first-private-input.json');
    try {
      const inboxDirStat = fs.lstatSync(inboxDir);
      if (inboxDirStat.isSymbolicLink() || !inboxDirStat.isDirectory()
        || !fs.realpathSync(inboxDir).startsWith(`${root}${path.sep}`)) throw new Error('inbox path invalid');
      const inboxStat = fs.lstatSync(inboxPath);
      if (inboxStat.isFile() && !inboxStat.isSymbolicLink()) {
        const inbox = JSON.parse(fs.readFileSync(inboxPath, 'utf8'));
        if (inbox.thread_id === sessionId && inbox.bot_qq === initialConfig.qq.bot_qq
          && inbox.master_qq === initialConfig.qq.master_qq && Number.isSafeInteger(inbox.message_id)
          && typeof inbox.text === 'string') {
          const clean = cleanText(inbox.text);
          if (clean && configurationMatches()) {
            receivedMessages++;
            const key = signedMessageKey(inbox.message_id);
            const persisted = persistIncoming(inbox.message_id, clean, { workerEpoch: epoch });
            if (persisted.status === 'created') {
              durableMessages++;
              if (durableMessages >= maxMessages) intakeClosed = true;
            } else if (persisted.status === 'duplicate') duplicateMessages++;
            else if (persisted.status === 'conflict') conflictingMessages++;
            else if (persisted.status === 'capacity') markStorageFull();
            else rejectedMessages++;
            const existing = persisted.job ?? store.read(key);
            if (persisted.status !== 'capacity' && existing?.input_sha256 === inputHash(clean)) {
              try { fs.unlinkSync(inboxPath); } catch {}
              if (['pending', 'generating', 'reply_ready'].includes(existing.status)) {
                schedule({ key, id: inbox.message_id, text: clean, epochAtEnqueue: epoch });
              }
            }
          }
        }
      }
    } catch (error) { if(error instanceof EventDispatchError)throw error; }
    }
    failurePhase = 'queue_reconcile';
    if(!internalOnly||enablePersonalActivity)eventTurns?.reconcileQueued();
    while (!stopping && clock() < deadline && !runStopRequested()&&(!internalOnly||!internalStopRequested())) {
      if(internalOnly){
        if(clock()>=nextInternalHeartbeatControlCheck)await refreshInternalHeartbeatControl();
        const moodReason=!heartbeatEnabled()||!internalHeartbeatControl.enabled?'heartbeat_disabled':internalHeartbeatControl.paused?'paused':
          !dailyMoodEnabled(moodProfile)?'daily_mood_disabled':!Number.isFinite(moodHeartbeatNextSlot)?'waiting_rules':null;
        onRuntimeStatus({last_tick_at:new Date(clock()).toISOString(),next_tick_at:new Date(clock()+1000).toISOString(),
          next_slot_at:moodActive()&&Number.isFinite(moodHeartbeatNextSlot)?new Date(moodHeartbeatNextSlot).toISOString():null,
          current_operation:internalEventOperation??(dailyLearningChecking||dailyLearningRunner?.busy()?'daily_learning'
            :wakeLearningRunner?.busy()?'wake_learning':enablePersonalActivity&&characterTasks?.busy?'personal_activity':null),reason:moodReason});
      }
      failurePhase = 'worker_tick';
      recoverStoredCuriosity();
      if(ownsInternalEvents&&!moodActive()&&heartbeatOptIn&&clock()>=nextHeartbeatAt){
        nextHeartbeatAt=clock()+60_000;
        const scheduled=chain.then(scheduleHeartbeat);
        chain=scheduled.catch(error=>{if(!stopOnDispatchFailure(error))observeHeartbeat('scheduler_fault');});
        await chain;
      }
      if(eventTurns){
        failurePhase = 'internal_event_dispatch';
        publishInternal();
        const internalPending=internalOnly?eventTurns.pendingInternal?.():null;
        if(internalOnly&&internalPending){internalEventOperation=internalPending.kind;reportInternalOperation();}
        const internalTurn=chain.then(()=>eventTurns.drainInternal());
        chain=internalTurn.catch(()=>{});
        try{await internalTurn;}
        finally{if(internalOnly){internalEventOperation=null;reportInternalOperation();}}
      }
      if(internalOnly)pulseDailyLearning();
      if((!internalOnly||enablePersonalActivity)&&getCharacterTasks()){
        failurePhase = 'task_result_dispatch';
        const resultTurn=chain.then(()=>{ensureEventTurns()?.reconcileQueued();return getCharacterTasks().drain(eventTurns?.resultHooks());});
        chain=resultTurn.catch(()=>{});await resultTurn;
      }
      if(clock()>=nextEpisodeMaintenanceAt&&queue.length===0&&pendingTasks.size===0&&!characterTasks?.busy){
        nextEpisodeMaintenanceAt=clock()+30000;void episodeFinalizer.requestMaintenance();
        const organizer=desktopExperience&&experienceCycle++%2===1?desktopExperience:experience;
        void organizer.drain();
      }
      if(!internalOnly&&internalOwner==='personal_runtime')await drainPersonalRuntimeOutbox();
      if (runStopRequested()||internalOnly&&internalStopRequested()) { stopReason = internalOnly&&internalStopRequested()?'managed_stop':'stopped'; break; }
      if (intakeClosed && queue.length === 0) {
        await chain;
        if (queue.length === 0&&!characterTasks?.busy&&!internalTurns?.busy()) { stopping = true; break; }
      }
      await sleep(250);
    }
    if (dispatchFailure) {
      failurePhase = 'message_dispatch';
      throw dispatchFailure;
    }
    failurePhase = 'worker_shutdown';
    if (!stopReason) stopReason = internalOnly&&internalStopRequested()?'managed_stop':runStopRequested() ? 'stopped' : storageBlocked ? 'storage_limit' : intakeClosed ? 'message_limit' : 'time_limit';
    stopping = true;
    await characterTasks?.finish();
    await internalTurns?.finish();
    epoch++;
    unsubscribe?.(); unsubscribe = () => {};
    await new Promise(resolve => {
      const timer = setTimeout(resolve, 300000);
      Promise.allSettled([...pendingTasks]).then(() => { clearTimeout(timer); resolve(); });
    });
    if(ownsInternalEvents)await growth.finish();
    const stateCounts = { pending: 0, unknown: 0, attempting: 0 };
    for (const file of fs.readdirSync(path.join(store.base, 'events'))) {
      if (!/^[pn][0-9a-z]+\.json$/.test(file)) continue;
      const job = store.read(file.slice(0, -5));
      if (!job) continue;
      if (['pending', 'generating', 'reply_ready'].includes(job.status)) stateCounts.pending++;
      else if (job.status === 'unknown') stateCounts.unknown++;
      else if (job.status === 'attempting') stateCounts.attempting++;
    }
    return {
      status: stopReason, received: receivedMessages, accepted: durableMessages, durable: durableMessages,
      processed: processedMessages, api_accepted: apiAcceptedMessages,
      episode_context_write_errors:episodeRecordErrors,brain_outcome_write_errors:brainRecordErrors,
      pending: stateCounts.pending, unknown: stateCounts.unknown, attempting: stateCounts.attempting,
      duplicates: duplicateMessages, conflicts: conflictingMessages, rejected: rejectedMessages,
      storage_rejected: storageRejectedMessages, ignored_after_limit: ignoredAfterLimit,
    };
  } catch (error) {
    if (error instanceof PrivateWorkerError) return { status: error.message };
    const failureOperation = error instanceof EventDispatchError ? error.operation : null;
    if (failureOperation) error = error.cause;
    const codes = new Set(['ERR_SQLITE_ERROR','ERR_SQLITE_BUSY','EBUSY','EPERM','EACCES','ENOSPC','ENOENT','EIO']);
    const failureFrames = typeof error?.stack === 'string' ? error.stack.split('\n').slice(1).flatMap(line => {
      const frame = /^\s+at .*[/\\]companion-runtime[/\\](companion_[a-z_]+\.mjs:\d{1,6}:\d{1,6})\)?\s*$/.exec(line);
      return frame ? [frame[1]] : [];
    }).slice(0,4) : [];
    return {status:'worker_failed',failure_phase:failurePhase,
      ...(failureOperation ? {failure_operation:failureOperation} : {}),
      failure_code:codes.has(error?.code)?error.code:error instanceof TypeError?'type_error':error instanceof RangeError?'range_error':'unexpected_error',
      ...(failureFrames.length ? {failure_frames:failureFrames} : {}),
      ...(error?.code==='ERR_SQLITE_ERROR'&&Number.isSafeInteger(error.errcode)?{sqlite_code:error.errcode}:{})};
  } finally {
    clearInterval(moodTimer);
    stopping = true;
    epoch++;
    try { unsubscribe?.(); } catch {}
    try { unsubscribeClose?.(); } catch {}
    try { transport?.close?.(); } catch {}
    try { await dailyLearningRunner?.finish(); } catch {}
    try { await wakeLearningRunner?.finish(); } catch {}
    await episodeFinalizer.drain(1000);
    try { await learning.flush(); } catch {}
    try { await codexRecovery; } catch {}
    try { characterTaskStore?.close(); } catch {}
    try { personalOutboxDb?.close(); } catch {}
    try { eventTurns?.close(); } catch {}
    try { store.ledger.close(); } catch {}
    workerLease.release();
  }
}

function parseArgs(argv) {
  const values = new Map();
  let command = '';
  for (let i = 0; i < argv.length; i++) {
    const token = argv[i];
    if (token === 'run') command = token;
    else if (['--root', '--session-id', '--max-seconds', '--max-messages'].includes(token)) values.set(token, argv[++i]);
    else throw new PrivateWorkerError('arguments_invalid');
  }
  if (command !== 'run' || !values.get('--root') || !values.get('--session-id')) throw new PrivateWorkerError('arguments_invalid');
  return {
    root: values.get('--root'), sessionId: values.get('--session-id'),
    maxSeconds: Number(values.get('--max-seconds') ?? 3600), maxMessages: Number(values.get('--max-messages') ?? 20),
  };
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  try {
    const result = await runPrivateWorker(parseArgs(process.argv.slice(2)));
    process.stdout.write(`${JSON.stringify(result)}\n`);
  } catch (error) {
    process.stdout.write(`${JSON.stringify({ status: error instanceof PrivateWorkerError ? error.message : 'worker_failed' })}\n`);
    process.exitCode = 2;
  }
}
