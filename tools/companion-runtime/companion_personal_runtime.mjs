#!/usr/bin/env node
import { randomUUID } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { spawn, spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { runPrivateWorker } from './companion_private_worker.mjs';
import { personalDeferredRunId } from './companion_personal_task_recovery.mjs';

const SCRIPT=fileURLToPath(import.meta.url);
const DESCRIPTOR='descriptor.json';
const LOCK='owner.lock';
const STOP='stop-request.json';
const OWNERSHIP='ownership.json';
const DESC_SCHEMA='nai-personal-runtime-v1';
const STOP_SCHEMA='nai-personal-runtime-stop-v1';
const OWNER_SCHEMA='nai-personal-runtime-ownership-v1';
const SAFE_RESULT=new Set(['time_limit','managed_stop','stopped','worker_failed','disabled','foreign','internal_owner_mismatch','config_changed']);
const SAFE_FAILURE_CODES=new Set(['ERR_SQLITE_ERROR','ERR_SQLITE_BUSY','EBUSY','EPERM','EACCES','ENOSPC','ENOENT','EIO',
  'type_error','range_error','unexpected_error']);
const SAFE_FAILURE_FRAME=/^companion_[a-z_]+\.mjs:\d{1,6}:\d{1,6}$/;
const PROCESS_STARTED_AT=new Date(performance.timeOrigin).toISOString();
export const personalRuntimeProcessStartedAt=PROCESS_STARTED_AT;
let runtimeSpawner=spawn;
let processIdentityProbe=null;

function fail(code){const error=new Error(code);error.code=code;throw error;}
function readJson(file,max=16384){
  try{const st=fs.lstatSync(file);if(!st.isFile()||st.isSymbolicLink()||st.size>max||fs.realpathSync(file)!==file)fail('unsafe_file');return JSON.parse(fs.readFileSync(file,'utf8').replace(/^\uFEFF/,''));}
  catch(error){if(error?.code==='ENOENT')return null;throw error;}
}
function safeRoot(value){
  const root=fs.realpathSync(value),st=fs.statSync(root);
  if(!st.isDirectory())fail('profile_invalid');
  return root;
}
function runtimeDir(root,{create=false}={}){
  const dir=path.join(root,'persona-runtime');
  if(create&&!fs.existsSync(dir))fs.mkdirSync(dir,{recursive:false});
  const st=fs.lstatSync(dir);
  if(!st.isDirectory()||st.isSymbolicLink()||fs.realpathSync(dir)!==dir)fail('runtime_directory_invalid');
  return dir;
}
function readBinding(root){
  const worker=readJson(path.join(root,'worker-private.json'),4096),qq=readJson(path.join(root,'qq-private.json'),4096);
  if(typeof worker?.thread_id!=='string'||qq?.thread_id!==worker.thread_id
      ||!/^\d{1,20}$/.test(qq.bot_qq??'')||!/^\d{1,20}$/.test(qq.master_qq??''))fail('owner_binding_unavailable');
  return {sessionId:worker.thread_id,peerId:qq.master_qq,botId:qq.bot_qq};
}
function readOwnership(root,sessionId){
  const value=readJson(path.join(runtimeDir(root),OWNERSHIP),4096);
  if(value?.schema!==OWNER_SCHEMA||value.session_id!==sessionId||value.owner!=='personal_runtime')fail('internal_owner_not_migrated');
  return value;
}
function ensureOwnership(root,sessionId){
  const dir=runtimeDir(root,{create:true}),file=path.join(dir,OWNERSHIP),prior=readJson(file,4096);
  const qqLock=path.join(root,'qq-worker-state','worker.lock');
  if(prior?.schema===OWNER_SCHEMA&&prior.owner==='personal_runtime'&&prior.session_id===sessionId)return prior;
  if(prior&&(prior.schema!==OWNER_SCHEMA||prior.session_id!==sessionId||prior.owner!=='qq_worker'))fail('internal_owner_not_migrated');
  if(fs.existsSync(qqLock))fail('legacy_qq_worker_must_exit_before_migration');
  // The new internal FIFO has a separate scope; old queued/UNKNOWN records remain untouched.
  const marker={schema:OWNER_SCHEMA,owner:'personal_runtime',session_id:sessionId,version:1,migrated_at:new Date().toISOString()};
  durableJson(file,marker);
  return marker;
}
function durableJson(file,value){
  const tmp=`${file}.${process.pid}.${randomUUID()}.tmp`,fd=fs.openSync(tmp,'wx',0o600);
  try{fs.writeFileSync(fd,`${JSON.stringify(value)}\n`,'utf8');fs.fsyncSync(fd);}finally{fs.closeSync(fd);}
  try{fs.renameSync(tmp,file);}catch(error){try{fs.unlinkSync(tmp);}catch{}throw error;}
}
function descriptorPath(root){return path.join(runtimeDir(root),DESCRIPTOR);}
function lockPath(root){return path.join(runtimeDir(root),LOCK);}
function stopPath(root){return path.join(runtimeDir(root),STOP);}
function withOwnerGuard(root,action){
  const dir=runtimeDir(root),database=new DatabaseSync(path.join(dir,'owner-guard.sqlite'));
  try{
    database.exec('PRAGMA busy_timeout=10000');
    database.exec('BEGIN IMMEDIATE');
    try{const value=action();database.exec('COMMIT');return value;}
    catch(error){try{database.exec('ROLLBACK');}catch{}throw error;}
  }finally{database.close();}
}
function lockStatus(root){
  const lock=readJson(lockPath(root),4096);
  if(!lock)return {exists:false,match:false};
  return {exists:true,match:lock.schema===DESC_SCHEMA&&lock.role==='nai_personal_runtime_owner'
    &&Number.isSafeInteger(lock.pid)&&typeof lock.owner_token==='string'&&lock.owner_token.length>=32};
}
function safeDescriptor(root){
  const descriptor=readJson(descriptorPath(root),16384);
  if(!descriptor||descriptor.schema!==DESC_SCHEMA)return null;
  const lock=readJson(lockPath(root),4096);
  const lockMatches=!!lock&&lock.pid===descriptor.pid&&lock.owner_token===descriptor.owner_token&&lock.process_started_at===descriptor.process_started_at;
  return {schema:DESC_SCHEMA,pid:descriptor.pid,process_started_at:descriptor.process_started_at,
    state:descriptor.state,last_tick_at:descriptor.last_tick_at??null,next_tick_at:descriptor.next_tick_at??null,
    next_slot_at:descriptor.next_slot_at??null,current_operation:descriptor.current_operation??null,
    last_result:descriptor.last_result??null,reason:descriptor.reason??null,
    ledger_path:'qq-worker-state/companion-events.sqlite',lock_matches:lockMatches};
}
function processIdentity(pid,startedAt){
  if(!Number.isSafeInteger(pid)||pid<1||typeof startedAt!=='string'||!Number.isFinite(Date.parse(startedAt)))return 'unknown';
  const scriptName=path.basename(SCRIPT);
  const query=`$p=Get-CimInstance Win32_Process -Filter 'ProcessId=${pid}' -ErrorAction SilentlyContinue; if($null -eq $p){'missing'}else{[pscustomobject]@{created=$p.CreationDate.ToUniversalTime().ToString('o');command=$p.CommandLine}|ConvertTo-Json -Compress}`;
  const result=spawnSync('powershell.exe',['-NoProfile','-NonInteractive','-Command',query],{encoding:'utf8',windowsHide:true,timeout:5000});
  if(result.error||result.status!==0)return 'unknown';
  const output=result.stdout.trim();if(output==='missing')return 'dead';
  try{const value=JSON.parse(output),created=Date.parse(value.created),expected=Date.parse(startedAt);
    if(!Number.isFinite(created)||!Number.isFinite(expected))return 'unknown';
    if(Math.abs(created-expected)>1100)return 'creation_mismatch';
    return typeof value.command==='string'&&value.command.includes(scriptName)&&/\brun\b/i.test(value.command)?'match':'unknown';
  }catch{return 'unknown';}
}
function observedProcessIdentity(pid,startedAt){
  try{return (processIdentityProbe??processIdentity)(pid,startedAt);}catch{return 'unknown';}
}
function safeReason(value){return typeof value==='string'&&/^[a-z_]{1,60}$/.test(value)?value:null;}

function start(root){
  runtimeDir(root,{create:true});
  const binding=readBinding(root);
  const preflight=withOwnerGuard(root,()=>{
    ensureOwnership(root,binding.sessionId);
    if(readJson(stopPath(root),4096))fail('resume_required');
    if(fs.existsSync(lockPath(root))){
      const existing=status(root);
      if(existing.status==='running')return {status:'already_running',pid:existing.descriptor?.pid??null};
      recoverStaleOwnerLock(root,binding);
    }
    const qqLock=path.join(root,'qq-worker-state','worker.lock');
    if(fs.existsSync(qqLock)){
      const owner=readJson(qqLock,4096);
      if(owner?.role!=='qq_private_worker'||owner.thread_id!==binding.sessionId
        ||owner.internal_events_owner!=='personal_runtime'||owner.internal_events_owner_version!==1)fail('qq_worker_lock_present');
    }
    return null;
  });
  if(preflight)return preflight;
  const child=runtimeSpawner(process.execPath,[SCRIPT,'run','--root',root],{cwd:path.resolve(path.dirname(SCRIPT),'../..'),detached:true,windowsHide:true,stdio:'ignore',env:{...process.env,COMPANION_ACTOR_PROTOCOL:'2'}});
  child.unref();
  return {status:'starting',pid:Number.isSafeInteger(child.pid)?child.pid:null,reason:null};
}
function recoverStaleOwnerLock(root,binding){
  const file=lockPath(root),descriptorFile=descriptorPath(root);
  const lock=readJson(file,4096),descriptor=readJson(descriptorFile,16384);
  const trusted=lock?.schema===DESC_SCHEMA&&lock.role==='nai_personal_runtime_owner'
    &&Number.isSafeInteger(lock.pid)&&lock.pid>0&&typeof lock.owner_token==='string'&&lock.owner_token.length>=32
    &&lock.session_id===binding.sessionId&&typeof lock.process_started_at==='string'&&Number.isFinite(Date.parse(lock.process_started_at))
    &&descriptor?.schema===DESC_SCHEMA&&descriptor.pid===lock.pid&&descriptor.owner_token===lock.owner_token
    &&descriptor.process_started_at===lock.process_started_at&&descriptor.session_id===binding.sessionId
    &&['running','stopping'].includes(descriptor.state);
  if(!trusted)fail('runtime_lock_present');
  const identity=observedProcessIdentity(lock.pid,lock.process_started_at);
  if(identity!=='dead'&&identity!=='creation_mismatch')fail(identity==='match'?'runtime_lock_present':'runtime_lock_identity_unknown');
  // Avoid renaming a replacement owner if another process changed the file during the OS query.
  const current=readJson(file,4096);
  if(!current||current.pid!==lock.pid||current.owner_token!==lock.owner_token||current.process_started_at!==lock.process_started_at)
    fail('runtime_lock_changed');
  const archive=`${file}.stale-${lock.pid}-${Date.now()}-${randomUUID()}`;
  try{fs.renameSync(file,archive);}catch(error){if(error?.code==='ENOENT')fail('runtime_lock_changed');throw error;}
  return archive;
}
function requestStop(root){
  runtimeDir(root);
  if(!fs.existsSync(lockPath(root)))return {status:'not_running',reason:'owner_lock_absent'};
  if(!fs.existsSync(stopPath(root)))durableJson(stopPath(root),{schema:STOP_SCHEMA,requested_at:new Date().toISOString(),request_id:randomUUID()});
  try{
    const descriptor=readJson(descriptorPath(root),16384),lock=readJson(lockPath(root),4096);
    if(descriptor?.schema===DESC_SCHEMA&&lock?.pid===descriptor.pid&&lock?.owner_token===descriptor.owner_token)
      durableJson(descriptorPath(root),{...descriptor,state:'stopping',reason:'stop_requested',updated_at:new Date().toISOString()});
  }catch{}
  return {status:'stopping',reason:'graceful_stop_requested'};
}
function resume(root){
  runtimeDir(root);
  if(fs.existsSync(lockPath(root)))fail('runtime_still_running');
  const file=stopPath(root),value=readJson(file,4096);
  if(value){if(value.schema!==STOP_SCHEMA)fail('stop_request_invalid');fs.unlinkSync(file);}
  return start(root);
}
function status(root){
  if(!fs.existsSync(path.join(root,'persona-runtime')))return {status:'not_configured',descriptor:null,stop_requested:false};
  runtimeDir(root);
  const descriptor=safeDescriptor(root);
  const lock=lockStatus(root);
  const stop=!!readJson(stopPath(root),4096);
  const identity=lock.exists&&descriptor?.lock_matches?observedProcessIdentity(descriptor.pid,descriptor.process_started_at):'missing';
  const state=lock.exists?(lock.match&&descriptor?.lock_matches&&identity==='match'?stop?'stopping':'running':'unknown'):
    descriptor?.state==='failed'?'failed':stop?'stopped':'not_running';
  return {status:state,descriptor:descriptor?{...descriptor,process_identity:identity}:null,stop_requested:stop};
}
function acquireOwner(root,binding){
  return withOwnerGuard(root,()=>{
    const dir=runtimeDir(root),file=path.join(dir,LOCK),token=randomUUID(),started=PROCESS_STARTED_AT;
    const qqLock=path.join(root,'qq-worker-state','worker.lock');
    if(fs.existsSync(qqLock)){
      const owner=readJson(qqLock,4096);
      if(owner?.role!=='qq_private_worker'||owner.thread_id!==binding.sessionId
        ||owner.internal_events_owner!=='personal_runtime'||owner.internal_events_owner_version!==1)fail('qq_worker_lock_present');
    }
    const fd=fs.openSync(file,'wx',0o600);
    const held=fs.fstatSync(fd);
    const record={schema:DESC_SCHEMA,role:'nai_personal_runtime_owner',pid:process.pid,owner_token:token,
      process_started_at:started,session_id:binding.sessionId};
    try{fs.writeFileSync(fd,`${JSON.stringify(record)}\n`,'utf8');fs.fsyncSync(fd);}catch(error){fs.closeSync(fd);throw error;}
    const release=()=>{try{
      const st=fs.lstatSync(file),current=JSON.parse(fs.readFileSync(file,'utf8'));
      if(st.isFile()&&!st.isSymbolicLink()&&st.dev===held.dev&&st.ino===held.ino&&current.owner_token===token&&current.pid===process.pid){fs.closeSync(fd);fs.unlinkSync(file);}
    }catch{try{fs.closeSync(fd);}catch{}}};
    return {token,started,sessionId:binding.sessionId,release};
  });
}
export function cleanResult(result){
  if(!result||typeof result!=='object')return null;
  const failureFrames=Array.isArray(result.failure_frames)
    ?[...new Set(result.failure_frames.filter(frame=>typeof frame==='string'&&SAFE_FAILURE_FRAME.test(frame)))].slice(0,4):[];
  return {status:SAFE_RESULT.has(result.status)?result.status:'worker_failed',
    ...(safeReason(result.reason)?{reason:result.reason}:{}),
    ...(safeReason(result.failure_phase)?{failure_phase:result.failure_phase}:{}),
    ...(safeReason(result.failure_operation)?{failure_operation:result.failure_operation}:{}),
    ...(SAFE_FAILURE_CODES.has(result.failure_code)?{failure_code:result.failure_code}:{}),
    ...(Number.isSafeInteger(result.sqlite_code)&&result.sqlite_code>=0&&result.sqlite_code<=65535
      ?{sqlite_code:result.sqlite_code}:{}),
    ...(failureFrames.length?{failure_frames:failureFrames}:{})};
}
function updateDescriptor(root,identity,changes){
  const previous=readJson(descriptorPath(root),16384)??{};
  durableJson(descriptorPath(root),buildDescriptor(previous,identity,changes));
}
export function buildDescriptor(previous,identity,changes={}){
  return {...previous,schema:DESC_SCHEMA,pid:process.pid,owner_token:identity.token,
    process_started_at:identity.started,session_id:identity.sessionId,state:'running',...changes,updated_at:new Date().toISOString()};
}
async function run(root){
  const binding=readBinding(root);readOwnership(root,binding.sessionId);
  if(readJson(stopPath(root),4096))fail('resume_required');
  const identity=acquireOwner(root,binding);
  const runtimeStop=()=>!!readJson(stopPath(root),4096);
  let current={state:'running',current_operation:'starting',last_tick_at:null,next_tick_at:null,next_slot_at:null,last_result:null,reason:null};
  let lastStatusWrite=0;
  const onRuntimeStatus=changes=>{
    const merged={...current,...changes,state:'running'},now=Date.now();
    const meaningful=['current_operation','next_slot_at','reason'].some(key=>merged[key]!==current[key]);
    if(!meaningful&&now-lastStatusWrite<5000)return;
    current=merged;lastStatusWrite=now;updateDescriptor(root,identity,current);
  };
  updateDescriptor(root,identity,current);
  process.on('SIGTERM',()=>{try{durableJson(stopPath(root),{schema:STOP_SCHEMA,requested_at:new Date().toISOString(),request_id:randomUUID()});}catch{}});
  try{
    process.env.COMPANION_ACTOR_PROTOCOL='2';
    while(!runtimeStop()){
      current={...current,current_operation:'internal_runtime_start'};updateDescriptor(root,identity,current);
      const result=await runPrivateWorker({root,sessionId:binding.sessionId,maxSeconds:86400,maxMessages:1,
        internalOnly:true,internalStopRequested:runtimeStop,onRuntimeStatus,skipInternalOwnerLock:true,
        internalDeferredRunId:personalDeferredRunId(process.pid,identity.token)});
      current={...current,last_result:cleanResult(result),current_operation:null,
        reason:result?.status==='time_limit'?'scheduled_rotation':result?.status==='managed_stop'?'stop_requested':safeReason(result?.reason)};
      updateDescriptor(root,identity,current);
      if(runtimeStop()||['internal_owner_mismatch','disabled','foreign','config_changed'].includes(result?.status))break;
      if(result?.status!=='time_limit'){current={...current,state:'failed',reason:safeReason(result?.status)??'worker_stopped'};updateDescriptor(root,identity,current);break;}
      await new Promise(resolve=>setTimeout(resolve,1000));
    }
    current={...current,state:current.state==='failed'?'failed':'stopped',current_operation:null,reason:runtimeStop()?'managed_stop':current.reason??'runtime_exit'};
    updateDescriptor(root,identity,current);
  }catch(error){
    current={...current,state:'failed',current_operation:null,last_result:{status:'worker_failed'},reason:safeReason(error?.code)??'runtime_failed'};
    try{updateDescriptor(root,identity,current);}catch{}
    process.exitCode=1;
  }finally{identity.release();}
}
function parse(argv){
  const [action,...rest]=argv;let root=null;
  for(let i=0;i<rest.length;i++){if(rest[i]==='--root')root=rest[++i];else fail('arguments_invalid');}
  if(!['start','status','stop','resume','run'].includes(action)||!root)fail('arguments_invalid');
  return {action,root:safeRoot(root)};
}

export async function executePersonalRuntime(action,root){
  if(action==='run')return run(safeRoot(root));
  const target=safeRoot(root);
  if(action==='start')return start(target);
  if(action==='status')return status(target);
  if(action==='stop')return requestStop(target);
  if(action==='resume')return resume(target);
  fail('arguments_invalid');
}

// Isolated manager tests replace only OS identity lookup and child creation; production defaults stay native.
export function setPersonalRuntimeTestHooks({spawner=null,identityProbe=null}={}){
  runtimeSpawner=spawner??spawn;
  processIdentityProbe=identityProbe;
}
export function withPersonalRuntimeGuard(root,action){return withOwnerGuard(safeRoot(root),action);}

if(process.argv[1]&&path.resolve(process.argv[1])===SCRIPT){
  try{const {action,root}=parse(process.argv.slice(2));const result=await executePersonalRuntime(action,root);
    if(result!==undefined)process.stdout.write(`${JSON.stringify(result)}\n`);
  }catch(error){process.stdout.write(`${JSON.stringify({status:'error',reason:safeReason(error?.code)??'runtime_error'})}\n`);process.exitCode=2;}
}
