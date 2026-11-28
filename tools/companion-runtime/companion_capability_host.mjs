import fs from 'node:fs';
import path from 'node:path';
import {randomUUID} from 'node:crypto';
import {pathToFileURL} from 'node:url';
import {DatabaseSync} from 'node:sqlite';

const catalog=path.join(import.meta.dirname,'companion-capabilities');
const idPattern=/^[a-z][a-z0-9-]{0,79}$/;

function stateFile(root) {
  const parent=path.dirname(root);
  const profile=['group-routes','private-routes'].includes(path.basename(parent))?path.dirname(parent):root;
  return path.join(profile,'capability-plugins.json');
}

function states(root) {
  try {
    const file=stateFile(root);
    const stat=fs.lstatSync(file);
    if(!stat.isFile()||stat.isSymbolicLink()||stat.size>16384)throw Error('invalid');
    const parsed=JSON.parse(fs.readFileSync(file,'utf8'));
    if(parsed.schema!==1||!parsed.plugins||Array.isArray(parsed.plugins)||typeof parsed.plugins!=='object')throw Error('invalid');
    for(const [id,status] of Object.entries(parsed.plugins))
      if(!idPattern.test(id)||!['enabled','disabled','detached'].includes(status))throw Error('invalid');
    return parsed.plugins;
  } catch(error) {
    if(error.code==='ENOENT')return {};
    throw Error('capability_plugin_state_invalid');
  }
}

function declaration(id) {
  if(!idPattern.test(id))throw Error('capability_plugin_id_invalid');
  const dir=path.join(catalog,id);
  const spec=JSON.parse(fs.readFileSync(path.join(dir,'manifest.json'),'utf8'));
  if(spec.id!==id||typeof spec.version!=='string'||!Array.isArray(spec.capabilities)
    ||!spec.capabilities.length||!spec.capabilities.every(name=>idPattern.test(name))||spec.entry!=='provider.mjs')
    throw Error('capability_plugin_manifest_invalid');
  return {...spec,entry:path.join(dir,spec.entry)};
}

export function capabilityPluginStatus(root,id) {
  try{return states(root)[id]??'enabled';}catch{return 'unavailable';}
}

export async function loadCapabilityPlugin(root,id) {
  try {
    if(capabilityPluginStatus(root,id)!=='enabled')return null;
    const spec=declaration(id);
    const provider=await import(pathToFileURL(spec.entry).href);
    const handlers=provider.createProvider({root});
    if(!handlers||Object.keys(handlers).length!==spec.capabilities.length
      ||!spec.capabilities.every(name=>typeof handlers[name]==='function'))throw Error('capability_plugin_exports_invalid');
    return {id:spec.id,version:spec.version,capabilities:handlers};
  } catch {return null;}
}

export function countCapabilityInFlight(files,id) {
  let count=0;
  for(const file of files){
    try {
      const st=fs.lstatSync(file);
      if(!st.isFile()||st.isSymbolicLink()||fs.realpathSync(file)!==file)throw Error('unsafe_task_ledger');
    } catch(error){if(error.code==='ENOENT')continue;throw error;}
    const db=new DatabaseSync(file,{readOnly:true});
    try {
      db.exec('PRAGMA query_only=ON; PRAGMA busy_timeout=2000');
      if(id==='nai-qzone'){
        if(db.prepare("SELECT 1 FROM sqlite_master WHERE type='table' AND name='companion_autonomous_deliveries'").get())
          count+=Number(db.prepare("SELECT count(*) AS count FROM companion_autonomous_deliveries d JOIN deferred_tasks t USING(task_id) WHERE d.target_kind='qzone' AND d.state='attempted' AND t.consumption_state='delivering'").get().count);
        continue;
      }
      if(id==='nai-vision'&&path.basename(file)==='companion-events.sqlite'){
        if(db.prepare("SELECT 1 FROM sqlite_master WHERE type='table' AND name='companion_appearance_tasks'").get())
          count+=Number(db.prepare("SELECT count(*) AS count FROM companion_appearance_tasks WHERE status='started'").get().count);
        continue;
      }
      count+=Number(db.prepare(`SELECT count(*) AS count FROM deferred_tasks
        WHERE status IN ('pending','claimed') AND (json_extract(input_json,'$.capabilityPlugin.id')=?
          OR (?='nai-drawing' AND (json_extract(input_json,'$.capability')='drawing'
             OR json_extract(input_json,'$.drawingIntent') IS NOT NULL)))`).get(id,id).count);
    } finally {db.close();}
  }
  return count;
}

export function manageCapabilityPlugin(root,id,action,{inFlight=null}={}) {
  if(!idPattern.test(id)||!['status','enable','disable','detach'].includes(action))throw Error('capability_plugin_arguments_invalid');
  let spec=null;
  try{spec=declaration(id);}catch{}
  const configured=states(root);
  const status=configured[id]??'enabled';
  if(action==='status')return {id,version:spec?.version??null,status,supplied:!!spec,
    load_eligible:status==='enabled'&&!!spec&&fs.existsSync(spec.entry)};
  if(action==='enable'&&!spec)return {id,status:'refused',reason:'capability_plugin_missing'};
  if(action==='detach'&&status!=='detached'){
    if(status!=='disabled')return {id,status:'refused',reason:'disable_before_detach'};
    if(!Number.isSafeInteger(inFlight)||inFlight<0)return {id,status:'refused',reason:'capability_task_ledger_unavailable'};
    if(inFlight>0)return {id,status:'draining',in_flight:inFlight};
  }
  const next={enable:'enabled',disable:'disabled',detach:'detached'}[action];
  if(next===status)return {id,version:spec?.version??null,status,changed:false};
  const file=stateFile(root);
  if(fs.realpathSync(path.dirname(file))!==path.dirname(file))throw Error('capability_plugin_profile_unverified');
  const temporary=`${file}.${randomUUID()}.tmp`;
  try {
    fs.writeFileSync(temporary,JSON.stringify({schema:1,plugins:{...configured,[id]:next}})+'\n',{flag:'wx',flush:true});
    fs.renameSync(temporary,file);
  } finally {if(fs.existsSync(temporary))fs.unlinkSync(temporary);}
  return {id,version:spec?.version??null,status:next,changed:true};
}
