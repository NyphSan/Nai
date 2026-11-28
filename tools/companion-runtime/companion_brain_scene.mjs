import {createHash} from 'node:crypto';
import {buildBrainContext} from './companion_brain.mjs';
import {projectDialogueScene} from './companion_dialogue_scene.mjs';

const digest=value=>createHash('sha256').update(JSON.stringify(value)).digest('hex').slice(0,20);
const text=value=>typeof value==='string'?value.trim():'';
const sourceId=row=>row?.sourceId??row?.source_id??row?.id??row?.message_id;

/** Only transport facts; a missing mention is not a decision to remain silent. */
export function projectInboundAddressing(envelope,history,selfId){
  const segments=Array.isArray(envelope?.segments)?envelope.segments:[];
  const quote=segments.find(row=>row?.type==='reply')?.data;
  const quotedId=quote?.id??quote?.message_id;
  const result={mentions_self:segments.some(row=>row?.type==='at'&&String(row.data?.qq)===String(selfId))};
  if(quotedId==null)return result;
  result.quoted_message_id=String(quotedId);
  const candidates=(Array.isArray(history)?history:[]).filter(row=>
    String(row.id??row.message_id??'')===String(quotedId)||String(row.receipt?.receiptId??'')===String(quotedId));
  const row=candidates.length===1?candidates[0]:null;
  result.quote_in_window=Boolean(row&&sourceId(row)!=null);
  if(result.quote_in_window){
    result.quoted_source_id=String(sourceId(row));
    result.quoted_speaker_id=String(row.senderId??row.sender_id??'unknown');
    if(['user','assistant'].includes(row.role))result.quoted_role=row.role;
  }
  return result;
}

/** Facts from the already-bound reading window, not a topic or intent classifier. */
export function projectConversationState(scene,brainContext){
  if(scene.channel!=='group'||scene.current_source_id==null||scene.event_kind||scene.tool_events?.length)return null;
  const rows=(Array.isArray(scene.messages)?scene.messages:[]).slice(-7).filter(row=>
    ['user','assistant'].includes(row?.role)&&sourceId(row)!=null&&typeof row.content==='string');
  if(!rows.length)return null;
  const citable=new Set((brainContext?.evidence??[]).map(row=>row.source_id));
  const project=row=>({source_id:String(sourceId(row)),role:row.role,
    speaker_id:String(row.senderId??row.sender_id??(row.role==='assistant'?'nai':'unknown')),
    ...(row.timestamp??row.createdAt?{timestamp:row.timestamp??row.createdAt}:{}),
    citable:citable.has(String(sourceId(row)))});
  const own=rows.filter(row=>row.role==='assistant');
  const lastOwn=own.at(-1),lastOwnIndex=lastOwn?rows.indexOf(lastOwn):-1;
  const anchor=scene.current_source_id==null?rows.at(-1):rows.find(row=>String(sourceId(row))===String(scene.current_source_id));
  if(anchor?.role!=='user')return null;
  const state={current:anchor?project(anchor):null,
    recent_self_turns:own.slice(-2).map(project),
    following_observations:lastOwnIndex<0?[]:rows.slice(lastOwnIndex+1).map(project),
    window_order:rows.map(project)};
  if(scene.inbound_addressing&&typeof scene.inbound_addressing==='object'){
    const a=scene.inbound_addressing;
    state.explicit_addressing={mentions_self:a.mentions_self===true,
      ...(typeof a.quoted_message_id==='string'?{quoted_message_id:a.quoted_message_id}:{}),
      ...(typeof a.quoted_source_id==='string'?{quoted_source_id:a.quoted_source_id}:{}),
      ...(typeof a.quoted_speaker_id==='string'?{quoted_speaker_id:a.quoted_speaker_id}:{}),
      ...(typeof a.quoted_role==='string'?{quoted_role:a.quoted_role}:{}),
      quote_in_window:a.quote_in_window===true};
  }
  return state;
}
/** Project only evidence already authorized by the caller. No lookup or persistence. */
export function projectBrainScene(scene,{character=null,contract=null}={}) {
  if(!scene||typeof scene!=='object'||scene.brain_context)return scene;
  // Apply the original scoped-learning guard before deriving new evidence.
  scene=projectDialogueScene(scene);
  const scope={channel:scene.channel,session_id:String(scene.session_id??''),
    conversation_id:String(scene.conversation_id??scene.group_id??scene.peer_id??'')};
  const sources=[];
  const add=(kind,owner,body,revision,temporal='current',extra={})=>{
    if(!text(body))return;
    sources.push({source_id:`${kind}:${digest([scope,body,revision])}`,kind,owner,text:body,
      revision:revision??0,temporal,scope,...extra});
  };
  if(character?.status==='ok'&&text(character.soul?.text))add('character','nai',character.soul.text,
    character.role_card_sha256,'stable',{source_id:`character:${character.role_card_sha256}`,visibility:'public',scope:{visibility:'public'},attribution:'existing_public_character'});
  // A learned fact or somebody else's preference is not Nai's own interest.
  for(const row of (scene.own_interests??[]).slice(0,3))if(row.owner==='nai'&&text(row.text))
    add('interest','nai',row.text,row.revision,'current',row.source_id?{source_id:row.source_id}:{});
  for(const row of (scene.own_growth??[]).slice(0,3)){
    const body=text(row.content??row.understanding??row.summary??row.text);
    if(body)add('learned_guidance',row.owner==='nai'?'nai':'shared',body,row.revision,'current',
      row.candidate_id?{source_id:`growth:${row.candidate_id}:${row.revision}`}:{ });
  }
  const relation=scene.learning?.relationship_context;
  for(const row of (relation?.evidence??[]).slice(-2))if(text(row.facts)){
    if(scope.channel==='group'&&row.visibility==='private')continue;
    if(row.scope_key){
      let bound;try{bound=JSON.parse(row.scope_key);}catch{continue;}
      if((bound.kind??bound.channel)!==scope.channel||String(bound.conversationId??bound.conversation_id)!==scope.conversation_id
        ||String(bound.sessionId??bound.session_id)!==scope.session_id)continue;
    }
    add('relationship',row.actor_id==='nai'?'nai':'speaker',row.facts,row.source_hash,'current',
      {attribution:String(row.actor_id??'speaker'),...(row.event_id&&row.source_hash?
        {source_id:`relationship:${row.event_id}:${row.source_hash}`}:{})});
  }
  const mood=scene.own_daily_mood;
  if(mood){const level=mood.current_mood??mood.currentMood??mood.level;
    const date=mood.local_date??mood.localDate;
    if(level!=null&&date)add('daily_mood','nai',`当下心情级别 ${level}，日期 ${date}`,
      mood.version,'current',{public_mood_level:level,local_date:date});}
  for(const task of (scene.tasks??[]).slice(0,3))if(task.task_id||task.taskId){
    const pending=['queued','running','claimed','submitted','result_ready','awaiting_delivery'].includes(task.status);
    add(pending?'pending_task':'task','nai',JSON.stringify({task_id:task.task_id??task.taskId,
      status:task.status,capability:task.capability}),task.updated_at??task.status,pending?'commitment':'current');
  }
  const constraints={...(contract?.constraints??{})};
  // Host flags only. Punctuation in a group message is not an addressed request.
  if(scene.event_context?.kind==='mention')constraints.direct_question=true;
  const brain_context=buildBrainContext(scene,sources,
    {choices:['reply','silent','task'],...(contract??{}),constraints});
  const conversation_state=projectConversationState(scene,brain_context);
  return {...scene,brain_context,...(conversation_state?{conversation_state}:{})};
}
