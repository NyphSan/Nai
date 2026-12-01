import {createHash} from 'node:crypto';

const UUID=/^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/;
export const isPersonalTask=task=>typeof task?.input?.sourceTaskRef==='string'
  &&task.input.sourceTaskRef.startsWith('mood-dice:')&&UUID.test(task.input.sourceTaskRef.slice(10));
export const personalTaskOwner=(internalOnly,internalOwner)=>task=>internalOwner==='personal_runtime'
  ?internalOnly?isPersonalTask(task):!isPersonalTask(task):!internalOnly;

export function questionFollowRequest({wakePlan,wakeSelf,eventId}){
  if(!UUID.test(String(eventId??'').replace(/^mood-dice:/,''))||!String(eventId).startsWith('mood-dice:'))
    throw Error('personal_event_invalid');
  if(!wakePlan||!['continue_question','explore'].includes(wakePlan.kind))throw Error('question_plan_invalid');
  const match=/^question:([a-f0-9]{32}):([1-9][0-9]*)$/.exec(wakePlan.questionSourceId??'');
  if(!match)throw Error('question_plan_invalid');
  const question=(wakeSelf?.questions?.items??[]).find(row=>row.question_id===match[1]
    &&row.revision===Number(match[2])&&['open','partial'].includes(row.state));
  if(!question)throw Error('question_revision_changed');
  return JSON.stringify({kind:'personal_question_follow_v1',wake_event_id:eventId,
    question_id:question.question_id,question_revision:question.revision});
}

export function parseQuestionFollowRequest(task){
  if(!isPersonalTask(task)||task.input?.capability!=='question_follow')throw Error('question_plan_invalid');
  let value;try{value=JSON.parse(task.input.request);}catch{throw Error('question_plan_invalid');}
  if(!value||Object.keys(value).sort().join(',')!=='kind,question_id,question_revision,wake_event_id'
      ||value.kind!=='personal_question_follow_v1'||value.wake_event_id!==task.input.sourceTaskRef
      ||!/^[a-f0-9]{32}$/.test(value.question_id??'')||!Number.isSafeInteger(value.question_revision)
      ||value.question_revision<1)throw Error('question_plan_invalid');
  return value;
}

const canonical=value=>Array.isArray(value)?`[${value.map(canonical).join(',')}]`
  :value&&typeof value==='object'?`{${Object.keys(value).sort().map(key=>`${JSON.stringify(key)}:${canonical(value[key])}`).join(',')}}`
  :JSON.stringify(value);
const short=(value,max=300)=>typeof value==='string'?Array.from(value).slice(0,max).join(''):null;

export function personalResultSummary(result){
  if(result?.kind==='outcome')return {status:result.outcome,reason:result.code,summary:short(result.summary)};
  if(result?.kind==='file')return {status:'artifact_ready',media_type:result.mediaType,sha256:result.sha256,
    summary:'本地文件已生成；是否发送另作决定。'};
  if(result?.kind!=='text')return {status:'unavailable'};
  let value;try{value=JSON.parse(result.text);}catch{return {status:'returned',summary:short(result.text,600)};}
  if(!value||typeof value!=='object'||Array.isArray(value))return {status:'unavailable'};
  const allowed=['status','action_kind','agenda_id','question_id','question_revision','source','source_sha256',
    'understanding','finding','remaining_unknown','reason','summary','result_verified','question_progress',
    'experience_id','exploration','source_fact_excerpt','feeling','follow_up_interest','interest_revision_considered','interest_revision_used'];
  return Object.fromEntries(allowed.filter(key=>value[key]!==undefined).flatMap(key=>{
    const v=value[key];return typeof v==='string'?[[key,short(v,key==='source'?1000:400)]]
      :typeof v==='boolean'||Number.isSafeInteger(v)?[[key,v]]:[];
  }));
}

function nextActivity(ledger,scope,task){
  try{
    const rows=ledger.prepare(`SELECT * FROM nai_brain_outcomes WHERE channel='private' AND session_id=?
      AND conversation_id=? AND json_valid(outcome_json) AND json_extract(outcome_json,'$.sourceTaskRef')=?
      ORDER BY recorded_at DESC LIMIT 3`).all(scope.sessionId,String(scope.conversationId??scope.privateId),`task.${task.taskId}`);
    for(const row of rows){
      const decision=JSON.parse(row.decision_json),outcome=JSON.parse(row.outcome_json);
      const brainScope={channel:'private',session_id:scope.sessionId,conversation_id:String(scope.conversationId??scope.privateId)};
      const digest=createHash('sha256').update(canonical([brainScope,canonical(decision),row.action,canonical(outcome)])).digest('hex');
      if(digest!==row.payload_sha256||!decision.self_activity)continue;
      const run=ledger.prepare(`SELECT created_at,updated_at FROM visible_agent_runs WHERE source='qq_private'
        AND route='owner' AND task_ref=? AND run_id=? AND status IN ('completed','silent')`).get(`task.${task.taskId}`,outcome.runId);
      const time=Date.parse(row.recorded_at);
      if(!run||!Number.isFinite(time)||time<Date.parse(run.created_at)||time>Date.parse(run.updated_at))continue;
      return {kind:decision.self_activity.kind,focus:short(decision.self_activity.focus,160),
        reason:short(decision.self_activity.reason,160),recorded_at:row.recorded_at,source_hash:row.payload_sha256};
    }
  }catch{}
  return null;
}

/** Only verified task results in this owner scope become next-wake evidence. */
export function personalTaskSnapshot(store,ledger,scope,{limit=3}={}){
  if(!store?.db||!scope||scope.kind!=='private')return [];
  try{
    const rows=store.db.prepare(`SELECT task_id FROM deferred_tasks WHERE session_id=? AND conversation_kind='private'
      AND conversation_id=? AND bot_id=? AND json_valid(input_json)
      AND json_extract(input_json,'$.sourceTaskRef') LIKE 'mood-dice:%'
      ORDER BY created_at DESC,task_id DESC LIMIT ?`).all(scope.sessionId,String(scope.conversationId??scope.privateId),String(scope.botId),limit);
    return rows.flatMap(row=>{
      const task=store.status(row.task_id,{scope});if(!isPersonalTask(task))return [];
      let result=null;try{if(task.resultId)result=personalResultSummary(store.readResult(task.taskId,{scope}));}catch{result={status:'result_unverified'};}
      return [{task_id:task.taskId,event_id:task.input.sourceTaskRef,status:task.status,
        consumption_state:task.consumptionState,result_hash:task.resultHash??null,result,
        next_activity:nextActivity(ledger,scope,task)}];
    });
  }catch{return [];}
}
