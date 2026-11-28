import path from 'node:path';
import {spawn as nodeSpawn} from 'node:child_process';

const PROJECT=path.resolve(import.meta.dirname,'../..');
const PRIMARY=path.join(PROJECT,'outputs/2026-10-27-gpt-companion-roadmap/runtime-data');
const PYTHON='C:/Users/LocalUser/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe';
export function isPrimaryRepairRoute(root){return path.resolve(root).toLowerCase()===PRIMARY.toLowerCase();}
export function isExplicitRepairRequest(text){
  if(typeof text!=='string'||/(?:不用|不要|暂不|先别).{0,6}(?:修|处理|排查|动代码)/u.test(text))return false;
  if(!/(?:故障|坏了|报错|失败|卡住|失效|不能用|打不开|看不到|看不见|无法|bug|功能|模块)/iu.test(text))return false;
  return /(?:请|帮我|去|马上|现在|继续|给我|让你|要你|需要你).{0,16}(?:修复|修好|修一下|排查|弄好)|(?:^|[，。！；,;])\s*(?:修复|修好|修一下|排查)|(?:分析|诊断|排查).{0,8}(?:并|后|再).{0,8}(?:修复|修好)/u.test(text);
}
export function repairBridge(value,{spawn=nodeSpawn}={}){
  return new Promise((resolve,reject)=>{
    const child=spawn(PYTHON,['-X','utf8','-B',path.join(import.meta.dirname,'companion_repair_client.py')],{windowsHide:true,stdio:['pipe','pipe','ignore']});
    let output='',ended=false;const finish=(error,result)=>{if(ended)return;ended=true;clearTimeout(timer);error?reject(error):resolve(result);};
    const timer=setTimeout(()=>{child.kill();finish(Error('repair_bridge_timeout'));},10000);
    child.on('error',()=>finish(Error('repair_bridge_unavailable')));child.stdin.on('error',()=>{});
    child.stdout.setEncoding('utf8');child.stdout.on('data',chunk=>{output+=chunk;if(output.length>131072){child.kill();finish(Error('repair_output_limit'));}});
    child.on('close',code=>{try{const result=JSON.parse(output);if(code!==0||result.error)throw Error('repair_bridge_unavailable');finish(null,result);}catch{finish(Error('repair_bridge_unavailable'));}});
    child.stdin.end(JSON.stringify(value));
  });
}
export function createRepairRunner({root,sessionId,peerId,botId,bridge=repairBridge,sleep=ms=>new Promise(resolve=>setTimeout(resolve,ms)),now=()=>Date.now()}){
  if(!isPrimaryRepairRoute(root))return null;
  return async function({task,prompt,signal}){
    if(task?.input?.sourceSenderId!==peerId||!task?.input?.sourceMessageId)
      return {kind:'outcome',outcome:'refused',code:'repair_owner_required',summary:'这个入口不接受此来源的工程修复请求。',effect_certainty:'not_started'};
    const binding={root,sessionId,peerId,botId};
    let submitted;
    try{submitted=await bridge({...binding,payload:{action:'submit',summary:prompt,sourceMessageId:task.input.sourceMessageId,linkedRun:task.taskId}});}
    catch{return {kind:'outcome',outcome:'failed',code:'repair_submission_unconfirmed',summary:'修复入口没有返回工单回执；请原工程负责人核对原消息，未自动重复提交。',effect_certainty:'uncertain'};}
    const ticketId=submitted.ticket?.ticket_id??submitted.item?.ticket_id??submitted.ticket_id;
    if(!ticketId)return {kind:'outcome',outcome:'failed',code:'repair_ticket_missing',summary:'修复入口返回了无效工单结果，需要原工程负责人核对。',effect_certainty:'uncertain'};
    const start=now();
    while(!signal?.aborted&&now()-start<590000){
      let response;
      try{response=await bridge({...binding,payload:{action:'get',ticket_id:ticketId}});}
      catch{return {kind:'text',text:JSON.stringify({repair_ticket_id:ticketId,status:'waiting_owner',reason:'repair_status_unavailable',summary:'原工单仍保留；状态连接中断，需要原工程负责人核对，没有重建或重复提交。'})};}
      const ticket=response.ticket??response;
      if(['complete','completed','failed','waiting_owner'].includes(ticket.status))
        return {kind:'text',text:JSON.stringify({repair_ticket_id:ticketId,status:ticket.status,phase:ticket.phase,
          result:ticket.result??null,failure:ticket.failure??null,waiting_for:ticket.waiting_for??null})};
      await sleep(1500);
    }
    return {kind:'text',text:JSON.stringify({repair_ticket_id:ticketId,status:'waiting_owner',reason:'repair_wait_limit',
      summary:'修复仍可在原工单继续查看，没有重建或重复提交。'})};
  };
}
