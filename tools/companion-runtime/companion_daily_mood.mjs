import { randomInt as cryptoRandomInt, randomUUID } from 'node:crypto';
import process from 'node:process';

const CARDS = Object.freeze([
  { id: 'sunny', name: '晴朗', baseline: 8, weight: 45 },
  { id: 'ordinary', name: '平常', baseline: 6, weight: 40 },
  { id: 'cloudy', name: '阴天', baseline: 4, weight: 15 },
]);
const RULE_VERSION = 2;
const LEGACY_RULE_VERSION = 1;
const FALLBACK_REASON = 'rules_generation_interrupted:previous_owner_exited';
const RULES_UPGRADE_SUFFIX = ':rules-v2';

function requiredText(value, name) {
  if (typeof value !== 'string' || value.length === 0) throw new TypeError(`${name} must be a non-empty string`);
  return value;
}

function round1(value) {
  return Math.min(10, Math.max(0, Math.floor(value * 10 + 0.5 + Number.EPSILON) / 10));
}

function localDateAt(date, timeZone) {
  const parts = new Intl.DateTimeFormat('en-CA', { timeZone, year: 'numeric', month: '2-digit', day: '2-digit' }).formatToParts(date);
  const values = Object.fromEntries(parts.map(part => [part.type, part.value]));
  return `${values.year}-${values.month}-${values.day}`;
}

function validDate(value) {
  if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
  const date = new Date(`${value}T00:00:00.000Z`);
  return !Number.isNaN(date.valueOf()) && date.toISOString().slice(0, 10) === value;
}

function parseRow(row) {
  if (!row) return null;
  return {
    personaId: row.persona_id, localDate: row.local_date,
    card: CARDS.find(card => card.id === row.card_id),
    inheritedFrom: row.inherited_from,
    inheritedValue: row.inherited_value == null ? null : Number(row.inherited_value),
    initialMood: Number(row.initial_mood), currentMood: Number(row.current_mood), version: Number(row.version),
    rules: JSON.parse(row.rules_json), rulesReason: row.rules_reason,
    rulesFallback: Boolean(row.rules_fallback), rulesStatus: row.rules_status,
    rulesVersion: Number(row.rules_version),
    rulesHistory: JSON.parse(row.rules_history_json ?? '[]'),
    rulesUpgrade: row.rules_upgrade_json ? JSON.parse(row.rules_upgrade_json) : null,
    createdAt: row.created_at, updatedAt: row.updated_at,
  };
}

function ruleCount(mood) { return mood < 4 ? 0 : mood < 7 ? 1 : 2; }
function fallbackRulesV1(count) { return count === 0 ? [] : count === 1 ? [10] : [7, 14]; }
function fallbackCountV2(mood) { return Math.max(1, Math.min(5, Math.ceil(Number(mood) / 2))); }
function fallbackRulesV2(mood) { return [3, 7, 11, 15, 19].slice(0, fallbackCountV2(mood)); }
function fallbackRules(mood, version) {
  return Number(version) >= 2 ? fallbackRulesV2(mood) : fallbackRulesV1(ruleCount(mood));
}

function validateRules(points, count, minCount = count) {
  if (!Array.isArray(points) || points.length < minCount || points.length > count
    || points.some(point => !Number.isInteger(point) || point < 2 || point > 19)
    || new Set(points).size !== points.length) {
    throw new TypeError(`points must contain ${count} distinct integers in [2,19]`);
  }
  return [...points].sort((a, b) => a - b);
}

function pickCard(randomInt) {
  const pick = randomInt(0, 100);
  if (!Number.isInteger(pick) || pick < 0 || pick >= 100) throw new RangeError('randomInt(0,100) must return an integer in [0,100)');
  return CARDS[pick < 45 ? 0 : pick < 85 ? 1 : 2];
}

export function createCompanionDailyMood({ db, personaId, timeZone = 'Asia/Shanghai', now = () => new Date(), randomInt = cryptoRandomInt } = {}) {
  if (!db || typeof db.exec !== 'function' || typeof db.prepare !== 'function') throw new TypeError('db must be a node:sqlite DatabaseSync-compatible handle');
  requiredText(personaId, 'personaId');
  if (typeof now !== 'function' || typeof randomInt !== 'function') throw new TypeError('now and randomInt must be functions');
  new Intl.DateTimeFormat('en', { timeZone });
  db.exec('PRAGMA busy_timeout=5000');
  db.exec(`
    CREATE TABLE IF NOT EXISTS companion_daily_mood (
      persona_id TEXT NOT NULL, local_date TEXT NOT NULL, card_id TEXT NOT NULL,
      inherited_from TEXT, inherited_value REAL, initial_mood REAL NOT NULL, current_mood REAL NOT NULL,
      version INTEGER NOT NULL DEFAULT 1, rules_json TEXT NOT NULL, rules_reason TEXT,
      rules_fallback INTEGER NOT NULL DEFAULT 1, rules_version INTEGER NOT NULL DEFAULT ${RULE_VERSION},
      rules_status TEXT NOT NULL DEFAULT 'pending' CHECK (rules_status IN ('pending','started','complete','fallback')),
      rules_owner_pid INTEGER, rules_history_json TEXT NOT NULL DEFAULT '[]', rules_upgrade_json TEXT,
      created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
      PRIMARY KEY (persona_id, local_date)
    );
    CREATE TABLE IF NOT EXISTS companion_mood_dice (
      dice_id TEXT PRIMARY KEY, persona_id TEXT NOT NULL, local_date TEXT NOT NULL, slot_id TEXT NOT NULL,
      slot_start TEXT, point INTEGER NOT NULL CHECK (point BETWEEN 1 AND 20), outcome TEXT NOT NULL,
      before_mood REAL NOT NULL, after_mood REAL NOT NULL, mood_version INTEGER NOT NULL,
      rules_version INTEGER NOT NULL DEFAULT 1,
      event_id TEXT UNIQUE, created_at TEXT NOT NULL,
      UNIQUE (persona_id, local_date, slot_id)
    );
    CREATE TABLE IF NOT EXISTS companion_mood_outbox (
      seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE, persona_id TEXT NOT NULL,
      local_date TEXT NOT NULL, kind TEXT NOT NULL, payload_json TEXT NOT NULL, created_at TEXT NOT NULL, published_at TEXT
    );
    CREATE TABLE IF NOT EXISTS companion_mood_conversation (
      persona_id TEXT NOT NULL,event_id TEXT NOT NULL,scope_key TEXT NOT NULL,source_refs TEXT NOT NULL,
      local_date TEXT NOT NULL,direction TEXT NOT NULL,configured_delta REAL NOT NULL,before_mood REAL NOT NULL,
      after_mood REAL NOT NULL,mood_version INTEGER NOT NULL,settled_at TEXT NOT NULL,
      PRIMARY KEY(persona_id,event_id)
    );
    CREATE INDEX IF NOT EXISTS companion_mood_outbox_pending ON companion_mood_outbox(seq) WHERE published_at IS NULL;
    CREATE UNIQUE INDEX IF NOT EXISTS companion_mood_dice_slot_start
      ON companion_mood_dice(persona_id,local_date,slot_start) WHERE slot_start IS NOT NULL;
  `);

  // Writer-owned metadata migration. Existing dice retain their v1 version by
  // the column default; no historical dice or daily card values are rewritten.
  const columns = table => new Set(db.prepare(`PRAGMA table_info(${table})`).all().map(row => row.name));
  db.exec('BEGIN IMMEDIATE');
  try {
    const moodColumns = columns('companion_daily_mood');
    if (!moodColumns.has('rules_history_json'))
      db.exec("ALTER TABLE companion_daily_mood ADD COLUMN rules_history_json TEXT NOT NULL DEFAULT '[]'");
    if (!moodColumns.has('rules_upgrade_json'))
      db.exec('ALTER TABLE companion_daily_mood ADD COLUMN rules_upgrade_json TEXT');
    const diceColumns = columns('companion_mood_dice');
    if (!diceColumns.has('rules_version'))
      db.exec('ALTER TABLE companion_mood_dice ADD COLUMN rules_version INTEGER NOT NULL DEFAULT 1');
    db.exec('COMMIT');
  } catch (error) {
    db.exec('ROLLBACK');
    throw error;
  }

  const getMood = db.prepare('SELECT * FROM companion_daily_mood WHERE persona_id=? AND local_date=?');
  const getPrior = db.prepare('SELECT * FROM companion_daily_mood WHERE persona_id=? AND local_date<? ORDER BY local_date DESC LIMIT 1');
  const getDiceRow = db.prepare('SELECT * FROM companion_mood_dice WHERE persona_id=? AND local_date=? AND slot_id=?');
  const getDiceByStart = db.prepare('SELECT * FROM companion_mood_dice WHERE persona_id=? AND local_date=? AND slot_start=?');
  const hasLiveOwner = pid => {
    if (!Number.isInteger(pid) || pid < 1) return false;
    try { process.kill(pid, 0); return true; }
    catch (error) { return error?.code === 'EPERM'; }
  };
  const time = value => {
    const date = value instanceof Date ? value : new Date(value ?? now());
    if (Number.isNaN(date.valueOf())) throw new TypeError('time must be a valid Date or timestamp');
    return date;
  };
  const timestamp = () => time().toISOString();
  const dayValue = (day, at = now()) => {
    const value = day ?? localDateAt(time(at), timeZone);
    if (!validDate(value)) throw new TypeError('localDate must be YYYY-MM-DD');
    return value;
  };
  const tx = fn => {
    db.exec('BEGIN IMMEDIATE');
    try { const value = fn(); db.exec('COMMIT'); return value; }
    catch (error) { db.exec('ROLLBACK'); throw error; }
  };
  const fallbackRecord = (mood, reason, version = RULE_VERSION) => ({ points: fallbackRules(mood, version), reason });

  const legacyHistory = state => [{
    version: Number(state.rulesVersion), points: [...state.rules.points], reason: state.rulesReason ?? null,
    fallback: Boolean(state.rulesFallback), status: state.rulesStatus,
    effective_from: null, effective_until: null, timestamp_quality: 'unknown_legacy',
  }];
  function settledHistory(history, state, version, points, reason, fallback, at) {
    const items = Array.isArray(history) ? history.map(item => ({ ...item })) : [];
    if (items.length === 0 && Number(state.rulesVersion) === LEGACY_RULE_VERSION
      && ['complete', 'fallback'].includes(state.rulesStatus)) items.push(...legacyHistory(state));
    const active = items.find(item => Number(item.version) === Number(version) && item.effective_until == null);
    if (active) {
      active.points = [...points]; active.reason = reason ?? null; active.fallback = Boolean(fallback);
      active.status = fallback ? 'fallback' : 'complete';
      if (!active.effective_from) active.effective_from = at;
      if (active.timestamp_quality === 'unknown_legacy' && version >= RULE_VERSION) active.timestamp_quality = 'exact';
      return items;
    }
    if (version >= RULE_VERSION) {
      for (const item of items) if (item.effective_until == null && Number(item.version) < version) item.effective_until = at;
    }
    items.push({ version: Number(version), points: [...points], reason: reason ?? null, fallback: Boolean(fallback),
      status: fallback ? 'fallback' : 'complete', effective_from: at, effective_until: null, timestamp_quality: 'exact' });
    return items;
  }

  function eventSnapshot(day, row, version, { upgrade = false } = {}) {
    const state = parseRow(row);
    return { eventId: upgrade ? `${`mood-daily:${personaId}:${day}`}${RULES_UPGRADE_SUFFIX}` : `mood-daily:${personaId}:${day}`,
      kind: 'mood_daily', personaId, owner: personaId, localDate: day, card: state.card,
      inheritedFrom: state.inheritedFrom, inheritedValue: state.inheritedValue,
      initialMood: state.initialMood, currentMood: state.currentMood, moodVersion: state.version,
      rulesVersion: Number(version), upgrade, allowedCount: version >= 2 ? 5 : ruleCount(state.initialMood),
      maxPoints: version >= 2 ? 5 : undefined, allowedPoints: [2, 19] };
  }

  function ensureLegacyHistory(row) {
    if (row.rules_history_json && row.rules_history_json !== '[]') return JSON.parse(row.rules_history_json);
    const state = parseRow(row);
    return ['complete', 'fallback'].includes(state.rulesStatus) ? legacyHistory(state) : [];
  }

  function stageUpgrade(day, row, at) {
    const eventId = `mood-daily:${personaId}:${day}${RULES_UPGRADE_SUFFIX}`;
    let upgrade = row.rules_upgrade_json ? JSON.parse(row.rules_upgrade_json) : null;
    const history = ensureLegacyHistory(row);
    if (upgrade?.event_id === eventId) return { eventId, changed: false };
    upgrade = { event_id: eventId, version: RULE_VERSION, status: 'pending', owner_pid: null, created_at: at, updated_at: at };
    db.prepare(`UPDATE companion_daily_mood SET rules_history_json=?,rules_upgrade_json=?,updated_at=?
      WHERE persona_id=? AND local_date=? AND rules_version=? AND rules_status IN ('complete','fallback')`)
      .run(JSON.stringify(history), JSON.stringify(upgrade), at, personaId, day, LEGACY_RULE_VERSION);
    const fresh = getMood.get(personaId, day);
    if (fresh?.rules_upgrade_json) {
      const exists = db.prepare('SELECT 1 AS yes FROM companion_mood_outbox WHERE event_id=?').get(eventId);
      if (!exists) db.prepare(`INSERT INTO companion_mood_outbox(event_id,persona_id,local_date,kind,payload_json,created_at)
        VALUES(?,?,?,?,?,?)`).run(eventId, personaId, day, 'mood_daily', JSON.stringify(eventSnapshot(day, fresh, RULE_VERSION, { upgrade: true })), at);
      return { eventId, changed: true };
    }
    return { eventId, changed: false };
  }

  function prepareDay({ localDate, now: at } = {}) {
    const day = dayValue(localDate, at);
    return tx(() => {
      let old = getMood.get(personaId, day);
      const eventId = `mood-daily:${personaId}:${day}`;
      if (old) {
        let upgradeEventId = null;
        const today = localDateAt(time(at), timeZone);
        if (day === today && Number(old.rules_version) === LEGACY_RULE_VERSION
          && ['complete', 'fallback'].includes(old.rules_status)) {
          upgradeEventId = stageUpgrade(day, old, time(at).toISOString()).eventId;
          old = getMood.get(personaId, day);
        }
        return { created: false, eventId: upgradeEventId ?? eventId, state: parseRow(old) };
      }
      const prior = getPrior.get(personaId, day);
      const card = pickCard(randomInt);
      const inheritedValue = prior ? Number(prior.current_mood) : null;
      const initialMood = round1(inheritedValue == null ? card.baseline : inheritedValue * 0.6 + card.baseline * 0.4);
      const rules = fallbackRecord(initialMood, 'rules_generation_pending', RULE_VERSION);
      const createdAt = time(at).toISOString();
      db.prepare(`INSERT INTO companion_daily_mood
        (persona_id,local_date,card_id,inherited_from,inherited_value,initial_mood,current_mood,version,
         rules_json,rules_reason,rules_fallback,rules_version,rules_status,rules_owner_pid,created_at,updated_at)
        VALUES (?,?,?,?,?,?,?,1,?,?,1,?,'pending',NULL,?,?)`)
        .run(personaId, day, card.id, prior?.local_date ?? null, inheritedValue, initialMood, initialMood,
          JSON.stringify(rules), 'rules_generation_pending', RULE_VERSION, createdAt, createdAt);
      const snapshot = eventSnapshot(day, getMood.get(personaId, day), RULE_VERSION);
      db.prepare(`INSERT INTO companion_mood_outbox(event_id,persona_id,local_date,kind,payload_json,created_at)
        VALUES(?,?,?,?,?,?)`).run(eventId, personaId, day, 'mood_daily', JSON.stringify(snapshot), createdAt);
      return { created: true, eventId, state: parseRow(getMood.get(personaId, day)), snapshot };
    });
  }

  function getEvent(eventId) {
    const row = db.prepare('SELECT * FROM companion_mood_outbox WHERE event_id=? AND persona_id=?').get(requiredText(eventId, 'eventId'), personaId);
    return row ? { ...JSON.parse(row.payload_json), eventId: row.event_id, kind: row.kind, personaId: row.persona_id,
      localDate: row.local_date, payload: JSON.parse(row.payload_json), createdAt: row.created_at, publishedAt: row.published_at } : null;
  }

  function completeInitialAsFallback(day, reason) {
    const row = getMood.get(personaId, day);
    const state = parseRow(row);
    const version = Number(state.rulesVersion);
    const fallback = fallbackRecord(state.initialMood, reason, version);
    const at = timestamp();
    const history = settledHistory(state.rulesHistory, state, version, fallback.points, reason, true, at);
    db.prepare(`UPDATE companion_daily_mood SET rules_json=?,rules_reason=?,rules_fallback=1,rules_status='fallback',rules_owner_pid=NULL,
      rules_history_json=?,updated_at=? WHERE persona_id=? AND local_date=? AND rules_status IN ('pending','started') AND rules_version=?`)
      .run(JSON.stringify(fallback), reason, JSON.stringify(history), at, personaId, day, version);
    return parseRow(getMood.get(personaId, day));
  }

  function finishUpgradeFallback(day, reason) {
    const row = getMood.get(personaId, day);
    const state = parseRow(row);
    const upgrade = state.rulesUpgrade;
    if (!upgrade || upgrade.version !== RULE_VERSION) return { completed: false, reason: 'upgrade_not_found', state };
    const at = timestamp(), fallback = fallbackRecord(state.initialMood, reason, RULE_VERSION);
    const history = settledHistory(state.rulesHistory, state, RULE_VERSION, fallback.points, reason, true, at);
    const finished = { ...upgrade, status: 'completed', owner_pid: null, updated_at: at, finished_at: at, fallback: true };
    db.prepare(`UPDATE companion_daily_mood SET rules_json=?,rules_reason=?,rules_fallback=1,rules_status='fallback',rules_version=?,
      rules_owner_pid=NULL,rules_history_json=?,rules_upgrade_json=?,updated_at=?
      WHERE persona_id=? AND local_date=? AND rules_version=? AND rules_upgrade_json=?`)
      .run(JSON.stringify(fallback), reason, RULE_VERSION, JSON.stringify(history), JSON.stringify(finished), at,
        personaId, day, LEGACY_RULE_VERSION, row.rules_upgrade_json);
    return { completed: true, state: parseRow(getMood.get(personaId, day)) };
  }

  function expireUpgrade(day, row = getMood.get(personaId, day)) {
    if (!row?.rules_upgrade_json) return parseRow(row);
    const upgrade = JSON.parse(row.rules_upgrade_json);
    if (upgrade.status === 'completed' || upgrade.status === 'expired') return parseRow(row);
    const at = timestamp(), expired = { ...upgrade, status: 'expired', owner_pid: null, updated_at: at, expired_at: at };
    db.prepare(`UPDATE companion_daily_mood SET rules_upgrade_json=?,updated_at=?
      WHERE persona_id=? AND local_date=? AND rules_upgrade_json=? AND rules_version=?`)
      .run(JSON.stringify(expired), at, personaId, day, row.rules_upgrade_json, LEGACY_RULE_VERSION);
    return parseRow(getMood.get(personaId, day));
  }

  function beginRule(eventId) {
    const id = requiredText(eventId, 'eventId');
    return tx(() => {
      const event = db.prepare('SELECT * FROM companion_mood_outbox WHERE event_id=?').get(id);
      if (!event || event.kind !== 'mood_daily' || event.persona_id !== personaId) return { claimed: false, reason: 'event_not_found' };
      const row = getMood.get(personaId, event.local_date);
      if (!row) return { claimed: false, reason: 'day_not_found' };
      const state = parseRow(row);
      const snapshot = JSON.parse(event.payload_json);
      if (snapshot.upgrade === true) {
        const upgrade = state.rulesUpgrade;
        if (upgrade?.status === 'completed') return { claimed: false, reason: 'already_complete', state };
        if (event.local_date !== localDateAt(time(), timeZone)) return { claimed: false, reason: 'upgrade_expired', state: expireUpgrade(event.local_date, row) };
        if (!upgrade || upgrade.event_id !== id || Number(upgrade.version) !== Number(snapshot.rulesVersion)
          || Number(snapshot.rulesVersion) !== RULE_VERSION) return { claimed: false, reason: 'snapshot_stale', state };
        if (upgrade.status === 'completed') return { claimed: false, reason: 'already_complete', state };
        if (upgrade.status === 'started') {
          if (hasLiveOwner(Number(upgrade.owner_pid))) return { claimed: false,
            reason: Number(upgrade.owner_pid) === process.pid ? 'already_started' : 'owner_still_running', state };
          return { claimed: false, reason: 'interrupted_fallback', ...finishUpgradeFallback(event.local_date, FALLBACK_REASON) };
        }
        if (upgrade.status !== 'pending' || Number(row.rules_version) !== LEGACY_RULE_VERSION
          || !['complete', 'fallback'].includes(row.rules_status)) return { claimed: false, reason: 'upgrade_not_ready', state };
        const at = timestamp(), next = { ...upgrade, status: 'started', owner_pid: process.pid, updated_at: at };
        db.prepare(`UPDATE companion_daily_mood SET rules_upgrade_json=?,updated_at=?
          WHERE persona_id=? AND local_date=? AND rules_version=? AND rules_upgrade_json=?`)
          .run(JSON.stringify(next), at, personaId, event.local_date, LEGACY_RULE_VERSION, row.rules_upgrade_json);
        return { claimed: true, snapshot, state };
      }
      if (Number(snapshot.rulesVersion) !== Number(row.rules_version)) return { claimed: false, reason: 'snapshot_stale', state };
      if (state.rulesStatus === 'complete' || state.rulesStatus === 'fallback') return { claimed: false, reason: 'already_complete', state };
      if (state.rulesStatus === 'started') {
        if (hasLiveOwner(Number(row.rules_owner_pid))) return { claimed: false, reason: Number(row.rules_owner_pid) === process.pid ? 'already_started' : 'owner_still_running', state };
        return { claimed: false, reason: 'interrupted_fallback', state: completeInitialAsFallback(event.local_date, FALLBACK_REASON) };
      }
      db.prepare(`UPDATE companion_daily_mood SET rules_status='started',rules_owner_pid=?,updated_at=?
        WHERE persona_id=? AND local_date=? AND rules_status='pending'`).run(process.pid, timestamp(), personaId, event.local_date);
      return { claimed: true, snapshot, state };
    });
  }

  function interruptedRule(eventId) {
    const event = getEvent(eventId);
    if (!event || event.kind !== 'mood_daily' || event.personaId !== personaId) return { completed: false, reason: 'event_not_found' };
    return tx(() => {
      const row = getMood.get(personaId, event.localDate);
      if (!row) return { completed: false, reason: 'day_not_found' };
      const state = parseRow(row);
      const snapshot = event.payload;
      if (snapshot.upgrade === true) {
        const upgrade = state.rulesUpgrade;
        if (!upgrade || upgrade.event_id !== event.eventId || upgrade.status === 'completed')
          return { completed: upgrade?.status === 'completed', reason: 'already_complete', state };
        if (event.localDate !== localDateAt(time(), timeZone))
          return { completed: false, reason: 'upgrade_expired', state: expireUpgrade(event.localDate, row) };
        if (upgrade.status === 'pending') return { completed: false, reason: 'rules_not_started', state };
        if (hasLiveOwner(Number(upgrade.owner_pid))) return { completed: false, reason: 'owner_still_running', state };
        return finishUpgradeFallback(event.localDate, FALLBACK_REASON);
      }
      if (Number(snapshot.rulesVersion) !== Number(row.rules_version)) return { completed: false, reason: 'snapshot_stale', state };
      if (state.rulesStatus === 'started' && hasLiveOwner(Number(row.rules_owner_pid))) {
        return { completed: false, reason: 'owner_still_running', state };
      }
      if (state.rulesStatus === 'pending') return { completed: false, reason: 'rules_not_started', state };
      if (state.rulesStatus === 'started') {
        if (hasLiveOwner(Number(row.rules_owner_pid))) return { completed: false, reason: 'owner_still_running', state };
        return { completed: true, state: completeInitialAsFallback(event.localDate, FALLBACK_REASON) };
      }
      return { completed: true, state };
    });
  }

  function completeRules(snapshot, points, reason = null, failure = false) {
    if (!snapshot || snapshot.personaId !== personaId || !validDate(snapshot.localDate)) throw new TypeError('snapshot must identify this persona and localDate');
    return tx(() => {
      const row = getMood.get(personaId, snapshot.localDate);
      if (!row) return { changed: false, reason: 'snapshot_stale', state: null };
      const state = parseRow(row);
      const upgrading = snapshot.upgrade === true;
      if (upgrading) {
        const upgrade = state.rulesUpgrade;
        if (upgrade?.status === 'completed') return { changed: false, reason: 'already_complete', state };
        if (snapshot.localDate !== localDateAt(time(), timeZone))
          return { changed: false, reason: 'upgrade_expired', state: expireUpgrade(snapshot.localDate, row) };
        if (!upgrade || upgrade.event_id !== snapshot.eventId || Number(upgrade.version) !== Number(snapshot.rulesVersion)
          || Number(snapshot.rulesVersion) !== RULE_VERSION || upgrade.status !== 'started'
          || Number(upgrade.owner_pid) !== process.pid || Number(row.rules_version) !== LEGACY_RULE_VERSION)
          return { changed: false, reason: 'claim_not_owned', state };
      } else {
        if (Number(row.rules_version) !== Number(snapshot.rulesVersion)) return { changed: false, reason: 'snapshot_stale', state };
        if (row.rules_status === 'complete' || row.rules_status === 'fallback') return { changed: false, reason: 'already_complete', state };
        if (row.rules_status !== 'started' || Number(row.rules_owner_pid) !== process.pid) return { changed: false, reason: 'claim_not_owned', state };
      }
      let selected;
      let status = 'complete';
      let finalReason = typeof reason === 'string' ? reason : null;
      try {
        if (failure) throw new Error(typeof failure === 'string' ? failure : finalReason || 'rules_generation_failed');
        const count = upgrading || Number(snapshot.rulesVersion) >= 2 ? 5 : ruleCount(Number(row.initial_mood));
        selected = validateRules(points, count, upgrading || Number(snapshot.rulesVersion) >= 2 ? 1 : count);
      } catch (error) {
        status = 'fallback';
        finalReason = `rules_generation_failed:${String(error?.message ?? error).slice(0, 240)}`;
        selected = fallbackRules(Number(row.initial_mood), Number(snapshot.rulesVersion));
      }
      const at = timestamp(), rules = { points: selected, reason: finalReason };
      let result;
      if (upgrading) {
        const history = settledHistory(state.rulesHistory, state, RULE_VERSION, selected, finalReason, status === 'fallback', at);
        const upgrade = { ...state.rulesUpgrade, status: 'completed', owner_pid: null, updated_at: at, finished_at: at,
          fallback: status === 'fallback' };
        result = db.prepare(`UPDATE companion_daily_mood SET rules_json=?,rules_reason=?,rules_fallback=?,rules_status=?,rules_version=?,
          rules_owner_pid=NULL,rules_history_json=?,rules_upgrade_json=?,updated_at=?
          WHERE persona_id=? AND local_date=? AND rules_version=? AND rules_upgrade_json=? AND rules_status IN ('complete','fallback')`)
          .run(JSON.stringify(rules), finalReason, status === 'fallback' ? 1 : 0, status, RULE_VERSION, JSON.stringify(history),
            JSON.stringify(upgrade), at, personaId, snapshot.localDate, LEGACY_RULE_VERSION, JSON.stringify(state.rulesUpgrade));
      } else {
        const history = settledHistory(state.rulesHistory, state, Number(snapshot.rulesVersion), selected, finalReason, status === 'fallback', at);
        result = db.prepare(`UPDATE companion_daily_mood SET rules_json=?,rules_reason=?,rules_fallback=?,rules_status=?,rules_owner_pid=NULL,
          rules_history_json=?,updated_at=? WHERE persona_id=? AND local_date=? AND rules_status='started' AND rules_owner_pid=? AND rules_version=?`)
          .run(JSON.stringify(rules), finalReason, status === 'fallback' ? 1 : 0, status, JSON.stringify(history), at, personaId,
            snapshot.localDate, process.pid, Number(snapshot.rulesVersion));
      }
      return { changed: Number(result.changes) === 1, fallback: status === 'fallback', state: parseRow(getMood.get(personaId, snapshot.localDate)) };
    });
  }

  function rollSlot({ localDate, slotId, slotStart } = {}) {
    const day = dayValue(localDate);
    const slot = requiredText(slotId, 'slotId');
    return tx(() => {
      const prior = getDiceRow.get(personaId, day, slot);
      if (prior) return { inserted: false, duplicate: true, dice: getDice({ localDate: day, slotId: slot }) };
      const requestedStart = slotStart == null ? null : time(slotStart).toISOString();
      if (requestedStart) {
        const occupied = getDiceByStart.get(personaId, day, requestedStart);
        if (occupied) return { inserted: false, duplicate: true, dice: getDice({ localDate: day, slotId: occupied.slot_id }) };
      }
      const row = getMood.get(personaId, day);
      if (!row) throw new Error(`daily mood is not initialized for ${day}`);
      const state = parseRow(row);
      if (!['complete', 'fallback'].includes(state.rulesStatus)) throw new Error(`daily mood rules are ${state.rulesStatus} for ${day}`);
      const slotStartValue = requestedStart;
      if (slotStartValue) {
        const latest = db.prepare(`SELECT MAX(slot_start) AS slot_start FROM companion_mood_dice WHERE persona_id=? AND local_date=? AND slot_start IS NOT NULL`)
          .get(personaId, day)?.slot_start;
        if (latest && slotStartValue < latest) throw new Error('slot_out_of_order');
      }
      const point = randomInt(1, 21);
      if (!Number.isInteger(point) || point < 1 || point > 20) throw new RangeError('randomInt(1,21) must return an integer in [1,20]');
      const wake = point === 1 || point === 20 || state.rules.points.includes(point);
      const outcome = point === 1 ? 'critical_low' : point === 20 ? 'critical_high' : wake ? 'ordinary_wake' : 'ordinary_pass';
      const beforeMood = state.currentMood;
      const afterMood = round1(beforeMood + (point === 1 ? -1 : point === 20 ? 1.5 : 0));
      const moodVersion = state.version + (afterMood === beforeMood ? 0 : 1);
      const diceId = randomUUID();
      const eventId = wake ? `mood-dice:${diceId}` : null;
      const createdAt = timestamp();
      const payload = { ...(eventId ? { eventId } : {}), kind: 'mood_wake', personaId, owner: personaId, localDate: day, slotId: slot,
        slotStart: slotStartValue, diceId, point, outcome, wake, rulesVersion: state.rulesVersion,
        beforeMood, afterMood, moodVersion };
      if (afterMood !== beforeMood) db.prepare(`UPDATE companion_daily_mood SET current_mood=?,version=?,updated_at=? WHERE persona_id=? AND local_date=?`)
        .run(afterMood, moodVersion, createdAt, personaId, day);
      db.prepare(`INSERT INTO companion_mood_dice(dice_id,persona_id,local_date,slot_id,slot_start,point,outcome,before_mood,after_mood,mood_version,rules_version,event_id,created_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)`).run(diceId, personaId, day, slot, slotStartValue, point, outcome, beforeMood, afterMood, moodVersion,
          state.rulesVersion, eventId, createdAt);
      if (wake) db.prepare(`INSERT INTO companion_mood_outbox(event_id,persona_id,local_date,kind,payload_json,created_at)
        VALUES(?,?,?,?,?,?)`).run(eventId, personaId, day, 'mood_wake', JSON.stringify(payload), createdAt);
      return { inserted: true, duplicate: false, dice: { ...payload, createdAt } };
    });
  }

  function getState({ localDate } = {}) { return parseRow(getMood.get(personaId, dayValue(localDate))); }

  function applyConversation({eventId,scopeKey,sourceRefs,direction,step=0.2,now:at}){
    requiredText(eventId,'eventId');requiredText(scopeKey,'scopeKey');
    if(!Array.isArray(sourceRefs)||sourceRefs.length<2||sourceRefs.length>6
        ||new Set(sourceRefs).size!==sourceRefs.length||sourceRefs.some(ref=>typeof ref!=='string'||!/^[a-zA-Z0-9:.\-]{1,120}$/.test(ref)))
      throw new TypeError('conversation_sources_invalid');
    if(!['positive','negative'].includes(direction)||typeof step!=='number'||step<0||step>1||!Number.isFinite(step))
      throw new TypeError('conversation_delta_invalid');
    const date=time(at),day=dayValue(undefined,date),stamp=date.toISOString();
    return tx(()=>{
      const existing=db.prepare('SELECT direction,before_mood,after_mood FROM companion_mood_conversation WHERE persona_id=? AND event_id=?').get(personaId,eventId);
      if(existing)return {status:'duplicate',...existing};
      const row=getMood.get(personaId,day);
      if(!row)return {status:'day_not_initialized'};
      const state=parseRow(row),delta=direction==='positive'?step:-step;
      const after=round1(state.currentMood+delta),version=state.version+Number(after!==state.currentMood);
      if(after!==state.currentMood)db.prepare('UPDATE companion_daily_mood SET current_mood=?,version=?,updated_at=? WHERE persona_id=? AND local_date=?')
        .run(after,version,stamp,personaId,day);
      db.prepare('INSERT INTO companion_mood_conversation VALUES (?,?,?,?,?,?,?,?,?,?,?)')
        .run(personaId,eventId,scopeKey,JSON.stringify(sourceRefs),day,direction,delta,state.currentMood,after,version,stamp);
      return {status:'settled',before_mood:state.currentMood,after_mood:after};
    });
  }

  function getDice({ localDate, slotId } = {}) {
    const day = dayValue(localDate);
    const row = getDiceRow.get(personaId, day, requiredText(slotId, 'slotId'));
    return row ? { diceId: row.dice_id, personaId: row.persona_id, localDate: row.local_date, slotId: row.slot_id,
      slotStart: row.slot_start, point: Number(row.point), outcome: row.outcome, beforeMood: Number(row.before_mood), afterMood: Number(row.after_mood),
      moodVersion: Number(row.mood_version), rulesVersion: Number(row.rules_version ?? 1), eventId: row.event_id, createdAt: row.created_at } : null;
  }

  function projectNextCheck({ now: at = now() } = {}) {
    const date = time(at);
    const next = new Date(Math.floor(date.valueOf() / 600000 + 1) * 600000);
    return { at: next.toISOString(), localDate: localDateAt(next, timeZone), intervalMinutes: 10 };
  }

  function readPendingEvents(limit = 100, { minWakeCreatedAt = null } = {}) {
    if (!Number.isInteger(limit) || limit < 1 || limit > 1000) throw new RangeError('limit must be an integer in [1,1000]');
    if (minWakeCreatedAt !== null && (typeof minWakeCreatedAt !== 'string' || !Number.isFinite(Date.parse(minWakeCreatedAt))))
      throw new TypeError('minWakeCreatedAt must be a valid timestamp');
    const cutoff = minWakeCreatedAt === null ? '' : "AND (kind!='mood_wake' OR created_at>=?)";
    const values = minWakeCreatedAt === null ? [personaId, limit] : [personaId, minWakeCreatedAt, limit];
    const rows = db.prepare(`SELECT event_id,kind,persona_id,local_date,payload_json,created_at FROM companion_mood_outbox
      WHERE persona_id=? AND published_at IS NULL ${cutoff} ORDER BY seq LIMIT ?`).all(...values).map(row => ({
      ...JSON.parse(row.payload_json), eventId: row.event_id, kind: row.kind, personaId: row.persona_id,
      localDate: row.local_date, payload: JSON.parse(row.payload_json), createdAt: row.created_at,
    }));
    return rows.filter(event => {
      if (event.kind !== 'mood_daily') return true;
      const state = parseRow(getMood.get(personaId, event.localDate));
      const payload = event.payload;
      if (!state || !payload) return false;
      if (payload.upgrade === true) return event.localDate === localDateAt(time(), timeZone)
        && state.rulesUpgrade?.event_id === event.eventId
        && !['completed', 'expired'].includes(state.rulesUpgrade?.status) && Number(state.rulesUpgrade?.version) === Number(payload.rulesVersion);
      return Number(payload.rulesVersion) === Number(state.rulesVersion)
        && ['pending', 'started'].includes(state.rulesStatus)
        && !state.rulesUpgrade;
    });
  }

  function markPublished(eventId) {
    const result = db.prepare('UPDATE companion_mood_outbox SET published_at=? WHERE event_id=? AND persona_id=? AND published_at IS NULL')
      .run(timestamp(), requiredText(eventId, 'eventId'), personaId);
    return { changed: Number(result.changes) === 1 };
  }

  return Object.freeze({ prepareDay, beginRule, completeRules, interruptedRule, rollSlot, applyConversation, getState, getDice,
    projectNextCheck, getEvent, readPendingEvents, markPublished });
}

export { CARDS as COMPANION_MOOD_CARDS, round1 as roundCompanionMood };
