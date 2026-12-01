import fs from 'node:fs';
import path from 'node:path';
import {DatabaseSync} from 'node:sqlite';
import {createCompanionDailyMood} from './companion_daily_mood.mjs';
import {readAppearanceSelection, personaAppearanceRoot} from './companion_appearance_context.mjs';
import {diaryDueAt} from './companion_diary.mjs';

export function dailyMoodEnabled(profile) {
  try {
    const file=path.join(profile,'daily-mood.json');
    return fs.realpathSync(file)===file&&JSON.parse(fs.readFileSync(file,'utf8')).enabled===true;
  }catch{return false;}
}

export function conversationMoodWriter(db,profile,clock){
  let ownerMood;
  return input=>{
    if(!dailyMoodEnabled(profile))return null;
    ownerMood??=createCompanionDailyMood({db,personaId:'nai',now:()=>new Date(clock())});
    const at=new Date(clock());
    // Whichever scoped event first reaches the active date initializes its one
    // shared day. prepareDay also queues the owner's one rule-generation event.
    ownerMood.prepareDay({now:at});
    return ownerMood.applyConversation({...input,now:at});
  };
}

export function currentDailyMood(root, now=Date.now()){
  const parent=path.dirname(root);
  const profile=['private-routes','group-routes'].includes(path.basename(parent))?path.dirname(parent):root;
  if(!dailyMoodEnabled(profile))return null;
  const dbPath=path.join(profile,'qq-worker-state','companion-events.sqlite');
  let db;
  try{
    if(fs.realpathSync(dbPath)!==dbPath)return null;
    const date=new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit'}).format(now);
    db=new DatabaseSync(dbPath,{readOnly:true});
    db.exec('PRAGMA busy_timeout=200');
    const row=db.prepare("SELECT local_date,card_id,current_mood,version FROM companion_daily_mood WHERE persona_id='nai' AND local_date=?").get(date);
    return row??null;
  }catch{return null;}finally{db?.close();}
}


export function createOwnerInternalTurns({db,profile,clock,generateRules,wake,recognize,interruptRecognition,publishResult=()=>{},timeZone='Asia/Shanghai',randomInt,minEventCreatedAt=null,diaryEnabled=()=>false,diaryDay=null}) {
  let daily=null,nextSlot=null;
  let diaryPublishedDay=null;
  const running=new Set();
  db.exec(`CREATE TABLE IF NOT EXISTS companion_appearance_tasks (
    task_id TEXT PRIMARY KEY,asset_id TEXT NOT NULL,version INTEGER NOT NULL,request_id TEXT NOT NULL,
    plugin_id TEXT NOT NULL DEFAULT 'nai-vision',plugin_version TEXT NOT NULL DEFAULT '1',
    status TEXT NOT NULL,result TEXT,published INTEGER DEFAULT 0)`);
  const rowFor=db.prepare('SELECT * FROM companion_appearance_tasks WHERE task_id=?');
  const finishAppearance=db.prepare("UPDATE companion_appearance_tasks SET status='ready',result=? WHERE task_id=? AND status='started'");
  const mood=()=>daily??=createCompanionDailyMood({db,personaId:'nai',timeZone,now:()=>new Date(clock()),...(randomInt?{randomInt}:{})});
  const diaryIsEnabled=()=>{
    try{return typeof diaryDay==='function'&&typeof diaryEnabled==='function'&&diaryEnabled()===true;}
    catch{return false;}
  };
  function dueDiaryEvent(at=clock()){
    if(!diaryIsEnabled())return null;
    const slot=Math.floor(at/600000)*600000;
    const parts=new Intl.DateTimeFormat('en-GB',{timeZone,year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hourCycle:'h23'})
      .formatToParts(new Date(slot));
    const fields=Object.fromEntries(parts.filter(part=>part.type!=='literal').map(part=>[part.type,part.value]));
    if(fields.hour!=='23'||fields.minute!=='50')return null;
    const localDate=`${fields.year}-${fields.month}-${fields.day}`;
    return {eventId:`diary-daily:nai:${localDate}`,kind:'diary_daily',sourceRef:localDate,
      dueAt:diaryDueAt(localDate,timeZone)};
  }
  const isMood=kind=>kind==='mood_daily'||kind==='mood_wake';
  const appearEvent=state=>`appearance:${state.version}:${state.recognition.request_id}`;
  const currentAppearance=()=>{
    const state=readAppearanceSelection(profile);
    return state?.recognition?.status==='pending'&&/^[a-f0-9]{32}$/.test(state.recognition.request_id??'')?state:null;
  };
  for(const task of db.prepare("SELECT * FROM companion_appearance_tasks WHERE status='started'").all()){
    const state=readAppearanceSelection(profile),status=state?.recognition?.status;
    const matches=state?.version===task.version&&state.current_asset_id===task.asset_id&&state.recognition?.request_id===task.request_id;
    if(matches&&status==='pending')interruptRecognition?.(profile,state,task.task_id);
    finishAppearance.run(matches&&status!=='pending'?status:matches?'recognition_interrupted':'appearance_replaced',task.task_id);
  }
  function tick(){
    const now=clock();
    if(!dailyMoodEnabled(profile))return {rulesStatus:null,nextSlot:null};
    const {state}=mood().prepareDay({now:new Date(now)});
    nextSlot??=Math.floor(now/600000+1)*600000;
    if(!['complete','fallback'].includes(state?.rulesStatus))
      return {rulesStatus:state?.rulesStatus??null,nextSlot:null};
    if(now<nextSlot)return {rulesStatus:state.rulesStatus,nextSlot};
    const slot=Math.floor(now/600000)*600000;
    nextSlot=slot+600000;
    mood().rollSlot({localDate:state.localDate,slotId:String(slot),slotStart:new Date(slot).toISOString()});
    return {rulesStatus:state.rulesStatus,nextSlot};
  }
  function pending(){
    const events=dailyMoodEnabled(profile)?mood().readPendingEvents(10,
      minEventCreatedAt===null?{}:{minWakeCreatedAt:new Date(minEventCreatedAt).toISOString()})
      .filter(event=>event.kind!=='mood_wake'||event.payload.wake===true):[];
    const diaryEvent=dueDiaryEvent();
    if(diaryEvent&&diaryEvent.sourceRef!==diaryPublishedDay)events.push(diaryEvent);
    const appearance=currentAppearance();
    if(appearance&&!rowFor.get(appearEvent(appearance)))events.push({eventId:appearEvent(appearance),kind:'appearance_recognition',sourceRef:appearance.current_asset_id});
    for(const task of db.prepare("SELECT task_id,asset_id FROM companion_appearance_tasks WHERE status='ready' AND published=0 ORDER BY rowid LIMIT 10").all())
      events.push({eventId:`appearance-result:${task.task_id}`,kind:'appearance_result',sourceRef:task.asset_id,taskId:task.task_id});
    return events;
  }
  function published(event){
    if(isMood(event.kind))mood().markPublished(event.eventId);
    if(event.kind==='diary_daily')diaryPublishedDay=event.sourceRef;
    if(event.kind==='appearance_result')db.prepare('UPDATE companion_appearance_tasks SET published=1 WHERE task_id=?').run(event.taskId);
  }
  async function execute(row){
    if(isMood(row.kind)&&!dailyMoodEnabled(profile))return {executionState:'disabled',sendState:'not_started'};
    if(row.kind==='mood_daily'){
      const claim=mood().beginRule(row.event_id);
      if(!claim.claimed)return {executionState:claim.state?.rulesStatus??'rule_unavailable',sendState:'not_started'};
      const snapshot=claim.snapshot;
      let result;
      try{result=await generateRules({card:{name:snapshot.card.id,baseline:snapshot.card.baseline},
        score:{initial:snapshot.initialMood},budget:{max_points:Number(snapshot.rulesVersion)>=2?5:snapshot.allowedCount}});}catch{}
      const outcome=mood().completeRules(snapshot,result?.points,result?.reason,result?.error_code??!result);
      return {executionState:outcome.state?.rulesStatus??'rule_unavailable',sendState:'not_started'};
    }
    if(row.kind==='mood_wake'){
      const event=mood().getEvent(row.event_id);
      if(!event?.payload?.wake)return {executionState:'dice_not_selected',sendState:'not_started'};
      return await wake(event.payload,mood().getState());
    }
    if(row.kind==='diary_daily'){
      const localDate=row.source_ref;
      if(!diaryIsEnabled())return {state:'cancelled',executionState:'diary_disabled',sendState:'not_started'};
      if(!/^\d{4}-\d{2}-\d{2}$/.test(localDate??'')||row.event_id!==`diary-daily:nai:${localDate}`)
        return {executionState:'diary_failed',sendState:'not_started'};
      try{
        const result=await diaryDay({localDate,eventId:row.event_id,dueAt:diaryDueAt(localDate,timeZone)});
        if(result?.status==='disabled')return {state:'cancelled',executionState:'diary_disabled',sendState:'not_started'};
        return result?.status==='completed'&&result.day===localDate
          ?{executionState:'diary_completed',sendState:'not_started'}
          :{executionState:'diary_failed',sendState:'not_started'};
      }catch{return {executionState:'diary_failed',sendState:'not_started'};}
    }
    if(row.kind==='appearance_result'){
      const task=rowFor.get(row.task_id);
      if(!task)return {executionState:'result_unavailable',sendState:'not_started'};
      db.prepare("UPDATE companion_appearance_tasks SET status='consumed' WHERE task_id=? AND status='ready'").run(row.task_id);
      const state=readAppearanceSelection(profile);
      const matches=state?.version===task.version&&state.current_asset_id===task.asset_id&&state.recognition?.request_id===task.request_id;
      return {executionState:matches?task.result:'appearance_replaced',sendState:'not_started'};
    }
    const state=currentAppearance();
    if(!state||appearEvent(state)!==row.event_id)return {state:'cancelled',executionState:'appearance_replaced',sendState:'not_started'};
    const added=db.prepare("INSERT OR IGNORE INTO companion_appearance_tasks(task_id,asset_id,version,request_id,status) VALUES(?,?,?,?,'started')")
      .run(row.event_id,state.current_asset_id,state.version,state.recognition.request_id);
    if(!added.changes)return {executionState:'already_submitted',sendState:'not_started'};
    const task=Promise.resolve().then(()=>recognize({root:personaAppearanceRoot(profile),asset_id:state.current_asset_id,version:state.version,
      request_id:state.recognition.request_id,task_id:row.event_id})).then(result=>{
      finishAppearance.run(result?.status??'recognition_unavailable',row.event_id);
    }).catch(()=>{try{finishAppearance.run('recognition_unavailable',row.event_id);}catch{}}).finally(()=>{
      running.delete(task);
      try{publishResult();}catch{}
    });
    running.add(task);
    return {executionState:'submitted',sendState:'not_started'};
  }
  function interrupted(row){
    if(row.kind==='mood_daily'){
      const result=mood().interruptedRule(row.event_id);
      return {executionState:result.state?.rulesStatus??'interrupted',sendState:'not_started'};
    }
    if(row.kind==='appearance_recognition')return {state:'interrupted',executionState:rowFor.get(row.event_id)?.result??'recognition_interrupted',sendState:'not_started'};
    if(row.kind==='appearance_result')return {executionState:rowFor.get(row.task_id)?.result??'recognition_interrupted',sendState:'not_started'};
    if(row.kind==='diary_daily'){
      const enabled=diaryIsEnabled();
      if(!enabled)diaryPublishedDay=null;
      return {diary_recovery:enabled?'requeue_same_event':'defer_when_disabled',
        executionState:'diary_interrupted',sendState:'not_started'};
    }
    return {state:'interrupted',executionState:'requires_reconciliation',sendState:'unknown'};
  }
  return {tick,pending,published,execute,interrupted,busy:()=>running.size>0,
    finish:()=>Promise.allSettled([...running]),accepts:kind=>isMood(kind)||kind==='appearance_recognition'||kind==='appearance_result'||kind==='diary_daily'};
}
