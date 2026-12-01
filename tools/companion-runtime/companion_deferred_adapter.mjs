import { DeferredTaskError, deferredInputHash } from './companion_deferred_tasks.mjs';
import { ImageGeneratorError } from './companion_capability_errors.mjs';
import { createCapabilityRegistry } from './companion_capability_registry.mjs';

// Leave room for the native runner's maximum 600s execution and bounded preflight/cleanup.
const TASK_EXECUTION_LIMIT_MS = 620_000;
const MOOD_DICE_REF=/^mood-dice:[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const PERSONAL_OUTBOX_ID=/^[a-f0-9]{64}$/;
const SAFE_RUN_ID=/^[A-Za-z0-9_.:-]{1,200}$/;

export async function executeTaskWithDeadline(handler,args,timeoutMs=TASK_EXECUTION_LIMIT_MS){
  const controller=new AbortController();
  let timer;
  try {
    return await Promise.race([
      Promise.resolve().then(()=>handler({...args,signal:controller.signal})),
      new Promise((_,reject)=>{timer=setTimeout(()=>{
        reject(new DeferredTaskError('task_execution_timeout'));
        controller.abort();
      },timeoutMs);}),
    ]);
  } finally {clearTimeout(timer);}
}

export function executionTimeoutOutcome(error){
  if (!(error instanceof DeferredTaskError && error.code==='task_execution_timeout')
      && !(error instanceof ImageGeneratorError && error.code==='generation_timeout')) return null;
  return {kind:'outcome',outcome:'failed',code:'task_execution_timeout',
    summary:'任务执行超过时限，本次结束，未确认有可交付结果。',effect_certainty:'uncertain'};
}

const FINISHED_IMAGE_FAILURES = new Map([
  ['image_item_missing', '任务已结束，但没有可交付图片。'],
  ['image_item_incomplete', '任务已结束，但绘画工具没有返回完整图片。'],
  ['image_tool_failed', '绘画工具返回失败，未取得图片。'],
  ['image_usage_limit_exceeded', '绘画工具达到使用上限，未取得图片。'],
]);

function withSafeDiagnostics(outcome,error){
  if(!(error instanceof ImageGeneratorError))return outcome;
  const safe=error.safe||{},fields={failure_class:safe.failure_class,
    failure_stage:safe.failure_stage??safe.stage,failure_code:safe.failure_code??safe.code,
    retry_eligible:safe.retry_eligible};
  for(const [key,value] of Object.entries(fields)){
    if(key==='retry_eligible'?typeof value==='boolean':typeof value==='string'&&/^[A-Za-z0-9_.-]{1,80}$/.test(value))outcome[key]=value;
  }
  return outcome;
}

export function safeExecutionOutcome(error) {
  const timeout=executionTimeoutOutcome(error);
  if(timeout)return withSafeDiagnostics(timeout,error);
  if(error instanceof ImageGeneratorError&&error.safe?.failure_class==='explicit_safety')
    return withSafeDiagnostics({kind:'outcome',outcome:'refused',code:'image_safety_refusal',
      summary:'绘画工具因安全规则拒绝生成。',effect_certainty:'completed'},error);
  if (error instanceof ImageGeneratorError && error.code === 'drawing_reference_unavailable') {
    return withSafeDiagnostics({ kind:'outcome', outcome:'refused', code:error.code, summary:'参考图已丢失或校验失败，绘画未开始。', effect_certainty:'not_started' },error);
  }
  if (error instanceof ImageGeneratorError && FINISHED_IMAGE_FAILURES.has(error.code)
      && error.safe?.phase === 'turn_complete' && error.safe?.turn_created === true) {
    return withSafeDiagnostics({ kind:'outcome', outcome:'failed', code:error.code, summary:FINISHED_IMAGE_FAILURES.get(error.code), effect_certainty:'completed' },error);
  }
  if (error instanceof ImageGeneratorError && error.code === 'turn_interrupted' && error.safe?.turn_created === true) {
    return withSafeDiagnostics({ kind:'outcome', outcome:'cancelled', code:'turn_interrupted', summary:'原生任务已中断。', effect_certainty:'uncertain' },error);
  }
  if (error instanceof ImageGeneratorError && error.code === 'turn_failed' && error.safe?.turn_created === true) {
    const terminal=error.safe?.phase==='turn_complete';
    return withSafeDiagnostics({ kind:'outcome', outcome:'failed', code:'turn_failed',
      summary:terminal?'原生绘画任务已结束，但未取得可交付产物。':'原生任务执行失败，未确认可交付产物。',
      effect_certainty:terminal?'completed':'uncertain' },error);
  }
  const refusedBeforeStart = new Set([
    'capability_evidence_invalid','cli_identity_mismatch','config_invalid','mcp_config_invalid','mcp_config_unobservable',
    'mcp_isolation_incomplete','mcp_name_invalid','model_config_invalid','model_route_disabled','preflight_timeout_invalid',
    'prompt_invalid','root_unavailable','scope_mismatch','scope_refused','task_invalid','thread_identity_invalid',
  ]);
  if (error instanceof ImageGeneratorError && refusedBeforeStart.has(error.code)) {
    return withSafeDiagnostics({ kind:'outcome', outcome:'refused', code:error.code, summary:'执行条件未满足，任务未开始。', effect_certainty:'not_started' },error);
  }
  const safe=error instanceof ImageGeneratorError?error.safe||{}:{};
  const terminal=safe.phase==='turn_complete'&&safe.turn_created===true;
  if(terminal&&['transient_confirmed','unknown'].includes(safe.failure_class))
    return withSafeDiagnostics({kind:'outcome',outcome:'failed',code:'image_provider_failure',
      summary:'绘画任务已结束，但服务未返回可交付图片。',effect_certainty:'completed'},error);
  // An unclassified exception cannot establish whether an external side effect
  // occurred. Store a safe, consumable result without retrying the task.
  return withSafeDiagnostics({ kind:'outcome', outcome:'uncertain', code:'task_execution_unknown', summary:'任务结果无法确认，请勿自动重试。', effect_certainty:'uncertain' },error);
}

const ARTIFACT_INTEGRITY_CODES = new Set([
  'artifact_unavailable', 'artifact_invalid', 'artifact_path_invalid', 'artifact_size_mismatch',
  'result_hash_mismatch', 'result_unavailable',
]);

function artifactIntegrityOutcome(error) {
  if (!(error instanceof DeferredTaskError) || !ARTIFACT_INTEGRITY_CODES.has(error.code)) throw error;
  return {
    kind: 'outcome', outcome: 'failed', code: 'artifact_integrity_failed',
    summary: '原任务产物完整性校验失败，未发送该产物。', effect_certainty: 'completed',
  };
}

function isQueuedPersonalOutboxReceipt({task,scope,result,receipt,delivery,store,binding}){
  const sourceTaskRef=task?.input?.sourceTaskRef;
  if(scope?.kind!=='private'||task?.conversationKind!=='private'
      ||!MOOD_DICE_REF.test(sourceTaskRef??'')||result?.kind==='file'
      ||receipt?.status!=='queued'||receipt?.send_state!=='not_started'
      ||!PERSONAL_OUTBOX_ID.test(receipt?.outbox_id??'')
      ||receipt?.source_task_ref!==`task.${task.taskId}`||receipt?.role_consumed!==true
      ||receipt?.turn_closed!==true||receipt?.execution!=='completed'
      ||typeof receipt?.agent_run_id!=='string'||!SAFE_RUN_ID.test(receipt.agent_run_id)
      ||delivery?.task?.deliverySendStarted!==false)return false;
  const replies=Array.isArray(receipt.actions)?receipt.actions.filter(action=>action?.kind==='reply'):[];
  if(replies.length!==1||replies[0].status!=='queued'||replies[0].send_state!=='not_started'
      ||replies[0].outbox_id!==receipt.outbox_id)return false;
  try{return store.isUnsentDelivery(task.taskId,binding)===true;}catch{return false;}
}

export async function consumeReadyDeferred({ store, scope, sendReply, limit = 20, onSettled = null,
  canContinue = () => true, trackLegacySend = false, canDeliver = () => true, eventHooks = null, resumeDelivery = null }) {
  if (!store || typeof store.resumeCandidates !== 'function'
      || typeof store.prepareDelivery !== 'function' || typeof store.readResult !== 'function'
      || typeof store.finishDelivery !== 'function') throw new DeferredTaskError('store_adapter_invalid');
  if (typeof sendReply !== 'function') throw new DeferredTaskError('send_adapter_unavailable');
  if (!Number.isInteger(limit) || limit < 1 || limit > 50) throw new DeferredTaskError('limit_invalid');

  const candidates = store.resumeCandidates({ scope, limit: 50, requireSendEvidence:trackLegacySend })
    .filter(task => canDeliver(task) && ((task.status === 'ready' && task.consumptionState !== 'consumed')
      || (task.result?.kind === 'outcome' && ['pending','delivering'].includes(task.consumptionState))));
  if(eventHooks?.priority)candidates.sort((left,right)=>eventHooks.priority(left)-eventHooks.priority(right));
  const outcomes = [];
  for (const task of candidates.slice(0,limit)) {
    if(!canContinue())break;
    const event=eventHooks?await eventHooks.beforeDelivery(task):null;
    if(eventHooks&&!event)continue;
    let eventFinal=null,eventReceipt=null;
    try{
    if(!canContinue())continue;
    // The verified receipt may have waited behind another route. Re-read the
    // current task before authorizing the send or preparing a delivery.
    const currentTask=eventHooks?store.status(task.taskId,{scope}):task;
    if(currentTask.resultId!==task.resultId||currentTask.resultHash!==task.resultHash
        ||currentTask.status==='cancelled'&&currentTask.result?.kind!=='outcome'
        ||currentTask.consumptionState==='consumed'){
      eventFinal={executionStatus:currentTask.status,receiptState:currentTask.receiptState};
      continue;
    }
    const trackSend=trackLegacySend||typeof task.input?.capability==='string';
    const recoverable=task.input?.capability==='codex_engineering'
      ||task.input?.capability==='drawing'&&task.result?.kind==='file';
    const delivery = store.prepareDelivery(task.taskId, { scope,trackSend });
    const binding={scope,deliveryId:delivery.deliveryId};
    const canRecover=()=>canContinue()&&store.isUnsentDelivery(task.taskId,binding);
    const defer=()=>recoverable&&canRecover()&&store.deferUnsentDelivery(task.taskId,binding);
    // Integrity failures are consumed as a result of this task. The persisted
    // descriptor and hash remain untouched; no artifact bytes reach the sender.
    let result;
    try { result = store.readResult(task.taskId, { scope }); }
    catch (error) { result = artifactIntegrityOutcome(error); }
    let receipt, roleConsumed = false;
    if(trackSend&&delivery.resumed){
      receipt=await resumeDelivery?.({task:delivery.task,result,deliveryId:delivery.deliveryId});
      if(receipt){roleConsumed=receipt.role_consumed===true;}
      else{
        if(recoverable&&defer())continue;
        receipt=delivery.task.deliverySendState==='accepted'&&delivery.task.deliverySendReceipt
          ?{status:'accepted',receiptId:delivery.task.deliverySendReceipt}
          :{status:canRecover()?'not_attempted'
            :['rejected','not_started'].includes(delivery.task.deliverySendState)?'rejected':'unknown'};
      }
    }else try {
      receipt = await sendReply({
        sessionId: scope.sessionId,
        groupId: scope.groupId,
        conversationKind: scope.kind??'group',
        conversationId: scope.conversationId??scope.privateId??scope.groupId,
        botId: scope.botId,
        requestId: task.requestId,
        resultId: task.resultId,
        resultHash: task.resultHash,
        result,
        task,
        ...(event?{eventId:event.eventId}:{}),
        deliveryId: delivery.deliveryId,
        readResult: () => store.readResult(task.taskId, { scope }),
        ...(trackSend?{
          canRecover,
          startSend:actionId=>store.startDeliverySend(task.taskId,{...binding,actionId}),
          recordSend:(actionId,sendState,receiptId,reason)=>store.recordDeliverySend(task.taskId,{...binding,actionId,sendState,receiptId,reason}),
        }:{}),
      });
      if(trackSend&&isQueuedPersonalOutboxReceipt({task,scope,result,receipt,delivery,store,binding})){
        // The role consumed its turn by queuing a durable future send. This is
        // explicitly not a QQ delivery receipt and must not become UNKNOWN.
        roleConsumed=true;
        receipt={...receipt,status:'not_attempted'};
      }
      if (!roleConsumed&&receipt?.role_consumed === true) roleConsumed = true;
      else if (receipt?.role_consumed !== false && ['accepted','silent','rejected','refused'].includes(receipt?.status)) roleConsumed = true;
    } catch (error) {
      receipt = { status: canRecover()?'not_attempted':'unknown', errorCode: error?.code || error?.name || 'send_error' };
    }
    if(trackSend&&receipt?.status==='role_failed'&&store.isUnsentDelivery(task.taskId,binding)){
      if(recoverable&&defer())continue;
      receipt={...receipt,status:'not_attempted'};
    }

    // Only a verified pre-send disconnection can defer this same Codex result.
    // After startSend, canRecover is false: an unconfirmed send is never replayed.
    if(trackSend&&receipt?.status==='not_attempted'&&recoverable&&defer())continue;
    const receiptId = typeof receipt?.receiptId === 'string' ? receipt.receiptId
      : typeof receipt?.operationId === 'string' ? receipt.operationId
        : typeof receipt?.id === 'string' ? receipt.id : null;
    const accepted = receipt?.status === 'accepted' || receipt?.state === 'SUCCEEDED';
    const status = receipt?.status==='not_attempted'?'NOT_ATTEMPTED':receipt?.status==='silent'?'SILENT':accepted ? 'SUCCEEDED'
      : receipt?.status === 'rejected' || receipt?.status === 'refused' || receipt?.state === 'REJECTED' ? 'REJECTED' : 'UNKNOWN';
    const final = store.finishDelivery(task.taskId, {
      scope,
      deliveryId: delivery.deliveryId,
      receiptState: status,
      receiptId,
      roleConsumed,
      sendAccepted: accepted,
    });
    eventFinal=final;eventReceipt=receipt;
    outcomes.push({
      taskId: task.taskId,
      requestId: task.requestId,
      resultId: task.resultId,
      resultHash: task.resultHash,
      status: final.status,
      receiptState: final.receiptState,
      executionStatus: final.executionStatus,
      consumptionState: final.consumptionState,
      receiptId: final.task.receiptId,
    });
    if(onSettled)await onSettled(task,final,receipt);
    }finally{if(eventHooks)eventHooks.afterDelivery(event,task,eventFinal,eventReceipt);}
  }
  return outcomes;
}

// Both workers supply their existing scope, task handlers and sender. This
// owns no QQ transport and persists only in the original DeferredTaskStore.
export function createCharacterTaskRuntime({store,scope,current,capabilities={},registry=null,allowCapability=()=>true,runId,decide,onSettled,onResultReady,resumeDelivery=null,sourceContext=()=>({}),executionTimeoutMs=TASK_EXECUTION_LIMIT_MS,ownsTask=()=>true}){
  const capabilityRegistry=registry??createCapabilityRegistry({legacyCapabilities:capabilities});
  if(!capabilityRegistry||typeof capabilityRegistry.resolve!=='function'||typeof capabilityRegistry.dispatch!=='function'
      ||typeof capabilityRegistry.list!=='function')
    throw new DeferredTaskError('capability_registry_invalid');
  if(typeof ownsTask!=='function')throw new DeferredTaskError('task_owner_predicate_invalid');
  const taskOwned=task=>{try{return ownsTask(task)===true;}catch{return false;}};
  const running=new Set();let draining=false;
  function publishResult(completed) {
    if(!taskOwned(completed?.task))return;
    // The task ledger remains the authority. A crash here leaves the pending
    // result discoverable during the next drain without repeating the tool.
    try { onResultReady?.(completed.task); } catch {}
  }
  return {
    get availableTasks(){return [...new Set(capabilityRegistry.list().filter(plugin=>plugin.enabled&&allowCapability(plugin.id)).flatMap(plugin=>plugin.capabilities))];},
    get busy(){try{return running.size>0||draining||store.resumeCandidates({scope:scope(),limit:50,requireSendEvidence:true}).some(x=>taskOwned(x)&&((x.status==='ready'&&x.consumptionState!=='consumed')||(x.result?.kind==='outcome'&&['pending','delivering'].includes(x.consumptionState))));}catch{return running.size>0||draining;}},
    async start({capability,request,sourceTaskRef,actionId,sourceSenderId=null,sourceMessageId=null,sourceTimestamp=null,
      drawingReferenceInputs,drawingIntent,parentTaskId,autonomousCreation}){
      if(!current())return {status:'refused'};
      const selectedPlugin=capabilityRegistry.resolve(capability);
      if(!selectedPlugin||!allowCapability(selectedPlugin.id))return {status:'refused',reason:'capability_unavailable'};
      if(typeof sourceTaskRef!=='string'||!sourceTaskRef||sourceTaskRef.length>200||/[\u0000-\u001f]/.test(sourceTaskRef)
        ||sourceSenderId!==null&&(typeof sourceSenderId!=='string'||!sourceSenderId||sourceSenderId.length>100||/[\u0000-\u001f]/.test(sourceSenderId))
        ||sourceMessageId!==null&&(typeof sourceMessageId!=='string'||!sourceMessageId||sourceMessageId.length>200||/[\u0000-\u001f]/.test(sourceMessageId))
        ||sourceTimestamp!==null&&(typeof sourceTimestamp!=='string'||!/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,3})?Z$/.test(sourceTimestamp)))return {status:'refused'};
      if(actionId!==undefined&&(typeof actionId!=='string'||!actionId.trim()||actionId.length>200||/[\u0000-\u001f]/.test(actionId)))return {status:'refused'};
      if(drawingIntent!==undefined&&!['new','edit','redraw','resend'].includes(drawingIntent))return {status:'refused'};
      if(parentTaskId!==undefined&&(typeof parentTaskId!=='string'||!parentTaskId.trim()||parentTaskId.length>200||/[\u0000-\u001f]/.test(parentTaskId)))return {status:'refused'};
      const taskScope=scope();
      if(capability==='drawing'&&drawingIntent==='resend'){
        if(typeof sourceSenderId!=='string'||!store.recentGeneratedCandidates||!store.authorizeExplicitDeliveryRetry)
          return {status:'refused',reason:'delivery_retry_unavailable'};
        const candidates=store.recentGeneratedCandidates({scope:taskScope,requesterId:sourceSenderId,limit:50})
          .filter(candidate=>parentTaskId?candidate.taskId===parentTaskId:candidate.taskRef===sourceTaskRef);
        if(candidates.length!==1)return {status:'clarification_required',code:candidates.length?'drawing_candidate_ambiguous':'drawing_candidate_not_found'};
        const candidate=candidates[0];
        try{store.authorizeExplicitDeliveryRetry(candidate.taskId,{scope:taskScope,requesterId:sourceSenderId,sourceTaskRef});
          publishResult({task:store.status(candidate.taskId,{scope:taskScope})});}
        catch(error){return {status:'refused',reason:error?.code||'delivery_retry_ineligible',task_id:candidate.taskId};}
        return {status:'queued',task_id:candidate.taskId,source_task_ref:sourceTaskRef,delivery_only:true};
      }
      const generatedRefs=capability==='drawing'&&Array.isArray(drawingReferenceInputs)
        ?drawingReferenceInputs.filter(ref=>ref?.kind==='generated'):[];
      const parentIds=[...new Set([...(parentTaskId?[parentTaskId]:[]),...generatedRefs.map(ref=>ref.sourceTaskId).filter(Boolean)])];
      for(const id of parentIds){
        let parent;
        try{parent=store.drawingParentStatus
          ?store.drawingParentStatus(id,{scope:taskScope,requesterId:sourceSenderId})
          :store.status(id,{scope:taskScope});}
        catch(error){return {status:'refused',reason:error?.code||'parent_task_unavailable',parentTaskId:id};}
        if(['pending','claimed'].includes(parent.status))return {status:'clarification_required',code:'parent_task_in_progress',parentTaskId:id,parentStatus:parent.status};
        if(parent.status!=='ready'||(parent.resultKind??parent.result?.kind)!=='file'||!store.drawingParentStatus&&typeof sourceSenderId!=='string'
            ||!store.drawingParentStatus&&(parent.input?.capability!=='drawing'||parent.input?.sourceSenderId!==sourceSenderId))
          return {status:'refused',reason:'drawing_reference_unavailable',parentTaskId:id};
      }
      for(const ref of generatedRefs){
        const refScope=ref.sourceScope;
        if(!refScope||refScope.sessionId!==taskScope.sessionId||refScope.kind!==(taskScope.kind??'group')
            ||String(refScope.conversationId)!==String(taskScope.conversationId??taskScope.privateId??taskScope.groupId)
            ||String(refScope.botId)!==String(taskScope.botId)||ref.sourceSenderId!==sourceSenderId)
          return {status:'refused',reason:'drawing_reference_unavailable',parentTaskId:ref.sourceTaskId};
      }
      if(capability==='drawing'&&['edit','redraw'].includes(drawingIntent)
          &&(!Array.isArray(drawingReferenceInputs)||!drawingReferenceInputs.length))
        return {status:'refused',reason:'drawing_reference_missing'};
      const capabilityPlugin={id:selectedPlugin.id,version:selectedPlugin.version};
      const input={...sourceContext(),capability,capabilityPlugin,request,sourceTaskRef,
        ...(autonomousCreation?{autonomousCreation}:{}),
        ...(drawingIntent!==undefined?{drawingIntent}:{}),...(parentTaskId!==undefined?{parentTaskId}:{}),
        ...(capability==='drawing'&&drawingReferenceInputs!==undefined?{drawingReferenceInputs}:{}),
        ...(sourceSenderId!==null?{sourceSenderId}:{}),...(sourceMessageId!==null?{sourceMessageId}:{}),
        ...(sourceTimestamp!==null?{sourceTimestamp}:{})};
      const inputHash=deferredInputHash(input);
      const drawingRequestId=capability==='drawing'?`drawing:${sourceTaskRef.length<=192?sourceTaskRef:deferredInputHash(sourceTaskRef)}`:null;
      const queued=store.enqueue({scope:taskScope,requestId:capability==='drawing'?drawingRequestId:(actionId??sourceTaskRef),input,inputHash});
      if(!['enqueued','duplicate'].includes(queued.status))return {status:'refused'};
      if(queued.task.status==='pending'){
        if(!allowCapability(selectedPlugin.id)){
          if(queued.status==='enqueued')store.cancel(queued.task.taskId,{scope:taskScope,reason:'capability_disabled_before_claim'});
          return {status:'refused',reason:'capability_unavailable'};
        }
        const claimed=store.claim(queued.task.taskId,{scope:taskScope,runId});
        const pending=executeTaskWithDeadline(args=>capabilityRegistry.dispatch(capability,args,{plugin:capabilityPlugin,taskId:claimed.task.taskId}),{scope:taskScope,task:claimed.task,prompt:request,runId,
          ...(drawingIntent!==undefined?{drawingIntent}:{}),...(parentTaskId!==undefined?{parentTaskId}:{})},executionTimeoutMs).then(result=>{
          if(!current()){store.interruptRun(runId,{scope:taskScope,confirmedStopped:true});return;}
          publishResult(store.complete(claimed.task.taskId,{scope:taskScope,claimId:claimed.task.claimId,resultId:result.resultId??claimed.task.taskId,result,resultHash:result.sha256}));
        }).catch(error=>{try{
          const outcome=safeExecutionOutcome(error);
          const safe=error instanceof ImageGeneratorError?error.safe||{}:{};
          const diagnostics={failure_class:safe.failure_class,failure_stage:safe.failure_stage??safe.stage,
            failure_code:safe.failure_code??safe.code,retry_eligible:safe.retry_eligible};
          for(const [key,value] of Object.entries(diagnostics)){
            if(key==='retry_eligible'?typeof value==='boolean':typeof value==='string'&&/^[A-Za-z0-9_.-]{1,80}$/.test(value))outcome[key]=value;
          }
          publishResult(store.complete(claimed.task.taskId,{scope:taskScope,claimId:claimed.task.claimId,resultId:claimed.task.taskId,result:outcome}));
        }catch{try{store.markClaimUnknown(claimed.task.taskId,{scope:taskScope,claimId:claimed.task.claimId});}catch{}}}).finally(()=>running.delete(pending));
        running.add(pending);
      }
      return {status:queued.task.status==='unknown'?'unknown':queued.task.status==='delivered'?'completed':queued.task.status==='failed'||queued.task.status==='cancelled'?'refused':'queued',task_id:queued.task.taskId,source_task_ref:sourceTaskRef};
    },
    async drain(eventHooks=null){
      if(draining||!current())return [];draining=true;
      try{return await consumeReadyDeferred({store,scope:scope(),sendReply:decide,onSettled,canContinue:current,
        canDeliver:taskOwned,eventHooks,resumeDelivery});}
      finally{draining=false;}
    },
    async finish(){await Promise.allSettled([...running]);},
  };
}
