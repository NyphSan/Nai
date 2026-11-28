import fs from 'node:fs';
import path from 'node:path';
import {createHash} from 'node:crypto';
import {DatabaseSync} from 'node:sqlite';

export const BINDING_REVISION='group-private-source-v2';

const UUID=/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const ROUTE=/^group-[0-9a-f]{12}$/;
function regular(file){
 const s=fs.lstatSync(file);
 if(!s.isFile()||s.isSymbolicLink()||fs.realpathSync(file)!==path.resolve(file))throw Error('binding_source_unverified');
}
const readJson=file=>{regular(file);return JSON.parse(fs.readFileSync(file,'utf8'));};

/** Metadata only. No schema initialization, message text, private ledger or
 * activity filtering: completed/paused/UNKNOWN executions stay protected.
 */
export function readProtectedBindings(profileRoot){
 const root=fs.realpathSync(profileRoot);
 if(root!==path.resolve(profileRoot))throw Error('binding_root_unverified');
 const result=new Map(),seen=new Set();
 const groupDirectory=path.join(root,'group-routes');
 const entries=fs.existsSync(groupDirectory)?fs.readdirSync(groupDirectory,{withFileTypes:true}).filter(x=>x.isDirectory()).map(x=>{
  const runtime_root=path.join(groupDirectory,x.name);
  const marker=path.join(runtime_root,'qq-group-worker-state','identity.json');
  if(!fs.existsSync(marker))return null;
  return {key:x.name,runtime_root,session_id:readJson(marker).session_id};
 }).filter(Boolean):[];
 for(const entry of entries){
  if(!ROUTE.test(entry.key)||seen.has(entry.key))throw Error('binding_route_invalid');
  seen.add(entry.key);
  const routeRoot=path.join(root,'group-routes',entry.key);
  if(path.resolve(entry.runtime_root)!==routeRoot||fs.realpathSync(routeRoot)!==routeRoot)throw Error('binding_route_mismatch');
  const worker=readJson(path.join(routeRoot,'worker-group.json'));
  const qq=readJson(path.join(routeRoot,'qq-group.json'));
  const groupId=worker.group_id,botId=qq.bot_qq,session=entry.session_id;
  if(!/^[1-9][0-9]*$/.test(groupId)||!/^[1-9][0-9]*$/.test(botId)||
     session!==`qq-direct:${botId}:group:${groupId}`||worker.session_id!==session||qq.session_id!==session||
     qq.group_id!==groupId||qq.account_id!==botId)throw Error('binding_identity_mismatch');
  const identity=createHash('sha256').update(JSON.stringify({sessionId:session,groupId,botId,accountId:botId})).digest('hex');
  const state=path.join(routeRoot,'qq-group-worker-state');
  const marker=readJson(path.join(state,'identity.json'));
  if(marker.identity!==identity||marker.session_id!==session||marker.group_id!==groupId||marker.bot_qq!==botId)throw Error('binding_marker_mismatch');
  const file=path.join(state,`terminal-${identity}.sqlite`);regular(file);
  const db=new DatabaseSync(file,{readOnly:true});
  try{
   db.exec('PRAGMA query_only=ON');
   if(db.prepare("SELECT value FROM terminal_meta WHERE key='identity'").get()?.value!==identity)throw Error('binding_ledger_mismatch');
   const rows=db.prepare("SELECT DISTINCT thread_id,route FROM visible_agent_runs WHERE source='qq_group' AND thread_id IS NOT NULL LIMIT 10001").all();
   if(rows.length>10000)throw Error('binding_capacity_exceeded');
   for(const row of rows){
    if(!UUID.test(row.thread_id)||row.route!==entry.key)throw Error('binding_run_mismatch');
    const id=row.thread_id.toLowerCase();
    if(result.has(id)&&result.get(id)!==entry.key)throw Error('binding_thread_conflict');
    result.set(id,entry.key);
   }
  }finally{db.close();}
 }
 const privateDirectory=path.join(root,'private-routes');
 const privateRoots=[root,...(fs.existsSync(privateDirectory)?fs.readdirSync(privateDirectory,{withFileTypes:true}).filter(x=>x.isDirectory()).map(x=>path.join(privateDirectory,x.name)):[])];
 for(const privateRoot of privateRoots){
  if(fs.realpathSync(privateRoot)!==privateRoot)throw Error('binding_private_root_unverified');
  const file=path.join(privateRoot,'qq-worker-state','accepted-ledger.sqlite');
  if(!fs.existsSync(file))continue;regular(file);
  const db=new DatabaseSync(file,{readOnly:true});
  try{
   db.exec('PRAGMA query_only=ON');
   if(!db.prepare("SELECT 1 FROM sqlite_master WHERE type='table' AND name='visible_agent_runs'").get())continue;
   const session=db.prepare("SELECT value FROM ledger_meta WHERE key='thread_id'").get()?.value;
   if(typeof session!=='string'||!session)throw Error('binding_private_identity_mismatch');
   const binding='private-'+createHash('sha256').update(session).digest('hex').slice(0,12);
   const rows=db.prepare("SELECT DISTINCT thread_id,route FROM visible_agent_runs WHERE source='qq_private' AND native_requested=1 AND thread_id IS NOT NULL LIMIT 10001").all();
   if(rows.length>10000)throw Error('binding_capacity_exceeded');
   for(const row of rows){
    if(!UUID.test(row.thread_id)||row.route!=='owner')throw Error('binding_private_run_mismatch');
    const id=row.thread_id.toLowerCase();
    if(result.has(id)&&result.get(id)!==binding)throw Error('binding_thread_conflict');
    result.set(id,binding);
   }
  }finally{db.close();}
 }
 return result;
}

export function createLedgerThreadGuard(profileRoot){
 // The initial read fails before any gateway listener is opened. Later reads
 // fail closed; a failed lookup must never mean "ordinary unprotected chat".
 readProtectedBindings(profileRoot);
 return id=>{
  if(!UUID.test(id))throw Error('binding_thread_id_invalid');
  return readProtectedBindings(profileRoot).has(id.toLowerCase());
 };
}
