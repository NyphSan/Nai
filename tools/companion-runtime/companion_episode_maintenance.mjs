import { spawn } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { characterConnectionFile, characterExecutionLifecycle } from './companion_character_config.mjs';

const HERE=path.dirname(fileURLToPath(import.meta.url));
const SCRIPT=path.join(HERE,'companion_episode_maintenance.py');
const PYTHON='C:/Users/LocalUser/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe';

export function runEpisodeArchiveMaintenance({root,sessionId,surface,groupId=null,spawnProcess=spawn,timeoutMs=20000,signal=null}={}){
  try{
    if(!['episode','session24h'].includes(characterExecutionLifecycle(root)))return Promise.resolve({status:'skipped',code:'lifecycle_not_maintained'});
    const binding=characterConnectionFile(root);if(!binding)return Promise.resolve({status:'skipped',code:'binding_unavailable'});
    if(!path.isAbsolute(root)||typeof sessionId!=='string'||!sessionId||!['owner','group'].includes(surface)
      ||surface==='group'&&(!/^[1-9]\d*$/.test(groupId??'')))return Promise.resolve({status:'skipped',code:'scope_invalid'});
    const profileRoot=path.dirname(binding);
    const args=['-X','utf8','-B',SCRIPT,'--profile-root',profileRoot,'--runtime-root',root,'--surface',surface,'--session-id',sessionId];
    if(surface==='group')args.push('--group-id',groupId);
    return new Promise(resolve=>{
      let child,output='',settled=false,timer=null,onAbort=()=>{};
      const finish=value=>{if(settled)return;settled=true;clearTimeout(timer);signal?.removeEventListener?.('abort',onAbort);resolve(value);};
      try{child=spawnProcess(PYTHON,args,{cwd:HERE,windowsHide:true,stdio:['ignore','pipe','ignore']});}
      catch{finish({status:'archive_pending',code:'maintenance_unavailable'});return;}
      onAbort=()=>{finish({status:'archive_pending',code:'maintenance_aborted'});try{child.kill();}catch{}};
      timer=setTimeout(()=>{finish({status:'archive_pending',code:'maintenance_timeout'});try{child.kill();}catch{}},timeoutMs);
      if(signal?.aborted){onAbort();return;}
      signal?.addEventListener?.('abort',onAbort,{once:true});
      child.stdout?.setEncoding?.('utf8');
      child.stdout?.on?.('data',chunk=>{output+=chunk;if(output.length>4096){try{child.kill();}catch{}finish({status:'archive_pending',code:'maintenance_output_invalid'});}});
      child.on('error',()=>finish({status:'archive_pending',code:'maintenance_unavailable'}));
      child.on('close',code=>{try{const value=JSON.parse(output);finish(code===0?value:{status:'archive_pending',code:'maintenance_failed'});}
        catch{finish({status:'archive_pending',code:'maintenance_output_invalid'});}});
    });
  }catch{return Promise.resolve({status:'archive_pending',code:'maintenance_unavailable'});}
}
