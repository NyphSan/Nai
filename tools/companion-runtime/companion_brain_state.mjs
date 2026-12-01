import {createHash} from 'node:crypto';

const CHOICES=new Set(['reply','silent','task','continue_learning','stop_learning']);
const WILLINGNESS=new Set(['willing','reluctant','unwilling','undecided']);
const OUTCOME_ALIASES={receiptId:'receipt_id',taskId:'task_id',resultRef:'result_ref',messageId:'message_id',
  attemptId:'attempt_id',sentNow:'sent_now',sendState:'send_state'};
const OUTCOME_FIELDS=['status','effect','receipt_id','task_id','result_ref','message_id','attempt_id','sent_now','send_state','runId','sourceTaskRef'];
const isObject=value=>value!==null&&typeof value==='object'&&!Array.isArray(value);
const text=(value,max)=>typeof value==='string'&&value.trim()&&[...value.trim()].length<=max&&!/[\u0000-\u001f\u007f]/u.test(value)?value.trim():null;
function canonical(value){
  if(Array.isArray(value))return `[${value.map(canonical).join(',')}]`;
  if(isObject(value))return `{${Object.keys(value).sort().map(key=>`${JSON.stringify(key)}:${canonical(value[key])}`).join(',')}}`;
  return JSON.stringify(value);
}
function normalizeScope(scope){
  if(!isObject(scope))throw new TypeError('brain_outcome_scope_invalid');
  const channel=text(scope.channel,32),sessionId=text(scope.session_id??scope.sessionId,160),conversationId=text(scope.conversation_id??scope.conversationId,160);
  if(!channel||!sessionId||!conversationId)throw new TypeError('brain_outcome_scope_incomplete');
  return {channel,session_id:sessionId,conversation_id:conversationId};
}
function normalizeDecision(decision){
  if(!isObject(decision)||Object.keys(decision).some(key=>!['attention','stance','willingness','choice','basis_source_ids','self_activity'].includes(key)))
    throw new TypeError('brain_outcome_decision_invalid');
  const attention=text(decision.attention,160),stance=text(decision.stance,160),willingness=decision.willingness,choice=decision.choice;
  const refs=decision.basis_source_ids;
  if(!attention||!stance||!WILLINGNESS.has(willingness)||!CHOICES.has(choice)||!Array.isArray(refs)||refs.length>8
      ||refs.some(ref=>!text(ref,160))||new Set(refs).size!==refs.length)throw new TypeError('brain_outcome_decision_invalid');
  const output={attention,stance,willingness,choice,basis_source_ids:refs.map(ref=>text(ref,160))};
  if(decision.self_activity!==undefined){
    const activity=decision.self_activity,kinds=new Set(['continue_question','curiosity','explore','draw','rest','wait']);
    if(!isObject(activity)||Object.keys(activity).sort().join(',')!=='focus,kind,reason'||!kinds.has(activity.kind)
        ||!text(activity.focus,160)||!text(activity.reason,160))throw new TypeError('brain_outcome_decision_invalid');
    output.self_activity={kind:activity.kind,focus:text(activity.focus,160),reason:text(activity.reason,160)};
  }
  return output;
}
function normalizeOutcome(outcome){
  if(!isObject(outcome)||Object.keys(outcome).some(key=>!OUTCOME_FIELDS.includes(key)&&!(key in OUTCOME_ALIASES)))throw new TypeError('brain_outcome_result_invalid');
  const result={};
  for(const [inputKey,inputValue] of Object.entries(outcome)){
    const key=OUTCOME_ALIASES[inputKey]??inputKey;
    if(result[key]!==undefined)throw new TypeError('brain_outcome_result_invalid');
    if(inputValue===undefined)continue;
    if(key==='sent_now'){
      if(typeof inputValue!=='boolean')throw new TypeError('brain_outcome_result_invalid');
      result[key]=inputValue;
    }else{
      const value=text(inputValue,key==='effect'?240:key==='sourceTaskRef'?200:160);
      if(!value)throw new TypeError('brain_outcome_result_invalid');
      result[key]=value;
    }
  }
  if(!result.status)throw new TypeError('brain_outcome_result_invalid');
  return result;
}
function normalizeTime(value){
  const date=value===undefined?new Date():new Date(value);
  if(Number.isNaN(date.getTime()))throw new TypeError('brain_outcome_time_invalid');
  return date.toISOString();
}
export function ensureBrainOutcomeSchema(db){
  if(!db||typeof db.exec!=='function'||typeof db.prepare!=='function')throw new TypeError('brain_outcome_db_invalid');
  db.exec(`CREATE TABLE IF NOT EXISTS nai_brain_outcomes(
    channel TEXT NOT NULL,session_id TEXT NOT NULL,conversation_id TEXT NOT NULL,
    action_id TEXT NOT NULL,decision_json TEXT NOT NULL,action TEXT NOT NULL,
    outcome_json TEXT NOT NULL,recorded_at TEXT NOT NULL,payload_sha256 TEXT NOT NULL,
    PRIMARY KEY(channel,session_id,conversation_id,action_id))`);
}
export function recordBrainOutcome(db,{scope,decision,action,actionId,action_id,outcome,recordedAt,recorded_at}={}){
  if(!db||typeof db.exec!=='function'||typeof db.prepare!=='function')throw new TypeError('brain_outcome_db_invalid');
  const boundedScope=normalizeScope(scope),boundedDecision=normalizeDecision(decision),boundedOutcome=normalizeOutcome(outcome);
  const actionValue=text(action,64),id=text(actionId??action_id,160),time=normalizeTime(recordedAt??recorded_at);
  if(!actionValue||!id)throw new TypeError('brain_outcome_action_invalid');
  ensureBrainOutcomeSchema(db);
  const decisionJson=canonical(boundedDecision),outcomeJson=canonical(boundedOutcome);
  const payloadHash=createHash('sha256').update(canonical([boundedScope,decisionJson,actionValue,outcomeJson]),'utf8').digest('hex');
  const insert=db.prepare(`INSERT INTO nai_brain_outcomes(channel,session_id,conversation_id,action_id,decision_json,action,outcome_json,recorded_at,payload_sha256)
    VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(channel,session_id,conversation_id,action_id) DO NOTHING`)
    .run(boundedScope.channel,boundedScope.session_id,boundedScope.conversation_id,id,decisionJson,actionValue,outcomeJson,time,payloadHash);
  const row=db.prepare(`SELECT payload_sha256,recorded_at FROM nai_brain_outcomes
    WHERE channel=? AND session_id=? AND conversation_id=? AND action_id=?`)
    .get(boundedScope.channel,boundedScope.session_id,boundedScope.conversation_id,id);
  if(!row||row.payload_sha256!==payloadHash)throw new Error('brain_outcome_conflict');
  return {status:Number(insert.changes)===1?'recorded':'idempotent',action_id:id,recorded_at:row.recorded_at};
}
