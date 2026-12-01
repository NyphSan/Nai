/** Bounded source-linked projection for in-turn decisions; no reads or persistence. */
export const BRAIN_SCHEMA_VERSION='nai-brain-context-v1';
export const BRAIN_CHOICES=Object.freeze(['reply','silent','task','continue_learning','stop_learning']);
const WILLINGNESS=new Set(['willing','reluctant','unwilling','undecided']);
const OWNERS=new Set(['nai','master','speaker','shared']);
const TEMPORAL=new Set(['stable','current','commitment']);
const MAX_TEXT=320,MAX_ITEMS=8;
const FAMILY_ORDER=['character','interest','relationship','commitment','mood'];
const FAMILY_KINDS={character:new Set(['character','persona','public_character','role','role_card']),
  interest:new Set(['interest','own_interest','curiosity']),
  relationship:new Set(['relationship','relationship_context','speaker_relationship']),
  commitment:new Set(['commitment','pending_task','unfinished_task','task','promise']),
  mood:new Set(['daily_mood','current_mood','mood'])};
const isObject=value=>value!==null&&typeof value==='object'&&!Array.isArray(value);
function cleanText(value,limit=MAX_TEXT){
  if(typeof value!=='string')return null;
  const clean=value.trim().replace(/\s+/gu,' ');
  return clean?clean.slice(0,limit):null;
}
function sceneScope(scene){
  const channel=scene.channel??scene.kind??scene.conversation_kind;
  const conversation=scene.conversation_id??scene.conversationId??scene.group_id??scene.groupId??scene.peer_id??scene.peerId;
  const session=scene.session_id??scene.sessionId;
  return {...(typeof channel==='string'&&channel?{channel}:{}),
    ...(typeof session==='string'||Number.isSafeInteger(session)?{session_id:String(session)}:{}),
    ...(typeof conversation==='string'||Number.isSafeInteger(conversation)?{conversation_id:String(conversation)}:{})};
}
function matchesScope(row,scope){
  const source=row.scope;
  if(row.visibility==='public'||isObject(source)&&source.visibility==='public')return true;
  if(!isObject(source)||scope.channel===undefined||scope.conversation_id===undefined
      ||source.channel===undefined||source.conversation_id===undefined)return false;
  for(const key of ['channel','conversation_id'])if(String(source[key])!==scope[key])return false;
  if(source.session_id!=null&&scope.session_id!=null&&String(source.session_id)!==scope.session_id)return false;
  return true;
}
function projectSource(row,scope){
  if(!isObject(row))return null;
  const sourceId=row.source_id??row.sourceId??row.id,owner=row.owner,kind=row.kind,temporal=row.temporal;
  if(!(typeof sourceId==='string'||Number.isSafeInteger(sourceId))||!String(sourceId).trim()
      ||!OWNERS.has(owner)||typeof kind!=='string'||!kind.trim()||!TEMPORAL.has(temporal)||!matchesScope(row,scope))return null;
  if(scope.channel==='group'&&row.owner_private===true)return null;
  let text=cleanText(row.text);
  if(scope.channel==='group'&&['mood','daily_mood','current_mood'].includes(kind)){
    const level=row.public_mood_level,localDate=cleanText(row.local_date,24);
    if(!(typeof level==='string'||typeof level==='number')||localDate===null)return null;
    text=`奈的公开当下心情级别：${level}（${localDate}）`;
  }
  if(text===null)return null;
  const sourceScope=isObject(row.scope)?structuredClone(row.scope):{visibility:'public'};
  const result={source_id:String(sourceId),kind:kind.trim().slice(0,64),owner,
    attribution:cleanText(row.attribution,100)??owner,text,temporal,scope:sourceScope};
  if((typeof row.revision==='string'&&row.revision)||(Number.isSafeInteger(row.revision)))result.revision=row.revision;
  return result;
}
function hasValidGroupInbound(scene,scope){
  const rawCurrent=scene.current_source_id;
  if(scope.channel!=='group'||!Array.isArray(scene.messages)
      ||!((typeof rawCurrent==='string'||Number.isSafeInteger(rawCurrent))&&String(rawCurrent).trim()))return false;
  return scene.messages.slice(-8).some(message=>{
    if(!isObject(message)||message.role!=='user')return false;
    const sourceId=message.sourceId??message.source_id??message.id??message.message_id;
    return (typeof sourceId==='string'||Number.isSafeInteger(sourceId))&&String(sourceId)===String(rawCurrent)
      &&cleanText(message.content)!==null;
  });
}
function currentMessages(scene,scope){
  if(!Array.isArray(scene.messages))return [];
  const rows=[];
  const add=(message,kind)=>{
    const sourceId=message.sourceId??message.source_id??message.id??message.message_id;
    const content=cleanText(message.content);
    if(!(typeof sourceId==='string'||Number.isSafeInteger(sourceId))||!String(sourceId).trim()||content===null)return;
    const speaker=message.sender_id??message.senderId;
    rows.push({source_id:String(sourceId),kind,owner:message.role==='user'?'speaker':'nai',
      attribution:speaker==null?message.role:String(speaker),text:content,temporal:'current',scope:{...scope}});
  };
  const rawCurrent=scene.current_source_id;
  const hasCurrentId=(typeof rawCurrent==='string'||Number.isSafeInteger(rawCurrent))&&String(rawCurrent).trim()!=='';
  const messages=scene.messages.slice(-8).filter(message=>isObject(message)&&['user','assistant'].includes(message.role));
  const currentIndex=scope.channel==='group'&&hasCurrentId
    ?messages.findIndex(message=>message.role==='user'&&String(message.sourceId??message.source_id??message.id??message.message_id)===String(rawCurrent)):-1;
  if(scope.channel!=='group'||currentIndex<0){
    for(const message of scene.messages.slice(-2))
      if(isObject(message)&&['user','assistant'].includes(message.role))add(message,'current_message');
    return rows;
  }
  add(messages[currentIndex],'current_message');
  const lastSelfIndex=currentIndex>=0?messages.slice(0,currentIndex).map(message=>message.role).lastIndexOf('assistant'):-1;
  const self=[];
  for(let i=0;i<currentIndex;i++)if(messages[i].role==='assistant')self.push(messages[i]);
  for(const message of self.slice(-2).reverse())add(message,'recent_self_reply');
  const peers=[];
  for(let i=lastSelfIndex+1;i<currentIndex;i++)if(messages[i].role==='user')peers.push(messages[i]);
  for(const message of peers.reverse())add(message,'recent_peer_message');
  return rows;
}
function currentToolEvents(scene,scope){
  if(!Array.isArray(scene.tool_events))return [];
  const rows=[];
  for(const row of scene.tool_events.slice(-2)){
    const sourceId=row?.source_id??row?.sourceId;
    if(!(typeof sourceId==='string'||Number.isSafeInteger(sourceId)))continue;
    let event;try{event=JSON.parse(row.content);}catch{continue;}
    if(!isObject(event)||!['task_result','task_preview_experience','heartbeat','mood_wake'].includes(event.event))continue;
    const result=isObject(event.result)?event.result:{};
    const parts=[`事件 ${event.event}`];
    for(const key of ['task_id','result_id'])if(typeof event[key]==='string')parts.push(`${key} ${event[key].slice(0,96)}`);
    for(const key of ['kind','status','outcome','code','effect_certainty','failure_stage'])
      if(typeof result[key]==='string')parts.push(`${key} ${result[key].slice(0,96)}`);
    for(const key of ['summary','text','role_observation'])if(typeof result[key]==='string'&&result[key].trim())parts.push(`${key} ${result[key].trim().slice(0,120)}`);
    rows.push({source_id:String(sourceId),kind:'task_result',owner:'nai',attribution:'current_tool_event',
      text:parts.join('；').slice(0,320),temporal:'current',scope:{...scope}});
  }
  return rows;
}
function selectEvidence(rows,limit,prioritizeGroupDialogue=false){
  const selected=[],used=new Set();
  if(prioritizeGroupDialogue){
    for(const kind of ['current_message','recent_self_reply']){
      const row=rows.find(item=>!used.has(item.source_id)&&item.kind===kind);
      if(row&&selected.length<limit){selected.push(row);used.add(row.source_id);}
    }
  }
  for(const family of FAMILY_ORDER){
    const row=rows.find(item=>!used.has(item.source_id)&&FAMILY_KINDS[family].has(item.kind));
    if(row&&selected.length<limit){selected.push(row);used.add(row.source_id);}
  }
  if(prioritizeGroupDialogue){
    for(const kind of ['recent_self_reply','recent_peer_message']){
      const row=rows.find(item=>!used.has(item.source_id)&&item.kind===kind);
      if(row&&selected.length<limit){selected.push(row);used.add(row.source_id);}
    }
  }
  for(const row of rows){if(selected.length>=limit)break;if(!used.has(row.source_id)){selected.push(row);used.add(row.source_id);}}
  return selected;
}
export function buildBrainContext(scene,sources=null,contract=null,{maxEvidence=MAX_ITEMS}={}){
  if(!isObject(scene))throw new TypeError('scene_must_be_object');
  if(!Number.isInteger(maxEvidence)||maxEvidence<1||maxEvidence>MAX_ITEMS)throw new TypeError('max_evidence_invalid');
  const scope=sceneScope(scene),brain=isObject(scene.brain_context)?scene.brain_context:{};
  const supplied=sources??brain.evidence??[];
  const candidates=Array.isArray(supplied)?supplied:[];
  const evidence=[],seen=new Set();
  for(const row of [...currentMessages(scene,scope),...currentToolEvents(scene,scope),...candidates.slice(0,maxEvidence*4)]){
    const item=projectSource(row,scope);
    if(!item||seen.has(item.source_id))continue;
    evidence.push(item);seen.add(item.source_id);
  }
  const rawContract=isObject(contract)?contract:(isObject(brain.decision_contract)?brain.decision_contract:{});
  const rawConstraints=isObject(rawContract.constraints)?rawContract.constraints:{};
  const constraints=Object.fromEntries(['mandatory_receipt','explicit_request','urgent','direct_question']
    .map(name=>[name,rawConstraints[name]===true]));
  constraints.self_activity_required=rawConstraints.self_activity_required===true;
  const rawChoices=Array.isArray(rawContract.choices)?rawContract.choices:BRAIN_CHOICES;
  const choices=BRAIN_CHOICES.filter(choice=>rawChoices.includes(choice));
  const result={schema_version:BRAIN_SCHEMA_VERSION,scope,
    ...(cleanText(scene.brain_mode,40)?{brain_mode:cleanText(scene.brain_mode,40)}:{}),
    evidence:selectEvidence(evidence,maxEvidence,hasValidGroupInbound(scene,scope)),
    decision_contract:{choices:choices.length?choices:[...BRAIN_CHOICES],constraints}};
  return result;
}
export function validateBrainDecision(decision,context,action=null){
  const errors=[];
  if(!isObject(context)||context.schema_version!==BRAIN_SCHEMA_VERSION)return {ok:false,errors:['context_invalid'],decision:null};
  if(!isObject(decision))return {ok:false,errors:['decision_invalid'],decision:null};
  const attention=cleanText(decision.attention,160),stance=cleanText(decision.stance,160);
  const {willingness,choice}=decision;
  const activity=decision.self_activity;
  if(attention===null)errors.push('attention_invalid');
  if(stance===null)errors.push('stance_invalid');
  if(!WILLINGNESS.has(willingness))errors.push('willingness_invalid');
  const contract=isObject(context.decision_contract)?context.decision_contract:{};
  const allowed=Array.isArray(contract.choices)?contract.choices:BRAIN_CHOICES;
  if(!BRAIN_CHOICES.includes(choice)||!allowed.includes(choice))errors.push('choice_invalid');
  let refs=decision.basis_source_ids;
  if(!Array.isArray(refs)||refs.length>MAX_ITEMS||refs.some(ref=>typeof ref!=='string'||!ref)){
    errors.push('basis_source_ids_invalid');refs=[];
  }
  const validIds=new Set(Array.isArray(context.evidence)?context.evidence.filter(isObject).map(row=>row.source_id):[]);
  if(refs.some(ref=>!validIds.has(ref)))errors.push('basis_source_unknown');
  if(new Set(refs).size!==refs.length)errors.push('basis_source_duplicate');
  const constraints=isObject(contract.constraints)?contract.constraints:{};
  const activityKinds=new Set(['continue_question','curiosity','explore','draw','rest','wait']);
  if(constraints.self_activity_required===true||activity!==undefined){
    if(!isObject(activity)||Object.keys(activity).sort().join(',')!=='focus,kind,reason'
        ||!activityKinds.has(activity.kind)||typeof activity.focus!=='string'||Array.from(activity.focus.trim()).length>160
        ||typeof activity.reason!=='string'||Array.from(activity.reason.trim()).length>160
        ||/[\u0000-\u001f\u007f]/u.test(activity.focus+activity.reason)
        ||cleanText(activity.focus,160)===null||cleanText(activity.reason,160)===null)
      errors.push('self_activity_invalid');
    else if(constraints.self_activity_required!==true)errors.push('self_activity_not_allowed');
  }
  if(constraints.mandatory_receipt===true&&!['reply','task'].includes(choice))errors.push('mandatory_receipt_suppressed');
  if(['explicit_request','urgent','direct_question'].some(flag=>constraints[flag]===true)
      &&['silent','continue_learning','stop_learning'].includes(choice))errors.push('required_interaction_suppressed');
  if(action!==null){
    const actionMap={reply:['reply'],silent:['silent','close'],task:['task','start_task'],
      continue_learning:['continue_learning','continue','learn'],
      stop_learning:['stop_learning','stop','no_interest','no_new_learning']};
    if(actionMap[choice]&&!actionMap[choice].includes(action))errors.push('choice_action_mismatch');
  }
  const normalized={attention,stance,willingness:WILLINGNESS.has(willingness)?willingness:null,
    choice:BRAIN_CHOICES.includes(choice)?choice:null,basis_source_ids:[...refs],
    ...(isObject(activity)?{self_activity:{kind:activity.kind,focus:cleanText(activity.focus,160),reason:cleanText(activity.reason,160)}}:{})};
  return {ok:errors.length===0,errors,decision:errors.length?null:normalized};
}
