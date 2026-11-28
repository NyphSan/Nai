import { createHash } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';

const hash = value => createHash('sha256').update(value).digest('hex');

export function privateMessageKey(messageId) {
  if (!Number.isSafeInteger(messageId)) return null;
  const n = BigInt(messageId);
  return `${n < 0n ? 'n' : 'p'}${(n < 0n ? -n : n).toString(36)}`;
}

function catalogPath(root) {
  let current = path.resolve(root);
  for (const component of ['runtime-data', 'companion-memory', 'catalog.sqlite3']) {
    current = path.join(current, component);
    let stat;
    try { stat = fs.lstatSync(current); }
    catch (error) {
      if (error.code === 'ENOENT') return null;
      throw error;
    }
    if (stat.isSymbolicLink() || path.normalize(fs.realpathSync(current)) !== path.normalize(current)
        || (component === 'catalog.sqlite3' ? !stat.isFile() : !stat.isDirectory())) {
      throw new Error('unsafe_learning_catalog');
    }
  }
  return current;
}

/** Read only the tombstones for the same configured private conversation. */
export function readForgottenPrivateSources(root, scope, episodeScope) {
  if (scope?.kind !== 'private' || scope.personaId !== 'wakaba_mutsumi'
      || ['sessionId', 'conversationId', 'botId'].some(key => typeof scope[key] !== 'string' || !scope[key])
      || episodeScope !== `private:${scope.sessionId}:${scope.conversationId}:${scope.botId}`) {
    throw new Error('forget_scope_invalid');
  }
  const file = catalogPath(root);
  const ids = new Map(), sourceKeys = new Set(), episodeDigests = new Set();
  if (file) {
    const db = new DatabaseSync(file, { readOnly: true });
    try {
      const scopeJson = JSON.stringify(Object.fromEntries(Object.entries(scope).sort(([a], [b]) => a < b ? -1 : a > b ? 1 : 0)));
      const scopeKey = hash(scopeJson);
      if (db.prepare("SELECT 1 FROM sqlite_master WHERE type='table' AND name='experience_events'").get()) {
        const rows = db.prepare(`SELECT e.event_id,e.source_hash,json_extract(e.event_json,'$.occurred_at') AS occurred_at
          FROM experience_events e JOIN learning_scopes s ON s.scope_key=e.scope_key
          WHERE e.scope_key=? AND s.scope_json=? AND e.state='forgotten'
          AND json_extract(e.event_json,'$.actor_id')=?`).iterate(scopeKey, scopeJson, scope.conversationId);
        for (const row of rows) {
          const match = /^chat:(-?\d+)$/.exec(row.event_id);
          if (!match) continue;
          const messageId = Number(match[1]), sourceKey = privateMessageKey(messageId);
          if (sourceKey === null || !row.source_hash) continue;
          const times = ids.get(messageId) ?? new Set();
          times.add(Math.floor(Date.parse(row.occurred_at) / 1000));
          ids.set(messageId, times);
          sourceKeys.add(sourceKey);
          episodeDigests.add(hash(`${episodeScope}\0${sourceKey}\0${row.source_hash}`));
        }
      }
    } finally { db.close(); }
  }
  const blocksQQ = (messageId, time) => {
    const times = ids.get(Number(messageId));
    return !!times && (!Number.isSafeInteger(time) || times.has(time) || times.has(NaN));
  };
  return {
    active: sourceKeys.size > 0,
    blocksQQ,
    blocksEpisodeSource: (key, digest) => sourceKeys.has(key)
      && episodeDigests.has(hash(`${episodeScope}\0${key}\0${digest}`)),
    allowsEpisode(row) {
      if (episodeDigests.has(row.source_digest)) return false;
      const reply = row.role === 'assistant' ? /^reply:([^:]+):/.exec(row.source_id) : null;
      return !reply || !sourceKeys.has(reply[1]);
    },
  };
}
