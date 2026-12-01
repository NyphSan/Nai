// A temporary fixed-job callback, not a QQ receiver or another task ledger.
import { createServer } from 'node:http';
import { createHash, randomBytes, timingSafeEqual } from 'node:crypto';

const MAX_BODY=16384;
const UUID=/^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const REASONS=new Set(['no_interest','others_conversing','topic_complete','nothing_to_add']);
const TOOL_CALL_ID=/^[A-Za-z0-9._:-]{1,200}$/;
const SOURCE_TASK_REF=/^[A-Za-z0-9._:-]{1,200}$/;
const OUTBOX_ID=/^[A-Za-z0-9._:-]{1,200}$/;

function validBrainDecision(value){
  if(!value||typeof value!=='object'||Array.isArray(value))return false;
  const keys=Object.keys(value).sort().join(','),base='attention,basis_source_ids,choice,stance,willingness';
  if(keys!==base&&keys!=='attention,basis_source_ids,choice,self_activity,stance,willingness')return false;
  if(value.self_activity!==undefined){
    const activity=value.self_activity;
    if(!activity||typeof activity!=='object'||Array.isArray(activity)||Object.keys(activity).sort().join(',')!=='focus,kind,reason'
        ||!['continue_question','curiosity','explore','draw','rest','wait'].includes(activity.kind)
        ||typeof activity.focus!=='string'||!activity.focus.trim()||Array.from(activity.focus).length>160||/[\u0000-\u001f\u007f]/u.test(activity.focus)
        ||typeof activity.reason!=='string'||!activity.reason.trim()||Array.from(activity.reason).length>160||/[\u0000-\u001f\u007f]/u.test(activity.reason))return false;
  }
  if(!['attention','stance'].every(key=>typeof value[key]==='string'&&Array.from(value[key]).length<=160&&!/[\u0000-\u001f]/u.test(value[key]))
      ||!['willing','reluctant','unwilling','undecided'].includes(value.willingness)
      ||!['reply','silent','task','continue_learning','stop_learning'].includes(value.choice)
      ||!Array.isArray(value.basis_source_ids)||value.basis_source_ids.length>8)return false;
  return value.basis_source_ids.every(id=>typeof id==='string'&&id.length>0&&id.length<=200&&!/[\u0000-\u001f]/u.test(id))
    &&new Set(value.basis_source_ids).size===value.basis_source_ids.length;
}

function validStartTaskArgs(args) {
  if (Object.keys(args).some(key => !['capability','request','reference_images','drawing_intent','drawing_task_id','decision'].includes(key))
      || typeof args.capability !== 'string' || typeof args.request !== 'string'
      || !args.request.trim() || Array.from(args.request).length > 1200 || args.request.includes('\0')) return false;
  if(args.decision!==undefined&&!validBrainDecision(args.decision))return false;
  if (args.drawing_intent !== undefined && (args.capability !== 'drawing'
      || !['new','edit','redraw','resend'].includes(args.drawing_intent))) return false;
  if (args.drawing_task_id !== undefined && (args.capability !== 'drawing'
      || typeof args.drawing_task_id !== 'string' || !UUID.test(args.drawing_task_id))) return false;
  if (args.reference_images === undefined) return true;
  const refs = args.reference_images;
  return args.capability === 'drawing' && Array.isArray(refs) && refs.length >= 1 && refs.length <= 3
    && new Set(refs).size === refs.length && refs.every(ref => typeof ref === 'string' && /^ref-[1-9][0-9]?$/.test(ref));
}

export async function createWorkerActionBridge(actions,{protocol=1,sourceTaskRef=null}={}) {
  if(!actions||!['observe','reply','close'].every(name=>typeof actions[name]==='function'))throw new Error('action_adapter_invalid');
  if(![1,2].includes(protocol)||protocol===2&&!SOURCE_TASK_REF.test(sourceTaskRef??''))throw new Error('action_protocol_invalid');
  const token=randomBytes(32).toString('base64url');let observed=false,calls=0,outcome=null,replyText=null,port,closing=false,turnClosed=false,boundRunId=null;
  let boundStickerIds=new Set();
  const bridgeStructuredSticker=protocol===2;
  const stickerLookup=bridgeStructuredSticker&&typeof actions.findStickers==='function';
  const attachmentLookup=protocol===2&&typeof actions.findAttachments==='function';
  const stickerCollection=bridgeStructuredSticker&&typeof actions.collectSticker==='function';
  const taskPreview=protocol===2&&typeof actions.taskPreview==='function';
  let previewCalls=0,statusQueries=0,attachmentLookupCalls=0;
  const addStickerIds=rows=>{
    for(const row of Array.isArray(rows)?rows:[]){
      if(typeof row?.id==='string'&&/^[a-z0-9_-]{1,40}$/.test(row.id))boundStickerIds.add(row.id);
    }
  };
  const inFlight=new Set();
  const actionCache=new Map(),actionRows=new Map();
  const invoke=async(fn,args)=>{const p=Promise.resolve().then(()=>fn(args));inFlight.add(p);try{return await p;}finally{inFlight.delete(p);}};
  const equal=value=>typeof value==='string'&&Buffer.byteLength(value)===Buffer.byteLength(token)&&timingSafeEqual(Buffer.from(value),Buffer.from(token));
  const send=(res,code,value)=>{const body=JSON.stringify(value);res.writeHead(code,{'Content-Type':'application/json','Content-Length':Buffer.byteLength(body),'Cache-Control':'no-store'});res.end(body);};
  const safeRows=()=>[...actionRows.values()].map(row=>({action_id:row.action_id,kind:row.kind,status:row.status,
    action_state:row.status==='attempting'?'in_flight':'terminal',
    ...(row.send_state?{send_state:row.send_state}:{}),...(row.safe_reason?{safe_reason:row.safe_reason}:{}),
    ...(row.receipt_id?{receipt_id:row.receipt_id}:{}),...(row.task_id?{task_id:row.task_id}:{}),...(row.outbox_id?{outbox_id:row.outbox_id}:{})}));
  const resultValue=()=>({status:outcome?.status??'no_action',outcome,
    ...(turnClosed&&outcome?.status==='queued'&&outcome?.send_state==='not_started'&&OUTBOX_ID.test(outcome?.outbox_id??'')?{execution:'completed'}:{}),reply:replyText,
    ...(protocol===2?{turn_closed:turnClosed,actions:safeRows()}: {})});
  const actionIdFor=(runId,toolCallId)=>`act_${createHash('sha256').update(JSON.stringify([sourceTaskRef,runId,toolCallId])).digest('hex')}`;
  const runV2Action=async({tool,args,runId,toolCallId,res})=>{
    if(typeof toolCallId!=='string'||!TOOL_CALL_ID.test(toolCallId)||typeof runId!=='string'||!UUID.test(runId)||runId!==boundRunId)return send(res,400,{status:'refused'});
    if(tool==='qq_action_status'){
      if(Object.keys(args).length!==1||typeof args.tool_call_id!=='string'||!TOOL_CALL_ID.test(args.tool_call_id))return send(res,400,{status:'refused'});
      if(statusQueries>=4)return send(res,429,{status:'refused',reason:'status_query_limit'});
      statusQueries++;
      const actionId=actionIdFor(runId,args.tool_call_id),row=actionRows.get(actionId);
      if(!row)return send(res,404,{status:'refused',reason:'action_not_found'});
      return send(res,200,{status:'ok',action_id:actionId,kind:row.kind,
        action_state:row.status==='attempting'?'in_flight':'terminal',action_status:row.status,
        send_state:row.send_state??'not_started',...(row.safe_reason?{safe_reason:row.safe_reason}:{}),
        ...(row.receipt_id?{receipt_id:row.receipt_id}:{}),...(row.task_id?{task_id:row.task_id}:{}),...(row.outbox_id?{outbox_id:row.outbox_id}:{})});
    }
    const actionId=actionIdFor(runId,toolCallId),requestHash=createHash('sha256').update(JSON.stringify([tool,args])).digest('hex');
    const prior=actionCache.get(actionId);
    if(prior){
      if(prior.requestHash!==requestHash)return send(res,409,{status:'refused',reason:'action_id_conflict'});
      const value=await prior.promise;return send(res,200,{...value,replayed:true});
    }
    if(turnClosed)return send(res,200,{status:'refused',reason:'turn_closed',action_id:actionId});
    if(tool==='qq_task_preview'){
      if(!taskPreview||!['check','recover','verify'].includes(args.operation)
          ||Object.keys(args).length!==(args.operation==='verify'?2:1)
          ||args.operation==='verify'&&(typeof args.observation!=='string'||!args.observation.trim()
            ||Array.from(args.observation).length>240||/[\u0000-\u001f]/.test(args.observation)))return send(res,400,{status:'refused'});
      if(previewCalls>=6)return send(res,200,{status:'refused',reason:'preview_action_limit'});
      previewCalls++;
      const promise=invoke(actions.taskPreview,{...args,runId,actionId}).catch(()=>({status:'unavailable'}));
      actionCache.set(actionId,{requestHash,promise});
      return send(res,200,await promise);
    }
    if(tool==='qq_find_stickers'){
      if(!stickerLookup||Object.keys(args).length!==1||typeof args.query!=='string'||!args.query.trim()
          ||Array.from(args.query).length>80||args.query.includes('\0'))return send(res,400,{status:'refused'});
      calls++;
      const value=await invoke(actions.findStickers,{query:args.query,runId});
      if(value?.status==='ok')addStickerIds(value.stickers);
      return send(res,200,value??{status:'refused'});
    }
    if(tool==='qq_find_attachments'){
      const query=args.query;
      if(!attachmentLookup||Object.keys(args).some(key=>key!=='query')
          ||query!==undefined&&query!==null&&(typeof query!=='string'||Array.from(query).length>120||/[\u0000-\u001f]/.test(query)))
        return send(res,400,{status:'refused'});
      if(attachmentLookupCalls>=4)return send(res,429,{status:'refused',reason:'attachment_lookup_limit'});
      attachmentLookupCalls++;calls++;
      const value=await invoke(actions.findAttachments,{query:typeof query==='string'?query:'',runId});
      return send(res,200,value??{status:'refused'});
    }
    if(tool==='qq_reply'){
      if(args.decision!==undefined&&!validBrainDecision(args.decision))return send(res,400,{status:'refused'});
      if(protocol===1&&(![JSON.stringify(['message']),JSON.stringify(['decision','message'])].includes(JSON.stringify(Object.keys(args).sort()))||typeof args.message!=='string'||!args.message.trim()
          ||Array.from(args.message).length>1200||args.message.includes('\0')))return send(res,400,{status:'refused'});
      if(protocol===2){
        const keys=Object.keys(args);
        const contentKeys=keys.filter(key=>key!=='decision');
        if(keys.some(key=>!['message','sticker_id','decision'].includes(key))||contentKeys.length!==1)return send(res,400,{status:'refused'});
        if('message' in args&&(typeof args.message!=='string'||!args.message.trim()
            ||Array.from(args.message).length>1200||args.message.includes('\0')))return send(res,400,{status:'refused'});
        if('sticker_id' in args&&(typeof args.sticker_id!=='string'||! /^[a-z0-9_-]{1,40}$/.test(args.sticker_id)
            ||!bridgeStructuredSticker
            ||!boundStickerIds.has(args.sticker_id)))return send(res,400,{status:'refused'});
      }
    }
    if(tool==='qq_close_conversation'&&(Object.keys(args).some(key=>!['reason','decision'].includes(key))
        ||args.decision!==undefined&&!validBrainDecision(args.decision)||!REASONS.has(args.reason)))return send(res,400,{status:'refused'});
    if(tool==='qq_start_task'&&(!validStartTaskArgs(args)||typeof actions.startTask!=='function'))return send(res,400,{status:'refused'});
    if(tool==='qq_memory'&&(typeof actions.memory!=='function'||!validMemoryArgs(args)))return send(res,400,{status:'refused'});
    if(tool==='qq_collect_sticker'&&(!stickerCollection||Object.keys(args).length!==3||!/^img-[1-9][0-9]*$/.test(args.image_ref??'')
        ||![[args.label,60],[args.reason,200]].every(([value,max])=>typeof value==='string'&&value.trim()&&Array.from(value).length<=max&&!value.includes('\0'))))return send(res,400,{status:'refused'});
    if(!['qq_reply','qq_close_conversation','qq_start_task','qq_memory','qq_collect_sticker'].includes(tool))return send(res,400,{status:'refused'});
    calls++;
    const kind=tool==='qq_reply'?'reply':tool==='qq_close_conversation'?'close':tool==='qq_memory'?'memory':tool==='qq_collect_sticker'?'collect_sticker':'start_task';
    const row={action_id:actionId,kind,status:'attempting',send_state:tool==='qq_reply'?'unconfirmed':'not_started'};actionRows.set(actionId,row);
    const operation=(async()=>{
      let value;
      const replyMessage=tool==='qq_reply'&&typeof args.sticker_id==='string'?`[[STICKER:${args.sticker_id}]]`:args.message;
      try {
        value=tool==='qq_reply'?await invoke(actions.reply,{message:replyMessage,...(args.decision?{decision:args.decision}:{}),runId,actionId})
          :tool==='qq_close_conversation'?await invoke(actions.close,{reason:args.reason,...(args.decision?{decision:args.decision}:{}),runId,actionId})
            :tool==='qq_memory'?await invoke(actions.memory,{...args,runId,actionId})
              :tool==='qq_collect_sticker'?await invoke(actions.collectSticker,{...args,runId,actionId})
              :await invoke(actions.startTask,{...args,runId,actionId});
      } catch { value={status:'unknown'}; }
      if(!value||typeof value.status!=='string')value={status:'unknown'};
      if(tool==='qq_reply'&&value.status==='queued'
          &&!(value.send_state==='not_started'&&typeof value.outbox_id==='string'&&OUTBOX_ID.test(value.outbox_id)))value={status:'unknown'};
      row.status=value.status;
      if(['not_started','rejected','accepted','unconfirmed'].includes(value.send_state))row.send_state=value.send_state;
      else if(tool==='qq_reply')row.send_state=value.status==='accepted'?'accepted':value.status==='rejected'||value.status==='refused'?'rejected':'unconfirmed';
      if(typeof value.safe_reason==='string'&&/^[a-z0-9_.-]{1,80}$/.test(value.safe_reason))row.safe_reason=value.safe_reason;
      const receipt=value.receiptId??value.receipt_id??value.message_id;
      if((typeof receipt==='string'||Number.isSafeInteger(receipt))&&String(receipt).length<=200)row.receipt_id=String(receipt);
      if(tool==='qq_reply'&&value.status==='queued'&&typeof value.outbox_id==='string'&&OUTBOX_ID.test(value.outbox_id))row.outbox_id=value.outbox_id;
      const taskId=value.task_id??value.taskId;
      if(typeof taskId==='string'&&taskId.length<=200)row.task_id=taskId;
      const queuedReplyStillPending=tool==='qq_close_conversation'&&outcome?.status==='queued'
        &&outcome?.send_state==='not_started'&&typeof outcome?.outbox_id==='string'&&OUTBOX_ID.test(outcome.outbox_id);
      if(tool!=='qq_memory'&&!queuedReplyStillPending)outcome=value;
      if(tool==='qq_reply'&&value.status==='accepted'&&value.sent_now===true)replyText=replyMessage;
      if(tool==='qq_close_conversation'&&(value.status==='silent'||value.turn_closed===true))turnClosed=true;
      return value;
    })();
    actionCache.set(actionId,{requestHash,promise:operation});
    const value=await operation;return send(res,200,{...value,action_id:actionId,
      ...(tool==='qq_reply'?{send_state:row.send_state}:{}),...(row.safe_reason?{safe_reason:row.safe_reason}:{})});
  };
  const server=createServer(async(req,res)=>{
    if(req.headers.host!==`127.0.0.1:${port}`||req.headers.origin!==undefined||!equal(req.headers.authorization?.replace(/^Bearer /,'')))return send(res,403,{status:'refused'});
    if(req.method==='GET'&&req.url==='/result')return send(res,200,resultValue());
    if(closing)return send(res,503,{status:'unavailable'});
    if(req.method==='POST'&&req.url==='/turn-complete'&&protocol===2){
      try{let raw='';for await(const chunk of req){raw+=chunk;if(Buffer.byteLength(raw)>1024)return send(res,413,{status:'refused'});}
        const body=JSON.parse(raw);if(!body||Object.keys(body).length!==1||body.run_id!==boundRunId)return send(res,409,{status:'refused'});
        turnClosed=true;return send(res,200,{status:'turn_closed',turn_closed:true});}catch{return send(res,400,{status:'refused'});}
    }
    if(req.method==='POST'&&req.url==='/preview-register'&&protocol===2){
      try{
        let raw='';for await(const chunk of req){raw+=chunk;if(Buffer.byteLength(raw)>4096)return send(res,413,{status:'refused'});}
        const body=JSON.parse(raw),binding=body?.binding,turnId=body?.turn_id;
        const keys=['taskId','resultId','deliveryId','resultHash','sessionId','conversationKind','conversationId','botId'];
        if(!taskPreview||Object.keys(body??{}).length!==2||!binding||typeof binding!=='object'||Array.isArray(binding)
            ||Object.keys(binding).sort().join(',')!==keys.slice().sort().join(',')
            ||keys.some(key=>typeof binding[key]!=='string'||!binding[key]||binding[key].length>500||binding[key].includes('\0'))
            ||! /^[a-f0-9]{64}$/.test(binding.resultHash)||typeof turnId!=='string'||!turnId||turnId.length>200||/[\u0000-\u001f]/.test(turnId))
          return send(res,400,{status:'refused'});
        const accepted=await actions.taskPreview.registerTransport(binding,turnId);
        return send(res,accepted===true?200:409,{status:accepted===true?'registered':'refused'});
      }catch{return send(res,503,{status:'unavailable'});}
    }
    if(req.method!=='POST'||req.url!=='/action')return send(res,404,{status:'refused'});
    let chunks=[],bytes=0;
    try {
      for await(const chunk of req){bytes+=chunk.length;if(bytes>MAX_BODY)return send(res,413,{status:'refused'});chunks.push(chunk);}
      const body=JSON.parse(Buffer.concat(chunks).toString('utf8')),args=body.arguments;
      if(!body||typeof body!=='object'||Array.isArray(body)||Object.keys(body).some(k=>!['tool','arguments','run_id','tool_call_id'].includes(k))
          ||!args||typeof args!=='object'||Array.isArray(args)||body.run_id!==undefined&&body.run_id!==null&&!UUID.test(body.run_id))return send(res,400,{status:'refused'});
      if(protocol===2&&(typeof body.tool_call_id!=='string'||!TOOL_CALL_ID.test(body.tool_call_id)))return send(res,400,{status:'refused'});
      if(calls>=8&&body.tool!=='qq_task_preview'&&body.tool!=='qq_action_status')return send(res,429,{status:'refused',reason:'action_limit'});
      if(body.tool==='qq_get_prompt'){
        if(Object.keys(args).length)return send(res,400,{status:'refused'});
        if(protocol===2){if(typeof body.run_id!=='string'||!UUID.test(body.run_id)||boundRunId&&body.run_id!==boundRunId)return send(res,400,{status:'refused'});boundRunId=body.run_id;}
        calls++;const result=await invoke(actions.observe);observed=result?.status==='ok';
        addStickerIds(result?.scene?.stickers);
        return send(res,200,result);
      }
      if(!observed)return send(res,409,{status:'refused',reason:'observation_required'});
      if(protocol===2)return await runV2Action({tool:body.tool,args,runId:body.run_id,toolCallId:body.tool_call_id,res});
      if(outcome){
        if(body.tool==='qq_reply'&&outcome.status==='accepted'&&args.message!==replyText)return send(res,409,{status:'refused',reason:'terminal_no_reopen'});
        return send(res,200,{...outcome,replayed:true});
      }
      if(body.tool==='qq_start_task'){
        if(!validStartTaskArgs(args)||typeof actions.startTask!=='function')return send(res,400,{status:'refused'});
        calls++;return send(res,200,await invoke(actions.startTask,{...args,runId:body.run_id}));
      }
      if(body.tool==='qq_reply'){
        if(Object.keys(args).some(key=>!['message','decision'].includes(key))||args.decision!==undefined&&!validBrainDecision(args.decision)
            ||typeof args.message!=='string'||!args.message.trim()||Array.from(args.message).length>1200||args.message.includes('\0'))return send(res,400,{status:'refused'});
        calls++;const result=await invoke(actions.reply,{message:args.message,...(args.decision?{decision:args.decision}:{}),runId:body.run_id});
        if(['accepted','unknown','silent','refused'].includes(result?.status))outcome=result;
        if(result?.status==='accepted'&&result.sent_now===true)replyText=args.message;
        return send(res,200,result);
      }
      if(body.tool==='qq_close_conversation'){
        if(Object.keys(args).some(key=>!['reason','decision'].includes(key))||args.decision!==undefined&&!validBrainDecision(args.decision)||!REASONS.has(args.reason))return send(res,400,{status:'refused'});
        calls++;const result=await invoke(actions.close,{reason:args.reason,...(args.decision?{decision:args.decision}:{}),runId:body.run_id});
        if(['accepted','unknown','silent','refused'].includes(result?.status))outcome=result;
        return send(res,200,result);
      }
      return send(res,400,{status:'refused'});
    }catch{return send(res,503,{status:'unavailable'});}
  });
  server.requestTimeout=15000;server.headersTimeout=10000;
  await new Promise((resolve,reject)=>{server.once('error',reject);server.listen(0,'127.0.0.1',resolve);});port=server.address().port;
  return {env:{COMPANION_ACTOR_CALLBACK:`http://127.0.0.1:${port}`,COMPANION_ACTOR_TOKEN:token,
      ...(protocol===2?{COMPANION_ACTOR_PROTOCOL:'2',COMPANION_STRUCTURED_STICKER:'1',COMPANION_QQ_ACTION_STATUS:'1'}:{}),
      ...(stickerLookup?{COMPANION_STICKER_LOOKUP:'1'}:{}),
      ...(stickerCollection?{COMPANION_STICKER_COLLECTION:'1'}:{}),
      ...(taskPreview?{COMPANION_TASK_PREVIEW:'1'}:{}),
      ...(attachmentLookup?{COMPANION_ATTACHMENT_LOOKUP:'1'}:{})},result:resultValue,
    close:async()=>{closing=true;const stopped=new Promise(resolve=>server.close(resolve));let timer;
      try{await Promise.race([Promise.allSettled([...inFlight]),new Promise(resolve=>{timer=setTimeout(resolve,10000);})]);}
      finally{clearTimeout(timer);server.closeAllConnections();await stopped;}}};
}

function validMemoryArgs(args){
  const allowed=new Set(['operation','kind','key','meaning','entry_id','source_ids','reason','query','expected_revision']);
  if(Object.keys(args).some(key=>!allowed.has(key)))return false;
  if(args.operation==='reflect_relationship'){
    return Object.keys(args).length===5&&['operation','entry_id','meaning','reason','expected_revision'].every(key=>key in args)
      &&typeof args.entry_id==='string'&&args.entry_id.length<=220&&/^chat:.{1,215}$/.test(args.entry_id)
      &&typeof args.meaning==='string'&&args.meaning.trim().length>0&&Array.from(args.meaning).length<=180
      &&typeof args.reason==='string'&&args.reason.trim().length>0&&Array.from(args.reason).length<=180
      &&![args.entry_id,args.meaning,args.reason].some(value=>/[\u0000-\u001f]/.test(value))
      &&Number.isSafeInteger(args.expected_revision)&&args.expected_revision>=0;
  }
  if(!['propose','confirm','correct','reject','recall'].includes(args.operation))return false;
  for(const [key,max] of [['key',50],['meaning',300],['entry_id',100],['reason',300],['query',300]])
    if(key in args&&(typeof args[key]!=='string'||args[key].length>max||args[key].includes('\0')))return false;
  if('kind' in args&&!['slang','fact'].includes(args.kind))return false;
  if('source_ids' in args&&(!Array.isArray(args.source_ids)||args.source_ids.length>3
      ||args.source_ids.some(value=>typeof value!=='string'||value.length>200||value.includes('\0'))))return false;
  const allowedByOperation={propose:['operation','kind','key','meaning','source_ids','reason'],
    confirm:['operation','entry_id','source_ids','reason'],correct:['operation','entry_id','source_ids','reason','meaning'],
    reject:['operation','entry_id','reason'],recall:['operation','query']};
  if(Object.keys(args).some(key=>!allowedByOperation[args.operation].includes(key)))return false;
  const required={propose:['kind','key','meaning','source_ids','reason'],confirm:['entry_id','source_ids','reason'],
    correct:['entry_id','source_ids','reason','meaning'],reject:['entry_id','reason'],recall:[]}[args.operation];
  return required.every(key=>key in args&& (key==='source_ids'||args[key].trim().length>0))
    &&(!('source_ids' in args)||args.source_ids.every(value=>value.trim().length>0));
}
