import {spawn} from 'node:child_process';
import {Buffer} from 'node:buffer';

const SAFE_STATUS=new Set(['completed','failed','missing','pending','running','interrupted','stopped']);
const SAFE_REASON=/^[a-z][a-z0-9_]{0,63}$/;
const SHA256=/^[a-f0-9]{64}$/;
const localDatePattern=/^\d{4}-\d{2}-\d{2}$/;

function validDay(value){
  if(typeof value!=='string'||!localDatePattern.test(value))return false;
  const date=new Date(`${value}T00:00:00.000Z`);
  return Number.isFinite(date.valueOf())&&date.toISOString().slice(0,10)===value;
}

export function diaryDueAt(localDate,timeZone='Asia/Shanghai'){
  if(!validDay(localDate)||typeof timeZone!=='string'||!timeZone.trim())throw new TypeError('diary_day_invalid');
  const [year,month,day]=localDate.split('-').map(Number);
  const target=Date.UTC(year,month-1,day,23,50,0,0);
  let candidate=target;
  const formatter=new Intl.DateTimeFormat('en-GB',{timeZone,year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'});
  for(let i=0;i<3;i++){
    const parts=Object.fromEntries(formatter.formatToParts(new Date(candidate))
      .filter(part=>part.type!=='literal').map(part=>[part.type,Number(part.value)]));
    const observed=Date.UTC(parts.year,parts.month-1,parts.day,parts.hour,parts.minute,parts.second,0);
    candidate+=target-observed;
  }
  const result=new Date(candidate).toISOString();
  const local=formatter.formatToParts(new Date(result));
  const fields=Object.fromEntries(local.filter(part=>part.type!=='literal').map(part=>[part.type,part.value]));
  if(`${fields.year}-${fields.month}-${fields.day}`!==localDate||fields.hour!=='23'||fields.minute!=='50')
    throw new TypeError('diary_due_at_invalid');
  return result;
}

function safeResult(value,day,{requireCompleted=false}={}){
  if(!value||typeof value!=='object'||Array.isArray(value)||!SAFE_STATUS.has(value.status)
      ||value.day!==day)throw new Error('diary_result_invalid');
  if(requireCompleted&&value.status!=='completed'){
    if(value.status==='failed')return {status:'failed',day,...(typeof value.reason==='string'&&SAFE_REASON.test(value.reason)?{reason:value.reason}:{})};
    if(value.status==='pending'||value.status==='running')return {status:value.status,day};
    throw new Error('diary_run_not_completed');
  }
  if(value.status==='completed'){
    if(!Number.isSafeInteger(value.word_count)||value.word_count<1000||value.word_count>12000
        ||value.relative_path!==`persona-runtime/diary/${day}.md`||!SHA256.test(value.body_sha256??''))
      throw new Error('diary_result_invalid');
    return {status:'completed',day,word_count:value.word_count,relative_path:value.relative_path,body_sha256:value.body_sha256};
  }
  return {status:value.status,day,...(typeof value.reason==='string'&&SAFE_REASON.test(value.reason)?{reason:value.reason}:{})};
}

function runProcess(executable,args,{spawnImpl=spawn,timeoutMs=240_000,maxOutputBytes=32_768}={}){
  return new Promise((resolve,reject)=>{
    let child;
    try{child=spawnImpl(executable,args,{windowsHide:true,stdio:['ignore','pipe','ignore']});}
    catch{reject(new Error('diary_runner_unavailable'));return;}
    const chunks=[];let size=0,finished=false;
    const done=(error,value)=>{if(finished)return;finished=true;clearTimeout(timer);error?reject(error):resolve(value);};
    const timer=setTimeout(()=>{try{child.kill();}catch{}done(new Error('diary_runner_timeout'));},timeoutMs);
    child.stdout?.on('data',chunk=>{
      const data=Buffer.isBuffer(chunk)?chunk:Buffer.from(String(chunk));size+=data.length;
      if(size>maxOutputBytes){try{child.kill();}catch{}done(new Error('diary_output_too_large'));return;}
      chunks.push(data);
    });
    child.once('error',()=>done(new Error('diary_runner_unavailable')));
    child.once('close',code=>done(null,{code,stdout:Buffer.concat(chunks).toString('utf8')}));
  });
}

function parseOutput(result){
  if(!result||typeof result.stdout!=='string'||result.stdout.length>32_768)throw new Error('diary_runner_output_invalid');
  try{return JSON.parse(result.stdout.trim());}catch{throw new Error('diary_runner_output_invalid');}
}

export function createCompanionDiaryRunner({python,script,root,sessionId,spawnImpl=spawn,timeoutMs=240_000}={}){
  for(const [name,value] of Object.entries({python,script,root,sessionId}))
    if(typeof value!=='string'||!value.trim())throw new TypeError(`diary_${name}_required`);
  if(!Number.isInteger(timeoutMs)||timeoutMs<1000||timeoutMs>900_000)throw new RangeError('diary_timeout_invalid');
  async function invoke(action,day,remainingMs=timeoutMs){
    if(!validDay(day))throw new TypeError('diary_day_invalid');
    const args=['-X','utf8','-B',script,action,'--root',root,'--session-id',sessionId,'--day',day];
    const result=await runProcess(python,args,{spawnImpl,timeoutMs:Math.max(1000,remainingMs)});
    const parsed=parseOutput(result);
    if(result.code!==0&&parsed?.status!=='failed')throw new Error('diary_runner_failed');
    return safeResult(parsed,day,{requireCompleted:action==='run'});
  }
  function verifyEvent({localDate,eventId,dueAt}){
    if(!validDay(localDate)||eventId!==`diary-daily:nai:${localDate}`
        ||typeof dueAt!=='string'||!Number.isFinite(Date.parse(dueAt)))throw new TypeError('diary_event_invalid');
    const parts=new Intl.DateTimeFormat('en-GB',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hourCycle:'h23'})
      .formatToParts(new Date(dueAt));
    const fields=Object.fromEntries(parts.filter(part=>part.type!=='literal').map(part=>[part.type,part.value]));
    if(`${fields.year}-${fields.month}-${fields.day}`!==localDate||fields.hour!=='23'||fields.minute!=='50')
      throw new TypeError('diary_due_at_invalid');
    return localDate;
  }
  return Object.freeze({
    run:async event=>{
      const localDate=verifyEvent(event),deadline=Date.now()+timeoutMs;
      let result=await invoke('run',localDate,deadline-Date.now());
      if(result.status!=='pending'&&result.status!=='running')return result;
      while(Date.now()<deadline){
        await new Promise(resolve=>setTimeout(resolve,Math.min(1000,Math.max(1,deadline-Date.now()))));
        if(Date.now()>=deadline)break;
        result=await invoke('status',localDate,deadline-Date.now());
        if(result.status==='completed'||result.status==='failed')return result;
        if(result.status!=='pending'&&result.status!=='running')return {status:'failed',day:localDate,reason:'diary_status_unavailable'};
      }
      return {status:'failed',day:localDate,reason:'diary_timeout'};
    },
    status:({localDate}={})=>invoke('status',localDate),
  });
}
