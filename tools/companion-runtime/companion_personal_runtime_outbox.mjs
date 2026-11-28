import { createHash } from 'node:crypto';

const TERMINAL_STATES = new Set(['accepted', 'unknown', 'rejected', 'expired']);
const MAX_ID = 200;
const MAX_TEXT_BYTES = 8192;
const MAX_REASON = 300;

function boundedString(value, name, max = MAX_ID) {
  if (typeof value !== 'string' || value.length < 1 || value.length > max || /[\u0000-\u001f\u007f]/.test(value)) {
    throw new TypeError(`invalid_${name}`);
  }
  return value;
}

function timestamp(value, name) {
  const ms = typeof value === 'number' ? value : Date.parse(value);
  if (!Number.isFinite(ms) || ms < 0) throw new TypeError(`invalid_${name}`);
  return Math.trunc(ms);
}

function rowToObject(row) {
  if (!row) return null;
  return {
    id: row.id,
    eventId: row.event_id,
    actionId: row.action_id,
    sessionId: row.session_id,
    peerId: row.peer_id,
    slotId: row.slot_id,
    expiresAt: row.expires_at,
    text: row.text,
    createdAt: row.created_at,
    state: row.state,
    attemptAt: row.attempt_at,
    receiptId: row.receipt_id,
    reason: row.reason,
    settledAt: row.settled_at,
  };
}

/**
 * Local durable queue for personal-runtime delivery intents. `slotId` must be
 * stable for the originating wake event/day-slot; callers must not mint a new
 * slot id on each wake, or idempotency cannot suppress duplicate intent.
 * Text is intentionally stored only in this injected local SQLite database.
 */
export function createCompanionPersonalRuntimeOutbox(db) {
  if (!db || typeof db.exec !== 'function' || typeof db.prepare !== 'function') {
    throw new TypeError('sqlite_database_required');
  }

  db.exec(`
    CREATE TABLE IF NOT EXISTS companion_personal_runtime_outbox (
      event_id TEXT NOT NULL,
      action_id TEXT NOT NULL,
      session_id TEXT NOT NULL,
      peer_id TEXT NOT NULL,
      slot_id TEXT NOT NULL,
      id TEXT NOT NULL UNIQUE,
      expires_at INTEGER NOT NULL,
      text TEXT NOT NULL,
      created_at INTEGER NOT NULL,
      state TEXT NOT NULL CHECK (state IN ('pending','attempting','accepted','unknown','rejected','expired')),
      attempt_at INTEGER,
      receipt_id TEXT,
      reason TEXT,
      settled_at INTEGER,
      PRIMARY KEY (event_id, action_id, session_id, peer_id, slot_id)
    ) WITHOUT ROWID;
    CREATE INDEX IF NOT EXISTS companion_personal_runtime_outbox_pending
      ON companion_personal_runtime_outbox(state, expires_at, created_at);
    CREATE INDEX IF NOT EXISTS companion_personal_runtime_outbox_id
      ON companion_personal_runtime_outbox(id);
  `);

  const byId = db.prepare('SELECT * FROM companion_personal_runtime_outbox WHERE id=?');
  const insert = db.prepare(`INSERT OR IGNORE INTO companion_personal_runtime_outbox
    (event_id,action_id,session_id,peer_id,slot_id,id,expires_at,text,created_at,state)
    VALUES(?,?,?,?,?,?,?,?,?,'pending')`);
  const pending = db.prepare(`SELECT * FROM companion_personal_runtime_outbox
    WHERE state='pending' AND expires_at>? ORDER BY created_at,id LIMIT ?`);
  const expired = db.prepare(`SELECT * FROM companion_personal_runtime_outbox
    WHERE state='pending' AND expires_at<=? ORDER BY expires_at,created_at,id LIMIT ?`);
  const begin = db.prepare(`UPDATE companion_personal_runtime_outbox
    SET state='attempting', attempt_at=? WHERE id=? AND state='pending' AND expires_at>?`);
  const expirePending = db.prepare(`UPDATE companion_personal_runtime_outbox
    SET state='expired', settled_at=?, reason='expired_before_attempt'
    WHERE id=? AND state='pending' AND expires_at<=?`);
  const settlePendingExpired = db.prepare(`UPDATE companion_personal_runtime_outbox
    SET state='expired', reason=?, settled_at=?
    WHERE id=? AND state='pending' AND expires_at<=?`);
  const settleAttempt = db.prepare(`UPDATE companion_personal_runtime_outbox
    SET state=?, receipt_id=?, reason=?, settled_at=?
    WHERE id=? AND state='attempting'`);

  function get(id) {
    return rowToObject(byId.get(boundedString(id, 'id')));
  }

  return Object.freeze({
    enqueue({ eventId, actionId, sessionId, peerId, slotId, expiresAt, text, createdAt }) {
      const event = boundedString(eventId, 'event_id');
      const action = boundedString(actionId, 'action_id');
      const session = boundedString(sessionId, 'session_id');
      const peer = boundedString(peerId, 'peer_id');
      const slot = boundedString(slotId, 'slot_id');
      if (typeof text !== 'string' || Buffer.byteLength(text, 'utf8') > MAX_TEXT_BYTES) throw new TypeError('invalid_text');
      const expiry = timestamp(expiresAt, 'expires_at');
      const created = timestamp(createdAt, 'created_at');
      const id = createHash('sha256').update(JSON.stringify([event, action, session, peer, slot])).digest('hex');
      insert.run(event, action, session, peer, slot, id, expiry, text, created);
      const row = get(id);
      // A digest collision or key/id inconsistency must not silently bind text to another scope.
      if (!row || row.eventId !== event || row.actionId !== action || row.sessionId !== session || row.peerId !== peer || row.slotId !== slot) {
        throw new Error('outbox_scope_conflict');
      }
      return row;
    },

    listPending({ now, limit = 50 } = {}) {
      const current = timestamp(now, 'now');
      if (!Number.isInteger(limit) || limit < 1 || limit > 500) throw new TypeError('invalid_limit');
      return pending.all(current, limit).map(rowToObject);
    },

    listExpired({ now, limit = 50 } = {}) {
      const current = timestamp(now, 'now');
      if (!Number.isInteger(limit) || limit < 1 || limit > 500) throw new TypeError('invalid_limit');
      return expired.all(current, limit).map(rowToObject);
    },

    beginAttempt(id, now) {
      const current = timestamp(now, 'now');
      const result = begin.run(current, boundedString(id, 'id'), current);
      return { started: Number(result.changes) === 1, item: get(id) };
    },

    expire(id, now) {
      const current = timestamp(now, 'now');
      const result = expirePending.run(current, boundedString(id, 'id'), current);
      return { expired: Number(result.changes) === 1, item: get(id) };
    },

    settle(id, { state, receiptId = null, reason = null, at }) {
      const key = boundedString(id, 'id');
      const settled = timestamp(at, 'at');
      if (!TERMINAL_STATES.has(state)) throw new TypeError('invalid_state');
      const receipt = receiptId == null ? null : boundedString(receiptId, 'receipt_id');
      const safeReason = reason == null ? null : boundedString(reason, 'reason', MAX_REASON);
      let result;
      if (state === 'expired') {
        result = settlePendingExpired.run(safeReason ?? 'expired_before_attempt', settled, key, settled);
      } else {
        result = settleAttempt.run(state, receipt, safeReason, settled, key);
      }
      return { settled: Number(result.changes) === 1, item: get(key) };
    },

    lookup(id) { return get(id); },
  });
}
