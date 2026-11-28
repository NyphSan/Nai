import { randomUUID } from 'node:crypto';
import process from 'node:process';

const LIFECYCLE_STATES = new Set(['queued', 'started', 'settled', 'interrupted', 'cancelled']);
const TERMINAL_STATES = new Set(['settled', 'interrupted', 'cancelled']);
const METADATA_KEYS = ['kind', 'source_ref', 'task_id', 'result_id'];

function requiredText(value, name) {
  if (typeof value !== 'string' || value.length === 0) throw new TypeError(`${name} must be a non-empty string`);
  return value;
}

function optionalText(value, name) {
  if (value == null) return null;
  if (typeof value !== 'string' || value.length === 0) throw new TypeError(`${name} must be a non-empty string or null`);
  return value;
}

function plain(row) {
  if (!row) return null;
  return { ...row, seq: Number(row.seq) };
}

function sameMetadata(row, input) {
  return METADATA_KEYS.every(key => (row[key] ?? null) === input[key]);
}

function claimContended(error) {
  if (error?.code !== 'ERR_SQLITE_ERROR') return false;
  const category = error.errcode & 255;
  return category === 5 || category === 6
    || (category === 19 && /index 'companion_event_fifo_one_active'/.test(error.message));
}

/**
 * Durable metadata-only FIFO sharing an existing worker SQLite database.
 * The event body is deliberately not accepted or persisted by this API.
 */
export function createEventFifo({ db, scope, clock = () => new Date().toISOString(), globalOrder = false }) {
  if (!db || typeof db.exec !== 'function' || typeof db.prepare !== 'function') {
    throw new TypeError('db must be an open node:sqlite DatabaseSync-compatible handle');
  }
  // SQLite locks are brief across worker processes; wait for the current transaction instead of failing the turn.
  db.exec('PRAGMA busy_timeout=5000');
  requiredText(scope, 'scope');
  if (typeof clock !== 'function') throw new TypeError('clock must be a function');

  db.exec(`
    CREATE TABLE IF NOT EXISTS companion_event_fifo (
      seq INTEGER PRIMARY KEY AUTOINCREMENT,
      scope TEXT NOT NULL,
      event_id TEXT NOT NULL,
      kind TEXT NOT NULL,
      source_ref TEXT,
      task_id TEXT,
      result_id TEXT,
      run_id TEXT,
      enqueue_owner_pid INTEGER,
      claim_owner_pid INTEGER,
      claim_token TEXT,
      state TEXT NOT NULL CHECK (state IN ('queued','started','settled','interrupted','cancelled')),
      execution_state TEXT,
      send_state TEXT,
      receipt_id TEXT,
      reconciliation_reason TEXT,
      created_at TEXT NOT NULL,
      claimed_at TEXT,
      settled_at TEXT,
      UNIQUE (scope, event_id)
    );
    CREATE INDEX IF NOT EXISTS companion_event_fifo_scope_seq
      ON companion_event_fifo(scope, seq);
    CREATE INDEX IF NOT EXISTS companion_event_fifo_open_seq
      ON companion_event_fifo(seq) WHERE state IN ('queued','started');
  `);
  const columns = new Set(db.prepare('PRAGMA table_info(companion_event_fifo)').all().map(column => column.name));
  if (!columns.has('enqueue_owner_pid')) db.exec('ALTER TABLE companion_event_fifo ADD COLUMN enqueue_owner_pid INTEGER');
  if (!columns.has('claim_owner_pid')) db.exec('ALTER TABLE companion_event_fifo ADD COLUMN claim_owner_pid INTEGER');
  if (!columns.has('claim_token')) db.exec('ALTER TABLE companion_event_fifo ADD COLUMN claim_token TEXT');

  const selectEvent = db.prepare('SELECT * FROM companion_event_fifo WHERE scope = ? AND event_id = ?');
  const insertEvent = db.prepare(`
    INSERT INTO companion_event_fifo
      (scope,event_id,kind,source_ref,task_id,result_id,state,created_at)
    VALUES (?,?,?,?,?,?,'queued',?)
    ON CONFLICT(scope,event_id) DO NOTHING
  `);
  const eligible = "state IN ('queued','started') AND COALESCE(reconciliation_reason,'')<>'owner_recovery_pending'";
  const selectHead = db.prepare(`
    SELECT * FROM companion_event_fifo WHERE scope = ? AND ${eligible}
    ORDER BY seq LIMIT 1
  `);
  const selectGlobalHead = db.prepare(`
    SELECT *
    FROM companion_event_fifo WHERE ${eligible} ORDER BY seq LIMIT 1
  `);
  const selectGlobalStarted = db.prepare(`
    SELECT * FROM companion_event_fifo WHERE state='started' AND ${eligible} ORDER BY seq LIMIT 1
  `);
  db.exec(`CREATE TABLE IF NOT EXISTS companion_event_ready (
    scope TEXT PRIMARY KEY, seq INTEGER NOT NULL, first_at TEXT NOT NULL, last_at TEXT NOT NULL
  ) WITHOUT ROWID`);
  // Also fences mixed-version workers at the database boundary. An old worker
  // issuing a conflicting claim rolls back before it can start any action.
  if (globalOrder) db.exec(`CREATE UNIQUE INDEX IF NOT EXISTS companion_event_fifo_one_active
    ON companion_event_fifo((1)) WHERE state='started' AND COALESCE(reconciliation_reason,'')<>'owner_recovery_pending'`);
  const advertise = db.prepare(`INSERT INTO companion_event_ready(scope,seq,first_at,last_at) VALUES(?,?,?,?)
    ON CONFLICT(scope) DO UPDATE SET seq=excluded.seq, last_at=excluded.last_at,
      first_at=CASE WHEN seq=excluded.seq AND last_at>=? AND last_at<=excluded.last_at THEN first_at ELSE excluded.first_at END`);
  const oldestReady = db.prepare(`SELECT r.scope,r.seq FROM companion_event_ready r JOIN companion_event_fifo e
    ON e.scope=r.scope AND e.seq=r.seq WHERE r.last_at BETWEEN ? AND ? AND e.state='queued'
    AND COALESCE(e.reconciliation_reason,'')<>'owner_recovery_pending'
    AND NOT EXISTS (SELECT 1 FROM companion_event_fifo h WHERE h.scope=e.scope AND h.seq<e.seq
      AND h.state IN ('queued','started') AND COALESCE(h.reconciliation_reason,'')<>'owner_recovery_pending')
    ORDER BY r.first_at,r.seq LIMIT 1`);
  const clearReady = db.prepare('DELETE FROM companion_event_ready WHERE scope=?');
  const claimOwnerPid = process.pid;

  function enqueue({ eventId, kind, sourceRef = null, taskId = null, resultId = null } = {}) {
    const input = {
      event_id: requiredText(eventId, 'eventId'),
      kind: requiredText(kind, 'kind'),
      source_ref: optionalText(sourceRef, 'sourceRef'),
      task_id: optionalText(taskId, 'taskId'),
      result_id: optionalText(resultId, 'resultId'),
    };
    db.exec('BEGIN IMMEDIATE');
    try {
      const inserted = insertEvent.run(scope, input.event_id, input.kind, input.source_ref, input.task_id, input.result_id, requiredText(clock(), 'clock result'));
      if (Number(inserted.changes) === 1) {
        db.prepare('UPDATE companion_event_fifo SET enqueue_owner_pid=? WHERE scope=? AND event_id=?')
          .run(claimOwnerPid, scope, input.event_id);
      }
      const row = plain(selectEvent.get(scope, input.event_id));
      if (!sameMetadata(row, input)) throw new Error(`eventId metadata conflict for scope ${scope}`);
      db.exec('COMMIT');
      return { inserted: Number(inserted.changes) === 1, duplicate: Number(inserted.changes) === 0, seq: row.seq, state: row.state, event: row };
    } catch (error) {
      db.exec('ROLLBACK');
      throw error;
    }
  }

  function claimNext({ expectedEventId } = {}) {
    const expected = optionalText(expectedEventId, 'expectedEventId');
    let transactionOpen = false;
    try {
      db.exec('BEGIN IMMEDIATE');
      transactionOpen = true;
      // The shared store serializes started turns. Each worker is the only
      // authority for its own queued rows, which therefore order per scope.
      const own = plain(selectHead.get(scope));
      const started = globalOrder ? selectGlobalStarted.get() : null;
      const head = plain(started ?? own);
      const readyAt = requiredText(clock(), 'clock result');
      const readyStamp = Date.parse(readyAt);
      const cutoff = Number.isFinite(readyStamp) ? new Date(readyStamp - 2_000).toISOString() : null;
      if (globalOrder && cutoff && own?.state === 'queued' && (!expected || own.event_id === expected)) {
        // Only an exact head this worker has requested is ready. A stale
        // advertisement expires without altering the original event row.
        advertise.run(scope, own.seq, readyAt, readyAt, cutoff);
      }
      if (!head) {
        db.exec('COMMIT');
        return { event: null, blocked: false, reason: null };
      }
      if (globalOrder && head.scope !== scope) {
        db.exec('COMMIT');
        return { event: null, blocked: true, reason: 'foreign_scope', head };
      }
      if (expected && head.event_id !== expected) {
        db.exec('COMMIT');
        return { event: head, blocked: true, reason: 'head_changed' };
      }
      if (head.state === 'started') {
        db.exec('COMMIT');
        return { event: head, blocked: true, reason: 'reconciliation_required', head };
      }
      const winner = globalOrder && cutoff ? oldestReady.get(cutoff, readyAt) : null;
      if (winner && winner.scope !== scope) {
        db.exec('COMMIT');
        return { event:null, blocked:true, reason:'ready_turn_wait' };
      }
      db.prepare(`UPDATE companion_event_fifo SET state='started', claimed_at=?,claim_owner_pid=?,claim_token=?
        WHERE scope=? AND event_id=? AND state='queued'`).run(readyAt, claimOwnerPid, randomUUID(), scope, head.event_id);
      if (globalOrder) clearReady.run(scope);
      const claimed = plain(selectEvent.get(scope, head.event_id));
      db.exec('COMMIT');
      return { event: claimed, blocked: false, reason: null };
    } catch (error) {
      if (transactionOpen) db.exec('ROLLBACK');
      if (claimContended(error)) return { event: null, blocked: true, reason: 'claim_contended' };
      throw error;
    }
  }

  function settle(eventId, { state = 'settled', executionState = null, sendState = null, receiptId = null, runId = null, allowQueued = false, expectedClaimToken = null } = {}) {
    const id = requiredText(eventId, 'eventId');
    if (!TERMINAL_STATES.has(state)) throw new TypeError(`state must be one of: ${[...TERMINAL_STATES].join(', ')}`);
    const values = [
      state,
      optionalText(executionState, 'executionState'),
      optionalText(sendState, 'sendState'),
      optionalText(receiptId, 'receiptId'),
      optionalText(runId, 'runId'),
      requiredText(clock(), 'clock result'),
    ];
    db.exec('BEGIN IMMEDIATE');
    try {
      const current = selectEvent.get(scope, id);
      if (!current) {
        db.exec('COMMIT');
        return { changed: false, event: null };
      }
      if (expectedClaimToken !== null && (current.state !== 'started' || current.claim_token !== expectedClaimToken)) {
        db.exec('COMMIT');
        return { changed:false, event:plain(current), reason:'claim_changed' };
      }
      if (TERMINAL_STATES.has(current.state)) {
        const same = current.state === values[0]
          && (current.execution_state ?? null) === values[1]
          && (current.send_state ?? null) === values[2]
          && (current.receipt_id ?? null) === values[3]
          && (current.run_id ?? null) === values[4];
        if (!same) throw new Error(`event ${id} is already terminal as ${current.state}`);
        db.exec('COMMIT');
        return { changed: false, event: plain(current) };
      }
      if (current.state === 'queued' && allowQueued !== true) {
        throw new Error(`event ${id} is queued; allowQueued:true requires authoritative ledger reconciliation`);
      }
      const result = db.prepare(`UPDATE companion_event_fifo SET state=?,execution_state=?,send_state=?,receipt_id=?,run_id=?,settled_at=?
        WHERE scope=? AND event_id=? AND state IN ('queued','started')${allowQueued === true ? '' : " AND state='started'"}`)
        .run(...values, scope, id);
      const event = plain(selectEvent.get(scope, id));
      db.exec('COMMIT');
      return { changed: Number(result.changes) === 1, event };
    } catch (error) {
      db.exec('ROLLBACK');
      throw error;
    }
  }

  function reconcileStarted({ resolve } = {}) {
    if (typeof resolve !== 'function') throw new TypeError('resolve callback is required for explicit started-event reconciliation');
    const started = db.prepare(`SELECT * FROM companion_event_fifo WHERE scope=? AND state='started' ORDER BY seq`).all(scope).map(plain);
    const results = [];
    for (const event of started) {
      // Caller must consult the worker's authoritative input/task ledgers and return an explicit decision.
      const decision = resolve(event);
      if (!decision || !['settle', 'requeue', 'keep'].includes(decision.action)) {
        throw new TypeError(`resolver returned an invalid decision for ${event.event_id}`);
      }
      if (decision.action === 'keep') {
        results.push({ eventId: event.event_id, action: 'keep', event: plain(selectEvent.get(scope, event.event_id)) });
        continue;
      }
      if (decision.action === 'settle') {
        const settlement = decision.settlement ?? {};
        const out = settle(event.event_id, settlement);
        results.push({ eventId: event.event_id, action: 'settle', event: out.event });
        continue;
      }
      const reason = requiredText(decision.reason, 'reconciliation reason');
      const changed = db.prepare(`UPDATE companion_event_fifo SET state='queued',reconciliation_reason=?,claim_owner_pid=NULL,claim_token=NULL
        ,enqueue_owner_pid=?
        WHERE scope=? AND event_id=? AND state='started'`).run(reason, claimOwnerPid, scope, event.event_id);
      results.push({ eventId: event.event_id, action: 'requeue', changed: Number(changed.changes) === 1, event: plain(selectEvent.get(scope, event.event_id)) });
    }
    return results;
  }

  function abandonDeadHead({ seq, expectedPid, isDead } = {}) {
    if (!globalOrder) throw new TypeError('abandonDeadHead requires globalOrder:true');
    if (!Number.isSafeInteger(seq) || seq < 1) throw new TypeError('seq must be a positive safe integer');
    if (!Number.isSafeInteger(expectedPid) || expectedPid < 1) throw new TypeError('expectedPid must be a positive process ID');
    if (typeof isDead !== 'function') throw new TypeError('isDead callback is required for verified process-death evidence');
    db.exec('BEGIN IMMEDIATE');
    try {
      const head = plain(selectGlobalStarted.get() ?? selectGlobalHead.get());
      if (!head || head.seq !== seq) {
        db.exec('COMMIT');
        return { changed: false, reason: 'head_changed', event: head };
      }
      const ownerPid = head.state === 'started' ? head.claim_owner_pid : head.enqueue_owner_pid;
      if (ownerPid !== expectedPid) {
        db.exec('COMMIT');
        return { changed: false, reason: 'owner_mismatch', event: head };
      }
      if (isDead(expectedPid) !== true) {
        db.exec('COMMIT');
        return { changed: false, reason: 'owner_not_confirmed_dead', event: head };
      }
      const updated = db.prepare(`UPDATE companion_event_fifo
        SET reconciliation_reason='owner_recovery_pending'
        WHERE seq=? AND scope=? AND event_id=? AND state=?
          AND ((state='started' AND claim_owner_pid=?) OR (state='queued' AND enqueue_owner_pid=?))`)
        .run(head.seq, head.scope, head.event_id, head.state, expectedPid, expectedPid);
      const event = plain(db.prepare('SELECT * FROM companion_event_fifo WHERE seq=?').get(seq));
      db.exec('COMMIT');
      return { changed: Number(updated.changes) === 1, reason: Number(updated.changes) === 1 ? null : 'head_changed', event };
    } catch (error) {
      db.exec('ROLLBACK');
      throw error;
    }
  }

  function restoreQueued(eventId) {
    const id = requiredText(eventId, 'eventId');
    db.prepare(`UPDATE companion_event_fifo SET enqueue_owner_pid=?,reconciliation_reason='original_source_recovered'
      WHERE scope=? AND event_id=? AND state='queued' AND reconciliation_reason='owner_recovery_pending'`).run(claimOwnerPid,scope,id);
  }

  function releaseQueued() {
    if (globalOrder) clearReady.run(scope);
    db.prepare(`UPDATE companion_event_fifo SET reconciliation_reason='owner_recovery_pending'
      WHERE scope=? AND state='queued' AND enqueue_owner_pid=?`).run(scope,claimOwnerPid);
  }

  function holdQueued(eventId) {
    db.prepare(`UPDATE companion_event_fifo SET reconciliation_reason='owner_recovery_pending'
      WHERE scope=? AND event_id=? AND state='queued'`).run(scope,requiredText(eventId,'eventId'));
  }

  function peek(limit = 100) {
    if (!Number.isInteger(limit) || limit < 0) throw new TypeError('limit must be a non-negative integer');
    return db.prepare('SELECT * FROM companion_event_fifo WHERE scope=? ORDER BY seq LIMIT ?').all(scope, limit).map(plain);
  }

  function pending() {
    return db.prepare(`SELECT * FROM companion_event_fifo WHERE scope=? AND state IN ('queued','started') ORDER BY seq`).all(scope).map(plain);
  }

  function trace(eventId) {
    return plain(selectEvent.get(scope, requiredText(eventId, 'eventId')));
  }

  return { enqueue, claimNext, settle, reconcileStarted, abandonDeadHead, restoreQueued, releaseQueued, holdQueued, peek, pending, trace, scope, claimOwner: { pid: claimOwnerPid } };
}

export const eventFifoStates = Object.freeze([...LIFECYCLE_STATES]);

