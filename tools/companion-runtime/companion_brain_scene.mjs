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
export function projectBrainScene(scene,{character=null,contract=null,personalActivityResult=false}={}) {
  if(!scene||typeof scene!=='object')return scene;
  const ownerSelfProjection=scene.channel==='private'&&scene.event_kind==='mood_wake'
    ||scene.channel==='private'&&scene.event_kind==='task_result'&&personalActivityResult===true;
  if(scene.brain_context&&!ownerSelfProjection)return scene;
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
  // This host-bound snapshot belongs only to a personal wake, never a chat
  // memory lookup. A waiting question is evidence, not an order to read again.
  const self=scene.wake_self;
  const selfBound=scene.channel==='private'&&(scene.event_kind==='mood_wake'
      ||personalActivityResult===true&&scene.event_kind==='task_result')
      &&self?.schema==='nai-wake-self-v1'&&['ok','partial','empty'].includes(self.status)
      &&String(self.scope?.sessionId??'')===scope.session_id
      &&String(self.scope?.conversationId??'')===scope.conversation_id;
  if(self&&!selfBound){scene={...scene};delete scene.wake_self;}
  if(selfBound){
    for(const row of (self.questions?.items??[]).slice(0,2))if(row.question_id)
      add('own_question','nai',JSON.stringify({question:row.question,unknown:row.unknown,state:row.state,
        revisits:row.revisits?.slice(-1)}),row.revision,'current',{source_id:`question:${row.question_id}:${row.revision}`});
    for(const row of (self.acquired_self?.items??[]).slice(0,1))if(row.state_id)
      add('acquired_self','nai',JSON.stringify({dimension:row.dimension,statement:row.statement,
        applicability:row.applicability}),row.revision,'current',{source_id:`self:${row.state_id}:${row.revision}`});
    for(const row of (self.experiences?.items??[]).slice(0,1))if(row.source_id)
      add('own_experience','nai',JSON.stringify({facts:row.source_fact_excerpt,feeling:row.feeling_at_time,
        follow_up_interest:row.follow_up_interest}),row.source_hash,'current',{source_id:row.source_id});
    const previous=self.previous_action;
    if(previous?.item?.agenda_id)add('previous_action','nai',JSON.stringify({kind:previous.item.action_kind,
      status:previous.item.status,result:previous.last_result}),previous.item.updated_at,'current',
      {source_id:`agenda:${previous.item.agenda_id}:${previous.item.updated_at}`});
    // Previous personal-task outcomes belong to the owner-only self view on
    // both the result turn and the next mood wake. Ordinary task results never
    // reach this branch because selfBound requires the internal result flag.
    {
      const safeToken=value=>typeof value==='string'&&/^[A-Za-z0-9_.-]{1,80}$/.test(value)?value:null;
      const safeLine=(value,max=300)=>typeof value==='string'&&value.length>0&&!/[\u0000-\u001f\u007f]/u.test(value)
        ?Array.from(value).slice(0,max).join(''):null;
      const validUuid=value=>typeof value==='string'&&/^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/i.test(value);
      const activityKinds=new Set(['continue_question','curiosity','explore','draw','rest','wait']);
      const task=(Array.isArray(self.personal_tasks)?self.personal_tasks:[]).slice(0,3).find(row=>row&&validUuid(row.task_id)
        &&typeof row.event_id==='string'&&/^mood-dice:[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/i.test(row.event_id)
        &&(typeof row.result_hash==='string'&&/^[a-f0-9]{64}$/.test(row.result_hash)||safeToken(row.status)));
      if(task){
        const result={};
        const resultSource=task.result&&typeof task.result==='object'?task.result:{};
        for(const key of ['finding','source_fact_excerpt','feeling','follow_up_interest']){
          const value=safeLine(resultSource[key],48);
          if(value)result[key]=value;
        }
        for(const key of ['result_verified','question_progress'])
          if(typeof resultSource[key]==='boolean')result[key]=resultSource[key];
        const next=task.next_activity&&typeof task.next_activity==='object'?task.next_activity:null;
        const nextActivity=next&&activityKinds.has(next.kind)&&safeLine(next.focus,80)&&safeLine(next.reason,80)
          &&typeof next.recorded_at==='string'&&!Number.isNaN(Date.parse(next.recorded_at))
          &&typeof next.source_hash==='string'&&/^[a-f0-9]{64}$/.test(next.source_hash)
          ?{kind:next.kind,focus:next.focus,reason:next.reason}:null;
        // Brain evidence has a 320-character ceiling. Keep the result JSON
        // valid and preserve provenance in source_id instead of embedding the
        // task UUID and hash a second time in the summary text.
        const compactResult={
          ...(safeToken(resultSource.status)?{status:resultSource.status}:{}),
          ...Object.fromEntries(['finding','source_fact_excerpt','feeling','follow_up_interest'].flatMap(key=>result[key]?[[key,result[key]]]:[])),
          ...(typeof resultSource.result_verified==='boolean'?{result_verified:resultSource.result_verified}:{})};
        const body={status:safeToken(task.status),
          ...(Object.keys(compactResult).length?{result:compactResult}:{}),...(nextActivity?{next_activity:nextActivity}:{})};
        let encoded=JSON.stringify(body);
        while(encoded.length>300){
          const strings=[];
          const visit=(object,path=[])=>{for(const [key,value] of Object.entries(object??{})){
            if(typeof value==='string'&&!['status','kind'].includes(key)&&value.length>8)strings.push({object,key,value});
            else if(value&&typeof value==='object')visit(value,[...path,key]);
          }};
          visit(body);
          const longest=strings.sort((a,b)=>b.value.length-a.value.length)[0];
          if(!longest)break;
          const remove=Math.max(1,Math.ceil((encoded.length-300)/Math.max(1,strings.length)));
          longest.object[longest.key]=Array.from(longest.value).slice(0,Math.max(8,longest.value.length-remove)).join('');
          encoded=JSON.stringify(body);
        }
        const revision=typeof task.result_hash==='string'&&/^[a-f0-9]{64}$/.test(task.result_hash)?task.result_hash:body.status;
        add('previous_action','nai',encoded,revision,'current',
          {source_id:`personal-task:${task.task_id}:${revision}`});
      }
    }
  }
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
