const ID = /^[A-Za-z0-9_-]{1,200}$/;
const HASH = /^[a-f0-9]{64}$/;
const MAX_IMAGE_BYTES = 25 * 1024 * 1024;
const UNAVAILABLE = new Set(['unavailable', 'missing', 'corrupt', 'deleted']);
const RETIRED = new Set(['retired', 'superseded', 'obsolete', '淘汰']);
const LATEST = /(?:刚才|上一张|上一版|上张|最新|最近一张|最后一张|刚出的|前一张)/u;

const taskIdOf = item => {
  const id = item?.taskId ?? item?.source_task_id;
  return typeof id === 'string' && ID.test(id) ? id : null;
};
const unavailable = item => item?.available === false || item?.assetStatus === 'unavailable'
  || UNAVAILABLE.has(item?.lifecycle ?? item?.assetStatus ?? item?.status);
const retired = item => item?.retired === true || item?.superseded === true
  || RETIRED.has(item?.lifecycle) || RETIRED.has(item?.versionStatus);

/**
 * Select a same-conversation generated image for an edit. This is a pure
 * metadata resolver: it never reads image bytes or starts a task. The caller
 * must pass the selected candidate through bindDrawingReferences and
 * readDrawingReferences before invoking the native image-generation adapter.
 *
 * Candidates are metadata from the existing scoped task store, newest first
 * where timestamps tie. `fixedBaselineTaskId` takes precedence over recency;
 * explicitTaskId takes precedence over the fixed baseline.
 */
export function resolveDrawingEditRequest({
  utterance = '', candidates = [], fixedBaselineTaskId = null, explicitTaskId = null,
} = {}) {
  const byId = new Map();
  for (const candidate of Array.isArray(candidates) ? candidates : []) {
    const id = taskIdOf(candidate);
    if (id && !byId.has(id)) byId.set(id, candidate);
  }
  const choose = id => {
    const candidate = byId.get(id);
    if (!candidate || unavailable(candidate))
      return { status:'refused', reason:'drawing_reference_unavailable', taskId:id };
    return { status:'selected', intent:'edit', taskId:id, candidate };
  };

  if (explicitTaskId !== null) {
    if (typeof explicitTaskId !== 'string' || !ID.test(explicitTaskId))
      return { status:'refused', reason:'drawing_reference_unavailable' };
    return choose(explicitTaskId);
  }
  const text = typeof utterance === 'string' ? utterance : '';
  const mentioned = [...byId.keys()].filter(id => text.includes(id));
  if (mentioned.length === 1) return choose(mentioned[0]);
  if (mentioned.length > 1)
    return { status:'clarify', reason:'drawing_reference_ambiguous', candidateTaskIds:mentioned };

  if (fixedBaselineTaskId !== null) {
    if (typeof fixedBaselineTaskId !== 'string' || !ID.test(fixedBaselineTaskId))
      return { status:'refused', reason:'drawing_reference_unavailable' };
    return choose(fixedBaselineTaskId);
  }

  const current = [...byId.entries()].filter(([, candidate]) => !unavailable(candidate) && !retired(candidate));
  if (LATEST.test(text) && current.length) {
    const ranked = current.map(([id, candidate]) => ({
      id, time:String(candidate.createdAt ?? candidate.created_at ?? ''),
    })).sort((a,b) => b.time.localeCompare(a.time));
    if (ranked.length > 1 && ranked[0].time === ranked[1].time)
      return { status:'clarify', reason:'drawing_reference_ambiguous',
        candidateTaskIds:ranked.filter(item => item.time === ranked[0].time).map(item => item.id) };
    return choose(ranked[0].id);
  }
  if (current.length === 1) return choose(current[0][0]);
  if (current.length > 1)
    return { status:'clarify', reason:'drawing_reference_ambiguous', candidateTaskIds:current.map(([id]) => id) };
  return { status:'refused', reason:byId.size ? 'drawing_reference_unavailable' : 'drawing_reference_missing' };
}
import { listTaskFiles } from './companion_task_files.mjs';
import { createHash } from 'node:crypto';


function routeKey(scope, requesterId) {
  if (!scope || scope.kind !== 'private' || scope.enabled !== true || scope.paused !== false
      || scope.authorized !== true || typeof scope.sessionId !== 'string' || !scope.sessionId
      || typeof scope.botId !== 'string' || !/^[1-9]\d*$/.test(scope.botId)
      || typeof requesterId !== 'string' || !/^[1-9]\d*$/.test(requesterId))
    throw new TypeError('drawing_edit_scope_invalid');
  const conversationId = String(scope.conversationId ?? scope.peerId ?? '').trim();
  if (!/^[1-9]\d*$/.test(conversationId)) throw new TypeError('drawing_edit_scope_invalid');
  return { sessionId:scope.sessionId, kind:'private', conversationId, botId:scope.botId, requesterId };
}

function ensureTables(db) {
  db.exec(`CREATE TABLE IF NOT EXISTS companion_drawing_edit_state (
    session_id TEXT NOT NULL, conversation_kind TEXT NOT NULL, conversation_id TEXT NOT NULL,
    bot_id TEXT NOT NULL, requester_id TEXT NOT NULL, baseline_task_id TEXT,
    baseline_source_message_id TEXT, baseline_feature TEXT NOT NULL DEFAULT 'image',
    revision INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
    PRIMARY KEY(session_id,conversation_kind,conversation_id,bot_id,requester_id)
  );
  CREATE TABLE IF NOT EXISTS companion_drawing_edit_versions (
    session_id TEXT NOT NULL, conversation_kind TEXT NOT NULL, conversation_id TEXT NOT NULL,
    bot_id TEXT NOT NULL, requester_id TEXT NOT NULL, task_id TEXT NOT NULL,
    source_message_id TEXT NOT NULL, retired INTEGER NOT NULL CHECK(retired IN (0,1)),
    revision INTEGER NOT NULL DEFAULT 1, updated_at TEXT NOT NULL,
    PRIMARY KEY(session_id,conversation_kind,conversation_id,bot_id,requester_id,task_id)
  );`);
  const columns=new Set(db.prepare('PRAGMA table_info(companion_drawing_edit_state)').all().map(row=>row.name));
  if(!columns.has('baseline_feature'))db.exec("ALTER TABLE companion_drawing_edit_state ADD COLUMN baseline_feature TEXT NOT NULL DEFAULT 'image'");
}

function assertStore(store) {
  if (!store?.db || typeof store.db.prepare !== 'function') throw new TypeError('drawing_edit_store_invalid');
}

function taskEvidence({ store, scope, requesterId, taskId, sourceMessageId = null }) {
  assertStore(store);
  if (typeof taskId !== 'string' || !ID.test(taskId)) throw new TypeError('drawing_edit_task_id_invalid');
  const key=routeKey(scope,requesterId);
  let row;
  try { row=store.db.prepare('SELECT * FROM deferred_tasks WHERE task_id=?').get(taskId); }
  catch { throw new Error('drawing_edit_task_unavailable'); }
  if (!row || row.session_id!==key.sessionId || row.conversation_kind!=='private'
      || row.conversation_id!==key.conversationId || row.bot_id!==key.botId
      || !['ready','delivered'].includes(row.status))
    throw new Error('drawing_edit_task_unavailable');
  let input,descriptor;
  try { input=JSON.parse(row.input_json);descriptor=JSON.parse(row.result_json); }
  catch { throw new Error('drawing_edit_task_unavailable'); }
  if (input?.capability!=='drawing' || String(input?.sourceSenderId??'')!==requesterId
      || !['string','number'].includes(typeof input?.sourceMessageId)
      || sourceMessageId!==null&&String(input.sourceMessageId)!==String(sourceMessageId))
    throw new Error('drawing_edit_task_unavailable');
  const relative=String(descriptor?.path??'').replaceAll('\\','/');
  const expected=new RegExp(`^image-artifacts/${taskId}/artifact\\.(?:png|jpg|jpeg)$`);
  if (descriptor?.kind!=='file'||!expected.test(relative)||!row.result_id||!row.result_hash)
    throw new Error('drawing_edit_task_unavailable');
  let result;
  try { result=store.readResult(taskId,{scope}); } catch { throw new Error('drawing_edit_task_unavailable'); }
  if (!result||result.kind!=='file'||!Buffer.isBuffer(result.data)) throw new Error('drawing_edit_task_unavailable');
  const sha256=createHash('sha256').update(result.data).digest('hex');
  const extension=relative.split('.').at(-1);
  if (!result.data.length||result.data.length>MAX_IMAGE_BYTES||!HASH.test(sha256)
      ||sha256!==row.result_hash||sha256!==descriptor.sha256||result.data.length!==descriptor.bytes
      ||result.mediaType!==descriptor.mediaType||descriptor.mediaType!==(extension==='png'?'image/png':'image/jpeg'))
    throw new Error('drawing_edit_task_unavailable');
  return {status:'ok',taskId,taskRef:input.sourceTaskRef??row.request_id,
    sourceSenderId:input.sourceSenderId,sourceMessageId:String(input.sourceMessageId),resultId:row.result_id,
    sha256,bytes:result.data.length,mediaType:result.mediaType,extension,createdAt:row.created_at};
}

const selectState = (db, key) => db.prepare(`SELECT baseline_task_id,baseline_source_message_id,baseline_feature,revision,updated_at
  FROM companion_drawing_edit_state WHERE session_id=? AND conversation_kind=? AND conversation_id=? AND bot_id=? AND requester_id=?`)
  .get(key.sessionId,key.kind,key.conversationId,key.botId,key.requesterId) ?? null;

function currentVersionRows(db,key) {
  return db.prepare(`SELECT task_id,source_message_id,retired,revision,updated_at FROM companion_drawing_edit_versions
    WHERE session_id=? AND conversation_kind=? AND conversation_id=? AND bot_id=? AND requester_id=?`)
    .all(key.sessionId,key.kind,key.conversationId,key.botId,key.requesterId);
}

function upsertState(db,key,baselineTaskId,sourceMessageId,baselineFeature,priorRevision) {
  const revision=(priorRevision??0)+1, now=new Date().toISOString();
  db.prepare(`INSERT INTO companion_drawing_edit_state
    (session_id,conversation_kind,conversation_id,bot_id,requester_id,baseline_task_id,baseline_source_message_id,baseline_feature,revision,updated_at)
    VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(session_id,conversation_kind,conversation_id,bot_id,requester_id)
    DO UPDATE SET baseline_task_id=excluded.baseline_task_id,baseline_source_message_id=excluded.baseline_source_message_id,
      baseline_feature=excluded.baseline_feature,revision=excluded.revision,updated_at=excluded.updated_at`)
    .run(key.sessionId,key.kind,key.conversationId,key.botId,key.requesterId,baselineTaskId,sourceMessageId,baselineFeature,revision,now);
  return revision;
}

// Returns only a baseline that still resolves to a same-route, same-sender
// immutable result. A stale pointer is surfaced as unavailable; there is no
// silent fallback to a different recent image.
export function getDrawingEditState({ store, scope, requesterId } = {}) {
  assertStore(store);
  const key=routeKey(scope,requesterId);
  const listed=listTaskFiles({store,scope,requesterId,limit:1});
  if (listed.status !== 'ok') return { status:'unavailable', reason:listed.code ?? 'task_list_unavailable' };
  const db=store.db;ensureTables(db);
  const state=selectState(db,key);
  const versions=currentVersionRows(db,key).map(row=>({taskId:row.task_id,sourceMessageId:row.source_message_id,
    retired:row.retired===1,revision:row.revision,updatedAt:row.updated_at}));
  if (!state?.baseline_task_id) return { status:'ok',baseline:null,revision:state?.revision??0,versions };
  try {
    const evidence=taskEvidence({store,scope,requesterId,taskId:state.baseline_task_id,
      sourceMessageId:state.baseline_source_message_id});
    return { status:'ok',baseline:{taskId:state.baseline_task_id,sourceMessageId:state.baseline_source_message_id,
      feature:state.baseline_feature??'image',
      sha256:evidence.sha256,bytes:evidence.bytes,mediaType:evidence.mediaType},revision:state.revision,versions };
  } catch {
    return { status:'unavailable',reason:'drawing_baseline_unavailable',
      baseline:{taskId:state.baseline_task_id,sourceMessageId:state.baseline_source_message_id,
        feature:state.baseline_feature??'image'},revision:state.revision,versions };
  }
}

// sourceMessageId is mandatory at mutation time so an event replay cannot pin
// a different task that happens to reuse caller-provided display text.
export function setDrawingBaseline({ store, scope, requesterId, taskId, sourceMessageId, feature='image' } = {}) {
  const key=routeKey(scope,requesterId);
  if (sourceMessageId === undefined || sourceMessageId === null || !String(sourceMessageId).trim())
    throw new TypeError('drawing_edit_source_message_required');
  if(!['image','face'].includes(feature))throw new TypeError('drawing_edit_feature_invalid');
  const evidence=taskEvidence({store,scope,requesterId,taskId,sourceMessageId});
  const db=store.db;ensureTables(db);db.exec('BEGIN IMMEDIATE');
  try {
    const prior=selectState(db,key);
    if (prior?.baseline_task_id===taskId && prior.baseline_source_message_id===String(sourceMessageId)
        && (prior.baseline_feature??'image')===feature) {
      db.exec('COMMIT');return {status:'ok',changed:false,taskId,sourceMessageId:String(sourceMessageId),revision:prior.revision,
        feature,sha256:evidence.sha256,bytes:evidence.bytes};
    }
    const retired=db.prepare(`SELECT retired FROM companion_drawing_edit_versions WHERE session_id=? AND conversation_kind=?
      AND conversation_id=? AND bot_id=? AND requester_id=? AND task_id=?`)
      .get(key.sessionId,key.kind,key.conversationId,key.botId,key.requesterId,taskId);
    if(retired?.retired===1)throw new Error('drawing_edit_task_retired');
    const revision=upsertState(db,key,taskId,String(sourceMessageId),feature,prior?.revision);
    db.exec('COMMIT');return {status:'ok',changed:true,taskId,sourceMessageId:String(sourceMessageId),revision,
      feature,sha256:evidence.sha256,bytes:evidence.bytes};
  } catch(error) { db.exec('ROLLBACK');throw error; }
}

export function clearDrawingBaseline({ store, scope, requesterId } = {}) {
  assertStore(store);const key=routeKey(scope,requesterId),db=store.db;ensureTables(db);db.exec('BEGIN IMMEDIATE');
  try {
    const prior=selectState(db,key);
    if (!prior?.baseline_task_id) { db.exec('COMMIT');return {status:'ok',changed:false,revision:prior?.revision??0}; }
    const revision=upsertState(db,key,null,null,'image',prior.revision);db.exec('COMMIT');
    return {status:'ok',changed:true,revision};
  } catch(error) { db.exec('ROLLBACK');throw error; }
}

export function setDrawingVersionRetired({ store, scope, requesterId, taskId, sourceMessageId, retired:retire = true } = {}) {
  if (sourceMessageId === undefined || sourceMessageId === null || !String(sourceMessageId).trim())
    throw new TypeError('drawing_edit_source_message_required');
  if (typeof retire !== 'boolean') throw new TypeError('drawing_edit_retired_invalid');
  const key=routeKey(scope,requesterId);
  taskEvidence({store,scope,requesterId,taskId,sourceMessageId});
  const db=store.db;ensureTables(db);db.exec('BEGIN IMMEDIATE');
  try {
    const prior=db.prepare(`SELECT retired,revision FROM companion_drawing_edit_versions
      WHERE session_id=? AND conversation_kind=? AND conversation_id=? AND bot_id=? AND requester_id=? AND task_id=?`)
      .get(key.sessionId,key.kind,key.conversationId,key.botId,key.requesterId,taskId);
    if (prior && prior.retired===(retire?1:0)) {
      if(retire){const baseline=selectState(db,key);if(baseline?.baseline_task_id===taskId)
        upsertState(db,key,null,null,'image',baseline.revision);}
      db.exec('COMMIT');return {status:'ok',changed:false,taskId,retired:retire,revision:prior.revision};
    }
    const revision=(prior?.revision??0)+1;
    db.prepare(`INSERT INTO companion_drawing_edit_versions
      (session_id,conversation_kind,conversation_id,bot_id,requester_id,task_id,source_message_id,retired,revision,updated_at)
      VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(session_id,conversation_kind,conversation_id,bot_id,requester_id,task_id)
      DO UPDATE SET source_message_id=excluded.source_message_id,retired=excluded.retired,revision=excluded.revision,updated_at=excluded.updated_at`)
      .run(key.sessionId,key.kind,key.conversationId,key.botId,key.requesterId,taskId,String(sourceMessageId),Number(retire),revision,new Date().toISOString());
    if(retire){const baseline=selectState(db,key);if(baseline?.baseline_task_id===taskId)
      upsertState(db,key,null,null,'image',baseline.revision);}
    db.exec('COMMIT');return {status:'ok',changed:true,taskId,retired:retire,revision};
  } catch(error) { db.exec('ROLLBACK');throw error; }
}

// A bounded list is a candidate window, never the complete history. Each
// returned task still points at its immutable original result in the task DB.
export function toDrawingReferenceCandidate(item,scope) {
  if (!item || typeof item.taskId!=='string' || typeof item.taskRef!=='string'
      || typeof item.sourceSenderId!=='string' || typeof item.sourceMessageId!=='string'
      || !['png','jpg','jpeg'].includes(item.extension)
      || item.mediaType!==(item.extension==='png'?'image/png':'image/jpeg')) return null;
  const conversationId=String(scope?.conversationId??scope?.peerId??'');
  const boundScope={sessionId:scope?.sessionId,kind:'private',conversationId,botId:scope?.botId};
  if (!boundScope.sessionId || !boundScope.botId || !/^[1-9]\d*$/.test(conversationId)) return null;
  return {taskId:item.taskId,taskRef:item.taskRef,senderId:item.sourceSenderId,
    sourceMessageId:item.sourceMessageId,scope:boundScope,
    relativePath:`image-artifacts/${item.taskId}/artifact.${item.extension}`,
    sha256:item.sha256,bytes:item.bytes,mediaType:item.mediaType,
    ...(typeof item.createdAt==='string'?{createdAt:item.createdAt}:{}),
    ...(item.retired===true?{retired:true}:{}),
    ...(item.available===false?{available:false}:{}),
    ...(typeof item.lifecycle==='string'?{lifecycle:item.lifecycle}:{}),
  };
}

export function effectiveDrawingCandidates({ store, scope, requesterId, limit = 20, explicitTaskId = null } = {}) {
  const key=routeKey(scope,requesterId);
  const result=listTaskFiles({store,scope,requesterId,limit});
  if (result.status !== 'ok') return result;
  const db=store.db;ensureTables(db);const state=selectState(db,key);
  const versions=new Map(currentVersionRows(db,key).map(row=>[row.task_id,row]));
  const items=result.items.map(item=>{
    const version=versions.get(item.taskId);
    const full={...item,retired:version?.retired===1,isBaseline:state?.baseline_task_id===item.taskId,
      versionRevision:version?.revision??0};
    return {...full,...(toDrawingReferenceCandidate(full,scope)??{})};
  });
  const addDirect=(taskId,sourceMessageId,baseline=false)=>{
    if (!taskId||items.some(item=>item.taskId===taskId)) return;
    try {
      const file=taskEvidence({store,scope,requesterId,taskId,sourceMessageId});
      if (file.status!=='ok') {
        items.push({taskId,sourceMessageId:sourceMessageId??null,available:false,retired:false,isBaseline:baseline});return;
      }
      const item={taskId,taskRef:file.taskRef,sourceSenderId:file.sourceSenderId,
        sourceMessageId:String(file.sourceMessageId),sha256:file.sha256,bytes:file.bytes,
        mediaType:file.mediaType,extension:file.extension,createdAt:file.createdAt,
        retired:versions.get(taskId)?.retired===1,isBaseline:baseline};
      items.push({...item,...(toDrawingReferenceCandidate(item,scope)??{})});
    } catch {
      items.push({taskId,sourceMessageId:sourceMessageId??null,available:false,retired:false,isBaseline:baseline});
    }
  };
  if (state?.baseline_task_id) addDirect(state.baseline_task_id,state.baseline_source_message_id,true);
  if (explicitTaskId!==null) {
    if (typeof explicitTaskId!=='string'||!ID.test(explicitTaskId))
      return {status:'refused',reason:'drawing_reference_unavailable',items:[],baselineTaskId:state?.baseline_task_id??null};
    addDirect(explicitTaskId,null,false);
  }
  return {status:'ok',items,baselineTaskId:state?.baseline_task_id??null,
    baselineFeature:state?.baseline_task_id?(state.baseline_feature??'image'):null,
    revision:state?.revision??0,candidateWindowLimit:limit,historyMayBeTruncated:items.length>=limit};
}

// Resolve an inbound OneBot reply segment's referenced QQ message ID to one
// accepted drawing delivery. This ID is distinct from the task's source request
// message ID, which is retained only as provenance on the returned candidate.
export function resolveQuotedDrawingTask({ store, scope, requesterId, replyMessageId } = {}) {
  assertStore(store);
  const key=routeKey(scope,requesterId);
  const wanted=typeof replyMessageId==='string'||Number.isSafeInteger(replyMessageId)?String(replyMessageId):'';
  if (!/^-?[1-9]\d{0,19}$/.test(wanted)) return {status:'refused',reason:'drawing_reply_id_invalid'};
  let rows;
  try {
    rows=store.db.prepare(`SELECT task_id,input_json FROM deferred_tasks
      WHERE session_id=? AND conversation_kind='private' AND conversation_id=? AND bot_id=?
        AND status='ready' AND consumption_state='consumed' AND receipt_state='SUCCEEDED'
        AND delivery_send_state='accepted' AND delivery_send_receipt=? AND receipt_id=?
      ORDER BY task_id`).all(key.sessionId,key.conversationId,key.botId,wanted,wanted);
  } catch { return {status:'unavailable',reason:'drawing_reply_lookup_unavailable'}; }
  const matches=[];
  for(const row of rows){
    let input;try{input=JSON.parse(row.input_json);}catch{continue;}
    if(input?.capability!=='drawing'||String(input?.sourceSenderId??'')!==requesterId
        ||!['string','number'].includes(typeof input?.sourceMessageId)||!String(input.sourceMessageId).trim())continue;
    try {
      const evidence=taskEvidence({store,scope,requesterId,taskId:row.task_id,
        sourceMessageId:String(input.sourceMessageId)});
      const candidate=toDrawingReferenceCandidate({...evidence,retired:false,available:true},scope);
      if(candidate)matches.push({taskId:row.task_id,candidate,sourceMessageId:String(input.sourceMessageId),
        replyMessageId:wanted,resultId:evidence.resultId,sha256:evidence.sha256,bytes:evidence.bytes,mediaType:evidence.mediaType});
    } catch {}
  }
  if(!matches.length)return {status:'refused',reason:'drawing_reply_not_found'};
  if(matches.length>1)return {status:'clarify',reason:'drawing_reply_ambiguous',candidateTaskIds:matches.map(item=>item.taskId)};
  return {status:'selected',intent:'edit',...matches[0]};
}

const CLEAR_BASELINE = /(?:取消|清除|解除)(?:当前|已)?(?:固定)?(?:基准|固定基准|默认参考图)(?:图)?/u;
const PIN_BASELINE = /(?:固定|设为|作为|定为).{0,8}(?:基准|默认参考图|参考基准)|(?:以后|后续|接下来).{0,12}(?:以|用).{0,4}(?:这张|这一版|这个版本).{0,4}(?:为准|做基准)/u;
const PIN_FACE = /(?:用|以|拿)?(?:这版|这一版|这张|这张图|这个版本).{0,8}(?:固定|保留).{0,6}(?:脸型|脸|面部|五官)|(?:固定|保留).{0,6}(?:这版|这一版|这张).{0,8}(?:脸型|脸|面部|五官)/u;
const RETIRE_VERSION = /(?:淘汰|作废|弃用|不要再用|别再用|这版不用了|这张不用了).{0,8}(?:这张|那张|这一版|这版|这个版本|这张图)?|(?:这版|这张).{0,5}(?:淘汰|作废|弃用|不用了)/u;
const RETIRE_FACE_PASS = /(?:这张|这版|这一版|这个版本).{0,8}(?:脸型|脸|面部|五官)?.{0,6}(?:不要了|不用了).{0,6}\bpass\b/iu;
const RESTORE_VERSION = /(?:恢复|撤销|取消)(?:对)?(?:淘汰|作废|弃用)(?:的)?(?:这张|那张|这一版|这版|这个版本)?|(?:恢复|重新启用).{0,8}(?:这张|这一版|这版|这个版本)/u;

// Parses only explicit state-changing commands; the caller still resolves the
// exact current-image reference and invokes a scoped mutation API.
export function parseDrawingVersionCommand(utterance,{candidates=[],explicitTaskId=null}={}) {
  if (typeof utterance !== 'string') return {status:'none'};
  if (/(?:不要|别|不用|暂不|先别).{0,20}(?:固定|基准|淘汰|恢复|取消)|(?:讨论|解释|含义|是什么意思|他说|她说|有人说|这句话)/u.test(utterance))
    return {status:'none'};
  const clearsBaseline=CLEAR_BASELINE.test(utterance);
  const pinsFace=PIN_FACE.test(utterance);
  const pinsBaseline=PIN_BASELINE.test(utterance)&&!/(?:取消|清除|解除)(?:当前|已)?固定基准/u.test(utterance);
  const actions=[clearsBaseline?'clear_baseline':null,
    pinsFace||pinsBaseline?'pin_baseline':null,
    RETIRE_VERSION.test(utterance)||RETIRE_FACE_PASS.test(utterance)?'retire_version':null,
    RESTORE_VERSION.test(utterance)?'restore_version':null].filter(Boolean);
  const unique=[...new Set(actions)];
  if (!unique.length) return {status:'none'};
  if (unique.length>1) return {status:'ambiguous',reason:'drawing_version_command_ambiguous'};
  if (unique[0]==='clear_baseline') return {status:'command',action:'clear_baseline'};
  const validCandidates=(Array.isArray(candidates)?candidates:[]).filter(item=>taskIdOf(item));
  let target=null;
  if (explicitTaskId!==null) {
    if (typeof explicitTaskId!=='string'||!ID.test(explicitTaskId)) return {status:'refused',reason:'drawing_version_target_unavailable'};
    target=explicitTaskId;
  } else {
    const mentioned=validCandidates.filter(item=>utterance.includes(taskIdOf(item)));
    if (mentioned.length===1) target=taskIdOf(mentioned[0]);
    else if (mentioned.length>1) return {status:'ambiguous',reason:'drawing_version_target_ambiguous',candidateTaskIds:mentioned.map(taskIdOf)};
    else if (validCandidates.length===1) target=taskIdOf(validCandidates[0]);
    else if (validCandidates.length>1) return {status:'ambiguous',reason:'drawing_version_target_ambiguous',candidateTaskIds:validCandidates.map(taskIdOf)};
  }
  if (!target) return {status:'refused',reason:'drawing_version_target_missing'};
  return {status:'command',action:unique[0],taskId:target,
    ...(unique[0]==='pin_baseline'?{feature:pinsFace?'face':'image'}:{})};
}
