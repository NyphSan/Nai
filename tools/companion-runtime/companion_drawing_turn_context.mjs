import { bindDrawingReferences } from './companion_drawing_references.mjs';
import { drawingRequestIntent } from './companion_character_turn.mjs';
import { effectiveDrawingCandidates,resolveDrawingEditRequest,resolveQuotedDrawingTask,
  parseDrawingVersionCommand,setDrawingBaseline,clearDrawingBaseline,setDrawingVersionRetired,getDrawingEditState } from './companion_drawing_edit_request.mjs';

const UUID=/[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}/ig;
export function prepareDrawingTurn({root,store,scope,requesterId,text,envelope,mediaFile=null}){
  if(!store||typeof text!=='string'||!/(?:图|画|照片|衣服|五官|脸型|这版|这张|那张|上一版|基准|刚才发的)/u.test(text))return null;
  const ids=[...new Set(text.match(UUID)||[])];
  const explicitTaskId=ids.length===1?ids[0]:null;
  const context=effectiveDrawingCandidates({store,scope,requesterId,limit:20,...(explicitTaskId?{explicitTaskId}:{})});
  if(context.status!=='ok')return {selection:{status:'refused',reason:context.reason||'drawing_history_unavailable'}};
  const segments=Array.isArray(envelope?.segments)?envelope.segments:[];
  const quote=segments.find(segment=>segment.type==='reply');
  const replyId=quote?.id??quote?.message_id??quote?.data?.id??quote?.data?.message_id;
  const quoted=replyId!==undefined?resolveQuotedDrawingTask({store,scope,requesterId,replyMessageId:String(replyId)}):null;
  let candidates=context.items;
  if(quoted?.status==='selected'&&!candidates.some(row=>row.taskId===quoted.taskId))candidates=[quoted.candidate,...candidates];
  const sendEvidence=new Map(candidates.map(candidate=>[candidate.taskId,store.db.prepare('SELECT receipt_state,receipt_id,delivery_send_state,delivery_send_receipt,updated_at FROM deferred_tasks WHERE task_id=?').get(candidate.taskId)]));
  const wasSent=id=>{const row=sendEvidence.get(id);return !!row&&(row.receipt_state==='SUCCEEDED'&&!!row.receipt_id||row.delivery_send_state==='accepted'&&!!row.delivery_send_receipt);};
  const pureView=/(?:画面|图里|图中|发的|发过|你刚才|上一张)/u.test(text)&&!drawingRequestIntent(text,{hasImageReference:true});
  let baselineTaskId=context.baselineTaskId??null,baselineFeature=context.baselineFeature??null;
  let command=parseDrawingVersionCommand(text,{candidates,explicitTaskId:explicitTaskId??(quoted?.status==='selected'?quoted.taskId:null)});
  if(command.status==='command'){
    if(command.action==='clear_baseline')command={...command,result:clearDrawingBaseline({store,scope,requesterId})};
    else{
      const target=candidates.find(row=>row.taskId===command.taskId);
      if(!target)command={status:'refused',reason:'drawing_version_target_unavailable'};
      else{const args={store,scope,requesterId,taskId:target.taskId,sourceMessageId:target.sourceMessageId};
        command={...command,result:command.action==='pin_baseline'?setDrawingBaseline({...args,feature:command.feature??'image'}):setDrawingVersionRetired({...args,retired:command.action==='retire_version'})};}
    }
    if(command.result?.status==='ok'){
      const updated=getDrawingEditState({store,scope,requesterId});
      baselineTaskId=updated.baseline?.taskId??null;baselineFeature=updated.baseline?.feature??null;
      const versions=new Map((updated.versions??[]).map(item=>[item.taskId,item]));
      candidates=candidates.map(item=>({...item,retired:versions.get(item.taskId)?.retired??item.retired}));
    }
  }
  const selectionCandidates=(pureView&&!explicitTaskId?candidates.filter(row=>wasSent(row.taskId)):candidates)
    .map(row=>({...row,createdAt:wasSent(row.taskId)?sendEvidence.get(row.taskId).updated_at:row.createdAt}));
  const selected=quoted??resolveDrawingEditRequest({utterance:text,candidates:selectionCandidates,
    fixedBaselineTaskId:baselineTaskId,explicitTaskId});
  const directImage=segments.some(segment=>segment.type==='image');
  const intent=drawingRequestIntent(text,{hasImageReference:directImage||!!replyId||candidates.length>0});
  const chosen=directImage?[]:selected.status==='selected'?[selected.candidate]:candidates;
  const binding=bindDrawingReferences(root,{sessionId:scope.sessionId,kind:'private',conversationId:scope.conversationId,botId:scope.botId},
    mediaFile,[],envelope?.messageId,{generatedCandidates:chosen});
  let ownImageBinding=null;
  if(!directImage&&selected.status==='selected'&&(intent==='edit'||intent==='redraw'||command.action==='pin_baseline'||/(?:刚才|上一张|那张|这张|发的|画面|图里|图中)/u.test(text))){
    const row=store.db.prepare('SELECT receipt_state,receipt_id,delivery_send_state,delivery_send_receipt FROM deferred_tasks WHERE task_id=?').get(selected.taskId);
    if(row&&(row.receipt_state==='SUCCEEDED'&&row.receipt_id||row.delivery_send_state==='accepted'&&row.delivery_send_receipt))
      ownImageBinding={schema:'companion-own-image-binding-v1',scope:{sessionId:scope.sessionId,kind:'private',conversationId:scope.conversationId,botId:scope.botId},taskId:selected.taskId,resultHash:selected.candidate.sha256};
  }
  const feature=selected.taskId===baselineTaskId?baselineFeature:null;
  return {binding,intent,selection:directImage?null:{...selected,feature},ownImageBinding,context:{baseline_task_id:baselineTaskId,baseline_feature:baselineFeature,
    selection_status:directImage?'current_attachment':selected.status,selected_task_id:directImage?null:selected.taskId??null,candidate_task_ids:candidates.map(row=>row.taskId),
    history_may_be_truncated:context.historyMayBeTruncated,version_command:command}};
}
