import { execFile } from 'node:child_process';
import { createHash } from 'node:crypto';
import { fileURLToPath } from 'node:url';
import { readEpisodeSource } from './companion_episode_context.mjs';

const script = fileURLToPath(new URL('./companion_learning.py', import.meta.url));
const MAX_BATCH = 8;
const SEMANTIC_NOT_RETAINED_REASONS = new Set(['no_durable_value','unreadable_material','unclear_attribution']);

// Preserve an attributable observation without inferring a feeling or a trait.
export function selectExperienceCandidate(event) {
  const text = event.facts.trim();
  if (!text) return null;
  if (event.event_kind === 'chat' && /(?:假如|假设|如果|我没说过|转述|说\s*[：:]|其实.{0,12}没|不是.{0,12}是|以后别叫)/u.test(text)) return null;
  if (event.event_kind === 'chat' && !/(?:我(?:一直|第一次|终于|最喜欢|很喜欢|很讨厌|以后想)|我们.{0,18}(?:一起|第一次|说好|约好)|我更喜欢|我希望以后|我决定)/u.test(text)) return null;
  if (event.event_kind !== 'chat' && !['exploration','tool_result'].includes(event.event_kind)) return null;
  const excerpt = Array.from(text).slice(0, 300).join('');
  return { summary:event.event_kind === 'chat' ? `对方说：「${excerpt}」` : excerpt };
}

export function createExperienceRecorder({root,scope,db,pythonExecutable,dispatch,semanticSelect=null,revisionSelect=null,
  backfillIndex=false,onFailure=()=>{}}) {
  const run = dispatch ?? ((operation,payload) => new Promise(resolve => {
    const child=execFile(pythonExecutable || 'python',['-X','utf8',script],{
      encoding:'utf8',windowsHide:true,timeout:10_000,maxBuffer:64*1024,
    },(error,stdout)=>{
      if (error) return resolve({status:'refused',code:'storage_unavailable'});
      try { resolve(JSON.parse(stdout)); }
      catch { resolve({status:'refused',code:'storage_unavailable'}); }
    });
    child.stdin.on('error',()=>{});
    child.stdin.end(JSON.stringify({root,scope,operation,payload}));
  }));
  const scopeKey=JSON.stringify(scope);
  function ensureOutbox() {
    db.exec(`CREATE TABLE IF NOT EXISTS experience_outbox (
      scope_key TEXT NOT NULL, event_id TEXT NOT NULL, payload TEXT NOT NULL,
      PRIMARY KEY(scope_key,event_id)
    )`);
  }
  let running=null, checkPending=true, checkIndex=backfillIndex, lastFailure=null;
  return {
    stage(event) {
      if(!event)return;
      if(!db)throw Error('experience_outbox_unavailable');
      ensureOutbox();
      db.prepare('INSERT OR IGNORE INTO experience_outbox VALUES (?,?,?)').run(scopeKey,event.event_id,JSON.stringify(event));
    },
    drain() {
      if (running) return running;
      running=(async()=>{
        if(checkIndex){
          const indexed=await run('experience_index_backfill',{});
          if(indexed.status!=='ok')return indexed;
          checkIndex=indexed.processed===16;
        }
        if(db)ensureOutbox();
        const staged=db?db.prepare('SELECT event_id,payload FROM experience_outbox WHERE scope_key=? ORDER BY rowid LIMIT ?').all(scopeKey,MAX_BATCH):[];
        for(const row of staged){
          const queued=await run('experience_enqueue',JSON.parse(row.payload));
          if(!['queued','settled'].includes(queued.status))return queued;
          checkPending=true;
          db.prepare('DELETE FROM experience_outbox WHERE scope_key=? AND event_id=? AND payload=?').run(scopeKey,row.event_id,row.payload);
        }
        if(db&&!checkPending)return {status:'ok',settled:0};
        const pending=await run('experience_pending',semanticSelect?{include_review:true}:{});
        if(pending.status!=='ok')return pending;
        let settled=0,deferred=0;
        const budget=semanticSelect?1:MAX_BATCH;
        for(const event of (pending.events??[]).slice(0,budget)){
          const identity={event_id:event.event_id,source_hash:event.source_hash};
          try{
            if(['chat','desktop'].includes(event.event_kind)&&/(?:别叫|以前住).{1,40}/u.test(event.facts)){
              const correction=await run('experience_observed_correction',identity);
              if(['corrected','settled'].includes(correction.status)){settled++;continue;}
              if(correction.status!=='not_correction')return {...correction,settled};
            }
            if(revisionSelect&&['chat','desktop'].includes(event.event_kind)
                &&/(?:更正|记错|说错|改成|更改|不再|别再|已经改|以前.{1,25}现在)/u.test(event.facts)){
              const target=await run('experience_revision_targets',identity);
              if(target.status!=='ok')return {...target,settled};
              if(target.candidates?.length){
                const proposal=await revisionSelect(event,target.candidates);
                if(proposal.status==='ambiguous'){
                  const delayed=await run('experience_defer',{...identity,defer_mode:'revision_ambiguous'});
                  if(delayed.status!=='deferred')return {...delayed,settled};
                  deferred++;continue;
                }
                if(proposal.status!=='no_proposal'){
                  const corrected=await run('experience_correct',proposal);
                  if(corrected.status!=='corrected')return {...corrected,settled};
                  settled++;continue;
                }
              }
            }
            const candidate=await (semanticSelect??selectExperienceCandidate)(event);
            if(candidate===null&&!semanticSelect){
              const result=await run('experience_defer',identity);
              if(['corrected','settled'].includes(result.status))settled++;
              else if(result.status==='deferred')deferred++;
              else return {...result,settled};
            }else{
              let settlement;
              if(semanticSelect&&candidate&&typeof candidate==='object'&&!Array.isArray(candidate)
                  &&Object.keys(candidate).length===1&&Object.hasOwn(candidate,'not_retained_reason')){
                if(!SEMANTIC_NOT_RETAINED_REASONS.has(candidate.not_retained_reason))throw new Error('semantic_settlement_reason_invalid');
                settlement={candidate:null,settlement_reason:candidate.not_retained_reason,organizer_version:'semantic-v1'};
              }else settlement={candidate,organizer_version:semanticSelect?'semantic-v1':'rules-v1'};
              const result=await run('experience_settle',{...identity,...settlement});
              if(result.status!=='settled')return {...result,settled};
              settled++;
            }
          }catch(error){
            const code=/^(?:semantic|experience_revision)_[a-z_]{1,40}$/.test(error?.message??'')?error.message:'organizer_failed';
            if(semanticSelect)await run('experience_retry',{...identity,reason:code});
            return {status:'refused',code,settled};
          }
        }
        checkPending=settled+deferred===budget||pending.retry_pending===true;
        lastFailure=null;
        return {status:'ok',settled,...(deferred?{deferred}:{})};
      })().catch(error=>({status:'refused',
        code:/^semantic_[a-z_]{1,40}$/.test(error?.message??'')?error.message:'organizer_failed'}))
        .then(result=>{
          if(result.status==='refused'){
            const code=/^[a-z_]{1,48}$/.test(result.code??'')?result.code:'organizer_failed';
            if(code!==lastFailure)onFailure(code);
            lastFailure=code;
          }
          return result;
        }).finally(()=>{running=null;});
      return running;
    },
  };
}

export function observedChatExperience(job, key, outcome, sourceLookup, interactionScope = null) {
  const sourceId=/^qq-message-id:(-?\d+);occurred_at:/.exec(job?.source_ref??'')?.[1];
  const eventId=job?.inbound_envelope?.messageId??job?.message_id??(sourceId===undefined?null:Number(sourceId));
  if(job?.agent_task_ref!==key || job.actor_protocol!==2 || job.turn_closed!==true
      || !Number.isSafeInteger(eventId)
      || !/^[a-f0-9]{64}$/.test(job.input_sha256??'')
      || !['accepted','silent','unknown','refused'].includes(outcome))return null;
  const source=sourceLookup?readEpisodeSource({...sourceLookup,sourceId:key,digest:job.input_sha256}):null;
  const facts=sourceLookup?source?.content:job.inbound_envelope?.ownText;
  const actorId=sourceLookup?source?.sender_id:job.sender_id;
  const occurredAt=source?.source_at??job.occurred_at??job.created_at;
  if(typeof facts!=='string'||!facts.trim()||typeof occurredAt!=='string'||!Number.isFinite(Date.parse(occurredAt))||actorId==null)return null;
  const event={event_id:`chat:${eventId}`,source_hash:job.input_sha256,occurred_at:occurredAt,
    actor_id:String(actorId),event_kind:'chat',facts:Array.from(facts).slice(0,1200).join(''),outcome};
  const interaction=source?observedInteraction(job,key,outcome,interactionScope,String(actorId)):null;
  if(interaction)event.interaction=interaction;
  return event;
}

function observedInteraction(job,key,outcome,interactionScope,actorId){
  const envelope=job?.inbound_envelope;
  const scope=envelope?.scope;
  const fields=['sessionId','kind','conversationId','botId'];
  const hasPersona=Object.hasOwn(interactionScope??{},'personaId');
  if(!interactionScope||typeof interactionScope!=='object'||Array.isArray(interactionScope)
      ||Object.keys(interactionScope).length!==fields.length+(hasPersona?1:0)
      ||hasPersona&&interactionScope.personaId!=='wakaba_mutsumi'
      ||fields.some(field=>typeof interactionScope[field]!=='string'||!interactionScope[field].trim())
      ||!scope||Object.keys(scope).length!==fields.length||fields.some(field=>scope[field]!==interactionScope[field])
      ||job.actor_protocol!==2||job.turn_closed!==true||job.agent_task_ref!==key
      ||job.status!=='accepted'||outcome!=='accepted'||envelope.source_kind!=='message'
      ||String(envelope.senderId??'')!==actorId||String(job.sender_id??'')!==actorId||actorId==='nai'||actorId===scope.botId)return null;
  const replies=(Array.isArray(job.actor_actions)?job.actor_actions:[]).filter(row=>row?.kind==='reply');
  if(replies.length!==1||replies[0].status!=='accepted'||typeof replies[0].receipt_id!=='string'
      ||!replies[0].receipt_id.trim()||replies[0].receipt_id.length>160||/[\u0000-\u001f]/.test(replies[0].receipt_id))return null;
  if(scope.kind==='private'){
    if(actorId!==scope.conversationId)return null;
  }else if(scope.kind==='group'){
    const mentioned=Array.isArray(envelope.segments)&&envelope.segments.some(segment=>
      segment?.type==='at'&&String(segment.data?.qq??'')===scope.botId);
    if(!mentioned)return null;
  }else return null;
  return {kind:'message',participant_ids:['nai',actorId],receipt_id:replies[0].receipt_id,
    visibility:scope.kind==='private'?'private':'scope_only'};
}

export function observedTaskExperience(task, receipt) {
  if(receipt?.turn_closed!==true || receipt.role_consumed!==true || !task?.result
      || !/^[a-f0-9-]{36}$/.test(task.taskId??'') || !Number.isFinite(Date.parse(task.updatedAt)))return null;
  const capability=task.input?.capability;
  if(!/^[a-z][a-z0-9_]{0,39}$/.test(capability??''))return null;
  const result=task.result;
  if(['web_explore','bili_explore','web_explore_fresh','bili_explore_fresh'].includes(capability)){
    if(result.kind!=='text')return null;
    let exploration;
    try { exploration=JSON.parse(result.text); } catch { return null; }
    if(exploration?.status!=='recorded'||!/^nai-explore-[a-f0-9]{32}$/.test(exploration.experience_id??''))return null;
    const id=exploration.experience_id;
    return {event_id:id,source_hash:createHash('sha256').update(JSON.stringify([task.taskId,task.resultHash,id])).digest('hex'),
      occurred_at:task.updatedAt,actor_id:'nai',event_kind:'exploration',
      facts:`奈完成了${capability.startsWith('web_explore')?'网页阅读':'B站探索'}并留下原经历记录 ${id}。`,outcome:'recorded'};
  }
  const outcome=result.kind==='outcome'?result.outcome:result.kind==='file'?'artifact_ready':result.kind==='text'?'text_returned':null;
  if(typeof outcome!=='string'||!outcome)return null;
  const reason=result.kind==='outcome'&&typeof result.summary==='string'?result.summary:'';
  const mode=capability==='drawing'&&outcome==='artifact_ready'
    &&['recovered_original','native_attachment'].includes(receipt.preview_verification_mode)
    ?receipt.preview_verification_mode:null;
  const resultHash=task.resultHash;
  if(typeof resultHash!=='string'||!resultHash)return null;
  const action=mode?`preview:${mode}`:'result_observation';
  const identityHash=createHash('sha256')
    .update(JSON.stringify([task.taskId,resultHash,action,outcome])).digest('hex');
  const method=mode==='recovered_original'
    ?'本轮恢复同一任务原图并重新校验，奈给出了图中细节。'
    :mode==='native_attachment'
      ?'奈使用本轮原生附图，按实际图中细节复验了同一任务原图。':'';
  const steps=mode&&Array.isArray(receipt.preview_steps)?receipt.preview_steps.slice(0,8):[];
  const facts=`能力 ${capability} 的结果已交回奈。结果状态 ${outcome}。${reason}${method}`;
  return {event_id:`task:${task.taskId}:${identityHash}`,source_hash:identityHash,occurred_at:task.updatedAt,
    actor_id:'nai',event_kind:'tool_result',facts,outcome,...(mode?{tool_method:{capability,mode,
      ...(steps.length?{steps}:{})}}:{})};
}

export async function recallTaskMethod(learning, task) {
  if(task?.input?.capability!=='drawing')return [];
  try{
    const context=await learning.context('',{toolCapability:task.input.capability});
    return Array.isArray(context.tool_methods)?context.tool_methods.slice(0,2):[];
  }catch{return [];}
}
