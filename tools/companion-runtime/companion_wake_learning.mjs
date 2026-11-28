import {spawn} from 'node:child_process';
import path from 'node:path';

// A child may read/reflect; the QQ worker keeps receiving while it runs.
export function createWakeLearningRunner({root,scope,profileRoot,python='python',
  clock=()=>new Date(),spawnProcess=spawn,timeoutMs=240_000,onResult=()=>{}}={}){
  let active=null,last={status:'not_started'};
  function start({wakeId,paused=false}={}){
    if(active)return snapshot();
    if(paused)return {status:'paused'};
    const args=['-X','utf8','-B',path.join(import.meta.dirname,'companion_wake_learning.py'),
      '--root',root,'--scope',JSON.stringify(scope),'--now',clock().toISOString()];
    if(profileRoot)args.push('--profile-root',profileRoot);
    if(wakeId)args.push('--trigger-id',wakeId);
    const child=spawnProcess(python,args,{cwd:root,windowsHide:true,shell:false,stdio:['ignore','pipe','pipe']});
    last={status:'running',wake_id:wakeId};
    active=new Promise(resolve=>{
      let text='',done=false,failure=null,terminationTimer;
      const finish=result=>{
        if(done)return;done=true;clearTimeout(timer);clearTimeout(terminationTimer);last={...result,wake_id:wakeId};
        try{onResult(last);}catch{}resolve(last);
      };
      const stop=reason=>{failure=reason;child.kill();terminationTimer??=setTimeout(()=>
        finish({status:'failed',reason:'wake_learning_termination_unconfirmed'}),5000);};
      const timer=setTimeout(()=>stop('wake_learning_timeout'),timeoutMs);
      child.stdout.setEncoding('utf8');
      child.stdout.on('data',chunk=>{text+=chunk;if(text.length>128*1024)stop('wake_learning_result_invalid');});
      child.stderr.on('data',()=>{});
      child.once('error',()=>{failure='wake_learning_child_failed';});
      child.once('close',async code=>{
        clearTimeout(timer);
        clearTimeout(terminationTimer);
        let result;
        try{if(failure||code!==0)throw Error();result=JSON.parse(text.trim().split(/\r?\n/).at(-1));
          if(!result||typeof result!=='object'||Array.isArray(result)||typeof result.status!=='string')throw Error();}
        catch{result={status:'failed',reason:failure??'wake_learning_result_invalid'};}
        // The original writer is now closed. Reconcile only its exact trigger;
        // a committed result or a newer claim is never overwritten.
        if(wakeId){
          result.lifecycle=await reconcile(wakeId,result.reason??'child_exited_without_result');
          if(result.lifecycle?.affected>0&&result.status==='completed')
            result={...result,status:'failed',reason:'child_exited_without_result'};
        }
        finish(result);
      });
    }).finally(()=>{active=null;});
    return snapshot();
  }
  function reconcile(wakeId,reason){
    const accepted=new Set(['wake_learning_timeout','wake_learning_child_failed','wake_learning_result_invalid',
      'result_unverified','finish_failed','child_exited_without_result']);
    return new Promise(resolve=>{
      let output='',settled=false;
      const close=value=>{if(settled)return;settled=true;clearTimeout(timer);resolve(value);};
      const args=['-X','utf8','-B',path.join(import.meta.dirname,'companion_wake_learning.py'),
        '--root',root,'--scope',JSON.stringify(scope),'--finalize-trigger','--trigger-id',wakeId,
        '--failure-reason',accepted.has(reason)?reason:'child_exited_without_result'];
      if(profileRoot)args.push('--profile-root',profileRoot);
      const helper=spawnProcess(python,args,{cwd:root,windowsHide:true,shell:false,stdio:['ignore','pipe','pipe']});
      const timer=setTimeout(()=>{helper.kill();close({status:'unavailable',reason:'finalization_timeout'});},10000);
      helper.stdout.setEncoding('utf8');
      helper.stdout.on('data',chunk=>{if(output.length<128*1024)output+=chunk;});
      helper.stderr.on('data',()=>{});
      helper.once('error',()=>close({status:'unavailable',reason:'finalization_child_failed'}));
      helper.once('close',code=>{try{if(code!==0)throw Error();close(JSON.parse(output.trim().split(/\r?\n/).at(-1)));}
        catch{close({status:'unavailable',reason:'finalization_result_invalid'});}});
    });
  }
  function snapshot(){return {...last};}
  return {start,snapshot,busy:()=>active!==null,finish:()=>active??Promise.resolve(last)};
}
