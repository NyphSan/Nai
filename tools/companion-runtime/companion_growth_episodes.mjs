import {createHash} from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import {eligibleChatLearningSources} from './companion_chat_learning.mjs';

const SILENCE_MS=20*60*1000;
const MAX_SOURCES=6;
const openTopics=new Set(['画','图片','记得','称呼','网页','B站','音乐','游戏','奈']);
const explicitCorrection=/(?:记错了|更正一下|以后(?:请)?叫我|不要再叫我|我不是.{1,35}(?:而是|是))/u;
const clearCommitment=/(?:我(?:答应|保证|承诺)|我们(?:约好|约定|说好))/u;
const modelKind={chat:'conversation',explicit_correction:'explicit_correction',commitment:'commitment',tool_result:'tool_result'};
const sourceKind={chat:'conversation',explicit_correction:'correction',commitment:'commitment',tool_result:'tool_result'};

function growthConfig(root){
  const parent=path.dirname(root);
  const profile=['private-routes','group-routes'].includes(path.basename(parent))?path.dirname(parent):root;
  try{
    const file=path.join(profile,'growth.json');
    if(fs.realpathSync(file)!==file)return null;
    const config=JSON.parse(fs.readFileSync(file,'utf8'));
    if(config.enabled!==true)return null;
    return {silenceMs:Number.isInteger(config.silence_minutes)&&config.silence_minutes>=1&&config.silence_minutes<=120
      ?config.silence_minutes*60_000:SILENCE_MS,
      moodStep:Number.isFinite(config.conversation_mood_step)&&config.conversation_mood_step>=0&&config.conversation_mood_step<=1
        ?config.conversation_mood_step:0.2};
  }catch{return null;}
}
export function growthEnabled(root){return growthConfig(root)!==null;}

function topic(facts){return [...openTopics].filter(word=>facts.includes(word));}
function closeReason(previous,event,gap,silenceMs){
  if(gap>=silenceMs)return 'idle';
  if(previous.length>=MAX_SOURCES)return 'bounded';
  if(/^(?:换个话题|另外一件事|说回|先聊别的)/u.test(event.facts))return 'topic_change';
  const before=topic(previous.at(-1).facts),after=topic(event.facts);
  if(previous.length>=2&&before.length&&after.length&&!before.some(key=>after.includes(key)))return 'topic_change';
  return null;
}

// A single lived interaction can matter without becoming a durable preference.
// These fields are supplied by the runtime only after its receipt/source checks.
function hasOwnParticipation(source){
  if(source.outcome==='accepted'&&typeof source.response==='string'&&source.response.trim())return true;
  return ['accepted','silent'].includes(source.outcome)&&Array.isArray(source.decisions)
    &&source.decisions.some(row=>typeof row.attention==='string'&&row.attention.trim()
      &&typeof row.stance==='string'&&row.stance.trim()
      &&['reply','silent'].includes(row.choice)
      &&['willing','reluctant','unwilling','undecided'].includes(row.willingness));
}

export function createGrowthEpisodes({db,root,scope,clock=Date.now,reflect,persist,verifySources=()=>true,applyMood=()=>null,runBridge=null}){
  const key=JSON.stringify(scope);
  let prepared;
  function prepare(){
    if(prepared)return prepared;
    db.exec(`CREATE TABLE IF NOT EXISTS companion_growth_open_episode (
    scope_key TEXT NOT NULL,actor TEXT NOT NULL,source_rows TEXT NOT NULL,start_ms INTEGER NOT NULL,last_ms INTEGER NOT NULL,
    PRIMARY KEY(scope_key,actor));
    CREATE TABLE IF NOT EXISTS companion_growth_episode_events (
    scope_key TEXT NOT NULL,source_id TEXT NOT NULL,source_hash TEXT NOT NULL,source_conflict INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(scope_key,source_id));
    CREATE TABLE IF NOT EXISTS companion_growth_episode_outbox (
    scope_key TEXT NOT NULL,episode_id TEXT NOT NULL,kind TEXT NOT NULL,actor TEXT NOT NULL,source_rows TEXT NOT NULL,
    ended_ms INTEGER NOT NULL,reason TEXT NOT NULL,published INTEGER DEFAULT 0,result TEXT,PRIMARY KEY(scope_key,episode_id));`);
    const allOpen=db.prepare('SELECT * FROM companion_growth_open_episode WHERE scope_key=? ORDER BY last_ms');
    const readOpen=db.prepare('SELECT * FROM companion_growth_open_episode WHERE scope_key=? AND actor=?');
    const saveOpen=db.prepare(`INSERT INTO companion_growth_open_episode(scope_key,actor,source_rows,start_ms,last_ms)
    VALUES(?,?,?,?,?) ON CONFLICT(scope_key,actor) DO UPDATE SET source_rows=excluded.source_rows,start_ms=excluded.start_ms,last_ms=excluded.last_ms`);
    const finishOpen=db.prepare('DELETE FROM companion_growth_open_episode WHERE scope_key=? AND actor=?');
    const readClosed=db.prepare('SELECT * FROM companion_growth_episode_outbox WHERE scope_key=? AND episode_id=?');
    const closeEpisode=db.prepare(`INSERT OR IGNORE INTO companion_growth_episode_outbox(scope_key,episode_id,kind,actor,source_rows,ended_ms,reason)
    VALUES(?,?,?,?,?,?,?)`);
    prepared={allOpen,readOpen,saveOpen,finishOpen,readClosed,closeEpisode};
    return prepared;
  }
  function atomic(work){db.exec('BEGIN IMMEDIATE');try{const result=work();db.exec('COMMIT');return result;}catch(e){db.exec('ROLLBACK');throw e;}}
  function close(row,reason,kind='chat'){
    const sources=JSON.parse(row.source_rows);
    if(kind==='chat'&&sources.length<2&&!sources.some(hasOwnParticipation))return;
    const episodeId='reflection:'+createHash('sha256').update(JSON.stringify([key,sources.map(source=>[source.event_id,source.source_hash])])).digest('hex');
    prepare().closeEpisode.run(key,episodeId,kind,row.actor,row.source_rows,row.last_ms,reason);
  }
  function stage(event,sourcePlugin=null,response='',decisions=[]){
    const config=growthConfig(root);
    if(!event||!config||!['chat','tool_result','exploration'].includes(event.event_kind))return;
    const {event_id,source_hash,occurred_at,actor_id,event_kind}=event;
    if(typeof event_id!=='string'||!/^[a-f0-9]{64}$/.test(source_hash??'')||typeof actor_id!=='string'||
        typeof event.facts!=='string'||!event.facts.trim())return;
    const now=clock(),at=Date.parse(occurred_at);
    if(!Number.isFinite(at))return;
    const {readOpen,saveOpen}=prepare();
    const clean={event_id,source_hash,occurred_at,actor_id,event_kind,
      facts:Array.from(event.facts).slice(0,420).join(''),outcome:event.outcome,
      ...(event_kind==='chat'&&event.outcome==='accepted'&&response.trim()?{response:Array.from(response).slice(0,320).join('')}:{}),
      ...(event_kind==='chat'&&Array.isArray(decisions)&&decisions.length?{decisions:decisions.slice(0,3).map(row=>({
        attention:String(row.attention??'').slice(0,160),stance:String(row.stance??'').slice(0,160),
        choice:String(row.choice??'').slice(0,32),willingness:String(row.willingness??'').slice(0,24)}))}:{}),
      sourcePlugin:sourcePlugin?.id&&sourcePlugin?.version?`${sourcePlugin.id}@${sourcePlugin.version}`:null};
    atomic(()=>{
      if(!db.prepare('INSERT OR IGNORE INTO companion_growth_episode_events(scope_key,source_id,source_hash) VALUES (?,?,?)').run(key,event_id,source_hash).changes){
        db.prepare('UPDATE companion_growth_episode_events SET source_conflict=1 WHERE scope_key=? AND source_id=? AND source_hash<>?').run(key,event_id,source_hash);
        return;
      }
      if(event_kind==='tool_result'||event_kind==='exploration'){
        close({actor:actor_id,source_rows:JSON.stringify([clean]),last_ms:now},'capability_result','tool_result');return;
      }
      const significant=explicitCorrection.test(clean.facts)?'explicit_correction':clearCommitment.test(clean.facts)?'commitment':null;
      if(significant){close({actor:actor_id,source_rows:JSON.stringify([clean]),last_ms:now},significant,significant);return;}
      let prior=readOpen.get(key,actor_id);
      let rows=prior?JSON.parse(prior.source_rows):[];
      const reason=prior?closeReason(rows,clean,now-prior.last_ms,config.silenceMs):null;
      if(reason){close(prior,reason);prior=null;rows=[];}
      rows.push(clean);saveOpen.run(key,actor_id,JSON.stringify(rows),prior?.start_ms??now,now);
    });
  }
  function tick(){
    const config=growthConfig(root);
    if(!config)return;
    const {allOpen,finishOpen}=prepare();
    const now=clock();
    atomic(()=>{for(const row of allOpen.all(key))if(now-row.last_ms>=config.silenceMs){close(row,'idle');finishOpen.run(key,row.actor);}});
  }
  function pending(){
    if(!growthEnabled(root))return [];
    prepare();
    return db.prepare(`SELECT episode_id FROM companion_growth_episode_outbox WHERE scope_key=? AND published=0 ORDER BY ended_ms,rowid LIMIT 10`)
      .all(key).map(row=>({eventId:row.episode_id,kind:'growth_reflection'}));
  }
  function published(event){prepare();db.prepare('UPDATE companion_growth_episode_outbox SET published=1 WHERE scope_key=? AND episode_id=?').run(key,event.eventId);}
  async function bridgeOperation(operation,payload){
    if(typeof runBridge==='function')return runBridge(operation,payload);
    if(typeof globalThis.run==='function')return globalThis.run(operation,payload);
    return null;
  }
  function decodeStoredResult(value){
    if(typeof value==='string'&&value.startsWith('{'))try{
      const parsed=JSON.parse(value);
      if(parsed?.version===1&&typeof parsed.executionState==='string')return parsed;
    }catch{}
    return {version:1,executionState:value};
  }
  async function execute(event){
    const config=growthConfig(root);
    if(!config)return {executionState:'disabled',sendState:'not_started'};
    const row=prepare().readClosed.get(key,event.event_id);
    if(!row||row.result){const stored=decodeStoredResult(row?.result??'source_missing');
      return {executionState:stored.executionState,sendState:'not_started',...(stored.self_changes?{self_changes:stored.self_changes}:{})};}
    const sources=JSON.parse(row.source_rows);
    const modelScope={kind:scope.kind,id:scope.conversationId};
    const conflicted=db.prepare('SELECT source_conflict FROM companion_growth_episode_events WHERE scope_key=? AND source_id=?');
    const conflict=sources.some(source=>conflicted.get(key,source.event_id)?.source_conflict!==0);
    const usable=!conflict&&await verifySources(sources);
    const learningSources=row.kind==='chat'?eligibleChatLearningSources(sources):[];
    let question_context=[],self_context=[];
    if(usable&&row.kind==='chat')try{
      const result=await bridgeOperation('question_context',{});
      if(result?.status==='ok'&&Array.isArray(result.items))question_context=result.items.slice(0,3);
    }catch{}
    if(usable)try{
      const situation=Array.from(sources.map(source=>source.facts).join(' ').trim()).slice(0,500).join('');
      const result=await bridgeOperation('self_context',{situation,speaker_class:null});
      if(result?.status==='ok'&&Array.isArray(result.items))self_context=result.items.slice(0,3);
    }catch{}
    const proposal=usable?await reflect({episode_id:row.episode_id,event_kind:modelKind[row.kind],actor:{id:row.actor},scope:modelScope,
      question_context,self_context,
      ...(row.kind==='chat'?{learning_source_spans:learningSources.flatMap(source=>source.learning_spans.map(span=>({ref:source.event_id,...span})))}:{}),
      sources:sources.map(source=>({ref:source.event_id,source_hash:source.source_hash,kind:sourceKind[row.kind],scope:modelScope,excerpt:source.facts,
        ...(row.kind==='chat'&&source.response?{response:source.response}:{}),
        ...(row.kind==='chat'&&source.decisions?.length?{decisions:source.decisions}:{})}))}):null;
    let result='no_change',selfChangeReceipts=[];
    if(!usable)result=conflict?'source_conflict':'source_unavailable';
    else if(proposal?.status!=='ok')result=proposal?.error_code??'reflection_unavailable';
    else if(proposal.candidates?.length||proposal.questions?.length||proposal.self_changes?.length){
      const saved=await persist({episodeId:row.episode_id,kind:row.kind,actor:row.actor,proposal,sources});
      if(saved?.status!=='ok')result=saved?.error_code??'candidate_unavailable';
      else{
        const questionResults=Array.isArray(saved.questions)?saved.questions:[];
        const questionFailure=proposal.questions?.length&&questionResults.some(item=>!['opened','merged_source','exists','closed'].includes(item?.status));
        const rejectedQuestion=proposal.rejected_questions?.[0];
        const selfResults=Array.isArray(saved.self_changes)?saved.self_changes:[];
        const selfSuccess=selfResults.length===proposal.self_changes?.length
          &&selfResults.every(item=>['created','updated','duplicate'].includes(item?.status));
        const selfFailure=selfResults.find(item=>!['created','updated','duplicate'].includes(item?.status));
        if(proposal.candidates?.length)result=questionFailure?'candidate_proposed_question_unavailable':rejectedQuestion?'candidate_proposed_question_rejected':'candidate_proposed';
        else if(questionFailure)result=`question_unavailable:${questionResults.find(item=>!['opened','merged_source','exists','closed'].includes(item?.status))?.error_code??'store_rejected'}`;
        else if(rejectedQuestion)result=`question_rejected:${rejectedQuestion}`;
        else if(proposal.questions?.length)result=questionResults.some(item=>item.status==='opened'||item.status==='merged_source')?'question_proposed':'question_existing';
        else if(proposal.self_changes?.length)result=selfSuccess?'self_updated':`self_update_unavailable:${selfFailure?.error_code??selfFailure?.status??'receipt_missing'}`;
        if(proposal.self_changes?.length)selfChangeReceipts=selfResults;
      }
    }
    if(usable&&row.kind==='chat'&&proposal?.status==='ok'&&proposal.mood){
      const evidence=proposal.mood.evidence;
      const ownEvidence=Array.isArray(evidence)&&evidence.some(entry=>typeof entry?.quote==='string'&&entry.quote.trim()&&
        sources.some(source=>source.event_id===entry.ref&&source.response?.includes(entry.quote)));
      const verified=ownEvidence&&evidence.length>=2&&evidence.every(entry=>
        typeof entry.quote==='string'&&entry.quote.trim()&&sources.some(source=>source.event_id===entry.ref
          &&source.outcome==='accepted'&&(source.facts.includes(entry.quote)||source.response?.includes(entry.quote))));
      if(verified&&new Set(evidence.map(entry=>entry.ref)).size===evidence.length){
        const mood=applyMood({eventId:row.episode_id,scopeKey:key,sourceRefs:evidence.map(entry=>entry.ref),
          direction:proposal.mood.direction,step:config.moodStep});
        if(result==='no_change'&&mood)result=`mood_${mood.status}`;
      }
    }
    const stored= selfChangeReceipts.length?JSON.stringify({version:1,executionState:result,self_changes:selfChangeReceipts}):result;
    db.prepare("UPDATE companion_growth_episode_outbox SET result=?,source_rows='[]' WHERE scope_key=? AND episode_id=?").run(stored,key,row.episode_id);
    return {executionState:result,sendState:'not_started',...(selfChangeReceipts.length?{self_changes:selfChangeReceipts}:{})};
  }
  function interrupted(row){
    const raw=prepare().readClosed.get(key,row.event_id)?.result??'reflection_interrupted';
    const stored=decodeStoredResult(raw),outcome=stored.executionState;
    db.prepare("UPDATE companion_growth_episode_outbox SET result=?,source_rows='[]' WHERE scope_key=? AND episode_id=?")
      .run(raw,key,row.event_id);
    return {executionState:outcome,sendState:'not_started',...(stored.self_changes?{self_changes:stored.self_changes}:{})};
  }
  return {stage,tick,pending,published,execute,interrupted,accepts:kind=>kind==='growth_reflection'};
}
