import { createHash } from 'node:crypto';
import { isDialogueToolEvent } from './companion_dialogue_scene.mjs';

const ROLE_SET=new Set(['user','assistant']);
const MAX_SCOPE=240,MAX_SOURCE=240,MAX_SENDER=160,MAX_TEXT=12000,MAX_ROWS=120,MAX_MEDIA=2;
const SAFE_MEDIA=/^staging\/(?:[A-Za-z0-9_.-]+\/)*[A-Za-z0-9_.-]+\.json$/;
const sha256=value=>createHash('sha256').update(value,'utf8').digest('hex');

function boundedText(value,max,label){
  if(typeof value!=='string'||!value.trim()||value.includes('\0')||Array.from(value).length>max)throw Error(`episode_${label}_invalid`);
  return value;
}
function scopeKey(scope){return boundedText(String(scope??''),MAX_SCOPE,'scope');}
function mediaValue(value){
  if(value==null)return null;
  if(typeof value!=='string'||value.length>500||!SAFE_MEDIA.test(value)||value.split('/').some(part=>part==='.'||part==='..'))throw Error('episode_media_path_invalid');
  return value;
}
function acceptedReceipt(role,receipt){
  if(role==='user')return receipt==null?null:(()=>{throw Error('episode_user_receipt_invalid')})();
  if(!receipt||receipt.status!=='accepted')throw Error('episode_assistant_requires_accepted_receipt');
  const receiptId=receipt.receiptId??null;
  if(receiptId!==null&&(typeof receiptId!=='string'||!receiptId.trim()||receiptId.length>200||/[\u0000-\u001f]/.test(receiptId)))
    throw Error('episode_receipt_id_invalid');
  return JSON.stringify({status:'accepted',receiptId});
}
function ensureTable(db){
  if(!db||typeof db.exec!=='function'||typeof db.prepare!=='function')throw Error('episode_database_invalid');
  db.exec(`CREATE TABLE IF NOT EXISTS conversation_records(
    scope_key TEXT NOT NULL, source_id TEXT NOT NULL, digest TEXT NOT NULL, sender_id TEXT NOT NULL,
    role TEXT NOT NULL, content TEXT NOT NULL, recorded_at TEXT NOT NULL, source_at TEXT NOT NULL, media_file TEXT,
    source_digest TEXT NOT NULL DEFAULT '',
    receipt_json TEXT, PRIMARY KEY(scope_key,source_id)
  ) WITHOUT ROWID`);
  const columns=new Set(db.prepare('PRAGMA table_info(conversation_records)').all().map(row=>row.name));
  if(!columns.has('source_at'))db.exec("ALTER TABLE conversation_records ADD COLUMN source_at TEXT NOT NULL DEFAULT ''");
  if(!columns.has('source_digest'))db.exec("ALTER TABLE conversation_records ADD COLUMN source_digest TEXT NOT NULL DEFAULT ''");
  db.exec("UPDATE conversation_records SET source_digest=digest WHERE source_digest='' ");
}
function sourceTime(envelope,fallback){
  const candidate=envelope?.occurredAt??envelope?.occurred_at??envelope?.timestamp;
  if(typeof candidate==='string'&&candidate.length<=64&&Number.isFinite(Date.parse(candidate)))return new Date(candidate).toISOString();
  if(Number.isSafeInteger(candidate)&&candidate>0){const ms=candidate<100000000000?candidate*1000:candidate;return new Date(ms).toISOString();}
  return fallback;
}

/** Persist one newly admitted source or an assistant message with a real QQ send receipt. */
export function recordEpisodeMessage({db,scope,sourceId,digest,senderId,role,content,envelope,mediaFile,receipt}={}){
  ensureTable(db);
  const boundScope=scopeKey(scope),source=boundedText(sourceId,MAX_SOURCE,'source_id'),sourceDigest=boundedText(digest,512,'digest');
  const sender=boundedText(String(senderId??''),MAX_SENDER,'sender_id'),body=boundedText(content,MAX_TEXT,'content');
  if(!ROLE_SET.has(role))throw Error('episode_role_invalid');
  const media=mediaValue(mediaFile),receiptJson=acceptedReceipt(role,receipt);
  const identityDigest=sha256(`${boundScope}\0${source}\0${sourceDigest}`);
  const recordDigest=sha256(JSON.stringify([identityDigest,sender,role,body,media,receiptJson]));
  const recordedAt=new Date().toISOString();
  const sourceAt=sourceTime(envelope,recordedAt);
  db.exec('BEGIN IMMEDIATE');
  try{
    const prior=db.prepare('SELECT digest,source_digest,sender_id,role,content,media_file,receipt_json FROM conversation_records WHERE scope_key=? AND source_id=?').get(boundScope,source);
    if(prior){
      const baseSame=prior.source_digest===identityDigest&&prior.sender_id===sender&&prior.role===role&&prior.content===body
        &&(prior.receipt_json??null)===receiptJson;
      if(baseSame&&!prior.media_file&&media){
        db.prepare('UPDATE conversation_records SET media_file=?,digest=? WHERE scope_key=? AND source_id=? AND media_file IS NULL')
          .run(media,recordDigest,boundScope,source);
        db.exec('COMMIT');return {status:'enriched'};
      }
      const same=baseSame&&(prior.media_file??null)===media&&prior.digest===recordDigest;
      db.exec('ROLLBACK');
      return {status:same?'duplicate':'conflict'};
    }
    // Only a small, per-scope tail is retained. Older terminal_events remain compact metadata.
    db.prepare(`INSERT INTO conversation_records(scope_key,source_id,digest,sender_id,role,content,recorded_at,source_at,media_file,source_digest,receipt_json)
      VALUES(?,?,?,?,?,?,?,?,?,?,?)`).run(boundScope,source,recordDigest,sender,role,body,recordedAt,sourceAt,media,identityDigest,receiptJson);
    db.prepare(`DELETE FROM conversation_records WHERE scope_key=? AND source_id IN
      (SELECT source_id FROM conversation_records WHERE scope_key=? ORDER BY recorded_at DESC,source_id DESC LIMIT -1 OFFSET ?)`)
      .run(boundScope,boundScope,MAX_ROWS);
    const row=db.prepare('SELECT digest,role,content,receipt_json FROM conversation_records WHERE scope_key=? AND source_id=?').get(boundScope,source);
    if(!row||row.digest!==recordDigest||row.role!==role||row.content!==body||row.receipt_json!==receiptJson)throw Error('episode_readback_failed');
    db.exec('COMMIT');return {status:'recorded'};
  }catch(error){try{db.exec('ROLLBACK')}catch{};throw error;}
}

/** Read a bounded same-scope tail, excluding the current event because callers append it once. */
export function readEpisodeContext({db,scope,currentSourceId=null,limit=6,maxChars=6000,currentText='',allowRecord=null}={}){
  ensureTable(db);const boundScope=scopeKey(scope);
  if(!Number.isInteger(limit)||limit<0||limit>MAX_ROWS||!Number.isInteger(maxChars)||maxChars<0||maxChars>60000)throw Error('episode_budget_invalid');
  const current=currentSourceId==null?null:boundedText(currentSourceId,MAX_SOURCE,'source_id');
  if(limit===0||maxChars===0)return {status:'ok',messages:[],contextMediaFiles:[],contextMediaCandidates:[],truncated:false};
  let rows=db.prepare(`SELECT source_id,source_digest,sender_id,role,content,recorded_at,source_at,media_file,receipt_json FROM conversation_records
    WHERE scope_key=? AND (? IS NULL OR source_id<>?) ORDER BY recorded_at DESC,source_id DESC LIMIT ?`).all(boundScope,current,current,allowRecord?MAX_ROWS:limit);
  if(allowRecord)rows=rows.filter(allowRecord).slice(0,limit);
  const selected=[];let used=0,truncated=false;
  for(const row of rows){
    const chars=Array.from(row.content).length;
    if(used+chars>maxChars){
      const remaining=maxChars-used;if(remaining<=0){truncated=true;break;}
      selected.push({...row,content:Array.from(row.content).slice(-remaining).join(''),truncated:true});used=maxChars;truncated=true;break;
    }
    selected.push(row);used+=chars;
  }
  selected.reverse();
  const media=[];
  if(typeof currentText==='string'&&/(?:刚才|刚刚|上张|上面|这张|那张|你(?:自己)?画的).{0,12}(?:图|画)|看(?:见|到|清|得清|过).{0,12}(?:吗|么|[？?]|图|画)|能看清/.test(currentText)){
    const recent=db.prepare(`SELECT source_id FROM conversation_records WHERE scope_key=?
      AND sender_id='nai-task' AND source_id LIKE 'task-preview-experience:%' AND recorded_at>=?
      ORDER BY recorded_at DESC,source_id DESC LIMIT 1`).get(boundScope,new Date(Date.now()-30*60*1000).toISOString());
    const task=/^task-preview-experience:([a-f0-9-]{36})$/.exec(recent?.source_id??'');
    if(task)media.push(`task-result:${task[1]}`);
  }
  for(const row of [...selected].reverse())if(row.media_file&&media.length<MAX_MEDIA&&!media.includes(row.media_file))media.push(row.media_file);
  const contextMediaCandidates=[...selected].reverse().filter(row=>row.role==='user'&&typeof row.media_file==='string'&&row.media_file)
    .map(row=>({mediaFile:row.media_file,sourceId:row.source_id,senderId:row.sender_id,sourceAt:row.source_at||row.recorded_at}));
  return {status:'ok',messages:selected.map(row=>({role:row.role,content:row.content,sourceId:row.source_id,
    senderId:row.sender_id,timestamp:row.source_at||row.recorded_at,...(row.media_file?{mediaFile:row.media_file}:{}),
    ...(row.receipt_json?{receipt:JSON.parse(row.receipt_json)}:{})})),contextMediaFiles:media,contextMediaCandidates,truncated};
}

export function readEpisodeSource({db,scope,sourceId,digest}){
  const boundScope=scopeKey(scope);
  const expected=sha256(`${boundScope}\0${sourceId}\0${digest}`);
  return db.prepare(`SELECT content,sender_id,source_at FROM conversation_records
    WHERE scope_key=? AND source_id=? AND source_digest=? AND role='user'`).get(boundScope,sourceId,expected)??null;
}

export function projectEpisodeMessages(messages){
  if(!Array.isArray(messages))return [];
  return messages.filter(row=>row&&ROLE_SET.has(row.role)&&typeof row.content==='string'
    &&!isDialogueToolEvent(row))
    .map(({role,content})=>({role,content}));
}
