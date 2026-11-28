import fs from 'node:fs';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';

const KEY_RE = /^[pn][0-9a-z]+$/;
const HASH_RE = /^[a-f0-9]{64}$/;
const ACCEPTED = 'accepted';
const ACTION_ID_RE = /^act_[0-9a-f]{64}$/;
const ACTION_KINDS = new Set(['reply','close','start_task']);
const ACTION_STATUSES = new Set(['accepted','unknown','silent','refused','attempting']);
const ACTION_STATES = new Set(['in_flight','terminal']);
const SEND_STATES = new Set(['not_started','rejected','accepted','unconfirmed']);

function validActorMetadata(job) {
  if (job.actor_protocol !== 2) return job.actor_protocol === undefined && job.turn_closed === undefined && job.actor_actions === undefined;
  if (typeof job.turn_closed !== 'boolean' || !Array.isArray(job.actor_actions) || job.actor_actions.length > 8) return false;
  const seen = new Set();
  return job.actor_actions.every(row => {
    if (!row || typeof row !== 'object' || Array.isArray(row)
        || Object.keys(row).some(key => !['action_id','kind','status','receipt_id','task_id','action_state','send_state','safe_reason'].includes(key))
        || typeof row.action_id !== 'string' || !ACTION_ID_RE.test(row.action_id) || seen.has(row.action_id)
        || !ACTION_KINDS.has(row.kind)
        || (row.action_state !== undefined && !ACTION_STATES.has(row.action_state))
        || (row.send_state !== undefined && !SEND_STATES.has(row.send_state))
        || (row.safe_reason !== undefined && (typeof row.safe_reason !== 'string' || !/^[A-Za-z0-9_.-]{1,100}$/.test(row.safe_reason)))
        || !(ACTION_STATUSES.has(row.status) || (row.kind === 'start_task' && row.status === 'queued'))) return false;
    seen.add(row.action_id);
    return (row.receipt_id === undefined || typeof row.receipt_id === 'string' && row.receipt_id.length <= 200 && !/[\u0000-\u001f]/.test(row.receipt_id))
      && (row.task_id === undefined || typeof row.task_id === 'string' && row.task_id.length <= 200 && !/[\u0000-\u001f]/.test(row.task_id));
  });
}

function decodeReceipt(raw) {
  if (!raw) return { memoryReceipt: null, actor: null };
  const value = JSON.parse(raw);
  if (value && typeof value === 'object' && !Array.isArray(value) && value.schema === 'companion_private_receipt_v2') {
    return { memoryReceipt: value.memory_receipt ?? null, actor: {
      actor_protocol: 2, turn_closed: value.turn_closed === true, actor_actions: Array.isArray(value.actor_actions) ? value.actor_actions : [],
    } };
  }
  return { memoryReceipt: value, actor: null };
}

function encodeReceipt(job, priorRaw = null) {
  const prior = decodeReceipt(priorRaw);
  const memoryReceipt = job.memory_receipt ?? prior.memoryReceipt;
  if (job.actor_protocol !== 2) return memoryReceipt == null ? null : JSON.stringify(memoryReceipt);
  const byId = new Map((prior.actor?.actor_actions ?? []).map(row => [row.action_id, row]));
  for (const row of job.actor_actions) byId.set(row.action_id, row);
  return JSON.stringify({ schema: 'companion_private_receipt_v2',
    ...(memoryReceipt != null ? { memory_receipt: memoryReceipt } : {}),
    actor_protocol: 2, turn_closed: job.turn_closed === true || prior.actor?.turn_closed === true,
    actor_actions: [...byId.values()].slice(-8),
  });
}

function validAcceptedJob(job, key) {
  return !!job && job.key === key && job.status === ACCEPTED && KEY_RE.test(key)
    && typeof job.input_sha256 === 'string' && HASH_RE.test(job.input_sha256)
    && typeof job.created_at === 'string' && Number.isFinite(Date.parse(job.created_at))
    && validActorMetadata(job);
}

export class AcceptedJobLedger {
  constructor(base, threadId, routeHash) {
    this.file = path.join(base, 'accepted-ledger.sqlite');
    this.db = new DatabaseSync(this.file);
    this.db.exec('PRAGMA journal_mode=DELETE; PRAGMA synchronous=FULL; PRAGMA busy_timeout=5000;');
    this.db.exec('CREATE TABLE IF NOT EXISTS ledger_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID');
    this.db.exec('CREATE TABLE IF NOT EXISTS accepted_events (key TEXT PRIMARY KEY, input_sha256 TEXT NOT NULL, accepted_at TEXT NOT NULL, thread_id TEXT NOT NULL, receipt_json TEXT) WITHOUT ROWID');
    const existing = this.db.prepare("SELECT value FROM ledger_meta WHERE key='thread_id'").get();
    if (existing && existing.value !== threadId) throw new Error('ledger_identity_mismatch');
    const route = this.db.prepare("SELECT value FROM ledger_meta WHERE key='route_hash'").get();
    if (route && route.value !== routeHash) throw new Error('ledger_identity_mismatch');
    if (!existing) {
      this.db.exec('BEGIN IMMEDIATE');
      try {
        this.db.prepare("INSERT OR IGNORE INTO ledger_meta(key,value) VALUES('role','qq_private_worker')").run();
        this.db.prepare("INSERT OR IGNORE INTO ledger_meta(key,value) VALUES('thread_id',?)").run(threadId);
        this.db.prepare("INSERT OR IGNORE INTO ledger_meta(key,value) VALUES('route_hash',?)").run(routeHash);
        this.db.exec('COMMIT');
      } catch (error) { this.db.exec('ROLLBACK'); throw error; }
    }
    this.threadId = threadId;
    this.lookupStmt = this.db.prepare('SELECT input_sha256, thread_id, receipt_json FROM accepted_events WHERE key=?');
    this.putStmt = this.db.prepare('INSERT OR IGNORE INTO accepted_events(key,input_sha256,accepted_at,thread_id,receipt_json) VALUES(?,?,?,?,?)');
    this.updateReceiptStmt = this.db.prepare('UPDATE accepted_events SET receipt_json=? WHERE key=? AND input_sha256=? AND thread_id=?');
  }

  lookup(key) {
    if (!KEY_RE.test(key)) return { status: 'invalid' };
    const row = this.lookupStmt.get(key);
    if (!row) return { status: 'not_found' };
    let decoded;try{decoded=decodeReceipt(row.receipt_json);}catch{return {status:'unavailable'};}
    return { status: 'found', input_sha256: row.input_sha256, thread_id: row.thread_id,
      ...(decoded.actor??{}), ...(decoded.memoryReceipt!=null?{memory_receipt:decoded.memoryReceipt}:{}) };
  }

  record(job, key = job?.key) {
    if (!validAcceptedJob(job, key)) return { status: 'invalid_job' };
    this.db.exec('BEGIN IMMEDIATE');
    try {
      const found = this.lookupStmt.get(key);
      if (found && (found.input_sha256 !== job.input_sha256 || found.thread_id !== this.threadId)) {
        this.db.exec('ROLLBACK');
        return { status: 'conflict' };
      }
      const receiptJson=encodeReceipt(job,found?.receipt_json??null);
      if (!found) this.putStmt.run(key, job.input_sha256, job.created_at, this.threadId, receiptJson);
      else if (job.actor_protocol === 2) {
        if (receiptJson!==found.receipt_json) this.updateReceiptStmt.run(receiptJson,key,job.input_sha256,this.threadId);
      }
      const verify = this.lookupStmt.get(key);
      if (!verify || verify.input_sha256 !== job.input_sha256 || verify.thread_id !== this.threadId
          || job.actor_protocol===2&&verify.receipt_json!==receiptJson) throw new Error('readback_failed');
      this.db.exec('COMMIT');
      const committed = this.lookupStmt.get(key);
      if (!committed || committed.input_sha256 !== job.input_sha256 || committed.thread_id !== this.threadId
          || job.actor_protocol===2&&committed.receipt_json!==receiptJson) return { status: 'readback_failed' };
      return { status: 'recorded' };
    } catch (error) {
      try { this.db.exec('ROLLBACK'); } catch {}
      if (error?.message === 'readback_failed') return { status: 'readback_failed' };
      throw error;
    }
  }

  close() { this.db.close(); }
}

export function reconcileAcceptedFiles(eventsDir, ledger, readJob, unlink = fs.unlinkSync) {
  let archived = 0;
  for (const name of fs.readdirSync(eventsDir)) {
    if (!/^[pn][0-9a-z]+\.json$/.test(name)) continue;
    const key = name.slice(0, -5);
    const job = readJob(key);
    if (!job || job.status !== ACCEPTED) continue;
    const result = ledger.record(job, key);
    if (result.status !== 'recorded') throw new Error(result.status);
    // Only remove after SQLite commit and exact readback.
    unlink(path.join(eventsDir, name));
    archived++;
  }
  return archived;
}

// The worker removes accepted job files after the original ledger commits.
export function readPrivateEventJob(store, key) {
  const live = store.read(key);
  if (live) return live;
  const archived = store.ledger.lookup(key);
  if (archived.status === 'unavailable') return { status: 'unknown' };
  if (archived.status !== 'found' || archived.thread_id !== store.ledger.threadId) return null;

  let runId = null;
  try {
    const rows = store.ledger.db.prepare(`SELECT run_id FROM visible_agent_runs
      WHERE source='qq_private' AND route='owner' AND task_ref=? AND request_id=? AND status='completed' LIMIT 2`).all(key,`source:${key}`);
    if (rows.length === 1) runId = rows[0].run_id;
  } catch { /* The accepted ledger is authoritative even without optional run linkage. */ }
  return { ...archived, status: 'accepted', agent_run_id: runId, agent_task_ref:runId?key:null };
}
