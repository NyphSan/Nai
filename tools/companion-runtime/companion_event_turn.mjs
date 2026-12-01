import {createHash} from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import {DatabaseSync} from 'node:sqlite';
import {createEventFifo} from './companion_event_fifo.mjs';

const PROFILE=path.resolve(import.meta.dirname,'../../outputs/2026-10-27-gpt-companion-roadmap/runtime-data');
const inProfile=root=>root===PROFILE||['group-routes','private-routes'].some(dir=>path.dirname(root)===path.join(PROFILE,dir));
export function openEventTurns({root,fixtureRoot,scope,readJob,readTask,current,drainResults,heldMessage,internal,onInternalSettled,ownsTask}){
  if(!inProfile(root)&&!fixtureRoot)return null;
  // Read the common switch at a turn boundary so an unarmed worker can join
  // after every original receiver has loaded this revision.
  if(inProfile(root)&&!fixtureRoot){
    try{if(JSON.parse(fs.readFileSync(path.join(PROFILE,'event-fifo.json'),'utf8')).enabled!==true)return null;}
    catch{return null;}
  }
  const profile=inProfile(root)?PROFILE:path.resolve(fixtureRoot);
  if(fixtureRoot&&(!fs.existsSync(path.join(profile,'.companion-runtime-test-profile'))
      ||inProfile(profile)||!(root===profile||path.dirname(path.dirname(root))===profile)))
    throw Error('event_fifo_fixture_scope_invalid');
  const state=path.join(profile,'qq-worker-state');
  const filename=path.join(state,'companion-events.sqlite');
  const db=dispatchOperation('open',()=>{
    fs.mkdirSync(state,{recursive:true});
    if(fs.realpathSync(state)!==state||fs.existsSync(filename)&&fs.realpathSync(filename)!==filename)
      throw Error('event_fifo_path_invalid');
    return new DatabaseSync(filename);
  });
  try{
    dispatchOperation('open',()=>db.exec('PRAGMA busy_timeout=5000'));
    const turns=createEventTurns({db,scope,readJob,readTask,current,drainResults,heldMessage,internal:internal?.(db,profile),onInternalSettled,ownsTask});
    return {...turns,close:()=>{try{turns.releaseQueued();}finally{db.close();}}};
  }catch(error){db.close();throw error;}
}

const safeRef=value=>typeof value==='string'&&/^[A-Za-z0-9_.:-]{1,200}$/.test(value)?value:null;
const actionReceipt=job=>[...(job?.actor_actions??[])].reverse().find(row=>row.kind==='reply'&&row.status==='accepted')?.receipt_id;

export class EventDispatchError extends Error {
  constructor(operation, cause) {
    super('event_dispatch_failed', {cause});
    this.operation = operation;
  }
}

function dispatchOperation(operation, execute) {
  try { return execute(); }
  catch (error) { throw new EventDispatchError(operation, error); }
}

export function messageEventOutcome(job){
  const status=job?.status;
  if(status==='accepted')return {executionState:'completed',sendState:'accepted',
    receiptId:safeRef(actionReceipt(job)??job.receipt_id),runId:safeRef(job.agent_run_id)};
  if(status==='silent'||status==='refused'||status==='cancelled')return {
    state:status==='cancelled'?'cancelled':'settled',executionState:status,sendState:'not_started',runId:safeRef(job.agent_run_id)};
  if(status==='unknown'||status==='attempting'||job?.actor_actions?.some(row=>['accepted','unknown','attempting'].includes(row.status)&&row.kind==='reply'))
    return {state:'interrupted',executionState:'interrupted',sendState:'unknown',runId:safeRef(job?.agent_run_id)};
  return {state:'interrupted',executionState:'interrupted',sendState:'not_started',runId:safeRef(job?.agent_run_id)};
}

export function resultEventIdentity(task){
  const token=createHash('sha256').update(JSON.stringify([task.taskId,task.resultId,task.resultHash,
    task.explicitDeliveryRetryCount??0,task.deliveryRetryCount??0])).digest('hex');
  return {eventId:`result:${token}`,kind:task.input?.capability==='heartbeat'?'heartbeat':'task_result',
    sourceRef:safeRef(task.input?.sourceTaskRef)??safeRef(task.requestId),
    taskId:task.taskId,resultId:task.resultId};
}

export function resultEventOutcome(task, final, receipt){
  const sendState={SUCCEEDED:'accepted',REJECTED:'rejected',UNKNOWN:'unknown',SILENT:'not_started',NOT_ATTEMPTED:'not_started'};
  const executionState=final?.executionStatus??(task.result?.outcome??'ready');
  return {executionState,sendState:sendState[final?.receiptState]??'not_started',
    receiptId:safeRef(final?.task?.receiptId),runId:safeRef(receipt?.agent_run_id)};
}

export function createEventTurns({db,scope,readJob,readTask=()=>null,current=()=>true,drainResults=async()=>{},heldMessage=()=>false,internal=null,onInternalSettled,ownsTask=()=>true}){
  if(typeof ownsTask!=='function')throw new TypeError('ownsTask must be a function');
  const taskOwned=task=>{try{return ownsTask(task)===true;}catch{return false;}};
  const store=dispatchOperation('open',()=>createEventFifo({db,scope,globalOrder:true}));
  const fifo=Object.fromEntries(Object.entries(store).filter(([,value])=>typeof value==='function')
    .map(([operation,execute])=>[operation,(...args)=>dispatchOperation(operation,()=>execute(...args))]));
  const canResumeMessage=job=>job&&['pending','generating','reply_ready'].includes(job.status)&&!job.attempt_exhausted
    &&!job.actor_actions?.some(action=>action.kind==='reply'&&['accepted','unknown','attempting'].includes(action.status));
  const canResumeResult=(row,task)=>taskOwned(task)&&task?.resultId===row.result_id&&task.consumptionState!=='consumed'
    &&(task.status===undefined||task.status==='ready'||task.result?.kind==='outcome'&&['pending','delivering'].includes(task.consumptionState))
    &&(resultEventIdentity(task).eventId===row.event_id||`${resultEventIdentity(task).eventId}:reconcile`===row.event_id);
  // Role turns run on the worker's one existing execution chain. After a
  // restart only the original inbound and deferred ledgers authorize work.
  function recover(){
    fifo.reconcileStarted({resolve:row=>{
      if(internal?.accepts(row.kind)){
        const settlement=internal.interrupted(row);
        if(row.kind==='diary_daily'&&['requeue_same_event','defer_when_disabled'].includes(settlement?.diary_recovery))
          return {action:'requeue',reason:'diary_idempotent_resume'};
        return {action:'settle',settlement};
      }
      if(row.kind==='qq_message'){
        const job=readJob(row.source_ref);
        if(heldMessage(row.source_ref)&&canResumeMessage(job))return {action:'requeue',reason:'owner_recovery_pending'};
        if(canResumeMessage(job))
          return {action:'requeue',reason:'original_input_pending'};
        return {action:'settle',settlement:messageEventOutcome(job)};
      }
      const task=readTask(row.task_id);
      if(!taskOwned(task))return {action:'keep'};
      if(canResumeResult(row,task))
        return {action:'requeue',reason:'original_result_ledger_required'};
      const settlement=task?.resultId===row.result_id
        ?resultEventOutcome(task,{executionStatus:task.status,receiptState:task.receiptState,task},null)
        :{state:'interrupted',executionState:'requires_reconciliation',sendState:'unknown'};
      return {action:'settle',settlement};
    }});
    reconcileQueued();
  }
  function reconcileQueued(){
    for(const row of fifo.pending()){
      if(row.state!=='queued')continue;
      if(internal?.accepts(row.kind)){fifo.restoreQueued(row.event_id);continue;}
      if(row.kind==='qq_message'){
        if(heldMessage(row.source_ref)){fifo.holdQueued(row.event_id);continue;}
        const job=readJob(row.source_ref);
        if(canResumeMessage(job)){fifo.restoreQueued(row.event_id);continue;}
        fifo.settle(row.event_id,{...messageEventOutcome(job),allowQueued:true});
      }else{
        const task=readTask(row.task_id);
        if(!taskOwned(task))continue;
        if(canResumeResult(row,task)){fifo.restoreQueued(row.event_id);continue;}
        const outcome=task?.resultId===row.result_id
          ?resultEventOutcome(task,{executionStatus:task.status,receiptState:task.receiptState,task},null)
          :{state:'interrupted',executionState:'requires_reconciliation',sendState:'unknown'};
        fifo.settle(row.event_id,{...outcome,allowQueued:true});
      }
    }
  }
  async function begin(event){
    const enrolled=fifo.enqueue(event);
    if(!['queued','started'].includes(enrolled.state))return false;
    while(current()){
      const claim=fifo.claimNext({expectedEventId:event.eventId});
      if(!claim.blocked&&claim.event)return claim.event;
      if(claim.reason==='head_changed'&&claim.event?.state==='queued'){
        reconcileQueued();
        if(internal?.accepts(claim.event.kind))await drainInternal();
        else if(event.kind==='qq_message'&&claim.event.kind!=='qq_message')await drainResults();
      }
      if(claim.reason==='foreign_scope'&&claim.head){
        const pid=claim.head.claim_owner_pid??claim.head.enqueue_owner_pid;
        if(Number.isSafeInteger(pid)&&pid>0)
          fifo.abandonDeadHead?.({seq:claim.head.seq,expectedPid:pid,isDead:owner=>{
            try{process.kill(owner,0);return false;}catch(error){return error?.code==='ESRCH';}
          }});
      }
      if(!['queued','started'].includes(fifo.trace(event.eventId)?.state))return false;
      await new Promise(resolve=>setTimeout(resolve,25));
    }
    return false;
  }
  async function drainInternal(){
    if(!internal||!current())return;
    registerInternal();
    const head=fifo.pending().find(row=>row.reconciliation_reason!=='owner_recovery_pending');
    if(head?.state!=='queued'||!internal.accepts(head.kind))return;
    if(head.kind==='diary_daily'&&internal.interrupted(head)?.diary_recovery==='defer_when_disabled'){
      fifo.holdQueued(head.event_id);return;
    }
    const claimed=fifo.claimNext({expectedEventId:head.event_id});
    if(claimed.blocked||!claimed.event)return;
    let outcome;
    try{outcome=await internal.execute(claimed.event);}
    catch{outcome={state:'interrupted',executionState:'internal_event_failed',sendState:'not_started'};}
    const settled=fifo.settle(head.event_id,{...outcome,expectedClaimToken:claimed.event.claim_token});
    if(settled.changed)onInternalSettled?.(settled.event);
  }
  function pendingInternal(){
    const row=fifo.pending().find(item=>item.reconciliation_reason!=='owner_recovery_pending');
    return row&&internal?.accepts(row.kind)?row:null;
  }
  function registerInternal(){
    if(!internal||!current())return;
    for(const event of internal.pending()){
      const enrolled=fifo.enqueue(event);
      if(event.kind==='diary_daily'&&enrolled.event?.state==='queued'
          &&enrolled.event.reconciliation_reason==='owner_recovery_pending')fifo.restoreQueued(event.eventId);
      internal.published(event);
    }
  }
  function finish(event,result){fifo.settle(event.eventId,{...result,expectedClaimToken:event.claimToken});}
  async function message(key,process){
    const event={eventId:`qq:${key}`,kind:'qq_message',sourceRef:key};
    const previous=fifo.trace(event.eventId);
    const job=readJob(key);
    // The existing bounded original-input retry remains the authority. A
    // second safe attempt takes a new FIFO position without minting input.
    if(previous?.state==='interrupted'&&previous.send_state==='not_started'
        &&job&&['pending','generating','reply_ready'].includes(job.status)&&!job.attempt_exhausted
        &&(job.generation_attempts??0)<=1)
      event.eventId+= ':retry1';
    const claimed=await begin(event);
    if(!claimed)return;
    try{return await process(event);}
    finally{finish({...event,claimToken:claimed.claim_token},messageEventOutcome(readJob(key)));}
  }
  function admitMessage(key){
    const eventId=`qq:${key}`;
    const row=fifo.enqueue({eventId,kind:'qq_message',sourceRef:key});
    if(row.event?.reconciliation_reason==='owner_recovery_pending'&&canResumeMessage(readJob(key)))fifo.restoreQueued(eventId);
    return row;
  }
  function admitResult(task){
    if(!taskOwned(task))return null;
    const event=resultEventIdentity(task);
    if(fifo.trace(event.eventId)?.state==='interrupted'&&task.receiptState==null)event.eventId+=':reconcile';
    const row=fifo.enqueue(event).event;
    if(row.reconciliation_reason==='owner_recovery_pending'&&canResumeResult(row,readTask(row.task_id)))
      fifo.restoreQueued(row.event_id);
    return row;
  }
  function resultHooks(){
    return {
      priority(task){
        if(!taskOwned(task))return Number.MAX_SAFE_INTEGER;
        const base=resultEventIdentity(task).eventId;
        const row=fifo.trace(base);
        if(row?.state==='queued')return row.seq;
        const recovery=fifo.trace(`${base}:reconcile`);
        return recovery?.state==='queued'?recovery.seq:Number.MAX_SAFE_INTEGER;
      },
      async beforeDelivery(task){
        if(!taskOwned(task))return null;
        const row=admitResult(task);
        if(!row)return null;
        const event={...resultEventIdentity(task),eventId:row.event_id};
        const pending=()=>fifo.pending().find(row=>row.reconciliation_reason!=='owner_recovery_pending');
        if(internal?.accepts(pending()?.kind))await drainInternal();
        if(pending()?.event_id!==event.eventId)return null;
        const claimed=await begin(event);
        return claimed?{...event,claimToken:claimed.claim_token}:null;
      },
      afterDelivery(event,task,final,receipt){
        if(!taskOwned(task))return;
        if(final){finish(event,resultEventOutcome(task,final,receipt));return;}
        const currentTask=readTask(task.taskId);
        finish(event,{state:'interrupted',executionState:'requires_reconciliation',
          sendState:currentTask?.deliverySendStarted?'unknown':'not_started'});
      },
    };
  }
  return {recover,reconcileQueued,admitMessage,admitResult,message,resultHooks,registerInternal,drainInternal,pendingInternal,releaseQueued:fifo.releaseQueued};
}
