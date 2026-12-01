#!/usr/bin/env node
import {readBrainPublicCharacter} from './companion_brain_character.mjs';
import {projectInboundAddressing} from './companion_brain_scene.mjs';
import {recordBrainOutcome} from './companion_brain_state.mjs';
// Opt-in, group-scoped event worker. No private worker modules or private data are read.
import { createHash, randomUUID } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { spawn, execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { DatabaseSync } from 'node:sqlite';
import { decideParticipation, buildBoundedContext, createParticipationState, recordResponse } from './companion_participation.mjs';
import { DeferredTaskStore, deferredInputHash } from './companion_deferred_tasks.mjs';
import { consumeReadyDeferred, createCharacterTaskRuntime, executeTaskWithDeadline, safeExecutionOutcome } from './companion_deferred_adapter.mjs';
import { createCapabilityRegistry } from './companion_capability_registry.mjs';
import { recordVisibleDelivery, finalizeVisibleEpisode } from './companion_visible_delivery.mjs';
import { capabilityPluginStatus, loadCapabilityPlugin } from './companion_capability_host.mjs';
import { createWorkerActionBridge } from './companion_actor_action_bridge.mjs';
import {collectSticker, resolveSticker, searchStickerChoices, stickerChoices} from './companion_sticker.mjs';
import {bindStickerCollection} from './companion_sticker_collection.mjs';
import {bindDrawingReferences} from './companion_drawing_references.mjs';
import {createExperienceRecorder, observedChatExperience, observedTaskExperience, recallTaskMethod} from './companion_experience.mjs';
import {createLocalSemanticExperienceSelector} from './companion_experience_semantic.mjs';
import {createLocalExperienceRevisionSelector} from './companion_experience_revision.mjs';
import { createBoundCharacterActions, drawingRequestIntent, processCharacterTaskResult, recentCharacterTaskSnapshot, recentDrawingCandidates } from './companion_character_turn.mjs';
import { createLearningAdapter } from './companion_learning.mjs';
import { isolatedQqProfile } from './companion_qq_isolation.mjs';
import { EventDispatchError, openEventTurns } from './companion_event_turn.mjs';
import { relatedPersonaAppearance } from './companion_appearance_context.mjs';
import { conversationMoodWriter,currentDailyMood } from './companion_internal_turns.mjs';
import { createGrowthRuntime } from './companion_growth_runtime.mjs';
import { characterConnectionFile, characterExecutionFinalizerEnabled } from './companion_character_config.mjs';
import { createEpisodeFinalizer } from './companion_episode_finalizer.mjs';
import { runEpisodeArchiveMaintenance } from './companion_episode_maintenance.mjs';
import { normalizeInbound, renderInboundText, asInboundMessageEvent } from './companion_inbound_message.mjs';
import { prepareInboundContent } from './companion_media_content.mjs';
import { findAttachmentsForRole } from './companion_attachment_registry.mjs';
import { createScopedInboundResolver, persistInboundMediaManifest } from './companion_qq_history.mjs';
import { safeAgentRunId, safeModelFailureFields } from './companion_error_boundary.mjs';
import { recordEpisodeMessage,readEpisodeContext,projectEpisodeMessages } from './companion_episode_context.mjs';
import { workerLeaseGraceSeconds, controllerLeaseGraceSeconds } from './companion_group_policy.mjs';
export { workerLeaseGraceSeconds, controllerLeaseGraceSeconds } from './companion_group_policy.mjs';

const PACKAGE_DIR = path.dirname(fileURLToPath(import.meta.url));
const SDK_URL = 'file:///C:/Users/LocalUser/Documents/Codex/2026-08-30/qq-ai-friend-discussion/work/qq-bridge/node_modules/@snowluma/sdk/dist/index.js';
const WS_URL = 'ws://127.0.0.1:3001/';
const LUMA_ROOT = 'C:/apps/Luma';
const INBOUND_CACHE_ROOTS = [path.join(LUMA_ROOT, 'data'), path.join(LUMA_ROOT, 'Temp', 'audio-upload'), path.join(LUMA_ROOT, 'Temp', 'audio-transcode')];
const PYTHON = 'C:/Users/LocalUser/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe';
const MODEL_SCRIPT = path.join(PACKAGE_DIR, 'companion_group_model.py');
const PERSONA_PATH = path.resolve(PACKAGE_DIR,'..','..','outputs','2026-10-27-gpt-companion-roadmap','runtime-data','persona','wakaba_mutsumi.md');
const MAX_TEXT = 1200;
const KEY_RE = /^[pn][0-9a-z]+$/;
const HASH_RE = /^[a-f0-9]{64}$/;
const MAX_GENERATION_ATTEMPTS = 2;
const MAX_EVENTS = 1000;
const NATURAL_BATCH_MS_DEFAULT = 8000;
const NATURAL_COOLDOWN_MS_FLOOR = 10000;
const TERMINAL_STATES = new Set(['accepted','unknown','refused','silent']);
function actorReplyOutcome(actions){
  const replies=(Array.isArray(actions)?actions:[]).filter(row=>row?.kind==='reply');
  if(replies.some(row=>row.status==='unknown'))return 'unknown';
  if(replies.some(row=>row.status==='accepted'))return 'accepted';
  if(replies.some(row=>row.status==='refused'||row.status==='rejected'))return 'refused';
  return 'silent';
}
export class GroupWorkerError extends Error {}

const hash = value => createHash('sha256').update(value, 'utf8').digest('hex');
const id = value => value === undefined || value === null ? '' : String(value).trim();
const naturalCandidateStarted = job => job?.reason==='generation_interrupted'||job?.status==='reply_ready'
  ||typeof job?.model_started_at==='string'||typeof job?.agent_run_id==='string'||typeof job?.agent_task_ref==='string';
const generationAttemptsFor = job => {
  if (Object.hasOwn(job??{},'generation_attempts')) {
    return Number.isSafeInteger(job.generation_attempts)&&job.generation_attempts>=0
      ?job.generation_attempts:MAX_GENERATION_ATTEMPTS;
  }
  // Legacy interrupted rows may predate persisted attempts and run metadata. The reason itself
  // proves that one generation was already tried, so grant at most one continuation.
  return job?.reason==='generation_interrupted'?1:0;
};
const generationRetryExhausted = job => job?.attempt_exhausted===true
  ||job?.reason==='generation_interrupted'&&generationAttemptsFor(job)>=MAX_GENERATION_ATTEMPTS;
const v2ActionWasAttempted = job => job?.actor_protocol===2
  &&Array.isArray(job.actor_actions)
  &&job.actor_actions.some(row=>['attempting','accepted','unknown'].includes(row?.status));
const exhaustV2ActionAttempt = job => {
  if(!v2ActionWasAttempted(job))return job;
  return {...job,status:'pending',reason:'generation_interrupted',attempt_exhausted:true,
    diagnostic:'action_already_attempted',generation_attempts:Math.max(MAX_GENERATION_ATTEMPTS,generationAttemptsFor(job))};
};
function keyFor(value) {
  if (!Number.isSafeInteger(value) || value === 0) return null;
  const n = BigInt(value); return `${n < 0n ? 'n' : 'p'}${(n < 0n ? -n : n).toString(36)}`;
}
function rootDir(value) {
  try { const p = fs.realpathSync(value); if (!fs.statSync(p).isDirectory()) throw 0; return p; }
  catch { throw new GroupWorkerError('root_unavailable'); }
}
function inside(root, full) { const r = path.relative(root, full); return r !== '' && r !== '..' && !r.startsWith(`..${path.sep}`) && !path.isAbsolute(r); }
function checkComponents(root, full, { allowMissingLeaf = false } = {}) {
  if (!inside(root, full)) throw new GroupWorkerError('state_path_invalid');
  const rel = path.relative(root, full).split(path.sep); let cur = root;
  for (let i=0;i<rel.length;i++) {
    cur = path.join(cur, rel[i]);
    try { const s=fs.lstatSync(cur); if (s.isSymbolicLink()) throw 0;
      if (i < rel.length-1 && !s.isDirectory()) throw 0;
    } catch (e) { if (e?.code === 'ENOENT' && allowMissingLeaf && i === rel.length-1) return; throw new GroupWorkerError('state_path_invalid'); }
  }
  if (path.resolve(fs.realpathSync(path.dirname(full))) !== path.resolve(path.dirname(full))) throw new GroupWorkerError('state_path_invalid');
}
function readJson(file) {
  try { const s=fs.lstatSync(file); if (!s.isFile() || s.isSymbolicLink()) throw 0; return JSON.parse(fs.readFileSync(file,'utf8')); }
  catch { throw new GroupWorkerError('config_unavailable'); }
}
function loadConfig(root, sessionId) {
  // Both files are group-only configs; never fall back to private config.
  const worker=readJson(path.join(root,'worker-group.json'));
  const route=readJson(path.join(root,'qq-group.json'));
  if (worker.session_id !== sessionId || route.session_id !== sessionId) return null;
  if (worker.enabled !== true || worker.paused !== false || route.enabled !== true || route.paused !== false) return { disabled:true };
  const groupId=id(worker.group_id), botId=id(route.bot_qq);
  if (!/^[1-9]\d*$/.test(groupId) || !Number.isSafeInteger(Number(groupId))
      || !groupId || !/^[1-9]\d*$/.test(botId) || !Number.isSafeInteger(Number(botId))
      || id(route.group_id) !== groupId || id(route.account_id) !== id(route.bot_qq)) return { disabled:true };
  if(!['quiet','natural','active'].includes(worker.mode??'quiet')
      ||worker.names!==undefined&&(!Array.isArray(worker.names)||worker.names.some(x=>typeof x!=='string'))
      ||worker.current_topic_id!==undefined&&(typeof worker.current_topic_id!=='string'||!worker.current_topic_id.trim())
      ||worker.cooldown_ms!==undefined&&(!Number.isSafeInteger(worker.cooldown_ms)||worker.cooldown_ms<0||worker.cooldown_ms>86400000)
      ||worker.natural_batch_ms!==undefined&&(!Number.isSafeInteger(worker.natural_batch_ms)||worker.natural_batch_ms<0||worker.natural_batch_ms>60000)
      ||worker.activated_at_epoch_seconds!==undefined&&(!Number.isSafeInteger(worker.activated_at_epoch_seconds)||worker.activated_at_epoch_seconds<1)
      ||worker.drawing_enabled!==undefined&&typeof worker.drawing_enabled!=='boolean')return {disabled:true,reason:'worker_config_invalid'};
  let model;
  try { model=readJson(path.join(root,'model-group.json')); }
  catch { return { disabled:true, reason:'model_config_unavailable' }; }
  if(model.session_id!==sessionId||id(model.group_id)!==groupId||id(model.bot_id)!==botId||model.enabled!==true||model.paused!==false
      ||path.resolve(String(model.persona_path??''))!==PERSONA_PATH)
    return { disabled:true, reason:'model_config_mismatch' };
  const identity=hash(JSON.stringify({sessionId,groupId,botId,accountId:id(route.account_id)}));
  const snapshot=hash(JSON.stringify({worker,route,model}));
  return { worker, route, model, sessionId, groupId, botId, identity, snapshot };
}
function sameConfig(a,b) { return !!a && !!b && !b.disabled && a.identity === b.identity && a.snapshot===b.snapshot; }
function configCurrentGuard(root,sessionId,original) { try { return sameConfig(original,loadConfig(root,sessionId)); } catch { return false; } }
function readControl(root,config) {
  const file=path.join(root,'qq-group-worker-state',`control-${config.identity}.json`);
  try {fs.lstatSync(file);}catch(e){if(e?.code==='ENOENT')return {revision:0,paused:false,stopped:false};throw new GroupWorkerError('control_state_invalid');}
  return readControlFile(root,file,config);
}
function stopRequested(root,config) { try {const c=readControl(root,config);return c.paused||c.stopped;}catch{return true;} }
function sendAuthorized(config) { return config.route.send_enabled===true && typeof config.route.authorization_ref==='string' && !!config.route.authorization_ref.trim(); }
function mkdirSafe(root, dir) {
  if (!fs.existsSync(dir)) fs.mkdirSync(dir,{recursive:false,mode:0o700});
  const s=fs.lstatSync(dir); if (!s.isDirectory() || s.isSymbolicLink() || !inside(root,dir) || fs.realpathSync(dir)!==dir) throw new GroupWorkerError('state_path_invalid');
}
function atomicWrite(file, value) {
  const tmp=`${file}.${process.pid}.${randomUUID()}.tmp`; let fd;
  try { fd=fs.openSync(tmp,'wx',0o600); fs.writeFileSync(fd,`${JSON.stringify(value)}\n`); fs.fsyncSync(fd); fs.closeSync(fd); fd=undefined; fs.renameSync(tmp,file); }
  catch { if(fd!==undefined)try{fs.closeSync(fd)}catch{}; try{fs.unlinkSync(tmp)}catch{}; throw new GroupWorkerError('state_write_failed'); }
}
function createJsonExclusive(file,value) {
  let fd;
  try {fd=fs.openSync(file,'wx',0o600);fs.writeFileSync(fd,`${JSON.stringify(value)}\n`);fs.fsyncSync(fd);return true;}
  catch(error){if(error?.code==='EEXIST')return false;throw new GroupWorkerError('state_write_failed');}
  finally {if(fd!==undefined)try{fs.closeSync(fd)}catch{}}
}
function countJobStatuses(events, ledger=null) {
  const counts={pending:0,unknown:0,attempting:0,accepted:0,refused:0,silent:0};
  try {for(const name of fs.readdirSync(events))if(/^[pn][0-9a-z]+\.json$/.test(name)){try{const file=path.join(events,name),s=fs.lstatSync(file);if(!s.isFile()||s.isSymbolicLink())continue;const row=JSON.parse(fs.readFileSync(file,'utf8'));if(['pending','generating','reply_ready'].includes(row.status))counts.pending++;else if(Object.hasOwn(counts,row.status))counts[row.status]++;}catch{}}}catch{}
  if(ledger)for(const [status,count] of Object.entries(ledger.counts()))if(Object.hasOwn(counts,status))counts[status]+=count;
  return counts;
}
class GroupTerminalLedger {
  constructor(file,identity) {
    this.file=file;this.identity=identity;const stat=(()=>{try{return fs.lstatSync(file)}catch(e){if(e?.code==='ENOENT')return null;throw e;}})();
    if(stat&&(!stat.isFile()||stat.isSymbolicLink()))throw new GroupWorkerError('ledger_path_invalid');
    this.db=new DatabaseSync(file);this.db.exec('PRAGMA journal_mode=DELETE; PRAGMA synchronous=FULL; PRAGMA busy_timeout=5000;');
    this.db.exec('CREATE TABLE IF NOT EXISTS terminal_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL) WITHOUT ROWID; CREATE TABLE IF NOT EXISTS terminal_events(key TEXT PRIMARY KEY,input_hash TEXT NOT NULL,status TEXT NOT NULL,job_json TEXT NOT NULL,terminal_at TEXT NOT NULL) WITHOUT ROWID;');
    const old=this.db.prepare("SELECT value FROM terminal_meta WHERE key='identity'").get();
    if(old&&old.value!==identity)throw new GroupWorkerError('ledger_identity_mismatch');
    if(!old)this.db.prepare("INSERT OR IGNORE INTO terminal_meta(key,value) VALUES('identity',?)").run(identity);
  }
  record(job) {
    if(!job||!KEY_RE.test(job.key)||!HASH_RE.test(job.input_sha256)||!TERMINAL_STATES.has(job.status))throw new GroupWorkerError('ledger_record_invalid');
    const actor=job.actor_protocol===2?{actor_protocol:2,turn_closed:job.turn_closed===true,actor_actions:Array.isArray(job.actor_actions)?job.actor_actions.slice(0,8).map(row=>({
      action_id:row.action_id,kind:row.kind,status:row.status,...(row.receipt_id?{receipt_id:String(row.receipt_id)}:{}),...(row.task_id?{task_id:String(row.task_id)}:{})
    })):[]}:{};
    const compact={key:job.key,identity:this.identity,input_sha256:job.input_sha256,status:job.status,session_id:job.session_id,group_id:job.group_id,bot_qq:job.bot_qq,message_id:job.message_id,reason:job.reason,receipt_id:job.receipt_id,created_at:job.created_at,updated_at:job.updated_at,accepted_at:job.accepted_at,agent_task_ref:job.agent_task_ref,agent_run_id:job.agent_run_id,model_started_at:job.model_started_at,growth_candidate_refs:job.growth_candidate_refs,growth_context_assembled:job.growth_context_assembled,...actor};
    this.db.exec('BEGIN IMMEDIATE');
    try {this.db.prepare('INSERT OR IGNORE INTO terminal_events(key,input_hash,status,job_json,terminal_at) VALUES(?,?,?,?,?)').run(job.key,job.input_sha256,job.status,JSON.stringify(compact),job.updated_at??new Date().toISOString());
      const row=this.db.prepare('SELECT input_hash,status,job_json FROM terminal_events WHERE key=?').get(job.key);
      if(!row||row.input_hash!==job.input_sha256||row.status!==job.status)throw new GroupWorkerError('ledger_conflict');
      const saved=JSON.parse(row.job_json);if(saved.key!==job.key||saved.identity!==this.identity||saved.input_sha256!==job.input_sha256||saved.status!==job.status)throw new GroupWorkerError('ledger_readback_failed');
      this.db.exec('COMMIT');return saved;
    }catch(error){try{this.db.exec('ROLLBACK')}catch{};throw error;}
  }
  read(key){const row=this.db.prepare('SELECT job_json FROM terminal_events WHERE key=?').get(key);if(!row)return null;const job=JSON.parse(row.job_json);if(job.identity!==this.identity||job.key!==key)throw new GroupWorkerError('ledger_readback_failed');return job;}
  counts(){const rows=this.db.prepare('SELECT status,count(*) AS count FROM terminal_events GROUP BY status').all();return Object.fromEntries(rows.map(r=>[r.status,Number(r.count)]));}
  latestModelStartedAt(){return this.db.prepare("SELECT COALESCE(MAX(json_extract(job_json,'$.model_started_at')),'') AS value FROM terminal_events WHERE json_valid(job_json)").get()?.value??'';}
  hasVisibleRun(taskRef,runId){try{return !!this.db.prepare("SELECT 1 FROM visible_agent_runs WHERE source='qq_group' AND task_ref=? AND run_id=? AND status='running'").get(taskRef,runId);}catch{return false;}}
  recentBotMessageIds(limit=30){return this.db.prepare("SELECT job_json FROM terminal_events WHERE status='accepted' ORDER BY terminal_at DESC LIMIT ?").all(limit).map(row=>{try{return String(JSON.parse(row.job_json).receipt_id??'')}catch{return '';}}).filter(value=>/^-?\d+$/.test(value));}
  close(){this.db.close();}
}
function countDeferredInflight(file,sessionId,groupId,botId) {
  try {const s=fs.lstatSync(file);if(!s.isFile()||s.isSymbolicLink())return -1;const db=new DatabaseSync(file);try{return Number(db.prepare("SELECT count(*) AS count FROM deferred_tasks WHERE session_id=? AND group_id=? AND bot_id=? AND status IN ('claimed','delivering')").get(sessionId,groupId,botId).count);}finally{db.close();}}
  catch(e){return e?.code==='ENOENT'?0:-1;}
}
function readTerminalCounts(file,identity) {
  try {const s=fs.lstatSync(file);if(!s.isFile()||s.isSymbolicLink())return {};const db=new DatabaseSync(file);try{const meta=db.prepare("SELECT value FROM terminal_meta WHERE key='identity'").get();if(meta?.value!==identity)return {};return Object.fromEntries(db.prepare('SELECT status,count(*) AS count FROM terminal_events GROUP BY status').all().map(r=>[r.status,Number(r.count)]));}finally{db.close();}}
  catch{return {};}
}
function interruptDeferredRunFromOwner(stateBase,config,owner) {
  if(!owner||owner.drawing_authorized!==true||typeof owner.run_id!=='string'||!HASH_RE.test(owner.config_version??''))return {count:0,reason:'not_applicable'};
  const file=path.join(stateBase,`deferred-${config.identity}.sqlite`);
  try {const s=fs.lstatSync(file);if(!s.isFile()||s.isSymbolicLink())return {count:0,reason:'store_unavailable'};
    const store=new DeferredTaskStore(file);
    try {const scope={sessionId:config.sessionId,groupId:config.groupId,botId:config.botId,configVersion:owner.config_version,enabled:true,paused:false,authorized:true};
      const result=store.interruptRun(owner.run_id,{scope,confirmedStopped:true});return {count:result.count,taskIds:result.taskIds};
    } finally {store.close();}
  }catch{return {count:0,reason:'inflight_requires_reconciliation'};}
}
function stateStore(root, config) {
  const base=path.join(root,'qq-group-worker-state');
  if (!fs.existsSync(base)) fs.mkdirSync(base,{recursive:false,mode:0o700});
  mkdirSafe(root,base);
  const identityFile=path.join(base,'identity.json');
  if (!fs.existsSync(identityFile)) {checkComponents(root,identityFile,{allowMissingLeaf:true});createJsonExclusive(identityFile,{role:'qq_group_worker',identity:config.identity,session_id:config.sessionId,group_id:config.groupId,bot_qq:config.botId});}
  checkComponents(root,identityFile);const old=readJson(identityFile);if(old.role!=='qq_group_worker'||old.identity!==config.identity||old.session_id!==config.sessionId||old.group_id!==config.groupId||old.bot_qq!==config.botId)throw new GroupWorkerError('state_identity_mismatch');
  const events=path.join(base,config.identity); if(!fs.existsSync(events))fs.mkdirSync(events,{recursive:false,mode:0o700}); mkdirSafe(root,events);
  const ledger=new GroupTerminalLedger(path.join(base,`terminal-${config.identity}.sqlite`),config.identity);
  const control=path.join(base,`control-${config.identity}.json`);
  try{fs.lstatSync(control);}catch(e){if(e?.code==='ENOENT'){checkComponents(root,control,{allowMissingLeaf:true});createJsonExclusive(control,{role:'qq_group_worker_control',identity:config.identity,revision:0,paused:false,stopped:false});}else throw new GroupWorkerError('control_state_invalid');}
  readControlFile(root,control,config);
  const store={ base,events,control,ledger, file(key){if(!KEY_RE.test(key))throw new GroupWorkerError('key_invalid');const f=path.join(events,`${key}.json`);checkComponents(root,f,{allowMissingLeaf:true});return f;},
    atCapacity(){return fs.readdirSync(events).filter(n=>/^[pn][0-9a-z]+\.json$/.test(n)).length>=MAX_EVENTS;},
    read(key){const f=this.file(key);try{fs.lstatSync(f);}catch(e){if(e?.code==='ENOENT')return ledger.read(key);throw new GroupWorkerError('state_unavailable');}try{const j=readJson(f);if(j.key!==key||j.identity!==config.identity||!['pending','generating','reply_ready','attempting','accepted','unknown','refused','silent'].includes(j.status)||!HASH_RE.test(j.input_sha256))throw 0;return j;}catch{throw new GroupWorkerError('state_unavailable');}},
    write(key,j){const value={...j,key,identity:config.identity,updated_at:new Date().toISOString()};atomicWrite(this.file(key),value);if(TERMINAL_STATES.has(value.status)){this.onPersisted?.(key,value);ledger.record(value);const saved=ledger.read(key);if(!saved||saved.input_sha256!==value.input_sha256||saved.status!==value.status)throw new GroupWorkerError('ledger_readback_failed');const f=this.file(key);try{const st=fs.lstatSync(f);if(!st.isFile()||st.isSymbolicLink())throw new Error('invalid');fs.unlinkSync(f);}catch(e){if(e?.code!=='ENOENT')throw new GroupWorkerError('terminal_archive_cleanup_failed');}}},
    reconcileTerminal(){for(const name of fs.readdirSync(events))if(/^[pn][0-9a-z]+\.json$/.test(name)){const key=name.slice(0,-5),job=this.read(key);if(job&&TERMINAL_STATES.has(job.status))this.write(key,job);}}};
  return store;
}
function readMaintenancePending(root,store,config) {
  const file=path.join(store.base,`maintenance-pending-${config.identity}.json`);
  try{fs.lstatSync(file);}catch(error){if(error?.code==='ENOENT')return null;throw error;}
  checkComponents(root,file);
  if(fs.statSync(file).size>4096)throw new GroupWorkerError('maintenance_pending_invalid');
  const value=readJson(file);
  const holds=Array.isArray(value)?value:[value];
  if(holds.length<1||holds.length>16)throw new GroupWorkerError('maintenance_pending_invalid');
  const keys=new Set();
  for(const hold of holds){
  if(hold?.role!=='qq_group_pending_hold'||hold.identity!==config.identity
      ||!KEY_RE.test(hold.key??'')||!HASH_RE.test(hold.input_sha256??''))
    throw new GroupWorkerError('maintenance_pending_invalid');
  const job=store.read(hold.key);
  if(job?.status!=='pending'||job.reason!=='generation_interrupted'
      ||job.input_sha256!==hold.input_sha256||!safeAgentRunId(hold.run_id)||job.agent_run_id!==hold.run_id)
    throw new GroupWorkerError('maintenance_pending_invalid');
    keys.add(hold.key);
  }
  return keys;
}
function readControlFile(root,file,config) {
  checkComponents(root,file);const value=readJson(file);
  if(value.role!=='qq_group_worker_control'||value.identity!==config.identity||!Number.isSafeInteger(value.revision)||value.revision<0||typeof value.paused!=='boolean'||typeof value.stopped!=='boolean')throw new GroupWorkerError('control_state_invalid');
  return value;
}
function updateControl(root,config,action) {
  const base=path.join(root,'qq-group-worker-state');if(!fs.existsSync(base))fs.mkdirSync(base,{recursive:false,mode:0o700});mkdirSafe(root,base);
  const file=path.join(base,`control-${config.identity}.json`),lockFile=path.join(base,`control-${config.identity}.lock`),token=randomUUID();
  checkComponents(root,file,{allowMissingLeaf:true});checkComponents(root,lockFile,{allowMissingLeaf:true});let fd;
  try {
    fd=fs.openSync(lockFile,'wx',0o600);fs.writeFileSync(fd,JSON.stringify({role:'qq_group_worker_control_lock',identity:config.identity,owner_token:token}));fs.fsyncSync(fd);
    let prior;try{fs.lstatSync(file);prior=readControlFile(root,file,config);}catch(e){if(e?.code==='ENOENT')prior={revision:0,paused:false,stopped:false};else throw e;}
    if(prior.stopped&&action!=='stop'&&action!=='resume')throw new GroupWorkerError('group_stopped');
    const next={role:'qq_group_worker_control',identity:config.identity,revision:prior.revision+1,paused:action==='pause'||action==='stop',stopped:action==='stop'?true:action==='resume'?false:prior.stopped,updated_at:new Date().toISOString()};
    atomicWrite(file,next);return next;
  }catch(error){if(error instanceof GroupWorkerError)throw error;throw new GroupWorkerError(error?.code==='EEXIST'?'control_locked':'control_update_failed');}
  finally {if(fd!==undefined){let held;try{held=fs.fstatSync(fd)}catch{};try{fs.closeSync(fd)}catch{};try{const s=fs.lstatSync(lockFile),current=JSON.parse(fs.readFileSync(lockFile,'utf8'));if(held&&s.dev===held.dev&&s.ino===held.ino&&current.owner_token===token)fs.unlinkSync(lockFile)}catch{}}}
}
function reclaimStaleLock(store,config) {
  const file=path.join(store.base,`worker-${config.identity}.lock`);let before,record;
  try {before=fs.lstatSync(file);if(!before.isFile()||before.isSymbolicLink())return {status:'refused',reason:'lock_invalid'};record=JSON.parse(fs.readFileSync(file,'utf8'));}
  catch(e){return e?.code==='ENOENT'?{status:'clear'}:{status:'refused',reason:'lock_unreadable'};}
  if(record.role!=='qq_group_worker'||record.script!=='companion_group_worker.mjs'||record.script_path!==fileURLToPath(import.meta.url)
      ||record.root!==path.dirname(store.base)||record.session_id!==config.sessionId||record.identity!==config.identity
      ||!Number.isSafeInteger(record.pid)||record.pid<1||typeof record.owner_token!=='string'||!/^[0-9a-f-]{36}$/i.test(record.owner_token))return {status:'refused',reason:'lock_identity_unknown'};
  try {process.kill(record.pid,0);return {status:'refused',reason:'lock_process_alive'};}
  catch(e){if(e?.code!=='ESRCH')return {status:'refused',reason:'lock_process_unknown'};}
  try {
    const verify=fs.lstatSync(file), reread=JSON.parse(fs.readFileSync(file,'utf8'));
    if(!verify.isFile()||verify.isSymbolicLink()||verify.dev!==before.dev||verify.ino!==before.ino||reread.owner_token!==record.owner_token||reread.pid!==record.pid||reread.identity!==config.identity)return {status:'refused',reason:'lock_replaced'};
    const archive=path.join(store.base,`worker-stale-${record.pid}-${record.owner_token}.json`);checkComponents(store.base,archive,{allowMissingLeaf:true});fs.renameSync(file,archive);return {status:'recovered',archive};
  }catch{return {status:'refused',reason:'lock_changed'};}
}
function lock(store, config, revision, maxSeconds, runId, recoveredOwners=[]) {
  const f=path.join(store.base,`worker-${config.identity}.lock`), token=randomUUID(); checkComponents(store.base,f,{allowMissingLeaf:true});
  let fd; try {fd=fs.openSync(f,'wx',0o600);let state={role:'qq_group_worker',script:'companion_group_worker.mjs',script_path:fileURLToPath(import.meta.url),root:path.dirname(store.base),session_id:config.sessionId,identity:config.identity,config_version:config.snapshot,drawing_authorized:drawingAuthorized(config),run_id:runId,pid:process.pid,owner_token:token,control_revision:revision,started_at:new Date().toISOString(),lease_until:new Date(Date.now()+(maxSeconds+workerLeaseGraceSeconds(config))*1000).toISOString(),authenticated_at:null,received:0};fs.writeFileSync(fd,JSON.stringify(state));fs.fsyncSync(fd);const held=fs.fstatSync(fd);let done=false;
    const writeState=patch=>{state={...state,...patch};fs.ftruncateSync(fd,0);fs.writeSync(fd,JSON.stringify(state),0,'utf8');fs.fsyncSync(fd);};
    return {recoveredOwners,markReady:()=>writeState({authenticated_at:new Date().toISOString(),event_fifo_revision:1,growth_revision:1}),
      touchReceived:source=>writeState({received:state.received+1,latest_received_source:source}),
      markSceneObserved:(anchor,sourceCount)=>writeState({latest_observed_scene:{anchor,source_count:sourceCount,
        observed_at:new Date().toISOString()}}),
      release:()=>{if(done)return;done=true;try{fs.closeSync(fd)}catch{return}try{const s=fs.lstatSync(f);if(s.isFile()&&!s.isSymbolicLink()&&s.dev===held.dev&&s.ino===held.ino&&JSON.parse(fs.readFileSync(f,'utf8')).owner_token===token)fs.unlinkSync(f)}catch{}}};
  }catch{if(fd!==undefined)try{fs.closeSync(fd)}catch{};const recovered=reclaimStaleLock(store,config);if(recovered.status==='recovered'){const owner=readJson(recovered.archive);return lock(store,config,revision,maxSeconds,runId,[...recoveredOwners,owner]);}throw new GroupWorkerError(recovered.reason??'worker_locked');}
}
function observePid(pid) {
  if(!Number.isSafeInteger(pid)||pid<1)return 'unknown';
  try {process.kill(pid,0);return 'alive';}
  catch(error) {if(error?.code==='ESRCH')return 'dead';if(error?.code==='EPERM')return 'alive';return 'unknown';}
}
function verifyWorkerProcess(lock,root,sessionId) {
  if(process.platform==='win32') {
    try {
      const script=`$p=Get-CimInstance Win32_Process -Filter 'ProcessId = ${Number(lock.pid)}'; if($p){[Console]::Out.WriteLine([Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($p.CommandLine)))}`;
      const encoded=execFileSync('powershell.exe',['-NoProfile','-NonInteractive','-Command',script],{encoding:'utf8',windowsHide:true,timeout:5000}).trim();
      if(!encoded)return observePid(lock.pid)==='dead'?'dead':'unknown';const cmd=Buffer.from(encoded,'base64').toString('utf8');
      return cmd.includes(fileURLToPath(import.meta.url))&&cmd.includes(root)&&cmd.includes(sessionId)&&/\brun\b/i.test(cmd)?'verified':'mismatch';
    }catch{return observePid(lock.pid)==='dead'?'dead':'unknown';}
  }
  try {const cmd=fs.readFileSync(`/proc/${lock.pid}/cmdline`,'utf8').replaceAll('\0',' ');return cmd.includes(fileURLToPath(import.meta.url))&&cmd.includes(root)&&cmd.includes(sessionId)&&/\brun\b/.test(cmd)?'verified':'mismatch';}catch{return observePid(lock.pid)==='dead'?'dead':'unknown';}
}
export function observeWorkerProcess(lock,root,sessionId,{pidProbe=observePid,commandProbe=verifyWorkerProcess}={}) {
  const pidState=pidProbe(lock?.pid);
  if(pidState!=='alive')return {pid_state:pidState,identity_state:'not_checked'};
  let identityState='unknown';try{identityState=commandProbe(lock,root,sessionId);}catch{}
  if(!['verified','mismatch','unknown','dead'].includes(identityState))identityState='unknown';
  if(identityState==='dead')return {pid_state:pidProbe(lock?.pid)==='dead'?'dead':'unknown',identity_state:'not_checked'};
  return {pid_state:'alive',identity_state:identityState};
}
export function classifyWorkerStatus({control,observation,leaseValid,lockPresent,deferredInflight=0}) {
  if(control?.stopped)return 'stopped';
  if(control?.paused)return 'paused';
  if(observation?.pid_state==='alive'&&observation.identity_state==='verified'&&leaseValid)return 'running';
  if(deferredInflight!==0)return 'inflight_requires_reconciliation';
  if(lockPresent)return observation?.pid_state==='dead'?'stale_lock':'unknown_owner';
  return 'configured';
}
function plain(text) { return typeof text==='string' ? text.replace(/\[CQ:[^\]]*\]/g,'').trim() : ''; }
function drawingPrompt(text) { const match=typeof text==='string'?text.match(/^\/draw[ \t]+([\s\S]+)$/):null;const prompt=match?.[1]?.trim();return prompt||null; }
function bareDrawingCommand(text,envelope) {
  return !!drawingPrompt(text)&&drawingRequestIntent(text)==='new'
    &&!envelope?.segments?.some(segment=>['image','reply'].includes(segment.type));
}
function drawingAuthorized(config) {return config.worker.drawing_enabled===true&&typeof config.route.drawing_authorization_ref==='string'&&!!config.route.drawing_authorization_ref.trim()&&sendAuthorized(config);}
function hasInboundAttachments(envelope) { return Array.isArray(envelope?.segments) && envelope.segments.some(segment => segment?.type !== 'text'); }
export function selectGroupContextMediaCandidates(candidates,{currentMedia=false}={}) {
  if(currentMedia||!Array.isArray(candidates))return [];
  const selected=[];
  for(const row of candidates){
    if(!row||typeof row!=='object'||Array.isArray(row))continue;
    const {mediaFile,sourceId,senderId,sourceAt}=row;
    if([mediaFile,sourceId,senderId,sourceAt].some(value=>typeof value!=='string'||!value.trim()||value.length>500||/[\u0000-\u001f]/.test(value)))continue;
    selected.push({mediaFile,sourceId,senderId,sourceAt});
    if(selected.length===1)break;
  }
  return selected;
}
export function selectGroupContextTaskResultFiles(files) {
  return Array.isArray(files)?files.filter(value=>typeof value==='string'
    &&/^task-result:[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/.test(value)).slice(0,1):[];
}
function persistInboundManifest(root,envelope,manifest){
  try{return persistInboundMediaManifest(root,envelope,manifest);}
  catch{throw new GroupWorkerError('media_manifest_write_failed');}
}

export function productionDeferredGenerator(root, config, create) {
  if (!drawingAuthorized(config) || config.worker.drawing_runner !== 'codex-native-v1') return null;
  return create ? create({root}) : loadCapabilityPlugin(root,'nai-drawing').then(plugin=>plugin?.capabilities.drawing??null);
}

export async function connectWithDeadline(connect,timeoutMs=6000) {
  let timer;
  try {
    await Promise.race([Promise.resolve().then(connect),new Promise((_,reject)=>{
      timer=setTimeout(()=>reject(new GroupWorkerError('transport_connect_timeout')),timeoutMs);
    })]);
  } catch(error) {
    if(error instanceof GroupWorkerError)throw error;
    throw new GroupWorkerError('transport_connect_failed');
  } finally {clearTimeout(timer);}
}
async function productionTransportFactory() {
  const sdk=await import(SDK_URL);
  const client=new sdk.SnowLumaWebSocketClient({url:WS_URL,reconnect:false,requestTimeoutMs:5000});
  const send=async(groupId,payload)=>{
    let message;
    try{message=buildProductionGroupMessage(payload,sdk);}
    catch{return {status:'rejected',send_state:'not_started',reason:'payload_invalid'};}
    try{
      const response=await client.sendGroupMessage(Number(groupId),message);
      return Number.isSafeInteger(response?.message_id)
        ?{status:'accepted',send_state:'accepted',receiptId:String(response.message_id)}
        :{status:'unknown',send_state:'unconfirmed',reason:'receipt_missing'};
    }catch(error){
      if(typeof sdk.SnowLumaApiError==='function'&&error instanceof sdk.SnowLumaApiError)
        return {status:'rejected',send_state:'rejected',reason:'qq_api_rejected'};
      return {status:'unknown',send_state:'unconfirmed',reason:'qq_transport_unconfirmed'};
    }
  };
  return {connect:()=>connectWithDeadline(()=>client.connect()),getLoginInfo:()=>client.getLoginInfo(),
    onGroupMessage:fn=>client.onGroupMessage(fn),onGroupUpload:fn=>client.onNotice('group_upload',fn),
    createMediaResolver:scope=>createScopedInboundResolver({client,scope,cacheRoots:INBOUND_CACHE_ROOTS}),
    onClose:fn=>client.on('close',fn),close:()=>client.close(),
    sendGroupMessage:(groupId,text)=>send(groupId,{text}),
    sendGroupImage:(groupId,filePath,text)=>send(groupId,{text,artifact:filePath})};
}
export function productionModelGenerator(root,config,{sharedConnectionFile=null,spawnImpl=spawn}={}) {
  if(sharedConnectionFile!==null&&(typeof sharedConnectionFile!=='string'||!path.isAbsolute(sharedConnectionFile)))throw new GroupWorkerError('shared_connection_invalid');
  return async ({messages,agentTaskRef=null,actions=null,mediaFile=null,contextMediaSources=[],contextMediaFiles=[],taskResultImage=null})=>{
    const modelConfig=readJson(path.join(root,'model-group.json'));
    const inheritedSharedFile=characterConnectionFile(root);
    const actorMode=modelConfig.character_actions_enabled===true||inheritedSharedFile!==null;
    if(modelConfig.shared_character_host_enabled!==undefined&&typeof modelConfig.shared_character_host_enabled!=='boolean')throw new GroupWorkerError('shared_connection_invalid');
    const selectedSharedFile=sharedConnectionFile??inheritedSharedFile??(modelConfig.shared_character_host_enabled===true?path.join(root,'shared-host.json'):null);
    if(selectedSharedFile&&!actorMode)throw new GroupWorkerError('character_actions_unavailable');
    if(actorMode&&!actions)throw new GroupWorkerError('character_actions_unavailable');
    const actorProtocol=globalThis.process.env.COMPANION_ACTOR_PROTOCOL==='2'?2:1;
    const bridge=actorMode?await createWorkerActionBridge(actions,{protocol:actorProtocol,sourceTaskRef:agentTaskRef}):null;
    try{return await new Promise((resolve,reject)=>{
    const staging=path.join(root,'staging');
    try {if(!fs.existsSync(staging))fs.mkdirSync(staging,{mode:0o700});const s=fs.lstatSync(staging);if(!s.isDirectory()||s.isSymbolicLink()||fs.realpathSync(staging)!==staging)throw 0;}catch{reject(new GroupWorkerError('staging_unavailable'));return;}
    const token=`group-${process.pid}-${randomUUID()}`, textName=`${token}.txt`, historyName=`${token}-history.json`,
      taskImageName=taskResultImage?`${token}-task-result-image.json`:null;
    const textFile=path.join(staging,textName), historyFile=path.join(staging,historyName);
    const history=messages.slice(0,-1).map(({role,content})=>({role,content}));
    try {fs.writeFileSync(textFile,messages.at(-1)?.content??'',{flag:'wx',mode:0o600});fs.writeFileSync(historyFile,JSON.stringify(history),{flag:'wx',mode:0o600});
      if(taskImageName)fs.writeFileSync(path.join(staging,taskImageName),JSON.stringify(taskResultImage),{flag:'wx',mode:0o600});}
    catch{try{fs.unlinkSync(textFile)}catch{};try{fs.unlinkSync(historyFile)}catch{};reject(new GroupWorkerError('model_input_write_failed'));return;}
    const args=['-X','utf8','-B',MODEL_SCRIPT,'--root',root,'generate','--session-id',config.sessionId,'--group-id',config.groupId,'--bot-id',config.botId,'--text-file',`staging/${textName}`,'--history-file',`staging/${historyName}`,
      ...(typeof mediaFile==='string'&&mediaFile?['--media-file',mediaFile]:[]),
      ...(taskImageName?['--task-result-image-file',`staging/${taskImageName}`]:[]),
      ...(Array.isArray(contextMediaFiles)?contextMediaFiles.slice(0,1).flatMap(value=>typeof value==='string'?['--context-media-file',value]:[]):[]),
      ...(Array.isArray(contextMediaSources)?contextMediaSources.slice(0,1).flatMap(value=>value&&typeof value==='object'
        ?['--context-media-source-json',JSON.stringify(value)]:[]):[]),
      ...(agentTaskRef ? ['--agent-task-ref',agentTaskRef] : []),...(actorMode?['--character-actions']:[]),
      ...(selectedSharedFile?['--shared-connection-file',selectedSharedFile]:[])];
    const child=spawnImpl(PYTHON,args,{cwd:PACKAGE_DIR,windowsHide:true,stdio:['ignore','pipe','ignore'],...(bridge?{env:{...process.env,...bridge.env}}:{})});let out='',settled=false;
    const finish=(error,value)=>{if(settled)return;settled=true;clearTimeout(timer);try{fs.unlinkSync(textFile)}catch{};try{fs.unlinkSync(historyFile)}catch{};
      if(taskImageName)try{fs.unlinkSync(path.join(staging,taskImageName))}catch{};error?reject(error):resolve(value);};
    const timer=setTimeout(()=>{try{child.kill()}catch{};finish(new GroupWorkerError('model_timeout'));},125000);
    child.stdout.setEncoding('utf8');child.stdout.on('data',chunk=>{out+=chunk;if(out.length>65536){try{child.kill()}catch{};finish(new GroupWorkerError('model_output_invalid'));}});
    child.on('error',()=>finish(new GroupWorkerError('model_unavailable')));
    child.on('close',code=>{if(code!==0){const error=new GroupWorkerError('model_failed');Object.assign(error,safeModelFailureFields(out));return finish(error);}try{const result=JSON.parse(out);const run=safeAgentRunId(result.agent_run_id);const runField=run?{agent_run_id:run}:{};if(actorMode){if(result.status!=='acted')throw 0;return finish(null,{status:'acted',action:bridge.result(),...runField,...(Number.isInteger(result.shared_context_window)?{shared_context_window:result.shared_context_window}:{})});}if(result.status==='silent')return finish(null,{status:'silent',...runField});if(result.status!=='generated'||typeof result.reply!=='string')throw 0;finish(null,{status:'generated',reply:result.reply,...runField});}catch{finish(new GroupWorkerError('model_result_invalid'));}});
    });}finally{if(bridge)await bridge.close();}
  };
}
export function buildProductionGroupMessage({text,artifact},sdk) {
  const hasText=typeof text==='string'&&Boolean(text.trim());
  if(artifact!=null){
    if(typeof artifact!=='string'||!artifact.trim()||typeof sdk?.image!=='function')
      throw new GroupWorkerError('group_image_payload_unavailable');
    if(hasText)return sdk.chain().text(text).br().image(artifact);
    return sdk.image(artifact);
  }
  if(hasText&&typeof sdk?.text==='function')return sdk.text(text);
  throw new GroupWorkerError('group_message_payload_unavailable');
}
/**
 * transport: connect/getLoginInfo/onGroupMessage/close; modelGenerator({sessionId,groupId,messages});
 * historyReader({sessionId,groupId,currentMessage,maxMessages}) must return only this group's recent messages.
 * sendReply({sessionId,groupId,eventId,text}) -> {status:'accepted'|'unknown'|'rejected'}.
 */
export async function runGroupWorker({root:rootPath,sessionId,transportFactory,modelGenerator,sendReply,
  deferredGenerator=null,drawingPlugin=null,sendArtifactAvailable=false,
  learningDispatch=null, learningPythonExecutable=PYTHON,brainCharacter=null,
  visibleDelivery=recordVisibleDelivery,
  finalizeEpisode=finalizeVisibleEpisode,
  maintainEpisodeArchive=runEpisodeArchiveMaintenance,
  historyReader=async()=>({status:'unavailable',messages:[]}),prepareInput=prepareInboundContent,stderr=process.stderr,clock=()=>Date.now(),sleep=ms=>new Promise(r=>setTimeout(r,ms)),
  maxSeconds=3600,maxMessages=20,eventFixtureRoot=null}={}) {
  if(!Number.isInteger(maxSeconds)||maxSeconds<1||maxSeconds>86400||!Number.isInteger(maxMessages)||maxMessages<1||maxMessages>100)throw new GroupWorkerError('bounds_invalid');
  const root=rootDir(rootPath), config=loadConfig(root,sessionId);
  if(!config||config.disabled)return {status:config?.disabled?'disabled':'foreign'};
  if(typeof transportFactory!=='function'||typeof modelGenerator!=='function'||typeof sendReply!=='function')throw new GroupWorkerError('adapters_required');
  const store=stateStore(root,config), controlAtStart=readControlFile(root,store.control,config);
  const episodeFinalizer=createEpisodeFinalizer({root,sessionId,enabled:characterExecutionFinalizerEnabled(root),finalize:finalizeEpisode,
    maintain:args=>maintainEpisodeArchive({...args,surface:'group',groupId:config.groupId})});
  const episodeScope=`group:${sessionId}:${config.groupId}:${config.botId}`;
  let eventTurns;
  function ensureEventTurns(){
    if(eventTurns)return eventTurns;
    eventTurns=openEventTurns({root,fixtureRoot:eventFixtureRoot,scope:episodeScope,readJob:key=>store.read(key),
      readTask:id=>{try{return getDeferredStore()?.status(id,{scope:deferredScope()});}catch{return null;}},
      current:()=>!stopping&&clock()<deadline&&controlCurrent()&&configCurrent(),drainResults:()=>deliverDeferred(),
      heldMessage:key=>heldPending?.has(key)===true,internal:(db,profile)=>{
        applyGrowthMood=conversationMoodWriter(db,profile,clock);return growth;
      }});
    eventTurns?.recover();
    return eventTurns;
  }
  if(controlAtStart.paused||controlAtStart.stopped){store.ledger.close();return {status:controlAtStart.stopped?'stopped':'paused'};}
  let heldPending;
  try{heldPending=readMaintenancePending(root,store,config);}
  catch(error){store.ledger.close();throw error;}
  const deferredRunId=`group-${process.pid}-${randomUUID()}`;
  const runRevision=controlAtStart.revision;let lease;
  try{lease=lock(store,config,controlAtStart.revision,maxSeconds,deferredRunId);}catch(error){store.ledger.close();throw error;}
  let transport, unsub=()=>{}, unsubscribeClose=()=>{}, stopping=false, chain=Promise.resolve(), received=0, accepted=0, unknown=0, duplicates=0, conflicts=0, intakeFailures=0, processingFailures=0, lifecycleReason='';
  let dispatchFailure = null;
  function stopOnDispatchFailure(error) {
    if (!(error instanceof EventDispatchError)) return false;
    dispatchFailure ??= error;
    lifecycleReason=error.message;
    stopping=true;
    return true;
  }
  const pending=new Set(), scheduled=new Set(), localHistory=[]; let episodeRecordErrors=0,brainRecordErrors=0; const deadline=clock()+maxSeconds*1000;
  const learning=createLearningAdapter({root,sessionId,kind:'group',conversationId:config.groupId,botId:config.botId,
    pythonExecutable:learningPythonExecutable,dispatch:learningDispatch});
  const semanticEnabled=globalThis.process.env.COMPANION_EXPERIENCE_SEMANTIC==='1';
  const experience=createExperienceRecorder({root,scope:learning.scope,db:store.ledger.db,pythonExecutable:learningPythonExecutable,
    onFailure:code=>stderr.write(`QQ_EXPERIENCE_PENDING ${code}\n`),
    backfillIndex:true,
    semanticSelect:semanticEnabled?createLocalSemanticExperienceSelector({pythonExecutable:learningPythonExecutable}):null,
    revisionSelect:semanticEnabled?createLocalExperienceRevisionSelector({pythonExecutable:learningPythonExecutable}):null});
  let applyGrowthMood;
  const growth=createGrowthRuntime({db:store.ledger.db,root,scope:learning.scope,clock,python:learningPythonExecutable,
    applyMood:input=>applyGrowthMood?.(input)});
  function stageExperience(event,plugin){experience.stage(event);growth.stage(event,plugin);}
  store.onPersisted=(key,job)=>{
    try {
      const event=observedChatExperience(job,key,job.status,{db:store.ledger.db,scope:episodeScope},learning.scope);
      experience.stage(event);growth.observeChat(event,job,key,episodeScope);
    }catch{}
  };
  const learningPromises=new Map();
  function ensureLearningObservation(job) {
    if(job?.learning_v1!==true)return Promise.resolve(null);
    const key=String(job.message_id??'');
    if(learningPromises.has(key))return learningPromises.get(key);
    const envelope=job.inbound_envelope;
    if(!envelope||typeof envelope.ownText!=='string'||!job.sender_id)return Promise.resolve({status:'refused',code:'invalid_source'});
    const expressionFeedback=envelope.source_kind==='message'&&Array.isArray(envelope.segments)
      &&envelope.segments.some(segment=>segment.type==='at'&&String(segment.data?.qq)===config.botId)
      &&envelope.segments.every(segment=>segment.type==='text'
        ||segment.type==='at'&&String(segment.data?.qq)===config.botId);
    const promise=learning.observe({source_id:key,digest:String(job.input_sha256??''),sender_id:String(job.sender_id),
      text:envelope.ownText.slice(0,1200),...(expressionFeedback?{direct_expression_feedback:true}:{}),
      ...(Number.isSafeInteger(job.event_time)?{time:new Date(job.event_time*1000).toISOString()}:{})});
    learningPromises.set(key,promise);
    promise.finally(()=>{if(learningPromises.get(key)===promise)learningPromises.delete(key);}).catch(()=>{});
    return promise;
  }
  function markLearning(job) { const marked={...job,learning_v1:true};store.write(job.key,marked);void ensureLearningObservation(marked);return marked; }
  const naturalBatchMs=config.worker.natural_batch_ms??NATURAL_BATCH_MS_DEFAULT;
  const naturalCooldownMs=Math.max(NATURAL_COOLDOWN_MS_FLOOR,config.worker.cooldown_ms??0);
  const lastTerminalModelStart=Date.parse(store.ledger.latestModelStartedAt());
  let latestModelStartedMs=Number.isFinite(lastTerminalModelStart)?lastTerminalModelStart:null, modelInFlight=0, naturalPending=null, naturalDrainPromise=null;
  for(const name of fs.readdirSync(store.events))if(/^[pn][0-9a-z]+\.json$/.test(name)){
    const old=store.read(name.slice(0,-5)),at=Date.parse(old?.model_started_at??'');if(Number.isFinite(at))latestModelStartedMs=latestModelStartedMs===null?at:Math.max(latestModelStartedMs,at);
  }
  let nextDeferredPoll=clock();
  let nextEpisodeMaintenanceAt=clock()+30000;
  let deferredStore=null,deferredIssueReason='',characterTasks=null,deferredDraining=false;
  let participationState=createParticipationState();const botMessageIds=store.ledger.recentBotMessageIds(30);
  const configCurrent=()=>configCurrentGuard(root,sessionId,config);
  const controlCurrent=expected=>{try{const c=readControlFile(root,store.control,config);return c.revision===(expected??runRevision)&&!c.paused&&!c.stopped;}catch{return false;}};
  const backgroundFileCaptures=new Map();
  function captureUnselectedFiles(job){
    const envelope=job.inbound_envelope;
    if(typeof prepareInput!=='function'||!envelope?.segments?.some(segment=>segment.type==='file')
        ||backgroundFileCaptures.has(job.key)||!controlCurrent()||!configCurrent())return;
    if(backgroundFileCaptures.size>=4){
      stderr.write('QQ_GROUP_ATTACHMENT_NOT_ACQUIRED background_limit\n');
      return;
    }
    const capture=Promise.resolve().then(async()=>{
      if(stopping||!controlCurrent()||!configCurrent())return;
      const resolver=typeof transport?.createMediaResolver==='function'?transport.createMediaResolver(envelope.scope):{};
      await prepareInput({root,envelope,resolver,limits:{cacheRoots:resolver.cacheRoots??INBOUND_CACHE_ROOTS}});
    }).catch(()=>{stderr.write('QQ_GROUP_ATTACHMENT_NOT_ACQUIRED prepare_failed\n');})
      .finally(()=>backgroundFileCaptures.delete(job.key));
    backgroundFileCaptures.set(job.key,capture);
  }
  const stoppedDisposition=(revision,fallback)=>{try{const c=readControlFile(root,store.control,config);return c.revision!==revision||c.paused||c.stopped?'refused':stopping?fallback:null;}catch{return 'refused';}};
  function openDeferredStore(){if(!deferredStore){const file=path.join(store.base,`deferred-${config.identity}.sqlite`);checkComponents(root,file,{allowMissingLeaf:true});deferredStore=new DeferredTaskStore(file);}return deferredStore;}
  function getDeferredStore(){if(!drawingAuthorized(config))return null;
    if(typeof deferredGenerator!=='function'&&!fs.existsSync(path.join(store.base,`deferred-${config.identity}.sqlite`)))return null;
    return openDeferredStore();}
  function deferredScope(revision=runRevision){return {sessionId,groupId:config.groupId,botId:config.botId,configVersion:config.snapshot,controlRevision:revision,enabled:true,paused:!controlCurrent(revision),authorized:drawingAuthorized(config)};}
  function getCharacterTasks(){
    if(characterTasks)return characterTasks;
    if(!drawingAuthorized(config))return null;
    const ds=getDeferredStore();if(!ds)return null;
    const registry=createCapabilityRegistry();
    if(drawingPlugin)registry.register(drawingPlugin);
    else if(typeof deferredGenerator==='function')registry.register({id:'nai-drawing',version:'1',capabilities:{drawing:deferredGenerator}});
    characterTasks=createCharacterTaskRuntime({store:ds,scope:()=>deferredScope(),current:()=>!stopping&&controlCurrent()&&configCurrent()&&drawingAuthorized(config),
      runId:deferredRunId,sourceContext:()=>({controlRevision:runRevision}),registry,decide:presentTaskResult,
      allowCapability:id=>capabilityPluginStatus(root,id)==='enabled',
      onResultReady:task=>{
        try{if(task.result?.kind!=='file'||sendArtifactAvailable||typeof transport?.sendGroupImage==='function')eventTurns?.admitResult(task);}
        catch(error){if(!stopOnDispatchFailure(error))throw error;}
      }});
    return characterTasks;
  }
  async function observeTerminalActorActions(key){
    const source=store.read(key);
    if(!source||source.actor_protocol!==2||source.turn_closed!==true||!TERMINAL_STATES.has(source.status))return false;
    const runId=safeAgentRunId(source.agent_run_id);
    if(!runId||source.agent_task_ref!==key||!Array.isArray(source.actor_actions))return false;
    for(const row of source.actor_actions){
      const stage=row.kind==='close'?'silent':row.kind==='reply'&&row.status==='accepted'?'send_accepted':
        row.kind==='reply'&&row.status==='unknown'?'send_unknown':row.kind==='reply'&&row.status==='refused'?'send_rejected':null;
      if(stage===null&&row.kind!=='start_task'||!row.action_id)continue;
      try{await visibleDelivery({root,sessionId,taskRef:key,stage,runId,actionId:row.action_id,actionKind:row.kind,
        actionStatus:row.status,receiptId:row.receipt_id??null,turnClosed:true});}catch{}
    }
    return true;
  }
  const brainOutcome=payload=>{try{return recordBrainOutcome(store.ledger.db,{...payload,scope:{channel:'group',session_id:sessionId,conversation_id:config.groupId}});}catch{brainRecordErrors++;return null;}};
  async function presentTaskResult(args){
    modelInFlight++;
    try{
      const pastMethods=await recallTaskMethod(learning,args.task);
      return await processCharacterTaskResult({publicCharacter:typeof brainCharacter==='function'?brainCharacter():brainCharacter,recordBrainOutcome:brainOutcome,delivery:args,scene:{channel:'group',session_id:sessionId,group_id:config.groupId,
      ...(pastMethods.length?{own_prior_tool_experiences:pastMethods}:{}),
      messages:readEpisodeContext({db:store.ledger.db,scope:episodeScope,currentSourceId:`task-result:${args.task.taskId}`,limit:6,maxChars:10000}).messages,
      tasks:deferredStore?recentCharacterTaskSnapshot({store:deferredStore,scope:deferredScope(),limit:5}):[]},
      recordEpisodeMessage:message=>recordEpisodeMessage({db:store.ledger.db,scope:episodeScope,...message}),
      onEpisodeRecordError:()=>{episodeRecordErrors++;},
      current:()=>!stopping&&controlCurrent()&&configCurrent()&&drawingAuthorized(config),
      verifyRun:(taskRef,runId)=>store.ledger.hasVisibleRun(taskRef,runId),
      generate:request=>modelGenerator({sessionId,groupId:config.groupId,...request}),sendResult:(text,result,actionId)=>sendReply({sessionId,groupId:config.groupId,
        eventId:actionId?`qq-task-result-action-${actionId}`:`qq-task-result-${args.task.taskId}`,requestId:args.requestId,
        text,result,...(result?.kind==='file'?{artifact:result.filePath}:{}),controlRevision:runRevision})});}
    finally{modelInFlight--;}
  }
  async function deliverDeferred({eventHooks}={}) {
    if(deferredDraining||modelInFlight>0)return [];
    ensureEventTurns();
    const ds=getDeferredStore();if(!ds||!controlCurrent()||!configCurrent()||!drawingAuthorized(config))return [];
    const scope=deferredScope();
    const candidates=ds.resumeCandidates({scope,limit:50});
    const imageSenderReady=sendArtifactAvailable||typeof transport?.sendGroupImage==='function';
    if(!imageSenderReady&&candidates.some(task=>task.status==='ready'&&task.result?.kind==='file'))
      deferredIssueReason='artifact_send_unavailable';
    for(const task of candidates) {
      const deliveryRevision=task.explicitDeliveryRetryCount>0
        ?task.deliveryRetryEvidence?.controlRevision:task.input?.controlRevision;
      if(deliveryRevision!==runRevision) {
        if(task.status==='pending'||task.status==='ready')try{ds.cancel(task.taskId,{scope,reason:'control_revision_changed'});}catch{}
      }
    }
    eventTurns?.reconcileQueued();
    deferredDraining=true;
    try{return await consumeReadyDeferred({store:ds,scope,limit:20,trackLegacySend:true,eventHooks:eventHooks===undefined?eventTurns?.resultHooks():eventHooks,
      canDeliver:task=>imageSenderReady||task.result?.kind!=='file',
      canContinue:()=>!stopping&&controlCurrent()&&configCurrent()&&drawingAuthorized(config),onSettled:async(task,final,receipt)=>{
      try {stageExperience(observedTaskExperience(task,receipt),task.input?.capabilityPlugin);}catch{}
      if(!['SUCCEEDED','SILENT','UNKNOWN','REJECTED','NOT_ATTEMPTED'].includes(final?.receiptState))return;
      if(receipt?.agent_run_id&&Array.isArray(receipt.actions))for(const row of receipt.actions){
        const stage=row.kind==='close'?'silent':row.kind==='reply'&&row.status==='accepted'?'send_accepted':
          row.kind==='reply'&&row.status==='unknown'?'send_unknown':row.kind==='reply'&&row.status==='refused'?'send_rejected':null;
        if(stage!==null||row.kind==='start_task')await visibleDelivery({root,sessionId,taskRef:`task.${task.taskId}`,runId:receipt.agent_run_id,stage,
          ...(row.action_id?{actionId:row.action_id,actionKind:row.kind,actionStatus:row.status,receiptId:row.receipt_id??null,turnClosed:receipt.turn_closed===true}:{})});
      }
      if(receipt?.turn_closed===true&&safeAgentRunId(receipt.agent_run_id))void episodeFinalizer.request(receipt.agent_run_id);
    },sendReply:async args=>{
      if(args.task.input?.capability||args.result?.kind==='file'&&globalThis.process.env.COMPANION_ACTOR_PROTOCOL==='2')
        return presentTaskResult(args);
      if(!configCurrent()||!drawingAuthorized(config)||!controlCurrent(runRevision))return {status:'rejected'};
      const result=args.result;let text=null,artifact=null;
      if(result?.kind==='text'&&typeof result.text==='string'&&result.text.trim()&&Array.from(result.text).length<=MAX_TEXT)text=result.text;
      else if(result?.kind==='file'&&typeof result.filePath==='string')artifact=result.filePath;
      else if(result?.kind==='outcome'&&typeof result.summary==='string'&&result.summary.trim())text=result.summary;
      else return {status:'rejected'};
      const actionId=`qq-group-draw-${args.requestId}`;
      if(args.startSend(actionId)!==true)return {status:'rejected',send_state:'not_started'};
      const sent=await sendReply({sessionId,groupId:config.groupId,eventId:actionId,requestId:args.requestId,
        result,text,artifact,controlRevision:runRevision});
      const sendState=sent?.send_state??(sent?.status==='accepted'?'accepted':sent?.status==='rejected'?'rejected':'unconfirmed');
      try{args.recordSend(actionId,sendState,typeof sent?.receiptId==='string'?sent.receiptId:null);}catch{}
      return sent;
    }});}finally{deferredDraining=false;}
  }
  function recoverDeferredRuns() {
    const file=path.join(store.base,`deferred-${config.identity}.sqlite`);
    for(const owner of lease.recoveredOwners){const result=interruptDeferredRunFromOwner(store.base,config,owner);if(result.reason==='inflight_requires_reconciliation')deferredIssueReason=result.reason;}
    const count=countDeferredInflight(file,sessionId,config.groupId,config.botId);
    if(count!==0)deferredIssueReason='inflight_requires_reconciliation';
  }
  function deferredDeliveryOutcome(value){
    const receipt=value?.receiptState??value?.receipt_state,consumption=value?.consumptionState??value?.consumption_state;
    if(receipt==='SUCCEEDED'&&consumption==='consumed')return 'accepted';
    if(receipt==='SILENT'&&consumption==='consumed')return 'silent';
    if(receipt==='UNKNOWN')return 'unknown';
    if(receipt==='REJECTED')return 'refused';
    if(value?.status==='delivered')return 'accepted';
    if(value?.status==='silent')return 'silent';
    if(value?.status==='unknown')return 'unknown';
    if(value?.status==='failed'||value?.status==='cancelled')return 'refused';
    return null;
  }
  async function processDrawing(job,metadata) {
    const ds=getDeferredStore();if(!ds||!drawingAuthorized(config)||typeof deferredGenerator!=='function'||capabilityPluginStatus(root,'nai-drawing')!=='enabled') {store.write(job.key,{...job,status:'silent',reason:'drawing_unavailable',text:undefined,...metadata});return;}
    const prompt=drawingPrompt(job.text);if(!prompt){store.write(job.key,{...job,status:'refused',reason:'drawing_command_invalid',...metadata});return;}
    const scope=deferredScope(job.control_revision);
    const input={controlRevision:job.control_revision,eventTime:job.event_time??null,prompt,drawingIntent:'new',
      sourceTaskRef:job.key,sourceSenderId:String(job.sender_id),sourceMessageId:String(job.message_id)};
    const inputHash=deferredInputHash(input);
    let queued;
    try{queued=ds.enqueue({scope,requestId:String(job.message_id),input,inputHash});}catch{store.write(job.key,{...job,status:'refused',reason:'deferred_enqueue_failed',...metadata});return;}
    const task=queued.task;if(!task||!['enqueued','duplicate'].includes(queued.status)){store.write(job.key,{...job,status:'refused',reason:'deferred_conflict',...metadata});return;}
    if(task.status==='pending') {
      if(capabilityPluginStatus(root,'nai-drawing')!=='enabled'){
        if(queued.status==='enqueued')ds.cancel(task.taskId,{scope,reason:'capability_disabled_before_claim'});
        store.write(job.key,{...job,status:'silent',reason:'drawing_unavailable',text:undefined,...metadata});return;
      }
      let claimed;
      try {
        claimed=ds.claim(task.taskId,{scope,runId:deferredRunId});
        const result=await executeTaskWithDeadline(deferredGenerator,{scope,task:claimed.task,prompt,runId:deferredRunId});
        const state=stoppedDisposition(job.control_revision,'pending');
        if(state||!configCurrent()||!drawingAuthorized(config)) {
          try{ds.interruptRun(deferredRunId,{scope,confirmedStopped:true});}catch{}
          store.write(job.key,{...job,status:'refused',reason:'control_or_scope_changed',...metadata});return;
        }
        if(!result||!['text','file'].includes(result.kind))throw new GroupWorkerError('drawing_result_invalid');
        const resultId=typeof result.resultId==='string'&&result.resultId.trim()?result.resultId:`draw-${job.message_id}`;
        const descriptor=result.kind==='text'?{kind:'text',text:result.text}:{kind:'file',path:result.path,bytes:result.bytes,sha256:result.sha256,mediaType:result.mediaType};
        ds.complete(task.taskId,{scope,claimId:claimed.task.claimId,resultId,result:descriptor,resultHash:result.sha256});
      }catch(error) {
        let completed=false;
        if(claimed)try{
          ds.complete(task.taskId,{scope,claimId:claimed.task.claimId,resultId:task.taskId,result:safeExecutionOutcome(error)});
          completed=true;
        }catch{}
        if(!completed){
          try{ds.interruptRun(deferredRunId,{scope,confirmedStopped:true});}catch{}
          store.write(job.key,{...job,status:'unknown',reason:'drawing_run_interrupted',...metadata});lifecycleReason='drawing_run_interrupted';stopping=true;return;
        }
      }
    }
    const results=await deliverDeferred({eventHooks:null});
    const matching=results.find(item=>item.requestId===String(job.message_id));
    let current;try{current=ds.status(task.taskId,{scope});}catch{};
    const outcome=deferredDeliveryOutcome(matching)??deferredDeliveryOutcome(current);
    if(outcome==='accepted')store.write(job.key,{...job,status:'accepted',text:undefined,reply:undefined,...metadata});
    else if(outcome==='silent')store.write(job.key,{...job,status:'silent',reason:'drawing_role_silent',text:undefined,...metadata});
    else if(outcome==='unknown')store.write(job.key,{...job,status:'unknown',reason:'drawing_delivery_unknown',...metadata});
    else if(outcome==='refused')store.write(job.key,{...job,status:'refused',reason:'drawing_delivery_rejected',...metadata});
    else if(current?.status==='ready'&&current?.consumptionState!=='consumed')store.write(job.key,{...job,status:'reply_ready',reason:'drawing_result_waiting',...metadata});
    else if(current?.status==='failed'||current?.status==='cancelled')store.write(job.key,{...job,status:'refused',reason:'drawing_task_terminal',...metadata});
    else store.write(job.key,{...job,status:'unknown',reason:'drawing_result_not_delivered',...metadata});
  }
  function terminalReceipt(job){
    if(!job)return null;
    if(job.actor_protocol===2&&job.turn_closed!==true)return null;
    if(job.actor_protocol===2&&Array.isArray(job.actor_actions)){
      return {status:actorReplyOutcome(job.actor_actions),turn_closed:true,replayed:true};
    }
    if(['accepted','unknown','refused','silent'].includes(job.status))return {status:job.status,...(job.receipt_id?{receipt_id:job.receipt_id}:{}),replayed:true};
    if(job.status==='attempting')return {status:'in_progress'};
    return null;
  }
  function requestStoredEpisodeFinalization(key){
    const job=store.read(key);if(!job||job.agent_task_ref!==key||!terminalReceipt(job))return;
    store.onPersisted(key,job);
    const runId=safeAgentRunId(job.agent_run_id);if(runId)void episodeFinalizer.request(runId);
  }
  async function sendJobReply(job,metadata,action=null){
    const key=job.key,reply=job.reply,prior=terminalReceipt(store.read(key));if(prior){requestStoredEpisodeFinalization(key);return prior;}
    const sticker=resolveSticker(root,sessionId,reply);
    if(sticker!==undefined&&(!sticker||!action?.actionId))return {status:'refused'};
    if(clock()>=deadline){store.write(key,{...job,status:'reply_ready',reason:'worker_deadline',...metadata});return {status:'pending'};}
    const stopped=stoppedDisposition(job.control_revision,'reply_ready');if(stopped){store.write(key,{...job,status:stopped,reason:stopped==='refused'?'control_revision_changed':'worker_stopped',...metadata});return {status:stopped};}
    if(!configCurrent()||!sendAuthorized(config)){store.write(key,{...job,status:'refused',reason:'config_or_authorization_changed',...metadata});return {status:'refused'};}
    const current=store.read(key)??job;
    const attemptingRow=action?.actionId?{action_id:action.actionId,kind:'reply',status:'attempting'}:null;
    const attemptedActions=attemptingRow?[...(current.actor_actions??[]).filter(row=>row.action_id!==action.actionId),attemptingRow]:current.actor_actions;
    const attemptingJob={...current,...job,status:job.actor_protocol===2?'generating':'attempting',
      ...(job.actor_protocol===2?{actor_protocol:2,turn_closed:false,...(attemptedActions?{actor_actions:attemptedActions}:{})}:{}),...metadata};
    store.write(key,attemptingJob);
    let sent;try{sent=await sendReply({sessionId,groupId:config.groupId,eventId:action?.actionId?`qq-group-action-${action.actionId}`:`qq-group-reply-${config.identity.slice(0,12)}-${key}`,...(sticker?{artifact:sticker.filePath}:{text:reply}),controlRevision:job.control_revision});}catch{sent={status:'unknown'};}
    const status=sent?.status==='accepted'?'accepted':sent?.status==='rejected'?'refused':'unknown';
    const actionRow=action?{action_id:action.actionId,kind:'reply',status,...(sent?.receiptId?{receipt_id:String(sent.receiptId)}:{})}:null;
    const saved=store.read(key)??attemptingJob;
    const actorActions=actionRow?[...(saved.actor_actions??[]).filter(row=>row.action_id!==actionRow.action_id),actionRow]:saved.actor_actions;
    store.write(key,{...saved,status:job.actor_protocol===2?'generating':status,text:status==='accepted'?undefined:saved.text,reply:status==='accepted'?undefined:reply,...metadata,
      ...(actorActions?{actor_actions:actorActions}:{}),...(status==='accepted'?{accepted_at:new Date().toISOString(),receipt_id:sent.receiptId}:{reason:status==='unknown'?'send_outcome_unknown':'send_rejected'})});
    if(status==='accepted')accepted++;else if(status==='unknown')unknown++;
    if(job.actor_protocol!==2&&job.agent_task_ref===key&&job.agent_run_id)try{await visibleDelivery({root,sessionId,taskRef:key,stage:status==='accepted'?'send_accepted':status==='refused'?'send_rejected':'send_unknown',runId:job.agent_run_id});}catch{}
    if(status==='accepted'&&typeof sent.receiptId==='string'){botMessageIds.push(sent.receiptId);if(botMessageIds.length>30)botMessageIds.splice(0,botMessageIds.length-30);}
    if(status==='accepted'||status==='unknown')participationState=recordResponse(participationState,{sessionId,at:clock(),status});
    if(status==='accepted'){localHistory.push({role:'assistant',content:reply,id:`bot:${key}`});if(localHistory.length>6)localHistory.splice(0,localHistory.length-6);}
    if(status==='accepted')try{const sourceSuffix=action?.actionId??sent?.receiptId??'accepted';recordEpisodeMessage({db:store.ledger.db,scope:episodeScope,
      sourceId:`reply:${key}:${sourceSuffix}`,digest:`${job.input_sha256}:reply:${String(sent?.receiptId??'')}:${String(sourceSuffix)}`,senderId:config.botId,role:'assistant',content:reply,
      receipt:{status:'accepted',receiptId:typeof sent?.receiptId==='string'?sent.receiptId:null}});}catch{episodeRecordErrors++;}
    return {status,...(status==='accepted'?{receipt_id:sent.receiptId,sent_now:true}:{})};
  }
  async function process(key,event,text,queuedEvent) {
    let job=store.read(key); if(!job||['accepted','unknown','attempting','refused'].includes(job.status))return;
    const expectedHash=job.inbound_envelope?(hasInboundAttachments(job.inbound_envelope)?job.inbound_envelope.contentHash:hash(job.text??'')):hash(job.text??'');
    if(typeof job.text!=='string'||job.text!==text||expectedHash!==job.input_sha256||Number(job.message_id)!==Number(event.message_id)) {conflicts++;return;}
    // Legacy jobs retain their old text-only projection; new jobs retain the exact normalized structure.
    event=job.inbound_envelope?{post_type:'message',message_type:'group',self_id:Number(job.bot_qq),group_id:job.group_id,user_id:job.sender_id??'recovery',message_id:job.message_id,time:job.event_time,raw_message:job.inbound_envelope.ownText,message:job.inbound_envelope.segments,inbound_envelope:job.inbound_envelope}
      :{post_type:'message',message_type:'group',self_id:Number(job.bot_qq),group_id:job.group_id,user_id:job.sender_id??'recovery',message_id:job.message_id,time:job.event_time,raw_message:job.text};
    const metadata={session_id:sessionId,group_id:config.groupId,bot_qq:config.botId,message_id:event.message_id};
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
    const stoppedAtStart=stoppedDisposition(job.control_revision,job.status==='reply_ready'?'reply_ready':'pending');
    if(stoppedAtStart) {store.write(key,{...job,status:stoppedAtStart,reason:stoppedAtStart==='refused'?'control_revision_changed':'worker_stopped',...metadata});return;}
    if(!configCurrent()||!sendAuthorized(config)) {store.write(key,{...job,status:'refused',reason:'config_or_authorization_changed',...metadata});return;}
    if(!eventTurns&&bareDrawingCommand(text,job.inbound_envelope)&&!characterConnectionFile(root)){await processDrawing(job,metadata);return;}
    let reply=job.reply;
    if(job.status!=='reply_ready') {
      const hadStartedSource=naturalCandidateStarted(job);
      store.write(key,{...job,status:'generating',...metadata});
      let hist={status:'unavailable',messages:[]}; try {hist=await historyReader({sessionId,groupId:config.groupId,currentMessage:event,maxMessages:6});}catch{}
      if(clock()>=deadline){store.write(key,{...job,status:'pending',reason:'worker_deadline',...metadata});return;}
      const stoppedAfterHistory=stoppedDisposition(job.control_revision,'pending');if(stoppedAfterHistory){store.write(key,{...job,status:stoppedAfterHistory,reason:stoppedAfterHistory==='refused'?'control_revision_changed':'worker_stopped',...metadata});return;}
      if(!configCurrent()||!sendAuthorized(config)){store.write(key,{...job,status:'refused',reason:'config_or_authorization_changed',...metadata});return;}
      const anchoredHistory=hist?.status==='ok'&&hist.sessionId===sessionId&&String(hist.groupId)===config.groupId&&String(hist.anchorMessageId)===String(job.message_id)&&Array.isArray(hist.messages)
        ?hist.messages.filter(x=>x&&['user','assistant'].includes(x.role)&&typeof x.content==='string'&&String(x.id??'')!==String(job.message_id)):null;
      let durableContext={status:'unavailable',messages:[],contextMediaFiles:[]};
      try{durableContext=readEpisodeContext({db:store.ledger.db,scope:episodeScope,currentSourceId:key,limit:6,maxChars:10000,currentText:typeof job.text==='string'?job.text:text});}catch{}
      const history=durableContext.status==='ok'&&durableContext.messages.length?durableContext.messages
        :(anchoredHistory??(Array.isArray(job.context_history)?job.context_history:[]));
      const modelText=typeof job.text==='string'?job.text:text;
      const bounded=buildBoundedContext({history,currentMessage:{role:'user',content:modelText,id:String(job.message_id),sourceId:key,
        senderId:String(job.sender_id??'unknown'),createdAt:typeof job.event_time==='number'?new Date(job.event_time*1000).toISOString():String(job.created_at??''),
        ...(typeof job.media_file==='string'?{mediaFile:job.media_file}:{})},maxMessages:7,maxChars:12000,preserveProvenance:true});
      if(bounded.status!=='ok'){store.write(key,{...job,status:'refused',reason:bounded.reason,...metadata});return;}
      if(job.natural_candidate===true&&!hadStartedSource&&latestModelStartedMs!==null&&clock()-latestModelStartedMs<naturalCooldownMs){
        if(naturalPending){store.write(key,{...job,status:'silent',reason:'natural_coalesced',text:undefined,...metadata});return;}
        const waiting={...job,status:'pending',reason:'natural_cooldown',...metadata};store.write(key,waiting);
        naturalPending={job:store.read(key)??waiting,receivedAt:clock()};return;
      }
      let mediaFile=typeof job.media_file==='string'?job.media_file:null,mediaStatuses=[];
      const hasAttachments=hasInboundAttachments(job.inbound_envelope);
      const mediaAddressed=job.inbound_envelope?.segments?.some(segment=>['image','reply'].includes(segment.type))===true;
      let mediaLease=false;
      if(hasAttachments&&!mediaFile&&typeof prepareInput==='function'){
        // Keep deferred result turns behind this durable job for the entire media preparation window.
        modelInFlight++;mediaLease=true;
        let manifest;
        try{
          const scope=job.inbound_envelope.scope;
          const resolver=typeof transport.createMediaResolver==='function'?transport.createMediaResolver(scope):{};
          manifest=await prepareInput({root,envelope:job.inbound_envelope,resolver,limits:{cacheRoots:resolver.cacheRoots??INBOUND_CACHE_ROOTS}});
        }catch{manifest={schema:'companion-input-media-v1',scope:job.inbound_envelope.scope,messageId:job.message_id,contextText:'',items:[{kind:'message',status:'unavailable',code:'MEDIA_PREPARE_FAILED'}],inputs:[]};}
        try{mediaFile=persistInboundManifest(root,job.inbound_envelope,manifest);const stored=JSON.parse(fs.readFileSync(path.join(root,...mediaFile.split('/')),'utf8'));mediaStatuses=Array.isArray(stored?.items)?stored.items.slice(0,64):[];job={...job,media_file:mediaFile,media_statuses:mediaStatuses};store.write(key,{...job,status:'generating',...metadata});
          const existingEpisode=store.ledger.db.prepare('SELECT content FROM conversation_records WHERE scope_key=? AND source_id=?').get(episodeScope,key);
          if(existingEpisode)recordEpisodeMessage({db:store.ledger.db,scope:episodeScope,sourceId:key,digest:job.input_sha256,senderId:String(job.sender_id??'unknown'),role:'user',content:job.text,mediaFile,
            envelope:{occurredAt:Number.isFinite(Number(job.event_time))?new Date(Number(job.event_time)*1000).toISOString():job.created_at}});}
        catch{mediaFile=null;mediaStatuses=[{kind:'message',status:'unavailable',code:'MEDIA_MANIFEST_WRITE_FAILED'}];}
      } else if(mediaFile&&Array.isArray(job.media_statuses)) mediaStatuses=job.media_statuses;
      while(modelInFlight>(mediaLease?1:0)&&!stopping)await sleep(25);
      if(stopping){if(mediaLease)modelInFlight--;return;}
      const modelStartedMs=clock();latestModelStartedMs=modelStartedMs;
      job={...job,agent_task_ref:key,model_started_at:new Date(modelStartedMs).toISOString(),generation_attempts:generationAttemptsFor(job)+1};
      store.write(key,{...job,status:'generating',...metadata});
      const characterTasks=getCharacterTasks();
      const sceneMessages=bounded.messages.map((row,index)=>index===bounded.messages.length-1&&mediaFile?{...row,mediaFile}:row);
      const contextMediaSources=selectGroupContextMediaCandidates(durableContext.status==='ok'?durableContext.contextMediaCandidates:[],
        {currentMedia:hasAttachments||mediaAddressed||Boolean(mediaFile)});
      const contextMediaFiles=selectGroupContextTaskResultFiles(durableContext.status==='ok'?durableContext.contextMediaFiles:[]);
      const sourceCount=sceneMessages.filter(row=>row.role==='user').length;
      const drawingText=job.inbound_envelope?.ownText??job.text;
      const drawIntent=drawingRequestIntent(drawingText,{hasImageReference:mediaAddressed});
      const drawingRequested=drawIntent!==null&&(drawIntent!=='edit'||mediaAddressed
        ||job.drawing_addressed===true||/(?:图|画|这张|那张|image|picture)/iu.test(drawingText));
      // Capability availability is authorization/registry state, not a text classifier.
      const drawingAvailable=characterTasks?.availableTasks.includes('drawing')===true;
      const appearance=relatedPersonaAppearance(root,drawingText,history);
      const dailyMood=currentDailyMood(root,clock());
      const {items:growthHints,withdrawn:growthWithdrawn}=await growth.context(drawingText,job.sender_id,key);
      if(growthHints.length)store.write(key,{...(store.read(key)??job),growth_candidate_ids:growthHints.map(row=>row.candidate_id),growth_candidate_refs:growthHints.map(row=>({candidate_id:row.candidate_id,revision:row.revision,request_id:key}))});
      const turnCharacter=typeof brainCharacter==='function'?brainCharacter():brainCharacter;
      const actions=createBoundCharacterActions({
        publicCharacter:turnCharacter,recordBrainOutcome:brainOutcome,
        allowOrdinaryGroupReplyWithoutDecision:true,
        brainContract:turnCharacter?{constraints:{explicit_request:drawingRequested===true}}:null,
        protocol:globalThis.process.env.COMPANION_ACTOR_PROTOCOL==='2'?2:1,
        current:()=>controlCurrent(job.control_revision)&&configCurrent(),
        terminal:()=>terminalReceipt(store.read(key)),
        verifyRun:runId=>store.ledger.hasVisibleRun(key,runId),
        scene:{channel:'group',session_id:sessionId,group_id:config.groupId,sender_id:job.sender_id,messages:sceneMessages,learning:learningContext,
          self_id:config.botId,current_source_id:key,
          inbound_addressing:projectInboundAddressing(job.inbound_envelope,history,config.botId),
          ...(appearance?{own_appearance:appearance}:{}),
          ...(dailyMood?{own_daily_mood:dailyMood}:{}),
          ...(growthHints.length?{own_growth:growthHints}:{}),
          ...(growthWithdrawn?{own_growth_withdrawn:true}:{}),
          ...(queuedEvent?{event_context:{event_id:queuedEvent.eventId,kind:queuedEvent.kind,source_message_id:String(job.message_id??key),
            response_scope:'group',pending_decision:'reply_or_silent'}}:{}),
          drawing_reference_addressed:mediaAddressed,
          reading_window:{anchor:job.message_id,source_count:sourceCount,
            guidance:'最后一条是这次阅读的触发点。群里可能同时在聊几件事，按消息来源和前后关系分清话题；可参与较早的相关话题、接最后一句，或选择留白。'},
          stickers:stickerChoices(root,sessionId),
          tasks:deferredStore?recentCharacterTaskSnapshot({store:deferredStore,scope:deferredScope(),limit:5}):[],media:mediaStatuses},
        memory:args=>learning.memory(args,{speakerId:job.sender_id,requestId:key}),
        onObserve:observedScene=>{lease.markSceneObserved(key,sourceCount);(observedScene=>{const prior=store.read(key)??job;store.write(key,{...prior,growth_context_assembled:(observedScene?.own_growth??[]).filter(row=>typeof row.candidate_id==='string'&&Number.isSafeInteger(row.revision)).slice(0,3).map(row=>({candidate_id:row.candidate_id,revision:row.revision,request_id:key}))});})(observedScene);},
        findStickers:query=>searchStickerChoices(root,sessionId,query),
        findAttachments:query=>findAttachmentsForRole(root,
          {sessionId,kind:'group',conversationId:config.groupId,botId:config.botId},query),
        stickerCollection:bindStickerCollection(root,job.inbound_envelope,mediaFile,collectSticker),
        availableTasks:drawingAvailable?['drawing']:[],requireDrawingIntentWhenUnhinted:true,
        drawingSourceText:drawingText,
        drawingReferences:drawingAvailable?bindDrawingReferences(root,
          {sessionId,kind:'group',conversationId:config.groupId,botId:config.botId},mediaFile,
          contextMediaSources.map(row=>row.mediaFile),job.inbound_envelope?.messageId,
          {generatedCandidates:drawIntent==='new'?[]:recentDrawingCandidates(getDeferredStore(),deferredScope(),String(job.sender_id),drawIntent==='resend')}):null,
        startTask:characterTasks?args=>characterTasks.start({...args,sourceTaskRef:key,
          sourceSenderId:String(job.sender_id??'unknown'),sourceMessageId:String(job.message_id??''),
          sourceTimestamp:Number.isSafeInteger(job.event_time)?new Date(job.event_time*1000).toISOString():job.created_at??null}):null,
        reply:async({message,runId,actionId})=>{
          let current=store.read(key);const prior=terminalReceipt(current);if(prior)return prior;
          if(!store.ledger.hasVisibleRun(key,runId)||typeof message!=='string'||!message.trim()||Array.from(message).length>MAX_TEXT)return {status:'refused'};
          const sticker=resolveSticker(root,sessionId,message);
          if(sticker!==undefined&&(!sticker||!actionId))return {status:'refused'};
          if(!controlCurrent(job.control_revision)||!configCurrent()||!sendAuthorized(config))return {status:'refused'};
          current={...current,reply:message,reply_sha256:hash(message),agent_task_ref:key,agent_run_id:runId,
            ...(globalThis.process.env.COMPANION_ACTOR_PROTOCOL==='2'?{actor_protocol:2,actor_turn_closed:false}:{} )};
          store.write(key,{...current,status:'reply_ready',...metadata});return sendJobReply(current,metadata,actionId?{actionId}:null);
        },
        close:async({reason,runId,actionId})=>{
          const current=store.read(key),prior=terminalReceipt(current);if(prior)return prior;
          if(!store.ledger.hasVisibleRun(key,runId)||!controlCurrent(job.control_revision)||!configCurrent())return {status:'refused'};
          const actorActions=actionId?[...(current.actor_actions??[]).filter(row=>row.action_id!==actionId),{action_id:actionId,kind:'close',status:'silent'}]:current.actor_actions;
          store.write(key,{...current,status:globalThis.process.env.COMPANION_ACTOR_PROTOCOL==='2'?'generating':'silent',reason:`character_${reason}`,text:undefined,agent_task_ref:key,agent_run_id:runId,
            ...(globalThis.process.env.COMPANION_ACTOR_PROTOCOL==='2'?{actor_protocol:2,actor_turn_closed:true,turn_closed:true}:{}),...(actorActions?{actor_actions:actorActions}:{}),...metadata});
          if(globalThis.process.env.COMPANION_ACTOR_PROTOCOL!=='2')try{await visibleDelivery({root,sessionId,taskRef:key,stage:'silent',runId});}catch{}
          return {status:'silent',turn_closed:true};
        }
      });
      try {if(!mediaLease)modelInFlight++;reply=await modelGenerator({sessionId,groupId:config.groupId,messages:projectEpisodeMessages(bounded.messages),agentTaskRef:key,actions,
        ...(mediaFile?{mediaFile}:{}),...(contextMediaSources.length?{contextMediaSources}:{}),
        ...(contextMediaFiles.length?{contextMediaFiles}:{})});}catch(error){
        let persisted=store.read(key)??{};
        if(globalThis.process.env.COMPANION_ACTOR_PROTOCOL==='2'&&persisted.turn_closed===true){
          const rows=persisted.actor_actions??[];
            const finalStatus=actorReplyOutcome(rows);
          store.write(key,{...persisted,status:finalStatus,text:undefined,reply:undefined,actor_protocol:2,turn_closed:true,
            reason:finalStatus==='silent'?(persisted.reason??'character_silent'):persisted.reason,...metadata});
          await observeTerminalActorActions(key);return;
        }
        if(terminalReceipt(persisted))return;
        const failure=safeModelFailureFields(JSON.stringify({status:'refused',category:error?.category,phase:error?.phase,agent_run_id:error?.agent_run_id}));
        persisted=store.read(key)??persisted;
        const actionAttempted=globalThis.process.env.COMPANION_ACTOR_PROTOCOL==='2'&&(persisted.actor_actions??[]).some(row=>['accepted','unknown','attempting'].includes(row.status));
        const generationAttempts=actionAttempted?MAX_GENERATION_ATTEMPTS:generationAttemptsFor(job);
        store.write(key,{...job,...persisted,status:'pending',reason:'generation_interrupted',generation_attempts:generationAttempts,
          ...(generationAttempts>=MAX_GENERATION_ATTEMPTS?{attempt_exhausted:true,diagnostic:actionAttempted?'action_already_attempted':'generation_attempts_exhausted'}:{}),
          ...(failure.category?{generation_error_category:failure.category}:{}),...(failure.phase?{generation_error_phase:failure.phase}:{}),
          ...(failure.agent_run_id?{agent_run_id:failure.agent_run_id}:{}),...metadata});
        const interruptedRunId=failure.agent_run_id;
        // An archived native page is a definite pre-turn refusal, not an
        // uncertain execution to retry. Keep the source failure, without
        // inventing a character close or attempting another model turn.
        if(failure.category==='native_thread_archived'&&failure.phase==='thread/resume'&&!actionAttempted){
          store.write(key,{...store.read(key),status:'refused',reason:'native_thread_archived',attempt_exhausted:true});
        }
        if(interruptedRunId)try{await visibleDelivery({root,sessionId,taskRef:key,stage:'interrupted',runId:interruptedRunId});}catch{}
        return;
      }finally{modelInFlight--;}
      if(reply?.status==='acted'){
        let current=store.read(key);
        if(globalThis.process.env.COMPANION_ACTOR_PROTOCOL==='2'){
          const actionRows=reply.action?.actions??[];
          for(const row of actionRows){
            const existing=store.read(key)??current;
            const next=[...(existing.actor_actions??[]).filter(item=>item.action_id!==row.action_id),row];
            store.write(key,{...existing,actor_protocol:2,actor_turn_closed:reply.action?.turn_closed===true,turn_closed:reply.action?.turn_closed===true,
              actor_actions:next,...(row.kind==='start_task'?{status:existing.status==='silent'?'silent':existing.status}:{}),...metadata});
          }
          if(reply.action?.turn_closed===true){
            const saved=store.read(key)??current,rows=saved.actor_actions??[];
            if(rows.length===0){
              store.write(key,{...saved,actor_protocol:2,turn_closed:false,actor_turn_closed:true,actor_actions:[],
                status:'pending',reason:'actor_no_action',generation_attempts:MAX_GENERATION_ATTEMPTS,attempt_exhausted:true,
                diagnostic:'actor_no_action',...metadata});
              current=store.read(key);
              return;
            }
            store.write(key,{...saved,status:actorReplyOutcome(rows),turn_closed:true,actor_turn_closed:true,agent_task_ref:key,
              ...(safeAgentRunId(reply.agent_run_id)?{agent_run_id:reply.agent_run_id}:{}),
              ...(rows.some(row=>row.kind==='reply'&&row.status==='accepted')?{text:undefined,reply:undefined}:{}),...metadata});
            await observeTerminalActorActions(key);
          }
          current=store.read(key);
        }
        if(!terminalReceipt(current)&&current?.status!=='reply_ready'){
          const stale=!controlCurrent(job.control_revision)||!configCurrent()||!sendAuthorized(config);
          store.write(key,{...current,status:stale?'refused':'silent',reason:stale?'config_or_authorization_changed':'character_no_action',text:undefined,...metadata});
        }
        return;
      }
      if(globalThis.process.env.COMPANION_ACTOR_PROTOCOL==='2'){
        const saved=store.read(key)??job;
        if(saved.turn_closed===true){
          const rows=saved.actor_actions??[];
            store.write(key,{...saved,status:actorReplyOutcome(rows),...metadata});
          return;
        }
        const actionAttempted=v2ActionWasAttempted(saved);
        store.write(key,{...job,...saved,status:'pending',reason:'actor_turn_incomplete',actor_protocol:2,turn_closed:false,
          generation_attempts:MAX_GENERATION_ATTEMPTS,attempt_exhausted:true,
          diagnostic:actionAttempted?'action_already_attempted':'actor_turn_incomplete',...metadata});
        return;
      }
      const agentRunId=typeof reply?.agent_run_id==='string'?reply.agent_run_id:null;
      const afterModelControl=readControl(root,config);
      if(afterModelControl.revision!==job.control_revision||afterModelControl.paused||afterModelControl.stopped){store.write(key,{...job,status:'refused',reason:'control_revision_changed',...metadata});return;}
      if(!configCurrent()||!sendAuthorized(config)){store.write(key,{...job,status:'refused',reason:'config_or_authorization_changed',...metadata});return;}
      if(reply&&typeof reply==='object'&&reply.status==='silent'){
        store.write(key,{...job,status:'silent',reason:'model_silence',text:undefined,...(agentRunId?{agent_run_id:agentRunId}:{}),...metadata});
        if(agentRunId)try { await visibleDelivery({root,sessionId,taskRef:key,stage:'silent',runId:agentRunId}); } catch {}
        return;
      }
      if(reply&&typeof reply==='object'&&reply.status==='generated')reply=reply.reply;
      if(typeof reply!=='string'||!reply.trim()||Array.from(reply).length>MAX_TEXT){store.write(key,{...job,status:'refused',reason:'reply_invalid',...metadata});return;}
      job={...job,reply,reply_sha256:hash(reply),agent_task_ref:key,...(agentRunId?{agent_run_id:agentRunId}:{})};store.write(key,{...job,status:'reply_ready',...metadata});
      if(stopping||clock()>=deadline)return;
    }
    await sendJobReply(job,metadata);
  }
  function settleProcessingFault(key) {
    processingFailures++;
    try {
      const saved=store.read(key);
      if(!saved)throw new GroupWorkerError('source_state_unavailable');
      if(TERMINAL_STATES.has(saved.status))return;
      if(saved.status==='attempting'){
        store.write(key,{...saved,status:'unknown',reason:'send_outcome_unknown'});
        unknown++;
      }else if(v2ActionWasAttempted(saved)){
        store.write(key,exhaustV2ActionAttempt(saved));
      }else{
        store.write(key,{...saved,status:'refused',reason:'source_processing_failed',
          attempt_exhausted:true,text:undefined,reply:undefined});
      }
    }catch{
      lifecycleReason='processing_state_unavailable';
      stopping=true;
    }
  }
  function enqueue(job) {
    const key=job?.key;
    if(!key||heldPending?.has(key)||scheduled.has(key)||generationRetryExhausted(job))return null;
    const events=ensureEventTurns();
    if(events)try{growth.tick();events.registerInternal();}catch(error){if(error instanceof EventDispatchError)throw error;}
    events?.admitMessage(key);
    scheduled.add(key);
    const event={post_type:'message',message_type:'group',self_id:Number(config.botId),group_id:config.groupId,
      user_id:job.sender_id??'recovery',message_id:job.message_id,time:job.event_time,
      raw_message:job.inbound_envelope?.ownText??job.text,
      ...(job.inbound_envelope?{message:job.inbound_envelope.segments,inbound_envelope:job.inbound_envelope}:{})};
    const execute=queuedEvent=>process(key,event,job.text,queuedEvent);
    const run=chain.then(()=>eventTurns?eventTurns.message(key,execute):execute()).catch(error=>{
      if (!stopOnDispatchFailure(error)) return settleProcessingFault(key);
      processingFailures++;
    }).finally(()=>{
      scheduled.delete(key);
      pending.delete(run);
      try{requestStoredEpisodeFinalization(key);}catch{processingFailures++;}
    });
    pending.add(run);
    chain=run;
    return run;
  }
  function scheduleNaturalDrain() {
    if(naturalDrainPromise||!naturalPending)return;
    const p=(async()=>{
      while(!stopping&&clock()<deadline&&naturalPending){
        if(modelInFlight>0){await sleep(250);continue;}
        const item=naturalPending, now=clock(), batchDue=item.receivedAt+naturalBatchMs, cooldownDue=latestModelStartedMs===null?0:latestModelStartedMs+naturalCooldownMs;
        const due=Math.max(batchDue,cooldownDue);
        if(now<due){await sleep(Math.min(1000,due-now));continue;}
        if(item!==naturalPending)continue;
        naturalPending=null;
        const run=enqueue(item.job);if(run){await run;}
      }
    })().catch(error=>{processingFailures++;if(!stopOnDispatchFailure(error)){lifecycleReason='natural_schedule_failed';stopping=true;}}).finally(()=>{
      pending.delete(p);naturalDrainPromise=null;if(naturalPending&&!stopping&&clock()<deadline)scheduleNaturalDrain();
    });
    naturalDrainPromise=p;pending.add(p);
  }
  async function handleEvent(event) {
    if(stopping||clock()>=deadline||!controlCurrent()||!configCurrent())return;
    if(event?.sessionId!==undefined&&event.sessionId!==sessionId)return;
    const upload=event?.post_type==='notice'&&event.notice_type==='group_upload';
    if(!event||(!upload&&(event.post_type!=='message'||event.message_type!=='group'))
       ||id(event.self_id)!==config.botId||id(event.group_id)!==config.groupId)return;
    if(!upload){
      const sender=id(event.user_id??event.sender?.user_id),embeddedSender=event.sender?.user_id===undefined?sender:id(event.sender.user_id);
      if(!/^[1-9]\d*$/.test(sender)||!Number.isSafeInteger(Number(sender))||sender===config.botId||embeddedSender!==sender||event.self===true||event.is_self===true)return;
    }else{
      const sender=id(event.user_id??event.operator_id);
      if(!/^[1-9]\d*$/.test(sender)||!Number.isSafeInteger(Number(sender))||sender===config.botId)return;
    }
    if(config.worker.activated_at_epoch_seconds!==undefined
        &&(!Number.isSafeInteger(event.time)||event.time<config.worker.activated_at_epoch_seconds))return;
    const inboundScope={sessionId,kind:'group',conversationId:config.groupId,botId:config.botId};
    const inbound=normalizeInbound(event,inboundScope);
    if(inbound.status!=='ok')return;
    const projected=asInboundMessageEvent(event,inboundScope);
    if(!projected)return;
    const mentionIds=inbound.segments.filter(segment=>segment.type==='at').map(segment=>String(segment.data?.qq??''));
    const replyIds=inbound.segments.filter(segment=>segment.type==='reply').map(segment=>String(segment.data?.id??segment.data?.message_id??''));
    event={...projected,atBot:event.atBot===true||projected.atBot===true||mentionIds.includes(config.botId),
      replyToBot:event.replyToBot===true||projected.replyToBot===true||replyIds.some(value=>botMessageIds.includes(value))};
    const genericProcessing=characterConnectionFile(root)!==null;
    const raw=renderInboundText(inbound,{maxChars:MAX_TEXT})||(genericProcessing?'[非文本消息；当前未解析媒体内容]':'');if(!raw)return;
    const ownText=plain(inbound.ownText);
    const inputDigest=hasInboundAttachments(inbound)?inbound.contentHash:hash(raw);
    const key=keyFor(inbound.messageId); if(!key)return;
    lease.touchReceived(key);
    const existing=store.read(key);
    if(existing){const same=existing.input_sha256===inputDigest||!existing.inbound_envelope&&existing.text===raw;if(!same){conflicts++;return;}duplicates++;if(['pending','generating','reply_ready'].includes(existing.status))enqueue(existing);return;}
    if(store.atCapacity())return;
    let priorContext={status:'unavailable',messages:[]};try{priorContext=readEpisodeContext({db:store.ledger.db,scope:episodeScope,currentSourceId:key,limit:6,maxChars:10000});}catch{}
    const initialHistory=priorContext.status==='ok'&&priorContext.messages.length?priorContext.messages:localHistory;
    const preflight=buildBoundedContext({history:initialHistory,currentMessage:{role:'user',content:raw,id:String(inbound.messageId)},maxMessages:7,maxChars:12000});
    if(Array.from(raw).length>MAX_TEXT||preflight.status!=='ok'){
      markLearning({key,input_sha256:inputDigest,status:'silent',reason:preflight.status==='ok'?'current_message_over_budget':preflight.reason,created_at:new Date().toISOString(),session_id:sessionId,group_id:config.groupId,bot_qq:config.botId,message_id:inbound.messageId,sender_id:event.user_id,event_time:event.time,inbound_envelope:inbound});return;
    }
    const contextHistory=preflight.messages.slice(0,-1);
    try{recordEpisodeMessage({db:store.ledger.db,scope:episodeScope,sourceId:key,digest:inputDigest,senderId:String(event.user_id),role:'user',content:raw,
      envelope:{occurredAt:event.time}});}
    catch{episodeRecordErrors++;}
    localHistory.push({role:'user',content:raw,id:String(inbound.messageId)});if(localHistory.length>6)localHistory.splice(0,localHistory.length-6);
    const explicitDraw=drawingPrompt(ownText);
    if((ownText.startsWith('/draw')&&!explicitDraw||bareDrawingCommand(ownText,inbound))&&!genericProcessing) {
      if(!explicitDraw||!drawingAuthorized(config)||typeof deferredGenerator!=='function') {
        markLearning({key,input_sha256:inputDigest,status:'silent',reason:explicitDraw?'drawing_unavailable':'drawing_command_invalid',created_at:new Date().toISOString(),session_id:sessionId,group_id:config.groupId,bot_qq:config.botId,message_id:inbound.messageId,sender_id:event.user_id,event_time:event.time,inbound_envelope:inbound});return;
      }
      const drawingJob={key,input_sha256:inputDigest,status:'pending',text:ownText,context_history:contextHistory,inbound_envelope:inbound,created_at:new Date().toISOString(),session_id:sessionId,group_id:config.groupId,bot_qq:config.botId,message_id:inbound.messageId,sender_id:event.user_id,event_time:event.time,control_revision:runRevision};
      markLearning(drawingJob);received++;enqueue({...drawingJob,learning_v1:true});return;
    }
    const direct=event.atBot||event.replyToBot;
    const decision=genericProcessing||explicitDraw?{action:'reply',trigger:direct||explicitDraw?'direct_address':'natural_candidate'}:decideParticipation({event,session:{sessionId,targetType:'group',targetId:config.groupId,enabled:true,paused:false,mode:config.worker.mode??'quiet',currentTopicId:config.worker.current_topic_id,botMessageIds},config:{botId:config.botId,names:config.worker.names??[],cooldownMs:config.worker.cooldown_ms??0},state:participationState,now:clock()});
    if(decision.action!=='reply'){
      const observed=markLearning({key,input_sha256:inputDigest,status:'silent',reason:decision.reason,
        created_at:new Date().toISOString(),session_id:sessionId,group_id:config.groupId,bot_qq:config.botId,
        message_id:inbound.messageId,sender_id:event.user_id,event_time:event.time,inbound_envelope:inbound});
      captureUnselectedFiles(observed);return;
    }
    const text=raw;
    if(!sendAuthorized(config)){markLearning({key,input_sha256:inputDigest,status:'silent',reason:'send_not_authorized',created_at:new Date().toISOString(),session_id:sessionId,group_id:config.groupId,bot_qq:config.botId,message_id:inbound.messageId,sender_id:event.user_id,event_time:event.time,inbound_envelope:inbound});return;}
    const job={key,input_sha256:inputDigest,status:'pending',text,context_history:contextHistory,inbound_envelope:inbound,created_at:new Date().toISOString(),session_id:sessionId,group_id:config.groupId,bot_qq:config.botId,message_id:inbound.messageId,sender_id:event.user_id,event_time:event.time,control_revision:runRevision,...(direct?{drawing_addressed:true}:{}),...(decision.trigger==='natural_candidate'?{natural_candidate:true}:{})};
    markLearning(job);received++;
    if(decision.trigger==='natural_candidate'){
      const receivedAt=naturalPending?.receivedAt??clock();
      if(naturalPending){
        store.write(naturalPending.job.key,{...naturalPending.job,status:'silent',reason:'natural_coalesced',text:undefined});
        captureUnselectedFiles(naturalPending.job);
      }
      naturalPending={job,receivedAt};scheduleNaturalDrain();return;
    }
    if(naturalPending){
      store.write(naturalPending.job.key,{...naturalPending.job,status:'silent',reason:'natural_upgraded_by_explicit',text:undefined});
      captureUnselectedFiles(naturalPending.job);
      naturalPending=null;
    }
    enqueue(job);
  }
  let outcome='worker_failed',exitReason='';
  try {
    store.reconcileTerminal();
    ensureEventTurns();
    recoverDeferredRuns();
    if(fs.existsSync(path.join(store.base,`deferred-${config.identity}.sqlite`)))getDeferredStore();
    if(!controlCurrent()){outcome='paused';return {status:outcome};}
    transport=await transportFactory();
    try{await transport.connect();}
    catch(error){
      if(!(error instanceof GroupWorkerError)||error.message!=='transport_connect_failed')throw error;
      outcome='transport_unavailable';return {status:outcome};
    }
    const login=await transport.getLoginInfo(); if(id(login?.user_id)!==config.botId){outcome='identity_mismatch';return {status:outcome};}
    if(!configCurrent()){outcome='config_changed';return {status:outcome};}
    lease.markReady();
    const unsubs=[];
    const onFailure=error=>{intakeFailures++;if(!stopOnDispatchFailure(error)){lifecycleReason='intake_failed';stopping=true;}for(const fn of unsubs)try{fn?.()}catch{}};
    unsubs.push(transport.onGroupMessage(event=>{void handleEvent(event).catch(onFailure);}));
    if(typeof transport.onGroupUpload==='function')unsubs.push(transport.onGroupUpload(event=>{void handleEvent(event).catch(onFailure);}));
    unsub=()=>{for(const fn of unsubs)try{fn?.()}catch{}};
    try {unsubscribeClose=transport.onClose?.(()=>{stopping=true;lifecycleReason='transport_closed';try{unsub?.()}catch{}})??(()=>{});}catch{outcome='transport_monitor_unavailable';return {status:outcome};}
    stderr.write('QQ_GROUP_WORKER_READY\n');
    // Recover only state under this exact identity directory. attempting is durably converted to UNKNOWN.
    // Coalesce only natural candidates that never began a model/source run; a started run is resumable work.
    const startupNaturalCandidates=[];
    for(const file of fs.readdirSync(store.events)) if(/^[pn][0-9a-z]+\.json$/.test(file)) {
      const key=file.slice(0,-5);
      if(heldPending?.has(key))continue;
      const job=store.read(key); if(!job)continue;
      if(job.status==='attempting'){store.write(key,{...job,status:'unknown',reason:'recovered_attempting_unknown'});unknown++;}
      else if(['pending','generating','reply_ready'].includes(job.status)) {
        if(job.actor_protocol===2&&job.turn_closed===true&&Array.isArray(job.actor_actions)
            &&job.actor_actions.length===1&&job.actor_actions[0]?.kind==='close'
            &&job.actor_actions[0]?.status==='silent'&&safeAgentRunId(job.agent_run_id)){
          let closed;
          try{closed=store.ledger.db.prepare(`SELECT 1 FROM visible_agent_runs
            WHERE source='qq_group' AND task_ref=? AND run_id=? AND status='silent' AND delivery_status='not_sent'`)
            .get(key,job.agent_run_id);}catch{}
          if(closed){
            store.write(key,{...job,status:'silent',reason:'recovered_closed_silent'});
            continue;
          }
        }
        if(v2ActionWasAttempted(job)){
          store.write(key,exhaustV2ActionAttempt(job));
          continue;
        }
        if(job.status==='generating') {
          const generationAttempts=generationAttemptsFor(job)||1;
          store.write(key,{...job,status:'pending',reason:'generation_interrupted',generation_attempts:generationAttempts,
            ...(generationAttempts>=MAX_GENERATION_ATTEMPTS?{attempt_exhausted:true}:{})});
        }
        const resumed=store.read(key)??job;
        if(generationRetryExhausted(resumed))continue;
        if(resumed.natural_candidate===true) {
          if(naturalCandidateStarted(resumed))enqueue(resumed);else startupNaturalCandidates.push(resumed);
        } else enqueue(resumed);
      }
    }
    const naturalTime=job=>{
      const event=Number(job.event_time);if(Number.isFinite(event)&&event>0)return event*1000;
      const created=Date.parse(job.created_at);return Number.isFinite(created)?created:null;
    };
    const timedNatural=startupNaturalCandidates.map(job=>({job,time:naturalTime(job)}));
    const reliable=timedNatural.filter(item=>item.time!==null).sort((a,b)=>a.time-b.time||a.job.key.localeCompare(b.job.key));
    // If chronology is absent, do not guess which input to discard: preserve it through the normal queue.
    for(const {job} of timedNatural.filter(item=>item.time===null))enqueue(job);
    for(const {job} of reliable.slice(0,-1))store.write(job.key,{...job,status:'silent',reason:'natural_coalesced',text:undefined});
    if(reliable.length){const job=store.read(reliable.at(-1).job.key);naturalPending={job,receivedAt:clock()};scheduleNaturalDrain();}
    eventTurns?.reconcileQueued();
    let nextGrowthPoll=0;
    while(clock()<deadline&&!stopping){ if(!controlCurrent()||!configCurrent()){stopping=true;exitReason='control_changed';break;} if(received>=maxMessages&&pending.size===0&&backgroundFileCaptures.size===0&&!characterTasks?.busy){
      if(drawingAuthorized(config))try{await deliverDeferred();}catch(error){processingFailures++;if(!stopOnDispatchFailure(error))lifecycleReason='deferred_delivery_failed';}
      exitReason='message_limit';break;
    } if(eventTurns&&clock()>=nextGrowthPoll){
      nextGrowthPoll=clock()+1000;
      const turn=chain.then(()=>{growth.tick();void growth.drain();return eventTurns.drainInternal();});chain=turn.catch(()=>{});await turn;
    } if(deferredStore&&clock()>=nextDeferredPoll){try{
      const turn=chain.then(()=>deliverDeferred());chain=turn.catch(()=>{});await turn;
    }catch(error){processingFailures++;if(!stopOnDispatchFailure(error))lifecycleReason='deferred_delivery_failed';stopping=true;}nextDeferredPoll=clock()+1000;} if(clock()>=nextEpisodeMaintenanceAt&&pending.size===0&&modelInFlight===0&&!deferredDraining&&!characterTasks?.busy){nextEpisodeMaintenanceAt=clock()+30000;void episodeFinalizer.requestMaintenance();void experience.drain();} await sleep(25); }
    stopping=true;
    await characterTasks?.finish();
    await Promise.allSettled([...pending]);
    await Promise.allSettled([...backgroundFileCaptures.values()]);
    const finalControl=readControl(root,config);
    outcome=lifecycleReason||(!configCurrent()?'config_changed':finalControl.stopped?'stopped':finalControl.paused?'paused':exitReason||deferredIssueReason||'time_limit');
    return {status:outcome,received,accepted,unknown,duplicates,conflicts,intake_failures:intakeFailures,processing_failures:processingFailures,
      episode_context_write_errors:episodeRecordErrors,brain_outcome_write_errors:brainRecordErrors,...countJobStatuses(store.events,store.ledger),last_safe_reason:lifecycleReason||exitReason||deferredIssueReason||outcome,
      ...(dispatchFailure?{failure_operation:dispatchFailure.operation}:{})};
  } catch(e) { outcome=e instanceof GroupWorkerError||e instanceof EventDispatchError?e.message:'worker_failed';return {status:outcome,last_safe_reason:outcome,
    ...(e instanceof EventDispatchError?{failure_operation:e.operation}:{})}; }
  finally {
    stopping=true;try{unsub?.()}catch{};try{unsubscribeClose?.()}catch{};try{transport?.close?.()}catch{};
    await episodeFinalizer.drain(1000);
    await growth.finish();
    try{await learning.flush();}catch{}
    try{deferredStore?.close();}catch{}
    try{eventTurns?.close();}catch{}
    try{const summary=path.join(store.base,`lifecycle-${config.identity}.json`);checkComponents(root,summary,{allowMissingLeaf:true});atomicWrite(summary,{role:'qq_group_worker_lifecycle',identity:config.identity,session_id:sessionId,group_id:config.groupId,control_revision:runRevision,status:outcome,last_safe_reason:lifecycleReason||exitReason||deferredIssueReason||outcome,ended_at:new Date().toISOString(),...countJobStatuses(store.events,store.ledger)});}catch{}
    lease.release();try{store.ledger.close()}catch{}
  }
}

if(process.argv[1]&&path.resolve(process.argv[1])===fileURLToPath(import.meta.url)) {
  const argv=process.argv.slice(2);let command=argv.shift();if(typeof command==='string'&&command.startsWith('group-'))command=command.slice(6);const vals=new Map();
  try {
    while(argv.length){const k=argv.shift();if(!['--root','--session-id','--max-seconds','--max-messages'].includes(k)||!argv.length)throw new GroupWorkerError('arguments_invalid');vals.set(k,argv.shift());}
    const root=rootDir(vals.get('--root')), sessionId=vals.get('--session-id');if(!sessionId||!['run','check','status','stop','pause','resume','recover'].includes(command))throw new GroupWorkerError('arguments_invalid');
    const config=loadConfig(root,sessionId);if(!config||config.disabled){process.stdout.write(`${JSON.stringify({status:config?.disabled?'disabled':'foreign'})}\n`);process.exitCode=1;}
    else if(command==='check')process.stdout.write(`${JSON.stringify({status:'ready',receive_enabled:true,send_enabled:sendAuthorized(config),connection:'not_checked',receiving:'not_observed',send_acceptance:'not_observed',model_config_required:true})}\n`);
    else if(command==='pause'||command==='resume'||command==='stop') {const control=updateControl(root,config,command);process.stdout.write(`${JSON.stringify({status:command==='stop'?'stop_requested':`${command}d`,control_revision:control.revision})}\n`);}
    else if(command==='status') {
      const control=readControl(root,config), lockFile=path.join(root,'qq-group-worker-state',`worker-${config.identity}.lock`);let lock=null,lockPresent=false;
      try {const s=fs.lstatSync(lockFile);lockPresent=true;if(!s.isFile()||s.isSymbolicLink())throw 0;lock=JSON.parse(fs.readFileSync(lockFile,'utf8'));}catch{}
      const processObservation=lock?observeWorkerProcess(lock,root,sessionId):{pid_state:'unknown',identity_state:'not_checked'};
      const alive=processObservation.pid_state==='alive',processVerified=processObservation.identity_state==='verified';
      const leaseValid=!!lock&&lock.role==='qq_group_worker'&&lock.script==='companion_group_worker.mjs'&&lock.script_path===fileURLToPath(import.meta.url)&&lock.root===root&&lock.session_id===sessionId&&lock.identity===config.identity&&lock.config_version===config.snapshot&&lock.control_revision===control.revision&&Date.parse(lock.lease_until)>Date.now();
      const running=alive&&processVerified&&leaseValid, storeDir=path.join(root,'qq-group-worker-state',config.identity),ledgerCounts=readTerminalCounts(path.join(root,'qq-group-worker-state',`terminal-${config.identity}.sqlite`),config.identity);
      const counts=countJobStatuses(storeDir,{counts:()=>ledgerCounts});let lastSafeReason='';
      try{const summaryPath=path.join(root,'qq-group-worker-state',`lifecycle-${config.identity}.json`);const summary=readJson(summaryPath);if(summary.role==='qq_group_worker_lifecycle'&&summary.identity===config.identity)lastSafeReason=summary.last_safe_reason??'';}catch{}
      const deferredFile=path.join(root,'qq-group-worker-state',`deferred-${config.identity}.sqlite`),deferredInflight=countDeferredInflight(deferredFile,sessionId,config.groupId,config.botId);
      const status=classifyWorkerStatus({control,observation:processObservation,leaseValid,lockPresent,deferredInflight});
      process.stdout.write(`${JSON.stringify({status,process_alive:processObservation.pid_state==='alive',pid_state:processObservation.pid_state,process_verified:processVerified,identity_state:processObservation.identity_state,lease_valid:leaseValid,lock_present:lockPresent,control_revision:control.revision,paused:control.paused,stopped:control.stopped,authenticated:running&&!!lock.authenticated_at,received:running?lock.received:0,accepted:counts.accepted,send_accepted:counts.accepted,pending:counts.pending,unknown:counts.unknown,attempting:counts.attempting,refused:counts.refused,silent:counts.silent,last_safe_reason:lastSafeReason,deferred_inflight:deferredInflight,send_enabled:sendAuthorized(config),connection:running&&lock.authenticated_at?'authenticated':'not_observed',receiving:running?lock.received:'not_observed',session_id:sessionId,group_id:config.groupId,
        ...(running?{reading:{latest_received_source:lock.latest_received_source??null,
          latest_observed_scene:lock.latest_observed_scene??null}}:{})})}\n`);
    }
    else if(command==='recover') {const store=stateStore(root,config);try{if(stopRequested(root,config)){process.stdout.write(`${JSON.stringify({status:'paused_or_stopped'})}\n`);}else{const result=reclaimStaleLock(store,config);if(result.status==='recovered'){const owner=readJson(result.archive);const interrupted=interruptDeferredRunFromOwner(store.base,config,owner);result.interrupted_deferred=interrupted.count;if(interrupted.reason)result.deferred_reason=interrupted.reason;}process.stdout.write(`${JSON.stringify(result)}\n`);if(result.status==='refused')process.exitCode=1;}}finally{store.ledger.close();}}
    else {
      if(isolatedQqProfile(root))throw new GroupWorkerError('isolated_transport_required');
      const drawingPlugin=drawingAuthorized(config)&&config.worker.drawing_runner==='codex-native-v1'
        ?await loadCapabilityPlugin(root,'nai-drawing'):null;
      const transportFactory=productionTransportFactory;
      const sendReply=async args=>{
        const ctl=readControl(root,config);
        if(!sendAuthorized(config)||ctl.revision!==args.controlRevision||ctl.paused||ctl.stopped||!configCurrentGuard(root,sessionId,config))
          return {status:'rejected',send_state:'not_started',reason:'source_not_current'};
        return args.artifact?transport.sendGroupImage(args.groupId,args.artifact,args.text):transport.sendGroupMessage(args.groupId,args.text);
      };
      let transport;
      const result=await runGroupWorker({root,sessionId,transportFactory:async()=>{transport=await productionTransportFactory();return transport;},
        modelGenerator:productionModelGenerator(root,config),brainCharacter:()=>readBrainPublicCharacter({python:PYTHON}),drawingPlugin,
        deferredGenerator:drawingPlugin?.capabilities.drawing??null,sendReply,sendArtifactAvailable:true,maxSeconds:Number(vals.get('--max-seconds')??3600),maxMessages:Number(vals.get('--max-messages')??20)});
      process.stdout.write(`${JSON.stringify(result)}\n`);
    }
  } catch(error) {process.stdout.write(`${JSON.stringify({status:error instanceof GroupWorkerError?error.message:'worker_failed'})}\n`);process.exitCode=2;}
}
