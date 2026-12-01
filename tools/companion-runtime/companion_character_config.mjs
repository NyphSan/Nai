import fs from 'node:fs';
import path from 'node:path';
// One execution-service binding, inherited by admitted conversations. This is
// neither an admission list nor a capability grant and contains no recipient.
export function characterConnectionFile(runtimeRoot){
 let directory=path.resolve(runtimeRoot);
 for(let depth=0;depth<12;depth++){
  const file=path.join(directory,'character-execution.json');
  if(fs.existsSync(file)){
   const s=fs.lstatSync(file);
   if(!s.isFile()||s.isSymbolicLink()||fs.realpathSync(file)!==file||s.size>16384)throw Error('character_execution_config_invalid');
   return file;
  }
  const parent=path.dirname(directory);if(parent===directory)break;directory=parent;
 }
 return null;
}

export function characterExecutionLifecycle(runtimeRoot){
 const file=characterConnectionFile(runtimeRoot);if(!file)return null;
 let value;try{value=JSON.parse(fs.readFileSync(file,'utf8'));}catch{throw Error('character_execution_config_invalid');}
 const lifecycle=value?.execution_lifecycle??'shared';
 if(!value||typeof value!=='object'||Array.isArray(value)||!['shared','episode','session24h'].includes(lifecycle)
   ||typeof value.node_path!=='string'||!value.node_path||typeof value.descriptor_path!=='string'||!value.descriptor_path
   ||(lifecycle==='shared'&&typeof value.thread_id!=='string')
   ||(['episode','session24h'].includes(lifecycle)&&Object.hasOwn(value,'thread_id'))){
   throw Error('character_execution_config_invalid');
 }
 return lifecycle;
}

export function characterExecutionFinalizerEnabled(runtimeRoot){
 return ['episode','session24h'].includes(characterExecutionLifecycle(runtimeRoot));
}
