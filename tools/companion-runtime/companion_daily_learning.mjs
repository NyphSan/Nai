import {spawn} from 'node:child_process';
import path from 'node:path';

const SCRIPT=path.join(import.meta.dirname,'companion_daily_learning.py');

function runPython({python,root,scope,profileRoot,now,paused,spawnProcess=spawn,timeoutMs=300_000}){
  return new Promise((resolve,reject)=>{
    const args=['-X','utf8','-B',SCRIPT,'--root',root,'--scope',JSON.stringify(scope),'--now',now.toISOString()];
    if(profileRoot)args.push('--profile-root',profileRoot);
    if(paused)args.push('--paused');
    const child=spawnProcess(python,args,{cwd:root,shell:false,windowsHide:true,stdio:['ignore','pipe','pipe']});
    let stdout='',stderr='',settled=false;
    const finish=(error,value)=>{if(settled)return;settled=true;clearTimeout(timer);error?reject(error):resolve(value);};
    const timer=setTimeout(()=>{child.kill();finish(new Error('daily_learning_timeout'));},timeoutMs);
    child.stdout.setEncoding('utf8');child.stderr.setEncoding('utf8');
    child.stdout.on('data',chunk=>{stdout+=chunk;if(stdout.length>128*1024){child.kill();finish(new Error('daily_learning_output_limit'));}});
    child.stderr.on('data',chunk=>{stderr+=chunk;if(stderr.length>16*1024)stderr=stderr.slice(-16*1024);});
    child.once('error',error=>finish(error));
    child.once('close',code=>{
      if(code!==0)return finish(new Error('daily_learning_process_failed'));
      try{
        const lines=stdout.trim().split(/\r?\n/);
        const result=JSON.parse(lines.at(-1));
        finish(null,result);
      }catch{finish(new Error('daily_learning_result_invalid'));}
    });
  });
}

/**
 * A lightweight, single-flight adapter for the existing private worker timer.
 * Calling tick starts a bounded Python child and returns immediately with its
 * promise; it never sends QQ messages or blocks the event loop on source/model IO.
 */
export function createDailyLearningRunner({root,scope,profileRoot,python='python',clock=()=>new Date(),spawnProcess=spawn,
  timeoutMs=300_000,onResult=()=>{},onError=()=>{}}={}){
  if(typeof root!=='string'||!path.isAbsolute(root)||!scope||typeof scope!=='object')throw new TypeError('daily_learning_binding_invalid');
  let active=null;
  function tick({paused=false}={}){
    if(active)return active;
    const now=clock();
    if(!(now instanceof Date)||!Number.isFinite(now.getTime()))throw new TypeError('daily_learning_clock_invalid');
    active=runPython({python,root,scope,profileRoot,now,paused,spawnProcess,timeoutMs})
      .then(result=>{onResult(result);return result;})
      .catch(error=>{onError(error);return {status:'failed',reason:'daily_learning_runner_failed'};})
      .finally(()=>{active=null;});
    return active;
  }
  return {tick,busy:()=>active!==null,finish:()=>active??Promise.resolve()};
}

export function createDailyLearningSchedule({runner,intervalMs=60_000,clock=setInterval,clear=clearInterval,
  enabled=()=>true,paused=()=>false,onError=()=>{}}={}){
  if(!runner||typeof runner.tick!=='function'||typeof enabled!=='function'||typeof paused!=='function')
    throw new TypeError('daily_learning_schedule_invalid');
  let timer=null;
  function pulse(){
    if(!enabled()||paused()||runner.busy?.())return;
    Promise.resolve(runner.tick({paused:false})).catch(onError);
  }
  function start(){if(timer===null)timer=clock(pulse,intervalMs);}
  function stop(){if(timer!==null){clear(timer);timer=null;}}
  return {start,stop,pulse,running:()=>timer!==null};
}
