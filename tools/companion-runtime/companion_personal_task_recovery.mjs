import fs from 'node:fs';
import path from 'node:path';

const OWNER_SCHEMA='nai-personal-runtime-v1';
const OWNER_ROLE='nai_personal_runtime_owner';
const UUID=/^[a-f0-9-]{36}$/;
const MOOD_EVENT=/^mood-dice:[A-Za-z0-9_-]{1,128}$/;

export function personalDeferredRunId(pid,ownerToken){
  if(!Number.isSafeInteger(pid)||pid<1||typeof ownerToken!=='string'||!UUID.test(ownerToken))
    throw new TypeError('personal_owner_identity_invalid');
  return `personal-runtime-${pid}-${ownerToken}`;
}

function staleArchiveName(name){
  const match=/^owner\.lock\.stale-(\d+)-(\d+)-([a-f0-9-]{36})$/.exec(name);
  if(!match)return null;
  const pid=Number(match[1]),archivedAt=Number(match[2]);
  return Number.isSafeInteger(pid)&&pid>0&&Number.isSafeInteger(archivedAt)&&archivedAt>0
    ?{pid,archivedAt}:null;
}

function readTrustedArchive(directory,name,sessionId){
  const identity=staleArchiveName(name);if(!identity)return null;
  const file=path.join(directory,name);let before;
  try{
    before=fs.lstatSync(file);
    if(!before.isFile()||before.isSymbolicLink()||before.size>8192||fs.realpathSync(file)!==file)return null;
    const value=JSON.parse(fs.readFileSync(file,'utf8').replace(/^\uFEFF/,''));
    const after=fs.lstatSync(file);
    if(after.isSymbolicLink()||!after.isFile()||after.dev!==before.dev||after.ino!==before.ino||after.size!==before.size)return null;
    if(value?.schema!==OWNER_SCHEMA||value.role!==OWNER_ROLE||value.pid!==identity.pid
        ||value.session_id!==sessionId||typeof value.owner_token!=='string'||!UUID.test(value.owner_token)
        ||typeof value.process_started_at!=='string'||!Number.isFinite(Date.parse(value.process_started_at)))return null;
    return {pid:identity.pid,ownerToken:value.owner_token,processStartedAt:value.process_started_at};
  }catch{return null;}
}

/**
 * Convert only already-archived, OS-confirmed stale personal owner locks into
 * UNKNOWN deferred results. This never retries the underlying task.
 */
export function recoverPersonalDeferredRunsFromStaleLocks({profileRoot,sessionId,scope,store,limit=32}={}){
  if(typeof profileRoot!=='string'||!profileRoot||typeof sessionId!=='string'||!sessionId
      ||!scope||scope.sessionId!==sessionId||!store||typeof store.interruptRun!=='function'
      ||!Number.isInteger(limit)||limit<1||limit>128)
    throw new TypeError('personal_deferred_recovery_input_invalid');
  let directory;
  try{
    const profile=fs.realpathSync(profileRoot),profileStat=fs.lstatSync(profileRoot);
    if(!profileStat.isDirectory()||profileStat.isSymbolicLink()||profile!==profileRoot)
      return {status:'unavailable',interrupted_task_ids:[],inspected:0};
    directory=path.join(profile,'persona-runtime');
    const dirStat=fs.lstatSync(directory);
    if(!dirStat.isDirectory()||dirStat.isSymbolicLink()||fs.realpathSync(directory)!==directory)
      return {status:'unavailable',interrupted_task_ids:[],inspected:0};
  }catch(error){
    if(error?.code==='ENOENT')return {status:'no_archives',interrupted_task_ids:[],inspected:0};
    return {status:'unavailable',interrupted_task_ids:[],inspected:0};
  }
  const archives=fs.readdirSync(directory).map(name=>({name,identity:staleArchiveName(name)}))
    .filter(item=>item.identity).sort((a,b)=>b.identity.archivedAt-a.identity.archivedAt).slice(0,limit);
  const interrupted=[];let inspected=0;
  for(const item of archives){
    const prior=readTrustedArchive(directory,item.name,sessionId);if(!prior)continue;
    inspected++;
    const runId=personalDeferredRunId(prior.pid,prior.ownerToken);
    const result=store.interruptRun(runId,{scope,confirmedStopped:true,
      ownsTask:task=>MOOD_EVENT.test(task?.input?.sourceTaskRef??'')});
    for(const taskId of result?.taskIds??[])if(typeof taskId==='string'&&!interrupted.includes(taskId))interrupted.push(taskId);
  }
  return {status:'checked',interrupted_task_ids:interrupted,inspected};
}
