import { createHash, randomUUID } from 'node:crypto';

const HASH_RE = /^[a-f0-9]{64}$/;

export class AutonomousDeliveryError extends Error {
  constructor(code) { super(code); this.name = 'AutonomousDeliveryError'; this.code = code; }
}

function fail(code) { throw new AutonomousDeliveryError(code); }

function canonical(value) {
  if (value === null || typeof value === 'string' || typeof value === 'boolean') return JSON.stringify(value);
  if (typeof value === 'number' && Number.isFinite(value)) return JSON.stringify(value);
  if (Array.isArray(value)) return `[${value.map(canonical).join(',')}]`;
  if (value && typeof value === 'object' && Object.getPrototypeOf(value) === Object.prototype) {
    return `{${Object.keys(value).sort().map(key => `${JSON.stringify(key)}:${canonical(value[key])}`).join(',')}}`;
  }
  fail('input_not_json');
}

function digest(value) { return createHash('sha256').update(value, 'utf8').digest('hex'); }

function normalizeId(value, code) {
  if (typeof value !== 'string' && typeof value !== 'number') fail(code);
  const result = String(value).trim();
  if (!result || result.length > 200 || /[\u0000-\u001f]/.test(result)) fail(code);
  return result;
}

function normalizeTarget(target) {
  if (!target || typeof target !== 'object' || Array.isArray(target)) fail('target_invalid');
  const botId = normalizeId(target.botId, 'target_invalid');
  if (target.kind === 'private') {
    const keys = Object.keys(target).sort().join(',');
    if (keys !== 'botId,kind,peerId') fail('target_invalid');
    return { kind: 'private', botId, peerId: normalizeId(target.peerId, 'target_invalid') };
  }
  if (target.kind === 'qzone') {
    const allowed = new Set(['kind', 'botId', 'visibility', 'targetUins']);
    if (Object.keys(target).some(key => !allowed.has(key))) fail('target_invalid');
    const normalized = { kind: 'qzone', botId };
    if (target.visibility !== undefined) {
      if (!Number.isSafeInteger(target.visibility)) fail('target_invalid');
      normalized.visibility = target.visibility;
    }
    if (target.targetUins !== undefined) {
      if (!Array.isArray(target.targetUins) || target.targetUins.some(value => typeof value !== 'string')) fail('target_invalid');
      normalized.targetUins = [...new Set(target.targetUins.map(value => normalizeId(value, 'target_invalid')))].sort();
    }
    return normalized;
  }
  fail('target_kind_invalid');
}

function publicRow(row) {
  if (!row) return null;
  const durableState = row.state;
  return {
    taskId: row.task_id,
    artifactSha256: row.artifact_sha256,
    targetKind: row.target_kind,
    target: JSON.parse(row.target_json),
    deliveryId: row.delivery_id,
    // An interrupted send remains durably attempted and is presented as unknown.
    state: durableState === 'attempted' ? 'unknown' : durableState,
    attempted: row.attempted === 1,
    receipt: row.receipt_json ? JSON.parse(row.receipt_json) : null,
    reason: row.reason ?? (durableState === 'attempted' ? 'attempt_interrupted' : null),
    createdAt: row.created_at,
    updatedAt: row.updated_at,
  };
}

export function createAutonomousDeliveryStore(db, { clock = () => new Date().toISOString() } = {}) {
  if (!db || typeof db.exec !== 'function' || typeof db.prepare !== 'function') fail('database_invalid');
  const taskColumns = new Set(db.prepare('PRAGMA table_info(deferred_tasks)').all().map(row => row.name));
  if (!taskColumns.has('task_id')) fail('deferred_tasks_schema_missing');
  db.exec(`
    CREATE TABLE IF NOT EXISTS companion_autonomous_deliveries (
      task_id TEXT NOT NULL,
      target_kind TEXT NOT NULL CHECK(target_kind IN ('private','qzone')),
      artifact_sha256 TEXT NOT NULL CHECK(length(artifact_sha256)=64),
      target_json TEXT NOT NULL,
      target_hash TEXT NOT NULL,
      delivery_id TEXT NOT NULL UNIQUE,
      state TEXT NOT NULL CHECK(state IN ('pending','attempted','accepted','unknown','unavailable','rejected')),
      attempted INTEGER NOT NULL DEFAULT 0 CHECK(attempted IN (0,1)),
      receipt_json TEXT,
      reason TEXT,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL,
      PRIMARY KEY(task_id,target_kind),
      FOREIGN KEY(task_id) REFERENCES deferred_tasks(task_id) ON DELETE RESTRICT
    ) WITHOUT ROWID;
    CREATE TABLE IF NOT EXISTS companion_autonomous_delivery_approvals (
      task_id TEXT PRIMARY KEY,
      artifact_sha256 TEXT NOT NULL CHECK(length(artifact_sha256)=64),
      approved_text TEXT NOT NULL,
      created_at TEXT NOT NULL
    ) WITHOUT ROWID;
  `);

  const byTask = db.prepare('SELECT * FROM companion_autonomous_deliveries WHERE task_id=? ORDER BY target_kind');
  const byTarget = db.prepare('SELECT * FROM companion_autonomous_deliveries WHERE task_id=? AND target_kind=?');
  const approvalByTask = db.prepare('SELECT artifact_sha256,approved_text FROM companion_autonomous_delivery_approvals WHERE task_id=?');

  function transaction(work) {
    db.exec('BEGIN IMMEDIATE');
    try { const value = work(); db.exec('COMMIT'); return value; }
    catch (error) { try { db.exec('ROLLBACK'); } catch {} throw error; }
  }

  function bind({ taskId, artifactSha256, targets }) {
    taskId = normalizeId(taskId, 'task_id_invalid');
    if (typeof artifactSha256 !== 'string' || !HASH_RE.test(artifactSha256)) fail('artifact_hash_invalid');
    if (!Array.isArray(targets) || targets.length < 1 || targets.length > 2) fail('targets_invalid');
    const normalized = targets.map(normalizeTarget).sort((a, b) => a.kind.localeCompare(b.kind));
    if (new Set(normalized.map(target => target.kind)).size !== normalized.length) fail('target_duplicate');
    const task = db.prepare('SELECT task_id FROM deferred_tasks WHERE task_id=?').get(taskId);
    if (!task) fail('task_not_found');
    const now = clock();
    return transaction(() => {
      const existing = byTask.all(taskId);
      if (existing.length) {
        const prior = existing.map(row => ({ kind: row.target_kind, ...JSON.parse(row.target_json) }));
        if (existing.some(row => row.artifact_sha256 !== artifactSha256)
            || canonical(prior) !== canonical(normalized)) fail('binding_conflict');
        return { status: 'duplicate', deliveries: existing.map(publicRow) };
      }
      const insert = db.prepare(`INSERT INTO companion_autonomous_deliveries(
        task_id,target_kind,artifact_sha256,target_json,target_hash,delivery_id,state,attempted,created_at,updated_at
      ) VALUES(?,?,?,?,?,?,'pending',0,?,?)`);
      for (const target of normalized) {
        const targetJson = canonical(target);
        insert.run(taskId, target.kind, artifactSha256, targetJson, digest(targetJson), randomUUID(), now, now);
      }
      return { status: 'bound', deliveries: byTask.all(taskId).map(publicRow) };
    });
  }

  async function deliver({ taskId, artifactSha256, targetKind, send }) {
    taskId = normalizeId(taskId, 'task_id_invalid');
    if (typeof artifactSha256 !== 'string' || !HASH_RE.test(artifactSha256)) fail('artifact_hash_invalid');
    if (!['private', 'qzone'].includes(targetKind)) fail('target_kind_invalid');
    if (typeof send !== 'function') fail('send_invalid');
    const row = byTarget.get(taskId, targetKind);
    if (!row) fail('delivery_not_bound');
    if (row.artifact_sha256 !== artifactSha256) fail('artifact_hash_conflict');
    const attemptAt = clock();
    const claimed = transaction(() => db.prepare(`UPDATE companion_autonomous_deliveries
      SET state='attempted',attempted=1,updated_at=?
      WHERE task_id=? AND target_kind=? AND artifact_sha256=? AND state='pending' AND attempted=0`)
      .run(attemptAt, taskId, targetKind, artifactSha256).changes === 1);
    if (!claimed) return publicRow(byTarget.get(taskId, targetKind));

    const claimedRow = byTarget.get(taskId, targetKind);
    let result;
    try {
      result = await send(JSON.parse(claimedRow.target_json), claimedRow.delivery_id);
    } catch (error) {
      const reason = typeof error?.code === 'string' && /^[A-Za-z0-9_.-]{1,100}$/.test(error.code)
        ? error.code : 'send_exception';
      db.prepare(`UPDATE companion_autonomous_deliveries SET state='unknown',reason=?,updated_at=?
        WHERE task_id=? AND target_kind=? AND state='attempted' AND attempted=1`)
        .run(reason, clock(), taskId, targetKind);
      return publicRow(byTarget.get(taskId, targetKind));
    }
    if (!result || !['accepted', 'unknown', 'unavailable', 'rejected'].includes(result.status)) {
      result = { status: 'unknown', reason: 'send_result_invalid' };
    }
    const reason = result.reason == null ? null : normalizeId(result.reason, 'send_result_invalid');
    const receipt = result.receipt === undefined ? null : canonical(result.receipt);
    const changed = db.prepare(`UPDATE companion_autonomous_deliveries
      SET state=?,receipt_json=?,reason=?,updated_at=?
      WHERE task_id=? AND target_kind=? AND state='attempted' AND attempted=1`)
      .run(result.status, receipt, reason, clock(), taskId, targetKind).changes;
    if (changed !== 1) fail('delivery_result_conflict');
    return publicRow(byTarget.get(taskId, targetKind));
  }

  function skipPending({ taskId, artifactSha256, reason }) {
    taskId = normalizeId(taskId, 'task_id_invalid');
    if (typeof artifactSha256 !== 'string' || !HASH_RE.test(artifactSha256)) fail('artifact_hash_invalid');
    reason = normalizeId(reason, 'skip_reason_invalid');
    const row = byTask.all(taskId);
    if (row.some(item => item.artifact_sha256 !== artifactSha256)) fail('artifact_hash_conflict');
    const now = clock();
    return transaction(() => {
      db.prepare(`UPDATE companion_autonomous_deliveries
        SET state='unavailable',reason=?,updated_at=?
        WHERE task_id=? AND artifact_sha256=? AND state='pending' AND attempted=0`)
        .run(reason, now, taskId, artifactSha256);
      return byTask.all(taskId).map(publicRow);
    });
  }

  function approve({ taskId, artifactSha256, text }) {
    taskId = normalizeId(taskId, 'task_id_invalid');
    if (typeof artifactSha256 !== 'string' || !HASH_RE.test(artifactSha256)) fail('artifact_hash_invalid');
    if (typeof text !== 'string' || !text.trim() || Buffer.byteLength(text, 'utf8') > 100_000) fail('approval_text_invalid');
    return transaction(() => {
      const rows = byTask.all(taskId);
      if (!rows.length) fail('delivery_not_bound');
      if (rows.some(row => row.artifact_sha256 !== artifactSha256)) fail('artifact_hash_conflict');
      const existing = approvalByTask.get(taskId);
      if (existing) {
        if (existing.artifact_sha256 !== artifactSha256 || existing.approved_text !== text) fail('approval_conflict');
        return { status: 'duplicate', approval: { artifactSha256, text } };
      }
      db.prepare(`INSERT INTO companion_autonomous_delivery_approvals(task_id,artifact_sha256,approved_text,created_at)
        VALUES(?,?,?,?)`).run(taskId, artifactSha256, text, clock());
      return { status: 'approved', approval: { artifactSha256, text } };
    });
  }

  function approved(taskId) {
    taskId = normalizeId(taskId, 'task_id_invalid');
    const row = approvalByTask.get(taskId);
    return row ? { artifactSha256: row.artifact_sha256, text: row.approved_text } : null;
  }

  return {
    bind,
    list(taskId) { return byTask.all(normalizeId(taskId, 'task_id_invalid')).map(publicRow); },
    deliver,
    skipPending,
    approve,
    approved,
  };
}
