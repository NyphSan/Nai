import {spawnSync} from 'node:child_process';
import {fileURLToPath} from 'node:url';
const directory=fileURLToPath(new URL('.',import.meta.url));
/** Existing public reader validates its pinned role card; never calls private context. */
export function readBrainPublicCharacter({python='python',now=Date.now()}={}){
  const result=spawnSync(python,['-X','utf8','-B','-c',
    'import json;from companion_persona_core import read_public_character;print(json.dumps(read_public_character(),ensure_ascii=False))'],
    {cwd:directory,encoding:'utf8',windowsHide:true,timeout:10000,maxBuffer:65536});
  if(result.status!==0)return null;
  try{const value=JSON.parse(result.stdout);if(value.status!=='ok')return null;
    return value;}catch{return null;}
}

/** Only the primary owner host calls this. Group/other-private hosts never do. */
export function readBrainOwnerInterest(profile,{python='python',now=Date.now()}={}){
  const result=spawnSync(python,['-X','utf8','-B','-c',
    'import json,sys;from companion_exploration import read_bound_interest;s,r=read_bound_interest(sys.argv[1]);print(json.dumps(s,ensure_ascii=False))',profile],
    {cwd:directory,encoding:'utf8',windowsHide:true,timeout:10000,maxBuffer:65536});
  if(result.status!==0)return [];
  try{const row=JSON.parse(result.stdout);
    const value=row?.status==='active'?[{owner:'nai',text:row.interest,revision:row.revision,
      source_id:`interest:${row.source.experience_id}:${row.source.source_sha256}`}]:[];
    return value;
  }catch{return [];}
}

/** Read bounded self state; the Python reader verifies the canonical owner binding. */
export function readBrainOwnerWakeSelf(profile,scope,{python='python',situation='owner wake'}={}){
  if(!scope||scope.kind!=='private'||scope.personaId!=='wakaba_mutsumi'
      ||typeof scope.sessionId!=='string'||typeof scope.conversationId!=='string'||typeof scope.botId!=='string')
    return {schema:'nai-wake-self-v1',status:'refused',error:'owner_private_scope_required'};
  const boundScope={personaId:scope.personaId,sessionId:scope.sessionId,kind:scope.kind,
    conversationId:scope.conversationId,botId:scope.botId};
  const result=spawnSync(python,['-X','utf8','-B','-c',
    'import json,sys;from companion_wake_self import read_wake_self;print(json.dumps(read_wake_self(sys.argv[1],json.loads(sys.argv[2]),sys.argv[3]),ensure_ascii=False,separators=(",",":")))',
    profile,JSON.stringify(boundScope),String(situation)],
    {cwd:directory,encoding:'utf8',windowsHide:true,timeout:15000,maxBuffer:262144});
  if(result.error||result.status!==0)
    return {schema:'nai-wake-self-v1',status:'unavailable',error:'wake_self_reader_failed'};
  try{
    const value=JSON.parse(result.stdout.trim().split(/\r?\n/).at(-1));
    return value&&value.schema==='nai-wake-self-v1'&&typeof value.status==='string'
      ?value:{schema:'nai-wake-self-v1',status:'unavailable',error:'wake_self_result_invalid'};
  }catch{return {schema:'nai-wake-self-v1',status:'unavailable',error:'wake_self_result_invalid'};}
}
