// Persistent, exact-group handoff for long-running work. This module never
// starts a generator or sends a message; its caller owns those adapters.
import { createHash, randomUUID } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';

const HASH_RE = /^[a-f0-9]{64}$/;
const ID_RE = /^[1-9]\d*$/;
const TERMINAL = new Set(['delivered', 'failed', 'cancelled']);

export class DeferredTaskError extends Error {
  constructor(code) { super(code); this.name = 'DeferredTaskError'; this.code = code; }
}

function fail(code) { throw new DeferredTaskError(code); }
function sha256(value) { return createHash('sha256').update(value, 'utf8').digest('hex'); }

function canonical(value) {
  if (value === null || typeof value === 'string' || typeof value === 'boolean') return JSON.stringify(value);
  if (typeof value === 'number' && Number.isFinite(value)) return JSON.stringify(value);
  if (Array.isArray(value)) return `[${value.map(canonical).join(',')}]`;
  if (value && typeof value === 'object' && Object.getPrototypeOf(value) === Object.prototype) {
    return `{${Object.keys(value).sort().map(key => `${JSON.stringify(key)}:${canonical(value[key])}`).join(',')}}`;
  }
  fail('input_not_json');
}
export const deferredInputHash=input=>sha256(canonical(input));

function normalizeScope(scope) {
  if (!scope || typeof scope !== 'object') fail('scope_invalid');
  const sessionId = String(scope.sessionId ?? '').trim();
  const conversationKind=scope.kind??'group';
  if(!['group','private'].includes(conversationKind))fail('scope_invalid');
  const conversationId=String(scope.conversationId??(conversationKind==='private'?scope.privateId:scope.groupId)??'').trim();
  const groupId = conversationKind==='group'?conversationId:'';
  const botId = String(scope.botId ?? '').trim();
  const configVersion = String(scope.configVersion ?? '').trim();
  if (!sessionId || sessionId.length > 200 || /[\u0000-\u001f]/.test(sessionId)
      || !ID_RE.test(conversationId) || !ID_RE.test(botId) || !HASH_RE.test(configVersion)) fail('scope_invalid');
  if (scope.enabled !== true) fail('route_disabled');
  if (scope.paused !== false) fail('route_paused');
  if (scope.authorized !== true) fail('route_unauthorized');
  return { sessionId, groupId, botId, configVersion, conversationKind, conversationId };
}

function normalizeRequestId(value) {
  if ((typeof value !== 'string' && typeof value !== 'number') || !String(value).trim()) fail('request_id_invalid');
  const result = String(value).trim();
  if (result.length > 200 || /[\u0000-\u001f]/.test(result)) fail('request_id_invalid');
  return result;
}

function normalizeHash(value, code) {
  if (typeof value !== 'string' || !HASH_RE.test(value)) fail(code);
  return value;
}

function drawingDeliveryRetryAllowed(row) {
  const unsent=row.receipt_state==='NOT_ATTEMPTED'&&row.delivery_send_started===0
    &&row.delivery_send_state==null&&row.delivery_action_id==null&&row.delivery_send_receipt==null;
  const rejected=row.receipt_state==='REJECTED'&&['rejected','not_started'].includes(row.delivery_send_state);
  return (unsent||rejected)&&['attention','consumed'].includes(row.consumption_state)
    &&row.explicit_delivery_retry_count===0;
}

function isClaimInterruptedPlaceholder(row) {
  if (!row || row.unknown_reason !== 'claim_interrupted' || typeof row.task_id !== 'string'
      || typeof row.result_id !== 'string' || typeof row.result_hash !== 'string'
      || typeof row.result_json !== 'string') return false;
  const descriptor = {
    kind: 'outcome', outcome: 'uncertain', code: 'claim_interrupted',
    summary: '任务执行被中断，结果无法确认。', effect_certainty: 'uncertain',
  };
  const serialized = canonical(descriptor);
  const digest = sha256(serialized);
  return row.result_json === JSON.stringify(descriptor) && row.result_hash === digest
    // The hash-only ID was used by earlier versions. Accept it only when the
    // stored descriptor and hash prove that it is this exact placeholder.
    && (row.result_id === `claim-interrupted:${row.task_id}` || row.result_id === digest);
}

function publicTask(row, { includeInput = true } = {}) {
  if (!row) return null;
  const task = {
    taskId: row.task_id,
    sessionId: row.session_id,
    groupId: row.conversation_kind==='private'?null:row.group_id,
    conversationKind: row.conversation_kind??'group',
    conversationId: row.conversation_id??row.group_id,
    botId: row.bot_id,
    requestId: row.request_id,
    inputHash: row.input_hash,
    configVersion: row.config_version,
    status: row.receipt_state==='SILENT' && row.consumption_state == null ? 'silent' : row.status,
    claimId: row.claim_id,
    runId: row.run_id,
    resultId: row.result_id,
    resultHash: row.result_hash,
    result: row.result_json ? JSON.parse(row.result_json) : null,
    consumptionState: row.consumption_state ?? null,
    deliveryId: row.delivery_id,
    receiptId: row.receipt_id,
    receiptState: row.receipt_state,
    deliverySendStarted: row.delivery_send_started == null ? null : row.delivery_send_started === 1,
    deliveryRetryCount: row.delivery_retry_count ?? 0,
    explicitDeliveryRetryCount: row.explicit_delivery_retry_count ?? 0,
    deliveryActionId: row.delivery_action_id ?? null,
    deliverySendState: row.delivery_send_state ?? null,
    deliverySendReason: row.delivery_send_reason ?? null,
    deliverySendReceipt: row.delivery_send_receipt ?? null,
    deliveryRetryEvidence: row.delivery_retry_evidence ? JSON.parse(row.delivery_retry_evidence) : null,
    unknownReason: row.unknown_reason,
    reconcileDecision: row.reconcile_decision,
    reconcileEvidenceId: row.reconcile_evidence_id,
    createdAt: row.created_at,
    updatedAt: row.updated_at,
  };
  if (includeInput) task.input = JSON.parse(row.input_json);
  return task;
}

export class DeferredTaskStore {
  constructor(filePath, { clock = () => new Date().toISOString() } = {}) {
    if (typeof filePath !== 'string' || !filePath.trim()) fail('store_path_invalid');
    this.file = path.resolve(filePath);
    fs.mkdirSync(path.dirname(this.file), { recursive: true, mode: 0o700 });
    try {
      const stat = fs.lstatSync(this.file);
      if (!stat.isFile() || stat.isSymbolicLink()) fail('store_path_invalid');
    } catch (error) {
      if (error?.code !== 'ENOENT') throw error;
    }
    this.clock = clock;
    this.closed = false;
    this.db = new DatabaseSync(this.file);
    this.db.exec('PRAGMA journal_mode=DELETE; PRAGMA synchronous=FULL; PRAGMA busy_timeout=5000; PRAGMA foreign_keys=ON;');
    const version = Number(this.db.prepare('PRAGMA user_version').get().user_version);
    if (![0,1,2,3,4,5].includes(version)) fail('store_schema_unsupported');
    this.db.exec(`
      CREATE TABLE IF NOT EXISTS deferred_tasks (
        task_id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        group_id TEXT NOT NULL,
        bot_id TEXT NOT NULL,
        request_id TEXT NOT NULL,
        input_hash TEXT NOT NULL,
        input_json TEXT NOT NULL,
        config_version TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('pending','claimed','ready','delivering','delivered','unknown','failed','cancelled')),
        claim_id TEXT,
        run_id TEXT,
        result_id TEXT,
        result_hash TEXT,
      result_json TEXT,
        delivery_id TEXT,
        receipt_id TEXT,
        receipt_state TEXT,
        consumption_state TEXT,
        unknown_reason TEXT,
        reconcile_decision TEXT,
        reconcile_evidence_id TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE(session_id,group_id,bot_id,request_id),
        CHECK((result_id IS NULL) = (result_hash IS NULL))
      ) WITHOUT ROWID;
      CREATE UNIQUE INDEX IF NOT EXISTS deferred_tasks_result_id
        ON deferred_tasks(result_id) WHERE result_id IS NOT NULL;
      CREATE INDEX IF NOT EXISTS deferred_tasks_resume
        ON deferred_tasks(session_id,group_id,bot_id,status,created_at);
      CREATE TABLE IF NOT EXISTS deferred_store_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
      ) WITHOUT ROWID;
    `);
    const columns=new Set(this.db.prepare('PRAGMA table_info(deferred_tasks)').all().map(x=>x.name));
    this.db.exec('BEGIN IMMEDIATE');
    try{
      if(!columns.has('conversation_kind'))this.db.exec("ALTER TABLE deferred_tasks ADD COLUMN conversation_kind TEXT NOT NULL DEFAULT 'group'");
      if(!columns.has('conversation_id'))this.db.exec("ALTER TABLE deferred_tasks ADD COLUMN conversation_id TEXT NOT NULL DEFAULT ''");
      if(!columns.has('consumption_state'))this.db.exec('ALTER TABLE deferred_tasks ADD COLUMN consumption_state TEXT');
      if(!columns.has('delivery_send_started'))this.db.exec('ALTER TABLE deferred_tasks ADD COLUMN delivery_send_started INTEGER');
      if(!columns.has('delivery_retry_count'))this.db.exec('ALTER TABLE deferred_tasks ADD COLUMN delivery_retry_count INTEGER NOT NULL DEFAULT 0');
      if(!columns.has('explicit_delivery_retry_count'))this.db.exec('ALTER TABLE deferred_tasks ADD COLUMN explicit_delivery_retry_count INTEGER NOT NULL DEFAULT 0');
      for(const name of ['delivery_action_id','delivery_send_state','delivery_send_reason','delivery_send_receipt','delivery_retry_evidence']){
        if(!columns.has(name))this.db.exec(`ALTER TABLE deferred_tasks ADD COLUMN ${name} TEXT`);
      }
      this.db.exec("UPDATE deferred_tasks SET conversation_id=group_id WHERE conversation_kind='group' AND conversation_id='';PRAGMA user_version=5;COMMIT");
    }catch(error){this.db.exec('ROLLBACK');throw error;}
    this.byTask = this.db.prepare('SELECT * FROM deferred_tasks WHERE task_id=?');
    this.byRequest = this.db.prepare('SELECT * FROM deferred_tasks WHERE session_id=? AND group_id=? AND bot_id=? AND request_id=?');
    this.identity = this.db.prepare("SELECT value FROM deferred_store_meta WHERE key='route_identity'").get()?.value ?? null;
  }

  #transaction(work) {
    this.db.exec('BEGIN IMMEDIATE');
    try { const value = work(); this.db.exec('COMMIT'); return value; }
    catch (error) { try { this.db.exec('ROLLBACK'); } catch {} throw error; }
  }

  #route(row, scope) {
    const current = normalizeScope(scope);
    this.#assertStoreIdentity(current);
    if (!row || row.session_id !== current.sessionId || row.group_id !== current.groupId || row.bot_id !== current.botId
        ||row.conversation_kind!==current.conversationKind||row.conversation_id!==current.conversationId) fail('scope_mismatch');
    if (row.config_version !== current.configVersion) fail('config_version_changed');
    return current;
  }

  #assertStoreIdentity(route) {
    const identity = canonical(route.conversationKind==='group'?{ sessionId: route.sessionId, groupId: route.groupId, botId: route.botId }
      :{sessionId:route.sessionId,conversationKind:route.conversationKind,conversationId:route.conversationId,botId:route.botId});
    if (this.identity && this.identity !== identity) fail('store_identity_mismatch');
    return identity;
  }

  #task(taskId, scope) {
    if (typeof taskId !== 'string' || !taskId.trim()) fail('task_id_invalid');
    const row = this.byTask.get(taskId);
    this.#route(row, scope);
    return row;
  }

  #assertResultUnbound(resultId, taskId) {
    const bound = this.db.prepare('SELECT task_id FROM deferred_tasks WHERE result_id=?').get(resultId);
    if (bound && bound.task_id !== taskId) fail('result_already_bound');
  }

  #normalizeResult(result) {
    if (!result || typeof result !== 'object') fail('result_invalid');
    if (result.kind === 'outcome') {
      const outcomes = new Set(['failed','refused','cancelled','uncertain']);
      const certainties = new Set(['not_started','completed','uncertain']);
      if (!outcomes.has(result.outcome) || typeof result.code !== 'string' || !/^[a-z][a-z0-9_]{0,79}$/.test(result.code)
          || typeof result.summary !== 'string' || !result.summary.trim() || result.summary.length > 240
          || /[\u0000-\u001f\u007f]/.test(result.summary)
          || (result.effect_certainty !== undefined && !certainties.has(result.effect_certainty))) fail('outcome_invalid');
      const descriptor = { kind:'outcome', outcome:result.outcome, code:result.code, summary:result.summary.trim() };
      if (result.effect_certainty !== undefined) descriptor.effect_certainty = result.effect_certainty;
      for (const key of ['failure_class','failure_stage','failure_code']) {
        const value = result[key];
        if (value !== undefined) {
          if (typeof value !== 'string' || !/^[A-Za-z0-9_.-]{1,80}$/.test(value)) fail('outcome_invalid');
          descriptor[key] = value;
        }
      }
      if (result.retry_eligible !== undefined) {
        if (typeof result.retry_eligible !== 'boolean') fail('outcome_invalid');
        descriptor.retry_eligible = result.retry_eligible;
      }
      const serialized = canonical(descriptor);
      return { descriptor, hash:sha256(serialized), data:serialized };
    }
    if (result.kind === 'text') {
      if (typeof result.text !== 'string' || result.text.length > 100_000) fail('result_text_invalid');
      const text = result.text;
      return { descriptor: { kind: 'text', text }, hash: sha256(text), data: text };
    }
    if (result.kind !== 'file' || typeof result.path !== 'string' || !result.path.trim()) fail('result_invalid');
    const rel = result.path;
    if (path.isAbsolute(rel) || rel.split(/[\\/]/).some(part => part === '..' || part === '')) fail('artifact_path_invalid');
    const root = path.dirname(this.file);
    const full = path.resolve(root, rel);
    const relative = path.relative(root, full);
    if (!relative || relative === '..' || relative.startsWith(`..${path.sep}`) || path.isAbsolute(relative)) fail('artifact_path_invalid');
    let current = root;
    for (const part of relative.split(path.sep)) {
      current = path.join(current, part);
      let stat;
      try { stat = fs.lstatSync(current); } catch { fail('artifact_unavailable'); }
      if (stat.isSymbolicLink() || (current !== full && !stat.isDirectory())) fail('artifact_path_invalid');
    }
    const stat = fs.lstatSync(full);
    if (!stat.isFile() || stat.size < 0 || stat.size > 25 * 1024 * 1024) fail('artifact_invalid');
    const data = fs.readFileSync(full);
    const hash = sha256(data);
    if (result.bytes !== undefined && result.bytes !== data.length) fail('artifact_size_mismatch');
    if (result.sha256 !== undefined && normalizeHash(result.sha256, 'result_hash_invalid') !== hash) fail('result_hash_mismatch');
    const mediaType = typeof result.mediaType === 'string' && result.mediaType.length <= 100 ? result.mediaType : 'application/octet-stream';
    return { descriptor: { kind: 'file', path: path.posix.join(...relative.split(path.sep)), bytes: data.length, sha256: hash, mediaType }, hash, data };
  }

  enqueue({ scope, requestId, input, inputHash }) {
    const route = normalizeScope(scope);
    const routeIdentity = this.#assertStoreIdentity(route);
    const rid = normalizeRequestId(requestId);
    const inputJson = canonical(input);
    const digest = sha256(inputJson);
    if (normalizeHash(inputHash, 'input_hash_invalid') !== digest) fail('input_hash_mismatch');
    const result = this.#transaction(() => {
      if (!this.identity) {
        this.db.prepare("INSERT OR IGNORE INTO deferred_store_meta(key,value) VALUES('route_identity',?)").run(routeIdentity);
        const storedIdentity = this.db.prepare("SELECT value FROM deferred_store_meta WHERE key='route_identity'").get().value;
        if (storedIdentity !== routeIdentity) fail('store_identity_mismatch');
      }
      const prior = this.byRequest.get(route.sessionId, route.groupId, route.botId, rid);
      if (prior) {
        if (prior.input_hash !== digest) return { status: 'conflict', task: publicTask(prior) };
        if (prior.config_version !== route.configVersion) return { status: 'config_version_changed', taskId: prior.task_id };
        return { status: 'duplicate', task: publicTask(prior) };
      }
      const taskId = randomUUID();
      const now = this.clock();
      this.db.prepare(`INSERT INTO deferred_tasks(
        task_id,session_id,group_id,bot_id,request_id,input_hash,input_json,config_version,status,created_at,updated_at,conversation_kind,conversation_id
      ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)`).run(taskId, route.sessionId, route.groupId, route.botId,
        rid, digest, inputJson, route.configVersion, 'pending', now, now,route.conversationKind,route.conversationId);
      const row = this.byTask.get(taskId);
      if (!row || row.input_hash !== digest || row.status !== 'pending') fail('store_readback_failed');
      return { status: 'enqueued', task: publicTask(row) };
    });
    if (!this.identity) this.identity = routeIdentity;
    return result;
  }

  resumeCandidates({ scope, limit = 50, requireSendEvidence = false }) {
    const route = normalizeScope(scope);
    this.#assertStoreIdentity(route);
    if (!Number.isInteger(limit) || limit < 1 || limit > 200) fail('limit_invalid');
    const rows = this.db.prepare(`SELECT * FROM deferred_tasks
      WHERE session_id=? AND group_id=? AND bot_id=? AND config_version=?
        AND (status <> 'unknown' OR unknown_reason IS NULL OR unknown_reason NOT IN ('claim_interrupted','claim_outcome_unknown'))
        AND (? = 0 OR NOT (consumption_state IS 'delivering' AND delivery_send_started IS NULL))
        AND (status='pending' OR (result_json IS NOT NULL AND (
          (status='ready' AND (consumption_state IS NULL OR consumption_state IN ('pending','delivering')))
          OR (result_json LIKE '{"kind":"outcome"%' AND consumption_state IN ('pending','delivering')))))
      ORDER BY created_at,task_id LIMIT ?`).all(route.sessionId, route.groupId, route.botId, route.configVersion, Number(requireSendEvidence),limit);
    return rows.map(row => publicTask(row));
  }

  // Metadata-only image catalog for the current requester and exact route. The
  // descriptor is re-read and hashed before it is returned; no image bytes are
  // exposed by this API.
  recentGeneratedCandidates({ scope, requesterId, limit = 20, resendOnly = false }) {
    const route = normalizeScope(scope);
    this.#assertStoreIdentity(route);
    if (typeof requesterId !== 'string' || !ID_RE.test(requesterId)) fail('requester_id_invalid');
    if (!Number.isInteger(limit) || limit < 1 || limit > 50) fail('limit_invalid');
    const rows = this.db.prepare(`SELECT * FROM deferred_tasks
      WHERE session_id=? AND group_id=? AND bot_id=? AND conversation_kind=? AND conversation_id=?
        AND status='ready' AND result_json LIKE '{"kind":"file"%'
      ORDER BY created_at DESC,task_id DESC LIMIT ?`).all(route.sessionId, route.groupId, route.botId,
      route.conversationKind, route.conversationId, Math.min(limit * 4, 200));
    const candidates = [];
    for (const row of rows) {
      if(resendOnly&&(!drawingDeliveryRetryAllowed(row)||row.config_version!==route.configVersion))continue;
      let input, artifact;
      try {
        if(row.session_id!==route.sessionId||row.group_id!==route.groupId||row.bot_id!==route.botId
            ||row.conversation_kind!==route.conversationKind||row.conversation_id!==route.conversationId)continue;
        input = JSON.parse(row.input_json);
        if (input.capability !== 'drawing' || input.sourceSenderId !== requesterId
            || !['string','number'].includes(typeof input.sourceMessageId) || !String(input.sourceMessageId).trim()) continue;
        artifact = JSON.parse(row.result_json);
        const expectedPath = new RegExp(`^image-artifacts/${row.task_id}/artifact\\.(?:png|jpg|jpeg)$`);
        if (artifact.kind !== 'file' || !expectedPath.test(artifact.path)) continue;
        const verified = this.#normalizeResult(artifact);
        if (verified.hash !== row.result_hash || verified.descriptor.bytes !== artifact.bytes
            || verified.descriptor.sha256 !== artifact.sha256) continue;
      } catch { continue; }
      candidates.push({ taskId: row.task_id, taskRef: input.sourceTaskRef ?? row.request_id,
        senderId: input.sourceSenderId, sourceMessageId: String(input.sourceMessageId),
        scope: { sessionId: route.sessionId, kind: route.conversationKind, conversationId: route.conversationId, botId: route.botId },
        relativePath: artifact.path, sha256: artifact.sha256, bytes: artifact.bytes,
        mediaType: artifact.mediaType, createdAt: row.created_at });
      if (candidates.length >= limit) break;
    }
    return candidates;
  }

  drawingParentStatus(taskId, { scope, requesterId }) {
    if (typeof taskId !== 'string' || !taskId.trim()) fail('task_id_invalid');
    if (typeof requesterId !== 'string' || !ID_RE.test(requesterId)) fail('requester_id_invalid');
    const route=normalizeScope(scope);this.#assertStoreIdentity(route);
    const row=this.byTask.get(taskId);
    if(!row||row.session_id!==route.sessionId||row.group_id!==route.groupId||row.bot_id!==route.botId
        ||row.conversation_kind!==route.conversationKind||row.conversation_id!==route.conversationId)fail('scope_mismatch');
    const input=JSON.parse(row.input_json);
    if(input.capability!=='drawing'||input.sourceSenderId!==requesterId)fail('scope_mismatch');
    if(['pending','claimed'].includes(row.status))return {taskId,status:row.status};
    if(row.status!=='ready'||!row.result_json)fail('drawing_parent_unavailable');
    const artifact=JSON.parse(row.result_json),expectedPath=new RegExp(`^image-artifacts/${row.task_id}/artifact\\.(?:png|jpg|jpeg)$`);
    if(artifact.kind!=='file'||!expectedPath.test(artifact.path))fail('drawing_parent_unavailable');
    const verified=this.#normalizeResult(artifact);
    if(verified.hash!==row.result_hash||verified.descriptor.sha256!==artifact.sha256||verified.descriptor.bytes!==artifact.bytes)
      fail('drawing_parent_unavailable');
    return {taskId,status:'ready',resultKind:'file',relativePath:artifact.path,sha256:artifact.sha256,bytes:artifact.bytes};
  }

  authorizeExplicitDeliveryRetry(taskId, { scope, requesterId, sourceTaskRef = null }) {
    if (typeof taskId !== 'string' || !taskId.trim()) fail('task_id_invalid');
    const route=normalizeScope(scope);this.#assertStoreIdentity(route);
    const row=this.byTask.get(taskId);
    if(!row||row.session_id!==route.sessionId||row.group_id!==route.groupId||row.bot_id!==route.botId
        ||row.conversation_kind!==route.conversationKind||row.conversation_id!==route.conversationId)fail('scope_mismatch');
    if (typeof requesterId !== 'string' || !ID_RE.test(requesterId)) fail('requester_id_invalid');
    if (row.status !== 'ready' || row.config_version !== route.configVersion
        || row.input_json == null || row.result_json == null) fail('delivery_retry_ineligible');
    const controlRevision=scope.controlRevision??null;
    if(controlRevision!==null&&(!Number.isSafeInteger(controlRevision)||controlRevision<0))
      fail('control_revision_invalid');
    if(sourceTaskRef!==null&&(typeof sourceTaskRef!=='string'||!sourceTaskRef
        ||sourceTaskRef.length>200||/[\u0000-\u001f]/.test(sourceTaskRef)))fail('request_id_invalid');
    const input = JSON.parse(row.input_json);
    const result = JSON.parse(row.result_json);
    if (input.capability !== 'drawing' || input.sourceSenderId !== requesterId || result.kind !== 'file') fail('delivery_retry_ineligible');
    if (!new RegExp(`^image-artifacts/${row.task_id}/artifact\\.(?:png|jpg|jpeg)$`).test(result.path)) fail('delivery_retry_ineligible');
    if (row.receipt_state === 'UNKNOWN' || row.delivery_send_state === 'unconfirmed'
        || row.receipt_state === 'SUCCEEDED' || row.delivery_send_state === 'accepted') fail('delivery_retry_ineligible');
    if(!drawingDeliveryRetryAllowed(row))fail('delivery_retry_ineligible');
    const verified = this.#normalizeResult(result);
    if (verified.hash !== row.result_hash || verified.descriptor.sha256 !== result.sha256
        || verified.descriptor.bytes !== result.bytes) fail('delivery_retry_ineligible');
    const evidence=JSON.stringify({deliveryId:row.delivery_id,actionId:row.delivery_action_id,receiptState:row.receipt_state,
      sendState:row.delivery_send_state,reason:row.delivery_send_reason,receiptId:row.delivery_send_receipt,
      controlRevision,sourceTaskRef});
    return this.#transaction(() => {
      const changed = this.db.prepare(`UPDATE deferred_tasks SET consumption_state='pending',delivery_id=NULL,
        explicit_delivery_retry_count=explicit_delivery_retry_count+1,delivery_send_started=NULL,delivery_action_id=NULL,
        delivery_send_state=NULL,delivery_send_reason=NULL,delivery_send_receipt=NULL,delivery_retry_evidence=?,receipt_state=NULL,receipt_id=NULL,updated_at=?
        WHERE task_id=? AND status='ready' AND consumption_state IN ('attention','consumed')
          AND ((receipt_state='REJECTED' AND delivery_send_state IN ('rejected','not_started'))
            OR (receipt_state='NOT_ATTEMPTED' AND delivery_send_started=0 AND delivery_send_state IS NULL
              AND delivery_action_id IS NULL AND delivery_send_receipt IS NULL))
          AND explicit_delivery_retry_count=0`)
        .run(evidence,this.clock(), taskId).changes;
      if (changed !== 1) fail('delivery_retry_conflict');
      return { status:'retry_authorized', task:publicTask(this.byTask.get(taskId)) };
    });
  }

  claim(taskId, { scope, runId }) {
    const row = this.#task(taskId, scope);
    if (row.status !== 'pending') fail(row.status === 'unknown' ? 'unknown_requires_reconcile' : 'task_not_pending');
    if (typeof runId !== 'string' || !runId.trim() || runId.length > 200) fail('run_id_invalid');
    return this.#transaction(() => {
      const claimId = randomUUID();
      const now = this.clock();
      const changed = this.db.prepare(`UPDATE deferred_tasks SET status='claimed',claim_id=?,run_id=?,updated_at=?
        WHERE task_id=? AND status='pending'`).run(claimId, runId, now, taskId).changes;
      if (changed !== 1) fail('task_claim_conflict');
      return { status: 'claimed', task: publicTask(this.byTask.get(taskId)) };
    });
  }

  status(taskId, { scope }) {
    return publicTask(this.#task(taskId, scope));
  }

  complete(taskId, { scope, claimId, resultId, result, resultHash }) {
    const row = this.#task(taskId, scope);
    if (row.status !== 'claimed' || !claimId || row.claim_id !== claimId) fail('claim_mismatch');
    if (typeof resultId !== 'string' || !resultId.trim() || resultId.length > 500) fail('result_id_invalid');
    const normalizedResult = this.#normalizeResult(result);
    const digest = resultHash === undefined ? normalizedResult.hash : normalizeHash(resultHash, 'result_hash_invalid');
    if (digest !== normalizedResult.hash) fail('result_hash_mismatch');
    const isOutcome = normalizedResult.descriptor.kind === 'outcome';
    const outcomeStatus = normalizedResult.descriptor.outcome === 'cancelled' ? 'cancelled'
      : normalizedResult.descriptor.outcome === 'uncertain' ? 'unknown' : 'failed';
    return this.#transaction(() => {
      this.#assertResultUnbound(resultId, taskId);
      const resultStatus = isOutcome ? outcomeStatus : 'ready';
      const consumptionState = 'pending';
      const changed = this.db.prepare(`UPDATE deferred_tasks SET status=?,result_id=?,result_hash=?,result_json=?,consumption_state=?,updated_at=?
        WHERE task_id=? AND status='claimed' AND claim_id=? AND result_id IS NULL`).run(resultStatus, resultId, digest,
        JSON.stringify(normalizedResult.descriptor), consumptionState, this.clock(), taskId, claimId).changes;
      if (changed !== 1) fail('task_completion_conflict');
      const updated = this.byTask.get(taskId);
      if (!updated || updated.result_id !== resultId || updated.result_hash !== digest || updated.status !== resultStatus || !updated.result_json) fail('store_readback_failed');
      return { status: resultStatus, task: publicTask(updated) };
    });
  }

  readResult(taskId, { scope }) {
    const row = this.#task(taskId, scope);
    if (!row.result_id || !row.result_hash || !row.result_json) fail('result_unavailable');
    const stored = JSON.parse(row.result_json);
    const current = this.#normalizeResult(stored);
    if (current.hash !== row.result_hash) fail('result_hash_mismatch');
    return stored.kind === 'text' || stored.kind === 'outcome' ? { ...stored, resultId: row.result_id, sha256: current.hash }
      : { ...stored, filePath: path.resolve(path.dirname(this.file), stored.path), data: current.data, resultId: row.result_id };
  }

  cancel(taskId, { scope, reason = 'cancelled' }) {
    const row = this.#task(taskId, scope);
    if (!['pending','ready'].includes(row.status) || (row.status==='ready' && ![null,'pending'].includes(row.consumption_state))) fail('task_not_cancellable');
    if (typeof reason !== 'string' || !reason.trim() || reason.length > 200) fail('cancel_reason_invalid');
    return this.#transaction(() => {
      const changed = this.db.prepare(`UPDATE deferred_tasks SET status='cancelled',unknown_reason=?,updated_at=?
        WHERE task_id=? AND status=?`).run(`cancelled:${reason}`, this.clock(), taskId, row.status).changes;
      if (changed !== 1) fail('task_cancel_conflict');
      return { status: 'cancelled', task: publicTask(this.byTask.get(taskId)) };
    });
  }

  prepareDelivery(taskId, { scope, trackSend = false }) {
    const row = this.#task(taskId, scope);
    const isOutcome = row.result_json?.startsWith('{"kind":"outcome"');
    if (row.status==='unknown'&&['claim_interrupted','claim_outcome_unknown'].includes(row.unknown_reason)
        || !row.result_id || !row.result_hash || !row.result_json
        || (isOutcome ? !['pending','delivering'].includes(row.consumption_state)
          : row.status !== 'ready' || ![null,'pending','delivering'].includes(row.consumption_state))) fail('result_not_ready');
    if (!row.result_json) fail('result_hash_mismatch');
    const descriptor = JSON.parse(row.result_json);
    // Reserve delivery from the immutable descriptor. File bytes are checked by
    // readResult after reservation so a damaged artifact can still produce a
    // durable, same-task integrity outcome instead of blocking later tasks.
    if (descriptor?.kind === 'file') {
      if (typeof descriptor.path !== 'string' || !descriptor.path.trim()
          || !Number.isSafeInteger(descriptor.bytes) || descriptor.bytes < 0
          || normalizeHash(descriptor.sha256, 'result_hash_mismatch') !== row.result_hash) fail('result_hash_mismatch');
    } else if (this.#normalizeResult(descriptor).hash !== row.result_hash) fail('result_hash_mismatch');
    if (row.consumption_state === 'delivering' && row.delivery_id) {
      return { status:'delivering', deliveryId:row.delivery_id, task:publicTask(row), resumed:true };
    }
    return this.#transaction(() => {
      const deliveryId = randomUUID();
      const changed = this.db.prepare(`UPDATE deferred_tasks SET consumption_state='delivering',delivery_id=?,delivery_send_started=?,updated_at=?
        WHERE task_id=? AND status=? AND (consumption_state IS NULL OR consumption_state='pending') AND result_id=? AND result_hash=?`)
        .run(deliveryId, trackSend ? 0 : null, this.clock(), taskId, row.status, row.result_id, row.result_hash).changes;
      if (changed !== 1) fail('delivery_prepare_conflict');
      return { status: 'delivering', deliveryId, task: publicTask(this.byTask.get(taskId)) };
    });
  }

  isUnsentDelivery(taskId,{scope,deliveryId}){
    const row=this.#task(taskId,scope);
    return row.consumption_state==='delivering'&&row.delivery_id===deliveryId&&row.delivery_send_started===0;
  }

  startDeliverySend(taskId,{scope,deliveryId,actionId}){
    this.#task(taskId,scope);
    return this.db.prepare(`UPDATE deferred_tasks SET delivery_send_started=1,
      delivery_action_id=coalesce(delivery_action_id,?),updated_at=?
      WHERE task_id=? AND consumption_state='delivering' AND delivery_id=? AND delivery_send_started IN (0,1)`)
      .run(actionId,this.clock(),taskId,deliveryId).changes===1;
  }

  recordDeliverySend(taskId,{scope,deliveryId,actionId,sendState,receiptId=null,reason=null}){
    this.#task(taskId,scope);
    if(!['not_started','accepted','rejected','unconfirmed'].includes(sendState)
        ||receiptId!==null&&(typeof receiptId!=='string'||!receiptId.trim()||receiptId.length>500)
        ||reason!==null&&(typeof reason!=='string'||!/^[A-Za-z0-9_.-]{1,100}$/.test(reason)))fail('send_evidence_invalid');
    const settled=sendState==='accepted'&&receiptId!==null?'SUCCEEDED'
      :['rejected','not_started'].includes(sendState)?'REJECTED':null;
    return this.db.prepare(`UPDATE deferred_tasks SET delivery_send_state=?,delivery_send_reason=?,delivery_send_receipt=?,
      receipt_state=CASE WHEN receipt_state='UNKNOWN' THEN coalesce(?,receipt_state) ELSE receipt_state END,
      receipt_id=CASE WHEN receipt_state='UNKNOWN' AND ?='SUCCEEDED' THEN ? ELSE receipt_id END,updated_at=?
      WHERE task_id=? AND delivery_id=? AND delivery_action_id=? AND delivery_send_started=1
      AND (delivery_send_state IS NULL OR delivery_send_state='unconfirmed')`)
      .run(sendState,reason,receiptId,settled,settled,receiptId,this.clock(),taskId,deliveryId,actionId).changes===1;
  }

  deferUnsentDelivery(taskId,{scope,deliveryId}){
    this.#task(taskId,scope);
    return this.db.prepare(`UPDATE deferred_tasks SET consumption_state='pending',delivery_id=NULL,
      delivery_retry_count=delivery_retry_count+1,updated_at=?
      WHERE task_id=? AND consumption_state='delivering' AND delivery_id=?
        AND delivery_send_started=0 AND delivery_retry_count=0`)
      .run(this.clock(),taskId,deliveryId).changes===1;
  }

  finishDelivery(taskId, { scope, deliveryId, receiptState, receiptId = null, roleConsumed = false, sendAccepted = false }) {
    const row = this.#task(taskId, scope);
    if (row.consumption_state !== 'delivering' || !deliveryId || row.delivery_id !== deliveryId || !row.result_id || !row.result_hash) fail('delivery_mismatch');
    if (!['SUCCEEDED','UNKNOWN','REJECTED','SILENT','NOT_ATTEMPTED'].includes(receiptState)) fail('receipt_state_invalid');
    if (receiptState==='NOT_ATTEMPTED'&&row.delivery_send_started!==0)fail('send_attempt_uncertain');
    if (typeof roleConsumed !== 'boolean') fail('role_consumed_invalid');
    if (typeof sendAccepted !== 'boolean' || sendAccepted && receiptState !== 'SUCCEEDED') fail('send_accepted_invalid');
    if(receiptState==='UNKNOWN'&&row.delivery_send_state==='accepted'&&row.delivery_send_receipt){
      receiptState='SUCCEEDED';receiptId=row.delivery_send_receipt;sendAccepted=true;
    }
    if(receiptState==='UNKNOWN'&&['rejected','not_started'].includes(row.delivery_send_state))receiptState='REJECTED';
    if (receiptState === 'SUCCEEDED' && !sendAccepted && (typeof receiptId !== 'string' || !receiptId.trim())) fail('receipt_id_required');
    if (receiptId !== null && (typeof receiptId !== 'string' || receiptId.length > 500)) fail('receipt_id_invalid');
    const status = receiptState==='SILENT'?'cancelled':receiptState === 'SUCCEEDED' ? 'delivered' : receiptState === 'UNKNOWN' ? 'unknown' : 'failed';
    const reason = status === 'unknown' ? 'delivery_unknown' : status === 'failed' ? 'delivery_rejected' : null;
    return this.#transaction(() => {
      const consumptionState = roleConsumed ? 'consumed' : 'attention';
      const changed = this.db.prepare(`UPDATE deferred_tasks SET consumption_state=?,receipt_state=?,receipt_id=?,updated_at=?
        WHERE task_id=? AND status=? AND consumption_state='delivering' AND delivery_id=? AND result_id=? AND result_hash=?`)
        .run(consumptionState, receiptState, receiptId, this.clock(), taskId, row.status, deliveryId, row.result_id, row.result_hash).changes;
      if (changed !== 1) fail('delivery_finish_conflict');
      const task=publicTask(this.byTask.get(taskId));return { status:roleConsumed?(status==='cancelled'?'silent':status==='delivered'?'delivered':status):'attention',
        executionStatus:task.status, consumptionState:task.consumptionState, receiptState, task };
    });
  }

  markClaimUnknown(taskId,{scope,claimId}){
    const row=this.#task(taskId,scope);
    if(row.status!=='claimed'||row.claim_id!==claimId)fail('claim_mismatch');
    const changed=this.db.prepare("UPDATE deferred_tasks SET status='unknown',unknown_reason='claim_outcome_unknown',updated_at=? WHERE task_id=? AND status='claimed' AND claim_id=?")
      .run(this.clock(),taskId,claimId).changes;
    if(changed!==1)fail('task_completion_conflict');
    return {status:'unknown',task:publicTask(this.byTask.get(taskId))};
  }

  interruptRun(runId, { scope, confirmedStopped = false, ownsTask = () => true }) {
    const route = normalizeScope(scope);
    if (typeof runId !== 'string' || !runId.trim()) fail('run_id_invalid');
    if (confirmedStopped !== true) fail('stop_confirmation_required');
    if (typeof ownsTask !== 'function') fail('task_owner_predicate_invalid');
    return this.#transaction(() => {
      const rows = this.db.prepare(`SELECT * FROM deferred_tasks WHERE session_id=? AND group_id=? AND bot_id=?
        AND config_version=? AND run_id=? AND status='claimed'`).all(
        route.sessionId, route.groupId, route.botId, route.configVersion, runId);
      const ownedRows = rows.filter(row => {
        try { return ownsTask(publicTask(row)) === true; }
        catch { return false; }
      });
      const now = this.clock();
      const uncertain = this.#normalizeResult({kind:'outcome',outcome:'uncertain',code:'claim_interrupted',
        summary:'任务执行被中断，结果无法确认。',effect_certainty:'uncertain'});
      const update = this.db.prepare(`UPDATE deferred_tasks SET status='unknown',result_id=?,result_hash=?,result_json=?,
        consumption_state='pending',unknown_reason='claim_interrupted',updated_at=?
        WHERE task_id=? AND run_id=? AND status='claimed' AND result_id IS NULL`);
      for (const row of ownedRows) update.run(`claim-interrupted:${row.task_id}`, uncertain.hash,
        JSON.stringify(uncertain.descriptor), now, row.task_id, runId);
      return { status: 'interrupted_unknown', taskIds: ownedRows.map(row => row.task_id), count: ownedRows.length };
    });
  }

  reconcile(taskId, { scope, decision, evidenceId, resultId = null, resultHash, result = null, receiptId = null }) {
    const row = this.#task(taskId, scope);
    if (row.status !== 'unknown') fail('task_not_unknown');
    if (typeof evidenceId !== 'string' || !evidenceId.trim() || evidenceId.length > 500) fail('reconcile_evidence_required');
    let status, reason = row.unknown_reason;
    let newResultId = row.result_id, newResultHash = row.result_hash, newResultJson = row.result_json, newReceiptId = row.receipt_id;
    let newConsumptionState = row.consumption_state;
    let newReceiptState = row.receipt_state;
    if (['claim_interrupted','claim_outcome_unknown'].includes(row.unknown_reason)) {
      if (decision === 'existing_result_found') {
        if (typeof resultId !== 'string' || !resultId.trim()
            || row.result_id && !isClaimInterruptedPlaceholder(row)) fail('reconcile_result_invalid');
        const normalizedResult = this.#normalizeResult(result);
        newResultHash = normalizedResult.hash;
        if (resultHash !== undefined && normalizeHash(resultHash, 'result_hash_invalid') !== newResultHash) fail('result_hash_mismatch');
        newResultJson = JSON.stringify(normalizedResult.descriptor); newResultId = resultId; status = normalizedResult.descriptor.kind==='outcome'
          ? normalizedResult.descriptor.outcome==='cancelled'?'cancelled':normalizedResult.descriptor.outcome==='uncertain'?'unknown':'failed'
          : 'ready'; newConsumptionState='pending';
      } else if (decision === 'no_result_do_not_regenerate') {
        status = 'cancelled'; reason = 'reconciled_no_result_no_regeneration'; newConsumptionState='consumed';
      } else fail('reconcile_decision_invalid');
    } else if (row.unknown_reason === 'delivery_unknown' || row.unknown_reason === 'delivery_interrupted') {
      if (decision === 'delivery_confirmed') {
        if (typeof receiptId !== 'string' || !receiptId.trim()) fail('reconcile_receipt_required');
        newReceiptId = receiptId; newReceiptState = 'SUCCEEDED'; status = 'delivered';
      } else if (decision === 'delivery_not_confirmed_do_not_retry') {
        newReceiptState = 'NOT_CONFIRMED'; status = 'failed'; reason = 'reconciled_delivery_unconfirmed_no_retry';
      } else fail('reconcile_decision_invalid');
    } else fail('reconcile_unknown_reason');
    return this.#transaction(() => {
      if (newResultId) this.#assertResultUnbound(newResultId, taskId);
      const changed = this.db.prepare(`UPDATE deferred_tasks SET status=?,result_id=?,result_hash=?,result_json=?,consumption_state=?,receipt_id=?,receipt_state=?,unknown_reason=?,
        reconcile_decision=?,reconcile_evidence_id=?,updated_at=? WHERE task_id=? AND status='unknown' AND unknown_reason=?`)
        .run(status, newResultId, newResultHash, newResultJson, newConsumptionState, newReceiptId, newReceiptState, reason, decision, evidenceId, this.clock(), taskId, row.unknown_reason).changes;
      if (changed !== 1) fail('reconcile_conflict');
      return { status, task: publicTask(this.byTask.get(taskId)) };
    });
  }

  close() { if (!this.closed) { this.db.close(); this.closed = true; } }
}
