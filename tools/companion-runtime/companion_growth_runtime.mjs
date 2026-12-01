import path from 'node:path';
import {createHash} from 'node:crypto';
import {createGrowthEpisodes,growthEnabled} from './companion_growth_episodes.mjs';
import {runInternalModelJson} from './companion_internal_model.mjs';

const reflection=path.join(import.meta.dirname,'companion_growth_reflection.py');
const store=path.join(import.meta.dirname,'companion_growth_bridge.py');

const sha256=value=>createHash('sha256').update(value,'utf8').digest('hex');
function messageIdFromKey(key){
  if(typeof key!=='string'||! /^[pn][0-9a-z]+$/.test(key))return null;
  const magnitude=Number.parseInt(key.slice(1),36);
  if(!Number.isSafeInteger(magnitude))return null;
  return key[0]==='n'?-magnitude:magnitude;
}

function canonicalJson(value){
  if(Array.isArray(value))return `[${value.map(canonicalJson).join(',')}]`;
  if(value&&typeof value==='object')return `{${Object.keys(value).sort().map(key=>`${JSON.stringify(key)}:${canonicalJson(value[key])}`).join(',')}}`;
  return JSON.stringify(value);
}

/**
 * Resolve only exact, scope-bound chat originals. The outbox is preferred while
 * queued; after it is consumed, the accepted ledger's source digest and the
 * accepted input hash provide the same verified original without replaying or
 * trusting the shortened episode projection.
 */
export function readGrowthOriginals({db,scope,sources}){
  if(!db||!scope||!Array.isArray(sources))return [];
  const scopeKey=JSON.stringify(scope);
  const episodeScope=`${scope.kind}:${scope.sessionId}:${scope.conversationId}:${scope.botId}`;
  const hasTable=name=>db.prepare("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?").get(name)!==undefined;
  const readOutbox=hasTable('experience_outbox')
    ?db.prepare('SELECT payload FROM experience_outbox WHERE scope_key=? AND event_id=?'):null;
  const canReadCanonical=scope.kind==='private'&&hasTable('accepted_events')&&hasTable('conversation_records');
  const idsForHash=canReadCanonical?db.prepare('SELECT key,input_sha256 FROM accepted_events WHERE input_sha256=?'):null;
  const readCanonical=canReadCanonical?db.prepare(`SELECT content,sender_id,source_at FROM conversation_records
    WHERE scope_key=? AND source_id=? AND source_digest=? AND role='user'`):null;
  const result=[];
  for(const source of sources){
    if(!source||typeof source.event_id!=='string'||typeof source.source_hash!=='string')continue;
    try{
      const queued=readOutbox?.get(scopeKey,source.event_id);
      if(queued){
        const payload=JSON.parse(queued.payload);
        if(payload?.event_id===source.event_id&&payload?.source_hash===source.source_hash)result.push(payload);
        continue;
      }
      if(!canReadCanonical||source.event_kind!=='chat'||!['accepted','silent','unknown','refused'].includes(source.outcome))continue;
      const eventIdMatch=/^chat:(-?(?:0|[1-9]\d*))$/u.exec(source.event_id);
      if(!eventIdMatch)continue;
      const numericId=Number(eventIdMatch[1]);
      if(!Number.isSafeInteger(numericId)||source.event_id!==`chat:${numericId}`)continue;
      for(const accepted of idsForHash.all(source.source_hash)){
        if(accepted.input_sha256!==source.source_hash||messageIdFromKey(accepted.key)!==numericId)continue;
        const expected=sha256(`${episodeScope}\0${accepted.key}\0${source.source_hash}`);
        const original=readCanonical.get(episodeScope,accepted.key,expected);
        if(!original||typeof original.content!=='string'||!original.content.trim()
            ||String(original.sender_id)!==String(source.actor_id)||original.source_at!==source.occurred_at
            ||typeof source.facts!=='string'||!source.facts||!original.content.startsWith(source.facts))continue;
        result.push({event_id:source.event_id,source_hash:source.source_hash,occurred_at:original.source_at,
          actor_id:String(original.sender_id),event_kind:'chat',facts:original.content,outcome:source.outcome});
        break;
      }
    }catch{}
  }
  return result;
}

export function createGrowthRuntime({db,root,scope,clock,python,reflect,applyMood}){
  const run=(operation,payload)=>runInternalModelJson(python,store,{root,scope,operation,payload},operation==='outcome'?60000:15000);
  const scopeKey=JSON.stringify(scope);
  const initialized=()=>{
    try{return db.prepare("SELECT 1 FROM sqlite_master WHERE type='table' AND name='experience_outbox'").get()!==undefined;}
    catch{return false;}
  };
  const originals=sources=>readGrowthOriginals({db,scope,sources});
  const episodes=createGrowthEpisodes({db,root,scope,clock,
    reflect:reflect??(input=>runInternalModelJson(python,reflection,input,60000)),
    applyMood:(...args)=>applyMood?.(...args),
    verifySources:async sources=>(await run('verify',{sources,originals:originals(sources)})).status==='ok',
    persist:payload=>run('propose',payload),runBridge:run});
  let observationReady=false;
  function ensureObservations(){
    if(observationReady)return;
    db.exec(`CREATE TABLE IF NOT EXISTS companion_growth_observations (
    scope_key TEXT NOT NULL, event_id TEXT NOT NULL, payload TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'pending',
    PRIMARY KEY(scope_key,event_id));`);
    observationReady=true;
  }
  let draining=null;
  let nextMaintenance=0;
  let nextObservation=0;
  async function context(query,speaker,requestId){
    if(!growthEnabled(root)||typeof query!=='string'||!query.trim())return {items:[],withdrawn:false};
    const result=await run('context',{query:typeof query==='string'?query.slice(0,500):'',speaker:String(speaker??''),requestId});
    return {items:Array.isArray(result?.items)?result.items.slice(0,3):[],withdrawn:result?.withdrawn===true};
  }
  function acceptedReplies(job,key,episodeScope){
    if(job.status!=='accepted'||job.turn_closed!==true||typeof job.agent_run_id!=='string')return [];
    const actions=new Map((job.actor_actions??[]).filter(row=>row.kind==='reply'&&row.status==='accepted').map(row=>[row.action_id,row.receipt_id]));
    const replies=db.prepare(`SELECT source_id,content,receipt_json FROM conversation_records
      WHERE scope_key=? AND role='assistant' AND instr(source_id,?)=1`).all(episodeScope,`reply:${key}:`);
    return replies.flatMap(row=>{
      const action=row.source_id.slice(`reply:${key}:`.length);
      try{const receipt=JSON.parse(row.receipt_json);
        if(actions.has(action)&&receipt.status==='accepted'&&typeof receipt.receiptId==='string'
          &&(!actions.get(action)||String(actions.get(action))===receipt.receiptId))
          return [{run_id:job.agent_run_id,turn_id:key,receipt_id:receipt.receiptId,content:row.content.slice(0,2400)}];
      }catch{}return [];
    }).slice(0,3);
  }
  function acceptedBrainDecisions(job,key,event,episodeScope){
    if(!job||job.actor_protocol!==2||job.turn_closed!==true||job.agent_task_ref!==key
        ||!['accepted','silent'].includes(job.status)||typeof job.agent_run_id!=='string'||!job.agent_run_id
        ||job.input_sha256!==event?.source_hash)return [];
    const actions=Array.isArray(job.actor_actions)?job.actor_actions.filter(row=>
      row&&((row.kind==='reply'&&row.status==='accepted')||(row.kind==='close'&&row.status==='silent'))):[];
    if(!actions.length)return [];
    const hasBrain=db.prepare("SELECT 1 FROM sqlite_master WHERE type='table' AND name='nai_brain_outcomes'").get();
    const hasVisible=db.prepare("SELECT 1 FROM sqlite_master WHERE type='table' AND name='visible_agent_actions'").get();
    if(!hasBrain||!hasVisible)return [];
    const readBrain=db.prepare(`SELECT decision_json,action,outcome_json,payload_sha256 FROM nai_brain_outcomes
      WHERE channel=? AND session_id=? AND conversation_id=? AND action_id=?`);
    const readVisible=db.prepare(`SELECT route,task_ref,source,run_id,kind,status,turn_closed FROM visible_agent_actions
      WHERE task_ref=? AND run_id=? AND action_id=?`);
    const channel=scope.kind==='private'?'private':'group';
    const result=[];
    for(const action of actions){
      if(typeof action.action_id!=='string'||!/^act_[a-f0-9]{64}$/.test(action.action_id))continue;
      const visible=readVisible.get(key,job.agent_run_id,action.action_id);
      const expectedAction=action.kind==='reply'?'reply':'silent';
      const expectedStatus=action.status;
      const expectedSource=scope.kind==='private'?'qq_private':'qq_group';
      if(!visible||visible.task_ref!==key||visible.run_id!==job.agent_run_id||visible.source!==expectedSource
          ||visible.kind!==action.kind||visible.status!==expectedStatus||Number(visible.turn_closed)!==1)continue;
      const row=readBrain.get(channel,scope.sessionId,scope.conversationId,action.action_id);
      if(!row||row.action!==expectedAction)continue;
      try{
        const decision=JSON.parse(row.decision_json),outcome=JSON.parse(row.outcome_json);
        const canonicalScope={channel,session_id:scope.sessionId,conversation_id:scope.conversationId};
        const digest=sha256(canonicalJson([canonicalScope,canonicalJson(decision),row.action,canonicalJson(outcome)]));
        if(digest!==row.payload_sha256||!Array.isArray(decision.basis_source_ids)||!decision.basis_source_ids.includes(key)
            ||!['reply','silent'].includes(decision.choice)||!['willing','reluctant','unwilling','undecided'].includes(decision.willingness)
            ||outcome.status!==expectedStatus)continue;
        result.push({attention:decision.attention,stance:decision.stance,choice:decision.choice,willingness:decision.willingness});
      }catch{}
    }
    return result.slice(0,3);
  }
  function observeChat(event,job,key,episodeScope){
    if(!event||!growthEnabled(root))return;
    const accepted_replies=acceptedReplies(job,key,episodeScope);
    const reply=accepted_replies.map(row=>row.content).join("\n").slice(0,2400);
    const decisions=acceptedBrainDecisions(job,key,event,episodeScope);
    episodes.stage(event,null,reply,decisions);
    const relevant=Array.isArray(job.growth_context_assembled)?job.growth_context_assembled.slice(0,3):[];
    if(!relevant.length&&!['accepted','silent'].includes(event.outcome))return;
    ensureObservations();
    db.prepare(`INSERT OR IGNORE INTO companion_growth_observations(scope_key,event_id,payload)
      VALUES (?,?,?)`).run(scopeKey,event.event_id,JSON.stringify({event,request_id:key,relevant,acceptedReply:reply,accepted_replies}));
  }
  function drain({includeMaintenance=true}={}){
    if(!growthEnabled(root)||draining)return draining;
    if(includeMaintenance&&clock()<nextObservation)return null;
    ensureObservations();
    const row=db.prepare(`SELECT event_id,payload,attempts FROM companion_growth_observations
      WHERE scope_key=? AND status='pending' ORDER BY rowid LIMIT 1`).get(scopeKey);
    if(!row){
      if(!includeMaintenance)return null;
      const now=clock();
      if(now<nextMaintenance||!initialized())return null;
      nextMaintenance=now+6*60*60_000;
      const day=now+8*60*60_000;
      const date=new Date(day);
      const week=new Date(day-(date.getUTCDay()+6)%7*86400_000).toISOString().slice(0,10);
      draining=run('maintain',{week}).catch(()=>{}).finally(()=>{draining=null;});
      return draining;
    }
    const payload=JSON.parse(row.payload);
    draining=(async()=>{
      if(payload.relevant?.length){const assembly=await run('usage_context',{refs:payload.relevant.map(({candidate_id,revision})=>({candidate_id,revision})),requestId:payload.relevant[0].request_id});if(assembly?.status!=='ok')return assembly;}
      return run('outcome',{...payload,originals:originals([payload.event])});
    })().then(result=>{
      const attempts=row.attempts+1;
      const status=result.status==='ok'?'settled':attempts>=3?'unavailable':'pending';
      if(status==='pending')nextObservation=clock()+5000;
      db.prepare(`UPDATE companion_growth_observations SET status=?,attempts=?,payload=CASE WHEN ?='pending' THEN payload ELSE '{}' END
        WHERE scope_key=? AND event_id=?`).run(status,attempts,status,scopeKey,row.event_id);
    }).catch(()=>{}).finally(()=>{draining=null;});
    return draining;
  }
  async function finish(){
    if(draining)await draining;
    if(drain({includeMaintenance:false}))await draining;
  }
  return {...episodes,context,observeChat,drain,busy:()=>draining!==null,finish};
}

export function combineInternalTurns(...providers){
  const active=providers.filter(Boolean);
  const handler=row=>active.find(item=>item.accepts(row.kind));
  return {accepts:kind=>active.some(item=>item.accepts(kind)),pending:()=>active.flatMap(item=>item.pending()),
    published:event=>handler(event).published(event),
    execute:row=>handler(row).execute(row),interrupted:row=>handler(row).interrupted(row),
    busy:()=>active.some(item=>item.busy?.()),finish:()=>Promise.allSettled(active.map(item=>item.finish?.()))};
}
