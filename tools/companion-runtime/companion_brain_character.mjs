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
